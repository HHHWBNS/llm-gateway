"""清理验证过程中产生的临时 MySQL 库（不碰正式库）。

跑法：
    set MYSQL_ROOT_PASSWORD=...
    python tools/mysql_cleanup.py                          # 只看哪些会删（dry-run）
    python tools/mysql_cleanup.py --apply                  # 真正删除临时库
    python tools/mysql_cleanup.py --apply --drop-legacy    # 连同遗留的旧管控库一起删

会删的库名：后缀 `_test` / `_diag` / `_diag2` / `_writeprobe` / `_verifya`，
以及名字里含 `_unused` 的。**正式库 `llm_gateway` 永远不匹配**，所以不会被删。

`llm_gateway_control` 是**合并前那套「管控面独立库」的遗留物**（`control_plane/` 已删除，
管理面表 `ctrl_*` 现在与数据面同在 `llm_gateway`）。它里面可能有历史审计与账单数据，
所以默认**只报告不删除**；确认不再需要旧数据时再加 `--drop-legacy`。
"""

from __future__ import annotations

import argparse
import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

SUFFIXES = ("_test", "_diag", "_diag2", "_writeprobe", "_verifya")
# 正式库 + MySQL 自带库：永不删除
PROTECTED = {
    "llm_gateway",
    "information_schema",
    "mysql",
    "performance_schema",
    "sys",
}
# 合并架构前的遗留库：需显式 --drop-legacy 才删
LEGACY = {"llm_gateway_control"}


def is_temporary(name: str) -> bool:
    if name in PROTECTED or name in LEGACY:
        return False
    return name.endswith(SUFFIXES) or "_unused" in name


def main() -> int:
    parser = argparse.ArgumentParser(description="清理临时 MySQL 库")
    parser.add_argument("--host", default=os.environ.get("MYSQL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MYSQL_PORT", "3306")))
    parser.add_argument("--user", default=os.environ.get("MYSQL_USER", "root"))
    parser.add_argument("--password", default=os.environ.get("MYSQL_ROOT_PASSWORD", ""))
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认只列出）")
    parser.add_argument(
        "--drop-legacy",
        action="store_true",
        help="同时删除合并架构前的遗留库 llm_gateway_control（含历史审计/账单数据，不可恢复）",
    )
    args = parser.parse_args()

    if not args.password:
        print("缺少密码：用 --password 或环境变量 MYSQL_ROOT_PASSWORD", file=sys.stderr)
        return 2

    import pymysql

    conn = pymysql.connect(
        host=args.host, port=args.port, user=args.user, password=args.password, charset="utf8mb4"
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute("SHOW DATABASES")
            all_names = [row[0] for row in cursor.fetchall()]
            targets = [name for name in all_names if is_temporary(name)]
            legacy_found = [name for name in all_names if name in LEGACY]
            if args.drop_legacy:
                targets.extend(legacy_found)

            if not targets:
                print("没有需要清理的临时库。当前：")
                for name in all_names:
                    print(f"  {name}")
                if legacy_found and not args.drop_legacy:
                    print(
                        f"\n注意：发现遗留的旧管控库 {', '.join(legacy_found)}"
                        "（合并架构前 control_plane 用的库）。"
                        "\n      确认不再需要里面的历史数据后，加 --drop-legacy 删除。"
                    )
                return 0

            if not args.apply:
                print("将删除以下库（dry-run，加 --apply 真正执行）：")
                for name in targets:
                    mark = "（遗留旧管控库）" if name in LEGACY else ""
                    print(f"  {name}{mark}")
                print("\n保留：")
                for name in all_names:
                    if name not in targets:
                        print(f"  {name}")
                return 0

            for name in targets:
                cursor.execute(f"DROP DATABASE IF EXISTS `{name}`")
                print(f"  已删除：{name}")
            cursor.execute("SHOW DATABASES")
            print("\n剩余：")
            for row in cursor.fetchall():
                print(f"  {row[0]}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
