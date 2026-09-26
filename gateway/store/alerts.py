"""告警规则与事件（管控面）。

评估在管控面做（数据都在这边：日志副本 + 从网关拉的运行时指标）。
同一规则在同一窗口内只触发一次（去重），避免一个持续问题把事件表刷满。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..db import Database
from .common import as_text, now_iso, window_start

METRICS = (
    "ttft_p95_ms",
    "ttft_avg_ms",
    "error_rate",
    "qps",
    "tokens_per_min",
    "active_streams",
    "requests",
)

SCOPES = ("global", "model", "key")
COMPARATORS = ("gt", "gte", "lt", "lte")
SEVERITIES = ("info", "warning", "critical")

_COLS = (
    "id, name, metric, scope_type, scope_value, comparator, threshold, window_sec, "
    "min_samples, severity, enabled, created_at, updated_at"
)


@dataclass(slots=True)
class AlertRule:
    id: int
    name: str
    metric: str
    scope_type: str
    scope_value: str | None
    comparator: str
    threshold: float
    window_sec: int
    min_samples: int
    severity: str
    enabled: bool
    created_at: str | None = None
    updated_at: str | None = None

    def compare(self, value: float) -> bool:
        if self.comparator == "gt":
            return value > self.threshold
        if self.comparator == "gte":
            return value >= self.threshold
        if self.comparator == "lt":
            return value < self.threshold
        if self.comparator == "lte":
            return value <= self.threshold
        return False

    def metric_value(self, metrics: dict[str, Any], *, active_streams: int = 0) -> float | None:
        """从指标快照里取本规则关心的值。取不到返回 None（= 不评估，不是 0）。

        `metrics` 必须是 **camelCase** 字典 —— 也就是
        `MetricsSnapshot.as_dict`，与 `/admin/v1/dashboard/overview` 的 `metrics`
        是同一份。键名对不上会全部取到 `None`，症状是「规则一条都不触发」。
        """
        if self.metric == "ttft_p95_ms":
            value = metrics.get("ttftP95Ms")
            return None if value is None else float(value)
        if self.metric == "ttft_avg_ms":
            value = metrics.get("ttftAvgMs")
            return None if value is None else float(value)
        if self.metric == "error_rate":
            return float(metrics.get("errorRate") or 0)
        if self.metric == "requests":
            return float(metrics.get("requests") or 0)
        if self.metric == "qps":
            window = int(metrics.get("windowSec") or 0)
            return (metrics.get("requests") or 0) / window if window else 0.0
        if self.metric == "tokens_per_min":
            window = int(metrics.get("windowSec") or 0)
            return (metrics.get("totalTokens") or 0) / (window / 60) if window else 0.0
        if self.metric == "active_streams":
            return float(active_streams)
        return None


def _from_row(row: dict[str, Any]) -> AlertRule:
    return AlertRule(
        id=int(row["id"]),
        name=row["name"],
        metric=row["metric"],
        scope_type=row["scope_type"],
        scope_value=row.get("scope_value"),
        comparator=row["comparator"],
        threshold=float(row["threshold"]),
        window_sec=int(row["window_sec"]),
        min_samples=int(row["min_samples"]),
        severity=row["severity"],
        enabled=bool(row["enabled"]),
        created_at=as_text(row.get("created_at")),
        updated_at=as_text(row.get("updated_at")),
    )


class AlertStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def list_all(self, *, only_enabled: bool = False) -> list[AlertRule]:
        sql = f"SELECT {_COLS} FROM ctrl_alert_rule"
        if only_enabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        return [_from_row(r) for r in await self._db.fetch_all(sql)]

    async def get(self, rule_id: int) -> AlertRule | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLS} FROM ctrl_alert_rule WHERE id = ?", (rule_id,)
        )
        return _from_row(row) if row else None

    async def create(self, payload: dict[str, Any]) -> int:
        now = now_iso()
        return await self._db.execute_returning_id(
            "INSERT INTO ctrl_alert_rule (name, metric, scope_type, scope_value, comparator, "
            "threshold, window_sec, min_samples, severity, enabled, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                payload["name"],
                payload["metric"],
                payload.get("scope_type", "global"),
                payload.get("scope_value"),
                payload.get("comparator", "gt"),
                float(payload["threshold"]),
                int(payload.get("window_sec", 300)),
                int(payload.get("min_samples", 5)),
                payload.get("severity", "warning"),
                1 if payload.get("enabled", True) else 0,
                now,
                now,
            ),
        )

    async def update(self, rule_id: int, changes: dict[str, Any]) -> bool:
        allowed = {
            "name",
            "metric",
            "scope_type",
            "scope_value",
            "comparator",
            "threshold",
            "window_sec",
            "min_samples",
            "severity",
            "enabled",
        }
        sets: list[str] = []
        params: list[Any] = []
        for key, value in changes.items():
            if key not in allowed:
                continue
            if key == "enabled":
                value = 1 if value else 0
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.append(now_iso())
        params.append(rule_id)
        return await self._db.execute(
            f"UPDATE ctrl_alert_rule SET {', '.join(sets)} WHERE id = ?", tuple(params)
        ) > 0

    async def delete(self, rule_id: int) -> bool:
        return await self._db.execute("DELETE FROM ctrl_alert_rule WHERE id = ?", (rule_id,)) > 0

    async def record_event(self, rule: AlertRule, *, value: float, message: str) -> int:
        return await self._db.execute_returning_id(
            "INSERT INTO ctrl_alert_event (rule_id, rule_name, metric, scope_type, scope_value, "
            "value, threshold, severity, message, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                rule.id,
                rule.name,
                rule.metric,
                rule.scope_type,
                rule.scope_value,
                round(float(value), 4),
                rule.threshold,
                rule.severity,
                message[:255],
                now_iso(),
            ),
        )

    async def list_events(
        self, *, limit: int = 50, offset: int = 0, severity: str | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        where = ""
        params: tuple = ()
        if severity:
            where = " WHERE severity = ?"
            params = (severity,)
        total = int(
            await self._db.fetch_val(f"SELECT COUNT(*) FROM ctrl_alert_event{where}", params) or 0
        )
        rows = await self._db.fetch_all(
            f"SELECT * FROM ctrl_alert_event{where} ORDER BY id DESC "
            f"LIMIT {int(limit)} OFFSET {int(offset)}",
            params,
        )
        return rows, total

    async def recent_event_keys(self, window_sec: int) -> set[tuple[int, str | None]]:
        rows = await self._db.fetch_all(
            "SELECT DISTINCT rule_id, scope_value FROM ctrl_alert_event WHERE created_at >= ?",
            (window_start(window_sec),),
        )
        return {(int(r["rule_id"]), r.get("scope_value")) for r in rows}


__all__ = [
    "AlertRule",
    "AlertStore",
    "COMPARATORS",
    "METRICS",
    "SCOPES",
    "SEVERITIES",
]
