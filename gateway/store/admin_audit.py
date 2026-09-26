"""管理端操作审计仓储。

每一次写操作都要留痕：谁、何时、从哪个 IP、改了什么（前后值）、结果如何。
审计写失败不能拖垮业务请求，因此这里吞掉异常并记日志 —— 但会显式记账，
避免「以为有审计其实没有」。
"""

from __future__ import annotations

import logging
from typing import Any

from ..db import Database
from .common import dump_json, now_iso

logger = logging.getLogger(__name__)

COLUMNS = (
    "actor_id, actor_name, action, target_type, target_id, before_json, after_json, "
    "result, message, client_ip, created_at"
)


class AuditStore:
    def __init__(self, db: Database) -> None:
        self._db = db
        self.write_failures = 0

    async def record(
        self,
        *,
        actor_id: int | None,
        actor_name: str | None,
        action: str,
        target_type: str | None = None,
        target_id: Any = None,
        before: Any = None,
        after: Any = None,
        result: str = "ok",
        message: str | None = None,
        client_ip: str | None = None,
    ) -> None:
        try:
            await self._db.execute(
                f"INSERT INTO ctrl_admin_audit ({COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    actor_id,
                    actor_name,
                    action,
                    target_type,
                    str(target_id) if target_id is not None else None,
                    dump_json(before) if before is not None else None,
                    dump_json(after) if after is not None else None,
                    result,
                    (message or "")[:512] or None,
                    client_ip,
                    now_iso(),
                ),
            )
        except Exception:  # noqa: BLE001 - 审计失败不能影响业务
            self.write_failures += 1
            logger.exception("写管理审计失败 action=%s target=%s", action, target_id)

    async def search(
        self,
        *,
        actor: str | None = None,
        action: str | None = None,
        result: str | None = None,
        target_id: str | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        if actor:
            where.append("actor_name LIKE ?")
            params.append(f"%{actor}%")
        if action:
            where.append("action LIKE ?")
            params.append(f"{action}%")
        if result:
            where.append("result = ?")
            params.append(result)
        if target_id:
            where.append("target_id = ?")
            params.append(target_id)
        if start:
            where.append("created_at >= ?")
            params.append(start)
        if end:
            where.append("created_at <= ?")
            params.append(end)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        total = int(
            await self._db.fetch_val(f"SELECT COUNT(*) FROM ctrl_admin_audit{clause}", tuple(params))
            or 0
        )
        rows = await self._db.fetch_all(
            f"SELECT * FROM ctrl_admin_audit{clause} ORDER BY id DESC "
            f"LIMIT {int(limit)} OFFSET {int(offset)}",
            tuple(params),
        )
        return rows, total


__all__ = ["AuditStore"]
