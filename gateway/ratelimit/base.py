"""限流契约与决策对象。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

# 命中哪一个限制，用于响应体与审计
LIMIT_RPM = "rpm"
LIMIT_TPM = "tpm"
LIMIT_MONTHLY_TOKENS = "monthly_token_quota"
LIMIT_CONCURRENCY = "concurrency"


@dataclass(slots=True)
class Decision:
    allowed: bool
    limit: str | None = None
    current: float = 0
    limit_value: float = 0
    retry_after_sec: int = 1
    backend: str = "memory"

    @property
    def reason(self) -> str:
        return f"{self.limit or 'none'} limit exceeded"

    def headers(self) -> dict[str, str]:
        """命中限制时按 OpenAI 风格回 429 与 Retry-After。"""
        if self.allowed:
            return {}
        return {
            "Retry-After": str(max(1, int(self.retry_after_sec))),
            "X-RateLimit-Limit": str(int(self.limit_value)),
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(max(1, int(self.retry_after_sec))),
        }


class Limiter(Protocol):
    backend: str

    async def acquire(
        self,
        key_id: int,
        *,
        rpm_limit: int,
        tpm_limit: int,
        estimated_tokens: int = 0,
    ) -> Decision:
        """请求入口：检查并与预留 RPM 配额。"""
        ...

    async def settle(self, key_id: int, tokens: int) -> None:
        """请求结束：把实际 token 计入 TPM 窗口。"""
        ...

    async def check_monthly_quota(self, key_id: int, quota: int, *, month_key: str) -> Decision:
        """按已用量粗检月度配额（权威判定在请求结束时扣减）。"""
        ...

    async def consume_monthly(self, key_id: int, tokens: int, *, month_key: str, quota: int) -> Decision:
        """请求结束：把实际 token 计入月度用量，超配额则拒绝后续请求。"""
        ...

    async def acquire_stream_slot(self, key_id: int, limit: int) -> Decision:
        """占用一个并发槽（SSE 长连接）。"""
        ...

    async def release_stream_slot(self, key_id: int) -> None:
        """归还并发槽。必须在请求结束/断连时调用。"""
        ...

    async def peek(self, key_id: int) -> dict[str, float]:
        """只读查询当前窗口用量，供管理端展示。"""
        ...

    async def reset_monthly(self, key_id: int, month_key: str) -> None:
        """清零某密钥的月度用量计数（运维动作，不动审计与账单）。"""
        ...

    async def close(self) -> None:
        ...


__all__ = [
    "Decision",
    "LIMIT_CONCURRENCY",
    "LIMIT_MONTHLY_TOKENS",
    "LIMIT_RPM",
    "LIMIT_TPM",
    "Limiter",
]
