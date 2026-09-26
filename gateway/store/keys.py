"""API 密钥仓储。

安全口径（硬约束）：
- 明文密钥只在**创建响应**里出现一次，此后任何接口、任何日志都不得回显；
- 库里只存 `sha256(secret)`，加前缀与末 4 位用于人工核对；
- 校验走哈希等值查询（带唯一索引），因此校验成本与密钥数量无关。
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..db import Database
from .common import as_text, dump_json, load_json, now_iso, parse_ts

KEY_PREFIX = "gw-"
_PREFIX_BODY = 8  # 展示前缀长度（gw-xxxxxxxx）
_SECRET_BODY = 32  # 随机体长度


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def generate_secret() -> tuple[str, str, str, str]:
    """生成密钥：返回 (明文, 展示前缀, 末4位, sha256)。

    明文只应被调用方**用一次**（放进创建响应），随后立即丢弃 ——
    库里只存哈希，因此「读回明文」在设计上不可能。
    """
    body = secrets.token_hex(_SECRET_BODY // 2)
    plain = f"{KEY_PREFIX}{body}"
    prefix = plain[: len(KEY_PREFIX) + _PREFIX_BODY]
    return plain, prefix, plain[-4:], hash_secret(plain)


@dataclass(slots=True)
class ApiKey:
    id: int
    name: str
    key_prefix: str
    key_last4: str
    rpm_limit: int
    tpm_limit: int
    monthly_token_quota: int
    concurrency_limit: int
    allowed_models: list[str] | None
    enabled: bool
    expires_at: datetime | None
    last_used_at: str | None
    revoked_at: str | None
    created_at: str | None
    remark: str | None = None
    owner_id: int | None = None

    def allows_model(self, model_name: str) -> bool:
        if not self.allowed_models:
            return True
        return model_name in self.allowed_models

    def is_expired(self, at: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        ref = at or datetime.now(tz=self.expires_at.tzinfo)
        return self.expires_at <= ref

    @property
    def status(self) -> str:
        if self.revoked_at:
            return "revoked"
        if not self.enabled:
            return "disabled"
        if self.is_expired():
            return "expired"
        return "active"


COLS = (
    "id, name, key_prefix, key_last4, rpm_limit, tpm_limit, monthly_token_quota, "
    "concurrency_limit, allowed_models, enabled, expires_at, remark, owner_id, "
    "last_used_at, revoked_at, created_at"
)


def _from_row(row: dict[str, Any]) -> ApiKey:
    return ApiKey(
        id=int(row["id"]),
        name=row["name"],
        key_prefix=row["key_prefix"],
        key_last4=row["key_last4"],
        rpm_limit=int(row["rpm_limit"] or 0),
        tpm_limit=int(row["tpm_limit"] or 0),
        monthly_token_quota=int(row["monthly_token_quota"] or 0),
        concurrency_limit=int(row["concurrency_limit"] or 0),
        allowed_models=load_json(row.get("allowed_models"), None),
        enabled=bool(row["enabled"]),
        expires_at=parse_ts(row.get("expires_at")),
        last_used_at=as_text(row.get("last_used_at")),
        revoked_at=as_text(row.get("revoked_at")),
        created_at=as_text(row.get("created_at")),
        remark=row.get("remark"),
        owner_id=row.get("owner_id"),
    )


class ApiKeyStore:
    """密钥仓储。

    **明文从不经过这里**：管理面路由（`api/routers/admin_keys.py`）生成明文、
    算完 sha256 就丢弃，只有哈希进库。因此写入入口叫 `create_with_hash`，
    签名上就没有接受明文的路径 —— 从类型上就不可能出现「库里有明文」。
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def create_with_hash(
        self,
        *,
        name: str,
        secret_hash: str,
        prefix: str,
        last4: str,
        rpm_limit: int = 60,
        tpm_limit: int = 0,
        monthly_token_quota: int = 0,
        concurrency_limit: int = 0,
        allowed_models: list[str] | None = None,
        expires_at: str | None = None,
        remark: str | None = None,
        owner_id: int | None = None,
    ) -> int:
        now = now_iso()
        return await self._db.execute_returning_id(
            "INSERT INTO gw_api_key (name, key_prefix, key_hash, key_last4, rpm_limit, tpm_limit, "
            "monthly_token_quota, concurrency_limit, allowed_models, enabled, expires_at, remark, "
            "owner_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?,?)",
            (
                name,
                prefix,
                secret_hash,
                last4,
                rpm_limit,
                tpm_limit,
                monthly_token_quota,
                concurrency_limit,
                dump_json(allowed_models) if allowed_models else None,
                expires_at,
                remark,
                owner_id,
                now,
                now,
            ),
        )

    async def get(self, key_id: int) -> ApiKey | None:
        row = await self._db.fetch_one(f"SELECT {COLS} FROM gw_api_key WHERE id = ?", (key_id,))
        return _from_row(row) if row else None

    async def get_by_hash(self, key_hash: str) -> ApiKey | None:
        row = await self._db.fetch_one(
            f"SELECT {COLS} FROM gw_api_key WHERE key_hash = ?", (key_hash,)
        )
        return _from_row(row) if row else None

    async def list_paged(
        self,
        *,
        keyword: str | None = None,
        enabled: bool | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ApiKey], int]:
        where: list[str] = []
        params: list[Any] = []
        if keyword:
            where.append("(name LIKE ? OR key_prefix LIKE ?)")
            params.extend([f"%{keyword}%", f"%{keyword}%"])
        if enabled is not None:
            where.append("enabled = ?")
            params.append(1 if enabled else 0)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        total = int(
            await self._db.fetch_val(f"SELECT COUNT(*) FROM gw_api_key{clause}", tuple(params)) or 0
        )
        rows = await self._db.fetch_all(
            f"SELECT {COLS} FROM gw_api_key{clause} ORDER BY id DESC LIMIT {int(limit)} OFFSET {int(offset)}",
            tuple(params),
        )
        return [_from_row(r) for r in rows], total

    async def list_all_active(self) -> list[ApiKey]:
        rows = await self._db.fetch_all(
            f"SELECT {COLS} FROM gw_api_key WHERE enabled = 1 AND revoked_at IS NULL ORDER BY id ASC"
        )
        return [_from_row(r) for r in rows]

    async def update(self, key_id: int, changes: dict[str, Any]) -> bool:
        """局部更新。

        可改字段刻意收敛到「限额、开关、备注」：明文与哈希不可改
        （改哈希等于换密钥，那应该走「新建密钥 + 吊销旧的」）——
        这条限制让「密钥身份」在整个生命周期里是不可变的。
        """
        allowed = {
            "name",
            "rpm_limit",
            "tpm_limit",
            "monthly_token_quota",
            "concurrency_limit",
            "enabled",
            "expires_at",
            "revoked_at",
            "remark",
        }
        sets: list[str] = []
        params: list[Any] = []
        for key, value in changes.items():
            if key == "allowed_models":
                sets.append("allowed_models = ?")
                params.append(dump_json(value) if value else None)
                continue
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
        params.append(key_id)
        affected = await self._db.execute(
            f"UPDATE gw_api_key SET {', '.join(sets)} WHERE id = ?", tuple(params)
        )
        return affected > 0

    async def revoke(self, key_id: int) -> bool:
        """吊销：置 revoked_at 并禁用。密钥行保留，历史审计仍可追溯。"""
        now = now_iso()
        affected = await self._db.execute(
            "UPDATE gw_api_key SET revoked_at = ?, enabled = 0, updated_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now, now, key_id),
        )
        return affected > 0

    async def touch(self, key_id: int) -> None:
        """更新最后使用时间。失败不影响业务请求（由调用方吞掉异常）。"""
        await self._db.execute(
            "UPDATE gw_api_key SET last_used_at = ? WHERE id = ?", (now_iso(), key_id)
        )


__all__ = ["ApiKey", "ApiKeyStore", "generate_secret", "hash_secret"]
