"""管理面：登录与 RBAC 账号管理。"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ...config import Settings
from ...store.admin_users import (
    PERMISSION_LABELS,
    PERMISSION_NOTES,
    ROLE_PERMISSIONS,
    ROLES,
)
from ..admin_common import admin_to_view, governance_of, store_of
from ..admin_schemas import (
    AdminCreate,
    AdminUpdate,
    AdminView,
    LoginRequest,
    LoginResponse,
    PasswordChange,
)
from ..admin_security import (
    CurrentAdmin,
    check_admin_source,
    client_ip_of,
    create_token,
    current_admin,
    require_permission,
    verify_admin_credentials,
    verify_password,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin-auth"])


def _settings_of(request: Request) -> Settings:
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:  # pragma: no cover
        from ...config import get_settings

        settings = get_settings()
    return settings


@router.post("/auth/login", response_model=LoginResponse, summary="管理员登录")
async def login(payload: LoginRequest, request: Request):
    settings = _settings_of(request)
    # 登录接口同样过来源门禁：认证前就要挡住外网
    check_admin_source(request, settings)

    store = store_of(request)
    user = await verify_admin_credentials(store, payload.username, payload.password)
    if user is None:
        # 登录失败也写审计：爆破尝试必须留痕
        await store.audit.record(
            actor_id=None,
            actor_name=None,
            action="auth.login",
            target_type="admin",
            target_id=payload.username,
            result="denied",
            message="用户名或密码错误",
            client_ip=client_ip_of(request),
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")

    token, expires_at = create_token(
        user_id=user.id,
        username=user.username,
        role=user.role,
        token_version=user.token_version,
        secret=settings.admin_token_secret,
        ttl_sec=settings.admin_token_ttl_sec,
    )
    await store.admins.touch_login(user.id, client_ip_of(request))
    await store.audit.record(
        actor_id=user.id,
        actor_name=user.username,
        action="auth.login",
        target_type="admin",
        target_id=user.id,
        client_ip=client_ip_of(request),
    )
    view = admin_to_view(user)
    return {
        "token": token,
        "expires_at": expires_at,
        "user": view,
        "permissions": view["permissions"],
    }


@router.get("/auth/me", response_model=AdminView, summary="当前登录账号")
async def me(request: Request, admin: CurrentAdmin = Depends(current_admin)):
    view = admin_to_view(admin.user)
    view["authDisabled"] = _settings_of(request).admin_auth_disabled and admin.user.id == 0
    return view


@router.post("/auth/password", summary="修改自己的密码")
async def change_password(
    payload: PasswordChange,
    request: Request,
    admin: CurrentAdmin = Depends(current_admin),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    encoded = await store.admins.get_password_hash(admin.name)
    if encoded is None or not verify_password(payload.old_password, encoded):
        await governance.audit(
            "admin.password",
            target_type="admin",
            target_id=admin.id,
            result="denied",
            message="原密码不正确",
        )
        raise HTTPException(status_code=400, detail="原密码不正确")
    await store.admins.set_password(admin.id, payload.new_password)
    await governance.audit("admin.password", target_type="admin", target_id=admin.id)
    return {"ok": True, "message": "密码已修改，所有旧凭证立即失效，请重新登录"}


@router.get("/auth/permissions", summary="RBAC 权限矩阵")
async def permissions(admin: CurrentAdmin = Depends(current_admin)):
    """权限矩阵。

    中文名与「为什么这个权限点不对任何人开放」的说明都由**后端**给出，
    前端只做展示 —— 权限语义属于服务端，两边各自维护说法一定会分叉。
    """
    return {
        "roles": list(ROLES),
        "matrix": {name: sorted(roles) for name, roles in ROLE_PERMISSIONS.items()},
        "labels": dict(PERMISSION_LABELS),
        "notes": dict(PERMISSION_NOTES),
        "current": {"role": admin.role, "permissions": admin.user.permissions},
    }


# --------------------------------------------------------------------------- #
# 账号管理（仅超级管理员）
# --------------------------------------------------------------------------- #
@router.get("/admins", response_model=list[AdminView], summary="管理员列表")
async def list_admins(
    request: Request,
    _: CurrentAdmin = Depends(require_permission("admin.write")),
):
    return [admin_to_view(u) for u in await store_of(request).admins.list_all()]


@router.post("/admins", response_model=AdminView, status_code=201, summary="新增管理员")
async def create_admin(
    payload: AdminCreate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("admin.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    if await store.admins.get_by_username(payload.username) is not None:
        raise HTTPException(status_code=409, detail=f"账号已存在：{payload.username}")
    user_id = await store.admins.create(
        username=payload.username,
        password=payload.password,
        role=payload.role,
        display_name=payload.display_name,
        enabled=payload.enabled,
    )
    await governance.audit(
        "admin.create",
        target_type="admin",
        target_id=user_id,
        after={"username": payload.username, "role": payload.role, "enabled": payload.enabled},
    )
    record = await store.admins.get(user_id)
    assert record is not None
    return admin_to_view(record)


@router.patch("/admins/{user_id}", response_model=AdminView, summary="修改管理员")
async def update_admin(
    user_id: int,
    payload: AdminUpdate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("admin.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    before = await store.admins.get(user_id)
    if before is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    if user_id == admin.id and payload.enabled is False:
        raise HTTPException(status_code=400, detail="不能禁用自己的账号")

    changes = payload.model_dump(exclude_unset=True)
    # 防止把最后一个启用的超级管理员降权或禁用，导致管理面彻底锁死
    if before.role == "super_admin" and (
        changes.get("enabled") is False
        or ("role" in changes and changes["role"] != "super_admin")
    ):
        if await store.admins.count_enabled_super_admins(exclude=user_id) == 0:
            raise HTTPException(status_code=400, detail="系统必须保留至少一个启用的超级管理员")

    await store.admins.update(user_id, changes)
    await governance.audit(
        "admin.update",
        target_type="admin",
        target_id=user_id,
        before={"role": before.role, "enabled": before.enabled, "displayName": before.display_name},
        after=changes,
    )
    record = await store.admins.get(user_id)
    assert record is not None
    return admin_to_view(record)


@router.delete("/admins/{user_id}", summary="删除管理员")
async def delete_admin(
    user_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("admin.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="不能删除自己的账号")
    before = await store.admins.get(user_id)
    if before is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    if before.role == "super_admin":
        if await store.admins.count_enabled_super_admins(exclude=user_id) == 0:
            raise HTTPException(status_code=400, detail="系统必须保留至少一个启用的超级管理员")
    await store.admins.delete(user_id)
    await governance.audit(
        "admin.delete",
        target_type="admin",
        target_id=user_id,
        before={"username": before.username, "role": before.role},
    )
    return {"ok": True}


__all__ = ["router", "Any"]
