"""FastAPI 应用装配与进程级后台任务。

一个进程、一个库，两个面：

    /v1/*         业务面（OpenAI 兼容，API Key 鉴权）
    /admin/v1/*   管理面（管理员 token + 内网来源白名单）

**为什么网关独立进程**（这是硬约束，别把它和管理面合并回去）：网关是长连接服务，
一个进程里挂着成百上千条 SSE。若管理端与它同进程，管理端的一次发布/慢查询/OOM
会直接打断所有在飞的 SSE。所以「管理功能」可以并进来（同库同进程的 API），
但「管理端的操作与部署」不能和长连接共命运 —— 这一条由部署层保证：
管理面可用 `GW_ADMIN_PORT` 单独暴露（默认只绑回环），且受 `GW_ADMIN_ALLOW_CIDRS` 约束。

**管理面端口分离是怎么做的**（`GW_ADMIN_PORT != 0` 时）：

    GW_PORT=8001       业务面 + /health
    GW_ADMIN_PORT=8101 管理面 + /metrics + /health     （默认绑 127.0.0.1）

同一个 ASGI app 挂两个 uvicorn 监听器（第二个 `lifespan="off"`，所以
Store / Gateway / 后台任务仍然只有一份，不会重复刷盘或重复滚账单），
再按**请求落在哪个监听端口**做路径隔离：业务端口不暴露 `/admin/*` 与 `/metrics`，
管理端口不提供 `/v1/*`。这样「管理面不对外」是网络层保证，而不是靠反代规则写对。

启动顺序（失败即整体启动失败，不做「半可用」）：

    Store（建表 + 连接）→ Limiter（Redis/内存）→ Gateway（httpx + 旁路账本）
    → bootstrap 超级管理员 → 后台任务（配置热加载 / 健康检查 / 告警评估 / 账单滚动）
    → 管理面监听器（若配了 GW_ADMIN_PORT）
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse

from .api import admin_router
from .api.admin_security import check_admin_source
from .api.deps import ApiKeyCache
from .api.routers import chat_router
from .config import Settings, env_file_status, get_settings
from .core.alerts_eval import evaluate_rules
from .core.gateway import Gateway
from .core.logging_setup import configure_logging, trace_context_middleware
from .ratelimit import build_limiter
from .store import Store
from .store.common import day_start, utcnow

logger = logging.getLogger(__name__)

# 版本号**只有一处真相源**：`gateway/__init__.py` 的 `__version__`。
# 这里原先自己写死了一份 `__version__ = "1.0.0"`，于是 `/health` 报的版本
# 和包版本会在发版时各走各的——2026-09-27 发 v1.0.1 的容器探活就实测到了：
# 镜像里包版本是 1.0.1，`/health` 却还报 1.0.0（P14-3 探活发现并修）。
# 回归测试：`tests/test_critical_paths.py::test_health_reports_the_package_version`。
from . import __version__  # noqa: E402  （放在 logger 之后：可读性优先，导入顺序无副作用）

# 只有管理面才提供的东西：管理 API 与 Prometheus 指标，
# 以及 /docs 这类会**全文暴露**管理接口的文档页（放业务端口等于泄漏接口清单）。
_ADMIN_ONLY_PREFIXES = ("/metrics", "/docs", "/redoc", "/openapi.json")


def _days_ago(days: int) -> str:
    """N 天前的 UTC 时间文本（库里时间列统一存文本，见 `store/common.py`）。"""
    from datetime import timedelta

    return (utcnow() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


class BackgroundJobs:
    """网关进程内的后台任务。

    五件事，都是「数据面或本进程自己要做」的：

    - **配置热加载**：轮询 `gw_config_version`，变了就清缓存重建；
    - **上游健康检查**：写回 `health_state`，供管理面展示；
    - **告警评估**：读旁路日志聚合 + 进程内运行时指标，命中阈值写告警事件；
    - **账单滚动**：按天聚合 `gw_request_log`，导出报表时不必全扫明细；
    - **数据保留**：删掉超过保留期的请求日志与对话采样（见 `log_retention_days`）。

    最后一件不能省：`gw_request_log` 是每请求一行，不清的话单机磁盘迟早写满，
    而写满时的表现是「审计写不进去 + 业务被拖慢」，不好归因。

    审计刷盘不在这里（`UsageLedger` 自己管）。

    多实例注意：这五个任务都是**进程内循环，没有选主**。网关多实例部署时
    账单滚动、告警评估与数据保留会重复执行（幂等，不会写重，但浪费开销）。

    **架构约束**：管理端的「发布/重启」不能和这里的 SSE 长连接共命运 ——
    所以管理面要单独暴露端口（`GW_ADMIN_PORT`），前端与运维操作不经过业务端口。
    """

    def __init__(
        self,
        store: Store,
        gateway: Gateway,
        settings: Settings,
        key_cache: ApiKeyCache,
    ) -> None:
        self._store = store
        self._gateway = gateway
        self._settings = settings
        self._key_cache = key_cache
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()
        self._config_version = 0
        self.stats: dict[str, Any] = {
            "configReloads": 0,
            "healthChecks": 0,
            "alertsFired": 0,
            "lastRollup": None,
            "purgedRows": 0,
            "lastPurge": None,
        }

    async def start(self) -> None:
        self._config_version = await self._store.config_version()
        self._tasks = [
            asyncio.create_task(self._config_watcher(), name="gw-config-watch"),
            asyncio.create_task(self._alert_loop(), name="gw-alert-loop"),
            asyncio.create_task(self._billing_loop(), name="gw-billing-rollup"),
            asyncio.create_task(self._retention_loop(), name="gw-retention"),
        ]
        if self._settings.health_check_enabled:
            self._tasks.append(asyncio.create_task(self._health_loop(), name="gw-health-loop"))

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    # ------------------------------------------------------------------ #
    async def _sleep(self, seconds: float) -> bool:
        """可被停止信号打断的睡眠。返回 True 表示应当继续循环。"""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            return True
        return False

    async def _safe(self, coro) -> None:  # type: ignore[no-untyped-def]
        try:
            await coro
        except Exception:  # noqa: BLE001 - 后台任务必须活下去
            logger.exception("后台任务执行失败（下一轮重试）")

    async def _config_watcher(self) -> None:
        """版本号变化 → 清空进程内缓存，实现配置热加载（管理面写入后立即生效）。

        这个轮询也是**多实例下密钥/限额变更的传播机制**：管理面吊销或改限额后会
        `bump_version()`，本实例即使没收到那次 HTTP 请求（流量被负载均衡打到别的实例），
        也会在轮询周期内清掉密钥缓存。因此「吊销最长 3 秒生效」是**承诺的上限**，
        而不是碰巧等到了 TTL。

        间隔取 3 秒是权衡：再短会增加无意义的数据库查询（每实例每分钟 20 次），
        再长会让吊销的传播变慢。改这里等于改吊销的传播延迟，别只当成「缓存刷新」。
        """
        interval = self._settings.config_poll_interval_sec
        while not self._stop.is_set():
            if not await self._sleep(interval):
                return
            try:
                version = await self._store.config_version()
            except Exception:  # noqa: BLE001 - 数据库抖动不应终止任务
                logger.warning("读取配置版本失败，下一轮重试", exc_info=True)
                continue
            if version != self._config_version:
                logger.info("检测到配置变更：version %s → %s", self._config_version, version)
                self._config_version = version
                self._key_cache.clear()
                self.stats["configReloads"] += 1

    async def _health_loop(self) -> None:
        from .api.routers.admin_config import probe_provider

        interval = max(15, self._settings.health_check_interval_sec)
        while not self._stop.is_set():
            if not await self._sleep(interval):
                return

            async def _check() -> None:
                providers = [p for p in await self._store.providers.list_all() if p.enabled]
                results = await asyncio.gather(
                    *(probe_provider(p) for p in providers), return_exceptions=True
                )
                for provider, result in zip(providers, results, strict=False):
                    if isinstance(result, BaseException):
                        continue
                    state, error = result
                    await self._store.providers.mark_health(provider.id, state, error)
                self.stats["healthChecks"] += 1

            await self._safe(_check())

    async def _alert_loop(self) -> None:
        interval = max(15.0, self._settings.alert_interval_sec)

        async def _evaluate() -> None:
            fired = await evaluate_rules(self._store, self._gateway)
            self.stats["alertsFired"] += len(fired)

        while not self._stop.is_set():
            if not await self._sleep(interval):
                return
            await self._safe(_evaluate())

    async def _billing_loop(self) -> None:
        interval = max(60.0, self._settings.billing_rollup_interval_sec)

        async def _rollup() -> None:
            await self._store.billing.rollup_day(day_start(0))
            await self._store.billing.rollup_day(day_start(1))
            self.stats["lastRollup"] = utcnow().isoformat()

        while not self._stop.is_set():
            if not await self._sleep(interval):
                return
            await self._safe(_rollup())

    async def _retention_loop(self) -> None:
        """按保留期清理请求日志与对话采样。

        启动后**先等一个间隔**再删（不在启动瞬间删）：如果保留期被误配成 0 天以上
        之外的怪值，至少留出一段时间让人从日志里看出「清理任务要动手了」。
        每次跑完把删除行数累加进 `stats`，管理面大盘能直接看到。
        """
        interval = max(300.0, self._settings.retention_interval_sec)

        async def _purge() -> None:
            days = self._settings.log_retention_days
            conv_days = self._settings.conversation_retention_days
            removed = 0
            if days > 0:
                removed += await self._store.logs.purge_before(_days_ago(days))
            if conv_days > 0:
                removed += await self._store.conversations.purge_before(_days_ago(conv_days))
            self.stats["purgedRows"] += removed
            self.stats["lastPurge"] = utcnow().isoformat()
            if removed:
                logger.info(
                    "数据保留清理完成：删除 %d 行（请求日志 >%d 天、对话采样 >%d 天）",
                    removed,
                    days,
                    conv_days,
                )

        while not self._stop.is_set():
            if not await self._sleep(interval):
                return
            await self._safe(_purge())


def _is_admin_surface(path: str, admin_prefix: str) -> bool:
    """请求的目标是否属于「只在管理面提供」的那一侧。"""
    return path.startswith(admin_prefix) or path.startswith(_ADMIN_ONLY_PREFIXES)


class AdminListener:
    """管理面专用监听器（`GW_ADMIN_PORT != 0` 时启用）。

    用 `lifespan="off"` 起第二个 uvicorn Server：这样它**不会**再跑一遍应用的
    lifespan —— Store/Gateway/后台任务仍然由主监听器初始化且只有一份。
    若在这里也跑 lifespan，就会有两个旁路账本、两套账单滚动、两个告警评估，
    表现为「审计写两份」「告警翻倍」，而且很难查。

    为什么调 `Server._serve()` 而不是看起来更正规的 `Server.serve()`：
    `serve()` 会 `capture_signals()`，而当前线程就是主线程，于是它会把
    SIGINT/SIGTERM 的处理器**换成自己的** `handle_exit`。结果 Ctrl+C / SIGTERM
    只会让管理面监听器退出，主监听器永远收不到停止信号 —— 进程看起来「卡住了」。
    `_serve()` 是同一个实现但不管信号（信号仍归主监听器）。
    它是私有方法，所以这里显式检查存在性：uvicorn 哪天改名了，要在**启动时**
    大声失败，而不是留下一个「信号失灵」的隐患。

    路径隔离放在 `create_app` 的中间件里（按 `scope["server"]` 的端口号判断），
    不在这个类里做 —— 因为同一个 app 对象被两个监听器共享。
    """

    def __init__(self, app: FastAPI, settings: Settings) -> None:
        self._app = app
        self._settings = settings
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self._started = asyncio.Event()
        self._error: BaseException | None = None

    async def start(self) -> None:
        settings = self._settings
        config = uvicorn.Config(
            self._app,
            host=settings.admin_host,
            port=settings.admin_port,
            log_level=settings.log_level.lower(),
            # 不重复跑 lifespan：状态归主监听器所有
            lifespan="off",
            access_log=False,
        )
        self._server = uvicorn.Server(config)
        serve_impl = getattr(self._server, "_serve", None)
        if serve_impl is None:  # pragma: no cover - 取决于 uvicorn 版本
            raise RuntimeError(
                "当前 uvicorn 版本没有 Server._serve，无法在不接管信号的前提下"
                "启动管理面独立监听。请改回 GW_ADMIN_PORT=0（同端口 + 反代隔离），"
                "或改用兼容的 uvicorn 版本。"
            )
        self._task = asyncio.create_task(self._run(serve_impl), name="gw-admin-listener")

        # 等它真的绑定成功再返回：绑定失败（端口被占/地址不可绑定）必须让整体启动失败，
        # 而不是「业务起来了、管理面悄悄没起」——那是最难发现的半可用状态。
        deadline = asyncio.get_running_loop().time() + 10.0
        while asyncio.get_running_loop().time() < deadline:
            if self._error is not None:
                raise RuntimeError(
                    f"管理面监听器启动失败：{settings.admin_host}:{settings.admin_port}"
                    f" -> {type(self._error).__name__}: {self._error}"
                ) from self._error
            if self._server is not None and self._server.started:
                logger.info(
                    "管理面独立监听：http://%s:%s%s（业务端口不暴露管理面与 /metrics）",
                    settings.admin_host,
                    settings.admin_port,
                    settings.admin_prefix,
                )
                return
            if self._task is not None and self._task.done():
                break
            await asyncio.sleep(0.05)
        raise RuntimeError(
            f"管理面监听器未能在 10 秒内绑定 {settings.admin_host}:{settings.admin_port}"
            "（端口被占用或地址不可绑定）"
        )

    async def _run(self, serve_impl) -> None:  # type: ignore[no-untyped-def]
        try:
            await serve_impl()
        except BaseException as exc:  # noqa: BLE001 - 启动失败要能把原因带回 start()
            # uvicorn 绑定失败时会 sys.exit(1)（SystemExit），这里一并兜住
            self._error = exc
        finally:
            self._started.set()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None


async def _bootstrap_admin(store: Store, settings: Settings) -> None:
    """首次启动创建超级管理员。密码只打印一次，绝不落库明文。

    `GW_BOOTSTRAP_ADMIN_ENABLED=false` 时完全不动数据 —— 这条开关是给
    「验证脚本起一次服务」和「管理员由人预先建好」这两类场景用的：
    **起一次服务不该悄悄改库**。之前就是少了这个开关，
    跑一次配置验证就在正式库里留下了一个密码已丢失的管理员账号。
    """
    if not settings.bootstrap_admin_enabled:
        logger.debug("GW_BOOTSTRAP_ADMIN_ENABLED=false，跳过自动建号")
        return
    if await store.admins.count() > 0:
        return
    import secrets

    password = settings.bootstrap_admin_password or secrets.token_urlsafe(12)
    await store.admins.create(
        username=settings.bootstrap_admin_username,
        password=password,
        role="super_admin",
        display_name="超级管理员",
    )
    banner = (
        "\n"
        + "=" * 72
        + "\n  首次启动：已创建超级管理员账号\n"
        + f"    用户名：{settings.bootstrap_admin_username}\n"
        + f"    密  码：{password}\n"
        + "  该密码只显示这一次，请立即登录控制台并修改。\n"
        + "=" * 72
    )
    print(banner, flush=True)
    logger.warning("已创建初始超级管理员 %s（密码仅在上方输出一次）", settings.bootstrap_admin_username)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    # 结构化 JSON 日志（手册 01 §1.5.2）：字段固定、trace_id 由 ContextVar 注入，
    # 与 erp-agent 侧同名字段，两侧日志进同一套检索时不用写两套解析。
    configure_logging(settings.log_level)

    env_state = env_file_status()
    if env_state["count"]:
        logger.info("配置来源：%s（%d 个键生效）", env_state["path"], env_state["count"])
    else:
        logger.info("未读取到 .env，全部使用进程环境变量与内置默认值")

    store = await Store.open(settings)
    app.state.gw_store = store

    limiter = await build_limiter(settings)
    gateway = Gateway(store, limiter, settings)
    await gateway.start()
    app.state.gw_gateway = gateway
    app.state.gw_key_cache = ApiKeyCache()

    await _bootstrap_admin(store, settings)

    jobs = BackgroundJobs(store, gateway, settings, app.state.gw_key_cache)
    await jobs.start()
    app.state.gw_jobs = jobs

    if not settings.admin_allow_cidrs:
        logger.warning(
            "GW_ADMIN_ALLOW_CIDRS 为空：管理面不限制来源网段。生产环境请配置成运维网段。"
        )
    if settings.admin_auth_disabled:
        logger.warning(
            "GW_ADMIN_AUTH_DISABLED=true：管理面免登录（仅本地开发用，生产务必关闭）"
        )

    admin_listener: AdminListener | None = None
    if settings.admin_port:
        admin_listener = AdminListener(app, settings)
        await admin_listener.start()
    else:
        logger.warning(
            "GW_ADMIN_PORT 未配置：管理面与业务面共用 %s:%s。"
            "生产建议设成独立端口（默认只绑回环），让管理面在网络层不可达。",
            settings.host,
            settings.port,
        )

    logger.info(
        "网关已启动：db=%s limiter=%s（降级=%s）业务 /v1 · 管理 %s%s",
        store.db.name,
        limiter.backend,
        limiter.degraded,
        settings.admin_prefix,
        f"@:{settings.admin_port}" if settings.admin_port else f"@:{settings.port}",
    )
    try:
        yield
    finally:
        if admin_listener is not None:
            await admin_listener.stop()
        await jobs.stop()
        await gateway.stop()
        await limiter.close()
        await store.close()
        logger.info("网关已停止")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(
        title="LLM 网关",
        description=(
            "OpenAI 兼容的 LLM 网关：SSE 原样透传、插件化适配器、负载均衡与故障转移、"
            "Redis 滑动窗口限流、旁路 token 统计。\n\n"
            "同一个进程提供两个面：`/v1/*` 业务面（API Key 鉴权）与 "
            "`/admin/v1/*` 管理面（管理员 token + 内网白名单）。"
            "管理页面不内嵌在网关里，前端是独立工程（`web/`）。"
        ),
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    app.state.settings = settings

    # 网关自身不做跨域策略，交由部署层；这里只放开预检以免联调受阻
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Trace-Id", "X-Gateway-Attempts", "Retry-After", "X-RateLimit-Limit"],
    )

    app.include_router(chat_router.router)
    app.include_router(admin_router)

    @app.middleware("http")
    async def admin_network_guard(request: Request, call_next):
        """管理面来源校验（内网白名单）+ 按监听端口做路径隔离。

        这是**第一道**防线（第二道在 `admin_security.get_store` 里，每个管理路由
        必经）。为什么做成中间件而不是 router 级 `dependencies=[Depends(...)]`：
        FastAPI 0.141 下，只要 router 带路由级依赖，同路由里形如
        `settings: Settings = Depends(get_settings)` 的参数就会被**误判为请求体字段**，
        合成 `Body_*` 包裹模型，调用方只会收到难以定位的
        `422 Field required: body.payload`。中间件与参数解析完全解耦，没有这个副作用，
        而且在路由匹配之前执行，不存在的管理路径也会被挡住。

        端口隔离部分：配了 `GW_ADMIN_PORT` 时同一个 app 被两个监听器共享，
        `request.scope["server"]` 是**本连接落在哪个监听套接字**（host, port），
        据此判定：管理端口不提供业务面，业务端口不暴露管理面与 /metrics。
        返回 404（不是 403）—— 不告诉扫描者「这个路径存在只是不给你」。
        """
        path = request.url.path
        admin_prefix = settings.admin_prefix
        if settings.admin_port:
            listening_port = (request.scope.get("server") or (None, None))[1]
            wants_admin = _is_admin_surface(path, admin_prefix)
            if listening_port == settings.admin_port:
                if not wants_admin and path != "/health":
                    return JSONResponse(status_code=404, content={"detail": "Not Found"})
            elif wants_admin:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})

        if _is_admin_surface(path, admin_prefix):
            try:
                check_admin_source(request, settings)
            except HTTPException as exc:
                return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return await call_next(request)

    @app.middleware("http")
    async def trace_context(request: Request, call_next):
        """给每个请求绑一个标识，并在响应头里回传（手册 02 §2.4.1 / ADR-0004 补偿控制）。

        实现抽在 `core/logging_setup.py` 里（好测）；这里只负责注册。注册顺序在管理面守卫之后，
        FastAPI 的中间件是**后注册的先执行**，所以它能覆盖到守卫返回的 404——
        "有问题的请求恰好没标识"是排查时最气人的那件事。
        """
        return await trace_context_middleware(request, call_next)

    @app.get("/health", tags=["ops"], summary="探活（不需要密钥）")
    async def health(request: Request):
        store: Store = request.app.state.gw_store
        gateway: Gateway = request.app.state.gw_gateway
        db_ok = await store.db.health()
        limiter = gateway.limiter
        return {
            "ok": db_ok,
            "version": __version__,
            "database": {
                "backend": store.db.name,
                "ok": db_ok,
                # 账号与库名（不含密码）：排查「到底连的是不是那个专用账号」时，
                # 这是唯一可信的答案 —— 配置文件写了什么不算数。
                "user": settings.mysql_user if not settings.is_sqlite else None,
                "name": settings.mysql_db if not settings.is_sqlite else settings.sqlite_path,
            },
            "limiter": {
                "backend": limiter.backend,
                "degraded": limiter.degraded,
                "reason": limiter.degrade_reason,
            },
            # 本次进程到底读了哪个 .env、生效了几个键。
            # 「配了却没生效」这类问题的第一个问题就是这个。
            "envFile": env_file_status(),
            "configVersion": await store.config_version(),
            "serverTime": utcnow().isoformat(),
        }

    @app.get("/metrics", tags=["ops"], summary="Prometheus 文本格式指标（旁路）")
    async def metrics(request: Request):
        return PlainTextResponse(_render_metrics(request), media_type="text/plain; version=0.0.4")

    @app.get("/v1/models", tags=["openai"], summary="模型清单（OpenAI 兼容）")
    async def list_openai_models(request: Request):
        from .api.deps import resolve_api_key
        from .api.routers.chat_router import extract_secret

        secret = extract_secret(
            request.headers.get("authorization"), request.headers.get("x-api-key")
        )
        if not secret or await resolve_api_key(request, secret) is None:
            return JSONResponse(
                status_code=401,
                content={
                    "error": {
                        "message": "API Key 无效",
                        "type": "authentication_error",
                        "code": "invalid_api_key",
                    }
                },
            )
        store: Store = request.app.state.gw_store
        names = await store.models.usable_model_names()
        now = int(utcnow().timestamp())
        return {
            "object": "list",
            "data": [
                {"id": name, "object": "model", "created": now, "owned_by": "llm-gateway"}
                for name in names
            ],
        }

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):  # pragma: no cover
        logger.exception("未处理异常 path=%s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "message": "网关内部错误",
                    "type": "api_error",
                    "code": "internal_error",
                }
            },
        )

    return app


def _render_metrics(request: Request) -> str:
    """把旁路统计渲染成 Prometheus 文本格式。

    只输出**能从旁路拿到**的指标，不为了凑数去动请求链路。
    进程级指标标注 `scope="instance"`：多实例部署时需要按实例聚合。
    """
    gateway: Gateway = request.app.state.gw_gateway
    store: Store = request.app.state.gw_store
    runtime = gateway.runtime_snapshot()
    router = gateway.router.snapshot()
    ledger = runtime["ledger"]
    lines = [
        "# HELP gw_active_streams 当前活跃 SSE 流数（本实例）",
        "# TYPE gw_active_streams gauge",
        f'gw_active_streams{{scope="instance"}} {runtime["active_streams"]}',
        "# HELP gw_total_streams 累计 SSE 流数（本实例）",
        "# TYPE gw_total_streams counter",
        f'gw_total_streams{{scope="instance"}} {runtime["total_streams"]}',
        "# HELP gw_audit_queue_pending 待落库的审计日志条数",
        "# TYPE gw_audit_queue_pending gauge",
        f"gw_audit_queue_pending {gateway.ledger.pending}",
        "# HELP gw_audit_dropped_total 因队列满被丢弃的审计条数",
        "# TYPE gw_audit_dropped_total counter",
        f'gw_audit_dropped_total {ledger["dropped"]}',
        "# HELP gw_audit_flush_failed_total 审计刷盘失败次数",
        "# TYPE gw_audit_flush_failed_total counter",
        f'gw_audit_flush_failed_total {ledger["failed"]}',
        "# HELP gw_provider_inflight 各供应商在飞请求数",
        "# TYPE gw_provider_inflight gauge",
    ]
    for provider_id, count in router.inflight.items():
        lines.append(f'gw_provider_inflight{{provider_id="{provider_id}"}} {count}')
    lines.extend(
        [
            "# HELP gw_breaker_open 熔断打开的候选数",
            "# TYPE gw_breaker_open gauge",
            f'gw_breaker_open {sum(1 for b in router.breakers if b["state"] != "closed")}',
            "# HELP gw_protection_events_total 网关保护触发次数（按原因）",
            "# TYPE gw_protection_events_total counter",
        ]
    )
    for reason, count in router.counts.items():
        lines.append(f'gw_protection_events_total{{reason="{reason}"}} {count}')
    lines.extend(
        [
            "# HELP gw_limiter_degraded 限流是否降级到内存实现（1=是）",
            "# TYPE gw_limiter_degraded gauge",
            f"gw_limiter_degraded {1 if gateway.limiter.degraded else 0}",
            "# HELP gw_config_version 配置版本号（热加载依据）",
            "# TYPE gw_config_version gauge",
            f"gw_config_version {getattr(request.app.state.gw_jobs, '_config_version', 0)}",
        ]
    )
    return "\n".join(lines) + "\n"


app = create_app()


__all__ = ["app", "create_app", "__version__"]
