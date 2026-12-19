"""模型能力探测：对话 / 流式 / 工具 / 推理 / JSON / 视觉。

每个探测项都发一次最小真实请求，结论分三态：

- supported   ：上游按契约返回了预期结构
- unsupported ：上游明确拒绝（400/404/422）或接受但返回结构不符合预期
- unknown     ：鉴权/额度/限流/网络/服务异常等，无法判断模型能力本身

探测结果存成一份 JSON（gw_model.capabilities_json），不覆盖健康状态：
「上游服务活着」不等于「这个模型具备某项能力」。
"""

from __future__ import annotations

import base64
import json
import re
import time
from typing import Any

import httpx

from ..adapters import get as get_adapter
from ..store.common import now_iso
from ..store.models import ModelView, Provider

SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
UNKNOWN = "unknown"

CAPABILITY_KEYS = ("chat", "stream", "tools", "tools_auto", "reasoning", "json", "vision")

# 探测是轻量的，但推理模型生成思考内容可能偏慢，给 20 秒上限
_PROBE_TIMEOUT_MS = 20_000

# 1x1 透明 PNG，用于验证上游是否接受图片输入协议
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

_TOOL_PROBE_FUNCTION = {
    "name": "ping_probe",
    "description": "Called to prove the model can use tools. Return pong.",
    "parameters": {
        "type": "object",
        "properties": {"message": {"type": "string", "description": "pong"}},
    },
}


def _brief(text: str, limit: int = 240) -> str:
    compact = " ".join((text or "").split())
    return compact[:limit]


def _entry(status: str, detail: str | None = None) -> dict[str, Any]:
    return {"status": status, "detail": _brief(detail) if detail else None}


def _http_failure(status: int, text: str) -> dict[str, Any]:
    snippet = _brief(text)
    if status in (400, 404, 405, 422):
        return _entry(UNSUPPORTED, f"HTTP {status}：{snippet}")
    if status in (401, 403, 429):
        return _entry(UNKNOWN, f"HTTP {status}（凭据/额度/限流，无法判定）：{snippet}")
    if status >= 500:
        return _entry(UNKNOWN, f"HTTP {status}（上游异常，无法判定）：{snippet}")
    return _entry(UNKNOWN, f"HTTP {status}：{snippet}")


def _message_of(payload: Any) -> dict[str, Any] | None:
    """取 OpenAI Chat Completions 或 Ollama 返回里的第一条 message。"""
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict) and isinstance(first.get("message"), dict):
            return first["message"]
    message = payload.get("message")
    return message if isinstance(message, dict) else None


def _has_error_payload(payload: Any) -> str | None:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or err)
        if isinstance(err, str) and err:
            return err
    return None


def _httpx_timeout(prepared) -> httpx.Timeout:  # type: ignore[no-untyped-def]
    return httpx.Timeout(
        connect=max(0.5, prepared.connect_ms / 1000),
        read=max(1.0, prepared.timeout_ms / 1000),
        write=max(1.0, prepared.timeout_ms / 1000),
        pool=max(0.5, prepared.connect_ms / 1000),
    )


def _prepare(
    adapter,
    provider: Provider,
    record: ModelView,
    payload: dict[str, Any],
    *,
    stream: bool,
    timeout_ms: int,
):  # type: ignore[no-untyped-def]
    return adapter.prepare_chat(
        base_url=provider.base_url,
        api_key=provider.api_key,
        payload=payload,
        upstream_model=record.upstream_model,
        stream=stream,
        extra=provider.extra,
        timeout_ms=timeout_ms,
        connect_ms=min(provider.connect_ms or 10_000, timeout_ms),
    )


async def _post_json(
    client: httpx.AsyncClient,
    adapter,
    provider: Provider,
    record: ModelView,
    payload: dict[str, Any],
    *,
    timeout_ms: int,
) -> tuple[int | None, Any, dict[str, Any] | None]:
    """返回 (status, parsed_json, 失败结论)；失败结论非空时调用方直接使用。"""
    prepared = _prepare(adapter, provider, record, payload, stream=False, timeout_ms=timeout_ms)
    try:
        response = await client.post(
            prepared.url,
            headers=prepared.headers,
            json=prepared.body,
            timeout=_httpx_timeout(prepared),
        )
    except httpx.TimeoutException as exc:
        return None, None, _entry(UNKNOWN, f"请求超时（{timeout_ms}ms）：{exc}")
    except httpx.HTTPError as exc:
        return None, None, _entry(UNKNOWN, f"网络错误：{type(exc).__name__}: {exc}")
    if response.status_code >= 400:
        return response.status_code, None, _http_failure(response.status_code, response.text)
    try:
        data = response.json()
    except ValueError:
        return response.status_code, None, _entry(
            UNKNOWN, f"HTTP {response.status_code} 但响应不是 JSON：{_brief(response.text)}"
        )
    return response.status_code, data, None


async def _probe_chat(
    client: httpx.AsyncClient, adapter, provider: Provider, record: ModelView, timeout_ms: int
) -> dict[str, Any]:
    _, data, failure = await _post_json(
        client,
        adapter,
        provider,
        record,
        {
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 8,
        },
        timeout_ms=timeout_ms,
    )
    if failure is not None:
        return failure
    error = _has_error_payload(data)
    if error:
        return _entry(UNKNOWN, f"HTTP 200 但响应体带 error：{error}")
    if _message_of(data) is not None or (
        isinstance(data, dict) and isinstance(data.get("choices"), list) and data["choices"]
    ):
        return _entry(SUPPORTED)
    return _entry(UNKNOWN, "HTTP 200 但响应缺少 choices[0].message")


async def _probe_stream(
    client: httpx.AsyncClient, adapter, provider: Provider, record: ModelView, timeout_ms: int
) -> dict[str, Any]:
    prepared = _prepare(
        adapter,
        provider,
        record,
        {"messages": [{"role": "user", "content": "ping"}], "max_tokens": 8, "stream": True},
        stream=True,
        timeout_ms=timeout_ms,
    )
    try:
        async with client.stream(
            "POST",
            prepared.url,
            headers=prepared.headers,
            json=prepared.body,
            timeout=_httpx_timeout(prepared),
        ) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", "ignore")
                return _http_failure(response.status_code, body)
            if response.status_code != 200:
                return _entry(UNKNOWN, f"HTTP {response.status_code}")
            async for chunk in response.aiter_bytes():
                if chunk and chunk.strip():
                    if b'"error"' in chunk[:400]:
                        text = chunk.decode("utf-8", "ignore")
                        return _entry(UNKNOWN, f"流首包包含 error：{_brief(text)}")
                    return _entry(SUPPORTED)
            return _entry(UNKNOWN, "HTTP 200 但流没有返回任何数据")
    except httpx.TimeoutException as exc:
        return _entry(UNKNOWN, f"流式请求超时（{timeout_ms}ms）：{exc}")
    except httpx.HTTPError as exc:
        return _entry(UNKNOWN, f"流式网络错误：{type(exc).__name__}: {exc}")


async def _probe_tools_forced(
    adapter, provider: Provider, record: ModelView, timeout_ms: int
) -> dict[str, Any]:
    probe = getattr(adapter, "probe_tools", None)
    if probe is None:
        return _entry(UNKNOWN, f"适配器 {provider.plugin} 不支持函数调用能力探测")
    try:
        supported, detail = await probe(
            base_url=provider.base_url,
            api_key=provider.api_key,
            extra=provider.extra,
            timeout_ms=timeout_ms,
            upstream_model=record.upstream_model,
        )
    except Exception as exc:  # noqa: BLE001 - 探测要把任何异常变成结论
        return _entry(UNKNOWN, f"{type(exc).__name__}: {exc}")
    if supported is True:
        return _entry(SUPPORTED, detail)
    if supported is False:
        return _entry(UNSUPPORTED, detail)
    return _entry(UNKNOWN, detail or "无法判定")


async def _probe_tools_auto(
    client: httpx.AsyncClient, adapter, provider: Provider, record: ModelView, timeout_ms: int
) -> dict[str, Any]:
    if provider.plugin == "ollama" and not provider.extra.get("supports_tools"):
        return _entry(UNKNOWN, "Ollama 需在供应商 extra 开启 supports_tools 后才能探测工具调用")
    _, data, failure = await _post_json(
        client,
        adapter,
        provider,
        record,
        {
            "messages": [{"role": "user", "content": "请调用 ping_probe 工具，参数 message 填 pong。"}],
            "tools": [{"type": "function", "function": _TOOL_PROBE_FUNCTION}],
            "tool_choice": "auto",
            "max_tokens": 64,
        },
        timeout_ms=timeout_ms,
    )
    if failure is not None:
        return failure
    error = _has_error_payload(data)
    if error:
        return _entry(UNKNOWN, f"HTTP 200 但响应体带 error：{error}")
    message = _message_of(data) or {}
    calls = message.get("tool_calls")
    if isinstance(calls, list) and calls:
        return _entry(SUPPORTED, "模型在 tool_choice=auto 下返回了 tool_calls")
    return _entry(UNKNOWN, "接口接受 tools 参数，但模型未选择调用工具，无法判定自动选择能力")


def _reasoning_payload(record: ModelView) -> tuple[dict[str, Any], bool, bool]:
    """返回 (请求体, 是否显式要求思考, 是否使用 max_completion_tokens)。"""
    model = str(record.upstream_model or "").lower()
    payload: dict[str, Any] = {
        "messages": [
            {"role": "user", "content": "请逐步思考后只回答结果：17 + 25 等于多少？"}
        ]
    }
    asked = False
    completion_field = False
    if re.search(r"qwen3|qwen-3", model):
        payload["enable_thinking"] = True
        asked = True
    elif re.search(r"glm-(4\.[5-9]|5)", model):
        payload["thinking"] = {"type": "enabled"}
        asked = True
    elif re.match(r"^(o1|o3|o4|gpt-5)", model):
        payload["reasoning_effort"] = "medium"
        asked = True
        completion_field = True
    elif "reasoner" in model or "thinking" in model:
        asked = True
    if completion_field:
        payload["max_completion_tokens"] = 128
    else:
        payload["max_tokens"] = 128
    return payload, asked, completion_field


def _reasoning_text(data: Any) -> str:
    message = _message_of(data) or {}
    candidates: list[Any] = [message, data]
    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        for key in ("reasoning_content", "reasoning", "thinking"):
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


async def _probe_reasoning(
    client: httpx.AsyncClient, adapter, provider: Provider, record: ModelView, timeout_ms: int
) -> dict[str, Any]:
    payload, asked, _ = _reasoning_payload(record)
    _, data, failure = await _post_json(
        client, adapter, provider, record, payload, timeout_ms=timeout_ms
    )
    if failure is not None:
        return failure
    error = _has_error_payload(data)
    if error:
        return _entry(UNKNOWN, f"HTTP 200 但响应体带 error：{error}")
    thought = _reasoning_text(data)
    if thought:
        return _entry(SUPPORTED, f"返回思考内容（{len(thought)} 字符）")
    if asked:
        return _entry(UNSUPPORTED, "已显式要求开启思考，但响应未返回 reasoning_content / reasoning / thinking")
    return _entry(UNKNOWN, "响应未返回思考字段（可能不支持，或需要模型专属参数开启）")


async def _probe_json(
    client: httpx.AsyncClient, adapter, provider: Provider, record: ModelView, timeout_ms: int
) -> dict[str, Any]:
    if provider.plugin == "ollama" and not provider.extra.get("supports_json_mode"):
        return _entry(UNKNOWN, "Ollama 需在供应商 extra 开启 supports_json_mode 后才能探测 JSON 输出")
    _, data, failure = await _post_json(
        client,
        adapter,
        provider,
        record,
        {
            "messages": [
                {"role": "system", "content": "只输出一个合法 JSON 对象，不要输出解释或 Markdown。"},
                {"role": "user", "content": '返回 {"ok": true}'},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 48,
        },
        timeout_ms=timeout_ms,
    )
    if failure is not None:
        return failure
    error = _has_error_payload(data)
    if error:
        return _entry(UNKNOWN, f"HTTP 200 但响应体带 error：{error}")
    message = _message_of(data) or {}
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        return _entry(UNKNOWN, "HTTP 200 但响应没有文本内容，无法验证 JSON 输出")
    try:
        json.loads(content)
    except ValueError:
        return _entry(UNSUPPORTED, f"请求 JSON 模式后响应仍不是合法 JSON：{_brief(content)}")
    return _entry(SUPPORTED)


async def _probe_vision(
    client: httpx.AsyncClient, adapter, provider: Provider, record: ModelView, timeout_ms: int
) -> dict[str, Any]:
    if provider.plugin == "ollama":
        return _entry(UNKNOWN, "Ollama 适配器当前不转发图片消息，无法探测视觉能力")
    data_url = "data:image/png;base64," + base64.b64encode(_TINY_PNG).decode("ascii")
    _, data, failure = await _post_json(
        client,
        adapter,
        provider,
        record,
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "这张图片是什么颜色？只回答颜色。"},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            "max_tokens": 8,
        },
        timeout_ms=timeout_ms,
    )
    if failure is not None:
        return failure
    error = _has_error_payload(data)
    if error:
        return _entry(UNKNOWN, f"HTTP 200 但响应体带 error：{error}")
    if _message_of(data) is not None or (
        isinstance(data, dict) and isinstance(data.get("choices"), list) and data["choices"]
    ):
        return _entry(SUPPORTED)
    return _entry(UNKNOWN, "HTTP 200 但响应缺少 choices[0].message")


async def probe_model_capabilities(
    provider: Provider,
    record: ModelView,
    *,
    adapter=None,
    client: httpx.AsyncClient | None = None,
    timeout_ms: int | None = None,
) -> dict[str, Any]:
    """对单个模型执行完整能力探测，返回可落库的结果对象。

    `client` / `adapter` / `timeout_ms` 可注入，便于单测走 MockTransport。
    """
    adapter = adapter or get_adapter(provider.plugin)
    probe_timeout = timeout_ms or max(
        2_000, min(int(provider.timeout_ms or _PROBE_TIMEOUT_MS), _PROBE_TIMEOUT_MS)
    )
    owns_client = client is None
    http = client or httpx.AsyncClient(follow_redirects=False)
    results: dict[str, dict[str, Any]] = {}
    try:
        probes = (
            ("chat", lambda: _probe_chat(http, adapter, provider, record, probe_timeout)),
            ("stream", lambda: _probe_stream(http, adapter, provider, record, probe_timeout)),
            ("tools", lambda: _probe_tools_forced(adapter, provider, record, probe_timeout)),
            ("tools_auto", lambda: _probe_tools_auto(http, adapter, provider, record, probe_timeout)),
            ("reasoning", lambda: _probe_reasoning(http, adapter, provider, record, probe_timeout)),
            ("json", lambda: _probe_json(http, adapter, provider, record, probe_timeout)),
            ("vision", lambda: _probe_vision(http, adapter, provider, record, probe_timeout)),
        )
        for key, runner in probes:
            started = time.monotonic()
            try:
                result = await runner()
            except Exception as exc:  # noqa: BLE001 - 单项异常不影响其它能力探测
                result = _entry(UNKNOWN, f"{type(exc).__name__}: {exc}")
            result["latencyMs"] = int((time.monotonic() - started) * 1000)
            results[key] = result
    finally:
        if owns_client:
            await http.aclose()
    return {"probedAt": now_iso(), "results": results}


__all__ = [
    "CAPABILITY_KEYS",
    "SUPPORTED",
    "UNSUPPORTED",
    "UNKNOWN",
    "probe_model_capabilities",
]
