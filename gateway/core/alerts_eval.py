"""告警评估（网关进程内后台任务）。

由 `BackgroundJobs` 按周期调用，也可由管理面「立即评估」触发。
只读旁路数据（`gw_request_log` 聚合 + 进程内运行时指标），不碰请求链路。

去重：同一规则在同一窗口内只触发一次，避免一个持续问题把事件表刷满。
"""

from __future__ import annotations

import logging
from typing import Any

from ..store import Store
from ..store.alerts import AlertRule

logger = logging.getLogger(__name__)

# 单次评估的规则上限，防止规则表被灌爆后拖慢评估
_MAX_RULES = 200


async def evaluate_rules(store: Store, gateway: Any = None) -> list[dict[str, Any]]:
    rules = await store.alerts.list_all(only_enabled=True)
    if not rules:
        return []
    if len(rules) > _MAX_RULES:
        logger.warning("告警规则过多（%d 条），只评估前 %d 条", len(rules), _MAX_RULES)
        rules = rules[:_MAX_RULES]

    active_streams = int(getattr(gateway, "active_streams", 0) or 0)
    fired: list[dict[str, Any]] = []
    cache: dict[tuple[int, str], Any] = {}

    for rule in rules:
        try:
            snapshot = await _snapshot_for(store, rule, cache)
        except Exception as exc:  # noqa: BLE001 - 单条规则失败不影响其它规则
            logger.warning("评估告警规则 %s 失败：%s", rule.name, exc)
            continue
        if snapshot.requests < rule.min_samples:
            continue
        # 传 `snapshot.as_dict`（camelCase）而不是 dataclass 本身：
        # `metric_value` 是按 camelCase 键取值的（与 `/dashboard/overview` 的
        # `metrics` 同一份约定）。早先误传 dataclass，导致每条规则都抛
        # AttributeError 被这里吞掉 —— 表现是「告警一条都不触发」但不报错。
        value = rule.metric_value(snapshot.as_dict, active_streams=active_streams)
        if value is None or not rule.compare(value):
            continue

        dedup = await store.alerts.recent_event_keys(rule.window_sec)
        if (rule.id, rule.scope_value) in dedup:
            continue

        message = _message(rule, value)
        try:
            await store.alerts.record_event(rule, value=value, message=message)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写告警事件失败：%s", exc)
            continue
        level = logger.error if rule.severity == "critical" else logger.warning
        level("告警触发：%s", message)
        fired.append(
            {
                "ruleId": rule.id,
                "ruleName": rule.name,
                "metric": rule.metric,
                "scopeType": rule.scope_type,
                "scopeValue": rule.scope_value,
                "value": round(value, 4),
                "threshold": rule.threshold,
                "severity": rule.severity,
                "message": message,
            }
        )
    return fired


async def _snapshot_for(store: Store, rule: AlertRule, cache: dict[tuple[int, str], Any]):  # type: ignore[no-untyped-def]
    """带缓存的窗口快照：同一窗口的规则共用一次聚合查询。"""
    scope_sql = ""
    params: tuple = ()
    if rule.scope_type == "model" and rule.scope_value:
        scope_sql = "model_name = ?"
        params = (rule.scope_value,)
    elif rule.scope_type == "key" and rule.scope_value:
        try:
            key_id = int(rule.scope_value)
        except ValueError:
            key_id = -1
        scope_sql = "key_id = ?"
        params = (key_id,)
    cache_key = (rule.window_sec, scope_sql + "|" + ",".join(str(p) for p in params))
    if cache_key not in cache:
        cache[cache_key] = await store.logs.snapshot(
            rule.window_sec, scope_sql=scope_sql, params=params
        )
    return cache[cache_key]


def _message(rule: AlertRule, value: float) -> str:
    symbols = {"gt": ">", "gte": "≥", "lt": "<", "lte": "≤"}
    scope = ""
    if rule.scope_type != "global" and rule.scope_value:
        scope = f"[{rule.scope_type}={rule.scope_value}] "
    display = f"{value:.4f}" if abs(value) < 100 else f"{value:.1f}"
    return (
        f"{scope}{rule.name}：{rule.metric} = {display} "
        f"{symbols.get(rule.comparator, rule.comparator)} {rule.threshold:g}"
    )


__all__ = ["evaluate_rules"]
