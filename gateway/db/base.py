"""数据访问层 · 公共契约与 SQL 方言适配。

设计取舍
--------
网关要对两类库说话：生产用 MySQL，本地自测用 SQLite。为了不把 SQLAlchemy 变成硬依赖，
这里定义一个极小的异步 DB 契约（`execute / fetch_all / fetch_one / execute_many / transaction`），
并在写入时把 SQL 占位符统一成 `?`，由各后端按方言翻译。

被适配的三类方言差异，全部集中在 `dialect.py`：
1. `?` → `%s`（MySQL 驱动占位符）；
2. `AUTOINCREMENT` 语义（SQLite 是 `INTEGER PRIMARY KEY AUTOINCREMENT`，MySQL 是 `AUTO_INCREMENT`）；
3. `ON CONFLICT` upsert 语法（SQLite）↔ `ON DUPLICATE KEY UPDATE`（MySQL）。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

Row = dict[str, Any]
Params = Sequence[Any] | Mapping[str, Any] | None


class DatabaseError(RuntimeError):
    """数据层统一异常，屏蔽后端驱动差异。"""


class DuplicateError(DatabaseError):
    """唯一键冲突。调用方据此给出 409 而不是 500。"""


class BackendUnavailable(DatabaseError):
    """后端不可用（驱动缺失、连不上）。"""


@runtime_checkable
class Database(Protocol):
    """异步数据库契约。所有实现必须保证事务边界清晰。"""

    name: str

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def execute(self, sql: str, params: Params = None) -> int:
        """执行写语句，返回受影响行数。"""
        ...

    async def execute_returning_id(self, sql: str, params: Params = None) -> int:
        """执行插入并返回自增主键。"""
        ...

    async def execute_many(self, sql: str, rows: Iterable[Sequence[Any]]) -> int: ...

    async def fetch_all(self, sql: str, params: Params = None) -> list[Row]: ...

    async def fetch_one(self, sql: str, params: Params = None) -> Row | None: ...

    async def fetch_val(self, sql: str, params: Params = None) -> Any: ...

    async def health(self) -> bool: ...


# --------------------------------------------------------------------------- #
# SQL 方言翻译
# --------------------------------------------------------------------------- #

_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"


def to_percent_placeholders(sql: str) -> str:
    """把 `?` 占位符换成 PyMySQL/aiomysql 的 `%s`。

    为什么要自己扫字符，而不是正则替换：**问号不一定是占位符**。它可能出现在
    SQL 的三种「非代码」区域里，逐字符扫描才能准确跳过：

    1. 单引号字符串：`'it''s ?'`（注意 SQL 用两个单引号转义，不是反斜杠）
    2. 反引号标识符：`` `weird?name` ``（MySQL 风格）
    3. 双引号标识符：`"col?umn"`（MySQL 默认 `ANSI_QUOTES` 关闭时双引号是字符串，
       开启时是标识符；两种情况下都不是占位符，都不该被替换）

    踩过的坑：早期只用正则跳过单引号，MySQL 上实测把 `"x?y"` 里的问号也换成了 `%s`，
    产出 `"x%sy"` —— SQLite 上永远暴露不出来，因为 SQLite 后端不做这个翻译。
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # 单引号字符串（'' 为转义）
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        out.append("''")
                        i += 2
                        continue
                    out.append("'")
                    i += 1
                    break
                out.append(sql[i])
                i += 1
            continue
        # 反引号 / 双引号标识符（反引号用 `` 转义；双引号用 "" 转义）
        if ch in ("`", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        out.append(quote * 2)
                        i += 2
                        continue
                    out.append(quote)
                    i += 1
                    break
                out.append(sql[i])
                i += 1
            continue
        # 行注释：-- 到行尾（问号在注释里同样不是占位符）
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                out.append(sql[i])
                i += 1
            continue
        if ch == "?":
            out.append("%s")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def render_limit(sql: str, limit: int | None, offset: int | None) -> str:
    """拼分页子句。两种库语法一致，集中在此便于将来换方言。"""
    if limit is None:
        return sql
    clause = f" LIMIT {int(limit)}"
    if offset:
        clause += f" OFFSET {int(offset)}"
    return sql + clause


def row_dict(cursor_description: Sequence[Any] | None, row: Sequence[Any] | None) -> Row | None:
    """按游标描述把元组行转成 dict。"""
    if row is None or cursor_description is None:
        return None
    return {desc[0]: row[i] for i, desc in enumerate(cursor_description)}


def rows_dict(cursor_description: Sequence[Any] | None, rows: Iterable[Sequence[Any]]) -> list[Row]:
    if cursor_description is None:
        return []
    names = [desc[0] for desc in cursor_description]
    return [dict(zip(names, row, strict=False)) for row in rows]
