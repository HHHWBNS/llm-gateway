"""常见上游的**预填信息**：只为省掉「去查文档抄 baseUrl」这一件事。

设计口径（重要，避免把它做成会过期的"真理表"）：

- 这里的东西**全是预填值**，界面上都可改。上游改域名、出新品，都不影响已有配置；
  真接不通时用户改一下地址就行，而不是被一张写死的表卡住。
- **不根据 `sk-` 去猜哪一家**：OpenAI、DeepSeek、Moonshot 的 key 都是 `sk-` 开头，
  猜错比不猜更糟（会把 key 发到错误的域名）。只有**明确无歧义**的前缀才给提示，
  例如 OpenRouter 的 `sk-or-`。
- 插件选择是 `openai` 的那几家，本质上都是「OpenAI 兼容」，走同一个适配器；
  差别只在地址与鉴权方式。DeepSeek 有专门的适配器（会剔掉 reasoner 不支持的参数）。
- Ollama 是唯一**不需要密钥**的，单独标注出来。

要加一家新的：往 `PRESETS` 里加一条即可，`/admin/v1/provider-presets` 会自动带上。
"""

from __future__ import annotations

from typing import Any

#: 预设清单。字段含义：
#:   key        稳定标识（审计与前端回显用）
#:   label      界面上显示的名字
#:   plugin     用哪个适配器
#:   base_url   预填地址（**要含 /v1 这类版本前缀**，适配器只在其后拼 /chat/completions）
#:   requires_api_key  是否需要密钥（Ollama 不需要）
#:   key_hint   密钥前缀提示，仅用于**提示**，不做自动选择
#:   note       界面上的一句说明
PRESETS: list[dict[str, Any]] = [
    {
        "key": "deepseek",
        "label": "DeepSeek（官方）",
        "plugin": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "requires_api_key": True,
        "key_hint": "sk-",
        "note": "模型名是 deepseek-chat / deepseek-reasoner；reasoner 的采样参数会被自动剔除",
    },
    {
        "key": "openai",
        "label": "OpenAI（官方）",
        "plugin": "openai",
        "base_url": "https://api.openai.com/v1",
        "requires_api_key": True,
        "key_hint": "sk-",
        "note": "直连 OpenAI 通常需要能访问其域名",
    },
    {
        "key": "dashscope",
        "label": "通义千问（DashScope 兼容模式）",
        "plugin": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "requires_api_key": True,
        "key_hint": "sk-",
        "note": "必须用「兼容模式」这个地址，控制台的 DashScope 原生地址协议不同",
    },
    {
        "key": "zhipu",
        "label": "智谱 GLM",
        "plugin": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "requires_api_key": True,
        "key_hint": "",
        "note": "模型名如 glm-4-plus",
    },
    {
        "key": "moonshot",
        "label": "Moonshot（Kimi）",
        "plugin": "openai",
        "base_url": "https://api.moonshot.cn/v1",
        "requires_api_key": True,
        "key_hint": "sk-",
        "note": "模型名如 moonshot-v1-8k",
    },
    {
        "key": "siliconflow",
        "label": "硅基流动 SiliconFlow",
        "plugin": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "requires_api_key": True,
        "key_hint": "sk-",
        "note": "聚合多家开源模型，模型名形如 Qwen/Qwen2.5-7B-Instruct",
    },
    {
        "key": "openrouter",
        "label": "OpenRouter",
        "plugin": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "requires_api_key": True,
        # 这一家的前缀**无歧义**，所以给提示（但依然不自动选中）
        "key_hint": "sk-or-",
        "note": "聚合型网关；模型名形如 deepseek/deepseek-chat",
    },
    {
        "key": "ollama",
        "label": "Ollama（本机推理）",
        "plugin": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "requires_api_key": False,
        "key_hint": "",
        "note": "不需要密钥；协议与 OpenAI 不同，由 Ollama 适配器翻译",
    },
    {
        "key": "custom",
        "label": "自定义（OpenAI 兼容）",
        "plugin": "openai",
        "base_url": "",
        "requires_api_key": True,
        "key_hint": "",
        "note": "vLLM / one-api / new-api / 自建服务都填这里；地址要含 /v1 这类版本前缀",
    },
]


def describe() -> list[dict[str, Any]]:
    """给控制台「快速接入」用的预设清单（camelCase，与管理面其余响应一致）。"""
    return [
        {
            "key": item["key"],
            "label": item["label"],
            "plugin": item["plugin"],
            "baseUrl": item["base_url"],
            "requiresApiKey": item["requires_api_key"],
            "keyHint": item["key_hint"],
            "note": item["note"],
        }
        for item in PRESETS
    ]


def get(preset_key: str) -> dict[str, Any] | None:
    for item in PRESETS:
        if item["key"] == preset_key:
            return item
    return None


def guess_by_key(api_key: str) -> str | None:
    """按密钥前缀**猜测**预设 key —— 只在无歧义时返回，否则 None。

    刻意不处理 `sk-`：它同时对应 OpenAI / DeepSeek / Moonshot，
    猜错会把密钥发到错误的域名。宁可让用户自己选一下。
    """
    key = (api_key or "").strip().lower()
    if key.startswith("sk-or-"):
        return "openrouter"
    return None


__all__ = ["PRESETS", "describe", "get", "guess_by_key"]
