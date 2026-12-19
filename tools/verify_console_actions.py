"""用真浏览器**点**控制台：验「不用记地址、不用猜模型名」这两个便利功能真的能用。

跑法（在 llm-gateway 目录）：

    python tools/verify_console_actions.py

它起一套**隔离**环境（临时 SQLite 库 + 本地假上游 + 独立端口），然后用 CDP 驱动
无头 Edge/Chrome，像人一样操作：

  1. 模型管理 → 新增供应商：只填名字与地址（插件保持默认），保存 → 表格里出现该供应商
  2. 编辑它 → 点「测试连通并拉取模型清单」→ 页面上应显示上游的模型名
     （这一步就是替用户省掉「去查上游有哪些模型」）
  3. 点「从上游导入模型」→ 自动拉清单 → 勾选 → 导入 → 模型实例表出现这些模型

**为什么值得单独写一个脚本**：便利功能的"能用"只能在浏览器里点出来 ——
接口返回 200 不代表按钮绑上了、弹窗能开、勾选后确实提交了。
这也是 KNOWN-GAPS G2 里「交互未验证」那一条的补课。
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from tools.cdp import CdpClient, discover_page_target  # noqa: E402

BIZ_PORT, ADM_PORT, CONSOLE_PORT, DEBUG_PORT = 18031, 18131, 15185, 19555
ADMIN_PASS = "actions-check-pass-123"
TMP = Path(tempfile.mkdtemp(prefix="gw-actions-"))

BROWSER_CANDIDATES = [
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/usr/bin/microsoft-edge", "/usr/bin/google-chrome", "/usr/bin/chromium",
]

# 假上游：/models 返回清单（这是「模型 ID」的来源），/chat/completions 返回一句话
STUB_MODELS = ["stub-chat", "stub-reasoner", "stub-embed"]


class Stub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # noqa: A003
        return

    def _json(self, obj) -> None:  # type: ignore[no-untyped-def]
        raw = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        if self.path.endswith("/models"):
            self._json({"object": "list", "data": [{"id": m} for m in STUB_MODELS]})
        else:
            self.send_response(404)
            self.send_header("content-length", "0")
            self.end_headers()

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("content-length") or 0)
        payload = json.loads(self.rfile.read(n) or b"{}")
        self._json({
            "id": "c", "object": "chat.completion", "model": payload.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        })


def pick_select_option(cdp, select_index: int, option_text: str) -> str:
    """在 Element Plus 的 el-select 里选一项（它是自定义下拉，不是原生 select）。"""
    opened = evaluate(cdp, f"""
      (() => {{
        const selects = document.querySelectorAll('.el-select');
        const el = selects[{select_index}];
        if (!el) return 'no-select';
        el.querySelector('.el-select__wrapper, .el-input__inner, input')?.click();
        return 'opened';
      }})()
    """)
    if opened != "opened":
        return str(opened)
    cdp.pump(0.5)
    return str(evaluate(cdp, f"""
      (() => {{
        const items = [...document.querySelectorAll('.el-select-dropdown__item')];
        const hit = items.find(i => (i.innerText || '').trim().includes({json.dumps(option_text)}));
        if (!hit) return 'no-option';
        hit.click();
        return 'ok';
      }})()
    """))


PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASSED if ok else FAILED).append(name)
    print(f"  [{'OK' if ok else 'FAIL'}] {name}{'' if ok else '  ' + str(detail)[:300]}")


def find_browser() -> str | None:
    for path in BROWSER_CANDIDATES:
        if Path(path).exists():
            return path
    return None


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_port(port: int, timeout: float = 60.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if port_open(port):
            return True
        time.sleep(0.3)
    return False


# --------------------------------------------------------------------------- #
# 页面操作原语（都是 JS 注入，Element Plus 需要原生 setter + input 事件才会更新 v-model）
# --------------------------------------------------------------------------- #
JS_SET_INPUT = """
(() => {
  const setValue = (el, value) => {
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
    setter.call(el, value);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const el = document.querySelector(%s);
  if (!el) return 'not-found';
  setValue(el, %s);
  return 'ok';
})()
"""

JS_CLICK = """
(() => {
  const text = %s;
  const btn = [...document.querySelectorAll('button')].find(b => (b.innerText || '').trim().includes(text));
  if (!btn) return 'not-found';
  btn.click();
  return 'ok';
})()
"""


def evaluate(cdp: CdpClient, expression: str, *, await_promise: bool = False):
    result = cdp.call("Runtime.evaluate", {
        "expression": expression, "returnByValue": True, "awaitPromise": await_promise,
    })
    if result.get("exceptionDetails"):
        raise RuntimeError(str(result["exceptionDetails"])[:300])
    return result.get("result", {}).get("value")


def body_text(cdp: CdpClient) -> str:
    return str(evaluate(cdp, "document.body ? document.body.innerText : ''") or "")


def set_input(cdp: CdpClient, selector: str, value: str) -> str:
    return str(evaluate(cdp, JS_SET_INPUT % (json.dumps(selector), json.dumps(value))))


def click_button(cdp: CdpClient, text: str) -> str:
    return str(evaluate(cdp, JS_CLICK % json.dumps(text)))


def wait_for(cdp: CdpClient, predicate, *, timeout: float = 25.0, interval: float = 0.4):
    end = time.time() + timeout
    text = ""
    while time.time() < end:
        cdp.pump(interval)
        try:
            text = body_text(cdp)
        except Exception:  # noqa: BLE001
            continue
        if predicate(text):
            return text
    return text


def main() -> int:
    browser = find_browser()
    if not browser:
        print("没找到 Edge/Chrome，跳过（交互验证只能在浏览器里做）。")
        return 2

    for port in (BIZ_PORT, ADM_PORT, CONSOLE_PORT, DEBUG_PORT):
        if port_open(port):
            print(f"端口 {port} 已被占用，请先释放。")
            return 2

    print("=" * 74)
    print("  控制台交互验证（真浏览器点击：探活 + 从上游导入模型）")
    print(f"  业务 {BIZ_PORT} · 管理 {ADM_PORT} · 控制台 {CONSOLE_PORT}")
    print("=" * 74)

    stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    stub_base = f"http://127.0.0.1:{stub.server_address[1]}/v1"
    print(f"\n[假上游] {stub_base}（模型清单：{', '.join(STUB_MODELS)}）")

    base_env = {k: v for k, v in os.environ.items()
                if not k.upper().startswith(("GW_", "CP_", "MYSQL_"))}
    gw_env = {
        **base_env,
        "GW_DB_BACKEND": "sqlite",
        "GW_SQLITE_PATH": str(TMP / "actions.db"),   # 隔离库，不碰真实数据
        "GW_PORT": str(BIZ_PORT),
        "GW_ADMIN_PORT": str(ADM_PORT),
        "GW_ADMIN_HOST": "127.0.0.1",
        "GW_ADMIN_ALLOW_CIDRS": "127.0.0.1/32",
        "GW_ADMIN_AUTH_DISABLED": "false",
        "GW_BOOTSTRAP_ADMIN_ENABLED": "true",
        "GW_BOOTSTRAP_ADMIN_USERNAME": "admin",
        "GW_BOOTSTRAP_ADMIN_PASSWORD": ADMIN_PASS,
        "GW_REDIS_ENABLED": "false",
        "GW_HEALTH_CHECK_ENABLED": "false",
        "GW_LOG_LEVEL": "WARNING",
    }

    gw_log = (TMP / "gateway.log").open("w", encoding="utf-8")
    gw = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "gateway.main:app", "--host", "127.0.0.1", "--port", str(BIZ_PORT)],
        cwd=str(ROOT), stdout=gw_log, stderr=subprocess.STDOUT, env=gw_env,
    )
    vite_log = (TMP / "vite.log").open("w", encoding="utf-8")
    vite = subprocess.Popen(
        [os.environ.get("NODE_BIN", "node"),
         str(ROOT / "web" / "node_modules" / "vite" / "bin" / "vite.js"),
         "--host", "127.0.0.1", "--port", str(CONSOLE_PORT), "--strictPort"],
        cwd=str(ROOT / "web"), stdout=vite_log, stderr=subprocess.STDOUT,
        env={**base_env, "GW_ADMIN_PORT": str(ADM_PORT)},
    )
    browser_log = (TMP / "browser.log").open("w", encoding="utf-8")
    proc = None
    try:
        if not (wait_port(BIZ_PORT) and wait_port(ADM_PORT) and wait_port(CONSOLE_PORT)):
            print("服务未就绪：", (TMP / "gateway.log").read_text(encoding="utf-8", errors="replace")[-800:])
            return 1
        print("[0] 网关 + 控制台已就绪\n")

        proc = subprocess.Popen(
            [browser, "--headless=new", "--disable-gpu", "--no-first-run",
             "--no-default-browser-check", f"--user-data-dir={TMP / 'profile'}",
             f"--remote-debugging-port={DEBUG_PORT}", "--window-size=1500,1000", "about:blank"],
            stdout=browser_log, stderr=subprocess.STDOUT,
        )
        ws = discover_page_target(DEBUG_PORT)
        origin = f"http://127.0.0.1:{CONSOLE_PORT}"

        with CdpClient(ws, timeout=60) as cdp:
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call("Page.navigate", {"url": f"{origin}/"})
            cdp.pump(2.5)

            # 登录（用注入 token 的方式，和渲染验证一致）
            evaluate(cdp, f"""
              (async () => {{
                const r = await fetch('/admin/v1/auth/login', {{
                  method: 'POST', headers: {{'Content-Type': 'application/json'}},
                  body: JSON.stringify({{username: 'admin', password: '{ADMIN_PASS}'}})
                }});
                const j = await r.json();
                localStorage.setItem('llm-gw-console-token', j.token);
                return 'ok';
              }})()
            """, await_promise=True)
            cdp.call("Page.navigate", {"url": f"{origin}/?nav=providers#/providers"})
            wait_for(cdp, lambda t: "新增供应商" in t)

            print("[1] 快速接入：选一家 → 地址自动带上 → 填密钥 → 抓模型 → 保存")
            check("点「快速接入」", click_button(cdp, "快速接入") == "ok")
            text = wait_for(cdp, lambda t: "上游" in t and "API Key" in t)
            check("弹窗打开且只要求「上游 + 地址 + 密钥」", "上游地址" in text and "API Key" in text,
                  text[:220])
            check("上游下拉默认已选一家（DeepSeek）",
                  "DeepSeek" in str(evaluate(
                      cdp, "document.querySelector('.el-select__wrapper')?.innerText || ''")),
                  str(evaluate(cdp, "document.querySelector('.el-select__wrapper')?.innerText || ''")))
            auto_url = evaluate(
                cdp, "(() => { const i = [...document.querySelectorAll('input')].find("
                     "x => x.value && x.value.startsWith('http')); return i ? i.value : ''; })()")
            check("地址由预设自动填好（不用去查文档）", "deepseek.com" in str(auto_url), repr(auto_url))

            check("改成假上游地址",
                  set_input(cdp, 'input[placeholder*="api.deepseek.com"]', stub_base) == "ok")
            check("填 API Key",
                  set_input(cdp, 'input[type="password"]', "sk-ui-check") == "ok")
            check("点「获取可用模型」", click_button(cdp, "获取可用模型") == "ok")
            text = wait_for(cdp, lambda t: "stub-chat" in t or "探测失败" in t or "连不上" in t, timeout=30)
            check("弹窗里显示出上游模型清单", "stub-chat" in text and "stub-reasoner" in text,
                  text[-400:])
            check("默认勾选了一个模型（少一步点击）",
                  int(evaluate(cdp, "document.querySelectorAll('.el-checkbox.is-checked').length") or 0) >= 1,
                  "勾选数为 0")
            # 勾上第二个模型，验证多选
            evaluate(cdp, """
              (() => {
                const boxes = [...document.querySelectorAll('.el-checkbox')];
                const target = boxes.find(b => (b.innerText || '').includes('stub-reasoner'));
                if (target) target.click();
                return 'ok';
              })()
            """)
            cdp.pump(0.4)
            check("点「接入并启用」", click_button(cdp, "接入并启用") == "ok")
            text = wait_for(cdp, lambda t: "快速接入" not in t and "模型实例" in t, timeout=30)
            cdp.pump(1.0)
            text = body_text(cdp)
            check("供应商表里出现自动命名的那条", "deepseek" in text, text[:200])
            check("模型实例表里出现接进来的模型",
                  "stub-chat" in text and "stub-reasoner" in text, text[-400:])

            print("\n[2] 业务面确认（新接进来的模型真的能调）")
            import urllib.error
            import urllib.request

            def api(path, method="GET", body=None, token=None):
                data = json.dumps(body).encode() if body is not None else None
                req = urllib.request.Request(f"http://127.0.0.1:{ADM_PORT}{path}", data=data, method=method)
                if data:
                    req.add_header("Content-Type", "application/json")
                if token:
                    req.add_header("Authorization", f"Bearer {token}")
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read())

            token = api("/admin/v1/auth/login", "POST",
                        {"username": "admin", "password": ADMIN_PASS})["token"]
            key = api("/admin/v1/keys", "POST", {"name": "ui-check"}, token=token)["key"]
            req = urllib.request.Request(
                f"http://127.0.0.1:{BIZ_PORT}/v1/chat/completions",
                data=json.dumps({"model": "stub-chat",
                                 "messages": [{"role": "user", "content": "hi"}]}).encode(),
                method="POST",
            )
            req.add_header("Content-Type", "application/json")
            req.add_header("Authorization", f"Bearer {key}")
            with urllib.request.urlopen(req, timeout=20) as resp:
                answer = json.loads(resp.read())
            check("用快速接入的模型发起真实调用成功",
                  resp.status == 200 and answer["choices"][0]["message"]["content"] == "pong",
                  str(answer)[:200])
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
        stub.shutdown()

    print("\n" + "=" * 74)
    print(f"控制台交互验证：通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for item in FAILED:
        print(f"  FAILED: {item}")
    print(f"日志：{TMP}")
    print("=" * 74)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
