"""管理面公共件：依赖、响应整形、分页、治理操作（权限 + 审计）。

**为什么要有 `Governance`**：管理面的每个写操作都必须做同样三件事 ——
判权限、改数据、记审计。把它收成一个对象（而不是每处复制一遍），
就不会出现「某个新接口忘了记审计」这种漏洞。

与拆分方案的区别：现在同库同进程，写操作**不需要**再「下发到网关」
（数据就是网关读的那份），所以 `Governance` 比原先那版简单得多：
没有 `push()`、没有 `sync_state`、没有回填。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException, Query, Request

from ..adapters import describe as describe_plugins
from ..adapters import get as get_adapter
from ..store import Store
from ..store.admin_users import ROLE_PERMISSIONS
from ..store.common import as_text, mask_secret, page_bounds, parse_ts
from ..store.keys import ApiKey
from ..store.models import ModelView as ModelRecord
from ..store.models import Provider
from .admin_security import CurrentAdmin, client_ip_of

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 依赖
# --------------------------------------------------------------------------- #
def store_of(request: Request) -> Store:
    store = getattr(request.app.state, "gw_store", None)
    if store is None:  # pragma: no cover
        raise HTTPException(status_code=503, detail="数据层未初始化")
    return store


def limiter_of(request: Request):
    gateway = getattr(request.app.state, "gw_gateway", None)
    if gateway is None:  # pragma: no cover
        raise HTTPException(status_code=503, detail="网关核心未初始化")
    return gateway.limiter


def jobs_of(request: Request):
    """后台任务对象（用于读配置版本、触发即时刻度）。"""
    return getattr(request.app.state, "gw_jobs", None)


# --------------------------------------------------------------------------- #
# 分页
# --------------------------------------------------------------------------- #
class Pagination:
    def __init__(
        self,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=200, alias="pageSize"),
    ) -> None:
        self.limit, self.offset, self.page = page_bounds(page, page_size)
        self.page_size = min(page_size, 200)


def paged(items: list[Any], total: int, pagination: Pagination) -> dict[str, Any]:
    return {
        "items": items,
        "total": total,
        "page": pagination.page,
        "pageSize": pagination.page_size,
        "pages": (total + pagination.page_size - 1) // pagination.page_size if total else 0,
    }


def parse_time_param(value: str | None, *, end_of_day: bool = False) -> str | None:
    """把前端传来的日期/时间归一成库里的 UTC 文本。

    支持 `YYYY-MM-DD`（按整天处理）与完整 ISO 时间。
    """
    if not value:
        return None
    text = value.strip()
    if len(text) == 10:
        return f"{text} {'23:59:59' if end_of_day else '00:00:00'}"
    parsed = parse_ts(text)
    if parsed is None:
        return None
    from ..store.common import iso

    return iso(parsed)


# --------------------------------------------------------------------------- #
# 响应整形
# --------------------------------------------------------------------------- #
def provider_to_view(provider: Provider, *, model_count: int = 0) -> dict[str, Any]:
    try:
        plugin_name = get_adapter(provider.plugin).display_name
    except Exception:  # noqa: BLE001
        plugin_name = provider.plugin
    return {
        "id": provider.id,
        "name": provider.name,
        "plugin": provider.plugin,
        "pluginName": plugin_name,
        "baseUrl": provider.base_url,
        "hasApiKey": provider.has_key,
        # 上游密钥永不回显：只给「是否已配置」与末 4 位
        "apiKeyMask": mask_secret(provider.api_key or "", keep=4) if provider.has_key else "",
        "extra": provider.extra,
        "timeoutMs": provider.timeout_ms,
        "connectMs": provider.connect_ms,
        "maxConns": provider.max_conns,
        "enabled": provider.enabled,
        "healthState": provider.health_state,
        "healthAt": provider.health_at,
        "healthError": provider.health_error,
        "remark": provider.remark,
        "modelCount": model_count,
    }


def model_to_view(record: ModelRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "providerId": record.provider_id,
        "providerName": record.provider_name,
        "providerEnabled": record.provider_enabled,
        "plugin": record.plugin,
        "modelName": record.model_name,
        "upstreamModel": record.upstream_model,
        "weight": record.weight,
        "priority": record.priority,
        "enabled": record.enabled,
        "supportsStream": record.supports_stream,
        "maxTokensCap": record.max_tokens_cap,
        "contextWindow": record.context_window,
        "unit": record.unit,
        "priceIn": record.price_in,
        "priceOut": record.price_out,
        "currency": record.currency,
        "healthState": record.health_state,
        "healthAt": record.health_at,
        "healthError": record.health_error,
        "p95TtftMs": record.p95_ttft_ms,
        # 能力探测：null=未探测 / true=支持 / false=不支持
        "supportsTools": record.supports_tools,
        "toolsProbeAt": record.tools_probe_at,
        "toolsProbeError": record.tools_probe_error,
        "capabilities": record.capabilities,
        "createdAt": record.created_at,
        "updatedAt": record.updated_at,
    }


def key_to_view(record: ApiKey) -> dict[str, Any]:
    """密钥展示。**只给前缀与末 4 位**，永不回显明文与哈希。"""
    return {
        "id": record.id,
        "name": record.name,
        "keyPrefix": record.key_prefix,
        "keyLast4": record.key_last4,
        "masked": f"{record.key_prefix}…{record.key_last4}",
        "status": record.status,
        "enabled": record.enabled,
        "rpmLimit": record.rpm_limit,
        "tpmLimit": record.tpm_limit,
        "monthlyTokenQuota": record.monthly_token_quota,
        "concurrencyLimit": record.concurrency_limit,
        "allowedModels": record.allowed_models,
        "expiresAt": record.expires_at.isoformat() if record.expires_at else None,
        "remark": record.remark,
        "ownerId": record.owner_id,
        "lastUsedAt": record.last_used_at,
        "revokedAt": record.revoked_at,
        "createdAt": record.created_at,
    }


def admin_to_view(user) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "enabled": user.enabled,
        "status": user.status,
        "last_login_at": as_text(user.last_login_at),
        "created_at": as_text(user.created_at),
        "permissions": user.permissions,
    }


def plugins_view() -> list[dict[str, object]]:
    return describe_plugins()


# --------------------------------------------------------------------------- #
# 治理：权限判定 + 审计
# --------------------------------------------------------------------------- #
class PermissionDenied(HTTPException):
    def __init__(self, permission: str, role: str) -> None:
        super().__init__(status_code=403, detail=f"当前角色（{role}）缺少权限：{permission}")
        self.permission = permission


class Governance:
    """一次管理操作的上下文：谁能做、做了什么、结果如何。"""

    def __init__(self, store: Store, admin: CurrentAdmin, request: Request | None = None) -> None:
        self.store = store
        self.admin = admin
        self.request = request

    @property
    def ip(self) -> str | None:
        return client_ip_of(self.request) if self.request is not None else None

    def ensure(self, permission: str) -> None:
        """权限判定。未登记的权限点一律拒绝（白名单语义）。"""
        if permission not in ROLE_PERMISSIONS:
            raise RuntimeError(f"未登记权限点：{permission}")
        if not self.admin.can(permission):
            raise PermissionDenied(permission, self.admin.role)

    async def audit(
        self,
        action: str,
        *,
        target_type: str | None = None,
        target_id: Any = None,
        before: Any = None,
        after: Any = None,
        result: str = "ok",
        message: str | None = None,
    ) -> None:
        await self.store.audit.record(
            actor_id=self.admin.id,
            actor_name=self.admin.name,
            action=action,
            target_type=target_type,
            target_id=target_id,
            before=before,
            after=after,
            result=result,
            message=message,
            client_ip=self.ip,
        )


def governance_of(request: Request, admin: CurrentAdmin) -> Governance:
    return Governance(store_of(request), admin, request)


__all__ = [
    "Governance",
    "Pagination",
    "PermissionDenied",
    "admin_to_view",
    "governance_of",
    "jobs_of",
    "key_to_view",
    "limiter_of",
    "model_to_view",
    "paged",
    "parse_time_param",
    "plugins_view",
    "provider_to_view",
    "store_of",
]
