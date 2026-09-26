"""内存滑动窗口限流（Redis 不可用时的降级）。

**必须知道它的语义边界**：状态在进程内存里，所以
- 单实例部署：与 Redis 版行为等价；
- 多实例部署：每个实例各持一份计数，实际放行量会被放大到 N 倍。

因此启动时若发生降级，会打一条 WARNING 并在 `/admin/v1/dashboard` 的
`limiter.degraded = true` 上体现，运维据此决定是修 Redis 还是接受风险。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque

from .base import (
    LIMIT_CONCURRENCY,
    LIMIT_MONTHLY_TOKENS,
    LIMIT_RPM,
    LIMIT_TPM,
    Decision,
)


class MemoryLimiter:
    backend = "memory"

    def __init__(self, *, window_sec: int = 60) -> None:
        self._window = window_sec
        self._rpm: dict[int, deque[float]] = {}
        self._tpm: dict[int, deque[tuple[float, int]]] = {}
        self._monthly: dict[tuple[str, int], int] = {}
        self._slots: dict[int, int] = {}
        self._lock = asyncio.Lock()

    @classmethod
    def available(cls) -> bool:
        return True

    # ------------------------------------------------------------------ #
    def _trim(self, now: float) -> None:
        cutoff = now - self._window
        for key_id, dq in list(self._rpm.items()):
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                self._rpm.pop(key_id, None)
        for key_id, dq in list(self._tpm.items()):
            while dq and dq[0][0] <= cutoff:
                dq.popleft()
            if not dq:
                self._tpm.pop(key_id, None)

    async def acquire(
        self,
        key_id: int,
        *,
        rpm_limit: int,
        tpm_limit: int,
        estimated_tokens: int = 0,
    ) -> Decision:
        async with self._lock:
            now = time.monotonic()
            self._trim(now)
            rpm_q = self._rpm.setdefault(key_id, deque())
            tpm_q = self._tpm.setdefault(key_id, deque())
            tpm_used = sum(n for _, n in tpm_q)

            if rpm_limit > 0 and len(rpm_q) >= rpm_limit:
                rpm_q.append(now)
                return Decision(
                    allowed=False,
                    limit=LIMIT_RPM,
                    current=len(rpm_q),
                    limit_value=rpm_limit,
                    retry_after_sec=self._window,
                    backend=self.backend,
                )
            if tpm_limit > 0 and (tpm_used + estimated_tokens) > tpm_limit:
                rpm_q.append(now)
                return Decision(
                    allowed=False,
                    limit=LIMIT_TPM,
                    current=tpm_used + estimated_tokens,
                    limit_value=tpm_limit,
                    retry_after_sec=self._window,
                    backend=self.backend,
                )
            rpm_q.append(now)
            if estimated_tokens > 0:
                tpm_q.append((now, estimated_tokens))
            return Decision(allowed=True, backend=self.backend)

    async def settle(self, key_id: int, tokens: int) -> None:
        if tokens <= 0:
            return
        async with self._lock:
            self._tpm.setdefault(key_id, deque()).append((time.monotonic(), int(tokens)))

    async def check_monthly_quota(self, key_id: int, quota: int, *, month_key: str) -> Decision:
        async with self._lock:
            used = self._monthly.get((month_key, key_id), 0)
        if quota <= 0:
            return Decision(allowed=True, current=used, backend=self.backend)
        allowed = used < quota
        return Decision(
            allowed=allowed,
            limit=None if allowed else LIMIT_MONTHLY_TOKENS,
            current=used,
            limit_value=quota,
            retry_after_sec=3600,
            backend=self.backend,
        )

    async def consume_monthly(
        self, key_id: int, tokens: int, *, month_key: str, quota: int
    ) -> Decision:
        """与 Redis 版语义严格一致：恰好用满的那次放行，超出才拒，且拒绝时不写账。"""
        add = max(0, int(tokens))
        async with self._lock:
            used = self._monthly.get((month_key, key_id), 0)
            if quota <= 0:
                self._monthly[(month_key, key_id)] = used + add
                return Decision(allowed=True, current=used + add, backend=self.backend)
            if used >= quota:
                return Decision(
                    allowed=False,
                    limit=LIMIT_MONTHLY_TOKENS,
                    current=used,
                    limit_value=quota,
                    retry_after_sec=3600,
                    backend=self.backend,
                )
            if add > 0 and used + add > quota:
                return Decision(
                    allowed=False,
                    limit=LIMIT_MONTHLY_TOKENS,
                    current=used,
                    limit_value=quota,
                    retry_after_sec=3600,
                    backend=self.backend,
                )
            used += add
            self._monthly[(month_key, key_id)] = used
        return Decision(allowed=True, current=used, limit_value=quota, backend=self.backend)

    async def acquire_stream_slot(self, key_id: int, limit: int) -> Decision:
        async with self._lock:
            current = self._slots.get(key_id, 0)
            if limit > 0 and current >= limit:
                return Decision(
                    allowed=False,
                    limit=LIMIT_CONCURRENCY,
                    current=current,
                    limit_value=limit,
                    retry_after_sec=5,
                    backend=self.backend,
                )
            current += 1
            self._slots[key_id] = current
            return Decision(
                allowed=True, current=current, limit_value=limit, backend=self.backend
            )

    async def release_stream_slot(self, key_id: int) -> None:
        async with self._lock:
            current = self._slots.get(key_id, 0)
            if current <= 1:
                self._slots.pop(key_id, None)
            else:
                self._slots[key_id] = current - 1

    async def peek(self, key_id: int) -> dict[str, float]:
        async with self._lock:
            now = time.monotonic()
            self._trim(now)
            return {
                "rpm_used": float(len(self._rpm.get(key_id, ()))),
                "tpm_used": float(sum(n for _, n in self._tpm.get(key_id, ()))),
                "active_streams": float(self._slots.get(key_id, 0)),
            }

    async def reset_monthly(self, key_id: int, month_key: str) -> None:
        async with self._lock:
            self._monthly.pop((month_key, key_id), None)

    async def close(self) -> None:
        self._rpm.clear()
        self._tpm.clear()
        self._monthly.clear()
        self._slots.clear()


__all__ = ["MemoryLimiter"]
