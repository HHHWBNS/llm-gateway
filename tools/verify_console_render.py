"""用**真浏览器**（Edge/Chrome 无头）渲染管理控制台的每个页面，并截图 + 收集报错。

跑法（在 llm-gateway 目录）：

    python tools/verify_console_render.py
    python tools/verify_console_render.py --out .\\var\\shots

**默认跑在隔离的临时 SQLite 库上**（端口 18011/18111/15175），
不碰 `.env` 指向的真实数据库、也不动真实管理员 —— 这样任何人在任何环境都能随手跑。
（早期版本默认连真实库，并且每次验证都会「删掉管理员→建测试号→跑完再删」，
一旦有人真的在用就等于每次验证抹掉一次账号；已改。）

**为什么需要它**：控制台是这个项目**唯一**没有自动化验证的部分。
接口全绿、类型检查通过、`vite build` 成功，都不代表「页面真的渲染出来了」——
Vue 模板里写错一个字段名、Element Plus 组件少了必要的 prop、
路由 hash 没生效，全都会表现为「接口 200 但页面空白」。
所以这里做的是**从浏览器侧取证**：

  1. 起真网关（干净环境，只靠 .env）+ 真 Vite dev server
  2. 用 Edge 无头模式打开页面，经 CDP 注入登录 token
  3. 逐个访问 6 个视图，每个都：
     - 截图（人可以直接看）
     - 断言页面上出现了该视图的**特征文本**
     - 收集 `Runtime.consoleAPICalled` / `Log.entryAdded` 里的 error
     - 收集 `Network.responseReceived` 里状态 >= 400 的响应
  4. 最后汇总：有任何控制台报错或失败请求都算失败

它不能替代「人用眼睛看」——布局错位、配色难看这类问题脚本判断不了。
但「页面是不是空的」「有没有 JS 报错」「接口是不是 500」这三件事它能钉死，
而且能给出截图供人确认。

前置：本机装有 Edge 或 Chrome（脚本会自动找）。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from tools.cdp import CdpClient, discover_page_target  # noqa: E402

BIZ_PORT = 18011
ADM_PORT = 18111
CONSOLE_PORT = 15175
DEBUG_PORT = 19222
TEST_PASSWORD = "render-check-pass-0123456789"

# 每个视图：hash 路由 + 必须出现的特征文本（页面渲染成功的证据）
VIEWS: list[tuple[str, str, list[str]]] = [
    ("dashboard", "#/dashboard", ["监控大盘", "请求量", "错误率", "Token 消耗", "清理过期日志"]),
    ("providers", "#/providers", ["供应商（上游连接）", "模型实例", "快速接入", "从上游导入模型"]),
    ("keys", "#/keys", ["API 密钥", "创建密钥", "明文密钥", "绑定模型"]),
    ("logs", "#/logs", ["请求审计", "管理操作审计", "对话采样"]),
    ("billing", "#/billing", ["账单计量", "按天趋势", "本月配额占用", "告警规则"]),
    ("accounts", "#/accounts", ["账号与权限", "RBAC 权限矩阵", "修改我的密码"]),
]

BROWSER_CANDIDATES = [
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/usr/bin/microsoft-edge",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

PASSED: list[str] = []
FAILED: list[str] = []
TMP = Path(tempfile.mkdtemp(prefix="gw-render-"))


def check(name: str, ok: bool, detail: str = "") -> None:
    if ok:
        PASSED.append(name)
        print(f"  [OK]   {name}")
    else:
        FAILED.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name} {detail}")


def find_browser() -> str | None:
    for path in BROWSER_CANDIDATES:
        if Path(path).exists():
            return path
    return None


def port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def wait_port(port: int, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(0.4)
    return False


def env_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def wipe_admin(values: dict[str, str]) -> None:  # pragma: no cover - 保留给 --use-real-env
    """清掉管理员，让网关用已知密码重新建号。

    **默认不调用它**：本脚本曾经默认跑在 `.env` 指向的真实库上，于是每次验证都会
    「删掉真实管理员 → 建一个测试号 → 跑完再删掉」——在开发阶段无所谓，
    可一旦有人真的在用（有自己的密码、自己的数据），这等于每次验证都把管理员账号抹掉。
    所以现在默认跑在**隔离的临时 SQLite 库**上，真实库完全不碰；
    只有显式加 `--use-real-env` 才会走这里，并且会先要求确认。
    """
    import pymysql

    conn = pymysql.connect(
        host=values.get("GW_MYSQL_HOST", "127.0.0.1"),
        port=int(values.get("GW_MYSQL_PORT", "3306")),
        user=values["GW_MYSQL_USER"],
        password=values["GW_MYSQL_PASSWORD"],
        database=values["GW_MYSQL_DB"],
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ctrl_admin_audit")
            cur.execute("DELETE FROM ctrl_admin_user")
    finally:
        conn.close()


def evaluate(cdp: CdpClient, expression: str, *, await_promise: bool = False):
    result = cdp.call(
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
        },
    )
    if result.get("exceptionDetails"):
        raise RuntimeError(f"页面 JS 抛错：{result['exceptionDetails']}")
    return result.get("result", {}).get("value")


def page_text(cdp: CdpClient) -> str:
    return str(evaluate(cdp, "document.body ? document.body.innerText : ''") or "")


def screenshot(cdp: CdpClient, path: Path) -> int:
    data = cdp.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
    raw = base64.b64decode(data["data"])
    path.write_bytes(raw)
    return len(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description="用真浏览器渲染控制台并截图")
    parser.add_argument("--out", default=str(TMP / "shots"), help="截图输出目录")
    parser.add_argument("--timeout", type=float, default=90.0, help="每个页面等待上限（秒）")
    parser.add_argument(
        "--use-real-env",
        action="store_true",
        help="连 .env 指向的真实库（**会删管理员重建测试号**）。默认跑隔离的临时 SQLite 库",
    )
    args = parser.parse_args()

    shots_dir = Path(args.out)
    shots_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 74)
    print("  控制台真浏览器渲染验证（Edge/Chrome 无头 + CDP）")
    print(f"  业务 {BIZ_PORT} · 管理 {ADM_PORT} · 控制台 {CONSOLE_PORT} · 截图 {shots_dir}")
    print("=" * 74)

    browser = find_browser()
    if not browser:
        print("\n没找到 Edge/Chrome，跳过（这一项是浏览器侧验证，无法用别的方式替代）。")
        return 2
    print(f"\n[浏览器] {browser}")

    for port in (BIZ_PORT, ADM_PORT, CONSOLE_PORT, DEBUG_PORT):
        if port_open(port):
            print(f"端口 {port} 已被占用，请先释放。")
            return 2

    values = env_values()
    if args.use_real_env:
        if not values.get("GW_MYSQL_USER"):
            print(".env 里没有 MySQL 配置，--use-real-env 无从谈起。")
            return 2
        print(
            "\n!! --use-real-env：将连**真实库**，并会删掉现有管理员再建一个测试号。\n"
            "   确认这是你要的再重跑（本脚本默认跑隔离的临时 SQLite 库）。"
        )
        return 2

    base_env = {
        k: v for k, v in os.environ.items() if not k.upper().startswith(("GW_", "CP_", "MYSQL_"))
    }
    sqlite_db = TMP / "console-render.db"
    gw_env = {
        **base_env,
        # **隔离库**：默认不碰 .env 指向的真实数据库，也不删真实管理员
        "GW_DB_BACKEND": "sqlite",
        "GW_SQLITE_PATH": str(sqlite_db),
        # 端口钉死：本脚本要能重复跑，不能依赖 .env 里的具体值
        "GW_PORT": str(BIZ_PORT),
        "GW_ADMIN_PORT": str(ADM_PORT),
        "GW_ADMIN_HOST": "127.0.0.1",
        "GW_ADMIN_ALLOW_CIDRS": "127.0.0.1/32",
        "GW_ADMIN_AUTH_DISABLED": "false",
        "GW_BOOTSTRAP_ADMIN_ENABLED": "true",
        "GW_BOOTSTRAP_ADMIN_USERNAME": "admin",
        "GW_BOOTSTRAP_ADMIN_PASSWORD": TEST_PASSWORD,
        "GW_REDIS_ENABLED": "false",          # 不占真实 Redis 的库
        "GW_LOG_LEVEL": "WARNING",
        "GW_HEALTH_CHECK_ENABLED": "false",
        "GW_RETENTION_INTERVAL_SEC": "86400",  # 别在测试期间跑清理
    }
    print(f"\n[配置] 隔离的临时库：{sqlite_db}（真实库不受影响）")

    gw_log_path = TMP / "gateway.log"
    gw_log = gw_log_path.open("w", encoding="utf-8")
    gw = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "gateway.main:app", "--host", "127.0.0.1",
         "--port", str(BIZ_PORT)],
        cwd=str(ROOT), stdout=gw_log, stderr=subprocess.STDOUT, env=gw_env,
    )

    vite_log_path = TMP / "vite.log"
    vite_log = vite_log_path.open("w", encoding="utf-8")
    vite = subprocess.Popen(
        [os.environ.get("NODE_BIN", "node"),
         str(ROOT / "web" / "node_modules" / "vite" / "bin" / "vite.js"),
         "--host", "127.0.0.1", "--port", str(CONSOLE_PORT), "--strictPort"],
        cwd=str(ROOT / "web"),
        stdout=vite_log, stderr=subprocess.STDOUT,
        env={
            **base_env,
            # Vite 从项目根的 .env 读 GW_ADMIN_PORT 决定代理目标，
            # 这里必须让它指向本次的管理端口
            "GW_ADMIN_PORT": str(ADM_PORT),
            "GW_ADMIN_HOST": "127.0.0.1",
        },
    )

    profile = TMP / "browser-profile"
    browser_log_path = TMP / "browser.log"
    browser_log = browser_log_path.open("w", encoding="utf-8")
    proc = None
    try:
        print("\n[1] 起网关与控制台")
        if not wait_port(BIZ_PORT) or not wait_port(ADM_PORT):
            print("网关未就绪：", gw_log_path.read_text(encoding="utf-8", errors="replace")[-1500:])
            return 1
        if not wait_port(CONSOLE_PORT):
            print("Vite 未就绪：", vite_log_path.read_text(encoding="utf-8", errors="replace")[-1500:])
            return 1
        check("网关监听业务与管理两个端口", True)
        check("Vite dev server 就绪", True)

        print("\n[2] 启动无头浏览器")
        proc = subprocess.Popen(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                f"--user-data-dir={profile}",
                f"--remote-debugging-port={DEBUG_PORT}",
                "--window-size=1500,1000",
                "about:blank",
            ],
            stdout=browser_log, stderr=subprocess.STDOUT,
        )
        ws_url = discover_page_target(DEBUG_PORT)
        check("浏览器调试端点可用", bool(ws_url), ws_url)

        console_errors: list[str] = []
        failed_requests: list[tuple[int, str]] = []

        with CdpClient(ws_url, timeout=args.timeout) as cdp:
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call("Log.enable")
            cdp.call("Network.enable")
            cdp.call("Emulation.setDeviceMetricsOverride",
                     {"width": 1500, "height": 1000, "deviceScaleFactor": 1, "mobile": False})

            def handler(method: str, params: dict) -> None:
                if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
                    parts = [
                        str(a.get("value") or a.get("description") or "")
                        for a in (params.get("args") or [])
                    ]
                    console_errors.append(" ".join(parts)[:400])
                elif method == "Runtime.exceptionThrown":
                    detail = params.get("exceptionDetails") or {}
                    console_errors.append(
                        f"未捕获异常：{detail.get('text')} {detail.get('exception', {}).get('description', '')}"[:400]
                    )
                elif method == "Log.entryAdded":
                    entry = params.get("entry") or {}
                    if entry.get("level") == "error":
                        console_errors.append(f"{entry.get('source')}: {entry.get('text')}"[:400])
                elif method == "Network.responseReceived":
                    response = params.get("response") or {}
                    status = int(response.get("status") or 0)
                    if status >= 400:
                        failed_requests.append((status, str(response.get("url") or "")))

            cdp.on_event(handler)

            origin = f"http://127.0.0.1:{CONSOLE_PORT}"
            print("\n[3] 打开登录页")
            cdp.call("Page.navigate", {"url": f"{origin}/"})
            cdp.pump(3.0)
            login_text = page_text(cdp)
            check("登录页渲染出标题", "LLM 网关管理控制台" in login_text,
                  login_text[:120].replace("\n", " | "))
            check("登录页有登录按钮", "登录" in login_text, login_text[:120].replace("\n", " | "))
            size = screenshot(cdp, shots_dir / "00-login.png")
            check("登录页截图非空", size > 5000, f"{size} 字节")

            print("\n[4] 注入登录 token（走真实登录接口）")
            login_js = (
                "(async () => {"
                "  const r = await fetch('/admin/v1/auth/login', {"
                "    method: 'POST', headers: {'Content-Type': 'application/json'},"
                f"    body: JSON.stringify({{username:'admin',password:'{TEST_PASSWORD}'}})"
                "  });"
                "  if (!r.ok) return 'HTTP ' + r.status;"
                "  const j = await r.json();"
                "  localStorage.setItem('llm-gw-console-token', j.token);"
                "  return 'ok';"
                "})()"
            )
            login_result = evaluate(cdp, login_js, await_promise=True)
            check("经浏览器登录并写入 token", login_result == "ok", str(login_result))

            print("\n[5] 逐页渲染")
            missing_views: list[str] = []
            for index, (name, route, markers) in enumerate(VIEWS, start=1):
                console_errors.clear()
                failed_requests.clear()
                # 注意：**必须换一个 URL（带查询串）**，不能只改 hash。
                # 只改 hash 时浏览器不重新加载文档，而应用此刻还是「未登录」状态
                # （`bootstrapSession` 只在挂载时读一次 token），于是页面停在登录页 ——
                # 第一版就栽在这里：接口全 200、无 JS 报错、截图 327KB，
                # 但内容其实是登录页，脚本却「通过」了。
                # 加一个查询串强制整文档导航，token 才会在挂载时被读到。
                cdp.call("Page.navigate", {"url": f"{origin}/?nav={index}{route}"})
                deadline = time.time() + args.timeout
                text = ""
                while time.time() < deadline:
                    cdp.pump(0.5)
                    try:
                        text = page_text(cdp)
                    except Exception:  # noqa: BLE001
                        text = ""
                    if all(marker in text for marker in markers):
                        break
                cdp.pump(1.0)  # 收尾：把这一页最后的请求/报错收干净

                missing = [m for m in markers if m not in text]
                check(f"{name} 页渲染出特征内容", not missing,
                      f"缺少 {missing}；实际 {text[:160].replace(chr(10), ' | ')}")
                check(f"{name} 页无 JS 报错", not console_errors, "; ".join(console_errors)[:300])
                check(f"{name} 页无失败请求", not failed_requests,
                      "; ".join(f"{s} {u}" for s, u in failed_requests[:3])[:300])
                size = screenshot(cdp, shots_dir / f"{index:02d}-{name}.png")
                check(f"{name} 页截图非空（{size // 1024} KB）", size > 5000, f"{size} 字节")
                if missing:
                    missing_views.append(name)

            print("\n[6] 顶栏与导航")
            text = page_text(cdp)
            check("侧边栏 6 个导航项齐全",
                  all(label in text for label in
                      ["监控大盘", "模型管理", "API 密钥", "审计日志", "账单计量", "账号与权限"]),
                  text[:200].replace("\n", " | "))
            check("顶栏显示当前登录账号名 admin", "admin" in text, text[:160].replace("\n", " | "))
    finally:
        for process, handle in ((proc, browser_log), (vite, vite_log), (gw, gw_log)):
            if process is not None and process.poll() is None:
                try:
                    process.send_signal(signal.SIGTERM)
                    process.wait(timeout=10)
                except Exception:  # noqa: BLE001
                    process.kill()
            if handle is not None:
                handle.close()
        # 没有真实数据要清理：本次跑在隔离的临时 SQLite 库上

    print("\n" + "=" * 74)
    print(f"控制台渲染验证：通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for item in FAILED:
        print(f"  FAILED: {item}")
    print(f"\n截图（{len(list(shots_dir.glob('*.png')))} 张，可直接打开看）：{shots_dir}")
    print(f"日志目录：{TMP}")
    print("=" * 74)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
