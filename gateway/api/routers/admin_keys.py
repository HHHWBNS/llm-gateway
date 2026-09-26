"""管理面：API 密钥。

安全口径（本项目最不能出错的地方）：

- 明文密钥**只在创建响应里出现一次**，库里只存 sha256；
- 列表/详情/审计/日志一律只给前缀与末 4 位；
- 「读回明文」不是权限问题而是设计上不可能：连超级管理员也没有这个接口；
- 吊销是软删（`revoked_at`），保留行以免审计断链；
- 吊销与改限额**立即生效**：就地逐出本进程的密钥缓存 + 推进配置版本
  （后者让多实例部署下其它实例也尽快清缓存）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ...store.common import iso, utcnow
from ...store.keys import generate_secret
from ..admin_common import (
    Pagination,
    governance_of,
    key_to_view,
    limiter_of,
    paged,
    store_of,
)
from ..admin_schemas import KeyCreate, KeyCreated, KeyUpdate
from ..admin_security import CurrentAdmin, require_permission, require_read
from ..key_cache_hooks import evict_key_cache

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin-keys"])


async def _month_used(store, key_id: int, month: str) -> int:  # type: ignore[no-untyped-def]
    tokens, _requests = await store.logs.tokens_and_requests_since(
        f"{month}-01 00:00:00", key_id=key_id
    )
    return tokens


@router.get("/keys", summary="密钥列表（不含明文与哈希）")
async def list_keys(
    request: Request,
    keyword: str | None = Query(default=None, max_length=64),
    enabled: bool | None = Query(default=None),
    pagination: Pagination = Depends(),
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    records, total = await store.keys.list_paged(
        keyword=keyword, enabled=enabled, limit=pagination.limit, offset=pagination.offset
    )
    month = utcnow().strftime("%Y-%m")
    names = {u.id: u.username for u in await store.admins.list_all()}
    items = []
    for record in records:
        view = key_to_view(record)
        view["monthTokensUsed"] = await _month_used(store, record.id, month)
        view["createdByName"] = names.get(record.owner_id or 0)
        items.append(view)
    return paged(items, total, pagination)


@router.get("/keys/{key_id}", summary="密钥详情")
async def get_key(key_id: int, request: Request, _: CurrentAdmin = Depends(require_read)):
    store = store_of(request)
    record = await store.keys.get(key_id)
    if record is None:
        raise HTTPException(status_code=404, detail="密钥不存在")
    view = key_to_view(record)
    view["monthTokensUsed"] = await _month_used(store, key_id, utcnow().strftime("%Y-%m"))
    return view


@router.post(
    "/keys",
    response_model=KeyCreated,
    status_code=201,
    summary="创建密钥（明文仅此一次返回）",
)
async def create_key(
    payload: KeyCreate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("key.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)

    if payload.allowed_models:
        known = set(await store.models.usable_model_names())
        unknown = [name for name in payload.allowed_models if name not in known]
        if unknown:
            raise HTTPException(
                status_code=400, detail=f"以下模型未启用或不存在，无法绑定：{', '.join(unknown)}"
            )

    expires_at: datetime | None = None
    if payload.expires_at is not None:
        expires_at = payload.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="过期时间必须晚于当前时间")

    # 明文只在这个函数作用域里存在，算完哈希就不再使用
    plain, prefix, last4, digest = generate_secret()

    key_id = await store.keys.create_with_hash(
        name=payload.name,
        secret_hash=digest,
        prefix=prefix,
        last4=last4,
        rpm_limit=payload.rpm_limit,
        tpm_limit=payload.tpm_limit,
        monthly_token_quota=payload.monthly_token_quota,
        concurrency_limit=payload.concurrency_limit,
        allowed_models=payload.allowed_models,
        expires_at=iso(expires_at),
        remark=payload.remark,
        owner_id=admin.id,
    )
    await store.bump_version(f"{admin.name}:key.create")
    await governance.audit(
        "key.create",
        target_type="key",
        target_id=key_id,
        # 审计只记前缀，永不记明文
        after={
            "name": payload.name,
            "keyPrefix": prefix,
            "rpmLimit": payload.rpm_limit,
            "tpmLimit": payload.tpm_limit,
            "monthlyTokenQuota": payload.monthly_token_quota,
            "allowedModels": payload.allowed_models,
        },
    )
    logger.info("管理员 %s 创建密钥 %s（%s）", admin.name, payload.name, prefix)
    record = await store.keys.get(key_id)
    assert record is not None
    # 走 KeyCreated（response_model）序列化：明文只在这一次出现，
    # 其余字段跟列表/详情保持同一套 camelCase 命名。
    return {
        "key": plain,
        "id": record.id,
        "name": record.name,
        "key_prefix": record.key_prefix,
        "rpm_limit": record.rpm_limit,
        "tpm_limit": record.tpm_limit,
        "monthly_token_quota": record.monthly_token_quota,
        "concurrency_limit": record.concurrency_limit,
        "allowed_models": record.allowed_models,
        "expires_at": record.expires_at.isoformat() if record.expires_at else None,
    }


@router.patch("/keys/{key_id}", summary="修改密钥配置（立即生效）")
async def update_key(
    key_id: int,
    payload: KeyUpdate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("key.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    before = await store.keys.get(key_id)
    if before is None:
        raise HTTPException(status_code=404, detail="密钥不存在")

    changes = payload.model_dump(exclude_unset=True)
    if changes.get("allowed_models"):
        known = set(await store.models.usable_model_names())
        unknown = [name for name in changes["allowed_models"] if name not in known]
        if unknown:
            raise HTTPException(
                status_code=400, detail=f"以下模型未启用或不存在：{', '.join(unknown)}"
            )
    if "expires_at" in changes and changes["expires_at"] is not None:
        value = changes["expires_at"]
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        changes["expires_at"] = iso(value)

    await store.keys.update(key_id, changes)
    version = await store.bump_version(f"{admin.name}:key.update")
    evict_key_cache(request, key_id)
    await governance.audit(
        "key.update",
        target_type="key",
        target_id=key_id,
        before={
            "name": before.name,
            "enabled": before.enabled,
            "rpmLimit": before.rpm_limit,
            "tpmLimit": before.tpm_limit,
            "monthlyTokenQuota": before.monthly_token_quota,
            "allowedModels": before.allowed_models,
        },
        after=changes,
    )
    record = await store.keys.get(key_id)
    assert record is not None
    return {**key_to_view(record), "configVersion": version}


@router.post("/keys/{key_id}/revoke", summary="吊销密钥（立即生效，不可恢复）")
async def revoke_key(
    key_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("key.write")),
):
    """吊销必须**立即**生效，且要传播到所有实例。

    两道措施缺一不可：
    1. `evict_key_cache` —— 本实例立刻不再放行（不等 3 秒 TTL）；
    2. `bump_version` —— 版本号变化会被每个实例的 `_config_watcher`（每 3 秒轮询）
       看到，从而清掉**其它实例**的缓存。

    只有第 1 条时，多实例部署下第二个实例仍会靠 TTL 自然过期 —— 上限一样是 3 秒，
    但语义从「显式保证」退化成「碰巧」。
    """
    store = store_of(request)
    governance = governance_of(request, admin)
    before = await store.keys.get(key_id)
    if before is None:
        raise HTTPException(status_code=404, detail="密钥不存在")
    if before.revoked_at:
        raise HTTPException(status_code=409, detail="该密钥已经吊销")

    await store.keys.revoke(key_id)
    version = await store.bump_version(f"{admin.name}:key.revoke")
    evicted = evict_key_cache(request, key_id)
    await governance.audit(
        "key.revoke",
        target_type="key",
        target_id=key_id,
        before={"name": before.name, "keyPrefix": before.key_prefix},
        after={"enabled": False, "evicted": evicted},
    )
    logger.info("密钥吊销：%s(%s) 逐出本实例缓存 %d 条，配置版本 → %s", before.name, key_id, evicted, version)
    return {"ok": True, "configVersion": version, "evicted": evicted, "message": "密钥已吊销"}


@router.get("/keys/{key_id}/usage", summary="密钥用量与限流窗口（诊断）")
async def key_usage(key_id: int, request: Request, _: CurrentAdmin = Depends(require_read)):
    store = store_of(request)
    record = await store.keys.get(key_id)
    if record is None:
        raise HTTPException(status_code=404, detail="密钥不存在")
    month = utcnow().strftime("%Y-%m")
    tokens, requests_count = await store.logs.tokens_and_requests_since(
        f"{month}-01 00:00:00", key_id=key_id
    )
    limiter = limiter_of(request)
    return {
        "keyId": key_id,
        "month": month,
        "monthTokensUsed": tokens,
        "monthlyTokenQuota": record.monthly_token_quota,
        "rpmLimit": record.rpm_limit,
        "tpmLimit": record.tpm_limit,
        "concurrencyLimit": record.concurrency_limit,
        "recentRequests": requests_count,
        "gatewayWindow": await limiter.peek(key_id),
        "limiterBackend": limiter.backend,
        "limiterDegraded": limiter.degraded,
    }


@router.post("/keys/{key_id}/reset-quota", summary="清零该密钥本月限流计数")
async def reset_quota(
    key_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("key.write")),
):
    """只清限流侧计数，**不改**审计日志与账单：是「计数修复」而不是「删账」。"""
    store = store_of(request)
    governance = governance_of(request, admin)
    record = await store.keys.get(key_id)
    if record is None:
        raise HTTPException(status_code=404, detail="密钥不存在")
    month = utcnow().strftime("%Y-%m")
    try:
        await limiter_of(request).reset_monthly(key_id, month)
    except Exception as exc:  # noqa: BLE001
        logger.warning("重置月度计数失败：%s", exc)
        raise HTTPException(status_code=502, detail=f"重置失败：{exc}") from exc
    await governance.audit("key.reset_quota", target_type="key", target_id=key_id, after={"month": month})
    return {"ok": True, "month": month, "note": "仅重置限流计数器，审计与账单不受影响"}
