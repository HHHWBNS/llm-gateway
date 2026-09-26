"""管理员账号仓储（管控面）。"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Any

from .common import as_text, now_iso

from ..db import Database

# 角色权限矩阵：权限点 → 允许的角色。**白名单语义**：没登记 = 拒绝。
ROLE_PERMISSIONS: dict[str, set[str]] = {
    "read": {"super_admin", "admin", "viewer"},
    "model.write": {"super_admin", "admin"},
    "key.write": {"super_admin", "admin"},
    "alert.write": {"super_admin", "admin"},
    "billing.export": {"super_admin", "admin", "viewer"},
    "admin.write": {"super_admin"},
    # 明文密钥只出现一次，任何角色都不能事后读取（接口层面也没有这个能力）
    "key.reveal": set(),
}

# 权限点的中文名与「为什么这样」的说明。
# 放在后端而不是前端硬编码：权限语义属于服务端，前端只负责展示 ——
# 否则每加一个权限点都要改前端，而且两边说法容易不一致。
PERMISSION_LABELS: dict[str, str] = {
    "read": "查看",
    "model.write": "模型/供应商配置",
    "key.write": "密钥管理",
    "alert.write": "告警规则",
    "billing.export": "账单导出",
    "admin.write": "账号管理",
    "key.reveal": "读回明文密钥",
}

PERMISSION_NOTES: dict[str, str] = {
    "key.reveal": (
        "这一行对所有角色都是拒绝，是设计而非疏漏：明文密钥只在创建响应里出现一次，"
        "接口层面就不存在「读回」的能力，因此该权限点永不授予任何人。"
    ),
}

ROLES = ("super_admin", "admin", "viewer")

_PBKDF2_ROUNDS = 120_000


def hash_password(password: str, *, rounds: int = _PBKDF2_ROUNDS) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), rounds)
    return f"pbkdf2_sha256${rounds}${salt}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, rounds_text, salt, expected = encoded.split("$", 3)
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), int(rounds_text)
    )
    return hmac.compare_digest(digest.hex(), expected)


@dataclass(slots=True)
class AdminUser:
    id: int
    username: str
    display_name: str | None
    role: str
    enabled: bool
    token_version: int
    last_login_at: str | None
    created_at: str | None = None

    @property
    def status(self) -> str:
        return "active" if self.enabled else "disabled"

    def can(self, permission: str) -> bool:
        allowed = ROLE_PERMISSIONS.get(permission)
        if allowed is None:
            return False
        return self.role in allowed

    @property
    def permissions(self) -> list[str]:
        return sorted(name for name, roles in ROLE_PERMISSIONS.items() if self.role in roles)


COLS = "id, username, display_name, role, enabled, token_version, last_login_at, created_at"


def _from_row(row: dict[str, Any]) -> AdminUser:
    return AdminUser(
        id=int(row["id"]),
        username=row["username"],
        display_name=row.get("display_name"),
        role=row["role"],
        enabled=bool(row["enabled"]),
        token_version=int(row.get("token_version") or 0),
        last_login_at=as_text(row.get("last_login_at")),
        created_at=as_text(row.get("created_at")),
    )


class AdminStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def count(self) -> int:
        return int(await self._db.fetch_val("SELECT COUNT(*) FROM ctrl_admin_user") or 0)

    async def get(self, user_id: int) -> AdminUser | None:
        row = await self._db.fetch_one(
            f"SELECT {COLS} FROM ctrl_admin_user WHERE id = ?", (user_id,)
        )
        return _from_row(row) if row else None

    async def get_by_username(self, username: str) -> AdminUser | None:
        row = await self._db.fetch_one(
            f"SELECT {COLS} FROM ctrl_admin_user WHERE username = ?", (username,)
        )
        return _from_row(row) if row else None

    async def get_password_hash(self, username: str) -> str | None:
        return await self._db.fetch_val(
            "SELECT password_hash FROM ctrl_admin_user WHERE username = ?", (username,)
        )

    async def list_all(self) -> list[AdminUser]:
        rows = await self._db.fetch_all(f"SELECT {COLS} FROM ctrl_admin_user ORDER BY id ASC")
        return [_from_row(r) for r in rows]

    async def create(
        self,
        *,
        username: str,
        password: str,
        role: str = "viewer",
        display_name: str | None = None,
        enabled: bool = True,
    ) -> int:
        if role not in ROLES:
            raise ValueError(f"非法角色：{role}")
        now = now_iso()
        return await self._db.execute_returning_id(
            "INSERT INTO ctrl_admin_user (username, display_name, password_hash, role, enabled, "
            "token_version, created_at, updated_at) VALUES (?,?,?,?,?,0,?,?)",
            (
                username,
                display_name or username,
                hash_password(password),
                role,
                1 if enabled else 0,
                now,
                now,
            ),
        )

    async def set_password(self, user_id: int, password: str) -> bool:
        """改密同时自增 token_version，令该账号已签发 token 立即失效。"""
        affected = await self._db.execute(
            "UPDATE ctrl_admin_user SET password_hash = ?, token_version = token_version + 1, "
            "updated_at = ? WHERE id = ?",
            (hash_password(password), now_iso(), user_id),
        )
        return affected > 0

    async def update(self, user_id: int, changes: dict[str, Any]) -> bool:
        allowed = {"display_name", "role", "enabled"}
        sets: list[str] = []
        params: list[Any] = []
        for key, value in changes.items():
            if key not in allowed:
                continue
            if key == "role" and value not in ROLES:
                raise ValueError(f"非法角色：{value}")
            if key == "enabled":
                value = 1 if value else 0
                # 禁用/启用都让旧 token 失效，避免权限变更滞后
                sets.append("token_version = token_version + 1")
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.append(now_iso())
        params.append(user_id)
        affected = await self._db.execute(
            f"UPDATE ctrl_admin_user SET {', '.join(sets)} WHERE id = ?", tuple(params)
        )
        return affected > 0

    async def delete(self, user_id: int) -> bool:
        return await self._db.execute("DELETE FROM ctrl_admin_user WHERE id = ?", (user_id,)) > 0

    async def touch_login(self, user_id: int, ip: str | None) -> None:
        await self._db.execute(
            "UPDATE ctrl_admin_user SET last_login_at = ?, last_login_ip = ? WHERE id = ?",
            (now_iso(), ip, user_id),
        )

    async def count_enabled_super_admins(self, *, exclude: int | None = None) -> int:
        """统计仍可用的超级管理员数量，用于「不能锁死管理面」的保护。"""
        rows = await self._db.fetch_all(
            "SELECT id FROM ctrl_admin_user WHERE role = 'super_admin' AND enabled = 1"
        )
        return sum(1 for r in rows if exclude is None or int(r["id"]) != exclude)


__all__ = [
    "AdminStore",
    "AdminUser",
    "PERMISSION_LABELS",
    "PERMISSION_NOTES",
    "ROLES",
    "ROLE_PERMISSIONS",
    "hash_password",
    "verify_password",
]
