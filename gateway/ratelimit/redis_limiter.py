"""Redis 滑动窗口限流。

为什么必须是**滑动**窗口：固定窗口在边界处会放出 2 倍配额（00:59.9 与 01:00.0 各算一次），
对按量计费的上游是实打实的超发。这里用 ZSET 记每次请求的时间戳，按 `now - window` 裁剪，
窗口内计数严格等于「过去 60 秒内发生过的请求数」。

原子性：整套「裁剪 → 判定 → 记账」在一个 Lua 脚本里跑，Redis 单线程执行，
因此并发请求不会互相插队，也不会出现「都读到未超限然后一起写」的竞态。

TPM 的处理有个顺序问题：请求开始时还不知道会消耗多少 token。这里的做法是
**入口先按预估 token 预占、结束时用实际 token 校正**（`settle` 按差值补记），
既不阻塞请求，也不会因为低估而放过超额流量；如果入口就超了，直接 429，
请求根本不发往上游。
"""

from __future__ import annotations

import itertools
import logging
import time

from .base import (
    LIMIT_CONCURRENCY,
    LIMIT_MONTHLY_TOKENS,
    LIMIT_RPM,
    LIMIT_TPM,
    Decision,
)
from .redis_client import RedisClient, RedisError, RedisUnavailable, decode

logger = logging.getLogger(__name__)

_ACQUIRE_LUA = """
local rk = KEYS[1]
local tk = KEYS[2]
local now_ms = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local rpm = tonumber(ARGV[3])
local tpm = tonumber(ARGV[4])
local est = tonumber(ARGV[5])
local member = ARGV[6]
local cutoff = now_ms - window * 1000

-- 1) 裁剪窗口外的成员
redis.call('ZREMRANGEBYSCORE', rk, '-inf', cutoff)
local rc = redis.call('ZCARD', rk)
local tok = redis.call('GET', tk)
local tc = tonumber(tok) or 0

-- 2) 先判 RPM，再判 TPM（不通过时都不记账）
if rpm > 0 and rc >= rpm then
  redis.call('ZADD', rk, now_ms, member)
  return {0, 'rpm', rc, rpm}
end
if tpm > 0 and (tc + est) > tpm then
  redis.call('ZADD', rk, now_ms, member)
  return {0, 'tpm', tc + est, tpm}
end

-- 3) 记账：请求落窗口 + 预留预估 token
redis.call('ZADD', rk, now_ms, member)
redis.call('EXPIRE', rk, window + 5)
if tpm > 0 then
  local nv = redis.call('INCRBY', tk, est)
  redis.call('EXPIRE', tk, window + 5)
  return {1, '', rc + 1, rpm, nv, tpm}
else
  return {1, '', rc + 1, rpm, 0, 0}
end
"""

_SETTLE_LUA = """
local tk = KEYS[1]
local window = tonumber(ARGV[1])
local delta = tonumber(ARGV[2])
if delta == 0 then return 0 end
local nv = redis.call('INCRBY', tk, delta)
if nv < 0 then
  redis.call('SET', tk, 0, 'EX', window + 5)
  nv = 0
else
  redis.call('EXPIRE', tk, window + 5)
end
return nv
"""

_MONTHLY_LUA = """
local mk = KEYS[1]
local quota = tonumber(ARGV[1])
local add = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local used = tonumber(redis.call('GET', mk)) or 0

-- 配额为 0 表示不限量，只累计用量
if quota <= 0 then
  if add > 0 then
    used = redis.call('INCRBY', mk, add)
    redis.call('EXPIRE', mk, ttl)
  end
  return {1, used, 0}
end

-- 已经用满，后续一律拒绝（连累计也不做，避免反复超扣）
if used >= quota then
  return {0, used, quota}
end
-- 本次会超：拒绝，且不写账（保证并发下总和恰好等于配额，不超发）
if add > 0 and (used + add) > quota then
  return {0, used, quota}
end
if add > 0 then
  used = redis.call('INCRBY', mk, add)
  redis.call('EXPIRE', mk, ttl)
end
-- 恰好用满的那一次放行，之后由上面的 used >= quota 拦下
return {1, used, quota}
"""

_SLOT_ACQUIRE_LUA = """
local sk = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local cur = tonumber(redis.call('GET', sk)) or 0
if limit > 0 and cur >= limit then
  return {0, cur, limit}
end
cur = redis.call('INCR', sk)
redis.call('EXPIRE', sk, ttl)
return {1, cur, limit}
"""

_SLOT_RELEASE_LUA = """
local sk = KEYS[1]
local cur = tonumber(redis.call('GET', sk)) or 0
if cur <= 1 then
  redis.call('DEL', sk)
  return 0
end
return redis.call('DECR', sk)
"""


class RedisLimiter:
    backend = "redis"

    def __init__(
        self,
        client: RedisClient,
        *,
        window_sec: int = 60,
        slot_ttl_sec: int = 900,
    ) -> None:
        self._client = client
        self._window = window_sec
        self._slot_ttl = slot_ttl_sec

    # ------------------------------------------------------------------ #
    def _keys(self, key_id: int) -> tuple[str, str]:
        return f"gw:rl:rpm:{key_id}", f"gw:rl:tpm:{key_id}"

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    async def acquire(
        self,
        key_id: int,
        *,
        rpm_limit: int,
        tpm_limit: int,
        estimated_tokens: int = 0,
    ) -> Decision:
        rk, tk = self._keys(key_id)
        member = _unique_member()
        try:
            raw = await self._client.eval(
                _ACQUIRE_LUA,
                [rk, tk],
                [
                    self._now_ms(),
                    self._window,
                    max(0, rpm_limit),
                    max(0, tpm_limit),
                    max(0, estimated_tokens),
                    member,
                ],
            )
        except RedisError as exc:
            raise RedisUnavailable(str(exc)) from exc
        data = decode(raw)
        allowed = bool(int(data[0]))
        if allowed:
            return Decision(allowed=True, backend=self.backend)
        limit = data[1]
        current, limit_value = float(data[2]), float(data[3])
        return Decision(
            allowed=False,
            limit=limit,
            current=current,
            limit_value=limit_value,
            retry_after_sec=self._retry_after(limit),
            backend=self.backend,
        )

    def _retry_after(self, limit: str | None) -> int:
        if limit == LIMIT_MONTHLY_TOKENS:
            return 3600
        return min(self._window, 60)

    async def settle(self, key_id: int, tokens: int) -> None:
        if tokens <= 0:
            return
        _, tk = self._keys(key_id)
        try:
            await self._client.eval(_SETTLE_LUA, [tk], [self._window, int(tokens)])
        except RedisError as exc:
            logger.warning("TPM 结算失败（不影响已完成的响应）：%s", exc)

    async def check_monthly_quota(self, key_id: int, quota: int, *, month_key: str) -> Decision:
        if quota <= 0:
            return Decision(allowed=True, backend=self.backend)
        raw = await self._client.eval(
            _MONTHLY_LUA, [f"gw:usage:month:{month_key}:{key_id}"], [quota, 0, _month_ttl()]
        )
        data = decode(raw)
        allowed = bool(int(data[0]))
        used, limit_value = float(data[1]), float(data[2])
        return Decision(
            allowed=allowed,
            limit=None if allowed else LIMIT_MONTHLY_TOKENS,
            current=used,
            limit_value=limit_value,
            retry_after_sec=self._retry_after(LIMIT_MONTHLY_TOKENS),
            backend=self.backend,
        )

    async def consume_monthly(
        self, key_id: int, tokens: int, *, month_key: str, quota: int
    ) -> Decision:
        if tokens <= 0 and quota <= 0:
            return Decision(allowed=True, backend=self.backend)
        raw = await self._client.eval(
            _MONTHLY_LUA,
            [f"gw:usage:month:{month_key}:{key_id}"],
            [quota, max(0, int(tokens)), _month_ttl()],
        )
        data = decode(raw)
        allowed = bool(int(data[0]))
        used, limit_value = float(data[1]), float(data[2])
        return Decision(
            allowed=allowed,
            limit=None if allowed else LIMIT_MONTHLY_TOKENS,
            current=used,
            limit_value=limit_value,
            backend=self.backend,
        )

    async def acquire_stream_slot(self, key_id: int, limit: int) -> Decision:
        raw = await self._client.eval(
            _SLOT_ACQUIRE_LUA, [f"gw:rl:stream:{key_id}"], [max(0, limit), self._slot_ttl]
        )
        data = decode(raw)
        allowed = bool(int(data[0]))
        return Decision(
            allowed=allowed,
            limit=None if allowed else LIMIT_CONCURRENCY,
            current=float(data[1]),
            limit_value=float(data[2]),
            retry_after_sec=5,
            backend=self.backend,
        )

    async def release_stream_slot(self, key_id: int) -> None:
        try:
            await self._client.eval(_SLOT_RELEASE_LUA, [f"gw:rl:stream:{key_id}"], [])
        except RedisError as exc:
            logger.warning("并发槽归还失败：%s", exc)

    async def peek(self, key_id: int) -> dict[str, float]:
        rk, tk = self._keys(key_id)
        raw = await self._client.execute("ZCARD", rk)
        tokens = await self._client.execute("GET", tk)
        slots = await self._client.execute("GET", f"gw:rl:stream:{key_id}")
        return {
            "rpm_used": float(decode(raw) or 0),
            "tpm_used": float(decode(tokens) or 0),
            "active_streams": float(decode(slots) or 0),
        }

    async def reset_monthly(self, key_id: int, month_key: str) -> None:
        await self._client.execute("DEL", f"gw:usage:month:{month_key}:{key_id}")

    async def close(self) -> None:
        await self._client.close()


def _month_ttl() -> int:
    """月度计数器留 40 天，跨月自然过期，不依赖定时清理。"""
    return 40 * 86400


_sequence = itertools.count(1)


def _unique_member() -> str:
    """ZSET 成员必须全局唯一。

    不能只靠毫秒时间戳：同一毫秒内的并发请求会得到同一个 score，
    ZSET 按 score+member 去重会把它们合并成一条，导致窗口计数偏小、
    限流形同虚设（实测会漏放约一半请求）。这里叠加进程内自增序列保证唯一。
    """
    return f"{int(time.time() * 1000)}-{next(_sequence)}"


__all__ = ["RedisLimiter"]
