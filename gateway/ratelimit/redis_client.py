"""极简异步 Redis 客户端（RESP2，纯标准库）。

为什么自己写：网关只需要 EVAL / GET / SET / INCR / DEL / PING / TTL 这 handful 命令，
而部署环境可能没有 `redis` 这个可选依赖。自研客户端让「Redis 限流」在生产可用、
在缺依赖的机器上也能真实跑通，而不是退化成一次都验证不了的死代码。

支持：
- 连接池（asyncio.Queue），按需建连、失败即弃；
- RESP2 全部基础类型（简单串 / 错误 / 整数 / 批量串 / 数组）；
- 命令超时，避免 Redis 抖动把网关拖死。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


class RedisError(RuntimeError):
    """服务端返回的 -ERR 之类。"""


class RedisUnavailable(RedisError):
    """连不上 / 超时 / 协议异常；调用方据此走降级。"""


class RedisClient:
    def __init__(
        self,
        url: str = "redis://127.0.0.1:6379/0",
        *,
        pool_size: int = 8,
        timeout: float = 1.5,
    ) -> None:
        parsed = urlparse(url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = int(parsed.port or 6379)
        self.db = int((parsed.path or "/0").lstrip("/") or 0)
        self.password = parsed.password
        self._pool_size = max(1, pool_size)
        self._timeout = timeout
        self._pool: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = asyncio.Queue()
        # 并发门控：保证「同一时刻在外的连接数 <= pool_size」，
        # 从而不可能把同一条连接同时交给两个协程。
        self._slots = asyncio.Semaphore(self._pool_size)
        self._created = 0
        self._closed = False

    # ------------------------------------------------------------------ #
    async def _make_conn(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=self._timeout
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise RedisUnavailable(f"连接 Redis {self.host}:{self.port} 失败：{exc}") from exc
        if self.password:
            await self._send(writer, reader, b"AUTH", self.password.encode())
        if self.db:
            await self._send(writer, reader, b"SELECT", str(self.db).encode())
        return reader, writer

    async def _acquire(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """取一条独占连接。

        不变量：进入后必定占用一个槽位（`_release` / `_discard` 负责归还），
        因此在外的连接数永远不超过 `pool_size`，不会出现两个协程共用一条连接
        ——那会让「发命令 A、读响应 B」互相错位，表现为限流放行数比实际少。
        """
        if self._closed:
            raise RedisUnavailable("客户端已关闭")
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=self._timeout)
        except asyncio.TimeoutError as exc:
            raise RedisUnavailable("等待 Redis 连接超时") from exc
        try:
            return self._pool.get_nowait()
        except asyncio.QueueEmpty:
            pass
        if self._created < self._pool_size:
            try:
                conn = await self._make_conn()
            except Exception:
                self._slots.release()
                raise
            self._created += 1
            return conn
        # 理论上不可达（槽位已保证有空闲连接），留作防御
        self._slots.release()
        raise RedisUnavailable("连接池状态异常：无空闲连接")

    def _release(self, conn: tuple[asyncio.StreamReader, asyncio.StreamWriter]) -> None:
        if self._closed:
            try:
                conn[1].close()
            except Exception:  # noqa: BLE001
                pass
            self._created = max(0, self._created - 1)
        else:
            self._pool.put_nowait(conn)
        self._slots.release()

    async def _discard(self, conn: tuple[asyncio.StreamReader, asyncio.StreamWriter]) -> None:
        """丢弃坏连接：连接数减一，槽位照常归还，下次会新建。"""
        try:
            conn[1].close()
        except Exception:  # noqa: BLE001
            pass
        self._created = max(0, self._created - 1)
        self._slots.release()

    # ------------------------------------------------------------------ #
    @staticmethod
    def _encode(args: list[bytes]) -> bytes:
        out = [b"*%d\r\n" % len(args)]
        for arg in args:
            out.append(b"$%d\r\n" % len(arg))
            out.append(arg)
            out.append(b"\r\n")
        return b"".join(out)

    async def _send(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        *args: bytes,
    ) -> Any:
        writer.write(self._encode(list(args)))
        await writer.drain()
        return await self._read_reply(reader)

    async def _read_reply(self, reader: asyncio.StreamReader) -> Any:
        line = await reader.readline()
        if not line:
            raise RedisUnavailable("Redis 连接被关闭")
        prefix, payload = line[:1], line[1:-2]
        if prefix == b"+":
            return payload.decode("utf-8", "replace")
        if prefix == b"-":
            raise RedisError(payload.decode("utf-8", "replace"))
        if prefix == b":":
            return int(payload)
        if prefix == b"$":
            length = int(payload)
            if length == -1:
                return None
            data = await reader.readexactly(length + 2)
            return data[:-2]
        if prefix == b"*":
            count = int(payload)
            if count == -1:
                return None
            return [await self._read_reply(reader) for _ in range(count)]
        raise RedisUnavailable(f"未知 RESP 前缀：{prefix!r}")

    # ------------------------------------------------------------------ #
    async def execute(self, *args: Any) -> Any:
        """执行一条命令。bytes/str/int 均可作为参数。"""
        encoded: list[bytes] = []
        for arg in args:
            if isinstance(arg, bytes):
                encoded.append(arg)
            elif isinstance(arg, str):
                encoded.append(arg.encode("utf-8"))
            else:
                encoded.append(str(arg).encode("utf-8"))
        conn = await self._acquire()
        reader, writer = conn
        try:
            result = await asyncio.wait_for(
                self._send(writer, reader, *encoded), timeout=self._timeout
            )
        except (RedisUnavailable, asyncio.TimeoutError, OSError, asyncio.IncompleteReadError) as exc:
            await self._discard(conn)
            if isinstance(exc, RedisUnavailable):
                raise
            raise RedisUnavailable(str(exc)) from exc
        except RedisError:
            # 命令本身报错（如 Lua 参数错误），连接仍可用
            self._release(conn)
            raise
        self._release(conn)
        return result

    async def eval(self, script: str, keys: list[str], args: list[Any]) -> Any:
        return await self.execute("EVAL", script, len(keys), *keys, *args)

    async def ping(self) -> bool:
        try:
            return (await self.execute("PING")) in (b"PONG", "PONG")
        except RedisError:
            return False

    async def close(self) -> None:
        self._closed = True
        while not self._pool.empty():
            conn = self._pool.get_nowait()
            try:
                conn[1].close()
            except Exception:  # noqa: BLE001
                pass


def decode(value: Any) -> Any:
    """把 RESP 返回的 bytes 归一成 str/int/None/列表。"""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, list):
        return [decode(v) for v in value]
    return value


__all__ = ["RedisClient", "RedisError", "RedisUnavailable", "decode"]
