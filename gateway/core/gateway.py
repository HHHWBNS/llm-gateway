"""网关编排：鉴权后的完整请求生命周期。

一次请求的顺序（每一步失败都要留下审计记录）：

    validate → quota → rate limit → 选候选 → 转发/流式 → 旁路记账

「旁路」体现在最后一步永远不在请求路径上 await 数据库：
- 审计日志投 `UsageLedger` 队列；
- TPM/月度配额结算与并发槽归还是**后台任务**（`asyncio.create_task`）；
- 只有在必须阻塞才能保证正确性的地方（限流入口、配额入口）才同步等待。

明确不做的事：不改写请求体语义、不改写响应字节、不做内容审核、
不在网关内做业务计费（只算 token 与成本，扣费由上游业务系统读账单完成）。
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from ..adapters import AdapterError, get as get_adapter
from ..config import Settings
from ..ratelimit import ResilientLimiter
from ..store import Store
from ..store.keys import ApiKey
from ..store.logs import (
    RequestLog,
    STATUS_CLIENT_ABORT,
    STATUS_OK,
    STATUS_RATE_LIMITED,
    STATUS_REJECTED,
    STATUS_UPSTREAM_ERROR,
)
from ..store.models import RouteTarget
from .auto_route import decide_auto, is_auto_model
from .ledger import ConversationSample, MetricsWindow, UsageLedger
from .router import Router, classify_error
from .sse import UpstreamStream

logger = logging.getLogger(__name__)


def _header_text(value: str) -> str:
    """把任意文本变成合法的 HTTP 头值。

    HTTP 头只能直接携带 latin-1（Starlette 编码失败会直接 500）。供应商/模型名
    允许中文，这时按 UTF-8 做百分号编码（调用方用 unquote 还原），并去掉控制字符
    防止头注入。
    """
    text = "".join(ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127)
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return quote(text, safe="")


_MODEL_FAULT_RE = re.compile(
    r"model[_ ]?not[_ ]?found|model.*(?:does not exist|not exist|not found|invalid|unsupported)|"
    r"unknown model|no such model|invalid model|模型.*(?:不存在|未找到|无效|不支持)",
    re.IGNORECASE,
)


def _is_model_fault(exc: AdapterError) -> bool:
    """上游明确表示「这个模型 ID / 模型不可用」：应降级到下一优先级，而不是直接拒掉请求。"""
    if exc.status == 404:
        return True
    return exc.status == 400 and bool(_MODEL_FAULT_RE.search(str(exc)))


def _log_model_name(ctx: RequestContext, target: RouteTarget | None) -> str:
    """审计/账单里记实际命中的对外模型名；auto 请求不要把整条记录都归到 'auto'。"""
    if target is not None and is_auto_model(ctx.model):
        return target.model_name
    return ctx.model


class GatewayError(Exception):
    """给客户端看的错误：带 HTTP 状态与 OpenAI 兼容错误体。"""

    def __init__(
        self,
        message: str,
        *,
        status: int = 400,
        code: str = "invalid_request_error",
        error_type: str = "invalid_request_error",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.error_type = error_type
        self.headers = headers or {}

    def body(self) -> dict[str, Any]:
        return {
            "error": {
                "message": self.message,
                "type": self.error_type,
                "code": self.code,
                "param": None,
            }
        }


@dataclass(slots=True)
class RequestContext:
    """一次请求的上下文。traceId 在这里生成，贯穿审计与日志。"""

    model: str
    is_stream: bool
    messages: list[Any]
    payload: dict[str, Any]
    api_key: ApiKey | None = None
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    client_ip: str | None = None
    user_agent: str | None = None
    request_id: str | None = None
    started_at: float = field(default_factory=time.monotonic)

    @property
    def key_id(self) -> int | None:
        return self.api_key.id if self.api_key else None

    @property
    def key_prefix(self) -> str | None:
        return self.api_key.key_prefix if self.api_key else None


@dataclass(slots=True)
class ChatResult:
    """非流式结果。"""

    body: dict[str, Any]
    status: int
    headers: dict[str, str]
    target: str | None = None
    attempts: int = 1
    trace_id: str = ""


@dataclass(slots=True)
class StreamResult:
    """流式结果。`stream` 尚未开始读取（首包已确认）。"""

    stream: UpstreamStream
    target: str
    attempts: int
    trace_id: str
    headers: dict[str, str]
    frame_kind: str = "sse"
    # 收尾（记录日志、归还供应商并发位）需要完整的路由目标，不能只靠 candidate_key 反查。
    route_target: RouteTarget | None = None


class Gateway:
    def __init__(self, store: Store, limiter: ResilientLimiter, settings: Settings) -> None:
        self._store = store
        self._limiter = limiter
        self._settings = settings
        self._router = Router(settings)
        self._ledger = UsageLedger(store, settings)
        self._metrics = MetricsWindow()
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        limits = httpx.Limits(max_connections=512, max_keepalive_connections=128)
        self._client = httpx.AsyncClient(limits=limits, follow_redirects=False)
        await self._ledger.start()

    async def stop(self) -> None:
        await self._ledger.stop()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def ledger(self) -> UsageLedger:
        return self._ledger

    @property
    def limiter(self) -> ResilientLimiter:
        return self._limiter

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def router(self) -> Router:
        return self._router

    @property
    def metrics_window(self) -> MetricsWindow:
        return self._metrics

    @property
    def active_streams(self) -> int:
        return self._metrics.active_streams

    def runtime_snapshot(self) -> dict[str, Any]:
        return {
            "active_streams": self._metrics.active_streams,
            "total_streams": self._metrics.total_streams,
            "ttft_p95_ms": self._metrics.p95(),
            "ttft_samples": len(self._metrics.ttft_samples),
            "ledger": self._ledger.stats.as_dict,
            "router": {
                "breakers": self._router.snapshot().breakers,
                "inflight": self._router.snapshot().inflight,
                "counts": self._router.snapshot().counts,
            },
        }

    # ------------------------------------------------------------------ #
    # 入口：非流式
    # ------------------------------------------------------------------ #
    async def chat_once(self, ctx: RequestContext) -> ChatResult:
        self._validate(ctx)
        await self._pre_limits(ctx)
        await self._billing_precheck(ctx)

        targets = await self._candidates(ctx)
        last_error: GatewayError | None = None
        attempts = 0
        candidates_tried = 0
        max_candidates = max(1, self._settings.max_failover_attempts)
        retry_limit = max(0, self._settings.retry_limit)

        for target in targets:
            if candidates_tried >= max_candidates:
                break
            if not self._router.try_acquire(target):
                self._router.count("provider_full")
                continue
            candidates_tried += 1
            target_retries = 0
            fatal = False
            if self._router._skip(  # type: ignore[attr-defined]
                target, time.monotonic(), self._settings.breaker_cooldown_sec
            ):
                self._router.mark_half_open(target)
            try:
                while True:
                    attempts += 1
                    try:
                        body, status, headers = await self._call_json(ctx, target)
                    except AdapterError as exc:
                        retriable, code, http_status = classify_error(exc)
                        model_fault = _is_model_fault(exc)
                        opened = (
                            self._router.record_failure(target, code)
                            if (retriable or model_fault)
                            else False
                        )
                        self._audit(
                            ctx,
                            target,
                            status=STATUS_UPSTREAM_ERROR,
                            http_status=http_status,
                            code=code,
                            message=str(exc),
                            attempts=attempts,
                        )
                        last_error = GatewayError(
                            f"上游错误：{exc}",
                            status=http_status,
                            code=code,
                            error_type="upstream_error",
                        )
                        if not retriable and not model_fault:
                            fatal = True
                            break
                        if opened:
                            self._router.count("breaker_open")
                            break
                        if retriable and target_retries < retry_limit:
                            target_retries += 1
                            await self._wait_before_retry(target_retries)
                            continue
                        break
                    except httpx.HTTPError as exc:
                        opened = self._router.record_failure(target, "transport_error")
                        self._audit(
                            ctx,
                            target,
                            status=STATUS_UPSTREAM_ERROR,
                            http_status=502,
                            code="transport_error",
                            message=str(exc),
                            attempts=attempts,
                        )
                        last_error = GatewayError(
                            f"上游连接失败：{exc}", status=502, error_type="upstream_error"
                        )
                        if opened:
                            self._router.count("breaker_open")
                            break
                        if target_retries < retry_limit:
                            target_retries += 1
                            await self._wait_before_retry(target_retries)
                            continue
                        break
                    else:
                        self._router.record_success(target)
                        usage = await self._parse_usage(target, body)
                        self._finalize(
                            ctx,
                            target,
                            usage=usage,
                            attempts=attempts,
                            status=STATUS_OK,
                            http_status=status,
                        )
                        return ChatResult(
                            body=body,
                            status=status,
                            headers=headers,
                            target=target.candidate_key,
                            attempts=attempts,
                            trace_id=ctx.trace_id,
                        )
            finally:
                self._router.release(target)
            if fatal:
                break

        if last_error is None:
            last_error = GatewayError(
                "没有可用的模型候选（全部熔断或并发已满）",
                status=503,
                code="no_available_candidate",
                error_type="upstream_error",
            )
        self._audit_no_target(ctx, attempts, last_error)
        raise last_error

    # ------------------------------------------------------------------ #
    # 入口：流式（SSE 原样透传）
    # ------------------------------------------------------------------ #
    async def chat_stream(self, ctx: RequestContext) -> StreamResult:
        self._validate(ctx)
        await self._pre_limits(ctx)
        slot_held = await self._acquire_stream_slot(ctx)
        try:
            await self._billing_precheck(ctx)
            targets = await self._candidates(ctx, need_stream=True)
            last_error: GatewayError | None = None
            attempts = 0
            candidates_tried = 0
            max_candidates = max(1, self._settings.max_failover_attempts)
            retry_limit = max(0, self._settings.retry_limit)
            for target in targets:
                if candidates_tried >= max_candidates:
                    break
                # 顺序很重要：先判熔断并 mark_half_open，再占用并发位。
                # 反过来的话，被熔断跳过的候选会白占一个并发位直到请求结束。
                if self._router._skip(  # type: ignore[attr-defined]
                    target, time.monotonic(), self._settings.breaker_cooldown_sec
                ):
                    self._router.mark_half_open(target)
                if not self._router.try_acquire(target):
                    self._router.count("provider_full")
                    continue
                candidates_tried += 1
                target_retries = 0
                fatal = False
                holding_slot = True
                try:
                    while True:
                        attempts += 1
                        try:
                            stream = await self._open_stream(ctx, target)
                        except AdapterError as exc:
                            self._router.release(target)
                            holding_slot = False
                            retriable, code, http_status = classify_error(exc)
                            model_fault = _is_model_fault(exc)
                            opened = (
                                self._router.record_failure(target, code)
                                if (retriable or model_fault)
                                else False
                            )
                            self._audit(
                                ctx,
                                target,
                                status=STATUS_UPSTREAM_ERROR,
                                http_status=http_status,
                                code=code,
                                message=str(exc),
                                attempts=attempts,
                            )
                            last_error = GatewayError(
                                f"上游错误：{exc}",
                                status=http_status,
                                code=code,
                                error_type="upstream_error",
                            )
                            if not retriable and not model_fault:
                                fatal = True
                                break
                            if opened:
                                self._router.count("breaker_open")
                                break
                            if retriable and target_retries < retry_limit:
                                target_retries += 1
                                await self._wait_before_retry(target_retries)
                                if not self._router.try_acquire(target):
                                    self._router.count("provider_full")
                                    break
                                holding_slot = True
                                continue
                            break
                        except httpx.HTTPError as exc:
                            self._router.release(target)
                            holding_slot = False
                            opened = self._router.record_failure(target, "transport_error")
                            self._audit(
                                ctx,
                                target,
                                status=STATUS_UPSTREAM_ERROR,
                                http_status=502,
                                code="transport_error",
                                message=str(exc),
                                attempts=attempts,
                            )
                            last_error = GatewayError(
                                f"上游连接失败：{exc}",
                                status=502,
                                error_type="upstream_error",
                            )
                            if opened:
                                self._router.count("breaker_open")
                                break
                            if target_retries < retry_limit:
                                target_retries += 1
                                await self._wait_before_retry(target_retries)
                                if not self._router.try_acquire(target):
                                    self._router.count("provider_full")
                                    break
                                holding_slot = True
                                continue
                            break
                        else:
                            self._router.record_success(target)
                            self._metrics.active_streams += 1
                            self._metrics.total_streams += 1
                            base_headers = {
                                "X-Trace-Id": ctx.trace_id,
                                "X-Gateway-Model": _header_text(target.model_name),
                                "X-Gateway-Provider": _header_text(target.provider_name),
                                "X-Gateway-Attempts": str(attempts),
                            }
                            return StreamResult(
                                stream=stream,
                                target=target.candidate_key,
                                attempts=attempts,
                                trace_id=ctx.trace_id,
                                headers=base_headers,
                                frame_kind=str(target.extra.get("frame_kind") or "sse"),
                                route_target=target,
                            )
                except BaseException:
                    if holding_slot:
                        self._router.release(target)
                    raise
                if holding_slot:
                    # 正常情况下失败分支都已 release；这里兜底确保不泄漏并发位。
                    self._router.release(target)
                if fatal:
                    break

            if last_error is None:
                last_error = GatewayError(
                    "没有可用的模型候选（全部熔断或并发已满）",
                    status=503,
                    code="no_available_candidate",
                    error_type="upstream_error",
                )
            self._audit_no_target(ctx, attempts, last_error)
            raise last_error
        except BaseException:
            if slot_held:
                await self._release_stream_slot(ctx)
            raise

    def bind_stream_lifecycle(
        self,
        ctx: RequestContext,
        result: StreamResult,
        *,
        target: RouteTarget | None = None,
    ) -> None:
        """把「流结束后的收尾」挂到上游流上。

        这一步是流式请求唯一的收尾入口：无论是正常读完、上游报错，
        还是客户端断开触发 `aclose()`，都会走到这里，
        因此并发槽、TPM 结算、审计日志都不会漏。
        """

        resolved_target = target if target is not None else result.route_target

        async def _finish() -> None:
            self._metrics.active_streams = max(0, self._metrics.active_streams - 1)
            self._metrics.observe_ttft(result.stream.metrics.ttft_ms)
            await self._release_stream_slot(ctx)
            if resolved_target is not None:
                self._router.release(resolved_target)

        async def _emit(metrics) -> None:  # type: ignore[no-untyped-def]
            status = STATUS_CLIENT_ABORT if metrics.client_aborted else STATUS_OK
            if metrics.upstream_error:
                status = STATUS_UPSTREAM_ERROR
            self._finalize(
                ctx,
                resolved_target,
                usage=metrics.usage,
                attempts=result.attempts,
                status=status,
                http_status=200 if status == STATUS_OK else 502,
                ttft_ms=metrics.ttft_ms,
                duration_ms=metrics.duration_ms,
                client_aborted=metrics.client_aborted,
                error_message=metrics.upstream_error,
            )
            await _finish()

        # 同步回调签名：关闭路径上不能 await，因此触发后台任务完成收尾
        result.stream.on_metrics = _sync_callback(_emit)

    # ------------------------------------------------------------------ #
    # 校验与限流
    # ------------------------------------------------------------------ #
    def _validate(self, ctx: RequestContext) -> None:
        if not ctx.model:
            raise GatewayError("缺少 model 参数", code="missing_model")
        if not ctx.messages:
            raise GatewayError("messages 不能为空", code="missing_messages")
        if ctx.api_key is not None:
            if not ctx.api_key.allows_model(ctx.model):
                raise GatewayError(
                    f"该密钥无权访问模型 {ctx.model}",
                    status=403,
                    code="model_not_allowed",
                    error_type="permission_error",
                )
        for message in ctx.messages:
            if not isinstance(message, dict):
                continue
            if message.get("content") is None:
                # OpenAI 协议允许 assistant 在发起工具调用时 content=null；
                # agent 工具回合会把上一轮 tool_calls 原样带回，必须放行，
                # 否则所有工具调用后的第二轮请求都会被网关以 400 拒掉。
                tool_calls = message.get("tool_calls")
                if message.get("role") == "assistant" and isinstance(tool_calls, list) and tool_calls:
                    continue
                raise GatewayError("messages 中存在 content 为空的消息", code="empty_content")

    async def _pre_limits(self, ctx: RequestContext) -> None:
        key = ctx.api_key
        if key is None:
            return
        estimated = _estimate_prompt_tokens(ctx.messages)
        decision = await self._limiter.acquire(
            key.id,
            rpm_limit=key.rpm_limit,
            tpm_limit=key.tpm_limit,
            estimated_tokens=estimated,
        )
        if not decision.allowed:
            self._router.count(f"limited_{decision.limit}")
            self._audit_no_target(
                ctx,
                0,
                GatewayError(
                    f"触发限流：{decision.reason}",
                    status=429,
                    code="rate_limit_exceeded",
                    error_type="rate_limit_error",
                ),
                status=STATUS_RATE_LIMITED,
                http_status=429,
            )
            raise GatewayError(
                f"触发限流：{decision.reason}（当前 {int(decision.current)} / 上限 {int(decision.limit_value)}）",
                status=429,
                code="rate_limit_exceeded",
                error_type="rate_limit_error",
                headers=decision.headers(),
            )

    async def _billing_precheck(self, ctx: RequestContext) -> None:
        key = ctx.api_key
        if key is None or key.monthly_token_quota <= 0:
            return
        decision = await self._limiter.check_monthly_quota(
            key.id, key.monthly_token_quota, month_key=_month_key()
        )
        if decision.allowed:
            return
        self._audit_no_target(
            ctx,
            0,
            GatewayError(
                "月度 token 配额已用尽", status=429, code="quota_exceeded", error_type="rate_limit_error"
            ),
            status=STATUS_RATE_LIMITED,
            http_status=429,
        )
        raise GatewayError(
            f"月度 token 配额已用尽（已用 {int(decision.current)} / {int(decision.limit_value)}）",
            status=429,
            code="quota_exceeded",
            error_type="rate_limit_error",
            headers={"X-Gateway-Quota": "exhausted"},
        )

    async def _acquire_stream_slot(self, ctx: RequestContext) -> bool:
        key = ctx.api_key
        if key is None or key.concurrency_limit <= 0:
            return False
        decision = await self._limiter.acquire_stream_slot(key.id, key.concurrency_limit)
        if decision.allowed:
            return True
        self._audit_no_target(
            ctx,
            0,
            GatewayError(
                "并发流数超限", status=429, code="concurrency_exceeded", error_type="rate_limit_error"
            ),
            status=STATUS_RATE_LIMITED,
            http_status=429,
        )
        raise GatewayError(
            f"该密钥并发流数超限（{int(decision.current)} / {int(decision.limit_value)}）",
            status=429,
            code="concurrency_exceeded",
            error_type="rate_limit_error",
            headers=decision.headers(),
        )

    async def _release_stream_slot(self, ctx: RequestContext) -> None:
        key = ctx.api_key
        if key is None or key.concurrency_limit <= 0:
            return
        try:
            await self._limiter.release_stream_slot(key.id)
        except Exception:  # noqa: BLE001 - 槽位归还失败不能让收尾中断
            logger.warning("归还并发槽失败 key_id=%s", key.id, exc_info=True)

    # ------------------------------------------------------------------ #
    # 候选与上游调用
    # ------------------------------------------------------------------ #
    async def _candidates(self, ctx: RequestContext, *, need_stream: bool = False) -> list[RouteTarget]:
        requested_model = ctx.model
        model_name = requested_model
        auto_decision = None
        if is_auto_model(requested_model):
            # 平台只配 base_url + Key + model=auto：起始档位由网关按请求复杂度决定
            tiers = await self._store.models.enabled_model_tiers(need_stream=need_stream)
            if not tiers:
                raise GatewayError(
                    "自动路由没有可用模型：请先启用至少一个模型实例",
                    status=503,
                    code="auto_not_configured",
                    error_type="upstream_error",
                )
            auto_decision = decide_auto(
                ctx.payload,
                tiers,
                strong_override=self._settings.auto_strong_model,
                cheap_override=self._settings.auto_cheap_model,
            )
            model_name = auto_decision.model_name
            logger.info(
                "trace=%s auto 路由：level=%s score=%s tools=%s images=%s → %s（强=%s，便宜=%s）",
                ctx.trace_id,
                auto_decision.level,
                auto_decision.score,
                auto_decision.needs_tools,
                auto_decision.has_images,
                model_name,
                auto_decision.strong_model,
                auto_decision.cheap_model,
            )
        targets = await self._store.models.routes_for(model_name, need_stream=need_stream)
        if not targets:
            if auto_decision is not None:
                raise GatewayError(
                    f"自动路由目标模型 {model_name} 不存在或未启用",
                    status=503,
                    code="auto_target_unavailable",
                    error_type="upstream_error",
                )
            raise GatewayError(
                f"模型 {requested_model} 不存在或未启用",
                status=404,
                code="model_not_found",
                error_type="invalid_request_error",
            )
        # 候选分档：先同对外模型名（同档，可在多个供应商实例之间切换），
        # 再按优先级数值升序尝试更低一档（priority 越大越低档），实现「贵失败降级到便宜」。
        tier_rank = min(t.priority for t in targets)
        groups: list[list[RouteTarget]] = [targets]
        fallback_names = await self._store.models.fallback_model_names(
            after_priority=tier_rank, exclude=model_name, need_stream=need_stream
        )
        for name in fallback_names:
            fallback_targets = await self._store.models.routes_for(name, need_stream=need_stream)
            if fallback_targets:
                groups.append(fallback_targets)
        # 供应商整体标为 down 的候选统一排到健康供应商之后（仍保留，全部 down 时还能兜底）；
        # 各组按档位顺序走 order_groups，熔断候选统一沉底。
        ordered: list[RouteTarget] = []
        for healthy in (True, False):
            scoped = [
                [t for t in group if (t.health_state != "down") == healthy] for group in groups
            ]
            scoped = [group for group in scoped if group]
            if scoped:
                ordered.extend(self._router.order_groups(scoped))
        if not ordered:
            raise GatewayError(
                f"模型 {model_name} 没有支持流式的可用实例",
                status=503,
                code="no_available_candidate",
                error_type="upstream_error",
            )
        logger.debug(
            "trace=%s 候选链：%s",
            ctx.trace_id,
            [(t.model_name, t.provider_name, t.priority) for t in ordered],
        )
        return ordered

    def _prepare(self, ctx: RequestContext, target: RouteTarget, *, stream: bool):
        adapter = get_adapter(target.plugin)
        payload = dict(ctx.payload)
        cap = target.max_tokens_cap
        if cap is not None:
            requested = payload.get("max_tokens") or payload.get("max_completion_tokens")
            if requested is None or int(requested) > cap:
                payload["max_tokens"] = cap
                payload.pop("max_completion_tokens", None)
        prepared = adapter.prepare_chat(
            base_url=target.base_url,
            api_key=target.api_key,
            payload=payload,
            upstream_model=target.upstream_model,
            stream=stream,
            extra=target.extra,
            timeout_ms=target.timeout_ms or self._settings.upstream_timeout_ms,
            connect_ms=target.connect_ms or self._settings.upstream_connect_ms,
        )
        timeout = httpx.Timeout(
            connect=prepared.connect_ms / 1000,
            read=prepared.timeout_ms / 1000,
            write=prepared.timeout_ms / 1000,
            pool=prepared.connect_ms / 1000,
        )
        return adapter, prepared, timeout

    async def _call_json(
        self, ctx: RequestContext, target: RouteTarget
    ) -> tuple[dict[str, Any], int, dict[str, str]]:
        """非流式调用。上游报 invalid JSON 时按可重试的上游故障处理。"""
        assert self._client is not None
        adapter, prepared, timeout = self._prepare(ctx, target, stream=False)
        response = await self._client.request(
            "POST", prepared.url, headers=prepared.headers, json=prepared.body, timeout=timeout
        )
        if response.status_code >= 400:
            raise AdapterError(
                f"上游返回 HTTP {response.status_code}: {response.text[:400]}",
                status=response.status_code,
                retriable=response.status_code >= 500 or response.status_code == 429,
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise AdapterError(
                f"上游返回体不是 JSON：{response.text[:200]}", status=502, retriable=True
            ) from exc
        headers = {
            "X-Trace-Id": ctx.trace_id,
            "X-Gateway-Provider": _header_text(target.provider_name),
            "X-Gateway-Model": _header_text(target.model_name),
        }
        for header in ("x-request-id", "openai-processing-ms"):
            if header in response.headers:
                headers[header] = response.headers[header]
        return body, response.status_code, headers

    async def _open_stream(self, ctx: RequestContext, target: RouteTarget) -> UpstreamStream:
        assert self._client is not None
        adapter, prepared, timeout = self._prepare(ctx, target, stream=True)
        stream = UpstreamStream(
            client=self._client,
            method="POST",
            url=prepared.url,
            headers=prepared.headers,
            json_body=prepared.body,
            timeout=timeout,
            adapter=adapter,
            frame_kind=str(prepared.meta.get("frame_kind") or "sse"),
            usage_tail=bool(target.extra.get("synthesize_usage", False)),
            usage_model=target.model_name,
        )
        await stream.open()
        return stream

    async def _wait_before_retry(self, retry_index: int) -> None:
        """同候选重试前退避等待；retry_backoff_ms=0 时不等（测试/低延迟场景）。"""
        delay_ms = max(0, self._settings.retry_backoff_ms) * max(1, retry_index)
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000)

    async def _parse_usage(self, target: RouteTarget, body: dict[str, Any]):
        adapter = get_adapter(target.plugin)
        try:
            return await adapter.parse_non_stream_usage(body)
        except Exception:  # noqa: BLE001 - 用量解析失败不影响响应
            logger.debug("解析非流式 usage 失败", exc_info=True)
            return None

    # ------------------------------------------------------------------ #
    # 旁路记账
    # ------------------------------------------------------------------ #
    def _finalize(
        self,
        ctx: RequestContext,
        target: RouteTarget | None,
        *,
        usage,
        attempts: int,
        status: str,
        http_status: int,
        ttft_ms: int | None = None,
        duration_ms: int | None = None,
        client_aborted: bool = False,
        error_message: str | None = None,
    ) -> None:
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        total = int(getattr(usage, "total_tokens", 0) or (prompt + completion))
        source = str(getattr(usage, "source", "none") or "none")
        if usage is None:
            source = "none"

        cost = 0.0
        if target is not None and (prompt or completion):
            cost = round(
                prompt / 1000 * target.price_in + completion / 1000 * target.price_out, 6
            )

        duration_ms = (
            duration_ms if duration_ms is not None else int((time.monotonic() - ctx.started_at) * 1000)
        )
        log_model = _log_model_name(ctx, target)
        log = RequestLog(
            trace_id=ctx.trace_id,
            key_id=ctx.key_id,
            key_prefix=ctx.key_prefix,
            model_name=log_model,
            provider_id=target.provider_id if target else None,
            provider_name=target.provider_name if target else None,
            upstream_model=target.upstream_model if target else None,
            is_stream=ctx.is_stream,
            status=status,
            http_status=http_status,
            error_message=error_message,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            usage_source=source,
            ttft_ms=ttft_ms,
            duration_ms=duration_ms,
            retry_count=max(0, attempts - 1),
            candidate_index=max(0, attempts - 1),
            cost=cost,
            client_ip=ctx.client_ip,
            user_agent=ctx.user_agent,
            request_id=ctx.request_id,
            client_aborted=client_aborted,
            # 覆盖语义：同 traceId 已有「失败」行时改写为最终状态
            updates={
                "key_id": ctx.key_id,
                "key_prefix": ctx.key_prefix,
                "model_name": log_model,
                "provider_id": target.provider_id if target else None,
                "provider_name": target.provider_name if target else None,
                "upstream_model": target.upstream_model if target else None,
                "is_stream": 1 if ctx.is_stream else 0,
                "status": status,
                "http_status": http_status,
                "error_code": None,
                "error_message": error_message,
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": total,
                "usage_source": source,
                "ttft_ms": ttft_ms,
                "duration_ms": duration_ms,
                "retry_count": max(0, attempts - 1),
                "candidate_index": max(0, attempts - 1),
                "cost": cost,
                "client_aborted": 1 if client_aborted else 0,
            },
        )
        self._ledger.record(log)

        # 结算：配额与「最后使用时间」都放后台，不阻塞响应
        if ctx.api_key is not None and total > 0:
            _spawn(
                self._settle_usage(ctx, total),
                name=f"gw-settle-{ctx.trace_id[:8]}",
            )
        self._maybe_sample_conversation(ctx, target, prompt, completion, source)

    def _maybe_sample_conversation(
        self, ctx: RequestContext, target: RouteTarget | None, prompt: int, completion: int, source: str
    ) -> None:
        rate = self._settings.conversation_sample_rate
        if rate <= 0 or random.random() >= rate:
            return
        self._ledger.record_conversation(
            ConversationSample(
                trace_id=ctx.trace_id,
                key_id=ctx.key_id,
                model_name=ctx.model,
                messages=_redact_messages(ctx.messages),
                response_text="",
            )
        )
        del target, prompt, completion, source

    async def _settle_usage(self, ctx: RequestContext, total_tokens: int) -> None:
        key = ctx.api_key
        if key is None:
            return
        try:
            await self._limiter.settle(key.id, total_tokens)
            if key.monthly_token_quota > 0:
                await self._limiter.consume_monthly(
                    key.id, total_tokens, month_key=_month_key(), quota=key.monthly_token_quota
                )
        except Exception:  # noqa: BLE001
            logger.warning("用量结算失败 trace=%s", ctx.trace_id, exc_info=True)
        try:
            await self._store.keys.touch(key.id)
        except Exception:  # noqa: BLE001
            logger.debug("更新密钥 last_used_at 失败", exc_info=True)

    def _audit(
        self,
        ctx: RequestContext,
        target: RouteTarget | None,
        *,
        status: str,
        http_status: int,
        code: str | None = None,
        message: str | None = None,
        attempts: int = 0,
        ttft_ms: int | None = None,
    ) -> None:
        """记录一次「未成功」的结果。

        同一 traceId 的多候选尝试只保留一行：这一行没有 `updates`，
        因此后续成功写入会覆盖它；而它自己不会覆盖已经写好的成功行。
        """
        log = RequestLog(
            trace_id=ctx.trace_id,
            key_id=ctx.key_id,
            key_prefix=ctx.key_prefix,
            model_name=_log_model_name(ctx, target),
            provider_id=target.provider_id if target else None,
            provider_name=target.provider_name if target else None,
            upstream_model=target.upstream_model if target else None,
            is_stream=ctx.is_stream,
            status=status,
            http_status=http_status,
            error_code=code,
            error_message=message,
            duration_ms=int((time.monotonic() - ctx.started_at) * 1000),
            retry_count=max(0, attempts - 1),
            candidate_index=max(0, attempts - 1),
            client_ip=ctx.client_ip,
            user_agent=ctx.user_agent,
            request_id=ctx.request_id,
            ttft_ms=ttft_ms,
        )
        self._ledger.record(log)

    def _audit_no_target(
        self,
        ctx: RequestContext,
        attempts: int,
        error: GatewayError,
        *,
        status: str = STATUS_REJECTED,
        http_status: int | None = None,
    ) -> None:
        self._audit(
            ctx,
            None,
            status=status,
            http_status=http_status or error.status,
            code=error.code,
            message=error.message,
            attempts=attempts,
        )


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _estimate_prompt_tokens(messages: list[Any]) -> int:
    """入口处的 prompt token 预估，用于 TPM 预占。

    粗算即可：真正的用量以上游返回为准，并在请求结束时按实际值结算。
    这里宁可高估一点，因为预占不足会让 TPM 保护失效。
    """
    chars = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chars += len(part["text"])
    return max(1, round(chars / 2))


def _redact_messages(messages: list[Any]) -> list[Any]:
    """对话采样入库前的裁剪：只保留角色与文本，去掉图片等大对象。"""
    out: list[Any] = []
    for message in messages[:50]:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(
                str(p.get("text", "")) for p in content if isinstance(p, dict)
            )
        out.append({"role": message.get("role"), "content": str(content or "")[:4000]})
    return out


def _month_key() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m")


def _spawn(coro, *, name: str) -> None:
    """把收尾动作丢到后台，并保证异常被记录而不是静默吞掉。"""
    task = asyncio.create_task(coro, name=name)
    task.add_done_callback(_log_task_error)


def _log_task_error(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("后台收尾任务失败 %s：%s", task.get_name(), exc)


def _sync_callback(fn):
    """把 async 收尾函数包成同步回调。

    流式收尾需要在关闭路径上被调用，而关闭路径（`aclose()`）不能 await
    任意耗时的 IO，否则客户端断开时会卡住响应关闭。因此这里同步触发、
    后台执行，收尾本身不会丢失（任务有异常日志兜底）。
    """

    def _callback(metrics) -> None:  # type: ignore[no-untyped-def]
        _spawn(fn(metrics), name="gw-stream-finalize")

    return _callback


__all__ = [
    "ChatResult",
    "Gateway",
    "GatewayError",
    "RequestContext",
    "StreamResult",
]
