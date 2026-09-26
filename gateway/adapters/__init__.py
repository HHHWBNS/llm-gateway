"""适配器插件注册表。

插件化的最小实现：新增一家上游 = 写一个满足 `ModelAdapter` 契约的类 + 在这里注册。
网关其余部分（路由、转发、记账、审计）不认识任何具体供应商。

落库的 `gw_provider.plugin` 存的就是这里的 `key`。历史数据里出现未注册的 key 时，
按 OpenAI 兼容处理并打 WARNING —— 宁可让请求跑起来也不要因为一个枚举值 500。
"""

from __future__ import annotations

import logging

from .base import AdapterError, ModelAdapter, PreparedRequest, StreamEvent, Usage
from .deepseek_adapter import DeepSeekAdapter
from .ollama_adapter import OllamaAdapter
from .openai_adapter import OpenAIAdapter

logger = logging.getLogger(__name__)

_REGISTRY: dict[str, ModelAdapter] = {}


def register(adapter: ModelAdapter, *, override: bool = False) -> None:
    key = adapter.key
    if key in _REGISTRY and not override:
        raise ValueError(f"适配器 key 重复：{key}")
    _REGISTRY[key] = adapter
    logger.debug("注册模型适配器：%s（%s）", key, adapter.display_name)


def get(plugin: str | None) -> ModelAdapter:
    key = (plugin or "").strip().lower()
    adapter = _REGISTRY.get(key)
    if adapter is not None:
        return adapter
    if key:
        logger.warning("未注册的 plugin=%r，按 OpenAI 兼容协议处理", plugin)
    return _REGISTRY["openai"]


def has(plugin: str) -> bool:
    return plugin.strip().lower() in _REGISTRY


def keys() -> list[str]:
    return sorted(_REGISTRY)


def describe() -> list[dict[str, object]]:
    """给管理端「新增供应商」下拉用的插件清单（camelCase，跟管理面其余响应一致）。"""
    return [
        {
            "key": adapter.key,
            "displayName": adapter.display_name,
            "defaultBaseUrl": adapter.default_base_url,
            "requiresApiKey": adapter.requires_api_key,
            "frameKind": getattr(adapter, "frame_kind", "sse"),
        }
        for adapter in (_REGISTRY[k] for k in sorted(_REGISTRY))
    ]


def _bootstrap() -> None:
    register(OpenAIAdapter())
    register(DeepSeekAdapter())
    register(OllamaAdapter())


_bootstrap()


__all__ = [
    "AdapterError",
    "ModelAdapter",
    "PreparedRequest",
    "StreamEvent",
    "Usage",
    "describe",
    "get",
    "has",
    "keys",
    "register",
]
