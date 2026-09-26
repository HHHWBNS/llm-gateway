"""MySQL 后端（aiomysql）。

生产环境使用。驱动按需导入：本地无 aiomysql 且配置为 sqlite 时不报错，
只有真的把 `GW_DB_BACKEND=mysql` 打开才会因缺驱动而明确失败。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from .base import (
    BackendUnavailable,
    DatabaseError,
    DuplicateError,
    Params,
    Row,
    render_limit,
    to_percent_placeholders,
)


class MySQLDatabase:
    name = "mysql"

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        database: str,
        *,
        charset: str = "utf8mb4",
        pool_size: int = 10,
    ) -> None:
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._db = database
        self._charset = charset
        self._pool_size = pool_size
        self._pool: Any = None

    async def connect(self) -> None:
        try:
            import aiomysql
        except ImportError as exc:  # pragma: no cover - 取决于部署环境
            raise BackendUnavailable(
                "GW_DB_BACKEND=mysql 需要 aiomysql，请先 pip install aiomysql"
            ) from exc

        try:
            self._pool = await aiomysql.create_pool(
                host=self._host,
                port=self._port,
                user=self._user,
                password=self._password,
                db=self._db,
                charset=self._charset,
                autocommit=True,
                minsize=1,
                maxsize=self._pool_size,
            )
        except Exception as exc:  # pragma: no cover
            raise BackendUnavailable(f"连接 MySQL 失败：{exc}") from exc

    async def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            await self._pool.wait_closed()
            self._pool = None

    async def health(self) -> bool:
        try:
            return await self.fetch_val("SELECT 1") == 1
        except Exception:
            return False

    # ------------------------------------------------------------------ #
    async def _execute(self, sql: str, params: Params, *, want_id: bool) -> tuple[int, int]:
        assert self._pool is not None, "MySQLDatabase.connect() 未调用"
        try:
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(to_percent_placeholders(sql), self._norm(params))
                    return cur.rowcount or 0, cur.lastrowid or 0
        except Exception as exc:
            raise _translate(exc) from exc

    @staticmethod
    def _norm(params: Params) -> Any:
        if params is None:
            return None
        if isinstance(params, dict):
            return params
        return tuple(params)

    async def execute(self, sql: str, params: Params = None) -> int:
        affected, _ = await self._execute(sql, params, want_id=False)
        return affected

    async def execute_returning_id(self, sql: str, params: Params = None) -> int:
        _, last_id = await self._execute(sql, params, want_id=True)
        return int(last_id)

    async def execute_many(self, sql: str, rows: Iterable[Sequence[Any]]) -> int:
        payload = [tuple(r) for r in rows]
        if not payload:
            return 0
        assert self._pool is not None
        try:
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.executemany(to_percent_placeholders(sql), payload)
                    return len(payload)
        except Exception as exc:
            raise _translate(exc) from exc

    async def _query(self, sql: str, params: Params) -> tuple[list[str], list[Sequence[Any]]]:
        assert self._pool is not None
        try:
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(to_percent_placeholders(sql), self._norm(params))
                    names = [d[0] for d in (cur.description or [])]
                    return names, list(await cur.fetchall())
        except Exception as exc:
            raise _translate(exc) from exc

    async def fetch_all(self, sql: str, params: Params = None) -> list[Row]:
        names, rows = await self._query(sql, params)
        return [dict(zip(names, row, strict=False)) for row in rows]

    async def fetch_one(self, sql: str, params: Params = None) -> Row | None:
        names, rows = await self._query(sql, params)
        if not rows:
            return None
        return dict(zip(names, rows[0], strict=False))

    async def fetch_val(self, sql: str, params: Params = None) -> Any:
        row = await self.fetch_one(sql, params)
        if row is None:
            return None
        return next(iter(row.values()), None)

    async def paginate(
        self, sql: str, params: Params = None, *, limit: int | None = None, offset: int | None = None
    ) -> list[Row]:
        return await self.fetch_all(render_limit(sql, limit, offset), params)


def _translate(exc: Exception) -> DatabaseError:
    text = str(exc)
    code = getattr(exc, "args", (None,))[0]
    if code in (1062, 1586) or "Duplicate entry" in text or "UNIQUE constraint" in text:
        return DuplicateError(text)
    return DatabaseError(text)
