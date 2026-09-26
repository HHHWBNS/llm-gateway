"""验证「配置真的生效了吗」—— 只看进程实际行为，不看配置文件写了什么。

跑法（在 llm-gateway 目录）：

    python tools/verify_config.py                 # 用项目根目录的 .env
    python tools/verify_config.py --env .env.dev  # 指定配置文件
    python tools/verify_config.py --port 18098

**为什么需要这个脚本**（这是本项目真实踩过的坑）：
`check_deploy_ready.py` 是**读文件**做检查的。曾经工具写好了 `.env`
（`GW_DB_BACKEND=mysql` + 专用账号 `llm_gw`），自检报告「数据库后端 mysql ✅
使用专用账号 llm_gw ✅」，而网关进程启动后 `/health` 报的是
`database.backend = sqlite` —— 因为当时没有任何代码把 `.env` 读进进程环境。
**配置文件写了什么，和服务实际用了什么，是两件事。**

所以这里全部从进程侧取证：

    清空所有 GW_* / MYSQL_* 环境变量（模拟「运维只准备了一个 .env」）
      → 起一次真服务
      → 读 /health
      → 断言它报的后端、账号、库名、管理面端口与 .env 里写的一致

覆盖 8 项：后端一致、库名一致、账号一致（MySQL）、管理面端口生效、
业务端口不暴露管理面、`.env` 加载状态被回显。退出码 0 = 全部一致。

**副作用**：本脚本会连**真实的库**（这正是它的意义）。
为了不改数据，它把 `GW_BOOTSTRAP_ADMIN_ENABLED=false` 传给子进程，
所以不会自动创建管理员账号。
"""

from __future__ import annotations

import argparse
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
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from gateway.envfile import parse_env_file  # noqa: E402

PASSED: list[str] = []
FAILED: list[str] = []
TMP = Path(tempfile.mkdtemp(prefix="gw-config-"))


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  [OK]   {name}")
    else:
        FAILED.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name} {detail}")


def port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def wait_port(port: int, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(0.3)
    return False


def fetch_health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            return json.loads(resp.read())
    except urllib.error.URLError:
        return None


#: 与「网关配置」相关的变量前缀：这些必须从子进程环境里清掉，否则测的是
#: 「我手动注入的变量生效了」而不是「.env 生效了」。
_CONFIG_PREFIXES = ("GW_", "CP_", "MYSQL_")


def sanitized_env() -> dict[str, str]:
    """清掉**配置类**变量，其余原样保留。

    刻意用**黑名单**而不是白名单：白名单看起来更"干净"，但会顺手删掉
    与配置无关、其它库却依赖的变量。实测踩到过 —— `aiomysql` 在导入时执行
    `DEFAULT_USER = getpass.getuser()`，而 Windows 上的 `getpass` 依赖
    `USERNAME`/`USERDOMAIN`；白名单把它们删掉后，`getpass` 退回 `import pwd`，
    在 Windows 上直接 `ModuleNotFoundError`。那是个**测试脚手架的假故障**，
    却和真故障长得一模一样，很浪费时间。

    所以要清的是「会让被测对象读到错误配置的变量」，不是「环境里的一切」。
    """
    return {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(_CONFIG_PREFIXES)
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="验证配置是否真的生效（从进程行为反查）")
    parser.add_argument("--env", default=".env", help="配置文件路径（默认 .env）")
    parser.add_argument("--port", type=int, default=18098, help="临时业务端口")
    args = parser.parse_args()

    env_path = (ROOT / args.env).resolve()
    print("=" * 74)
    print("  配置生效验证（只看进程实际行为）")
    print(f"  配置文件：{env_path}")
    print("=" * 74)

    if not env_path.exists():
        print(f"\n找不到 {env_path}。若只用进程环境变量，本脚本不适用。")
        return 2

    # 先把被验证文件里的 GW_ 键复制成本次子进程要用的 .env（保证被测文件就是它）
    values = parse_env_file(env_path)
    print(f"\n[读取] {env_path.name}：{len(values)} 个键")
    expected_backend = values.get("GW_DB_BACKEND", "sqlite")
    expected_port = int(values.get("GW_PORT", "8001") or 8001)
    expected_admin_port = int(values.get("GW_ADMIN_PORT", "0") or 0)
    print(f"  期望后端   ：{expected_backend}")
    print(f"  期望业务端口：{expected_port}")
    print(f"  期望管理端口：{expected_admin_port or '（与业务同端口）'}")

    if port_open(expected_port):
        print(f"\n业务端口 {expected_port} 已被占用 —— 请先停掉在跑的服务再验证。")
        return 2

    # 子进程的 cwd 是项目根，所以它读到的就是同一个 .env
    # （gateway/envfile.py 的 DEFAULT_ENV_FILE 固定指向项目根，不依赖 cwd）
    env = sanitized_env()
    env["GW_ENV"] = "verify-config"
    # **不自动建号**：本脚本会按 .env 真的起一次服务，目标可能是正式库。
    # 起一次服务不该悄悄改数据 —— 之前少了这个开关，跑一次验证就在正式库里
    # 留下了一个「密码只在临时日志里出现过、已经找不回」的管理员账号。
    env["GW_BOOTSTRAP_ADMIN_ENABLED"] = "false"
    if args.env != ".env":
        # 指定了别的配置文件时，用 GW_ENV_FILE 覆盖默认路径
        env["GW_ENV_FILE"] = str(env_path)
    removed = sorted(
        key for key in os.environ if key.upper().startswith(_CONFIG_PREFIXES)
    )
    print(f"  已从子进程环境清除 {len(removed)} 个配置类变量"
          f"{'：' + ', '.join(removed[:6]) + ('…' if len(removed) > 6 else '') if removed else ''}")

    log = (TMP / "config.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "gateway.main:app",
         "--host", "127.0.0.1", "--port", str(expected_port)],
        cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, env=env,
    )

    try:
        print("\n[启动] 用干净环境起服务（不含任何 GW_* 变量）…")
        if not wait_port(expected_port):
            print("\n服务未能启动。日志尾部：")
            print((TMP / "config.log").read_text(encoding="utf-8", errors="replace")[-2500:])
            return 1

        health = None
        for _ in range(20):
            health = fetch_health(expected_port)
            if health:
                break
            time.sleep(0.5)
        if not health:
            print("\n/health 无响应。日志尾部：")
            print((TMP / "config.log").read_text(encoding="utf-8", errors="replace")[-2500:])
            return 1
        print("[0] 服务已启动\n")

        print("[1] 后端与 .env 一致")
        actual_backend = health["database"]["backend"]
        check(
            f"/health 报的后端 = {expected_backend}",
            actual_backend == expected_backend,
            f"实际 {actual_backend} —— 说明 .env 没生效（或进程环境覆盖了它）",
        )

        print("\n[2] 库名/账号与 .env 一致（这曾经是真出问题的地方）")
        if expected_backend == "mysql":
            actual_user = health["database"].get("user")
            actual_db = health["database"].get("name")
            check(
                f"连库账号 = {values.get('GW_MYSQL_USER')}",
                actual_user == values.get("GW_MYSQL_USER"),
                f"实际 {actual_user!r}",
            )
            check(
                f"连的库 = {values.get('GW_MYSQL_DB')}",
                actual_db == values.get("GW_MYSQL_DB"),
                f"实际 {actual_db!r}",
            )
            check(
                "不是用 root 直连",
                actual_user not in ("root", "admin", "sa", None),
                f"实际 {actual_user!r} —— 请跑 tools/mysql_app_user.py 建专用账号",
            )
        else:
            print("  （后端是 sqlite，跳过账号检查）")

        print("\n[3] .env 加载状态被回显（排查「配了没生效」的第一手证据）")
        env_state = health.get("envFile") or {}
        check(
            "「/health」里明确报告读了哪个文件",
            bool(env_state.get("path")),
            f"envFile={env_state}",
        )
        check(
            f"生效键数 > 0（本次 {env_state.get('count', 0)} 个）",
            int(env_state.get("count") or 0) > 0,
            f"envFile={env_state}",
        )

        print("\n[4] 管理面端口与 .env 一致")
        if expected_admin_port:
            check(
                f"管理端口 {expected_admin_port} 已监听",
                port_open(expected_admin_port),
                "未监听 —— GW_ADMIN_PORT 没生效",
            )
            # 管理面配了独立端口后，业务端口不该暴露管理路径
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{expected_port}/admin/v1/plugins", timeout=5
                )
                admin_on_biz = 200
            except urllib.error.HTTPError as exc:
                admin_on_biz = exc.code
            except Exception:  # noqa: BLE001
                admin_on_biz = 0
            check(
                "业务端口不暴露 /admin/v1/*（404）",
                admin_on_biz == 404,
                f"实际 {admin_on_biz}",
            )
        else:
            print("  （GW_ADMIN_PORT=0，管理面与业务共端口，跳过）")
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.kill()
        log.close()

    print("\n" + "=" * 74)
    print(f"配置生效验证：通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for item in FAILED:
        print(f"  FAILED: {item}")
    if FAILED:
        print("\n  提示：失败通常是这两类原因 ——")
        print("    1. 运行时没读 .env（gateway/envfile.py 的加载没生效）")
        print("    2. 进程环境里有同名变量，按设计它优先于 .env")
    print(f"日志：{TMP / 'config.log'}")
    print("=" * 74)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
