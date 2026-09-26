"""部署就绪自检。

在**目标部署环境**上跑：
    python tools/check_deploy_ready.py

它是只读的：不建表、不改配置、不写数据库（唯一的写操作是从 env 文件读配置）。
目的是把 [docs/DEPLOY-CHECKLIST.md](../docs/DEPLOY-CHECKLIST.md) 里能自动判定的项先过一遍，
让你带着明确结论去做人工步骤，而不是连「驱动装没装」都要现场试。

检查项与严重度：

    BLOCK  上线阻塞项，必须解决
    WARN   需要人工确认或会影响可靠性
    OK     通过
    SKIP   环境不适用（例如没配 Redis）

退出码：0 表示无 BLOCK；1 表示存在 BLOCK。

用法补充：
    python tools/check_deploy_ready.py --env .env      # 指定配置文件
    python tools/check_deploy_ready.py --try-mysql     # 尝试真实连接 MySQL 核对表结构
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Windows 控制台默认 GBK，中文与特殊符号会炸；强制 UTF-8 并容错
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001 - 老版本 Python 或非标准流
    pass

LEVEL_BLOCK = "BLOCK"
LEVEL_WARN = "WARN"
LEVEL_OK = "OK"
LEVEL_SKIP = "SKIP"

MARK = {LEVEL_BLOCK: "[阻塞]", LEVEL_WARN: "[注意]", LEVEL_OK: "[通过]", LEVEL_SKIP: "[跳过]"}

results: list[tuple[str, str, str]] = []


def record(level: str, title: str, detail: str = "") -> None:
    results.append((level, title, detail))
    suffix = f" —— {detail}" if detail else ""
    print(f"  {MARK[level]} {title}{suffix}")


# --------------------------------------------------------------------------- #
# 读取 .env 文件
# --------------------------------------------------------------------------- #
# 解析器**共用** `gateway.envfile.parse_env_file`，不在这里再写一份：
# 工具与运行时对同一份 .env 的理解必须完全一致，否则会出现
# 「自检说配好了、服务读出来不是那个值」这种最难查的分歧。
#
# 注意本脚本**只检查「文件与进程环境里配了什么」**，不等于「服务真的用了什么」。
# 后者由 tools/verify_config.py 负责（真起一次服务，从 /health 反查）。
from gateway.envfile import DEFAULT_ENV_FILE, parse_env_file  # noqa: E402

read_env_file = parse_env_file


def merged_env(env_files: list[Path]) -> dict[str, str]:
    """进程环境优先，其次按顺序合并 env 文件（后面的不覆盖已有的）。

    与运行时**同一套优先级**（见 `gateway/config.py` 的 docstring）：
    进程环境 > .env > 内置默认值。
    """
    data: dict[str, str] = {}
    for path in env_files:
        for key, value in read_env_file(path).items():
            data.setdefault(key, value)
    for key, value in os.environ.items():
        if value:
            data[key] = value
    return data


def env(env_map: dict[str, str], key: str, default: str = "") -> str:
    return env_map.get(key, default) or default


# --------------------------------------------------------------------------- #
# 各检查项
# --------------------------------------------------------------------------- #
def check_python() -> None:
    version = sys.version_info
    text = f"{version.major}.{version.minor}.{version.micro}"
    if version < (3, 11):
        record(LEVEL_BLOCK, "Python 版本", f"当前 {text}，项目要求 >= 3.11（用了 X | Y 类型语法与 3.11 特性）")
    else:
        record(LEVEL_OK, "Python 版本", text)


def check_core_deps() -> None:
    missing = []
    for module, package in (
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("httpx", "httpx"),
        ("pydantic", "pydantic"),
    ):
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    if missing:
        record(LEVEL_BLOCK, "核心依赖", f"缺少：{', '.join(missing)}（pip install {' '.join(missing)}）")
    else:
        record(LEVEL_OK, "核心依赖", "fastapi / uvicorn / httpx / pydantic 均在")


def check_mysql_driver(env_map: dict[str, str]) -> None:
    backend = env(env_map, "GW_DB_BACKEND", "sqlite")
    if backend != "mysql":
        record(LEVEL_SKIP, "MySQL 驱动", f"后端为 {backend}（SQLite 无需驱动）")
        return
    try:
        import aiomysql  # noqa: F401
    except ImportError:
        record(
            LEVEL_BLOCK,
            "MySQL 驱动",
            "后端配了 mysql 但缺 aiomysql —— pip install aiomysql",
        )
        return
    record(LEVEL_OK, "MySQL 驱动", "aiomysql 可导入")

    # cryptography：不是「锦上添花」，实测缺了会在启动阶段直接失败。
    # MySQL 8 默认 caching_sha2_password，非 TLS 连接做完整认证时客户端要用 RSA
    # 公钥加密密码。服务端有 fast-path 缓存，缓存命中时不需要它 —— 所以症状是
    # 「用 root 一直好好的，换成专用账号就起不来」，很难往依赖上想。
    try:
        import cryptography  # noqa: F401
    except ImportError:
        record(
            LEVEL_BLOCK,
            "MySQL 认证依赖",
            "缺 cryptography：MySQL 8 默认 caching_sha2_password 在非 TLS 连接上"
            "需要它做 RSA 公钥交换。pip install cryptography（见 requirements.txt 的说明）",
        )
    else:
        record(LEVEL_OK, "MySQL 认证依赖", "cryptography 可导入（caching_sha2_password 必需）")

    # 账号是否是最小权限的专用账号，而不是 root
    user = env(env_map, "GW_MYSQL_USER", "root")
    if user in ("root", "admin", "sa"):
        record(
            LEVEL_WARN,
            "MySQL 账号",
            f"当前用的是 {user} —— 该账号能读写整台实例的任何库。"
            "建议建专用账号：python tools/mysql_app_user.py --write-env .env",
        )
    else:
        record(LEVEL_OK, "MySQL 账号", f"使用专用账号 {user}（非 root）")


def check_mysql_connect(env_map: dict[str, str], try_connect: bool) -> None:
    """可选：真连一次 MySQL，并核对表数量。

    默认不连（避免在没有 MySQL 的机器上制造噪音）；`--try-mysql` 时连接。
    表数量按 `deploy/sql/01_gateway.sql` 预期：**一个库 11 张表**
    （数据面 6 张 + 管理面 5 张，同库）。
    """
    if not try_connect:
        record(LEVEL_SKIP, "MySQL 连接与表结构", "未启用（加 --try-mysql 可真实连接核对）")
        return
    if env(env_map, "GW_DB_BACKEND", "sqlite") != "mysql":
        record(
            LEVEL_SKIP,
            "MySQL 连接与表结构",
            "GW_DB_BACKEND 不是 mysql —— 当前跑 SQLite，核对 MySQL 表结构没有意义",
        )
        return

    try:
        import pymysql  # type: ignore[import-not-found]
    except ImportError:
        try:
            import aiomysql  # noqa: F401

            record(
                LEVEL_WARN,
                "MySQL 连接与表结构",
                "只装了 aiomysql（异步）。本脚本用同步方式核对，请装 pymysql 或改用 "
                "`mysql -e \"SHOW TABLES\"` 手工核对",
            )
        except ImportError:
            record(LEVEL_BLOCK, "MySQL 连接与表结构", "既没有 pymysql 也没有 aiomysql，无法核对")
        return

    expected_tables = [
        "gw_provider",
        "gw_model",
        "gw_api_key",
        "gw_request_log",
        "gw_conversation_log",
        "gw_config_version",
        "ctrl_admin_user",
        "ctrl_admin_audit",
        "ctrl_billing_daily",
        "ctrl_alert_rule",
        "ctrl_alert_event",
    ]
    database = env(env_map, "GW_MYSQL_DB", "llm_gateway")
    host = env(env_map, "GW_MYSQL_HOST", "127.0.0.1")
    port = int(env(env_map, "GW_MYSQL_PORT", "3306"))
    user = env(env_map, "GW_MYSQL_USER", "root")
    password = env(env_map, "GW_MYSQL_PASSWORD", "")

    try:
        conn = pymysql.connect(
            host=host, port=port, user=user, password=password,
            database=database, charset="utf8mb4", connect_timeout=8,
        )
    except Exception as exc:  # noqa: BLE001
        record(
            LEVEL_BLOCK,
            "网关库连接",
            f"{database}: {type(exc).__name__}: {exc}（先按 .env 的 GW_MYSQL_* 确认账号密码，"
            f"再执行 tools/mysql_setup.py 建库建表）",
        )
        return
    try:
        with conn.cursor() as cursor:
            cursor.execute("SHOW TABLES")
            tables = {row[0] for row in cursor.fetchall()}

        missing = [name for name in expected_tables if name not in tables]
        if missing:
            record(
                LEVEL_BLOCK,
                "网关库表结构",
                f"已有 {len(tables)} 张，缺：{', '.join(missing)}"
                f"（请执行 deploy/sql/01_gateway.sql，或直接跑 tools/mysql_setup.py）",
            )
        elif len(tables) != len(expected_tables):
            extra_tables = sorted(tables - set(expected_tables))
            record(
                LEVEL_WARN,
                "网关库表结构",
                f"11 张必需表齐全，但库内另有 {len(tables) - len(expected_tables)} 张表："
                f"{', '.join(extra_tables)}",
            )
        else:
            record(LEVEL_OK, "网关库表结构", f"{len(tables)} 张表齐全（数据面 6 + 管理面 5）")

        # 列核对复用同一个连接（注意别在它之前 close）
        check_column_drift(conn, database)
    finally:
        conn.close()


def check_column_drift(conn, database: str) -> None:  # type: ignore[no-untyped-def]
    """核对**列**而不只是表名。

    `01_gateway.sql` 全是 `CREATE TABLE IF NOT EXISTS` —— 在已有表上是空操作，
    所以从旧版本升级上来时新加的列不会被补上。缺列的表现是运行期某个接口突然 500
    （`Unknown column 'x' in 'field list'`），而且只在用到那一列的路径上炸。
    本项目真的这样踩过一次（`gw_api_key.remark` 一缺，三个管理接口全 500）。

    这里只读 information_schema，不修改任何东西。
    """
    from gateway.db import GATEWAY_SCHEMA, expected_columns

    expected = expected_columns(GATEWAY_SCHEMA.mysql.read_text(encoding="utf-8"))
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = %s",
                (database,),
            )
            actual: dict[str, set[str]] = {}
            for table, column in cursor.fetchall():
                actual.setdefault(table, set()).add(column)
    except Exception as exc:  # noqa: BLE001
        record(LEVEL_WARN, "库表列核对", f"查询 information_schema 失败：{type(exc).__name__}: {exc}")
        return

    missing: dict[str, list[str]] = {}
    extra: dict[str, list[str]] = {}
    for table, columns in expected.items():
        if table not in actual:
            continue
        gone = [c for c in columns if c not in actual[table]]
        more = sorted(actual[table] - set(columns))
        if gone:
            missing[table] = gone
        if more:
            extra[table] = more

    if missing:
        detail = "；".join(f"{t} 缺 {', '.join(c)}" for t, c in sorted(missing.items()))
        record(
            LEVEL_BLOCK,
            "库表列核对",
            f"{detail} —— 建表脚本是 IF NOT EXISTS，不会给已有表补列；"
            "缺列会让相关接口报 500。跑 python tools/mysql_schema_diff.py --print-alter 看修复语句",
        )
    else:
        record(LEVEL_OK, "库表列核对", "所有表的列与建表脚本一致")
    if extra:
        detail = "；".join(f"{t} 多 {', '.join(c)}" for t, c in sorted(extra.items()))
        record(LEVEL_WARN, "历史遗留列", f"{detail}（不影响运行，确认无用后可用 mysql_schema_diff.py --allow-drop 清掉）")


def check_tokens(env_map: dict[str, str]) -> None:
    """管理面签名密钥。

    单服务形态下不再有「服务间令牌」与「两侧一致」这两项 —— 没有第二个进程要连过来，
    少了整整一类最容易犯的配置错误（令牌不一致 → 配置下发失败）。
    剩下的关键项是管理员 token 的 HMAC 密钥：留空则每次重启随机生成，
    单实例可用（重启后旧 token 失效，等于强制重新登录），多实例必须显式配同一个值。
    """
    admin_secret = env(env_map, "GW_ADMIN_TOKEN_SECRET")
    placeholders = {"change-me-admin-secret", "change-me-internal-token", "changeme", "test", "123456"}

    if not admin_secret:
        record(
            LEVEL_WARN,
            "管理面签名密钥",
            "GW_ADMIN_TOKEN_SECRET 为空 —— 每次重启随机生成（单实例可接受，多实例会互相不认）",
        )
    elif admin_secret in placeholders or len(admin_secret) < 16:
        record(
            LEVEL_BLOCK,
            "管理面签名密钥",
            "仍是示例值或过短（<16 位）。生成：python -c \"import secrets; print(secrets.token_urlsafe(32))\"",
        )
    else:
        record(LEVEL_OK, "管理面签名密钥", f"已设置，长度 {len(admin_secret)}")


def check_cidrs(env_map: dict[str, str]) -> None:
    admin = env(env_map, "GW_ADMIN_ALLOW_CIDRS")
    if admin:
        record(LEVEL_OK, "管理面来源白名单", admin)
    else:
        record(
            LEVEL_BLOCK,
            "管理面来源白名单",
            "GW_ADMIN_ALLOW_CIDRS 为空 = 不限制来源，登录接口对可达网络全开放。"
            "请填运维网段，如 10.0.0.0/24",
        )


def check_ports(env_map: dict[str, str]) -> None:
    admin_port = env(env_map, "GW_ADMIN_PORT", "0")
    if admin_port in ("", "0"):
        record(
            LEVEL_WARN,
            "管理面端口分离",
            "GW_ADMIN_PORT=0，管理面与业务面共用端口 —— 管理面是否对外完全取决于"
            "反代/防火墙规则。建议设成 8101（默认只绑回环），让管理面在网络层不可达。"
            "验证：python tools/verify_admin_port.py",
        )
        return
    admin_host = env(env_map, "GW_ADMIN_HOST", "127.0.0.1")
    record(LEVEL_OK, "管理面端口分离", f"GW_ADMIN_PORT={admin_port}（绑定 {admin_host}）")
    if admin_host in ("0.0.0.0", "::"):
        record(
            LEVEL_WARN,
            "管理面绑定地址",
            f"GW_ADMIN_HOST={admin_host} —— 管理面对所有网卡开放，"
            "请确认这就是你要的（默认 127.0.0.1 只绑回环）",
        )


def check_browser_exposure() -> None:
    """浏览器可达性说明。

    网关的 CORS 是**刻意全开**的（`allow_origins=["*"]` + `allow_credentials=False`）：
    管理员凭证是 Authorization 头里的 bearer token，不是 cookie，所以不存在
    「浏览器自动带凭证」的 CSRF 面；全开只是为了联调不被预检卡住。

    但这意味着**只要管理面网络可达，任意网页都能去试登录**。所以真正的边界是
    `GW_ADMIN_ALLOW_CIDRS` + 端口分离 + 前面的 Nginx，不是 CORS。
    这里不判阻塞，只提醒别把 CORS 当成防线。
    """
    record(
        LEVEL_WARN,
        "管理面浏览器暴露面",
        "网关 CORS 全开（bearer token 鉴权，无 cookie，不是 CSRF 面）。真正的边界是 "
        "GW_ADMIN_ALLOW_CIDRS + GW_ADMIN_PORT + 反代；生产别把管理面直接挂公网",
    )


def check_redis(env_map: dict[str, str]) -> None:
    enabled = env(env_map, "GW_REDIS_ENABLED", "true").lower() not in ("0", "false", "no")
    if not enabled:
        record(LEVEL_WARN, "Redis 限流", "GW_REDIS_ENABLED=false，限流降级为进程内存（多实例会放大配额）")
        return

    url = env(env_map, "GW_REDIS_URL", "redis://127.0.0.1:6379/0")
    try:
        from gateway.ratelimit.redis_client import RedisClient
    except Exception as exc:  # noqa: BLE001
        record(LEVEL_WARN, "Redis 限流", f"无法导入自研客户端：{exc}")
        return

    import asyncio

    async def probe() -> tuple[bool, str, str]:
        client = RedisClient(url, timeout=3.0)
        try:
            if not await client.ping():
                return False, "PING 未返回 PONG", ""
            # 与限流实现一致地检查持久化：appendonly 或 save 至少开一个
            appendonly = await client.execute("CONFIG", "GET", "appendonly")
            save = await client.execute("CONFIG", "GET", "save")
            aof = _config_value(appendonly)
            rdb = _config_value(save)
            return True, "", f"appendonly={aof or '?'} save={rdb or '?'}"
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}", ""
        finally:
            await client.close()

    reachable, error, persistence = asyncio.run(probe())
    if not reachable:
        record(LEVEL_BLOCK, "Redis 限流", f"不可达：{error}（限流会降级，不会中断业务）")
        return
    record(LEVEL_OK, "Redis 限流", f"可达 · {persistence}")

    # 持久化：AOF 或 RDB 至少开一个，否则重启后计数与月度配额归零
    aof_on = "appendonly=yes" in persistence
    rdb_on = False
    if "save=" in persistence:
        raw_save = persistence.split("save=", 1)[1].strip()
        rdb_on = bool(raw_save)
    if not aof_on and not rdb_on:
        record(
            LEVEL_WARN,
            "Redis 持久化",
            "AOF 与 RDB 都没开：重启后限流窗口与月度配额计数归零。建议 appendonly yes",
        )
    elif not aof_on:
        record(LEVEL_WARN, "Redis 持久化", "只开了 RDB（快照）：崩溃时可能丢最后一段计数，建议同时开 AOF")
    else:
        record(LEVEL_OK, "Redis 持久化", "AOF 已开启")


def _config_value(reply: object) -> str:
    """CONFIG GET 返回 [key, value]，兼容 bytes/str。"""
    if isinstance(reply, list) and len(reply) >= 2:
        value = reply[1]
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
    return ""


def check_frontend_build() -> None:
    dist = ROOT / "web" / "dist" / "index.html"
    node_modules = ROOT / "web" / "node_modules"
    if dist.exists():
        record(LEVEL_OK, "控制台构建产物", f"存在：{dist.relative_to(ROOT)}")
    elif node_modules.exists():
        record(LEVEL_WARN, "控制台构建产物", "web/dist 不存在，请执行 cd web && node_modules/.bin/vite build")
    else:
        record(LEVEL_SKIP, "控制台构建产物", "web/node_modules 不存在，跳过（后端部署不需要控制台）")


def check_data_dirs() -> None:
    var_dir = ROOT / "var"
    if not var_dir.exists():
        record(LEVEL_WARN, "运行目录", "var/ 不存在（SQLite 与日志默认写这里），服务启动时会自动创建")
    else:
        record(LEVEL_OK, "运行目录", str(var_dir.relative_to(ROOT)))


def check_retention(env_map: dict[str, str]) -> None:
    """数据保留策略。

    这一项容易被当成"运维细节"，但它是**单机部署最常见的自毁方式**：
    `gw_request_log` 每请求一行，磁盘写满之后的表现是
    「审计写不进去 + 业务被拖慢」，而不是一句「磁盘满了」那么直观。
    """
    days = env(env_map, "GW_LOG_RETENTION_DAYS", "30")
    conv_days = env(env_map, "GW_CONVERSATION_RETENTION_DAYS", "7")
    try:
        log_days = int(days)
        conversation_days = int(conv_days)
    except ValueError:
        record(LEVEL_WARN, "数据保留策略", f"GW_LOG_RETENTION_DAYS={days!r} 不是整数，会退回默认值")
        return

    if log_days == 0:
        record(
            LEVEL_BLOCK,
            "数据保留策略",
            "GW_LOG_RETENTION_DAYS=0 = 请求日志永久保留。单机上磁盘迟早写满，"
            "写满时的表现是「审计写不进去 + 业务变慢」。请设成具体天数（默认 30）",
        )
    else:
        record(LEVEL_OK, "数据保留策略", f"请求日志 {log_days} 天")
    if conversation_days == 0:
        record(
            LEVEL_WARN,
            "对话采样保留",
            "GW_CONVERSATION_RETENTION_DAYS=0 = 采样内容永久保留。它属于敏感数据，"
            "建议给一个明确期限（默认 7 天）",
        )


def check_supervision() -> None:
    """进程守护提醒。

    跑 `scripts/start-all.*` 或直接敲 uvicorn 都只是「前台跑着」：
    窗口一关就没了，进程崩了也没人拉起来。真要在机器上长期跑，需要服务宿主。
    这里只能提示（脚本没法判断当前是怎么起的）。
    """
    candidates = [
        ROOT / "deploy" / "systemd" / "llm-gateway.service",
        ROOT / "deploy" / "nssm" / "install-service.cmd",
    ]
    found = [path.relative_to(ROOT) for path in candidates if path.exists()]
    record(
        LEVEL_WARN,
        "进程守护",
        "确认网关由服务宿主托管（systemd / NSSM / 任务计划），不要只靠一个 cmd 窗口。"
        + (f"样例：{', '.join(str(p) for p in found)}" if found else ""),
    )


def check_env_wiring() -> None:
    """提醒：本脚本只检查「配了什么」，不检查「服务真的用了什么」。

    这两件事的区别是真踩过的坑：工具把 .env 写好了、自检报「已使用专用账号」，
    而网关进程其实连的是 SQLite（当时没有任何代码读 .env）。
    所以这里明确指路到真正做端到端核对的脚本。
    """
    record(
        LEVEL_WARN,
        "配置是否真的生效",
        "本脚本读的是文件与进程环境，**不代表服务实际用了这些值**。"
        "要确认请跑：python tools/verify_config.py（真起一次服务读 /health 反查）",
    )


# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description="部署就绪自检（只读）")
    parser.add_argument("--env", default=".env", help="环境文件路径（默认 .env）")
    parser.add_argument("--try-mysql", action="store_true", help="尝试真实连接 MySQL 并核对表结构")
    args = parser.parse_args()

    env_files = [ROOT / args.env]
    env_map = merged_env(env_files)

    print("=" * 72)
    print("  LLM 网关 · 部署就绪自检（单服务：/v1 业务面 + /admin/v1 管理面）")
    print(f"  工作目录：{ROOT}")
    for path in env_files:
        state = "已读取" if path.exists() else "不存在（用进程环境变量与内置默认值）"
        print(f"  配置来源：{path.name} —— {state}")
    print("=" * 72)

    print("\n[环境]")
    check_python()
    check_core_deps()
    check_data_dirs()

    print("\n[数据库]")
    check_mysql_driver(env_map)
    check_mysql_connect(env_map, args.try_mysql)

    print("\n[安全]")
    check_tokens(env_map)
    check_cidrs(env_map)
    check_ports(env_map)
    check_browser_exposure()

    print("\n[限流]")
    check_redis(env_map)

    print("\n[数据与运维]")
    check_retention(env_map)
    check_supervision()
    check_env_wiring()

    print("\n[控制台]")
    check_frontend_build()

    blocks = [r for r in results if r[0] == LEVEL_BLOCK]
    warns = [r for r in results if r[0] == LEVEL_WARN]

    print("\n" + "=" * 72)
    print(f"  阻塞 {len(blocks)} 项 · 注意 {len(warns)} 项 · 通过 {sum(1 for r in results if r[0] == LEVEL_OK)} 项")
    if blocks:
        print("\n  必须先解决：")
        for _level, title, detail in blocks:
            print(f"    - {title}：{detail}")
    if warns:
        print("\n  需要人工确认：")
        for _level, title, detail in warns:
            print(f"    - {title}：{detail}")
    if not blocks:
        print("\n  自动检查全部通过。请继续人工步骤：docs/DEPLOY-CHECKLIST.md")
    print("=" * 72)
    return 1 if blocks else 0


if __name__ == "__main__":
    raise SystemExit(main())
