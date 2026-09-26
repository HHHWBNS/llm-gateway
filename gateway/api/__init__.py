"""API 装配。

两个面，两套凭据，互不相通：

| 前缀 | 面向 | 凭据 | 用途 |
|---|---|---|---|
| `/v1/*` | 业务调用方（OpenAI SDK） | API Key（`gw_api_key` 的哈希） | 对话补全、模型清单 |
| `/admin/v1/*` | 管理控制台 | 管理员签名的 token + 内网来源白名单 | 配置、密钥、大盘、审计、账单、告警 |

「网关不内嵌管理页」这条约束仍然成立：`/admin/v1/*` 只提供 API，
页面在独立的前端工程里（`web/`），由部署层决定对谁开放。
"""

from __future__ import annotations

from .routers import admin_router

__all__ = ["admin_router"]
