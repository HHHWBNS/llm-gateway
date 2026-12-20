"""模型路由：负载均衡 + 熔断 + 故障转移 + 供应商并发闸门。

这里只做**决策**（选谁、跳谁、记谁失败），不发请求也不碰 SSE ——
发请求在 `core/proxy.py`，转发在 `core/sse.py`。分开的理由是路由逻辑
需要被单测密集覆盖，而它一旦和 IO 混在一起就没法快速验证。

负载均衡：同优先级内按 `weight` 做**平滑加权轮询**（smooth WRR）。
不用随机加权的原因：随机会让小权重候选长期空转、并在小样本下产生长尾不均衡；
平滑 WRR 在任意请求数下分布都与权重严格成比例。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from ..adapters import AdapterError
from ..config import Settings
from ..store.models import RouteTarget

logger = logging.getLogger(__name__)

HEALTH_HEALTHY = "healthy"
HEALTH_DEGRADED = "degraded"
HEALTH_DOWN = "down"
HEALTH_UNKNOWN = "unknown"


@dataclass(slots=True)
class Candidate:
    """一个候选，附带它的调度元信息。"""

    target: RouteTarget
    index: int

    @property
    def key(self) -> str:
        return self.target.candidate_key

    @property
    def provider_id(self) -> int:
        return self.target.provider_id


@dataclass(slots=True)
class BreakerState:
    failures: int = 0
    opened_at: float | None = None
    half_open_inflight: bool = False
    last_error: str | None = None

    def is_open(self, cooldown: float, now: float) -> bool:
        if self.opened_at is None:
            return False
        return (now - self.opened_at) < cooldown

    def cooldown_elapsed(self, cooldown: float, now: float) -> bool:
        if self.opened_at is None:
            return False
        return (now - self.opened_at) >= cooldown


@dataclass(slots=True)
class RouterStats:
    """运行态快照，管理端「网关保护」卡片用。"""

    breakers: list[dict[str, object]] = field(default_factory=list)
    inflight: dict[str, int] = field(default_factory=dict)
    max_conns: dict[str, int] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)


def classify_error(exc: BaseException) -> tuple[bool, str, int]:
    """把异常归类成 (是否算供应商故障, 错误码, HTTP 状态)。

    口径（与《计费与容错策略方案》一致）：
    - 网络异常 / 超时 / 上游 5xx / 429 → **算**供应商故障，累计熔断；
    - 上游 4xx（400/404 等）→ **不算**供应商故障。这是调用方请求的问题，
      把供应商熔断掉只会让正常流量一起挂掉；
    - 输出不符合契约 → 不算（由上层回喂重试）。
    """
    if isinstance(exc, AdapterError):
        status = exc.status
        if status >= 500 or status == 429:
            return True, f"upstream_{status}", status
        return False, f"upstream_{status}", status
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True, type(exc).__name__, 504
    return True, type(exc).__name__, 502


class Router:
    """候选选择与保护状态。线程/协程安全由单个事件循环保证，不需锁。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._breakers: dict[str, BreakerState] = {}
        self._inflight: dict[int, int] = {}
        self._counts: dict[str, int] = {}
        # 平滑 WRR 的当前权重
        self._swrr: dict[str, int] = {}

    # ------------------------------------------------------------------ #
    # 候选链
    # ------------------------------------------------------------------ #
    def order(self, targets: list[RouteTarget], *, need_stream: bool = False) -> list[RouteTarget]:
        """排候选：先按 priority 分组，组内平滑加权轮询；熔断打开的排到最后。

        熔断打开的候选**不被删除**：如果所有候选都熔断了，仍然要尝试
        （宁可打一次可能失败的请求，也不要直接对客户端 503），
        并且「跳过」这件事会体现在审计日志的 retry_count 里。
        """
        usable = [t for t in targets if t.weight > 0]
        if need_stream:
            usable = [t for t in usable if t.supports_stream]
        if not usable:
            return []

        priorities = sorted({t.priority for t in usable})
        ordered: list[RouteTarget] = []
        open_ones: list[RouteTarget] = []
        now = time.monotonic()
        cooldown = self._settings.breaker_cooldown_sec

        for priority in priorities:
            group = [t for t in usable if t.priority == priority]
            ready = [t for t in group if not self._skip(t, now, cooldown)]
            skipped = [t for t in group if self._skip(t, now, cooldown)]
            ordered.extend(self._smooth_wrr(ready))
            open_ones.extend(skipped)

        ordered.extend(open_ones)
        return ordered

    def order_groups(self, groups: list[list[RouteTarget]]) -> list[RouteTarget]:
        """按档位顺序排列多组候选（每组是一个对外模型名）。

        组内沿用 `order`（优先级升序 / 同优先级平滑加权轮询），组间按传入顺序；
        熔断打开或半开探测中的候选**统一排到所有可用候选之后** —— 否则首选档位的
        坏模型已经熔断，却还会排在下一档健康模型前面被先试一次。
        """
        ready: list[RouteTarget] = []
        blocked: list[RouteTarget] = []
        for group in groups:
            ordered = self.order(group)
            now = time.monotonic()
            cooldown = self._settings.breaker_cooldown_sec
            for target in ordered:
                if self._skip(target, now, cooldown):
                    blocked.append(target)
                else:
                    ready.append(target)
        return [*ready, *blocked]

    def _skip(self, target: RouteTarget, now: float, cooldown: float) -> bool:
        state = self._breakers.get(target.candidate_key)
        if state is None:
            return False
        if state.is_open(cooldown, now):
            return True
        if state.cooldown_elapsed(cooldown, now) and state.half_open_inflight:
            # 半开状态只放一个探测请求，其余请求继续跳过
            return True
        return False

    def _smooth_wrr(self, group: list[RouteTarget]) -> list[RouteTarget]:
        """平滑加权轮询：返回这一轮的候选顺序（第一个是首选）。

        实现的是经典 SWRR —— 每轮给每个候选加上自己的权重，
        选当前权重最大者，选中后减去总权重。这样分布严格与权重成比例，
        且不会出现「连续同一个候选」的突发。
        """
        if not group:
            return []
        if len(group) == 1:
            return list(group)
        total = sum(max(1, t.weight) for t in group)
        for target in group:
            key = target.candidate_key
            self._swrr[key] = self._swrr.get(key, 0) + max(1, target.weight)
        ranked = sorted(
            group,
            key=lambda t: (-self._swrr.get(t.candidate_key, 0), t.model_id),
        )
        winner = ranked[0]
        self._swrr[winner.candidate_key] = self._swrr.get(winner.candidate_key, 0) - total
        # 其余候选保持原顺序，排在首选之后（真正的负载均衡只体现在首选上）
        rest = [t for t in group if t.candidate_key != winner.candidate_key]
        return [winner, *rest]

    # ------------------------------------------------------------------ #
    # 熔断
    # ------------------------------------------------------------------ #
    def record_success(self, target: RouteTarget) -> None:
        state = self._breakers.get(target.candidate_key)
        if state is not None:
            state.failures = 0
            state.opened_at = None
            state.half_open_inflight = False
            state.last_error = None

    def record_failure(self, target: RouteTarget, reason: str) -> bool:
        """记一次失败。返回是否**因此**打开了熔断（用于日志与审计）。"""
        state = self._breakers.setdefault(target.candidate_key, BreakerState())
        state.failures += 1
        state.last_error = reason[:255]
        state.half_open_inflight = False
        threshold = self._settings.breaker_failure_threshold
        if threshold > 0 and state.failures >= threshold and state.opened_at is None:
            state.opened_at = time.monotonic()
            logger.warning(
                "熔断打开：provider=%s model=%s 连续失败 %d 次（%s）",
                target.provider_name,
                target.upstream_model,
                state.failures,
                state.last_error,
            )
            return True
        if state.opened_at is not None:
            # 半开探测失败：重新计时
            state.opened_at = time.monotonic()
        return False

    def mark_half_open(self, target: RouteTarget) -> None:
        """冷却结束后的第一个请求作为探测请求。"""
        state = self._breakers.get(target.candidate_key)
        if state is not None and state.opened_at is not None:
            state.half_open_inflight = True

    # ------------------------------------------------------------------ #
    # 供应商并发闸门
    # ------------------------------------------------------------------ #
    def try_acquire(self, target: RouteTarget) -> bool:
        """尝试占用一个供应商并发位；返回 False 表示该供应商已满。"""
        limit = target.max_conns
        if limit <= 0:
            return True
        current = self._inflight.get(target.provider_id, 0)
        if current >= limit:
            return False
        self._inflight[target.provider_id] = current + 1
        return True

    def release(self, target: RouteTarget) -> None:
        current = self._inflight.get(target.provider_id, 0)
        if current <= 1:
            self._inflight.pop(target.provider_id, None)
        else:
            self._inflight[target.provider_id] = current - 1

    def count(self, key: str) -> None:
        self._counts[key] = self._counts.get(key, 0) + 1

    # ------------------------------------------------------------------ #
    # 观测
    # ------------------------------------------------------------------ #
    def snapshot(self, *, max_conns: dict[int, int] | None = None) -> RouterStats:
        now = time.monotonic()
        cooldown = self._settings.breaker_cooldown_sec
        breakers: list[dict[str, object]] = []
        for key, state in sorted(self._breakers.items()):
            if state.opened_at is None:
                state_name = "closed"
                remaining = 0
            else:
                remaining = max(0, int(cooldown - (now - state.opened_at)))
                state_name = "open" if remaining > 0 else "half_open"
            breakers.append(
                {
                    "key": key,
                    "state": state_name,
                    "failures": state.failures,
                    "cooldown_remaining_sec": remaining,
                    "last_error": state.last_error,
                }
            )
        conns = max_conns or {}
        return RouterStats(
            breakers=breakers,
            inflight={str(pid): n for pid, n in sorted(self._inflight.items())},
            max_conns={str(pid): n for pid, n in sorted(conns.items())},
            counts=dict(self._counts),
        )

    def reset_breakers(self) -> int:
        count = len(self._breakers)
        self._breakers.clear()
        self._swrr.clear()
        return count


__all__ = [
    "BreakerState",
    "Candidate",
    "HEALTH_DEGRADED",
    "HEALTH_DOWN",
    "HEALTH_HEALTHY",
    "HEALTH_UNKNOWN",
    "Router",
    "RouterStats",
    "classify_error",
]
