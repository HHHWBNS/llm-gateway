"""对外接口的依赖：数据层、网关核心、API Key 校验与缓存。

API Key 为什么要有进程内缓存：限流本身已经是 Redis 往返，如果每个业务请求
再打一次数据库查密钥，网关就成了数据库的瓶颈。这里做一个 3 秒 TTL 的缓存：

- 好处：正常流量下密钥校验几乎零成本，密钥轮换不需要重启（缓存自动过期）；
- 代价：**吊销/禁用最长 3 秒后才生效**。这个代价是明确选择的：
  吊销的即时性远不如转发吞吐重要，而且限流与配额仍在 Redis 上实时生效。
- 抗暴力：未知密钥不做缓存，避免用随机密钥把缓存打爆（缓存投毒）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request

from ..config import Settings
from ..core.gateway import Gateway
from ..store import Store
from ..store.keys import ApiKey, hash_secret

_KEY_CACHE_TTL_SEC = 3.0
_KEY_CACHE_MAX = 2048


@dataclass(slots=True)
class CachedKey:
    key: ApiKey | None
    expires_at: float


class ApiKeyCache:
    """极小 TTL 缓存。只在命中「已存在的密钥」时写缓存。"""

    def __init__(self, ttl: float = _KEY_CACHE_TTL_SEC, maxsize: int = _KEY_CACHE_MAX) -> None:
        self._ttl = ttl
        self._maxsize = maxsize
        self._data: dict[str, CachedKey] = {}
        self._hits = 0
        self._misses = 0

    def get(self, digest: str) -> ApiKey | None | bool:
        """返回 ApiKey（命中）、None（命中「不存在」）或 False（未命中缓存）。"""
        entry = self._data.get(digest)
        if entry is None:
            return False
        if entry.expires_at < time.monotonic():
            self._data.pop(digest, None)
            return False
        self._hits += 1
        return entry.key

    def put(self, digest: str, key: ApiKey) -> None:
        if len(self._data) >= self._maxsize:
            # 简单清理：丢掉最早到期的一批，避免无界增长
            items = sorted(self._data.items(), key=lambda kv: kv[1].expires_at)
            for old_key, _ in items[: self._maxsize // 4]:
                self._data.pop(old_key, None)
        self._data[digest] = CachedKey(key=key, expires_at=time.monotonic() + self._ttl)

    def clear(self) -> None:
        self._data.clear()

    def evict_key_id(self, key_id: int) -> int:
        """按密钥 id 逐出缓存条目。

        用途：管理面执行「修改 / 吊销」后必须**立即**生效，不能等 TTL 到期。
        否则会出现「控制台显示已吊销，但网关还在放行」——安全语义上不可接受。
        """
        targets = [digest for digest, entry in self._data.items() if entry.key and entry.key.id == key_id]
        for digest in targets:
            self._data.pop(digest, None)
        return len(targets)

    def stats(self) -> dict[str, int]:
        return {"size": len(self._data), "hits": self._hits, "misses": self._misses}


def store_of(request: Request) -> Store:
    store = getattr(request.app.state, "gw_store", None)
    if store is None:  # pragma: no cover
        raise HTTPException(status_code=500, detail="网关数据层未初始化")
    return store


def gateway_of(request: Request) -> Gateway:
    gateway = getattr(request.app.state, "gw_gateway", None)
    if gateway is None:  # pragma: no cover
        raise HTTPException(status_code=500, detail="网关核心未初始化")
    return gateway


def key_cache_of(request: Request) -> ApiKeyCache:
    cache = getattr(request.app.state, "gw_key_cache", None)
    if cache is None:  # pragma: no cover
        cache = ApiKeyCache()
        request.app.state.gw_key_cache = cache
    return cache


async def resolve_api_key(request: Request, secret: str) -> ApiKey | None:
    """按哈希查密钥，带短 TTL 缓存。"""
    digest = hash_secret(secret)
    cache = key_cache_of(request)
    cached = cache.get(digest)
    if cached is not False:
        return cached  # type: ignore[return-value]

    store = store_of(request)
    key = await store.keys.get_by_hash(digest)
    if key is not None:
        cache.put(digest, key)
    return key


def spawn(coro, *, name: str) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    return task


__all__ = [
    "ApiKeyCache",
    "CachedKey",
    "Settings",
    "gateway_of",
    "key_cache_of",
    "resolve_api_key",
    "spawn",
    "store_of",
]
