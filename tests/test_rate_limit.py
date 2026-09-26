"""限流层验证：真实 Redis 滑窗 + 内存降级 + 失败即放行。

跑法（在 llm-gateway 目录）：
    ..\\erp-agent\\.venv\\Scripts\\python.exe -m pytest tests/test_rate_limit.py -q
无 Redis 时 Redis 相关用例自动跳过，内存用例始终执行。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gateway.ratelimit.base import LIMIT_CONCURRENCY, LIMIT_RPM, LIMIT_TPM  # noqa: E402
from gateway.ratelimit.memory_limiter import MemoryLimiter  # noqa: E402
from gateway.ratelimit.redis_client import RedisClient, RedisError  # noqa: E402
from gateway.ratelimit.redis_limiter import RedisLimiter  # noqa: E402

REDIS_URL = "redis://127.0.0.1:6379/15"  # 用 15 号库，避免污染业务库


async def _redis_available() -> bool:
    client = RedisClient(REDIS_URL)
    try:
        return await client.ping()
    except RedisError:
        return False
    finally:
        await client.close()


@pytest.fixture(scope="module")
def redis_ok() -> bool:
    return asyncio.run(_redis_available())


@pytest.fixture
async def redis_limiter(redis_ok: bool):
    if not redis_ok:
        pytest.skip("本机没有可用的 Redis")
    client = RedisClient(REDIS_URL)
    limiter = RedisLimiter(client, window_sec=60)
    # 每个用例前清空 15 号库：限流状态必须从一个干净窗口开始，
    # 否则上一个用例的计数会漏到下一个用例（同 key_id 时会假失败）。
    await client.execute("FLUSHDB")
    try:
        yield limiter
    finally:
        await limiter.close()


# --------------------------------------------------------------------------- #
# 内存实现
# --------------------------------------------------------------------------- #
async def test_memory_rpm_blocks_after_limit():
    limiter = MemoryLimiter()
    for _ in range(3):
        d = await limiter.acquire(1, rpm_limit=3, tpm_limit=0)
        assert d.allowed
    blocked = await limiter.acquire(1, rpm_limit=3, tpm_limit=0)
    assert not blocked.allowed
    assert blocked.limit == LIMIT_RPM
    assert blocked.current >= 3
    await limiter.close()


async def test_memory_tpm_counts_settled_tokens():
    limiter = MemoryLimiter()
    d = await limiter.acquire(1, rpm_limit=0, tpm_limit=100, estimated_tokens=10)
    assert d.allowed
    await limiter.settle(1, 95)
    blocked = await limiter.acquire(1, rpm_limit=0, tpm_limit=100, estimated_tokens=10)
    assert not blocked.allowed
    assert blocked.limit == LIMIT_TPM
    await limiter.close()


async def test_memory_monthly_quota():
    limiter = MemoryLimiter()
    d = await limiter.consume_monthly(1, 100, month_key="2026-09", quota=150)
    assert d.allowed and d.current == 100
    # 第二次会超配额：拒绝，且不写账（current 停在 100）
    d2 = await limiter.consume_monthly(1, 100, month_key="2026-09", quota=150)
    assert not d2.allowed
    assert d2.current == 100
    # 恰好补满的那一次放行
    d3 = await limiter.consume_monthly(1, 50, month_key="2026-09", quota=150)
    assert d3.allowed and d3.current == 150
    # 用满后一律拒绝
    assert not (await limiter.consume_monthly(1, 1, month_key="2026-09", quota=150)).allowed
    # 换月不受影响
    assert (await limiter.check_monthly_quota(1, 150, month_key="2026-10")).allowed


async def test_memory_stream_slots():
    limiter = MemoryLimiter()
    assert (await limiter.acquire_stream_slot(1, 1)).allowed
    blocked = await limiter.acquire_stream_slot(1, 1)
    assert not blocked.allowed and blocked.limit == LIMIT_CONCURRENCY
    await limiter.release_stream_slot(1)
    assert (await limiter.acquire_stream_slot(1, 1)).allowed
    await limiter.close()


async def test_memory_window_slides():
    """窗口过期后额度自动恢复——这是「滑动」而非「固定」的判据。"""
    limiter = MemoryLimiter(window_sec=1)
    assert (await limiter.acquire(1, rpm_limit=1, tpm_limit=0)).allowed
    assert not (await limiter.acquire(1, rpm_limit=1, tpm_limit=0)).allowed
    await asyncio.sleep(1.05)
    assert (await limiter.acquire(1, rpm_limit=1, tpm_limit=0)).allowed
    await limiter.close()


# --------------------------------------------------------------------------- #
# Redis 实现（真实 Redis）
# --------------------------------------------------------------------------- #
async def test_redis_rpm_sliding_window(redis_limiter):
    for i in range(5):
        d = await redis_limiter.acquire(101, rpm_limit=5, tpm_limit=0)
        assert d.allowed, f"第 {i + 1} 次应放行"
    blocked = await redis_limiter.acquire(101, rpm_limit=5, tpm_limit=0)
    assert not blocked.allowed
    assert blocked.limit == LIMIT_RPM
    assert blocked.limit_value == 5


async def test_redis_tpm_reserve_and_settle(redis_limiter):
    """入口按预估预占、结束按实际结算；两者之和达到上限后必须拒绝。"""
    d = await redis_limiter.acquire(102, rpm_limit=0, tpm_limit=200, estimated_tokens=20)
    assert d.allowed
    # 结算实际用量：窗口内合计 20 + 180 = 200
    await redis_limiter.settle(102, 180)
    usage = await redis_limiter.peek(102)
    assert usage["tpm_used"] == 200
    # 再加 1 个 token 就超限，请求必须被挡在网关内（不发给上游）
    blocked = await redis_limiter.acquire(102, rpm_limit=0, tpm_limit=200, estimated_tokens=1)
    assert not blocked.allowed
    assert blocked.limit == LIMIT_TPM
    assert blocked.current == 201


async def test_redis_keys_are_isolated_per_key(redis_limiter):
    for _ in range(2):
        assert (await redis_limiter.acquire(201, rpm_limit=2, tpm_limit=0)).allowed
    assert not (await redis_limiter.acquire(201, rpm_limit=2, tpm_limit=0)).allowed
    # 另一个密钥不受影响
    assert (await redis_limiter.acquire(202, rpm_limit=2, tpm_limit=0)).allowed


async def test_redis_monthly_quota_is_atomic(redis_limiter):
    """并发扣减不会超发：10 个并发各扣 20，配额 100 → 恰好 5 个成功。"""
    results = await asyncio.gather(
        *[
            redis_limiter.consume_monthly(301, 20, month_key="2099-01", quota=100)
            for _ in range(10)
        ]
    )
    allowed = sum(1 for r in results if r.allowed)
    assert allowed == 5, f"并发扣减应恰好放行 5 个，实际 {allowed}"


async def test_redis_stream_slot(redis_limiter):
    assert (await redis_limiter.acquire_stream_slot(401, 2)).allowed
    assert (await redis_limiter.acquire_stream_slot(401, 2)).allowed
    assert not (await redis_limiter.acquire_stream_slot(401, 2)).allowed
    await redis_limiter.release_stream_slot(401)
    assert (await redis_limiter.acquire_stream_slot(401, 2)).allowed


async def test_redis_peek_reports_usage(redis_limiter):
    await redis_limiter.acquire(501, rpm_limit=10, tpm_limit=1000, estimated_tokens=7)
    usage = await redis_limiter.peek(501)
    assert usage["rpm_used"] == 1
    assert usage["tpm_used"] == 7
