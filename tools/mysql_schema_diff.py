"""对比「建表脚本期望的列」与「库里实际的列」，并生成/执行补列语句。

跑法（在 llm-gateway 目录）：

    set MYSQL_ROOT_PASSWORD=<管理员密码>          # 或 --admin-password
    python tools/mysql_schema_diff.py                    # 只报告差异（dry-run）
    python tools/mysql_schema_diff.py --print-alter      # 打印需要的 ALTER 语句
    python tools/mysql_schema_diff.py --apply            # 真的执行（需要管理员账号）

**为什么需要这个脚本**：`deploy/sql/01_gateway.sql` 全是 `CREATE TABLE IF NOT EXISTS`，
这在**已有表**上是空操作 —— 所以从旧版本升级上来时，**新加的列不会被补上**。
而缺列的表现是运行期某个接口突然 500：

    DatabaseError: (1054, "Unknown column 'remark' in 'field list'")

而且只在用到那一列的路径上炸（本项目实测：`gw_api_key.remark` 一缺，
`/admin/v1/keys`、`/dashboard/overview`、`/billing/monthly` 三个接口全 500，
其余接口正常）。这类问题很难从「哪里报错」推回「少了列」。

应用账号**刻意没有 ALTER 权限**（见 `tools/mysql_app_user.py` 的权限推导），
所以补列必须由管理员做；这也正是这个脚本要走管理员凭证的原因。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from gateway.db import GATEWAY_SCHEMA, expected_columns  # noqa: E402
from gateway.db import _is_column_line  # noqa: E402  # 与运行时解析同一套判断，避免两处规则分叉

# 匹配列定义行并取出「名字 + 剩余定义」
_COLUMN_LINE = re.compile(r"^`?(?P<name>[A-Za-z_][A-Za-z0-9_]*)`?(?P<rest>.*?),?$")


def column_definitions(sql: str) -> dict[str, dict[str, str]]:
    """解析出「表 → 列名 → 完整列定义（用于 ALTER TABLE ADD COLUMN）」。

    `expected_columns()` 只给列名；这里要的是**可直接拼进 ALTER 的定义文本**，
    例如 `` `remark` VARCHAR(255) NULL COMMENT '备注' ``。
    判断「哪一行是列定义」复用 `gateway.db._is_column_line`，
    保证工具与运行时不会对同一份脚本得出不同结论。
    """
    result: dict[str, dict[str, str]] = {}
    current: str | None = None
    for raw in sql.splitlines():
        line = raw.strip()
        if not line or line.startswith("--"):
            continue
        if line.upper().startswith("CREATE TABLE"):
            current = None
            if "`" in line:
                parts = line.split("`")
                if len(parts) >= 2:
                    current = parts[1]
                    result[current] = {}
            elif "(" in line:
                name = line.split("(", 1)[0].split()[-1].strip()
                current = name or None
                if current:
                    result[current] = {}
            continue
        if current is None:
            continue
        if line.startswith(")"):
            current = None
            continue
        if not _is_column_line(line):
            continue
        match = _COLUMN_LINE.match(line)
        if not match:
            continue
        name = match.group("name")
        rest = match.group("rest").rstrip().rstrip(",").strip()
        # 统一成 MySQL 的反引号形式（补列语句只在 MySQL 上执行）
        result[current][name] = f"`{name}` {rest}"
    return {table: cols for table, cols in result.items() if cols}


def connect(database: str, *, host: str, port: int, user: str, password: str):
    import pymysql

    return pymysql.connect(
        host=host, port=port, user=user, password=password, database=database,
        charset="utf8mb4", autocommit=True, connect_timeout=10,
    )


def actual_columns(cursor, database: str) -> dict[str, set[str]]:
    cursor.execute(
        "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s",
        (database,),
    )
    found: dict[str, set[str]] = {}
    for table, column in cursor.fetchall():
        found.setdefault(table, set()).add(column)
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description="检查并修复库表与建表脚本的列差异")
    parser.add_argument("--host", default=os.environ.get("GW_MYSQL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GW_MYSQL_PORT", "3306")))
    parser.add_argument("--user", default=os.environ.get("MYSQL_USER", "root"),
                        help="管理员账号（补列需要 ALTER 权限）")
    parser.add_argument("--password", default=os.environ.get("MYSQL_ROOT_PASSWORD", ""))
    parser.add_argument("--database", default=os.environ.get("GW_MYSQL_DB", "llm_gateway"))
    parser.add_argument("--schema", default=str(GATEWAY_SCHEMA.mysql))
    parser.add_argument("--print-alter", action="store_true", help="打印需要的 ALTER 语句")
    parser.add_argument("--apply", action="store_true", help="真的执行 ALTER（先备份）")
    parser.add_argument("--allow-drop", action="store_true",
                        help="同时处理「库里多出来的列」（DROP COLUMN，会丢数据，默认不做）")
    args = parser.parse_args()

    schema_path = Path(args.schema)
    if not schema_path.exists():
        print(f"找不到建表脚本：{schema_path}", file=sys.stderr)
        return 2
    sql_text = schema_path.read_text(encoding="utf-8")
    expected_names = expected_columns(sql_text)
    expected_defs = column_definitions(sql_text)

    if not args.password:
        print("缺少管理员密码：--password 或 MYSQL_ROOT_PASSWORD", file=sys.stderr)
        return 2

    print("=" * 74)
    print("  库表列差异检查（建表脚本 vs 实际库）")
    print(f"  脚本：{schema_path.name}（{len(expected_names)} 张表）    库：{args.database}")
    print("=" * 74)

    try:
        conn = connect(args.database, host=args.host, port=args.port,
                       user=args.user, password=args.password)
    except Exception as exc:  # noqa: BLE001
        print(f"\n[连接] 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    statements: list[str] = []
    try:
        with conn.cursor() as cursor:
            actual = actual_columns(cursor, args.database)

        missing_tables = [t for t in expected_names if t not in actual]
        if missing_tables:
            print(f"\n[注意] 以下表**整个不存在**：{', '.join(missing_tables)}")
            print("       先跑 python tools/mysql_setup.py 建表，再回来查列差异。")

        drift_found = False
        missing_found = False
        for table in sorted(expected_names):
            if table not in actual:
                continue
            missing = [c for c in expected_names[table] if c not in actual[table]]
            extra = sorted(actual[table] - set(expected_names[table]))
            if not missing and not extra:
                continue
            drift_found = True
            print(f"\n[漂移] {table}")
            for column in missing:
                missing_found = True
                definition = expected_defs.get(table, {}).get(column, f"`{column}` /* 定义未解析出来 */")
                print(f"    缺列：{column}  ← 会让查询报 Unknown column，必须补")
                statements.append(f"ALTER TABLE `{table}` ADD COLUMN {definition}")
            for column in extra:
                print(f"    多列：{column}（脚本里没有；不影响运行，默认不动，加 --allow-drop 才删）")
                if args.allow_drop:
                    statements.append(f"ALTER TABLE `{table}` DROP COLUMN `{column}`")

        if not drift_found:
            print("\n[通过] 所有表的列与建表脚本一致。")
            return 0

        if not missing_found and not statements:
            # 只有历史遗留的多列：这是「一致但有残留」，不是失败
            print("\n[通过] 没有缺列（仅有历史遗留的多余列，不影响运行）。")
            return 0

        print("\n[需要执行]")
        for stmt in statements:
            print(f"    {stmt};")

        if args.print_alter and not args.apply:
            print("\n（--print-alter：只打印，未执行）")
            return 0 if not missing_found else 1

        if not args.apply:
            print("\n（dry-run：未执行。确认无误后加 --apply；**先备份**）")
            return 1 if missing_found else 0

        print("\n[执行]")
        failed = 0
        with conn.cursor() as cursor:
            for stmt in statements:
                try:
                    cursor.execute(stmt)
                    print(f"    [通过] {stmt}")
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    print(f"    [失败] {stmt} -> {type(exc).__name__}: {exc}")
        if failed:
            print(f"\n有 {failed} 条失败，请人工处理。")
            return 1
        print("\n完成。建议再跑一次本脚本确认缺列已消失，然后重启网关。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
