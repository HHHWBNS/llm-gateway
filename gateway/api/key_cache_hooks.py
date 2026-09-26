"""密钥变更后的缓存逐出。

背景：网关的 API Key 校验走一个 3 秒 TTL 的进程内缓存（见 `api/deps.py`），
正常流量下这是必要的（否则每个请求都要打库）。

但「修改限额」与「吊销」必须**立即**生效 —— 控制台显示已吊销、网关还在放行，
在安全语义上是不可接受的。因此管理面每次执行密钥写操作后，就地逐出该条目，
不等 TTL。

多实例时还有第二道措施：管理面同时 `bump_version()`，其它实例的配置轮询
（`BackgroundJobs._config_watcher`）看到版本变化会清空自己的缓存，
所以「吊销最长 3 秒生效」是承诺的上限，而不是碰巧等到 TTL。
"""

from __future__ import annotations

import logging

from fastapi import Request

logger = logging.getLogger(__name__)


def evict_key_cache(request: Request, gateway_key_id: int) -> int:
    """逐出指定网关密钥 id 的缓存条目，返回逐出条数。

    只逐出受影响的那一条，不清空整个缓存：清空会让紧随其后的正常流量
    全部回源查库，在高 QPS 下等于一次小规模数据库抖动。
    """
    cache = getattr(request.app.state, "gw_key_cache", None)
    if cache is None:
        return 0
    try:
        removed = cache.evict_key_id(gateway_key_id)
    except Exception:  # noqa: BLE001 - 逐出失败不能影响写操作结果
        logger.warning("逐出密钥缓存失败 key_id=%s", gateway_key_id, exc_info=True)
        return 0
    if removed:
        logger.info("密钥变更即时生效：已逐出缓存 %s 条（key_id=%s）", removed, gateway_key_id)
    return removed


__all__ = ["evict_key_cache"]
