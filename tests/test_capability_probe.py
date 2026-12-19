"""统一能力探测单测：用 MockTransport 假上游覆盖各能力的三态结论。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from gateway.adapters import get as get_adapter
from gateway.core.capability_probe import probe_model_capabilities
from gateway.store.models import Provider


class _AsyncChunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


def _provider() -> Provider:
    return Provider(
        id=1,
        name="fake",
        plugin="openai",
        base_url="https://up.test/v1",
        api_key="sk-test",
        extra={},
        timeout_ms=20_000,
        connect_ms=5_000,
        max_conns=4,
        enabled=True,
        health_state="healthy",
        health_at=None,
        health_error=None,
        remark=None,
    )


def _record(model: str) -> SimpleNamespace:
    return SimpleNamespace(upstream_model=model)


def _response(request: httpx.Request, payload: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        json=payload,
        headers={"content-type": "application/json"},
    )


def _choice(message: dict) -> dict:
    return {"choices": [{"index": 0, "message": message}]}


def _make_handler(*, chat_status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")

        if body.get("stream"):
            chunks = [
                f'data: {json.dumps({"choices": [{"delta": {"content": "p"}}]})}\n\n'.encode(),
                b"data: [DONE]\n\n",
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_AsyncChunks(chunks),
            )

        content = body.get("messages", [{}])[-1].get("content")
        # 视觉：content 是数组
        if isinstance(content, list):
            return _response(request, _choice({"role": "assistant", "content": "white"}))
        # JSON 模式
        if body.get("response_format"):
            return _response(
                request, _choice({"role": "assistant", "content": '{"ok": true}'})
            )
        # 工具调用
        if body.get("tools"):
            if body.get("tool_choice") == "auto":
                return _response(
                    request,
                    _choice(
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_probe",
                                    "type": "function",
                                    "function": {
                                        "name": "ping_probe",
                                        "arguments": '{"message":"pong"}',
                                    },
                                }
                            ],
                        }
                    ),
                )
            return _response(request, _choice({"role": "assistant", "content": "pong"}))
        # 推理：显式开启思考参数时返回 reasoning_content
        if body.get("enable_thinking") or body.get("thinking"):
            return _response(
                request,
                _choice(
                    {
                        "role": "assistant",
                        "content": "42",
                        "reasoning_content": "17+25=42",
                    }
                ),
            )
        if chat_status != 200:
            return _response(request, {"error": {"message": "denied"}}, status=chat_status)
        return _response(request, _choice({"role": "assistant", "content": "pong"}))

    return handler


async def _fake_tools_probe(**_kwargs):
    return True, None


@pytest.mark.asyncio
async def test_full_capability_probe_supported() -> None:
    adapter = get_adapter("openai")
    adapter.probe_tools = _fake_tools_probe  # type: ignore[method-assign]
    client = httpx.AsyncClient(transport=httpx.MockTransport(_make_handler()))

    result = await probe_model_capabilities(
        _provider(), _record("qwen3.8-27b"), adapter=adapter, client=client
    )
    await client.aclose()

    assert set(result["results"]) == {
        "chat",
        "stream",
        "tools",
        "tools_auto",
        "reasoning",
        "json",
        "vision",
    }
    assert result["probedAt"]
    for name, entry in result["results"].items():
        assert entry["status"] == "supported", (name, entry)
        assert isinstance(entry["latencyMs"], int)


@pytest.mark.asyncio
async def test_capability_probe_distinguishes_unsupported_and_unknown() -> None:
    adapter = get_adapter("openai")

    async def no_conclusion_tools(**_kwargs):
        return None, "HTTP 403 quota"

    adapter.probe_tools = no_conclusion_tools  # type: ignore[method-assign]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if body.get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_AsyncChunks([b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n']),
            )
        if body.get("messages") and isinstance(body["messages"][-1].get("content"), list):
            return _response(request, {"error": {"message": "image unsupported"}}, status=400)
        if body.get("response_format"):
            return _response(request, _choice({"role": "assistant", "content": "not json"}))
        if body.get("messages", [{}])[-1].get("content") == "ping":
            return _response(request, {"error": {"message": "quota"}}, status=403)
        return _response(request, _choice({"role": "assistant", "content": "ok"}))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await probe_model_capabilities(
        _provider(), _record("unknown-chat-model"), adapter=adapter, client=client
    )
    await client.aclose()
    statuses = {key: entry["status"] for key, entry in result["results"].items()}

    assert statuses["chat"] == "unknown"
    assert statuses["stream"] == "supported"
    assert statuses["tools"] == "unknown"
    assert statuses["tools_auto"] == "unknown"  # 200 但未调用工具 → 未判定
    assert statuses["json"] == "unsupported"
    assert statuses["vision"] == "unsupported"
    assert statuses["reasoning"] == "unknown"  # 未知模型未返回思考字段 → 未判定


@pytest.mark.asyncio
async def test_qwen_without_reasoning_field_is_unsupported() -> None:
    adapter = get_adapter("openai")
    adapter.probe_tools = _fake_tools_probe  # type: ignore[method-assign]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if body.get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_AsyncChunks([b"data: {}\n\n"]),
            )
        if body.get("enable_thinking"):
            return _response(request, _choice({"role": "assistant", "content": "42"}))
        if body.get("response_format"):
            return _response(request, _choice({"role": "assistant", "content": "{}"}))
        if body.get("messages") and isinstance(body["messages"][-1].get("content"), list):
            return _response(request, _choice({"role": "assistant", "content": "white"}))
        if body.get("tools"):
            return _response(request, _choice({"role": "assistant", "content": "pong"}))
        return _response(request, _choice({"role": "assistant", "content": "pong"}))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await probe_model_capabilities(
        _provider(), _record("qwen3.8-27b"), adapter=adapter, client=client
    )
    await client.aclose()

    assert result["results"]["reasoning"]["status"] == "unsupported"
    assert "reasoning" in (result["results"]["reasoning"]["detail"] or "")
