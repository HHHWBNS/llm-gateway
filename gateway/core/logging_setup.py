# -*- coding: utf-8 -*-
"""结构化日志 + 请求标识注入（手册 01 §1.5.2、02 §2.4.1、ADR-0004 的补偿控制）。

## 为什么要有这个模块

网关是**独立进程**（ADR-0004）：erp-agent 调它、它再调上游模型。出问题时"一次请求到底
发生了什么"要横跨两个进程——没有统一的结构化日志与同一个 `trace_id`，排查就得靠时间戳对齐，
而时间戳对齐在并发下根本对不上。

三件事：

1. **日志是 JSON**：字段固定（`ts/level/trace_id/logger/message` + 额外键），机器可读，
   能直接被 `jq`/日志系统吃掉；
2. **`trace_id` 走 ContextVar**：请求进来时设一次，该请求内所有日志行自动带上——
   不用每个 `logger.info` 手动传参（漏一处就是一个盲区）；
3. **可以接收上游传进来的标识**：erp-agent 有自己的 `trace_id`，它通过 `X-Trace-Id`
   传进来；网关优先用它，这样**两侧同一个标识**（`normalize_incoming` 做白名单校验，
   不盲信客户端给的字符串——日志字段是要落盘的，脏字符会污染整条链）。

字段与 erp-agent 的 `app/observability/_formatters.py` **刻意保持一致**：两侧日志进同一套
检索/看板时不需要写两套解析。两个进程各自实现一份是有意的——它们是独立部署单元，
共用一个库会把部署耦合回去。
"""

from __future__ import annotations

import json
import logging
import re
import sys
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "TRACE_HEADER",
    "JsonFormatter",
    "bind_trace_id",
    "configure_logging",
    "current_trace_id",
    "normalize_incoming",
    "reset_trace_id",
    "resolve_request_trace",
    "trace_context_middleware",
]

#: erp-agent 用这个请求头把自己那侧的标识传进来（两侧约定，写在 README 与 runbook 里）。
TRACE_HEADER = "X-Trace-Id"

#: 允许的字符与长度：客户端给的东西**不能原样落进日志**（换行/控制字符会伪造日志行）。
#: 生成侧的标识是 32 位 hex，这里放宽到"常见标识形态"，够兼容别家的 request-id。
_TRACE_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")

_TRACE: ContextVar[str] = ContextVar("gw_trace_id", default="")

#: 与 erp-agent 侧同名：格式化器注入的键（避免与 LogRecord 保留属性撞名）
_EXTRA_KEYS = ("log_module",)


def current_trace_id() -> str:
    """当前请求的标识；不在请求作用域内返回空串（合法状态，不是错误）。"""
    return _TRACE.get()


def bind_trace_id(value: str) -> None:
    """把标识绑进当前上下文。**空值不绑**：宁可没有，也不要一个空字符串冒充标识。"""
    if value:
        _TRACE.set(value)


def reset_trace_id() -> None:
    """清掉当前上下文的标识（请求结束时调，避免同线程的下一个请求继承上一个标识）。"""
    _TRACE.set("")


def normalize_incoming(value: object) -> str:
    """校验上游传来的标识；**不合规就丢掉**（返回空串，由调用方生成新的）。

    为什么必须校验：这个值会进日志与数据库。允许任意字符串等于允许别人往我们的日志里
    写换行、控制字符甚至伪造的 JSON——那种"日志里有但没人看出来"的污染最难查。
    """
    text = str(value or "").strip()
    return text if _TRACE_PATTERN.match(text) else ""


class JsonFormatter(logging.Formatter):
    """一行一个 JSON。字段名与 erp-agent 侧保持一致。"""

    def __init__(self, *, service: str = "llm-gateway") -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).astimezone().isoformat(),
            "level": record.levelname,
            "service": self._service,
            "logger": record.name,
            "message": record.getMessage(),
            "trace_id": current_trace_id(),
        }
        for key in _EXTRA_KEYS:
            value = getattr(record, key, None)
            if value is not None:
                payload["module"] = value
                break
        payload.setdefault("module", record.name)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        # 业务自己用 extra= 传的键照单收下（去掉内部键），这样"加了字段不用改格式化器"
        for key, value in record.__dict__.items():
            if key in ("args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
                       "levelname", "levelno", "lineno", "message", "module", "msecs", "msg", "name",
                       "pathname", "process", "processName", "relativeCreated", "stack_info",
                       "thread", "threadName", "taskName") or key.startswith("_"):
                continue
            if key in payload or key in _EXTRA_KEYS:
                continue
            try:
                json.dumps(value)
            except (TypeError, ValueError):
                value = str(value)
            payload[key] = value
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO", *, service: str = "llm-gateway") -> None:
    """装配结构化日志。**幂等**：进程内多次调用不会叠出多份 handler。

    第三方库（httpx 等）压到 WARNING：它们的 INFO 会把每次连接都打出来，
    混进调用时间线就没法看"这次请求到底发生了什么"。
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service=service))
    root.addHandler(handler)
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    # uvicorn 自带 handler 且 `propagate=False`：它的启动行会绕过上面的 JSON 格式化器——
    # 容器里就会看到「JSON 日志 + 纯文本启动行」混排（P13-19 起容器实测到的）。
    # 把它的 handler 摘掉、改成向上传播，这样**所有**日志走同一条格式化路径。
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        for existing in list(uvicorn_logger.handlers):
            uvicorn_logger.removeHandler(existing)
        uvicorn_logger.propagate = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def resolve_request_trace(header_value: object) -> str:
    """决定这次请求用哪个标识：**能沿用调用方的就沿用**，否则自己生成。

    判据只有一条：合不合规（`normalize_incoming`）。合规就用——erp-agent 那侧的标识
    因此能一路串到网关的日志与 `gw_request_log`；不合规就生成新的，绝不把脏字符串落盘。
    """
    import uuid

    return normalize_incoming(header_value) or uuid.uuid4().hex


async def trace_context_middleware(request: Any, call_next: Any) -> Any:
    """给请求绑标识、在响应头回传、结束后清掉上下文。

    抽成模块级函数是为了能被直接测（起真网关需要端口与数据库，太重）；
    注册在 `main.create_app` 里，注册顺序在管理面守卫之后——
    FastAPI 的中间件**后注册的先执行**，这样连守卫返回的 404 也带标识。
    """
    trace_id = resolve_request_trace(request.headers.get(TRACE_HEADER))
    bind_trace_id(trace_id)
    request.state.trace_id = trace_id
    try:
        response = await call_next(request)
    finally:
        reset_trace_id()
    response.headers.setdefault(TRACE_HEADER, trace_id)
    return response
