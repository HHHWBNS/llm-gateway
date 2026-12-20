"""网关配置。

配置来源优先级（**前者覆盖后者**）：

    1. 真实的进程环境变量（服务管理器 / Docker / shell export）
    2. 项目根目录的 `.env` 文件
    3. `Settings` 里的内置默认值

`.env` 的解析与加载在 `gateway/envfile.py`（纯标准库，工具与运行时共用一份）。

**光有 `.env` 文件不等于配置生效**（本项目踩过）：曾经工具写好了 `.env`、
自检脚本读着 `.env` 报「已使用专用账号」，而网关进程其实连的是 SQLite ——
因为没有任何代码把 `.env` 读进进程环境。所以 `load_settings()` 会真的加载它，
`/health` 会回报「读了哪个文件、生效了几个键」，并且 `tools/verify_config.py`
从**进程实际行为**反查配置是否生效，而不是只检查文件内容。

注：`Settings` 刻意做成 **pydantic BaseModel** 而不是 dataclass。
原因是 FastAPI 只把「已注册的 Pydantic 模型」识别为可注入的依赖类型；
普通 dataclass 出现在路由签名里会被当成**请求体字段**，
报出难查的 `422 Field required: body.payload`（本项目踩过一次）。
"""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel

from .envfile import DEFAULT_ENV_FILE, env_file_status, load_env_file, parse_env_file

BASE_DIR = Path(__file__).resolve().parent.parent

# 自动路由的对外模型名：调用方只配 base_url + API Key + model=auto，
# 网关按请求复杂度选便宜/高性能档位，再按优先级降级。
AUTO_MODEL_NAME = "auto"


def _env(key: str, default: str | None = None) -> str | None:
    value = os.environ.get(key)
    return default if value is None or value == "" else value


def _env_int(key: str, default: int) -> int:
    raw = _env(key)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    raw = _env(key)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    raw = _env(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_list(key: str, default: list[str]) -> list[str]:
    raw = _env(key)
    if raw is None:
        return default
    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings(BaseModel):
    """运行配置。字段全部可用 `GW_*` 环境变量覆盖（见 `load_settings`）。

    注意：这里**不能**用 `model_config` 作为字段名 —— 它是 pydantic 的保留属性名，
    用作字段会让 BaseModel 的元类直接失败（表现为类没被注册成模型，
    然后 FastAPI 把 `settings: Settings` 当成请求体字段，报 422）。
    """

    # ---------------- 基础 ----------------
    app_name: str = "llm-gateway"
    env: str = "dev"
    debug: bool = True

    # 业务流量监听地址（公网/内网由部署层决定，网关自身不做网络隔离）
    host: str = "127.0.0.1"
    port: int = 8001

    # ---------------- 数据库 ----------------
    # mysql：生产；sqlite：本地自测（无需 MySQL 实例即可跑通全链路）
    db_backend: str = "sqlite"
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = "root"
    mysql_password: str = ""
    mysql_db: str = "llm_gateway"
    mysql_charset: str = "utf8mb4"
    mysql_pool_size: int = 10
    sqlite_path: str = str(BASE_DIR / "var" / "gateway.db")

    # ---------------- Redis 限流 ----------------
    redis_url: str = "redis://127.0.0.1:6379/0"
    # 默认关闭：工程标准（《AI Agent 单人全栈工程开发手册》01 §1.1.2）明确「不引入 Redis」，
    # 本项目是单机单实例，进程内存限流已足够。
    # 需要「跨进程/跨重启精确月度配额」时才显式打开（GW_REDIS_ENABLED=true），
    # 决策与代价见 erp-agent/docs/adr/0005-llm-gateway-的-redis-依赖降为可选.md。
    redis_enabled: bool = False
    # 降级开关：Redis 不可用时是否退化为进程内存滑动窗口（单实例语义，多实例会放大配额）
    rate_limit_memory_fallback: bool = True

    # ---------------- 网关行为 ----------------
    # 上游默认超时（长回答/推理模型可能需要数分钟；与 agent 侧 300s 默认值对齐）
    upstream_timeout_ms: int = 300_000
    upstream_connect_ms: int = 10_000

    # 客户端断开后，等待上游响应收尾的宽限时间（秒），到期强制取消
    client_abort_grace_sec: float = 2.0

    # 故障转移：单请求最多尝试几个候选
    max_failover_attempts: int = 3
    # 自动路由（model=auto）的起始档位：留空时按已启用模型优先级自动取
    # （数值最小 = 高性能档，下一档 = 便宜档）
    auto_strong_model: str = ""
    auto_cheap_model: str = ""
    # 同候选内的瞬态错误重试次数（0 = 不重试，直接换下一个候选）。
    # 只对 429 / 5xx / 网络超时这类可恢复错误生效，4xx 不重试。
    retry_limit: int = 0
    # 同候选重试前的等待基数（毫秒）；第 n 次重试等待 n * retry_backoff_ms
    retry_backoff_ms: int = 300
    # 候选熔断：连续失败多少次后熔断
    breaker_failure_threshold: int = 5
    # 熔断冷却秒数
    breaker_cooldown_sec: int = 30

    # 模型健康检查
    health_check_enabled: bool = True
    health_check_interval_sec: int = 60

    # 配置版本轮询间隔（秒）。
    # 这不只是「缓存刷新频率」——它是**多实例下密钥吊销/限额变更的传播延迟上限**：
    # 管理面变更后会 bump 版本号，本实例轮询到变化才清密钥缓存。
    # 调大等于延长「吊销生效」的承诺时间；调小会增加空查询。
    config_poll_interval_sec: float = 3.0

    # 审计与采样
    conversation_sample_rate: float = 0.0  # 0~1，默认不落对话内容
    conversation_max_chars: int = 20_000

    # 旁路统计刷盘间隔（秒）；请求日志先入内存队列，由后台任务批量写库
    metrics_flush_interval_sec: float = 1.0
    metrics_queue_max: int = 10_000

    # ---------------- 数据保留 ----------------
    # 请求日志保留天数。**0 = 永久保留（不推荐）**。
    #
    # `gw_request_log` 是**每请求一行**：日均 5 万请求就是一年 1800 万行。
    # 不清的话单机磁盘迟早写满，而写满时的表现是「审计写不进去 + 业务被拖慢」，
    # 不是一句「磁盘满了」那么直观。所以默认 30 天，由后台任务分批删。
    log_retention_days: int = 30
    # 对话采样保留天数。默认比请求日志短：采样本就属于敏感数据，
    # 「留得越久风险越大」这条比「留得越久越好查」更重要。
    conversation_retention_days: int = 7
    # 清理任务的执行间隔（秒）。默认 6 小时：清理本身很轻（走 created_at 索引、
    # 分批删），跑得勤一点可以让单次删除量更小、更不容易撞上业务高峰。
    retention_interval_sec: float = 6 * 3600.0

    # 单次请求体上限（字节）；20MB 容纳带 base64 图片的多模态消息
    max_request_bytes: int = 20 * 1024 * 1024

    # ---------------- 管理面（/admin/v1/*） ----------------
    admin_prefix: str = "/admin/v1"
    # 管理面单独监听端口；为 0 表示与业务同端口（仅单机自测）。
    #
    # **生产建议设成独立端口**（配合下面的 admin_host 默认只绑回环）：
    # 业务端口绑 0.0.0.0、管理端口绑 127.0.0.1，管理面就**在网络层不可达**，
    # 不必依赖反代规则写对。同一个进程内两个监听器共享 App 状态
    # （Store / Gateway / 后台任务只有一份），所以不是「两个进程」那种隔离级别 ——
    # 它解决的是「管理面暴露在网络里」这件事，不解决「同进程 OOM」。
    admin_port: int = 0
    # 管理面的绑定地址。默认只绑回环：要跨机器访问管理面，必须显式改成内网地址
    # 并同时配 admin_allow_cidrs —— 默认值刻意选「打不开」而不是「对全网开放」。
    admin_host: str = "127.0.0.1"
    # 管理面来源白名单（CIDR 或 IP）；为空 = 不限制（仅建议 dev）
    admin_allow_cidrs: list[str] = []
    # token 签名密钥。不配置则每次启动随机生成（单实例可用）；
    # 多实例必须显式配同一个值，否则各实例签发的 token 互不认
    admin_token_secret: str = secrets.token_urlsafe(32)
    admin_token_ttl_sec: int = 8 * 3600
    # 仅限本机开发的控制台免登录开关；默认关闭。开启后管理面以 local-admin 超级管理员身份工作，
    # 且只在管理面绑定回环地址时生效（生产不要打开）。
    admin_auth_disabled: bool = False
    # 首次启动若无管理员则创建；密码留空则随机生成并只在启动日志输出一次。
    #
    # `bootstrap_admin_enabled=False` 表示**不自动建号**（适合「管理员由人预先建好」
    # 或「只是起一次服务做验证、不该改数据」的场景，见 tools/verify_config.py）。
    bootstrap_admin_enabled: bool = True
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = ""

    # 网关对外标识
    gateway_version: str = "1.0.0"

    # 日志
    log_level: str = "INFO"

    @property
    def is_sqlite(self) -> bool:
        return self.db_backend.lower() == "sqlite"

    def mysql_dsn(self) -> str:
        """仅用于日志的脱敏连接串。"""
        return (
            f"mysql://{self.mysql_user}@{self.mysql_host}:{self.mysql_port}/{self.mysql_db}"
            f"?charset={self.mysql_charset}"
        )


def load_settings(*, env_file: Path | None = None, load_dotenv: bool = True) -> Settings:
    """装配配置。

    默认会先把项目根目录的 `.env` 读进进程环境（**不覆盖**已有的环境变量），
    再从环境变量装配。测试可传 `load_dotenv=False` 或
    `monkeypatch` 环境变量后调 `get_settings.cache_clear()`。

    配置文件路径可用环境变量 `GW_ENV_FILE` 覆盖（多环境/多份配置时用得上，
    `tools/verify_config.py --env xxx` 就走这条路）。
    """
    if load_dotenv:
        override_path = os.environ.get("GW_ENV_FILE")
        load_env_file(Path(override_path) if override_path else env_file)
    s = Settings()
    s.env = _env("GW_ENV", s.env) or s.env
    s.debug = _env_bool("GW_DEBUG", s.debug)
    s.host = _env("GW_HOST", s.host) or s.host
    s.port = _env_int("GW_PORT", s.port)

    s.db_backend = (_env("GW_DB_BACKEND", s.db_backend) or s.db_backend).lower()
    s.mysql_host = _env("GW_MYSQL_HOST", s.mysql_host) or s.mysql_host
    s.mysql_port = _env_int("GW_MYSQL_PORT", s.mysql_port)
    s.mysql_user = _env("GW_MYSQL_USER", s.mysql_user) or s.mysql_user
    s.mysql_password = _env("GW_MYSQL_PASSWORD", s.mysql_password) or ""
    s.mysql_db = _env("GW_MYSQL_DB", s.mysql_db) or s.mysql_db
    s.mysql_pool_size = _env_int("GW_MYSQL_POOL_SIZE", s.mysql_pool_size)
    s.sqlite_path = _env("GW_SQLITE_PATH", s.sqlite_path) or s.sqlite_path

    s.redis_url = _env("GW_REDIS_URL", s.redis_url) or s.redis_url
    s.redis_enabled = _env_bool("GW_REDIS_ENABLED", s.redis_enabled)
    s.rate_limit_memory_fallback = _env_bool(
        "GW_RATE_LIMIT_MEMORY_FALLBACK", s.rate_limit_memory_fallback
    )


    s.upstream_timeout_ms = _env_int("GW_UPSTREAM_TIMEOUT_MS", s.upstream_timeout_ms)
    s.upstream_connect_ms = _env_int("GW_UPSTREAM_CONNECT_MS", s.upstream_connect_ms)
    s.client_abort_grace_sec = _env_float("GW_CLIENT_ABORT_GRACE_SEC", s.client_abort_grace_sec)
    s.max_failover_attempts = _env_int("GW_MAX_FAILOVER_ATTEMPTS", s.max_failover_attempts)
    s.auto_strong_model = (_env("GW_AUTO_STRONG_MODEL", s.auto_strong_model) or "").strip()
    s.auto_cheap_model = (_env("GW_AUTO_CHEAP_MODEL", s.auto_cheap_model) or "").strip()
    s.retry_limit = max(0, _env_int("GW_RETRY_LIMIT", s.retry_limit))
    s.retry_backoff_ms = max(0, _env_int("GW_RETRY_BACKOFF_MS", s.retry_backoff_ms))
    s.breaker_failure_threshold = _env_int(
        "GW_BREAKER_FAILURE_THRESHOLD", s.breaker_failure_threshold
    )
    s.breaker_cooldown_sec = _env_int("GW_BREAKER_COOLDOWN_SEC", s.breaker_cooldown_sec)

    s.health_check_enabled = _env_bool("GW_HEALTH_CHECK_ENABLED", s.health_check_enabled)
    s.health_check_interval_sec = _env_int(
        "GW_HEALTH_CHECK_INTERVAL_SEC", s.health_check_interval_sec
    )
    s.config_poll_interval_sec = _env_float(
        "GW_CONFIG_POLL_INTERVAL_SEC", s.config_poll_interval_sec
    )

    s.conversation_sample_rate = _env_float(
        "GW_CONVERSATION_SAMPLE_RATE", s.conversation_sample_rate
    )
    s.conversation_max_chars = _env_int("GW_CONVERSATION_MAX_CHARS", s.conversation_max_chars)
    s.metrics_flush_interval_sec = _env_float(
        "GW_METRICS_FLUSH_INTERVAL_SEC", s.metrics_flush_interval_sec
    )
    s.metrics_queue_max = _env_int("GW_METRICS_QUEUE_MAX", s.metrics_queue_max)
    s.max_request_bytes = _env_int("GW_MAX_REQUEST_BYTES", s.max_request_bytes)

    s.log_retention_days = _env_int("GW_LOG_RETENTION_DAYS", s.log_retention_days)
    s.conversation_retention_days = _env_int(
        "GW_CONVERSATION_RETENTION_DAYS", s.conversation_retention_days
    )
    s.retention_interval_sec = _env_float("GW_RETENTION_INTERVAL_SEC", s.retention_interval_sec)


    s.admin_allow_cidrs = _env_list("GW_ADMIN_ALLOW_CIDRS", s.admin_allow_cidrs)
    s.admin_port = _env_int("GW_ADMIN_PORT", s.admin_port)
    s.admin_host = _env("GW_ADMIN_HOST", s.admin_host) or s.admin_host
    s.admin_token_secret = _env("GW_ADMIN_TOKEN_SECRET", s.admin_token_secret) or s.admin_token_secret
    s.admin_token_ttl_sec = _env_int("GW_ADMIN_TOKEN_TTL_SEC", s.admin_token_ttl_sec)
    s.admin_auth_disabled = _env_bool("GW_ADMIN_AUTH_DISABLED", s.admin_auth_disabled)
    s.bootstrap_admin_username = (
        _env("GW_BOOTSTRAP_ADMIN_USERNAME", s.bootstrap_admin_username) or s.bootstrap_admin_username
    )
    s.bootstrap_admin_password = _env("GW_BOOTSTRAP_ADMIN_PASSWORD", s.bootstrap_admin_password) or ""
    s.bootstrap_admin_enabled = _env_bool(
        "GW_BOOTSTRAP_ADMIN_ENABLED", s.bootstrap_admin_enabled
    )

    s.log_level = (_env("GW_LOG_LEVEL", s.log_level) or s.log_level).upper()
    return s


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
