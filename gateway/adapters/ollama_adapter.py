"""Ollama 适配器。

协议与 OpenAI **不**兼容，需要真正翻译：
- 端点 `/api/chat`（不是 `/v1/chat/completions`）；
- 流式不是 SSE 而是 **NDJSON**（每行一个 JSON），因此分帧器不同；
- 采样参数放在 `options` 子对象里（`num_predict` 对应 max_tokens）；
- 用量字段叫 `prompt_eval_count` / `eval_count`，没有 `usage` 对象。

对下游的承诺不变：网关写出的仍是上游原始字节，本地推理通常不返回 usage，
此时记账退化为字符估算并在审计里标 `estimated`，绝不冒充实测值。
"""

from __future__ import annotations

import json
from typing import Any

from .base import AdapterError, PreparedRequest, StreamEvent, Usage

_OLLAMA_OPTION_MAP = {
    "temperature": "temperature",
    "top_p": "top_p",
    "stop": "stop",
    "seed": "seed",
    "presence_penalty": "presence_penalty",
    "frequency_penalty": "frequency_penalty",
}


class NDJSONFramer:
    """NDJSON 分帧：一行一个事件，没有空行分隔。"""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        self._buf += chunk
        events: list[tuple[str, str]] = []
        while "\n" in self._buf:
            line, _, rest = self._buf.partition("\n")
            self._buf = rest
            line = line.strip("\r")
            if line.strip():
                events.append(("message", line.strip()))
        return events

    def flush(self) -> list[tuple[str, str]]:
        tail = self._buf.strip()
        self._buf = ""
        return [("message", tail)] if tail else []


class OllamaAdapter:
    key = "ollama"
    display_name = "Ollama（本地推理）"
    default_base_url = "http://127.0.0.1:11434"
    requires_api_key = False
    frame_kind = "ndjson"
    chat_path = "/api/chat"

    # ------------------------------------------------------------------ #
    def endpoint(self, base_url: str) -> str:
        base = (base_url or self.default_base_url).rstrip("/")
        if base.endswith("/api/chat"):
            return base
        return f"{base}{self.chat_path}"

    def build_headers(self, api_key: str | None, extra: dict[str, Any]) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/x-ndjson"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        custom = extra.get("headers")
        if isinstance(custom, dict):
            headers.update({str(k): str(v) for k, v in custom.items()})
        return headers

    def build_body(
        self,
        payload: dict[str, Any],
        upstream_model: str,
        stream: bool,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        options: dict[str, Any] = {}
        for src, dst in _OLLAMA_OPTION_MAP.items():
            if payload.get(src) is not None:
                value = payload[src]
                # Ollama 的 stop 接受字符串或数组，OpenAI 侧也允许两者
                options[dst] = value
        max_tokens = payload.get("max_tokens") or payload.get("max_completion_tokens")
        if max_tokens:
            options["num_predict"] = int(max_tokens)
        for key, value in (extra.get("default_options") or {}).items():
            options.setdefault(key, value)

        body: dict[str, Any] = {
            "model": upstream_model,
            "messages": _to_ollama_messages(payload.get("messages") or []),
            "stream": bool(stream),
        }
        if options:
            body["options"] = options
        # tools / response_format 只有部分新版 Ollama 支持，按插件配置显式打开
        if payload.get("tools") and extra.get("supports_tools"):
            body["tools"] = payload["tools"]
        if payload.get("response_format") and extra.get("supports_json_mode"):
            body["format"] = "json"
        if extra.get("keep_alive") is not None:
            body["keep_alive"] = extra["keep_alive"]
        return body

    def prepare_chat(
        self,
        *,
        base_url: str,
        api_key: str | None,
        payload: dict[str, Any],
        upstream_model: str,
        stream: bool,
        extra: dict[str, Any],
        timeout_ms: int,
        connect_ms: int,
    ) -> PreparedRequest:
        return PreparedRequest(
            url=self.endpoint(base_url),
            headers=self.build_headers(api_key, extra),
            body=self.build_body(payload, upstream_model, stream, extra),
            timeout_ms=timeout_ms,
            connect_ms=connect_ms,
            expect_stream=stream,
            meta={"frame_kind": self.frame_kind},
        )

    def make_framer(self) -> NDJSONFramer:
        return NDJSONFramer()

    # ------------------------------------------------------------------ #
    async def parse_non_stream_usage(self, body: dict[str, Any]) -> Usage | None:
        return _usage_from(body)

    def parse_stream_chunk(self, data: str) -> StreamEvent:
        if not data:
            return StreamEvent(kind="text", raw=data)
        try:
            obj = json.loads(data)
        except (TypeError, ValueError) as exc:
            raise AdapterError(f"Ollama NDJSON 行不是合法 JSON：{exc}") from exc
        if isinstance(obj, dict) and obj.get("error"):
            return StreamEvent(kind="error", raw=data, error=str(obj["error"]))

        message = obj.get("message") if isinstance(obj, dict) else None
        text = ""
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                text += content
            thinking = message.get("thinking")
            if isinstance(thinking, str):
                text += thinking  # 计入 token 估算，不改写下游内容
        done = bool(obj.get("done")) if isinstance(obj, dict) else False
        usage = _usage_from(obj)
        finish = obj.get("done_reason") if isinstance(obj, dict) else None

        if text:
            return StreamEvent(kind="text", text=text, usage=usage, finish_reason=finish, raw=data)
        if done:
            return StreamEvent(kind="done", usage=usage, finish_reason=finish, raw=data)
        if usage is not None:
            return StreamEvent(kind="usage", usage=usage, raw=data)
        return StreamEvent(kind="text", text="", raw=data)

    async def health(
        self,
        *,
        base_url: str,
        api_key: str | None,
        extra: dict[str, Any],
        timeout_ms: int,
    ) -> tuple[bool, str | None]:
        from .openai_adapter import probe_http

        # /api/tags 是 Ollama 的模型列表，轻量且不需要模型已加载
        return await probe_http(
            base_url=base_url,
            api_key=api_key,
            extra=extra,
            timeout_ms=timeout_ms,
            path="/api/tags",
            accept_statuses=(200,),
        )

    async def list_models(
        self,
        *,
        base_url: str,
        api_key: str | None,
        extra: dict[str, Any],
        timeout_ms: int,
    ) -> tuple[list[str], str | None]:
        """Ollama 的模型清单在 `/api/tags`（返回 `models[].name`），不是 OpenAI 的 `/models`。"""
        from .openai_adapter import fetch_model_ids

        return await fetch_model_ids(
            base_url=base_url, api_key=api_key, extra=extra,
            timeout_ms=timeout_ms, path="/api/tags",
        )

    async def probe_tools(
        self,
        *,
        base_url: str,
        api_key: str | None,
        extra: dict[str, Any],
        timeout_ms: int,
        upstream_model: str,
    ) -> tuple[bool | None, str | None]:
        """Ollama 的函数调用走自己的 `/api/chat` 协议（`tools` 结构也不同），
        用 OpenAI 那套探测会得出**错误结论**（把「协议不同」当成「不支持」）。

        所以这里如实返回「无法判定」，而不是猜一个——猜错的代价是选型时被误导。
        """
        return None, "ollama 适配器暂不支持函数调用能力探测（协议与 OpenAI 不同）"


def _to_ollama_messages(messages: list[Any]) -> list[dict[str, Any]]:
    """OpenAI messages → Ollama messages。

    差异点：Ollama 的 role 只有 system/user/assistant/tool；
    多模态内容数组要拍平成文本（图片走 images 字段，本轮不支持，明确丢弃并可由上层告警）。
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        if role not in ("system", "user", "assistant", "tool"):
            role = "user"
        content = msg.get("content")
        if isinstance(content, list):
            parts = [
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            content = "".join(parts)
        entry: dict[str, Any] = {"role": role, "content": content if isinstance(content, str) else ""}
        if msg.get("tool_calls"):
            entry["tool_calls"] = msg["tool_calls"]
        out.append(entry)
    return out


def _usage_from(obj: Any) -> Usage | None:
    if not isinstance(obj, dict):
        return None
    prompt = int(obj.get("prompt_eval_count") or 0)
    completion = int(obj.get("eval_count") or 0)
    if prompt == 0 and completion == 0:
        return None
    return Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion)


__all__ = ["NDJSONFramer", "OllamaAdapter"]
