"""SQLite 后端（标准库实现）。

用途：本地自测 / 单机小流量。语义与 MySQL 后端保持一致：
- 写语句串行（SQLite 单写者），读语句走连接池并发；
- 开启 WAL，读写不互相阻塞；
- 连接是线程亲和的，因此所有阻塞操作都丢进线程池执行，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from .base import (
    BackendUnavailable,
    DatabaseError,
    DuplicateError,
    Params,
    Row,
    render_limit,
)


class SQLiteDatabase:
    name = "sqlite"

    def __init__(self, path: str, pool_size: int = 4) -> None:
        self._path = path
        self._pool_size = max(1, pool_size)
        self._pool: asyncio.Queue[sqlite3.Connection] = asyncio.Queue()
        self._write_lock = asyncio.Lock()
        self._started = False

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def connect(self) -> None:
        if self._started:
            return
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        for _ in range(self._pool_size):
            conn = await asyncio.get_running_loop().run_in_executor(None, self._new_conn)
            self._pool.put_nowait(conn)
        self._started = True

    def _new_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=15, isolation_level=None, check_same_thread=False)
        conn.row_factory = None
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    async def close(self) -> None:
        while not self._pool.empty():
            conn = self._pool.get_nowait()
            await asyncio.get_running_loop().run_in_executor(None, conn.close)
        self._started = False

    async def health(self) -> bool:
        try:
            return await self.fetch_val("SELECT 1") == 1
        except Exception:
            return False

    # ------------------------------------------------------------------ #
    # 执行原语
    # ------------------------------------------------------------------ #
    async def _run(self, fn, *args):
        loop = asyncio.get_running_loop()
        conn = await self._pool.get()
        try:
            return await loop.run_in_executor(None, fn, conn, *args)
        except sqlite3.IntegrityError as exc:
            raise DuplicateError(str(exc)) from exc
        except sqlite3.Error as exc:
            raise DatabaseError(str(exc)) from exc
        finally:
            self._pool.put_nowait(conn)

    @staticmethod
    def _bind(params: Params) -> Sequence[Any] | dict[str, Any]:
        if params is None:
            return ()
        if isinstance(params, dict):
            return params
        return tuple(params)

    @staticmethod
    def _do_execute(conn: sqlite3.Connection, sql: str, params: Params) -> sqlite3.Cursor:
        return conn.execute(sql, SQLiteDatabase._bind(params))

    async def execute(self, sql: str, params: Params = None) -> int:
        async with self._write_lock:
            cur = await self._run(self._do_execute, sql, params)
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

    async def execute_returning_id(self, sql: str, params: Params = None) -> int:
        async with self._write_lock:

            def _fn(conn: sqlite3.Connection) -> int:
                cur = conn.execute(sql, self._bind(params))
                return int(cur.lastrowid or 0)

            return await self._run(_fn)

    async def execute_many(self, sql: str, rows: Iterable[Sequence[Any]]) -> int:
        payload = [tuple(r) for r in rows]
        if not payload:
            return 0
        async with self._write_lock:

            def _fn(conn: sqlite3.Connection) -> int:
                conn.execute("BEGIN")
                try:
                    conn.executemany(sql, payload)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                return len(payload)

            return await self._run(_fn)

    async def fetch_all(self, sql: str, params: Params = None) -> list[Row]:
        def _fn(conn: sqlite3.Connection) -> list[Row]:
            cur = conn.execute(sql, self._bind(params))
            names = [d[0] for d in cur.description or []]
            return [dict(zip(names, row, strict=False)) for row in cur.fetchall()]

        return await self._run(_fn)

    async def fetch_one(self, sql: str, params: Params = None) -> Row | None:
        def _fn(conn: sqlite3.Connection) -> Row | None:
            cur = conn.execute(sql, self._bind(params))
            row = cur.fetchone()
            if row is None:
                return None
            names = [d[0] for d in cur.description or []]
            return dict(zip(names, row, strict=False))

        return await self._run(_fn)

    async def fetch_val(self, sql: str, params: Params = None) -> Any:
        row = await self.fetch_one(sql, params)
        if row is None:
            return None
        return next(iter(row.values()), None)

    async def paginate(
        self, sql: str, params: Params = None, *, limit: int | None = None, offset: int | None = None
    ) -> list[Row]:
        return await self.fetch_all(render_limit(sql, limit, offset), params)
