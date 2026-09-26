"""账单聚合与成本报表（管控面）。

口径分两级，页面上要分清：

- **实时口径**：`gw_request_log`（日志副本）直接聚合，秒级可见；
- **账单口径**：`ctrl_billing_daily` 按天×密钥×模型滚动，导出与对账用这个。

两者同源。日聚合表存在的理由是：导出一个月数据时不想全表扫几百万行明细。
"""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from typing import Any

from ..db import Database
from .common import day_start, now_iso

BILLING_COLUMNS = (
    "stat_date, key_id, key_prefix, key_name, model_name, request_count, success_count, "
    "error_count, prompt_tokens, completion_tokens, total_tokens, cost"
)


class BillingStore:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._dialect = getattr(db, "name", "sqlite")

    async def rollup_day(self, stat_date: str | None = None) -> int:
        """把某天的日志副本聚合进账单表。先删该天旧行再写，重复执行结果一致。"""
        day = stat_date or day_start(0)
        start = f"{day} 00:00:00"
        end = f"{day} 23:59:59.999"

        rows = await self._db.fetch_all(
            "SELECT key_id, key_prefix, model_name, "
            "COUNT(*) AS request_count, "
            "SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS success_count, "
            "SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END) AS error_count, "
            "SUM(prompt_tokens) AS prompt_tokens, "
            "SUM(completion_tokens) AS completion_tokens, "
            "SUM(total_tokens) AS total_tokens, SUM(cost) AS cost "
            "FROM gw_request_log WHERE created_at >= ? AND created_at <= ? "
            "GROUP BY key_id, key_prefix, model_name",
            (start, end),
        )

        names: dict[int, str] = {}
        for key_row in await self._db.fetch_all("SELECT id, name FROM gw_api_key"):
            names[int(key_row["id"])] = key_row["name"]

        await self._db.execute("DELETE FROM ctrl_billing_daily WHERE stat_date = ?", (day,))
        if not rows:
            return 0

        payload = []
        for row in rows:
            key_id = int(row["key_id"] or 0)
            payload.append(
                (
                    day,
                    key_id,
                    row.get("key_prefix") or "",
                    names.get(key_id, ""),
                    row.get("model_name") or "",
                    int(row.get("request_count") or 0),
                    int(row.get("success_count") or 0),
                    int(row.get("error_count") or 0),
                    int(row.get("prompt_tokens") or 0),
                    int(row.get("completion_tokens") or 0),
                    int(row.get("total_tokens") or 0),
                    round(float(row.get("cost") or 0), 6),
                )
            )
        await self._db.execute_many(
            f"INSERT INTO ctrl_billing_daily ({BILLING_COLUMNS}) VALUES "
            f"({','.join(['?'] * len(BILLING_COLUMNS.split(',')))})",
            payload,
        )
        return len(payload)

    async def rollup_range(self, days: int = 7) -> int:
        total = 0
        for offset in range(max(1, days)):
            total += await self.rollup_day(day_start(offset))
        return total

    async def report(
        self,
        *,
        start_date: str,
        end_date: str,
        key_id: int | None = None,
        model_name: str | None = None,
        source: str = "realtime",
    ) -> dict[str, Any]:
        """报表。`source=realtime` 聚合日志副本，`source=daily` 聚合按天表。"""
        table = "ctrl_billing_daily" if source == "daily" else "gw_request_log"
        date_col = "stat_date" if source == "daily" else "created_at"
        key_col = "key_id"
        tokens_cols = (
            "SUM(request_count) AS requests, SUM(success_count) AS success, "
            "SUM(error_count) AS errors, SUM(prompt_tokens) AS prompt_tokens, "
            "SUM(completion_tokens) AS completion_tokens, SUM(total_tokens) AS total_tokens, "
            "SUM(cost) AS cost"
            if source == "daily"
            else
            "COUNT(*) AS requests, "
            "SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS success, "
            "SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END) AS errors, "
            "SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens, "
            "SUM(total_tokens) AS total_tokens, SUM(cost) AS cost"
        )

        where = [f"{date_col} >= ?", f"{date_col} <= ?"]
        params: list[Any] = [
            start_date if source == "daily" else f"{start_date} 00:00:00",
            end_date if source == "daily" else f"{end_date} 23:59:59.999",
        ]
        if key_id is not None:
            where.append(f"{key_col} = ?")
            params.append(key_id)
        if model_name:
            where.append("model_name = ?")
            params.append(model_name)
        clause = " AND ".join(where)

        summary = await self._db.fetch_one(
            f"SELECT {tokens_cols} FROM {table} WHERE {clause}", tuple(params)
        ) or {}

        if source == "daily":
            by_day = await self._db.fetch_all(
                "SELECT stat_date, SUM(request_count) AS requests, SUM(total_tokens) AS total_tokens, "
                f"SUM(cost) AS cost FROM {table} WHERE {clause} GROUP BY stat_date ORDER BY stat_date ASC",
                tuple(params),
            )
        else:
            by_day = await self._db.fetch_all(
                f"SELECT substr(created_at, 1, 10) AS stat_date, COUNT(*) AS requests, "
                f"SUM(total_tokens) AS total_tokens, SUM(cost) AS cost FROM {table} "
                f"WHERE {clause} GROUP BY substr(created_at, 1, 10) ORDER BY stat_date ASC",
                tuple(params),
            )

        by_key = await self._db.fetch_all(
            f"SELECT {key_col} AS key_id, COUNT(*) AS requests, SUM(total_tokens) AS total_tokens, "
            f"SUM(cost) AS cost FROM {table} WHERE {clause} GROUP BY {key_col} ORDER BY cost DESC",
            tuple(params),
        ) if source != "daily" else await self._db.fetch_all(
            "SELECT key_id, MAX(key_name) AS key_name, MAX(key_prefix) AS key_prefix, "
            "SUM(request_count) AS requests, SUM(total_tokens) AS total_tokens, SUM(cost) AS cost "
            f"FROM {table} WHERE {clause} GROUP BY key_id ORDER BY cost DESC",
            tuple(params),
        )

        by_model = await self._db.fetch_all(
            f"SELECT model_name, COUNT(*) AS requests, SUM(prompt_tokens) AS prompt_tokens, "
            f"SUM(completion_tokens) AS completion_tokens, SUM(total_tokens) AS total_tokens, "
            f"SUM(cost) AS cost FROM {table} WHERE {clause} "
            "GROUP BY model_name ORDER BY cost DESC",
            tuple(params),
        ) if source != "daily" else await self._db.fetch_all(
            "SELECT model_name, SUM(request_count) AS requests, SUM(prompt_tokens) AS prompt_tokens, "
            "SUM(completion_tokens) AS completion_tokens, SUM(total_tokens) AS total_tokens, "
            f"SUM(cost) AS cost FROM {table} WHERE {clause} GROUP BY model_name ORDER BY cost DESC",
            tuple(params),
        )

        name_map = {k.id: k.name for k in await _key_names(self._db)}

        def _int(value: Any) -> int:
            return int(value or 0)

        def _money(value: Any) -> float:
            return round(float(value or 0), 6)

        return {
            "range": {"start": start_date, "end": end_date},
            "source": source,
            "summary": {
                "requests": _int(summary.get("requests")),
                "success": _int(summary.get("success")),
                "errors": _int(summary.get("errors")),
                "promptTokens": _int(summary.get("prompt_tokens")),
                "completionTokens": _int(summary.get("completion_tokens")),
                "totalTokens": _int(summary.get("total_tokens")),
                "cost": _money(summary.get("cost")),
                "currency": "CNY",
            },
            "byDay": [
                {
                    "statDate": str(r.get("stat_date")),
                    "requests": _int(r.get("requests")),
                    "totalTokens": _int(r.get("total_tokens")),
                    "cost": _money(r.get("cost")),
                }
                for r in by_day
            ],
            "byKey": [
                {
                    "keyId": _int(r.get("key_id")),
                    "keyName": r.get("key_name") or name_map.get(_int(r.get("key_id")), "(已删除)"),
                    "keyPrefix": r.get("key_prefix") or "",
                    "requests": _int(r.get("requests")),
                    "totalTokens": _int(r.get("total_tokens")),
                    "cost": _money(r.get("cost")),
                }
                for r in by_key
            ],
            "byModel": [
                {
                    "modelName": r.get("model_name") or "",
                    "requests": _int(r.get("requests")),
                    "promptTokens": _int(r.get("prompt_tokens")),
                    "completionTokens": _int(r.get("completion_tokens")),
                    "totalTokens": _int(r.get("total_tokens")),
                    "cost": _money(r.get("cost")),
                }
                for r in by_model
            ],
        }


async def _key_names(db: Database) -> list[Any]:
    rows = await db.fetch_all("SELECT id, name FROM gw_api_key")

    class _Name:
        __slots__ = ("id", "name")

        def __init__(self, row: dict[str, Any]) -> None:
            self.id = int(row["id"])
            self.name = row["name"]

    return [_Name(r) for r in rows]


def month_bounds(month: str) -> tuple[str, str]:
    year, mon = int(month[:4]), int(month[5:7])
    first = date(year, mon, 1)
    last = date(year + (mon // 12), (mon % 12) + 1, 1) - timedelta(days=1)
    return first.isoformat(), last.isoformat()


def report_to_csv(report: dict[str, Any]) -> str:
    """成本报表导出为 CSV。调用方补 UTF-8 BOM，Excel 打开才不乱码。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["账单区间", f"{report['range']['start']} ~ {report['range']['end']}"])
    writer.writerow(["数据口径", report.get("source", "realtime")])
    writer.writerow([])
    writer.writerow(["【按天】"])
    writer.writerow(["日期", "请求数", "Token 总量", "成本(元)"])
    for row in report["byDay"]:
        writer.writerow([row["statDate"], row["requests"], row["totalTokens"], row["cost"]])
    writer.writerow([])
    writer.writerow(["【按密钥】"])
    writer.writerow(["密钥ID", "密钥名", "前缀", "请求数", "Token 总量", "成本(元)"])
    for row in report["byKey"]:
        writer.writerow(
            [
                row["keyId"],
                row["keyName"],
                row["keyPrefix"],
                row["requests"],
                row["totalTokens"],
                row["cost"],
            ]
        )
    writer.writerow([])
    writer.writerow(["【按模型】"])
    writer.writerow(["模型", "请求数", "输入Token", "输出Token", "Token 总量", "成本(元)"])
    for row in report["byModel"]:
        writer.writerow(
            [
                row["modelName"],
                row["requests"],
                row["promptTokens"],
                row["completionTokens"],
                row["totalTokens"],
                row["cost"],
            ]
        )
    writer.writerow([])
    summary = report["summary"]
    writer.writerow(["【合计】"])
    writer.writerow(["请求数", summary["requests"]])
    writer.writerow(["成功", summary["success"]])
    writer.writerow(["失败", summary["errors"]])
    writer.writerow(["输入Token", summary["promptTokens"]])
    writer.writerow(["输出Token", summary["completionTokens"]])
    writer.writerow(["Token 总量", summary["totalTokens"]])
    writer.writerow(["成本(元)", summary["cost"]])
    writer.writerow([])
    writer.writerow(["导出时间", now_iso()])
    return buf.getvalue()


__all__ = ["BillingStore", "month_bounds", "report_to_csv"]
