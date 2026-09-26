"""仓储集合：一次装配，全局共享。

数据面与管理面**同库同 Store** —— 这是刻意选择（单机中小规模：改一个字段只动一处）：

- 数据面：`providers` / `models`（转发选路要用，每请求都读）、`keys`（鉴权）、
  `logs` / `conversations`（旁路产出的事实）；
- 管理面：`admins`（账号与 RBAC）、`audit`（操作审计）、`billing`（账单聚合）、
  `alerts`（告警规则与事件）。

表名前缀区分归属：`gw_*` 是数据面，`ctrl_*` 是管理面。将来若要多实例或
「管理凭据与数据面物理隔离」，拆分点就是 `ctrl_*` 这一组（它们与 `gw_*`
之间只有弱引用，没有跨表外键）。

`Store.open()` 同时负责建表与连接。`gw_config_version` 是热加载的广播机制：
任何配置写入后自增，网关各实例轮询到变化就清缓存重建，无需重启。
"""

from __future__ import annotations

import logging

from ..config import Settings
from ..db import Database, build_database, init_schema
from .admin_audit import AuditStore
from .admin_users import AdminStore
from .alerts import AlertStore
from .billing import BillingStore
from .common import now_iso
from .keys import ApiKeyStore
from .logs import ConversationLogStore, RequestLogStore
from .models import ModelStore, ProviderStore

logger = logging.getLogger(__name__)


class Store:
    def __init__(self, db: Database) -> None:
        self.db = db
        # 数据面
        self.providers = ProviderStore(db)
        self.models = ModelStore(db)
        self.keys = ApiKeyStore(db)
        self.logs = RequestLogStore(db)
        self.conversations = ConversationLogStore(db)
        # 管理面
        self.admins = AdminStore(db)
        self.audit = AuditStore(db)
        self.billing = BillingStore(db)
        self.alerts = AlertStore(db)

    @classmethod
    async def open(cls, settings: Settings) -> Store:
        db = build_database(settings)
        await db.connect()
        await init_schema(db, settings)
        store = cls(db)
        logger.info("数据库就绪：backend=%s", db.name)
        return store

    async def close(self) -> None:
        await self.db.close()

    # ------------------------------------------------------------------ #
    # 配置版本（热加载）
    # ------------------------------------------------------------------ #
    async def config_version(self) -> int:
        try:
            value = await self.db.fetch_val("SELECT version FROM gw_config_version WHERE id = 1")
            return int(value or 1)
        except Exception:  # noqa: BLE001 - 版本读失败不应中断业务
            return 1

    async def bump_version(self, actor: str | None = None) -> int:
        """任何配置写入后调用；网关各实例轮询到此值变化即清缓存重建。

        注意它同时是**密钥吊销/限额变更在多实例间的传播机制**：
        收到请求的实例会就地逐出缓存，其它实例靠轮询版本号清缓存。
        """
        await self.db.execute(
            "UPDATE gw_config_version SET version = version + 1, updated_by = ?, updated_at = ? "
            "WHERE id = 1",
            (actor, now_iso()),
        )
        return await self.config_version()


__all__ = ["Store"]
