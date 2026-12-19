"""OpenAI 兼容对外接口：/v1/chat/completions。

对外承诺：

- `stream=true` 时 SSE **原样透传**上游字节，不插入、不重排、不改写；
- 唯一例外是可选追加的 `gateway_usage` 事件（仅在供应商显式开启时），
  它追加在流末尾，已有字节序列不变；
- 错误体是 OpenAI 兼容形状，客户端 SDK 能直接取 `error.message`。
  **这条没有例外**（2026-09-27 P14-4 统一）：缺密钥（`missing_api_key`）与请求体过大
  （`request_too_large`）此前走 FastAPI 的 `HTTPException`、返回 `{"detail": ...}`，
  与其余错误形状不一致；现在全部经 `_error_response`（决策见 docs/adr/0006）。

明确不做：不把网关自身的状态塞进 SSE 流（不写 `: gateway ...` 注释帧），
因为任何额外帧都可能让严格解析的客户端出错。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ...config import Settings
from ...core.gateway import GatewayError, RequestContext, StreamResult
from ...core.logging_setup import current_trace_id
from ...store.keys import ApiKey
from ...store.logs import RequestLog, STATUS_AUTH_ERROR
from ..deps import gateway_of, resolve_api_key, store_of

logger = logging.getLogger(__name__)

router = APIRouter(tags=["openai"])


def _error_response(
    message: str,
    *,
    status_code: int,
    code: str,
    error_type: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "code": code,
                "param": None,
            }
        },
        headers=headers or {},
    )


def _client_ip(request: Request) -> str | None:
    if request.client is not None and request.client.host:
        return request.client.host
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return None


def extract_secret(authorization: str | None, x_api_key: str | None) -> str | None:
    """取客户端密钥。两种常见写法都支持，避免用户因为 header 习惯不同而踩坑。"""
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if authorization:
        parts = authorization.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
        if len(parts) == 1 and parts[0].strip():
            return parts[0].strip()
    return None


class PayloadTooLarge(Exception):
    """请求体超过上限。**不是 HTTPException**：对外错误一律 OpenAI 兼容形状（ADR-0006），
    由端点把它翻译成 `_error_response(..., code="request_too_large")`。"""

    def __init__(self, limit: int) -> None:
        super().__init__(f"请求体超过上限 {limit} 字节")
        self.limit = limit


async def _read_json(request: Request, settings: Settings) -> Any:
    body = await request.body()
    if len(body) > settings.max_request_bytes:
        raise PayloadTooLarge(settings.max_request_bytes)
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


@router.post("/v1/chat/completions", summary="对话补全（OpenAI 兼容，支持 SSE 透传）")
async def chat_completions(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None),
    gateway: Gateway = Depends(gateway_of),
):
    started = time.monotonic()
    # 从 app.state 取配置，保证与 create_app(settings) 传入的那份一致（测试/多环境不串读 .env）
    settings: Settings = request.app.state.settings
    store = store_of(request)

    # ---- 1. 密钥鉴权 ---------------------------------------------------- #
    secret = extract_secret(authorization, x_api_key)
    if not secret:
        return _error_response(
            "缺少 API Key：请用 `Authorization: Bearer <key>` 或 `x-api-key: <key>`",
            status_code=401,
            code="missing_api_key",
            error_type="authentication_error",
            # 保留标准挑战头：HTTP 语义上"没带凭据"就该有它，SDK 也据此决定是否提示登录
            headers={"WWW-Authenticate": "Bearer"},
        )
    api_key = await resolve_api_key(request, secret)
    if api_key is None:
        _audit_auth_failure(request, secret, "API Key 无效")
        return _error_response(
            "API Key 无效",
            status_code=401,
            code="invalid_api_key",
            error_type="authentication_error",
        )
    if not api_key.enabled or api_key.revoked_at:
        _audit_auth_failure(request, secret, "API Key 已禁用或吊销", key=api_key)
        return _error_response(
            "API Key 已禁用或已吊销",
            status_code=401,
            code="api_key_disabled",
            error_type="authentication_error",
        )
    if api_key.is_expired():
        _audit_auth_failure(request, secret, "API Key 已过期", key=api_key)
        return _error_response(
            "API Key 已过期",
            status_code=401,
            code="api_key_expired",
            error_type="authentication_error",
        )

    # ---- 2. 请求体校验 -------------------------------------------------- #
    try:
        payload = await _read_json(request, settings)
    except PayloadTooLarge as exc:
        return _error_response(
            str(exc),
            status_code=413,
            code="request_too_large",
            error_type="invalid_request_error",
        )
    if not isinstance(payload, dict):
        return _error_response(
            "请求体必须是 JSON 对象",
            status_code=400,
            code="invalid_body",
            error_type="invalid_request_error",
        )
    model = payload.get("model")
    messages = payload.get("messages")
    if not isinstance(model, str) or not model.strip():
        return _error_response(
            "缺少 model 参数",
            status_code=400,
            code="missing_model",
            error_type="invalid_request_error",
        )
    if not isinstance(messages, list) or not messages:
        return _error_response(
            "messages 不能为空",
            status_code=400,
            code="missing_messages",
            error_type="invalid_request_error",
        )
    is_stream = bool(payload.get("stream"))

    ctx = RequestContext(
        model=model.strip(),
        is_stream=is_stream,
        messages=messages,
        payload=payload,
        api_key=api_key,
        # 标识由 `main.trace_context` 中间件统一绑定（优先沿用调用方传来的 `X-Trace-Id`），
        # 这里取同一个值，保证"响应头 / 日志 / gw_request_log / 审计"四处完全一致。
        trace_id=current_trace_id() or uuid.uuid4().hex,
        client_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        request_id=x_request_id,
        started_at=started,
    )

    # ---- 3. 非流式 ------------------------------------------------------ #
    if not is_stream:
        try:
            result = await gateway.chat_once(ctx)
        except GatewayError as exc:
            return _error_response(
                exc.message,
                status_code=exc.status,
                code=exc.code,
                error_type=exc.error_type,
                headers={**exc.headers, "X-Trace-Id": ctx.trace_id},
            )
        except Exception as exc:  # noqa: BLE001 - 兜底：任何异常都要有 traceId 可查
            logger.exception("非流式请求异常 trace=%s", ctx.trace_id)
            return _error_response(
                "网关内部错误，请用 X-Trace-Id 联系运维",
                status_code=500,
                code="internal_error",
                error_type="api_error",
                headers={"X-Trace-Id": ctx.trace_id},
            )
        headers = {
            "X-Trace-Id": ctx.trace_id,
            # 实际尝试了几个候选（含故障转移次数）。排障与对账都要看它，
            # 曾经这里写死成 "1"，导致「明明切过备」却显示没切。
            "X-Gateway-Attempts": str(result.attempts),
        }
        headers.update(result.headers)
        return JSONResponse(status_code=result.status, content=result.body, headers=headers)

    # ---- 4. 流式（SSE 原样透传） ---------------------------------------- #
    try:
        result = await gateway.chat_stream(ctx)
    except GatewayError as exc:
        return _error_response(
            exc.message,
            status_code=exc.status,
            code=exc.code,
            error_type=exc.error_type,
            headers={**exc.headers, "X-Trace-Id": ctx.trace_id},
        )
    except Exception:  # noqa: BLE001
        logger.exception("流式请求建立失败 trace=%s", ctx.trace_id)
        return _error_response(
            "网关内部错误，请用 X-Trace-Id 联系运维",
            status_code=500,
            code="internal_error",
            error_type="api_error",
            headers={"X-Trace-Id": ctx.trace_id},
        )

    gateway.bind_stream_lifecycle(ctx, result)

    media_type = "application/x-ndjson" if result.frame_kind == "ndjson" else "text/event-stream"
    headers = {
        **result.headers,
        # 关掉一切中间缓冲：SSE 卡顿的绝大多数原因都在这里
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        "Content-Type": f"{media_type}; charset=utf-8",
    }
    return StreamingResponse(
        _iter_stream(result), media_type=media_type, headers=headers
    )


async def _iter_stream(result: StreamResult):
    """转发流。

    这里没有 try/except：客户端断开时 Starlette 会关闭本生成器，
    `finally` 里的 `aclose()` 立刻关闭上游响应 —— 这就是「客户端断开自动取消
    上游模型请求」的落点。吞掉异常会让上游继续生成、白烧 token。
    """
    stream = result.stream
    try:
        async for chunk in stream:
            yield chunk
    finally:
        await stream.aclose()


def _audit_auth_failure(
    request: Request, secret: str, message: str, *, key: ApiKey | None = None
) -> None:
    """鉴权失败也留审计。

    明文密钥绝不入库：有密钥记录时记前缀，未知密钥时记 sha256 短摘要，
    既能排查「谁在拿错密钥试」，又不会把密钥本身写进日志。
    """
    gateway = getattr(request.app.state, "gw_gateway", None)
    record = RequestLog(
        trace_id=hashlib.sha256(
            f"{time.time_ns()}:{secret[:8]}".encode()
        ).hexdigest()[:32],
        key_id=key.id if key else None,
        key_prefix=key.key_prefix
        if key
        else f"invalid:{hashlib.sha256(secret.encode()).hexdigest()[:8]}",
        model_name=None,
        status=STATUS_AUTH_ERROR,
        http_status=401,
        error_code="invalid_api_key",
        error_message=message,
        client_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    if gateway is not None:
        gateway.ledger.record(record)
    else:  # pragma: no cover - 网关未初始化时兜底
        logger.warning("鉴权失败但网关未初始化，审计未能落库：%s", message)


__all__ = ["extract_secret", "router"]
