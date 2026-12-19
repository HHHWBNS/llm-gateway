"""管理面鉴权：来源白名单 + 无状态签名 token + RBAC。

三件事都在同一个进程里，但**边界依然存在**：
`/admin/v1/*` 与业务面 `/v1/*` 用完全不同的凭据体系（管理用签名 token，
业务用 API Key），且管理面额外受来源白名单约束。

token 刻意不用 JWT 库：只需要「签名 + 过期 + 版本号」三件事，
HMAC-SHA256 手写够用，少一个依赖也少一个供应链风险点。
`token_version` 让改密/禁用立刻失效，不需要维护黑名单。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, Header, HTTPException, Request, status

from ..config import Settings
from ..store import Store
from ..store.admin_users import ROLE_PERMISSIONS, AdminUser, verify_password

logger = logging.getLogger(__name__)

_STORE_ATTR = "gw_store"


# --------------------------------------------------------------------------- #
# 来源 IP
# --------------------------------------------------------------------------- #
def client_ip_of(request: Request) -> str | None:
    """取来源 IP。

    只在没有直连地址时才用 `X-Forwarded-For`：该头部可伪造，用于审计记录可以，
    用于**授权判定**必须谨慎，因此白名单校验优先用直连地址。
    """
    if request.client is not None and request.client.host:
        return request.client.host
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return None


def ip_allowed(ip: str | None, cidrs: list[str]) -> bool:
    """白名单为空 = 不限制（仅建议 dev）；否则严格匹配。"""
    if not cidrs:
        return True
    if not ip:
        return False
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for item in cidrs:
        try:
            if "/" in item:
                if address in ipaddress.ip_network(item, strict=False):
                    return True
            elif address == ipaddress.ip_address(item):
                return True
        except ValueError:
            logger.warning("GW_ADMIN_ALLOW_CIDRS 中有非法条目：%r（已忽略）", item)
    return False


def check_admin_source(request: Request, settings: Settings | None = None) -> None:
    """管理面来源校验。

    从 `app.state` 取配置而不是用 `Depends(get_settings)`：本函数会被中间件与依赖
    两条路径调用，**零子依赖**可以避免 FastAPI 把参数误判成请求体字段。
    """
    if settings is None:
        settings = getattr(request.app.state, "settings", None)
    if settings is None:  # pragma: no cover
        from ..config import get_settings

        settings = get_settings()
    ip = client_ip_of(request)
    if settings.admin_allow_cidrs and not ip_allowed(ip, settings.admin_allow_cidrs):
        logger.warning("管理面拒绝非白名单来源：ip=%s path=%s", ip, request.url.path)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="管理接口仅限内网访问")


# --------------------------------------------------------------------------- #
# token
# --------------------------------------------------------------------------- #
def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def create_token(
    *,
    user_id: int,
    username: str,
    role: str,
    token_version: int,
    secret: str,
    ttl_sec: int,
) -> tuple[str, int]:
    """返回 (token, 过期时间戳)。格式：payload.signature。"""
    expires_at = int(time.time()) + max(60, ttl_sec)
    payload = {
        "sub": user_id,
        "u": username,
        "r": role,
        "v": token_version,
        "iat": int(time.time()),
        "exp": expires_at,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    body = _b64encode(raw)
    signature = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64encode(signature)}", expires_at


def decode_token(token: str, secret: str) -> dict[str, Any]:
    """验证签名与过期，返回载荷。任何异常都归一成 401。"""
    try:
        body, signature = token.split(".", 1)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="凭证格式错误") from exc
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    try:
        provided = _b64decode(signature)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=401, detail="凭证签名无效") from exc
    if not hmac.compare_digest(expected, provided):
        raise HTTPException(status_code=401, detail="凭证签名无效")
    try:
        payload = json.loads(_b64decode(body))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=401, detail="凭证载荷无效") from exc
    if int(payload.get("exp") or 0) < int(time.time()):
        raise HTTPException(status_code=401, detail="凭证已过期，请重新登录")
    return payload


# --------------------------------------------------------------------------- #
# 依赖
# --------------------------------------------------------------------------- #
def get_store(request: Request) -> Store:
    """取数据层。

    同步、零子依赖 —— 既避免 FastAPI 把依赖参数误判成请求体字段，
    也让所有管理路由都必经一次来源校验（即使中间件被误删也有一道防线）。
    """
    check_admin_source(request)
    store = getattr(request.app.state, _STORE_ATTR, None)
    if store is None:  # pragma: no cover - 应用未初始化
        raise HTTPException(status_code=503, detail="数据层未初始化")
    return store


async def verify_admin_credentials(store: Store, username: str, password: str) -> AdminUser | None:
    """恒定时间口令校验。账号不存在时也跑一次哈希，避免用户名枚举时延。"""
    user = await store.admins.get_by_username(username)
    encoded = await store.admins.get_password_hash(username)
    if encoded is None:
        # 与真实校验耗时对齐（同一个 pbkdf2 轮数）
        verify_password(password, "pbkdf2_sha256$120000$" + "0" * 32 + "$" + "0" * 64)
        return None
    if not verify_password(password, encoded):
        return None
    if user is None or not user.enabled:
        return None
    return user


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _auth_bypass_enabled(settings: Settings) -> bool:
    """本地开发免登录：必须显式开启，且管理面只绑回环地址才生效。"""
    return bool(settings.admin_auth_disabled) and settings.admin_host in _LOOPBACK_HOSTS


def local_anonymous_admin() -> CurrentAdmin:
    return CurrentAdmin(
        user=AdminUser(
            id=0,
            username="local-admin",
            display_name="本地免登录",
            role="super_admin",
            enabled=True,
            token_version=0,
            last_login_at=None,
            created_at=None,
        )
    )


@dataclass(slots=True)
class CurrentAdmin:
    user: AdminUser

    @property
    def id(self) -> int:
        return self.user.id

    @property
    def name(self) -> str:
        return self.user.username

    @property
    def role(self) -> str:
        return self.user.role

    def can(self, permission: str) -> bool:
        return self.user.can(permission)


async def current_admin(
    request: Request,
    authorization: str | None = Header(default=None),
) -> CurrentAdmin:
    """解析 Bearer token 并核对账号现状。

    每次都回源校验 `enabled` 与 `token_version`：管理面请求量很小，
    换来的是「禁用账号 / 改密」立即生效，不必等 token 过期。
    """
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:  # pragma: no cover
        from ..config import get_settings

        settings = get_settings()
    if _auth_bypass_enabled(settings):
        return local_anonymous_admin()
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="缺少管理凭证")
    token = authorization.split(" ", 1)[1].strip()
    payload = decode_token(token, settings.admin_token_secret)

    store = get_store(request)
    user = await store.admins.get(int(payload.get("sub") or 0))
    if user is None:
        raise HTTPException(status_code=401, detail="账号不存在")
    if not user.enabled:
        raise HTTPException(status_code=403, detail="账号已禁用")
    if int(payload.get("v") or 0) != user.token_version:
        raise HTTPException(status_code=401, detail="凭证已失效（密码或权限已变更）")
    return CurrentAdmin(user=user)


def require_permission(permission: str):
    """生成权限依赖。未登记的权限点一律拒绝（白名单语义）。"""
    if permission not in ROLE_PERMISSIONS:
        raise ValueError(f"未在 ROLE_PERMISSIONS 中登记权限点：{permission}")

    async def _checker(admin: CurrentAdmin = Depends(current_admin)) -> CurrentAdmin:
        if not admin.can(permission):
            logger.warning("权限拒绝：user=%s role=%s need=%s", admin.name, admin.role, permission)
            raise HTTPException(
                status_code=403, detail=f"当前角色（{admin.role}）缺少权限：{permission}"
            )
        return admin

    return _checker


def require_read(admin: CurrentAdmin = Depends(require_permission("read"))) -> CurrentAdmin:
    return admin


__all__ = [
    "CurrentAdmin",
    "check_admin_source",
    "client_ip_of",
    "create_token",
    "current_admin",
    "decode_token",
    "get_store",
    "ip_allowed",
    "require_permission",
    "require_read",
    "verify_admin_credentials",
]
