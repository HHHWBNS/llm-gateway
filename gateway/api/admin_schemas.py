"""管理 API（`/admin/v1/*`）的请求/响应模型。

这些是**浏览器契约**（管理控制台 `web/` 调用），与业务面 `/v1/*` 的 OpenAI 契约分开定义。

命名约定：Python 侧 snake_case，JSON 出入统一 camelCase
（`alias_generator=to_camel` + `populate_by_name` 双向兼容）。

安全约定：密钥类字段**只进不出** —— 创建请求里没有明文（明文服务端生成），
响应里也永远没有明文与哈希。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel


class ApiModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


# --------------------------------------------------------------------------- #
# 登录与账号
# --------------------------------------------------------------------------- #
class LoginRequest(ApiModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)


class AdminView(ApiModel):
    id: int
    username: str
    display_name: str | None
    role: str
    enabled: bool
    status: str
    last_login_at: str | None
    created_at: str | None = None
    permissions: list[str] = Field(default_factory=list)
    auth_disabled: bool = False


class LoginResponse(ApiModel):
    token: str
    expires_at: int
    user: AdminView
    permissions: list[str]


class AdminCreate(ApiModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=200, description="至少 8 位")
    role: Literal["super_admin", "admin", "viewer"] = "viewer"
    display_name: str | None = Field(default=None, max_length=64)
    enabled: bool = True


class AdminUpdate(ApiModel):
    display_name: str | None = Field(default=None, max_length=64)
    role: Literal["super_admin", "admin", "viewer"] | None = None
    enabled: bool | None = None


class PasswordChange(ApiModel):
    old_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=8, max_length=200)


# --------------------------------------------------------------------------- #
# 供应商与模型
# --------------------------------------------------------------------------- #
class ProviderCreate(ApiModel):
    name: str = Field(min_length=2, max_length=64)
    plugin: Literal["deepseek", "openai", "ollama"]
    base_url: str = Field(min_length=4, max_length=255)
    api_key: str | None = Field(default=None, max_length=512, description="上游密钥，仅写入")
    extra: dict[str, Any] = Field(default_factory=dict)
    timeout_ms: int = Field(default=300_000, ge=1_000, le=600_000)
    connect_ms: int = Field(default=10_000, ge=500, le=120_000)
    max_conns: int = Field(default=64, ge=0, le=10_000, description="0 表示不限")
    enabled: bool = True
    remark: str | None = Field(default=None, max_length=255)

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("baseUrl 必须以 http:// 或 https:// 开头")
        return value.rstrip("/")


class ProviderUpdate(ApiModel):
    name: str | None = Field(default=None, min_length=2, max_length=64)
    plugin: Literal["deepseek", "openai", "ollama"] | None = None
    base_url: str | None = Field(default=None, min_length=4, max_length=255)
    api_key: str | None = None
    extra: dict[str, Any] | None = None
    timeout_ms: int | None = Field(default=None, ge=1_000, le=600_000)
    connect_ms: int | None = Field(default=None, ge=500, le=120_000)
    max_conns: int | None = Field(default=None, ge=0, le=10_000)
    enabled: bool | None = None
    remark: str | None = Field(default=None, max_length=255)


class ModelCreate(ApiModel):
    provider_id: int = Field(ge=1, description="供应商 id")
    model_name: str = Field(min_length=1, max_length=128, description="对外模型名")
    upstream_model: str = Field(min_length=1, max_length=128, description="发给上游的模型名")
    weight: int = Field(default=100, ge=0, le=100_000, description="0 表示不参与调度")
    priority: int = Field(default=100, ge=1, le=10_000, description="越小越优先")
    enabled: bool = True
    supports_stream: bool = True
    max_tokens_cap: int | None = Field(default=None, ge=1, le=1_000_000)
    context_window: int | None = Field(default=None, ge=1, le=10_000_000)
    unit: Literal["token", "request"] = "token"
    price_in: float = Field(default=0.0, ge=0, le=100_000, description="元/千 token")
    price_out: float = Field(default=0.0, ge=0, le=100_000)


class ModelUpdate(ApiModel):
    provider_id: int | None = Field(default=None, ge=1)
    model_name: str | None = Field(default=None, min_length=1, max_length=128)
    upstream_model: str | None = Field(default=None, min_length=1, max_length=128)
    weight: int | None = Field(default=None, ge=0, le=100_000)
    priority: int | None = Field(default=None, ge=1, le=10_000)
    enabled: bool | None = None
    supports_stream: bool | None = None
    max_tokens_cap: int | None = Field(default=None, ge=1, le=1_000_000)
    context_window: int | None = Field(default=None, ge=1, le=10_000_000)
    unit: Literal["token", "request"] | None = None
    price_in: float | None = Field(default=None, ge=0, le=100_000)
    price_out: float | None = Field(default=None, ge=0, le=100_000)


class ProviderProbe(ApiModel):
    """探测一个候选上游「通不通、有哪些模型」。

    刻意**不要求先保存**：控制台是在「新增供应商」表单里就要用它的 ——
    先保存再探测等于逼用户先写一条可能错的配置。所以 baseUrl/plugin/apiKey
    都可以直接由表单传进来；传了 providerId 时，apiKey 留空表示用库里已存的。
    """

    plugin: Literal["deepseek", "openai", "ollama"] = "openai"
    base_url: str = Field(min_length=4, max_length=255)
    api_key: str | None = Field(default=None, max_length=512)
    provider_id: int | None = Field(default=None, ge=1)

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("baseUrl 必须以 http:// 或 https:// 开头")
        return value.rstrip("/")


class QuickAdd(ApiModel):
    """「快速接入」：填密钥 + 选模型，一次把供应商与模型实例都建好。

    这是给**绝大多数场景**用的快捷路径（像 IDE 里加模型那样）：
    选一家预设 → 地址自动带上 → 粘贴密钥 → 抓模型清单 → 勾几个 → 保存。
    要配多实例/负载均衡/故障转移的那些高级参数，仍然走 `/providers` 与 `/models`。
    """

    preset: str | None = Field(default=None, max_length=32, description="预设 key，仅用于命名与审计")
    name: str | None = Field(default=None, max_length=64, description="供应商标识；留空按预设生成")
    plugin: Literal["deepseek", "openai", "ollama"] = "openai"
    base_url: str = Field(min_length=4, max_length=255)
    api_key: str | None = Field(default=None, max_length=512)
    models: list[str] = Field(default_factory=list, max_length=50, description="要启用的上游模型名")
    priority: int = Field(default=100, ge=1, le=10_000)
    weight: int = Field(default=100, ge=0, le=100_000)
    price_in: float = Field(default=0.0, ge=0, le=100_000)
    price_out: float = Field(default=0.0, ge=0, le=100_000)

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("baseUrl 必须以 http:// 或 https:// 开头")
        return value.rstrip("/")


class ModelImport(ApiModel):
    """从上游模型清单批量建模型实例。

    对外模型名默认**等于**上游名（所见即所得）；想给业务方一个稳定别名时，
    用 `aliases` 单独指定，或在导入后再逐条改。

    默认 `enabled=False` —— **导入 ≠ 上线**：上游清单里混着调不通的模型
    （TTS / ASR / 向量 / 生图…），直接启用会让它们参与调度、污染故障转移。
    控制台的路径是 导入（停用）→ 批量探测能力 → 只启用探测通过的。
    """

    provider_id: int = Field(ge=1)
    # 上限 1000 而不是 200：上游 `/models` 动辄上百个（DashScope 一个账号 198 个），
    # 控制台「全选当前筛选」很容易越过 200，那时会吃一个 422 ——
    # 用户看到的是「点了导入啥也没发生」，而不是「选太多了」。
    upstream_models: list[str] = Field(min_length=1, max_length=1000)
    weight: int = Field(default=100, ge=0, le=100_000)
    priority: int = Field(default=100, ge=1, le=10_000)
    enabled: bool = False
    supports_stream: bool = True
    price_in: float = Field(default=0.0, ge=0, le=100_000)
    price_out: float = Field(default=0.0, ge=0, le=100_000)
    aliases: dict[str, str] = Field(
        default_factory=dict, description="上游模型名 → 对外模型名；不给则两者相同"
    )


class ModelBulkDelete(ApiModel):
    """多选删除：一次删掉勾选的多条模型实例。

    不让控制台循环打 `DELETE /models/{id}` 的原因见路由侧注释。
    """

    model_ids: list[int] = Field(min_length=1, max_length=1000)


# --------------------------------------------------------------------------- #
# 密钥
# --------------------------------------------------------------------------- #
class KeyCreate(ApiModel):
    name: str = Field(min_length=1, max_length=64)
    rpm_limit: int = Field(default=60, ge=0, le=1_000_000, description="0 表示不限")
    tpm_limit: int = Field(default=0, ge=0, le=1_000_000_000, description="0 表示不限")
    monthly_token_quota: int = Field(default=0, ge=0, le=10**15, description="0 表示不限")
    concurrency_limit: int = Field(default=0, ge=0, le=100_000, description="0 表示不限")
    allowed_models: list[str] | None = Field(default=None, description="为空 = 全部已启用模型")
    expires_at: datetime | None = None
    remark: str | None = Field(default=None, max_length=255)


class KeyUpdate(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    rpm_limit: int | None = Field(default=None, ge=0, le=1_000_000)
    tpm_limit: int | None = Field(default=None, ge=0, le=1_000_000_000)
    monthly_token_quota: int | None = Field(default=None, ge=0, le=10**15)
    concurrency_limit: int | None = Field(default=None, ge=0, le=100_000)
    allowed_models: list[str] | None = None
    enabled: bool | None = None
    expires_at: datetime | None = None
    remark: str | None = Field(default=None, max_length=255)


class KeyCreated(ApiModel):
    """创建响应：**唯一**一次出现明文密钥。"""

    key: str = Field(description="明文密钥，仅此一次返回，请立即保存")
    warning: str = "该明文密钥只显示这一次，库里只存哈希，事后任何接口都读不回。"
    id: int
    name: str
    key_prefix: str
    rpm_limit: int
    tpm_limit: int
    monthly_token_quota: int
    concurrency_limit: int
    allowed_models: list[str] | None = None
    expires_at: str | None = None


# --------------------------------------------------------------------------- #
# 告警
# --------------------------------------------------------------------------- #
class AlertRuleCreate(ApiModel):
    name: str = Field(min_length=1, max_length=64)
    metric: Literal[
        "ttft_p95_ms",
        "ttft_avg_ms",
        "error_rate",
        "qps",
        "tokens_per_min",
        "active_streams",
        "requests",
    ]
    scope_type: Literal["global", "model", "key"] = "global"
    scope_value: str | None = Field(default=None, max_length=128)
    comparator: Literal["gt", "gte", "lt", "lte"] = "gt"
    threshold: float
    window_sec: int = Field(default=300, ge=30, le=86_400)
    min_samples: int = Field(default=5, ge=1, le=100_000)
    severity: Literal["info", "warning", "critical"] = "warning"
    enabled: bool = True


class AlertRuleUpdate(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    metric: str | None = None
    scope_type: Literal["global", "model", "key"] | None = None
    scope_value: str | None = None
    comparator: Literal["gt", "gte", "lt", "lte"] | None = None
    threshold: float | None = None
    window_sec: int | None = Field(default=None, ge=30, le=86_400)
    min_samples: int | None = Field(default=None, ge=1, le=100_000)
    severity: Literal["info", "warning", "critical"] | None = None
    enabled: bool | None = None


LoginResponse.model_rebuild()


__all__ = [
    "AdminCreate",
    "AdminUpdate",
    "AdminView",
    "AlertRuleCreate",
    "AlertRuleUpdate",
    "ApiModel",
    "KeyCreate",
    "KeyCreated",
    "KeyUpdate",
    "LoginRequest",
    "LoginResponse",
    "ModelCreate",
    "ModelUpdate",
    "PasswordChange",
    "ProviderCreate",
    "ProviderUpdate",
]
