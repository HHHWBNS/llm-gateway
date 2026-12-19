"""OpenAI 兼容适配器（也作为 DeepSeek 的基类）。

覆盖范围：任何说 OpenAI `/v1/chat/completions` 的上游 —— OpenAI、DeepSeek、
Moonshot、通义、vLLM、one-api、new-api 等。差异用子类覆写默认值即可。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from .base import AdapterError, PreparedRequest, SSEFramer, StreamEvent, Usage

# 上游不认识的字段要剔掉，否则部分严格实现会 400
_PASSTHROUGH_KEYS = (
    "messages",
    "temperature",
    "top_p",
    "n",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "logit_bias",
    "user",
    "seed",
    "response_format",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "reasoning_effort",
    # 思考开关：不同上游使用不同字段（Qwen 系 enable_thinking，GLM 系 thinking）。
    # 调用方（如 agent-backend-ts）会按模型名注入，不能吞掉，否则深度思考开关失效。
    "enable_thinking",
    "thinking",
    "logprobs",
    "top_logprobs",
)

_QWEN3_MODEL = re.compile(r"qwen3|qwen-3")
_GLM_MODEL = re.compile(r"glm-(4\.[5-9]|5)")
_GLM5_MODEL = re.compile(r"glm-5")


def _normalize_thinking_fields(body: dict[str, Any], upstream_model: str) -> None:
    """按上游**真实模型族**归一思考开关字段。

    调用方（如 agent-backend-ts）按自己配置的对外模型名注入参数，而网关的对外名
    可以映射到另一家上游（例如对外 `qwen3.8-max` → 上游 `glm-5.4`）。如果原样透传，
    上游会因字段不认识或取值受限直接 400：

    - Qwen3 系只认布尔 `enable_thinking`：把 `thinking.type` 翻成布尔；
    - GLM 系只认 `thinking.type`：把 `enable_thinking` 翻过去；
      GLM-5 目前不允许关闭思考，带关闭语义的字段直接丢弃（走默认开启）；
    - 其它模型保持原样透传，不做猜测。
    """
    model = (upstream_model or "").lower()
    if _QWEN3_MODEL.search(model):
        thinking = body.get("thinking")
        if isinstance(thinking, dict):
            kind = str(thinking.get("type") or "").lower()
            if "enable_thinking" not in body and kind in ("enabled", "disabled"):
                body["enable_thinking"] = kind == "enabled"
            body.pop("thinking", None)
        return
    if _GLM_MODEL.search(model):
        if "enable_thinking" in body:
            enabled = bool(body.pop("enable_thinking"))
            body["thinking"] = {"type": "enabled"} if enabled else {"type": "disabled"}
        if _GLM5_MODEL.search(model):
            thinking = body.get("thinking")
            if isinstance(thinking, dict) and str(thinking.get("type") or "").lower() in (
                "disabled",
                "none",
            ):
                body.pop("thinking", None)
        return


class OpenAIAdapter:
    key = "openai"
    display_name = "OpenAI 兼容"
    default_base_url = "https://api.openai.com/v1"
    requires_api_key = True
    frame_kind = "sse"

    # ------------------------------------------------------------------ #
    def build_headers(self, api_key: str | None, extra: dict[str, Any]) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        custom = extra.get("headers")
        if isinstance(custom, dict):
            headers.update({str(k): str(v) for k, v in custom.items()})
        org = extra.get("organization")
        if org:
            headers["OpenAI-Organization"] = str(org)
        return headers

    def endpoint(self, base_url: str) -> str:
        base = (base_url or self.default_base_url).rstrip("/")
        # 允许 base_url 已经带了 /chat/completions（管理员可能整条粘贴）
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def build_body(
        self,
        payload: dict[str, Any],
        upstream_model: str,
        stream: bool,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": upstream_model}
        for key in _PASSTHROUGH_KEYS:
            if key in payload and payload[key] is not None:
                body[key] = payload[key]
        if payload.get("max_tokens") is not None:
            body["max_tokens"] = payload["max_tokens"]
        if payload.get("max_completion_tokens") is not None:
            body["max_completion_tokens"] = payload["max_completion_tokens"]
        if stream:
            body["stream"] = True
            # 只取 usage：不注入该字段部分上游不回 usage，记账会退化成估算
            body["stream_options"] = {"include_usage": True}
        # 插件级默认值（不覆盖客户端显式传入的）
        for key, value in (extra.get("default_body") or {}).items():
            body.setdefault(key, value)
        _normalize_thinking_fields(body, upstream_model)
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

    # ------------------------------------------------------------------ #
    def make_framer(self) -> SSEFramer:
        return SSEFramer()

    async def parse_non_stream_usage(self, body: dict[str, Any]) -> Usage | None:
        return extract_usage(body)

    def parse_stream_chunk(self, data: str) -> StreamEvent:
        """解析一个 SSE data 负载（不解析 event 名，OpenAI 只用 data）。"""
        if not data or data == "[DONE]":
            return StreamEvent(kind="done", raw=data)
        try:
            obj = json.loads(data)
        except (TypeError, ValueError) as exc:
            raise AdapterError(f"上游 SSE data 不是合法 JSON：{exc}", retriable=True) from exc
        if isinstance(obj, dict) and obj.get("error"):
            err = obj["error"]
            message = err.get("message") if isinstance(err, dict) else str(err)
            return StreamEvent(kind="error", raw=data, error=message or "上游返回 error 字段")

        usage = extract_usage(obj)
        if usage is not None and not choices_have_content(obj):
            return StreamEvent(kind="usage", usage=usage, raw=data)

        text = extract_delta_text(obj)
        finish = extract_finish_reason(obj)
        if text:
            event = StreamEvent(kind="text", text=text, finish_reason=finish, usage=usage, raw=data)
            return event
        if finish:
            return StreamEvent(kind="done", finish_reason=finish, usage=usage, raw=data)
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
        """探活：优先 /models。

        401/403 也算「上游活着」——网络与地址是通的，只是凭据不对，
        这属于配置问题而不是可用性问题，运维需要看到不同的结论。
        """
        return await probe_http(
            base_url=base_url,
            api_key=api_key,
            extra=extra,
            timeout_ms=timeout_ms,
            path="/models",
            accept_statuses=(200, 401, 403),
        )

    async def list_models(
        self,
        *,
        base_url: str,
        api_key: str | None,
        extra: dict[str, Any],
        timeout_ms: int,
    ) -> tuple[list[str], str | None]:
        """列出上游有哪些模型 ID。

        **为什么让适配器自己实现**：这个端点每个上游都不一样 ——
        OpenAI 兼容是 `GET /models`（`data[].id`），Ollama 是 `GET /api/tags`
        （`models[].name`）。让控制台去拼 URL 等于把每家差异散到前端。
        """
        return await fetch_model_ids(
            base_url=base_url, api_key=api_key, extra=extra,
            timeout_ms=timeout_ms, path="/models",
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
        """探测该上游模型能不能用于**强制函数调用**（见 `probe_tool_choice`）。"""
        return await probe_tool_choice(
            url=self.endpoint(base_url),
            api_key=api_key,
            extra=extra,
            timeout_ms=timeout_ms,
            upstream_model=upstream_model,
        )


# --------------------------------------------------------------------------- #
# 解析工具（DeepSeek / OpenAI 共用）
# --------------------------------------------------------------------------- #
def extract_usage(obj: Any) -> Usage | None:
    if not isinstance(obj, dict):
        return None
    raw = obj.get("usage")
    if not isinstance(raw, dict):
        # 有些实现把 usage 放在 message 里
        message = obj.get("message")
        if isinstance(message, dict) and isinstance(message.get("usage"), dict):
            raw = message["usage"]
        else:
            return None
    prompt = int(raw.get("prompt_tokens") or raw.get("input_tokens") or 0)
    completion = int(raw.get("completion_tokens") or raw.get("output_tokens") or 0)
    total = int(raw.get("total_tokens") or (prompt + completion))
    if prompt == 0 and completion == 0 and total == 0:
        return None
    return Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)


def extract_delta_text(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    parts: list[str] = []
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict):
            content = delta.get("content")
            if isinstance(content, str):
                parts.append(content)
            reasoning = delta.get("reasoning_content")
            if isinstance(reasoning, str):
                # 推理内容不计入正文，但要计入 token 估算
                parts.append(reasoning)
        message = choice.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            parts.append(message["content"])
    return "".join(parts)


def extract_finish_reason(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return None
    choices = obj.get("choices")
    if not isinstance(choices, list):
        return None
    for choice in choices:
        if isinstance(choice, dict) and choice.get("finish_reason"):
            return str(choice["finish_reason"])
    return None


def choices_have_content(obj: Any) -> bool:
    return bool(extract_delta_text(obj))


def extract_model_ids(payload: Any) -> list[str]:
    """从各种「模型清单」响应里把模型 ID 抠出来。

    兼容三种常见形状，少一种就有一类上游拉不出清单：
      · OpenAI 兼容：`{"data": [{"id": "..."}]}`
      · Ollama：`{"models": [{"name": "..."}]}`
      · 极简实现：直接给一个字符串数组 `["a", "b"]`
    """
    if isinstance(payload, dict):
        for key in ("data", "models"):
            items = payload.get(key)
            if isinstance(items, list):
                out: list[str] = []
                for item in items:
                    if isinstance(item, str):
                        out.append(item)
                    elif isinstance(item, dict):
                        name = item.get("id") or item.get("name") or item.get("model")
                        if name:
                            out.append(str(name))
                if out:
                    return out
        return []
    if isinstance(payload, list):
        return [str(item) if not isinstance(item, dict)
                else str(item.get("id") or item.get("name") or "") for item in payload]
    return []


async def fetch_model_ids(
    *,
    base_url: str,
    api_key: str | None,
    extra: dict[str, Any],
    timeout_ms: int,
    path: str,
) -> tuple[list[str], str | None]:
    """GET 上游的模型清单端点，返回 (去重后的模型 ID 列表, 错误信息)。

    错误信息是给人看的：控制台会原样显示，所以这里把「HTTP 404」这类
    最常见的失败翻译成可行动的提示，而不是丢一个状态码让用户猜。
    """
    import httpx

    url = base_url.rstrip("/") + path
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    custom = extra.get("headers")
    if isinstance(custom, dict):
        headers.update({str(k): str(v) for k, v in custom.items()})
    try:
        async with httpx.AsyncClient(timeout=timeout_ms / 1000) as client:
            resp = await client.get(url, headers=headers)
    except Exception as exc:  # noqa: BLE001
        return [], f"连不上 {url}：{type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        hint = ""
        if resp.status_code in (401, 403):
            hint = "（地址通，但密钥不对或没有权限）"
        elif resp.status_code == 404:
            hint = "（这个上游没有模型清单端点；可以手工填模型名，不影响对话调用）"
        return [], f"HTTP {resp.status_code} {hint}: {resp.text[:160]}"
    try:
        payload = resp.json()
    except ValueError:
        return [], f"{url} 的响应不是 JSON（前 160 字）：{resp.text[:160]}"
    ids = list(dict.fromkeys(extract_model_ids(payload)))
    if not ids:
        return [], f"{url} 返回了 200，但里面没有可识别的模型 ID（响应：{str(payload)[:160]}）"
    return ids, None


async def probe_http(
    *,
    base_url: str,
    api_key: str | None,
    extra: dict[str, Any],
    timeout_ms: int,
    path: str,
    accept_statuses: tuple[int, ...],
) -> tuple[bool, str | None]:
    """发一个轻量 GET 探活。用标准库 httpx（项目已依赖）。"""
    import httpx

    url = base_url.rstrip("/") + path
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    custom = extra.get("headers")
    if isinstance(custom, dict):
        headers.update({str(k): str(v) for k, v in custom.items()})
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout_ms / 1000) as client:
            resp = await client.get(url, headers=headers)
    except Exception as exc:  # noqa: BLE001 - 探活要把任何异常变成结论
        return False, f"{type(exc).__name__}: {exc}"[:255]
    elapsed = int((time.monotonic() - started) * 1000)
    if resp.status_code in accept_statuses:
        return True, None
    return False, f"HTTP {resp.status_code}（{elapsed}ms）: {resp.text[:120]}"


# 探测用的函数定义：字段极少，避免上游因为 schema 复杂而拒绝
_TOOL_PROBE_FUNCTION = {
    "name": "report_probe",
    "description": "上报探测结果",
    "parameters": {
        "type": "object",
        "properties": {"ok": {"type": "boolean", "description": "收到探测即回 true"}},
        "required": ["ok"],
    },
}


async def probe_tool_choice(
    *,
    url: str,
    api_key: str | None,
    extra: dict[str, Any],
    timeout_ms: int,
    upstream_model: str,
) -> tuple[bool | None, str | None]:
    """探测上游模型是否接受**强制函数调用**，返回 `(结论, 说明)`。

    结论三态，**必须区分**：

    - `True`  —— 200 且响应里带 `tool_calls`：调用方能按函数调用解析出结构化结果；
    - `False` —— 上游明确拒绝该参数（400/422），或接受了却没按约定返回 `tool_calls`；
    - `None`  —— 无法判定（凭据、额度、网络问题）—— 这是**上游的问题不是模型的问题**，
      不能记成「不支持」，否则会误导选型。

    **为什么单独立这个探测**：健康检查只证明「上游活着、模型能对话」，但调用方
    （如 erp-agent）每一次结构化调用都强制走函数调用。很多模型能正常聊天却拒绝
    `tool_choice`，同一家的不同型号也不一样（实测：`deepseek-chat` 支持，
    `deepseek-flash` / `deepseek-v4-pro` 报 "Thinking mode does not support this
    tool_choice"；百炼侧 `qwen3.8-27b` 支持，`qwen3.8-flash` / `qwen3.8-max` 报
    "The tool_choice parameter does not..."）。没有这一步，这类模型会在业务第一次
    真调用时才炸，且表现是「静默降级回直连」——最难查的一种。
    """
    import httpx

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    custom = extra.get("headers")
    if isinstance(custom, dict):
        headers.update({str(k): str(v) for k, v in custom.items()})

    body = {
        "model": upstream_model,
        "messages": [{"role": "user", "content": "调用工具上报 ok=true"}],
        "max_tokens": 64,
        "tools": [{"type": "function", "function": _TOOL_PROBE_FUNCTION}],
        "tool_choice": {"type": "function", "function": {"name": _TOOL_PROBE_FUNCTION["name"]}},
    }
    try:
        async with httpx.AsyncClient(timeout=timeout_ms / 1000) as client:
            resp = await client.post(url, headers=headers, json=body)
    except Exception as exc:  # noqa: BLE001 - 探测要把任何异常变成结论
        return None, f"连不上 {url}：{type(exc).__name__}: {exc}"[:255]

    if resp.status_code in (401, 403, 429):
        return None, (
            f"HTTP {resp.status_code}（凭据或额度问题，无法判定能力）：{_probe_error_text(resp)}"
        )[:255]
    if resp.status_code != 200:
        return False, f"上游拒绝强制函数调用（HTTP {resp.status_code}）：{_probe_error_text(resp)}"[:255]

    try:
        payload = resp.json()
    except ValueError:
        return None, f"HTTP 200 但响应不是 JSON：{resp.text[:120]}"
    choices = payload.get("choices") or []
    calls = (choices[0].get("message") or {}).get("tool_calls") if choices else None
    if calls:
        return True, None
    return False, "上游接受了 tool_choice 但没返回 tool_calls（按函数调用解析会失败）"


def _probe_error_text(resp: Any) -> str:
    """把上游的错误体压成一句人话。"""
    try:
        payload = resp.json()
    except ValueError:
        return resp.text[:160]
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])[:160]
        if isinstance(error, str):
            return error[:160]
        if payload.get("message"):
            return str(payload["message"])[:160]
    return str(payload)[:160]

