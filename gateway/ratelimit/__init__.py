"""限流器装配：Redis 优先，不可用则按配置降级为内存实现。

降级不是静默的：`degraded` 标志会出现在管理端首页，并在日志里打 WARNING。
"""

from __future__ import annotations

import logging

from ..config import Settings
from .base import (
    LIMIT_RPM,
    Decision,
)
from .memory_limiter import MemoryLimiter
from .redis_client import RedisClient, RedisError, RedisUnavailable
from .redis_limiter import RedisLimiter

logger = logging.getLogger(__name__)

_MAX_CONSECUTIVE_FAILURES = 3


class ResilientLimiter:
    """对外暴露统一接口；内部在 Redis 与内存之间切换。"""

    def __init__(
        self,
        primary: RedisLimiter | None,
        fallback: MemoryLimiter | None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._failures = 0
        self._degraded = primary is None
        self._degrade_reason: str | None = None

    # ------------------------------------------------------------------ #
    @property
    def backend(self) -> str:
        if self._degraded and self._fallback is not None:
            return self._fallback.backend
        return self._primary.backend if self._primary is not None else "unavailable"

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def degrade_reason(self) -> str | None:
        return self._degrade_reason

    def _degrade(self, exc: BaseException) -> None:
        self._degraded = True
        self._degrade_reason = str(exc)
        if self._fallback is None:
            logger.error("Redis 限流不可用且未开启内存降级，限流将不再生效：%s", exc)
        else:
            logger.warning(
                "Redis 限流不可用，已降级为进程内存限流（多实例部署会放大配额）：%s", exc
            )

    async def _call(self, name: str, *args, **kwargs):
        if self._primary is not None and not self._degraded:
            method = getattr(self._primary, name)
            try:
                result = await method(*args, **kwargs)
            except (RedisUnavailable, RedisError, OSError, TimeoutError) as exc:
                self._failures += 1
                logger.warning("Redis 限流命令 %s 失败（第 %d 次）：%s", name, self._failures, exc)
                if self._failures >= _MAX_CONSECUTIVE_FAILURES:
                    self._degrade(exc)
                if self._fallback is None:
                    return _fail_open(name)
            else:
                self._failures = 0
                return result
        if self._fallback is not None:
            return await getattr(self._fallback, name)(*args, **kwargs)
        return _fail_open(name)

    # ------------------------------------------------------------------ #
    async def acquire(self, key_id: int, **kwargs) -> Decision:
        return await self._call("acquire", key_id, **kwargs)

    async def settle(self, key_id: int, tokens: int) -> None:
        await self._call("settle", key_id, tokens)

    async def check_monthly_quota(self, key_id: int, quota: int, *, month_key: str) -> Decision:
        return await self._call(
            "check_monthly_quota", key_id, quota, month_key=month_key
        )

    async def consume_monthly(
        self, key_id: int, tokens: int, *, month_key: str, quota: int
    ) -> Decision:
        return await self._call(
            "consume_monthly", key_id, tokens, month_key=month_key, quota=quota
        )

    async def acquire_stream_slot(self, key_id: int, limit: int) -> Decision:
        return await self._call("acquire_stream_slot", key_id, limit)

    async def release_stream_slot(self, key_id: int) -> None:
        await self._call("release_stream_slot", key_id)

    async def peek(self, key_id: int) -> dict[str, float]:
        result = await self._call("peek", key_id)
        return result if isinstance(result, dict) else {}

    async def reset_monthly(self, key_id: int, month_key: str) -> None:
        await self._call("reset_monthly", key_id, month_key)

    async def close(self) -> None:
        if self._primary is not None:
            await self._primary.close()
        if self._fallback is not None:
            await self._fallback.close()


def _fail_open(name: str) -> Decision:
    """既没有 Redis 也没有内存降级时的兜底：放行。

    取舍说明：宁可放过流量也不要让整个网关 500。这种状态一定伴随 ERROR 日志，
    不允许在无感知的情况下长期存在。
    """
    logger.error("限流器不可用（%s），本次请求直接放行", name)
    return Decision(allowed=True, backend="none")


async def build_limiter(settings: Settings) -> ResilientLimiter:
    fallback = MemoryLimiter() if settings.rate_limit_memory_fallback else None
    if not settings.redis_enabled:
        logger.info("Redis 限流被显式关闭（GW_REDIS_ENABLED=false）")
        return ResilientLimiter(None, fallback)

    client = RedisClient(settings.redis_url)
    try:
        ok = await client.ping()
    except RedisError as exc:
        ok = False
        logger.warning("连接 Redis 失败：%s", exc)
    if not ok:
        if fallback is not None:
            logger.warning("Redis 不可用，限流降级为内存实现（%s）", settings.redis_url)
        return ResilientLimiter(None, fallback)
    logger.info("限流后端：Redis（%s）", settings.redis_url)
    return ResilientLimiter(RedisLimiter(client), fallback)


__all__ = ["ResilientLimiter", "build_limiter", "LIMIT_RPM"]
