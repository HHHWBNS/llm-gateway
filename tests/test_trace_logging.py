# -*- coding: utf-8 -*-
"""结构化日志与请求标识的测试（P13-18 / 手册 01 §1.5.2、02 §2.4.1、ADR-0004 补偿控制）。

要守住四件事：

1. **日志是 JSON 且字段齐**：`ts/level/service/logger/message/trace_id` 一个都不能少，
   额外字段（`extra=` 传的）也要原样进 JSON——"加了字段要改格式化器"迟早会漏；
2. **标识走 ContextVar**：请求内每一行日志自动带同一个标识，不用每个调用点手传；
3. **可以沿用上游传来的标识**：`X-Trace-Id` 合规就用它（两侧同一个标识），
   **不合规必须丢掉**（客户端给的字符串要落盘，允许任意字符等于允许伪造日志行）；
4. **装配幂等**：重复调用不会叠出多份 handler（否则每条日志打印 N 遍）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

from fastapi import Response

from gateway.core.logging_setup import (
    TRACE_HEADER,
    JsonFormatter,
    bind_trace_id,
    configure_logging,
    current_trace_id,
    normalize_incoming,
    reset_trace_id,
    trace_context_middleware,
)


def _record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="gateway.test", level=logging.INFO, pathname=__file__, lineno=1,
        msg="hello %s", args=("world",), exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_formatter_emits_json_with_required_fields() -> None:
    bind_trace_id("a" * 32)
    try:
        payload = json.loads(JsonFormatter().format(_record()))
    finally:
        reset_trace_id()

    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["service"] == "llm-gateway"
    assert payload["logger"] == "gateway.test"
    assert payload["trace_id"] == "a" * 32
    assert payload["ts"]


def test_formatter_keeps_extra_fields() -> None:
    payload = json.loads(JsonFormatter().format(_record(model="deepseek-chat", attempts=2)))

    assert payload["model"] == "deepseek-chat" and payload["attempts"] == 2


def test_formatter_marks_log_module_as_module() -> None:
    """与 erp-agent 侧同名字段：`log_module` → `module`。"""
    payload = json.loads(JsonFormatter().format(_record(log_module="stream")))

    assert payload["module"] == "stream"


def test_formatter_survives_unserializable_extras() -> None:
    """extra 里塞了不能序列化的对象时，退化成字符串而不是让日志本身报错。"""
    payload = json.loads(JsonFormatter().format(_record(obj=object())))

    assert isinstance(payload["obj"], str)


def test_trace_id_is_empty_outside_a_request() -> None:
    reset_trace_id()

    assert current_trace_id() == ""
    assert json.loads(JsonFormatter().format(_record()))["trace_id"] == ""


def test_bind_ignores_empty_value() -> None:
    bind_trace_id("keep-me")
    bind_trace_id("")
    try:
        assert current_trace_id() == "keep-me", "空值不许把已有标识冲掉"
    finally:
        reset_trace_id()


def test_normalize_accepts_reasonable_ids() -> None:
    for value in ("a" * 32, "3f2a1b4c5d6e7f80", "req-2026-09-27_001", "erp-agent:1234"):
        assert normalize_incoming(value) == value


def test_normalize_rejects_junk() -> None:
    """**不盲信客户端**：换行/空格/太短/太长一律丢掉（返回空串，由调用方生成新的）。"""
    for value in ("", "   ", "short", "has space", "line\nbreak", "x" * 65, "带有中文的标识", None, 12345):
        assert normalize_incoming(value) == "", repr(value)


def test_configure_logging_is_idempotent() -> None:
    configure_logging("INFO")
    configure_logging("INFO")

    assert len(logging.getLogger().handlers) == 1
    assert isinstance(logging.getLogger().handlers[0].formatter, JsonFormatter)


def test_configure_logging_quiets_chatty_third_parties() -> None:
    configure_logging("DEBUG")

    assert logging.getLogger("httpx").level == logging.WARNING


def test_configure_logging_takes_over_uvicorn_loggers() -> None:
    """uvicorn 自带 handler 且 propagate=False，不管它就会出现「JSON + 纯文本」混排（实测过）。"""
    uvicorn_logger = logging.getLogger("uvicorn.error")
    uvicorn_logger.handlers = [logging.NullHandler()]
    uvicorn_logger.propagate = False

    configure_logging("INFO")

    assert uvicorn_logger.handlers == []
    assert uvicorn_logger.propagate is True


def test_trace_header_name_is_the_contract() -> None:
    """两侧约定就是这一个头名；改它等于同时改两个仓库，必须显式。"""
    assert TRACE_HEADER == "X-Trace-Id"


# ------------------------------------------------------------------ 中间件


class _FakeRequest:
    """只需要 `headers` 与 `state` 两个属性——中间件不碰别的，测试就不必起真 app。"""

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
        self.state = SimpleNamespace()


def _run_middleware(header_value: str | None, *, observed: list[str]) -> object:
    headers = {TRACE_HEADER: header_value} if header_value is not None else {}

    async def call_next(_request: object) -> Response:
        observed.append(current_trace_id())          # 请求处理期间：必须已绑定
        return Response(status_code=200)

    return asyncio.run(trace_context_middleware(_FakeRequest(headers), call_next))


def test_middleware_uses_the_incoming_trace_id() -> None:
    observed: list[str] = []

    response = _run_middleware("b" * 32, observed=observed)

    assert observed == ["b" * 32], "处理期间应当已绑定调用方传来的标识"
    assert response.headers[TRACE_HEADER] == "b" * 32, "响应头要回传同一个标识（两边对得上）"


def test_middleware_generates_an_id_when_missing_or_dirty() -> None:
    for value in (None, "bad id with spaces"):
        observed: list[str] = []

        response = _run_middleware(value, observed=observed)

        generated = response.headers[TRACE_HEADER]
        assert len(generated) == 32 and generated.isalnum(), generated
        assert observed == [generated]
        assert generated != "bad id with spaces"


def test_middleware_clears_the_context_afterwards() -> None:
    _run_middleware("c" * 32, observed=[])

    assert current_trace_id() == "", "请求结束后要清掉，否则同线程的下一个请求会继承上一个标识"


def test_middleware_does_not_override_an_existing_response_header() -> None:
    """路由自己设了 X-Trace-Id 时以它为准（例如上游透传链路上的二次转发）。"""
    async def call_next(_request: object) -> Response:
        return Response(status_code=200, headers={TRACE_HEADER: "route-owned"})

    response = asyncio.run(trace_context_middleware(_FakeRequest({TRACE_HEADER: "d" * 32}), call_next))

    assert response.headers[TRACE_HEADER] == "route-owned"
