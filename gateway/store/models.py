"""模型与供应商仓储。

路由查询是热点：`list_route_targets(model_name)` 一次 JOIN 拿齐调度所需的全部字段，
避免每请求多次查库。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import AUTO_MODEL_NAME
from ..db import Database, DuplicateError
from .common import as_text, dump_json, load_json, now_iso, parse_ts

PLUGINS = ("deepseek", "openai", "ollama")


@dataclass(slots=True)
class Provider:
    id: int
    name: str
    plugin: str
    base_url: str
    api_key: str | None
    extra: dict[str, Any]
    timeout_ms: int
    connect_ms: int
    max_conns: int
    enabled: bool
    health_state: str
    health_at: str | None
    health_error: str | None
    remark: str | None

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)


@dataclass(slots=True)
class RouteTarget:
    """一次对外请求可用的一个候选（模型实例 × 供应商）。"""

    model_id: int
    model_name: str
    upstream_model: str
    provider_id: int
    provider_name: str
    plugin: str
    base_url: str
    api_key: str | None
    extra: dict[str, Any]
    timeout_ms: int
    connect_ms: int
    max_conns: int
    weight: int
    priority: int
    supports_stream: bool
    max_tokens_cap: int | None
    price_in: float
    price_out: float
    currency: str
    health_state: str
    p95_ttft_ms: int | None

    @property
    def candidate_key(self) -> str:
        return f"{self.provider_id}:{self.model_id}"


@dataclass(slots=True)
class ModelView:
    id: int
    provider_id: int
    provider_name: str
    provider_enabled: bool
    plugin: str
    model_name: str
    upstream_model: str
    weight: int
    priority: int
    enabled: bool
    supports_stream: bool
    max_tokens_cap: int | None
    context_window: int | None
    unit: str
    price_in: float
    price_out: float
    currency: str
    health_state: str
    health_at: str | None
    p95_ttft_ms: int | None
    health_error: str | None
    created_at: str | None = None
    updated_at: str | None = None
    # 运行态（由路由层注入，不落库）
    runtime: dict[str, Any] = field(default_factory=dict)
    # 能力探测：None = 未探测。**必须与健康状态分开** ——
    # 「上游活着」不等于「这个模型能被业务用」：很多模型能正常对话，
    # 却不接受强制函数调用（`tool_choice`），而调用方（如 erp-agent）每次
    # 结构化调用都强制走函数调用，于是表现为「一用就 400」。
    supports_tools: bool | None = None
    tools_probe_at: str | None = None
    tools_probe_error: str | None = None
    # 完整能力探测（chat/stream/tools/tools_auto/reasoning/json/vision），None=从未探测
    capabilities: dict[str, Any] | None = None


PROVIDER_COLUMNS = (
    "id, name, plugin, base_url, api_key_enc, extra_json, timeout_ms, connect_ms, "
    "max_conns, enabled, health_state, health_at, health_error, remark"
)


def _provider_from_row(row: dict[str, Any]) -> Provider:
    return Provider(
        id=int(row["id"]),
        name=row["name"],
        plugin=row["plugin"],
        base_url=row["base_url"],
        api_key=row.get("api_key_enc"),
        extra=load_json(row.get("extra_json"), {}) or {},
        timeout_ms=int(row.get("timeout_ms") or 300000),
        connect_ms=int(row.get("connect_ms") or 10000),
        max_conns=int(row.get("max_conns") or 64),
        enabled=bool(row.get("enabled")),
        health_state=row.get("health_state") or "unknown",
        health_at=as_text(row.get("health_at")),
        health_error=row.get("health_error"),
        remark=row.get("remark"),
    )


class ProviderStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def list_all(self) -> list[Provider]:
        rows = await self._db.fetch_all(
            f"SELECT {PROVIDER_COLUMNS} FROM gw_provider ORDER BY id ASC"
        )
        return [_provider_from_row(r) for r in rows]

    async def list_enabled(self) -> list[Provider]:
        rows = await self._db.fetch_all(
            f"SELECT {PROVIDER_COLUMNS} FROM gw_provider WHERE enabled = 1 ORDER BY id ASC"
        )
        return [_provider_from_row(r) for r in rows]

    async def get(self, provider_id: int) -> Provider | None:
        row = await self._db.fetch_one(
            f"SELECT {PROVIDER_COLUMNS} FROM gw_provider WHERE id = ?", (provider_id,)
        )
        return _provider_from_row(row) if row else None

    async def get_by_name(self, name: str) -> Provider | None:
        row = await self._db.fetch_one(
            f"SELECT {PROVIDER_COLUMNS} FROM gw_provider WHERE name = ?", (name,)
        )
        return _provider_from_row(row) if row else None

    async def create(
        self,
        *,
        name: str,
        plugin: str,
        base_url: str,
        api_key: str | None,
        extra: dict[str, Any] | None = None,
        timeout_ms: int = 300000,
        connect_ms: int = 10000,
        max_conns: int = 64,
        enabled: bool = True,
        remark: str | None = None,
    ) -> int:
        now = now_iso()
        return await self._db.execute_returning_id(
            "INSERT INTO gw_provider (name, plugin, base_url, api_key_enc, extra_json, "
            "timeout_ms, connect_ms, max_conns, enabled, remark, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                name,
                plugin,
                base_url.rstrip("/"),
                api_key,
                dump_json(extra or {}),
                timeout_ms,
                connect_ms,
                max_conns,
                1 if enabled else 0,
                remark,
                now,
                now,
            ),
        )

    async def update(self, provider_id: int, changes: dict[str, Any]) -> bool:
        allowed = {
            "name",
            "plugin",
            "base_url",
            "api_key_enc",
            "extra_json",
            "timeout_ms",
            "connect_ms",
            "max_conns",
            "enabled",
            "remark",
            "health_state",
            "health_at",
            "health_error",
        }
        sets: list[str] = []
        params: list[Any] = []
        for key, value in changes.items():
            if key not in allowed:
                continue
            if key == "enabled":
                value = 1 if value else 0
            if key == "base_url" and isinstance(value, str):
                value = value.rstrip("/")
            if key == "extra_json" and not isinstance(value, str):
                value = dump_json(value or {})
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.append(now_iso())
        params.append(provider_id)
        affected = await self._db.execute(
            f"UPDATE gw_provider SET {', '.join(sets)} WHERE id = ?", tuple(params)
        )
        return affected > 0

    async def delete(self, provider_id: int) -> bool:
        affected = await self._db.execute("DELETE FROM gw_provider WHERE id = ?", (provider_id,))
        return affected > 0

    async def mark_health(
        self, provider_id: int, state: str, error: str | None = None
    ) -> None:
        await self._db.execute(
            "UPDATE gw_provider SET health_state = ?, health_at = ?, health_error = ? WHERE id = ?",
            (state, now_iso(), (error or "")[:255] or None, provider_id),
        )


MODEL_SELECT = """
SELECT m.id, m.provider_id, m.model_name, m.upstream_model, m.weight, m.priority, m.enabled,
       m.supports_stream, m.max_tokens_cap, m.context_window, m.unit, m.price_in, m.price_out,
       m.price_currency, m.health_state, m.health_at, m.p95_ttft_ms, m.last_error,
       m.supports_tools, m.tools_probe_at, m.tools_probe_error, m.capabilities_json,
       m.created_at, m.updated_at,
       p.name AS provider_name, p.enabled AS provider_enabled, p.plugin AS plugin
FROM gw_model m
JOIN gw_provider p ON p.id = m.provider_id
"""


def _model_view(row: dict[str, Any]) -> ModelView:
    raw_tools = row.get("supports_tools")
    return ModelView(
        id=int(row["id"]),
        provider_id=int(row["provider_id"]),
        provider_name=row["provider_name"],
        provider_enabled=bool(row["provider_enabled"]),
        plugin=row["plugin"],
        model_name=row["model_name"],
        upstream_model=row["upstream_model"],
        weight=int(row["weight"]),
        priority=int(row["priority"]),
        enabled=bool(row["enabled"]),
        supports_stream=bool(row["supports_stream"]),
        max_tokens_cap=row["max_tokens_cap"],
        context_window=row["context_window"],
        unit=row["unit"],
        price_in=float(row["price_in"] or 0),
        price_out=float(row["price_out"] or 0),
        currency=row["price_currency"],
        health_state=row["health_state"],
        health_at=as_text(row["health_at"]),
        p95_ttft_ms=row["p95_ttft_ms"],
        health_error=row["last_error"],
        created_at=as_text(row["created_at"]),
        updated_at=as_text(row["updated_at"]),
        supports_tools=None if raw_tools is None else bool(raw_tools),
        tools_probe_at=as_text(row.get("tools_probe_at")),
        tools_probe_error=row.get("tools_probe_error"),
        capabilities=load_json(row.get("capabilities_json"), None),
    )


class ModelStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def list_all(self, *, only_enabled: bool = False) -> list[ModelView]:
        sql = MODEL_SELECT
        if only_enabled:
            sql += " WHERE m.enabled = 1 AND p.enabled = 1"
        sql += " ORDER BY m.model_name ASC, m.priority ASC, m.id ASC"
        rows = await self._db.fetch_all(sql)
        return [_model_view(r) for r in rows]

    async def get(self, model_id: int) -> ModelView | None:
        row = await self._db.fetch_one(f"{MODEL_SELECT} WHERE m.id = ?", (model_id,))
        return _model_view(row) if row else None

    async def distinct_model_names(self) -> list[str]:
        rows = await self._db.fetch_all(
            "SELECT DISTINCT model_name FROM gw_model WHERE enabled = 1 ORDER BY model_name ASC"
        )
        return [r["model_name"] for r in rows]

    async def create(
        self,
        *,
        provider_id: int,
        model_name: str,
        upstream_model: str,
        weight: int = 100,
        priority: int = 100,
        enabled: bool = True,
        supports_stream: bool = True,
        max_tokens_cap: int | None = None,
        context_window: int | None = None,
        unit: str = "token",
        price_in: float = 0.0,
        price_out: float = 0.0,
    ) -> int:
        now = now_iso()
        return await self._db.execute_returning_id(
            "INSERT INTO gw_model (provider_id, model_name, upstream_model, weight, priority, "
            "enabled, supports_stream, max_tokens_cap, context_window, unit, price_in, price_out, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                provider_id,
                model_name,
                upstream_model,
                weight,
                priority,
                1 if enabled else 0,
                1 if supports_stream else 0,
                max_tokens_cap,
                context_window,
                unit,
                price_in,
                price_out,
                now,
                now,
            ),
        )

    async def update(self, model_id: int, changes: dict[str, Any]) -> bool:
        allowed = {
            "provider_id",
            "model_name",
            "upstream_model",
            "weight",
            "priority",
            "enabled",
            "supports_stream",
            "max_tokens_cap",
            "context_window",
            "unit",
            "price_in",
            "price_out",
            "health_state",
            "health_at",
            "p95_ttft_ms",
            "last_error",
            "supports_tools",
            "tools_probe_at",
            "tools_probe_error",
            "capabilities_json",
        }
        sets: list[str] = []
        params: list[Any] = []
        for key, value in changes.items():
            if key not in allowed:
                continue
            if key in ("enabled", "supports_stream"):
                value = 1 if value else 0
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.append(now_iso())
        params.append(model_id)
        affected = await self._db.execute(
            f"UPDATE gw_model SET {', '.join(sets)} WHERE id = ?", tuple(params)
        )
        return affected > 0

    async def delete(self, model_id: int) -> bool:
        affected = await self._db.execute("DELETE FROM gw_model WHERE id = ?", (model_id,))
        return affected > 0

    async def mark_health(
        self,
        model_id: int,
        state: str,
        *,
        error: str | None = None,
        p95_ttft_ms: int | None = None,
    ) -> None:
        sets = ["health_state = ?", "health_at = ?", "last_error = ?"]
        params: list[Any] = [state, now_iso(), (error or "")[:255] or None]
        if p95_ttft_ms is not None:
            sets.append("p95_ttft_ms = ?")
            params.append(int(p95_ttft_ms))
        params.append(model_id)
        await self._db.execute(f"UPDATE gw_model SET {', '.join(sets)} WHERE id = ?", tuple(params))

    async def mark_tools_probe(
        self, model_id: int, supported: bool | None, error: str | None = None
    ) -> None:
        """记一次「强制函数调用」能力探测结论。

        `supported=None` 表示**这次没测出结论**（凭据/额度/网络问题），
        此时仍然更新时间与说明——「测过但没结论」和「从没测过」是两件事，
        界面要能区分，否则会一直显示「未探测」让人反复点。
        """
        await self._db.execute(
            "UPDATE gw_model SET supports_tools = ?, tools_probe_at = ?, tools_probe_error = ? "
            "WHERE id = ?",
            (
                None if supported is None else (1 if supported else 0),
                now_iso(),
                (error or "")[:255] or None,
                model_id,
            ),
        )

    async def mark_capabilities(self, model_id: int, capabilities: dict[str, Any] | None) -> None:
        """保存一次完整能力探测结果（JSON）；None 表示清空。"""
        await self._db.execute(
            "UPDATE gw_model SET capabilities_json = ? WHERE id = ?",
            (dump_json(capabilities) if capabilities is not None else None, model_id),
        )

    async def routes_for(self, model_name: str, *, need_stream: bool = False) -> list[RouteTarget]:
        """取某对外模型的所有可用候选：模型启用 + 供应商启用 + 权重>0。"""
        sql = (
            "SELECT m.id AS model_id, m.model_name, m.upstream_model, m.weight, m.priority, "
            "m.supports_stream, m.max_tokens_cap, m.price_in, m.price_out, m.price_currency, "
            "m.health_state AS model_health, m.p95_ttft_ms, "
            "p.id AS provider_id, p.name AS provider_name, p.plugin, p.base_url, p.api_key_enc, "
            "p.extra_json, p.timeout_ms, p.connect_ms, p.max_conns, p.health_state AS provider_health "
            "FROM gw_model m JOIN gw_provider p ON p.id = m.provider_id "
            "WHERE m.model_name = ? AND m.enabled = 1 AND p.enabled = 1 AND m.weight > 0"
        )
        params: list[Any] = [model_name]
        if need_stream:
            sql += " AND m.supports_stream = 1"
        sql += " ORDER BY m.priority ASC, m.weight DESC, m.id ASC"
        rows = await self._db.fetch_all(sql, tuple(params))
        targets: list[RouteTarget] = []
        for row in rows:
            targets.append(
                RouteTarget(
                    model_id=int(row["model_id"]),
                    model_name=row["model_name"],
                    upstream_model=row["upstream_model"],
                    provider_id=int(row["provider_id"]),
                    provider_name=row["provider_name"],
                    plugin=row["plugin"],
                    base_url=row["base_url"],
                    api_key=row["api_key_enc"],
                    extra=load_json(row.get("extra_json"), {}) or {},
                    timeout_ms=int(row["timeout_ms"] or 300000),
                    connect_ms=int(row["connect_ms"] or 10000),
                    max_conns=int(row["max_conns"] or 64),
                    weight=int(row["weight"]),
                    priority=int(row["priority"]),
                    supports_stream=bool(row["supports_stream"]),
                    max_tokens_cap=row["max_tokens_cap"],
                    price_in=float(row["price_in"] or 0),
                    price_out=float(row["price_out"] or 0),
                    currency=row["price_currency"],
                    health_state=row["provider_health"],
                    p95_ttft_ms=row["p95_ttft_ms"],
                )
            )
        return targets

    async def fallback_model_names(
        self, *, after_priority: int, exclude: str, need_stream: bool = False
    ) -> list[str]:
        """按优先级取可以降级尝试的其它对外模型名（优先级数值更大 = 更低一档）。

        只返回启用供应商下的启用模型；`priority` 取该对外模型名所有实例的最小值
        作为这一档的档位优先级。低于或等于当前档的不返回（不向上回退）。
        """
        sql = (
            "SELECT m.model_name, MIN(m.priority) AS tier "
            "FROM gw_model m JOIN gw_provider p ON p.id = m.provider_id "
            "WHERE m.enabled = 1 AND p.enabled = 1 AND m.weight > 0 AND m.model_name <> ?"
        )
        if need_stream:
            sql += " AND m.supports_stream = 1"
        sql += (
            " GROUP BY m.model_name HAVING MIN(m.priority) > ? "
            "ORDER BY tier ASC, m.model_name ASC"
        )
        rows = await self._db.fetch_all(sql, (exclude, after_priority))
        return [row["model_name"] for row in rows]

    async def enabled_model_tiers(self, *, need_stream: bool = False) -> list[tuple[str, int]]:
        """每个已启用对外模型名的「档位优先级」：取该类实例的最小 priority，升序返回。"""
        sql = (
            "SELECT m.model_name, MIN(m.priority) AS tier "
            "FROM gw_model m JOIN gw_provider p ON p.id = m.provider_id "
            "WHERE m.enabled = 1 AND p.enabled = 1 AND m.weight > 0"
        )
        if need_stream:
            sql += " AND m.supports_stream = 1"
        sql += " GROUP BY m.model_name ORDER BY tier ASC, m.model_name ASC"
        rows = await self._db.fetch_all(sql, ())
        return [(str(row["model_name"]), int(row["tier"])) for row in rows]

    async def usable_model_names(self) -> list[str]:
        """对外可用模型名：已启用模型 + 自动路由入口 auto（有可用模型时）。"""
        rows = await self._db.fetch_all(
            "SELECT DISTINCT m.model_name FROM gw_model m JOIN gw_provider p ON p.id = m.provider_id "
            "WHERE m.enabled = 1 AND p.enabled = 1 AND m.weight > 0 ORDER BY m.model_name ASC"
        )
        names = [r["model_name"] for r in rows]
        if names and AUTO_MODEL_NAME not in names:
            names.insert(0, AUTO_MODEL_NAME)
        return names


__all__ = [
    "DuplicateError",
    "ModelStore",
    "ModelView",
    "PLUGINS",
    "Provider",
    "ProviderStore",
    "RouteTarget",
    "parse_ts",
]
