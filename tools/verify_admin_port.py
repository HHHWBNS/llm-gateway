"""验证「管理面独立端口」（`GW_ADMIN_PORT`）真的按承诺工作。

跑法（在 llm-gateway 目录）：

    python tools/verify_admin_port.py

用真进程 + 真 HTTP 验证 15 项：

  [1] 业务端口**不**暴露管理面：`/admin/v1/*`、`/metrics`、`/openapi.json` 都是 404
      （404 而不是 403：不告诉扫描者「路径存在只是不给你」）
  [2] 管理端口提供管理面与指标，但**不**提供业务面 `/v1/*`
  [3] `/health` 两个端口都给（探活是运维刚需）
  [4] 状态只有一份：第二个监听器用 `lifespan="off"` 起，不会多出一套后台任务/账本
      （用「一次登录只留一条审计」间接验证）
  [5] SIGTERM 能停掉进程 —— 若第二个监听器抢了信号处理器，这里会超时
  [6] 管理端口被占用时**启动直接失败**，而不是「业务起来了、管理面悄悄没起」

为什么单独一个脚本而不是塞进 `verify_gateway.py`：这一项验的是「监听与隔离」，
与业务面/管理面的功能正确性正交；分开跑也让人能只重跑这 15 项。
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

BIZ_PORT = int(os.environ.get("GW_VERIFY_BIZ_PORT", "18001"))
ADM_PORT = int(os.environ.get("GW_VERIFY_ADM_PORT", "18101"))
BIZ = f"http://127.0.0.1:{BIZ_PORT}"
ADM = f"http://127.0.0.1:{ADM_PORT}"
ADMIN_USER = "admin"
ADMIN_PASS = "split-check-pass-123"

TMP = Path(tempfile.mkdtemp(prefix="gw-admin-port-"))
PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  [OK]   {name}")
    else:
        FAILED.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name} {detail}")


def call(url: str, *, method: str = "GET", body: dict | None = None, token: str | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def wait_ports(ports: tuple[int, ...], timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if all(port_open(port) for port in ports):
            return True
        time.sleep(0.3)
    return False


def base_env(db_path: Path) -> dict[str, str]:
    return {
        **os.environ,
        "GW_DB_BACKEND": "sqlite",
        "GW_SQLITE_PATH": str(db_path),
        "GW_HOST": "127.0.0.1",
        "GW_PORT": str(BIZ_PORT),
        "GW_ADMIN_PORT": str(ADM_PORT),
        "GW_ADMIN_HOST": "127.0.0.1",
        "GW_ADMIN_ALLOW_CIDRS": "127.0.0.1/32",
        "GW_ADMIN_TOKEN_SECRET": "verify-admin-port-secret-0123456789",
        # 不能继承操作员 .env 里的本地免登录开关：本脚本要验证鉴权与审计
        "GW_ADMIN_AUTH_DISABLED": "false",
        "GW_BOOTSTRAP_ADMIN_USERNAME": ADMIN_USER,
        "GW_BOOTSTRAP_ADMIN_PASSWORD": ADMIN_PASS,
        "GW_LOG_LEVEL": "WARNING",
        "GW_HEALTH_CHECK_ENABLED": "false",
    }


def spawn(env: dict[str, str], log_path: Path) -> subprocess.Popen:
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "gateway.main:app", "--host", "127.0.0.1", "--port", str(BIZ_PORT)],
        cwd=str(ROOT),
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
    )
    # 把文件句柄挂在进程对象上，退出时统一关掉
    proc._gw_log = log  # type: ignore[attr-defined]
    return proc


def scenario_isolation() -> None:
    print("[1] 业务端口不该暴露管理面")
    status, _ = call(f"{BIZ}/admin/v1/plugins")
    check("业务端口 /admin/v1/plugins -> 404", status == 404, f"got {status}")
    status, _ = call(f"{BIZ}/metrics")
    check("业务端口 /metrics -> 404", status == 404, f"got {status}")
    status, _ = call(f"{BIZ}/openapi.json")
    check("业务端口 /openapi.json -> 404（不泄漏接口清单）", status == 404, f"got {status}")
    status, _ = call(f"{BIZ}/v1/models")
    check("业务端口 /v1/models -> 401（路径在，只是缺 API Key）", status == 401, f"got {status}")

    print("\n[2] 管理端口提供管理面，但不提供业务面")
    status, body = call(
        f"{ADM}/admin/v1/auth/login", method="POST",
        body={"username": ADMIN_USER, "password": ADMIN_PASS},
    )
    check("管理端口能登录", status == 200, f"got {status} {body[:160]}")
    token = json.loads(body)["token"] if status == 200 else ""
    status, _ = call(f"{ADM}/metrics")
    check("管理端口 /metrics -> 200", status == 200, f"got {status}")
    status, _ = call(f"{ADM}/v1/chat/completions", method="POST", body={"model": "x", "messages": []})
    check("管理端口 /v1/chat/completions -> 404", status == 404, f"got {status}")
    status, _ = call(f"{ADM}/v1/models")
    check("管理端口 /v1/models -> 404", status == 404, f"got {status}")

    print("\n[3] /health 两个端口都给")
    for label, base in (("业务端口", BIZ), ("管理端口", ADM)):
        status, body = call(f"{base}/health")
        payload = json.loads(body) if status == 200 and body.startswith("{") else {}
        check(
            f"{label} /health -> 200 且 ok=true",
            status == 200 and payload.get("ok") is True,
            f"got {status} {body[:120]}",
        )

    print("\n[4] 状态只有一份（第二个监听器没起第二套后台任务/账本）")
    status, body = call(f"{ADM}/admin/v1/dashboard/overview", token=token)
    check("大盘可读", status == 200, f"got {status} {body[:160]}")
    if status == 200:
        check(
            "后台任务水位存在（单份统计）",
            isinstance(json.loads(body).get("backgroundJobs"), dict),
            body[:160],
        )
    status, body = call(f"{ADM}/admin/v1/logs/admin", token=token)
    items = json.loads(body).get("items", []) if status == 200 else []
    logins = [row for row in items if row.get("action") == "auth.login"]
    check("一次登录只留一条审计（不是两份）", len(logins) == 1, f"auth.login 条数={len(logins)}")


def scenario_signal(env: dict[str, str]) -> None:
    print("\n[5] SIGTERM 能停掉进程（信号没被第二个监听器抢走）")
    proc = spawn(env, TMP / "signal.log")
    try:
        if not wait_ports((BIZ_PORT, ADM_PORT)):
            check("服务起来（两个端口）", False, "40 秒内没同时监听")
            return
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=15)
            check("收到 SIGTERM 后退出", True)
        except subprocess.TimeoutExpired:
            check(
                "收到 SIGTERM 后退出",
                False,
                "15 秒未退出 —— 信号很可能被管理面监听器接管了（检查是否误用了 Server.serve()）",
            )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        proc._gw_log.close()  # type: ignore[attr-defined]


def scenario_port_conflict(env: dict[str, str]) -> None:
    print("\n[6] 管理端口被占用时，启动必须失败（不能半可用）")
    squatter = socket.socket()
    squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    squatter.bind(("127.0.0.1", ADM_PORT))
    squatter.listen(1)
    proc = spawn(env, TMP / "conflict.log")
    try:
        try:
            code = proc.wait(timeout=30)
            check(f"端口冲突时进程退出（code={code}）", code != 0, f"code={code}")
            log_text = (TMP / "conflict.log").read_text(encoding="utf-8", errors="replace")
            check(
                "日志里有明确原因",
                "管理面监听器启动失败" in log_text or "管理面监听器未能在" in log_text,
                log_text[-400:],
            )
        except subprocess.TimeoutExpired:
            check(
                "端口冲突时进程退出",
                False,
                "进程仍活着 —— 说明管理面没能起但业务面照常服务（半可用，最坏的情况）",
            )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        proc._gw_log.close()  # type: ignore[attr-defined]
        squatter.close()


def main() -> int:
    print("=" * 74)
    print("  管理面独立端口验证（GW_ADMIN_PORT）")
    print(f"  业务端口 {BIZ_PORT} · 管理端口 {ADM_PORT}")
    print("=" * 74)

    if port_open(BIZ_PORT) or port_open(ADM_PORT):
        print(f"\n端口 {BIZ_PORT} 或 {ADM_PORT} 已被占用，请先释放（或用 GW_VERIFY_*_PORT 改端口）")
        return 2

    env = base_env(TMP / "isolation.db")
    proc = spawn(env, TMP / "isolation.log")

    print()
    if not wait_ports((BIZ_PORT, ADM_PORT)):
        print("服务未能同时监听两个端口。日志尾部：")
        print((TMP / "isolation.log").read_text(encoding="utf-8", errors="replace")[-2500:])
        proc.kill()
        proc.wait(timeout=10)
        proc._gw_log.close()  # type: ignore[attr-defined]
        return 1
    print("[0] 两个监听端口都已就绪\n")

    try:
        scenario_isolation()
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        proc._gw_log.close()  # type: ignore[attr-defined]
        # 端口释放需要一小会儿，否则下一个场景会误判「已被占用」
        time.sleep(1.0)

    scenario_signal(env)
    time.sleep(1.0)
    scenario_port_conflict(env)

    print("\n" + "=" * 74)
    print(f"独立端口验证：通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for item in FAILED:
        print(f"  FAILED: {item}")
    print(f"日志目录：{TMP}")
    print("=" * 74)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
