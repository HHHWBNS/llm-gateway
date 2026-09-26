"""请求审计日志、对话采样、账单聚合。

写路径是**旁路**的：网关把记录投进内存队列后立刻返回事件循环，
由后台 flush 任务批量落库。这里提供批量写入与查询聚合两套方法。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..db import Database
from .common import day_start, dump_json, load_json, now_iso, window_start

STATUS_OK = "ok"
STATUS_UPSTREAM_ERROR = "upstream_error"
STATUS_RATE_LIMITED = "rate_limited"
STATUS_AUTH_ERROR = "auth_error"
STATUS_REJECTED = "rejected"
STATUS_CLIENT_ABORT = "client_abort"

USAGE_SOURCES = ("upstream", "estimated", "none")

# 列清单**不含** created_at：它由 RequestLog.to_row() 的最后一个元素提供，
# INSERT 时在 SQL 里显式追加（见 insert_many / upsert_many）。
#
# 这个约定必须严格维持，否则会出现两种只在 MySQL 上暴露的故障：
#   · 列清单也写 created_at → MySQL 报 1110 "Column 'created_at' specified twice"
#     （SQLite 静默容忍，于是"SQLite 全绿、MySQL 审计全丢"）
#   · 占位符个数与 to_row() 不一致 → MySQL 报 "not enough arguments for format string"
LOG_COLUMNS = (
    "trace_id, key_id, key_prefix, model_name, provider_id, provider_name, upstream_model, "
    "is_stream, status, http_status, error_code, error_message, prompt_tokens, completion_tokens, "
    "total_tokens, usage_source, ttft_ms, duration_ms, retry_count, candidate_index, cost, "
    "client_ip, user_agent, request_id, client_aborted"
)


@dataclass(slots=True)
class RequestLog:
    trace_id: str
    key_id: int | None = None
    key_prefix: str | None = None
    model_name: str | None = None
    provider_id: int | None = None
    provider_name: str | None = None
    upstream_model: str | None = None
    is_stream: bool = False
    status: str = STATUS_OK
    http_status: int = 200
    error_code: str | None = None
    error_message: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    usage_source: str = "none"
    ttft_ms: int | None = None
    duration_ms: int = 0
    retry_count: int = 0
    candidate_index: int = 0
    cost: float = 0.0
    client_ip: str | None = None
    user_agent: str | None = None
    request_id: str | None = None
    client_aborted: bool = False
    created_at: str | None = None
    # 同 traceId 二次写入时要覆盖的字段（用于「先记失败、成功后改写为成功」）。
    # 为 None 表示只插入、不覆盖，避免晚到的失败记录把成功记录擦成失败。
    updates: dict[str, Any] | None = None

    def to_row(self) -> tuple[Any, ...]:
        return (
            self.trace_id,
            self.key_id,
            self.key_prefix,
            (self.model_name or "")[:128] or None,
            self.provider_id,
            self.provider_name,
            self.upstream_model,
            1 if self.is_stream else 0,
            self.status,
            self.http_status,
            self.error_code,
            (self.error_message or "")[:512] or None,
            self.prompt_tokens,
            self.completion_tokens,
            self.total_tokens,
            self.usage_source,
            self.ttft_ms,
            self.duration_ms,
            self.retry_count,
            self.candidate_index,
            self.cost,
            self.client_ip,
            (self.user_agent or "")[:255] or None,
            self.request_id,
            1 if self.client_aborted else 0,
            self.created_at or now_iso(),
        )


@dataclass(slots=True)
class MetricsSnapshot:
    """一段窗口内的旁路指标。"""

    window_sec: int
    requests: int = 0
    success: int = 0
    errors: int = 0
    client_aborted: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0
    ttft_avg_ms: float | None = None
    ttft_p50_ms: int | None = None
    ttft_p95_ms: int | None = None
    duration_avg_ms: float | None = None
    stream_requests: int = 0

    @property
    def error_rate(self) -> float:
        return (self.errors / self.requests) if self.requests else 0.0

    @property
    def as_dict(self) -> dict[str, Any]:
        """camelCase 字典：管理面响应与告警规则取值**共用**这一份。

        为什么要显式映射而不是 `asdict()` 后改一个键：
        这个字典有两个消费者 —— `/admin/v1/dashboard/overview` 的 `metrics`
        （前端按 camelCase 读）与 `AlertRule.metric_value`
        （按 camelCase 取 `ttftP95Ms`/`totalTokens` 等）。
        两边键名必须完全一致，否则一端读到 `None`：前端显示成 `—`，
        告警规则则**静默不触发**（最难发现的那种坏法）。
        """
        return {
            "windowSec": self.window_sec,
            "requests": self.requests,
            "success": self.success,
            "errors": self.errors,
            "errorRate": round(self.error_rate, 6),
            "clientAborted": self.client_aborted,
            "promptTokens": self.prompt_tokens,
            "completionTokens": self.completion_tokens,
            "totalTokens": self.total_tokens,
            "cost": self.cost,
            "ttftAvgMs": self.ttft_avg_ms,
            "ttftP50Ms": self.ttft_p50_ms,
            "ttftP95Ms": self.ttft_p95_ms,
            "durationAvgMs": self.duration_avg_ms,
            "streamRequests": self.stream_requests,
        }


def _percentile(values: list[int], pct: float) -> int | None:
    """线性插值分位数。样本为空返回 None（展示为 —，不是 0）。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * pct
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return int(round(ordered[low] * (1 - frac) + ordered[high] * frac))


class RequestLogStore:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._dialect = getattr(db, "name", "sqlite")

    def _insert_ignore(self, sql: str) -> str:
        """把 INSERT 变成「冲突即忽略」的写法。

        两种库的语法完全不同，这里必须分开处理：
        - SQLite：`INSERT OR IGNORE INTO ...`
        - MySQL ：`INSERT IGNORE INTO ...`

        曾经这里统一替换成 `INSERT IGNORE`，在 SQLite 上直接语法错误，
        表现为「审计日志一条都写不进去」，而且因为走的是批量路径，
        错误信息只有一句 `near "IGNORE": syntax error`，很难定位。
        """
        if self._dialect == "mysql":
            return sql.replace("INSERT INTO", "INSERT IGNORE INTO", 1)
        return sql.replace("INSERT INTO", "INSERT OR IGNORE INTO", 1)

    async def insert_many(self, logs: list[RequestLog]) -> int:
        if not logs:
            return 0
        sql = f"INSERT INTO gw_request_log ({LOG_COLUMNS}, created_at) VALUES ({_placeholders()})"
        return await self._db.execute_many(sql, [log.to_row() for log in logs])

    async def upsert_many(self, logs: list[RequestLog]) -> int:
        """按 trace_id 幂等写入。

        语义：一行请求日志只对应一个 traceId。中途候选失败会先落一行，
        最终成功后用 `log.updates` 覆盖成成功状态。

        实现要点：批量 INSERT 一旦撞上唯一键，SQLite/MySQL 会**整批**失败，
        所以调用方（账本）必须先按 trace_id 去重；这里的 `INSERT IGNORE` 只是
        兜底（跨进程重放时才用得上）。覆盖语义不受影响：`updates` 走独立 UPDATE，
        而**不带** updates 的写入（晚到的失败）绝不覆盖已有行 ——
        否则会出现「响应成功但审计显示失败」的对账事故。
        """
        if not logs:
            return 0
        sql = f"INSERT INTO gw_request_log ({LOG_COLUMNS}, created_at) VALUES ({_placeholders()})"
        await self._db.execute_many(self._insert_ignore(sql), [log.to_row() for log in logs])

        for log in logs:
            if not log.updates:
                continue
            sets = ", ".join(f"{key} = ?" for key in log.updates)
            await self._db.execute(
                f"UPDATE gw_request_log SET {sets} WHERE trace_id = ?",
                (*log.updates.values(), log.trace_id),
            )
        return len(logs)

    async def get_by_trace(self, trace_id: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(
            "SELECT * FROM gw_request_log WHERE trace_id = ?", (trace_id,)
        )
        if not row:
            return None
        conv = await self._db.fetch_one(
            "SELECT messages, response_text FROM gw_conversation_log WHERE trace_id = ?", (trace_id,)
        )
        row["conversation"] = (
            {
                "messages": load_json(conv.get("messages"), []),
                "response_text": conv.get("response_text"),
            }
            if conv
            else None
        )
        return row

    async def search(
        self,
        *,
        trace_id: str | None = None,
        key_id: int | None = None,
        model_name: str | None = None,
        status: str | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        if trace_id:
            where.append("trace_id LIKE ?")
            params.append(f"{trace_id}%")
        if key_id:
            where.append("key_id = ?")
            params.append(key_id)
        if model_name:
            where.append("model_name = ?")
            params.append(model_name)
        if status:
            where.append("status = ?")
            params.append(status)
        if start:
            where.append("created_at >= ?")
            params.append(start)
        if end:
            where.append("created_at <= ?")
            params.append(end)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        total = int(
            await self._db.fetch_val(f"SELECT COUNT(*) FROM gw_request_log{clause}", tuple(params))
            or 0
        )
        rows = await self._db.fetch_all(
            f"SELECT * FROM gw_request_log{clause} ORDER BY id DESC "
            f"LIMIT {int(limit)} OFFSET {int(offset)}",
            tuple(params),
        )
        return rows, total

    # ------------------------------------------------------------------ #
    # 指标聚合（读路径，供监控大盘）
    # ------------------------------------------------------------------ #
    async def snapshot(self, window_sec: int, *, scope_sql: str = "", params: tuple = ()) -> MetricsSnapshot:
        start = window_start(window_sec)
        where = "created_at >= ?"
        args: list[Any] = [start]
        if scope_sql:
            where += f" AND {scope_sql}"
            args.extend(params)
        row = await self._db.fetch_one(
            "SELECT COUNT(*) AS requests, "
            "SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS success, "
            "SUM(CASE WHEN status NOT IN ('ok') THEN 1 ELSE 0 END) AS errors, "
            "SUM(client_aborted) AS client_aborted, "
            "SUM(prompt_tokens) AS prompt_tokens, "
            "SUM(completion_tokens) AS completion_tokens, "
            "SUM(total_tokens) AS total_tokens, "
            "SUM(cost) AS cost, "
            "SUM(CASE WHEN is_stream = 1 THEN 1 ELSE 0 END) AS stream_requests, "
            "AVG(duration_ms) AS duration_avg_ms "
            f"FROM gw_request_log WHERE {where}",
            tuple(args),
        ) or {}

        ttft_rows = await self._db.fetch_all(
            f"SELECT ttft_ms FROM gw_request_log WHERE {where} AND ttft_ms IS NOT NULL",
            tuple(args),
        )
        ttfts = [int(r["ttft_ms"]) for r in ttft_rows if r.get("ttft_ms") is not None]

        return MetricsSnapshot(
            window_sec=window_sec,
            requests=int(row.get("requests") or 0),
            success=int(row.get("success") or 0),
            errors=int(row.get("errors") or 0),
            client_aborted=int(row.get("client_aborted") or 0),
            prompt_tokens=int(row.get("prompt_tokens") or 0),
            completion_tokens=int(row.get("completion_tokens") or 0),
            total_tokens=int(row.get("total_tokens") or 0),
            cost=float(row.get("cost") or 0),
            ttft_avg_ms=round(sum(ttfts) / len(ttfts), 1) if ttfts else None,
            ttft_p50_ms=_percentile(ttfts, 0.50),
            ttft_p95_ms=_percentile(ttfts, 0.95),
            duration_avg_ms=(
                round(float(row["duration_avg_ms"]), 1) if row.get("duration_avg_ms") else None
            ),
            stream_requests=int(row.get("stream_requests") or 0),
        )

    async def by_model(self, window_sec: int, limit: int = 20) -> list[dict[str, Any]]:
        """按「对外模型名 × 供应商」聚合。

        返回一律 camelCase（管理面契约）：这些行会直接进 `/admin/v1/*` 的响应，
        让前端拿到 snake_case 再自己改名是没必要的耦合 —— SQL 里的 snake_case
        是表结构，不该泄漏到 API。
        """
        start = window_start(window_sec)
        rows = await self._db.fetch_all(
            "SELECT model_name, provider_name, "
            "COUNT(*) AS requests, "
            "SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS success, "
            "SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END) AS errors, "
            "SUM(total_tokens) AS total_tokens, SUM(cost) AS cost, "
            "AVG(duration_ms) AS avg_duration_ms "
            "FROM gw_request_log WHERE created_at >= ? GROUP BY model_name, provider_name "
            f"ORDER BY requests DESC LIMIT {int(limit)}",
            (start,),
        )
        ttft_rows = await self._db.fetch_all(
            "SELECT model_name, ttft_ms FROM gw_request_log "
            "WHERE created_at >= ? AND ttft_ms IS NOT NULL",
            (start,),
        )
        grouped: dict[str, list[int]] = {}
        for r in ttft_rows:
            grouped.setdefault(r["model_name"] or "", []).append(int(r["ttft_ms"]))
        for row in rows:
            name = row.pop("model_name", None) or ""
            samples = grouped.get(name, [])
            avg_duration = row.pop("avg_duration_ms", None)
            row["modelName"] = name
            row["providerName"] = row.pop("provider_name", None)
            row["ttftAvgMs"] = round(sum(samples) / len(samples), 1) if samples else None
            row["ttftP95Ms"] = _percentile(samples, 0.95)
            row["requests"] = int(row.get("requests") or 0)
            row["success"] = int(row.get("success") or 0)
            row["errors"] = int(row.get("errors") or 0)
            row["totalTokens"] = int(row.pop("total_tokens", 0) or 0)
            row["cost"] = round(float(row.get("cost") or 0), 6)
            row["errorRate"] = round(row["errors"] / row["requests"], 6) if row["requests"] else 0.0
            row["avgDurationMs"] = round(float(avg_duration), 1) if avg_duration else None
        return rows

    async def by_key(self, window_sec: int, limit: int = 20) -> list[dict[str, Any]]:
        start = window_start(window_sec)
        rows = await self._db.fetch_all(
            "SELECT key_id, key_prefix, COUNT(*) AS requests, SUM(total_tokens) AS total_tokens, "
            "SUM(cost) AS cost FROM gw_request_log WHERE created_at >= ? "
            f"GROUP BY key_id, key_prefix ORDER BY requests DESC LIMIT {int(limit)}",
            (start,),
        )
        for row in rows:
            row["keyId"] = row.pop("key_id", None)
            row["keyPrefix"] = row.pop("key_prefix", None)
            row["totalTokens"] = int(row.pop("total_tokens", 0) or 0)
            row["requests"] = int(row.get("requests") or 0)
            row["cost"] = round(float(row.get("cost") or 0), 6)
        return rows

    async def status_breakdown(self, window_sec: int) -> list[dict[str, Any]]:
        start = window_start(window_sec)
        rows = await self._db.fetch_all(
            "SELECT status, COUNT(*) AS requests FROM gw_request_log "
            "WHERE created_at >= ? GROUP BY status ORDER BY requests DESC",
            (start,),
        )
        return [{"status": r["status"], "requests": int(r["requests"] or 0)} for r in rows]

    async def timeseries(
        self, window_sec: int, buckets: int = 12, *, model_name: str | None = None
    ) -> list[dict[str, Any]]:
        """等分时间桶聚合，供大盘趋势图。

        时间解析放在 Python 里做：两种库返回的时间类型不同
        （SQLite 是 str，MySQL 是 datetime），统一在应用层归一
        比写两套 SQL 方言更可靠。
        """
        from datetime import timedelta

        from .common import parse_ts, utcnow

        buckets = max(1, min(buckets, 96))
        step = max(1, window_sec // buckets)
        where = "created_at >= ?"
        params: list[Any] = [window_start(window_sec)]
        if model_name:
            where += " AND model_name = ?"
            params.append(model_name)
        rows = await self._db.fetch_all(
            "SELECT created_at, status, total_tokens, cost, ttft_ms "
            f"FROM gw_request_log WHERE {where}",
            tuple(params),
        )
        series: list[dict[str, Any]] = [
            {
                "label": f"-{(buckets - i) * step}s",
                "requests": 0,
                "errors": 0,
                "tokens": 0,
                "cost": 0.0,
                "_ttft": [],
            }
            for i in range(buckets)
        ]
        now = utcnow()
        for row in rows:
            ts = parse_ts(row.get("created_at"))
            if ts is None:
                continue
            idx = buckets - 1 - int((now - ts).total_seconds() // step)
            if idx < 0 or idx >= buckets:
                continue
            bucket = series[idx]
            bucket["requests"] += 1
            if row.get("status") != STATUS_OK:
                bucket["errors"] += 1
            bucket["tokens"] += int(row.get("total_tokens") or 0)
            bucket["cost"] += float(row.get("cost") or 0)
            if row.get("ttft_ms") is not None:
                bucket["_ttft"].append(int(row["ttft_ms"]))
        for bucket in series:
            samples: list[int] = bucket.pop("_ttft")
            bucket["ttftAvgMs"] = round(sum(samples) / len(samples), 1) if samples else None
            bucket["cost"] = round(bucket["cost"], 6)
        del timedelta
        return series

    async def tokens_and_requests_since(self, since: str, *, key_id: int) -> tuple[int, int]:
        """某密钥自 `since` 起的 (token 总量, 请求数)。

        管控面用它算月度配额占比；网关内部用它做 `/keys/{id}/usage` 诊断。
        """
        row = await self._db.fetch_one(
            "SELECT COALESCE(SUM(total_tokens),0) AS tokens, COUNT(*) AS requests "
            "FROM gw_request_log WHERE key_id = ? AND created_at >= ?",
            (key_id, since),
        ) or {}
        return int(row.get("tokens") or 0), int(row.get("requests") or 0)

    async def purge_before(self, ts: str, *, batch_size: int = 2000) -> int:
        """删除 `created_at < ts` 的请求日志，返回删除行数。

        **分批删**而不是一条 `DELETE`：`gw_request_log` 是每请求一行，线上很快到百万级，
        一条大 DELETE 会长时间持锁并撑大回滚段（MySQL 尤其明显），
        期间会挡住审计写入。这里每批 2000 行，循环到删不动为止。

        SQL 同时兼容两种库，靠派生表绕开 MySQL 的限制
        （MySQL 不允许在 DELETE 的子查询里直接引用同一张目标表，
        套一层派生表 `AS _batch` 就合法了；SQLite 也接受这个写法）。
        """
        total = 0
        sql = (
            "DELETE FROM gw_request_log WHERE id IN ("
            "  SELECT id FROM ("
            "    SELECT id FROM gw_request_log WHERE created_at < ? ORDER BY id LIMIT ?"
            "  ) AS _batch"
            ")"
        )
        while True:
            deleted = await self._db.execute(sql, (ts, int(batch_size)))
            total += deleted
            if deleted < batch_size:
                return total


class ConversationLogStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert_many(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        payload = [
            (
                r["trace_id"],
                r.get("key_id"),
                r.get("model_name"),
                dump_json(r.get("messages")),
                (r.get("response_text") or "")[:20000],
            )
            for r in rows
        ]
        return await self._db.execute_many(
            "INSERT INTO gw_conversation_log (trace_id, key_id, model_name, messages, response_text) "
            "VALUES (?,?,?,?,?) ON CONFLICT (trace_id) DO NOTHING",
            payload,
        )

    async def purge_before(self, ts: str, *, batch_size: int = 2000) -> int:
        """删除 `created_at < ts` 的对话采样，返回删除行数。

        对话内容属于敏感数据，保留期通常应该**比请求日志更短**（见
        `GW_CONVERSATION_SAMPLE_RATE` 的合规说明）。不清理的话，
        开了采样之后它会一直长，而且长的是最不该长期留的那份数据。
        """
        total = 0
        sql = (
            "DELETE FROM gw_conversation_log WHERE id IN ("
            "  SELECT id FROM ("
            "    SELECT id FROM gw_conversation_log WHERE created_at < ? ORDER BY id LIMIT ?"
            "  ) AS _batch"
            ")"
        )
        while True:
            deleted = await self._db.execute(sql, (ts, int(batch_size)))
            total += deleted
            if deleted < batch_size:
                return total


def _created_at(log: RequestLog) -> str:
    """该条日志的写入时间（未显式设置时取当前时间）。"""
    return log.created_at or now_iso()


def _placeholders() -> str:
    """占位符个数必须与 `RequestLog.to_row()` 一致。

    `LOG_COLUMNS` 不含 created_at（它由 to_row 的最后一个元素提供），
    而 SQL 里写的是 `({LOG_COLUMNS}, created_at)`，所以个数是列表项数 + 1。

    踩过的坑：改列清单时忘了同步这里，会得到
    「MySQL: not enough arguments for format string；SQLite: 静默正常」。
    """
    return ",".join(["?"] * (len(LOG_COLUMNS.split(",")) + 1))


__all__ = [
    "ConversationLogStore",
    "MetricsSnapshot",
    "RequestLog",
    "RequestLogStore",
    "STATUS_AUTH_ERROR",
    "STATUS_CLIENT_ABORT",
    "STATUS_OK",
    "STATUS_RATE_LIMITED",
    "STATUS_REJECTED",
    "STATUS_UPSTREAM_ERROR",
    "day_start",
]
