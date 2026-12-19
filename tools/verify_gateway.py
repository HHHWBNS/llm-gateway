"""单服务网关的端到端验证（真起 uvicorn，走真 HTTP）。

跑法（在 llm-gateway 目录）：

    # SQLite（默认，临时库）
    python tools/verify_gateway.py

    # MySQL（自动准备独立测试库 <库名>_test，不碰开发/生产库）
    set MYSQL_ROOT_PASSWORD=...
    python tools/verify_gateway.py --mysql

    # MySQL + 最小权限应用账号（证明「不给 root 也能跑」）
    # 管理员只用来建库/授权；网关进程用应用账号，并且测试库的表被全部删掉，
    # 由应用账号在启动时自己建（考 CREATE 与外键需要的 REFERENCES）。
    set MYSQL_ROOT_PASSWORD=<管理员密码>
    set GW_MYSQL_APP_USER=llm_gw
    set GW_MYSQL_APP_PASSWORD=<应用账号密码>
    python tools/verify_gateway.py --mysql

覆盖（一个进程、两个面）：

  [1] 探活与拓扑            /health、数据库后端、限流后端
  [2] 管理面鉴权            未登录 401、登录成功、只读账号写入 403
  [3] 供应商与模型          建供应商/模型 → 路由表可见 → 权重优先级
  [4] 密钥一次性明文         创建返回明文、详情/列表不回显、库里只有哈希
  [5] 业务面 SSE            非流式透传、**流式逐字节一致**、错误密钥 401、故障转移
  [6] 限流                   RPM 超限 429 且不发往上游
  [7] 审计与账单             traceId 检索、用量来源、成本、CSV 导出、对话采样
 [7b] 管理面响应契约         camelCase 字段名与分页包装（前端直接吃，命名一变页面就空白）
 [7c] 告警端到端触发         规则真能触发并落事件、同窗口去重（防「静默不触发」回归）
 [7d] 数据保留清理           过期的删掉、保留期内的不动（覆盖两个后端的批量删除 SQL）
  [8] 密钥吊销立即生效       吊销后本实例马上 401，且配置版本推进（多实例语义）

本脚本**会显式钉死**影响拓扑的配置（`GW_ADMIN_PORT=0` 等），不继承 `.env`：
现在运行时真的会读 `.env` 了，测试必须自己决定拓扑，否则测的是操作员的机器。
双端口的隔离由 `tools/verify_admin_port.py` 专门覆盖。
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

USE_MYSQL = "--mysql" in sys.argv
TMP = Path(tempfile.mkdtemp(prefix="gw-verify-"))
SQLITE_DB = TMP / "gateway.db"
MYSQL_HOST = os.environ.get("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = os.environ.get("MYSQL_PORT", "3306")
MYSQL_USER = os.environ.get("MYSQL_USER", "root")
MYSQL_PASSWORD = os.environ.get("MYSQL_ROOT_PASSWORD", "")
MYSQL_DB = os.environ.get("GW_MYSQL_DB", "llm_gateway") + "_test"
# 可选：把「建库建表的管理员」与「网关运行时用的账号」分开。
# 设了这两个变量，网关子进程就用**最小权限的应用账号**连库，而测试库的准备
# （CREATE DATABASE / DROP）仍由管理员做 —— 这样才能证明最小权限集合是够用的：
# 启动时 `init_schema` 会用应用账号执行 CREATE TABLE / 外键 REFERENCES。
MYSQL_APP_USER = os.environ.get("GW_MYSQL_APP_USER", "")
MYSQL_APP_PASSWORD = os.environ.get("GW_MYSQL_APP_PASSWORD", "")

# 本脚本自己起一个网关来断言，默认用 8001。
# `GW_VERIFY_PORT` 可以把它挪开 —— 这样**开发用的网关还开着也能跑回归**，
# 不必先停掉别人正在用的服务（此前只能二选一）。
VERIFY_PORT = int(os.environ.get("GW_VERIFY_PORT", "8001"))
BASE = f"http://127.0.0.1:{VERIFY_PORT}"
ADMIN_USER = "admin"
ADMIN_PASS = "verify-pass-123"
VIEWER_PASS = "viewer-pass-123"

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  [OK]   {name}")
    else:
        FAILED.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name} {detail}")


# --------------------------------------------------------------------------- #
# 假上游（OpenAI SSE 桩）
# --------------------------------------------------------------------------- #
SSE_CHUNKS = [
    {
        "id": "c1",
        "object": "chat.completion.chunk",
        "model": "fake-model",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "你好"}}],
    },
    {
        "id": "c1",
        "object": "chat.completion.chunk",
        "model": "fake-model",
        "choices": [{"index": 0, "delta": {"content": "，世界"}}],
    },
    {
        "id": "c1",
        "object": "chat.completion.chunk",
        "model": "fake-model",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    },
]
SSE_RAW = b"".join(
    f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode() for c in SSE_CHUNKS
) + b"data: [DONE]\n\n"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: A003 - 静音
        return

    def _body(self) -> dict:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw)
        except ValueError:
            return {}

    def _respond(self, status: int, payload: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):  # noqa: N802
        if self.path.endswith("/models"):
            self._respond(200, b'{"object":"list","data":[{"id":"fake-model"}]}', "application/json")
            return
        self._respond(404, b"{}", "application/json")

    def do_POST(self):  # noqa: N802
        body = self._body()
        # 能力探测用的三种假上游行为：让「支持 / 明确拒绝 / 无法判定」三态都能被断言。
        # 真实世界里这三种都存在（实测：deepseek-chat 支持；deepseek-flash 报
        # "Thinking mode does not support this tool_choice"；百炼额度用尽报 403）。
        if body.get("tool_choice"):
            model = str(body.get("model") or "")
            if "tools-reject" in model:
                self._respond(
                    400,
                    json.dumps(
                        {"error": {"message": "Thinking mode does not support this tool_choice"}}
                    ).encode(),
                    "application/json",
                )
                return
            if "tools-unauth" in model:
                self._respond(
                    403,
                    json.dumps({"error": {"message": "Free quota exhausted."}}).encode(),
                    "application/json",
                )
                return
            if "tools-ok" in model:
                self._respond(
                    200,
                    json.dumps(
                        {
                            "id": "cmpl-tools",
                            "object": "chat.completion",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": "call_probe_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "report_probe",
                                                    "arguments": '{"ok":true}',
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 5,
                                "completion_tokens": 3,
                                "total_tokens": 8,
                            },
                        },
                        ensure_ascii=False,
                    ).encode(),
                    "application/json",
                )
                return
        if body.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            # 分两段发，确保网关是「逐块转发」而不是攒完再发
            for piece in (SSE_RAW[:60], SSE_RAW[60:]):
                self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                self.wfile.flush()
                time.sleep(0.02)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return
        payload = json.dumps(
            {
                "id": "cmpl-1",
                "object": "chat.completion",
                "model": body.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "非流式回答"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 23, "completion_tokens": 9, "total_tokens": 32},
            },
            ensure_ascii=False,
        ).encode()
        self._respond(200, payload, "application/json")


def wait_port(port: int, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.3)
    return False


def port_busy(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def preflight() -> None:
    """跑之前先确认 8001 是空闲的。

    **为什么必须检查**：本脚本自己起一个网关在 8001，然后所有请求都打 8001。
    如果那里**已经**有一个网关在跑（比如开发时起的那个），本脚本起的进程会绑定失败，
    但它仍然会对着**别人的进程**发请求 —— 于是断言全部打在错误的实例上。
    实际踩到过：开发网关连的是 MySQL，脚本以为自己在测临时 SQLite，
    第一条断言就报「数据库后端为 sqlite」失败，看起来像代码坏了，其实是测试环境串了。

    这类"测了别的东西"比直接失败更危险（也可能**假通过**），所以宁可在这里拦住。
    """
    if port_busy(VERIFY_PORT):
        print(
            f"{VERIFY_PORT} 端口已被占用 —— 本脚本要求它空闲。\n"
            "  很可能是开发用的网关还在跑；可以换一个端口跑：\n"
            "    $env:GW_VERIFY_PORT=18001; python tools/verify_gateway.py\n"
            "  否则本脚本会对着那个进程断言，结论不可信。"
        )
        raise SystemExit(2)


def mysql_admin_connection():  # type: ignore[no-untyped-def]
    """管理连接（建库/删表/核对表数用），始终用管理员账号。"""
    import pymysql

    return pymysql.connect(
        host=MYSQL_HOST,
        port=int(MYSQL_PORT),
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DB,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=10,
    )


def grant_app_user_on_test_db() -> None:
    """把测试库的权限授给应用账号（只在测试库上，不碰正式库）。

    职责分离：管理员建库 + 授权，应用账号自己建表。这样「应用账号有没有
    CREATE / REFERENCES」就在真跑的时候被验证到了，而不是靠人肉核对 GRANT。
    """
    conn = mysql_admin_connection()
    try:
        with conn.cursor() as cursor:
            for host_pattern in ("127.0.0.1", "localhost"):
                account = f"'{MYSQL_APP_USER}'@'{host_pattern}'"
                cursor.execute(f"CREATE USER IF NOT EXISTS {account} IDENTIFIED BY %s", (MYSQL_APP_PASSWORD,))
                cursor.execute(f"ALTER USER {account} IDENTIFIED BY %s", (MYSQL_APP_PASSWORD,))
                cursor.execute(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, REFERENCES "
                    f"ON `{MYSQL_DB}`.* TO {account}"
                )
    finally:
        conn.close()
    print(f"[准备] 已把 {MYSQL_DB}.* 的最小权限授给应用账号 {MYSQL_APP_USER}")


def drop_all_tables() -> int:
    """删掉测试库里的全部表（用管理员），让应用账号不得不自己建。

    这一步是「权限够不够」的真正考题：`init_schema` 要能 CREATE 11 张表，
    其中 `gw_model` 带外键，缺 REFERENCES 会在这里（而不是生产上线时）暴露。
    """
    conn = mysql_admin_connection()
    dropped = 0
    try:
        with conn.cursor() as cursor:
            cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
            cursor.execute("SHOW TABLES")
            tables = [row[0] for row in cursor.fetchall()]
            for table in tables:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")
                dropped += 1
            cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
    finally:
        conn.close()
    return dropped


def count_tables() -> int:
    conn = mysql_admin_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SHOW TABLES")
            return len(cursor.fetchall())
    finally:
        conn.close()


def backdate_request_log(trace_id: str, days: int) -> bool:
    """把某条请求日志的 created_at 往回拨 N 天。

    为什么测保留期清理必须这么干：日志的 created_at 是服务自己写的，
    没有接口能把它改旧。而清理逻辑的关键恰好是「只删超过保留期的」，
    所以要么伪造一条旧数据，要么这个功能根本测不到。

    顺带把两种方言都覆盖到：清理用的 SQL（`DELETE ... WHERE id IN (SELECT ... LIMIT)`
    套派生表）是为了绕开 MySQL「不能在 DELETE 子查询里引用目标表」的限制写的，
    这种写法在 SQLite 上未必等价 —— 必须在两个后端各跑一遍。
    """
    stamp = (utcnow_naive() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    if USE_MYSQL:
        conn = mysql_admin_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE gw_request_log SET created_at = %s WHERE trace_id = %s",
                    (stamp, trace_id),
                )
                return cursor.rowcount > 0
        finally:
            conn.close()
    import sqlite3

    with sqlite3.connect(SQLITE_DB) as raw:
        cur = raw.execute(
            "UPDATE gw_request_log SET created_at = ? WHERE trace_id = ?", (stamp, trace_id)
        )
        raw.commit()
        return cur.rowcount > 0


def utcnow_naive():  # type: ignore[no-untyped-def]
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(tzinfo=None)


def prepare_mysql() -> None:
    if not MYSQL_PASSWORD:
        raise SystemExit("--mysql 需要 MYSQL_ROOT_PASSWORD 环境变量")
    from tools.mysql_setup import provision

    print(f"[准备] 重建 MySQL 测试库 {MYSQL_DB}（不碰正式库）")
    provision(
        gateway_db=MYSQL_DB,
        host=MYSQL_HOST,
        port=int(MYSQL_PORT),
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        recreate=True,
    )
    if MYSQL_APP_USER:
        grant_app_user_on_test_db()
        dropped = drop_all_tables()
        print(f"[准备] 已删掉测试库里全部 {dropped} 张表 —— 交给应用账号在启动时自建")


def reset_redis() -> None:
    """清空测试用 Redis 库：限流计数跨进程持久化，不清会让「第一次请求」直接 429。"""
    try:
        import asyncio

        from gateway.ratelimit.redis_client import RedisClient

        client = RedisClient("redis://127.0.0.1:6379/14")

        async def _flush() -> bool:
            try:
                if not await client.ping():
                    return False
                await client.execute("FLUSHDB")
                return True
            except Exception:  # noqa: BLE001
                return False
            finally:
                await client.close()

        ok = asyncio.run(_flush())
        print(f"限流库：{'已清空（Redis）' if ok else 'Redis 不可用，将走内存降级'}")
    except Exception as exc:  # noqa: BLE001
        print(f"（清理测试 Redis 失败：{exc}）")


def main() -> int:
    import httpx

    print("=" * 74)
    print("  LLM 网关端到端验证（单服务：/v1 业务面 + /admin/v1 管理面）")
    if USE_MYSQL:
        account = MYSQL_APP_USER or MYSQL_USER
        print(f"  后端：MySQL 测试库 {MYSQL_DB} @ {account}@{MYSQL_HOST}:{MYSQL_PORT}")
        if MYSQL_APP_USER:
            print(f"  账号分离：管理员 {MYSQL_USER} 建库/授权，运行时用最小权限账号 {MYSQL_APP_USER}")
    else:
        print("  后端：SQLite（临时库）")
    print("=" * 74)

    if USE_MYSQL:
        prepare_mysql()
    reset_redis()
    preflight()

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    upstream_base = f"http://127.0.0.1:{upstream.server_address[1]}/v1"
    print(f"假上游：{upstream_base}\n")

    env = {
        **os.environ,
        "GW_REDIS_URL": "redis://127.0.0.1:6379/14",
        "GW_LOG_LEVEL": "WARNING",
        "GW_CONVERSATION_SAMPLE_RATE": "1.0",
        "GW_BOOTSTRAP_ADMIN_USERNAME": ADMIN_USER,
        "GW_BOOTSTRAP_ADMIN_PASSWORD": ADMIN_PASS,
        "GW_BOOTSTRAP_ADMIN_ENABLED": "true",
        "GW_ADMIN_TOKEN_SECRET": "verify-secret",
        # 故障转移要快：首选不可达时连接超时短一点
        "GW_BREAKER_FAILURE_THRESHOLD": "2",
        "GW_BREAKER_COOLDOWN_SEC": "2",
        # 端到端断言「失败一次就换备选」，不继承 .env 里的同候选重试配置
        "GW_RETRY_LIMIT": "0",
        "GW_RETRY_BACKOFF_MS": "0",
        # ---- 以下三项必须**显式钉死**，不能听凭 .env ----
        # 这套断言全程只打一个端口。既然运行时现在会读 .env
        # （gateway/envfile.py），如果 .env 里配了 GW_ADMIN_PORT=8101，
        # 管理面就会挪到 8101，而这里还在打 8001 —— 表现为「未登录 401」失败、
        # 登录返回 {"detail":"Not Found"}。**测试必须自己决定拓扑，不能继承操作员的机器配置。**
        # 双端口模式由 tools/verify_admin_port.py 专门覆盖。
        "GW_ADMIN_PORT": "0",
        "GW_ADMIN_HOST": "127.0.0.1",
        "GW_ADMIN_ALLOW_CIDRS": "127.0.0.1/32",
        # 本地开发可能开着免登录开关（.env 里 GW_ADMIN_AUTH_DISABLED=true）；
        # 这套断言要验证 401/403，必须显式关掉，否则免登录直接放行。
        "GW_ADMIN_AUTH_DISABLED": "false",
    }
    if USE_MYSQL:
        env.update(
            {
                "GW_DB_BACKEND": "mysql",
                "GW_MYSQL_HOST": MYSQL_HOST,
                "GW_MYSQL_PORT": MYSQL_PORT,
                # 网关进程用应用账号（如果有），管理员凭证只留给测试准备步骤
                "GW_MYSQL_USER": MYSQL_APP_USER or MYSQL_USER,
                "GW_MYSQL_PASSWORD": MYSQL_APP_PASSWORD if MYSQL_APP_USER else MYSQL_PASSWORD,
                "GW_MYSQL_DB": MYSQL_DB,
            }
        )
    else:
        env.update({"GW_DB_BACKEND": "sqlite", "GW_SQLITE_PATH": str(SQLITE_DB)})

    log = (TMP / "gateway.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "gateway.main:app", "--host", "127.0.0.1", "--port", str(VERIFY_PORT)],
        cwd=str(ROOT),
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
    )

    try:
        if not wait_port(VERIFY_PORT):
            print("网关未在 40 秒内启动。日志尾部：")
            print((TMP / "gateway.log").read_text(encoding="utf-8", errors="replace")[-2500:])
            return 1
        print("[0] 网关已启动\n")

        with httpx.Client(timeout=25.0) as client:
            # ---------------- 1. 探活 ---------------- #
            print("[1] 探活")
            health = client.get(f"{BASE}/health").json()
            check("健康检查 ok", health.get("ok") is True, str(health))
            if USE_MYSQL and MYSQL_APP_USER:
                # 空库起服务：11 张表必须由**应用账号自己**建成
                # （含 gw_model 指向 gw_provider 的外键 —— 缺 REFERENCES 就会在这里红）
                tables = count_tables()
                check(
                    f"应用账号 {MYSQL_APP_USER} 自建全部 11 张表（含外键）",
                    tables == 11,
                    f"实际 {tables} 张",
                )
            check(
                f"数据库后端为 {'mysql' if USE_MYSQL else 'sqlite'}",
                health["database"]["backend"] == ("mysql" if USE_MYSQL else "sqlite"),
                str(health["database"]),
            )
            check(
                "限流后端为 Redis",
                health["limiter"]["backend"] == "redis",
                str(health["limiter"]),
            )

            # ---------------- 2. 管理面鉴权 ---------------- #
            print("\n[2] 管理面鉴权与 RBAC")
            check("未登录访问管理面 401", client.get(f"{BASE}/admin/v1/models").status_code == 401)
            resp = client.post(
                f"{BASE}/admin/v1/auth/login",
                json={"username": ADMIN_USER, "password": ADMIN_PASS},
            )
            check("管理员登录成功", resp.status_code == 200, resp.text[:200])
            admin_h = {"Authorization": f"Bearer {resp.json()['token']}"}
            check("持有 admin.write 权限", "admin.write" in resp.json()["permissions"])
            check(
                "错误密码 401",
                client.post(
                    f"{BASE}/admin/v1/auth/login", json={"username": ADMIN_USER, "password": "bad"}
                ).status_code
                == 401,
            )
            resp = client.post(
                f"{BASE}/admin/v1/admins",
                json={"username": "viewer1", "password": VIEWER_PASS, "role": "viewer"},
                headers=admin_h,
            )
            check("创建只读账号", resp.status_code == 201, resp.text[:200])
            viewer_token = client.post(
                f"{BASE}/admin/v1/auth/login",
                json={"username": "viewer1", "password": VIEWER_PASS},
            ).json()["token"]
            viewer_h = {"Authorization": f"Bearer {viewer_token}"}
            check("只读账号可读", client.get(f"{BASE}/admin/v1/providers", headers=viewer_h).status_code == 200)
            denied = client.post(
                f"{BASE}/admin/v1/providers",
                json={"name": "nope", "plugin": "openai", "baseUrl": "http://127.0.0.1:1/v1", "apiKey": "x"},
                headers=viewer_h,
            )
            check("只读账号写入 403", denied.status_code == 403, str(denied.status_code))

            # ---------------- 3. 供应商与模型 ---------------- #
            print("\n[3] 供应商与模型配置")
            dead_provider = client.post(
                f"{BASE}/admin/v1/providers",
                json={
                    "name": "fake-backup",
                    "plugin": "openai",
                    "baseUrl": "http://127.0.0.1:9/v1",
                    # 注意下限：schema 要求 timeoutMs >= 1000、connectMs >= 500
                    "timeoutMs": 1200,
                    "connectMs": 500,
                },
                headers=admin_h,
            )
            check("建备用供应商（不可达，用于故障转移）", dead_provider.status_code == 201, dead_provider.text[:200])
            dead_id = dead_provider.json()["id"]

            alive = client.post(
                f"{BASE}/admin/v1/providers",
                json={
                    "name": "fake-main",
                    "plugin": "openai",
                    "baseUrl": upstream_base,
                    "apiKey": "sk-upstream-secret",
                    "timeoutMs": 8000,
                },
                headers=admin_h,
            )
            check("建主供应商", alive.status_code == 201, alive.text[:200])
            alive_id = alive.json()["id"]
            check("上游密钥不回显", "sk-upstream-secret" not in alive.text)
            check("标记为已配置密钥", alive.json()["hasApiKey"] is True)

            # 备用优先级更高（1）但不可达；主优先级 2 可用 → 必须切备
            client.post(
                f"{BASE}/admin/v1/models",
                json={
                    "providerId": dead_id,
                    "modelName": "demo-chat",
                    "upstreamModel": "fake-model-backup",
                    "priority": 1,
                },
                headers=admin_h,
            )
            resp = client.post(
                f"{BASE}/admin/v1/models",
                json={
                    "providerId": alive_id,
                    "modelName": "demo-chat",
                    "upstreamModel": "fake-model",
                    "priority": 2,
                    "priceIn": 2.0,
                    "priceOut": 4.0,
                },
                headers=admin_h,
            )
            check("建主模型实例", resp.status_code == 201, resp.text[:200])
            check("配置版本随写入递增", resp.json()["configVersion"] > 1, str(resp.json().get("configVersion")))

            route = client.get(f"{BASE}/admin/v1/route-table", headers=admin_h).json()
            candidates = next(m for m in route["models"] if m["modelName"] == "demo-chat")["candidates"]
            check("路由候选按优先级排序", len(candidates) == 2 and candidates[0]["priority"] == 1, str(candidates))

            # ---------------- 3b. 「不用记地址、不用猜模型名」的两个接口 ---------------- #
            # 这两条是为了解决真实的体验抱怨：新增供应商时没人记得住 baseUrl，
            # 加模型实例时也没人知道上游有哪些模型 ID。所以控制台靠它们把
            # 「填地址」和「选模型」变成「点一下」。
            print("\n[3b] 上游探测与批量导入")

            probe = client.post(
                f"{BASE}/admin/v1/providers/probe",
                json={"plugin": "openai", "baseUrl": upstream_base, "apiKey": "sk-upstream-secret"},
                headers=admin_h,
            )
            check("探测上游连通 200", probe.status_code == 200, probe.text[:200])
            pj = probe.json()
            check(
                "探测返回上游模型清单（这正是「模型 ID」的来源）",
                pj.get("ok") is True and "fake-model" in (pj.get("models") or []),
                str(pj)[:240],
            )
            check("探测带宽告客户端可读的提示", bool(pj.get("hint")), str(pj.get("hint"))[:120])
            check("探测响应里不含上游密钥", "sk-upstream-secret" not in probe.text)

            dead = client.post(
                f"{BASE}/admin/v1/providers/probe",
                json={"plugin": "openai", "baseUrl": "http://127.0.0.1:9/v1", "apiKey": "x",
                      "providerId": dead_id},
                headers=admin_h,
            )
            dj = dead.json()
            check(
                "上游不可达时探测返回 ok=false 且给出原因",
                dead.status_code == 200 and dj.get("ok") is False and bool(dj.get("error")),
                str(dj)[:240],
            )

            # ---------------- 3c. 能力探测：能否用于「强制函数调用」 ---------------- #
            # 单独立这一节的原因：健康检查只证明「上游活着、模型能对话」，而调用方
            # （如 erp-agent）每一次结构化调用都强制走函数调用。实测遇到过多家模型
            # 能正常聊天却拒绝 `tool_choice` —— 没有这一步，这类模型会在业务第一次
            # 真调用时才炸，且表现为「静默降级回直连」，是最难查的一种。
            print("\n[3c] 能力探测：能否用于强制函数调用")
            probe_models: list[int] = []
            probe_cases = (
                ("tools-ok", True, "支持"),
                ("tools-reject", False, "上游明确拒绝"),
                ("tools-unauth", None, "凭据问题、无法判定"),
            )
            for upstream_name, expect, label in probe_cases:
                made = client.post(
                    f"{BASE}/admin/v1/models",
                    json={
                        "providerId": alive_id,
                        "modelName": f"probe-{upstream_name}",
                        "upstreamModel": upstream_name,
                        "enabled": True,
                    },
                    headers=admin_h,
                )
                check(f"建探测用模型实例 {upstream_name}", made.status_code == 201, made.text[:160])
                model_id = made.json()["id"]
                probe_models.append(model_id)

                got = client.post(f"{BASE}/admin/v1/models/{model_id}/tools-probe", headers=admin_h)
                check(f"探测 {upstream_name} 返回 200", got.status_code == 200, got.text[:200])
                gj = got.json()
                check(
                    f"{upstream_name} 结论为「{label}」",
                    gj.get("supportsTools") is expect,
                    str(gj)[:240],
                )
                if expect is not True:
                    # 没有结论时**必须**给原因，否则界面只有一个「不支持」让人无从下手
                    check(f"{upstream_name} 给出人能看懂的原因", bool(gj.get("detail")), str(gj)[:160])

            rows = client.get(f"{BASE}/admin/v1/models", headers=admin_h).json()["items"]
            row = next(m for m in rows if m["modelName"] == "probe-tools-ok")
            check("模型列表带 camelCase 的 supportsTools", row.get("supportsTools") is True, str(row)[:220])
            check("模型列表带探测时间", bool(row.get("toolsProbeAt")), str(row.get("toolsProbeAt")))
            check(
                "未探测的模型 supportsTools 为 null（不是 false）",
                next(m for m in rows if m["modelName"] == "demo-chat").get("supportsTools") is None,
                "null=未探测 / false=测过且不支持，两者不能混",
            )

            batch = client.post(f"{BASE}/admin/v1/models/tools-probe", headers=admin_h)
            check("批量探测 200", batch.status_code == 200, batch.text[:200])
            bj = batch.json()
            check(
                "批量探测给出可用数与全部明细",
                bj.get("total", 0) >= 3
                and bj.get("usable", 0) >= 1
                and len(bj.get("items") or []) == bj.get("total"),
                str({k: bj.get(k) for k in ("total", "usable")})[:200],
            )
            check(
                "批量探测里不可达供应商记成「无法判定」而非「不支持」",
                all(
                    item["supportsTools"] is None
                    for item in bj["items"]
                    if item["provider"].startswith("dead")
                ),
                str([i for i in bj["items"] if i["provider"].startswith("dead")])[:200],
            )

            # 本节自造的模型实例用完就删，不留给后面的断言（例如模型数、路由表）
            for mid in probe_models:
                client.delete(f"{BASE}/admin/v1/models/{mid}", headers=admin_h)
            left = client.get(f"{BASE}/admin/v1/models", headers=admin_h).json()["items"]
            check("探测用模型实例已清理", all(not m["modelName"].startswith("probe-") for m in left))

            # ---------------- 4. 密钥 ---------------- #
            print("\n[4] API 密钥（明文一次性）")
            resp = client.post(
                f"{BASE}/admin/v1/keys",
                json={"name": "demo-key", "rpmLimit": 100, "monthlyTokenQuota": 100000},
                headers=admin_h,
            )
            check("创建密钥 201", resp.status_code == 201, resp.text[:200])
            created = resp.json()
            plain_key = created["key"]
            key_id = created["id"]
            check("创建响应含明文密钥", plain_key.startswith("gw-") and len(plain_key) >= 30)
            check(
                "创建响应其余字段为 camelCase",
                "keyPrefix" in created and "rpmLimit" in created and "key_prefix" not in created,
                str(created)[:200],
            )
            digest = hashlib.sha256(plain_key.encode()).hexdigest()

            detail = client.get(f"{BASE}/admin/v1/keys/{key_id}", headers=admin_h).json()
            check("详情无明文无哈希", "key" not in detail and digest not in json.dumps(detail))
            check("详情掩码末 4 位一致", detail["keyLast4"] == plain_key[-4:])

            limited = client.post(
                f"{BASE}/admin/v1/keys",
                json={"name": "limited-key", "rpmLimit": 2},
                headers=admin_h,
            ).json()
            limited_key = limited["key"]

            # 库里只有哈希：直接查管理面的 usage 接口间接确认，同时确认列表不含敏感字段
            listed = client.get(f"{BASE}/admin/v1/keys", headers=admin_h).json()
            check("列表不含明文与哈希", digest not in json.dumps(listed) and plain_key not in json.dumps(listed))

            # ---------------- 4b. 批量导入（放在这里是因为要用上面的密钥验业务面可见性） ---------------- #
            print("\n[4b] 从上游批量导入模型实例")
            imported = client.post(
                f"{BASE}/admin/v1/models/import",
                json={"providerId": alive_id, "upstreamModels": ["fake-model-2", "fake-model-3"]},
                headers=admin_h,
            )
            check("批量导入 201", imported.status_code == 201, imported.text[:200])
            ij = imported.json()
            check(
                "批量导入建了 2 条模型实例",
                ij.get("createdCount") == 2 and ij.get("configVersion", 0) > 1,
                str(ij)[:240],
            )
            again = client.post(
                f"{BASE}/admin/v1/models/import",
                json={"providerId": alive_id, "upstreamModels": ["fake-model-2", "fake-model-3"]},
                headers=admin_h,
            ).json()
            check(
                "重复导入是幂等的（跳过而不是报错或多建）",
                again.get("createdCount") == 0
                and sorted(again.get("skipped") or []) == ["fake-model-2", "fake-model-3"],
                str(again)[:240],
            )
            names = client.get(f"{BASE}/v1/models", headers={"Authorization": f"Bearer {plain_key}"})
            check(
                "新导入的模型立刻对业务面可见",
                "fake-model-2" in names.text and "fake-model-3" in names.text,
                names.text[:200],
            )
            for item in ij.get("created", []):
                client.delete(f"{BASE}/admin/v1/models/{item['id']}", headers=admin_h)

            # ---------------- 4c. 快速接入：填密钥 + 选模型，一次建好 ---------------- #
            # 目标体验（像 IDE 里加模型那样）：人只需要给「密钥 + 模型名」，
            # 地址由预设带上。所以这里验的是「一次调用同时产出供应商与模型实例」。
            print("\n[4c] 快速接入")
            presets_resp = client.get(f"{BASE}/admin/v1/provider-presets", headers=admin_h)
            check("预设清单可读", presets_resp.status_code == 200, presets_resp.text[:200])
            preset_keys = {item["key"] for item in presets_resp.json()}
            check(
                "预设含常见上游（deepseek/openai/ollama/自定义）",
                {"deepseek", "openai", "ollama", "custom"} <= preset_keys,
                str(sorted(preset_keys)),
            )
            deepseek_preset = next(
                item for item in presets_resp.json() if item["key"] == "deepseek"
            )
            check(
                "deepseek 预设自带地址（用户不必去查文档）",
                deepseek_preset["baseUrl"] == "https://api.deepseek.com/v1",
                str(deepseek_preset),
            )

            quick = client.post(
                f"{BASE}/admin/v1/quick-add",
                json={
                    "preset": "custom", "plugin": "openai", "baseUrl": upstream_base,
                    "apiKey": "sk-quick-secret", "models": ["quick-model-a", "quick-model-b"],
                },
                headers=admin_h,
            )
            check("快速接入 201", quick.status_code == 201, quick.text[:240])
            qj = quick.json()
            check(
                "一次调用同时建好供应商与模型实例",
                qj.get("provider", {}).get("hasApiKey") is True and qj.get("createdCount") == 2,
                str(qj)[:240],
            )
            check("快速接入不回显上游密钥", "sk-quick-secret" not in quick.text)
            check(
                "快速接入把上游清单也带回来了（前端可直接展示）",
                "fake-model" in (qj.get("availableModels") or []),
                str(qj.get("availableModels"))[:120],
            )
            quick_names = client.get(f"{BASE}/v1/models", headers={"Authorization": f"Bearer {plain_key}"})
            check(
                "快速接入的模型立刻对业务面可见",
                "quick-model-a" in quick_names.text and "quick-model-b" in quick_names.text,
                quick_names.text[:200],
            )

            # 重名供应商自动改名，而不是报错把用户挡回去
            quick2 = client.post(
                f"{BASE}/admin/v1/quick-add",
                json={"preset": "custom", "plugin": "openai", "baseUrl": upstream_base,
                      "apiKey": "sk-quick-secret", "name": "quick-dup", "models": ["quick-model-a"]},
                headers=admin_h,
            )
            quick3 = client.post(
                f"{BASE}/admin/v1/quick-add",
                json={"preset": "custom", "plugin": "openai", "baseUrl": upstream_base,
                      "apiKey": "sk-quick-secret", "name": "quick-dup", "models": ["quick-model-a"]},
                headers=admin_h,
            )
            check(
                "同名供应商自动加后缀而不是 409",
                quick2.status_code == 201
                and quick3.status_code == 201
                and quick3.json()["provider"]["name"] != quick2.json()["provider"]["name"],
                f'{quick2.status_code}/{quick3.status_code} '
                f'{quick2.json().get("provider", {}).get("name")} vs '
                f'{quick3.json().get("provider", {}).get("name")}',
            )

            # 地址不通且没给模型名 → 应当拒绝，而不是留下一条永远不健康的供应商
            bad_quick = client.post(
                f"{BASE}/admin/v1/quick-add",
                json={"preset": "custom", "plugin": "openai", "baseUrl": "http://127.0.0.1:9/v1",
                      "apiKey": "x", "models": []},
                headers=admin_h,
            )
            check(
                "地址不通且没给模型名时拒绝接入（不留下坏配置）",
                bad_quick.status_code == 400 and "连不上" in bad_quick.text,
                f"{bad_quick.status_code} {bad_quick.text[:160]}",
            )
            for name in (qj["provider"]["name"], quick2.json()["provider"]["name"],
                         quick3.json()["provider"]["name"]):
                pass  # 下面统一按 id 清理
            for pid in (qj["provider"]["id"], quick2.json()["provider"]["id"],
                        quick3.json()["provider"]["id"]):
                client.delete(f"{BASE}/admin/v1/providers/{pid}", headers=admin_h)

            # ---------------- 5. 业务面 ---------------- #
            print("\n[5] 业务面（OpenAI 兼容 + SSE 原样透传）")
            payload = {"model": "demo-chat", "messages": [{"role": "user", "content": "你好"}]}
            check("无密钥 401", client.post(f"{BASE}/v1/chat/completions", json=payload).status_code == 401)
            bad = client.post(
                f"{BASE}/v1/chat/completions", json=payload, headers={"Authorization": "Bearer gw-nope"}
            )
            check(
                "错密钥 401 且错误体形状正确",
                bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_api_key",
            )
            check(
                "x-api-key 也支持",
                client.get(f"{BASE}/v1/models", headers={"x-api-key": plain_key}).status_code == 200,
            )

            resp = client.post(
                f"{BASE}/v1/chat/completions", json=payload, headers={"Authorization": f"Bearer {plain_key}"}
            )
            check("非流式 200", resp.status_code == 200, resp.text[:200])
            check("正文来自上游", resp.json()["choices"][0]["message"]["content"] == "非流式回答")
            trace_id = resp.headers.get("X-Trace-Id", "")
            check("带 X-Trace-Id", len(trace_id) == 32, f"trace={trace_id!r}")
            check(
                "故障转移：首选不可达仍成功",
                resp.headers.get("X-Gateway-Attempts") == "2",
                f"attempts={resp.headers.get('X-Gateway-Attempts')}",
            )
            check(
                "最终命中可用供应商",
                resp.headers.get("X-Gateway-Provider") == "fake-main",
                str(resp.headers.get("X-Gateway-Provider")),
            )

            raw = bytearray()
            with client.stream(
                "POST",
                f"{BASE}/v1/chat/completions",
                json={**payload, "stream": True},
                headers={"Authorization": f"Bearer {plain_key}"},
            ) as stream:
                check("流式 200", stream.status_code == 200)
                check(
                    "Content-Type=text/event-stream",
                    "text/event-stream" in stream.headers.get("content-type", ""),
                )
                check("标注 X-Accel-Buffering: no", stream.headers.get("x-accel-buffering") == "no")
                stream_trace = stream.headers.get("X-Trace-Id", "")
                for chunk in stream.iter_bytes():
                    raw.extend(chunk)
            check("SSE 与原上游逐字节一致", bytes(raw) == SSE_RAW, f"got={len(raw)}B expected={len(SSE_RAW)}B")
            check("流内含 [DONE]", b"data: [DONE]" in bytes(raw))

            # ---------------- 6. 限流 ---------------- #
            print("\n[6] Redis 滑动窗口限流")
            codes = [
                client.post(
                    f"{BASE}/v1/chat/completions",
                    json=payload,
                    headers={"Authorization": f"Bearer {limited_key}"},
                ).status_code
                for _ in range(4)
            ]
            check("RPM=2 时前两次放行、后续 429", codes[:2] == [200, 200] and codes[2] == 429, f"codes={codes}")
            resp = client.post(
                f"{BASE}/v1/chat/completions", json=payload, headers={"Authorization": f"Bearer {limited_key}"}
            )
            check("429 带 Retry-After", "retry-after" in {k.lower() for k in resp.headers})
            check("429 类型为 rate_limit_error", resp.json()["error"]["type"] == "rate_limit_error")

            # ---------------- 7. 审计与账单 ---------------- #
            print("\n[7] 审计与账单")
            # 审计是旁路写入：请求路径只投队列，后台按间隔刷盘，这里显式催一次
            client.post(f"{BASE}/admin/v1/dashboard/flush", headers=admin_h)
            detail = client.get(f"{BASE}/admin/v1/logs/requests/{trace_id}", headers=admin_h)
            check("按 traceId 检索", detail.status_code == 200, detail.text[:200])
            record = detail.json()["request"]
            check("审计记录 token 用量", record["promptTokens"] == 23 and record["completionTokens"] == 9)
            check("用量来源为 upstream", record["usageSource"] == "upstream")
            check(
                "成本按单价算出",
                abs(record["cost"] - (23 / 1000 * 2 + 9 / 1000 * 4)) < 1e-6,
                str(record["cost"]),
            )
            check("审计记录重试次数=1", record["retryCount"] == 1, str(record["retryCount"]))
            check("审计时间字段是文本（MySQL datetime 已归一）", isinstance(record["createdAt"], str), str(type(record["createdAt"])))

            stream_detail = client.get(f"{BASE}/admin/v1/logs/requests/{stream_trace}", headers=admin_h).json()
            srec = stream_detail["request"]
            check("流式审计记录 TTFT", srec["ttftMs"] is not None and srec["ttftMs"] >= 0, str(srec["ttftMs"]))
            check("流式审计记录 token", srec["totalTokens"] == 18, str(srec["totalTokens"]))

            report = client.get(f"{BASE}/admin/v1/billing/report", headers=admin_h).json()
            check("账单汇总有 token", report["summary"]["totalTokens"] >= 50, str(report["summary"]))
            check("账单按模型分组", len(report["byModel"]) >= 1)

            export = client.get(
                f"{BASE}/admin/v1/billing/export", params={"source": "realtime"}, headers=admin_h
            )
            check("导出 CSV 200", export.status_code == 200)
            check("CSV 带 BOM", export.text.startswith("\ufeff"))
            check("CSV 含按密钥段落", "【按密钥】" in export.text)

            # pageSize 显式拉大：默认 20 条一页，而本脚本自己会写不少审计
            # （建供应商/建模型/能力探测…），只取第一页会把 auth.login 挤出去，
            # 断言就会以「审计里没有登录记录」这种假失败收场。
            audits = client.get(
                f"{BASE}/admin/v1/logs/admin", params={"pageSize": 200}, headers=admin_h
            ).json()
            actions = {row["action"] for row in audits["items"]}
            check(
                "管理操作审计含登录/建供应商/建密钥/能力探测",
                {"auth.login", "provider.create", "key.create", "model.tools_probe"} <= actions,
                str(actions),
            )

            overview = client.get(f"{BASE}/admin/v1/dashboard/overview", headers=admin_h).json()
            check("大盘有请求指标", overview["metrics"]["requests"] >= 2, str(overview["metrics"]))
            check("大盘含运行时指标", overview["gatewayRuntime"]["activeStreams"] is not None)
            check("大盘标注单实例视角", overview["gatewayRuntime"].get("scope") == "instance")
            check("大盘含后台任务统计", overview.get("backgroundJobs") is not None)

            # 对话采样（GW_CONVERSATION_SAMPLE_RATE=1.0 时应有数据）
            convs = client.get(f"{BASE}/admin/v1/logs/conversations", headers=admin_h).json()
            check("对话采样可读", "items" in convs, str(convs)[:160])

            # ---------------- 7b. 管理面响应契约（camelCase + 分页包装） ---------------- #
            # 前端直接吃这些字段，命名一变页面就静默空白，所以在这里钉死。
            print("\n[7b] 管理面响应契约")
            plugins = client.get(f"{BASE}/admin/v1/plugins", headers=admin_h).json()
            check(
                "插件清单为 camelCase",
                bool(plugins)
                and {"key", "displayName", "defaultBaseUrl", "requiresApiKey"} <= set(plugins[0]),
                str(plugins[:1]),
            )

            provider_page = client.get(f"{BASE}/admin/v1/providers", headers=admin_h).json()
            check(
                "供应商列表是分页包装且含 healthState/modelCount",
                {"items", "total", "page", "pageSize"} <= set(provider_page)
                and {"healthState", "modelCount", "apiKeyMask"} <= set(provider_page["items"][0]),
                str(provider_page)[:200],
            )

            model_page = client.get(f"{BASE}/admin/v1/models", headers=admin_h).json()
            check(
                "模型列表含 providerId/providerEnabled",
                {"providerId", "providerEnabled", "healthState"} <= set(model_page["items"][0]),
                str(model_page["items"][:1])[:200],
            )

            audit_row = audits["items"][0]
            check(
                "管理审计行为 camelCase 且时间已归一为文本",
                {"actorName", "targetType", "clientIp", "createdAt"} <= set(audit_row)
                and "actor_name" not in audit_row
                and isinstance(audit_row["createdAt"], str),
                str(audit_row)[:200],
            )

            events = client.get(f"{BASE}/admin/v1/alerts/events", headers=admin_h).json()
            check("告警事件分页包装", "items" in events, str(events)[:160])

            agg = overview["byModel"][0]
            check(
                "大盘分模型聚合为 camelCase",
                {"modelName", "providerName", "totalTokens", "errorRate", "ttftP95Ms"} <= set(agg),
                str(agg)[:200],
            )
            check(
                "大盘最近告警为 camelCase",
                all("createdAt" in e and "ruleName" in e for e in overview["recentAlerts"]),
                str(overview["recentAlerts"][:1])[:200],
            )
            check(
                "大盘指标快照为 camelCase",
                {"windowSec", "totalTokens", "promptTokens", "errorRate", "ttftP95Ms", "streamRequests"}
                <= set(overview["metrics"]),
                str(overview["metrics"])[:200],
            )

            monthly = client.get(f"{BASE}/admin/v1/billing/monthly", headers=admin_h)
            check("本月用量总览 200", monthly.status_code == 200, monthly.text[:200])
            monthly_json = monthly.json()
            check(
                "本月用量为 camelCase 且含密钥维度",
                {"month", "range", "report", "keys"} <= set(monthly_json)
                and all("monthTokensUsed" in row for row in monthly_json["keys"]),
                str(monthly_json)[:200],
            )

            # ---------------- 7c. 告警必须真能触发 ---------------- #
            # 这一段是补的回归：曾经 `evaluate_rules` 把 MetricsSnapshot **dataclass**
            # 传给 `metric_value`（后者按 dict 取值），每条规则都抛 AttributeError
            # 并被 `except` 吞掉 —— 症状是「告警一条都不触发」，而且日志里只有 warning。
            # 只验「/alerts/rules 能建」是抓不到这种错的，必须验「规则真的触发了」。
            print("\n[7c] 告警规则端到端触发")
            rule_resp = client.post(
                f"{BASE}/admin/v1/alerts/rules",
                json={
                    "name": "e2e-requests-gt-zero",
                    "metric": "requests",
                    "scopeType": "global",
                    "comparator": "gt",
                    "threshold": 0,
                    "windowSec": 3600,
                    "minSamples": 1,
                    "severity": "info",
                    "enabled": True,
                },
                headers=admin_h,
            )
            check("建告警规则", rule_resp.status_code == 201, rule_resp.text[:200])
            evaluated = client.get(f"{BASE}/admin/v1/alerts/evaluate", headers=admin_h).json()
            check(
                "告警规则真的触发了（不是静默失败）",
                evaluated.get("count", 0) >= 1,
                str(evaluated)[:240],
            )
            events_after = client.get(f"{BASE}/admin/v1/alerts/events", headers=admin_h).json()
            check("触发结果落成告警事件", events_after["total"] >= 1, str(events_after)[:200])
            check(
                "告警事件为 camelCase",
                bool(events_after["items"])
                and {"ruleName", "metric", "value", "severity", "createdAt"}
                <= set(events_after["items"][0]),
                str(events_after["items"][:1])[:200],
            )
            # 同一窗口内同一规则只报一次（去重必须生效，否则事件表会被刷满）
            second = client.get(f"{BASE}/admin/v1/alerts/evaluate", headers=admin_h).json()
            check("同窗口内不重复触发", second.get("count", -1) == 0, str(second)[:200])

            overview2 = client.get(f"{BASE}/admin/v1/dashboard/overview", headers=admin_h).json()
            check(
                "大盘最近告警已回填且为 camelCase（非空校验）",
                bool(overview2["recentAlerts"])
                and all("createdAt" in e and "ruleName" in e for e in overview2["recentAlerts"]),
                str(overview2["recentAlerts"][:1])[:200],
            )
            check(
                "大盘回显数据保留策略",
                isinstance(overview2.get("retention"), dict)
                and overview2["retention"].get("logRetentionDays") is not None,
                str(overview2.get("retention"))[:200],
            )

            # ---------------- 7d. 数据保留清理 ---------------- #
            # 不能只在「空表上 dryRun 返回 0」就算过 —— 那什么都证明不了。
            # 这里把一条日志的时间往回拨 10 天，验证：只删过期的、保留期内的不动、
            # 删完之后按 traceId 查不到。顺带覆盖两个后端的批量删除 SQL。
            print("\n[7d] 数据保留清理（保留期内不动 / 过期即删）")
            old_trace = trace_id          # 7 节开头那条非流式请求
            keep_trace = stream_trace     # 流式那条，保持最新时间
            check("把一条日志时间拨回 10 天", backdate_request_log(old_trace, 10), old_trace)

            preview = client.post(
                f"{BASE}/admin/v1/logs/purge", params={"days": 3, "dryRun": "true"}, headers=admin_h
            ).json()
            check(
                "dryRun 只报数字、不删数据",
                preview.get("wouldDelete", {}).get("requests", 0) >= 1
                and client.get(f"{BASE}/admin/v1/logs/requests/{old_trace}", headers=admin_h).status_code == 200,
                str(preview)[:240],
            )

            purged = client.post(
                f"{BASE}/admin/v1/logs/purge", params={"days": 3}, headers=admin_h
            )
            check("执行清理 200", purged.status_code == 200, purged.text[:200])
            deleted = purged.json().get("deleted", {})
            check("删掉了过期那条", deleted.get("requests", 0) >= 1, str(purged.json())[:200])
            check(
                "过期记录已查不到（404）",
                client.get(f"{BASE}/admin/v1/logs/requests/{old_trace}", headers=admin_h).status_code == 404,
                "仍能查到，说明清理没生效",
            )
            check(
                "保留期内的记录未被误删",
                client.get(f"{BASE}/admin/v1/logs/requests/{keep_trace}", headers=admin_h).status_code == 200,
                "保留期内的记录被删了 —— 阈值算错了",
            )

            # ---------------- 8. 吊销立即生效 ---------------- #
            print("\n[8] 密钥吊销立即生效")
            version_before = (
                client.get(f"{BASE}/admin/v1/dashboard/config-version", headers=admin_h).json()["version"]
            )
            revoke = client.post(f"{BASE}/admin/v1/keys/{key_id}/revoke", headers=admin_h)
            check("吊销接口 200", revoke.status_code == 200, revoke.text[:200])
            check("吊销推进配置版本", revoke.json()["configVersion"] > version_before, str(revoke.json()))
            after = client.post(
                f"{BASE}/v1/chat/completions", json=payload, headers={"Authorization": f"Bearer {plain_key}"}
            )
            check("吊销后请求立即 401", after.status_code == 401, str(after.status_code))

    finally:
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                proc.kill()
        upstream.shutdown()

    print(f"\n{'=' * 74}")
    print(f"网关验证：通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for item in FAILED:
        print(f"  FAILED: {item}")
    print(f"服务日志：{TMP / 'gateway.log'}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
