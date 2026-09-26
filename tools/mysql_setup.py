"""MySQL 建库建表 + 方言复核。

用法（在 llm-gateway 目录）：

    set MYSQL_ROOT_PASSWORD=...
    python tools/mysql_setup.py                          # 建正式库并建表 + 方言复核
    python tools/mysql_setup.py --gateway-db llm_gateway_dev
    python tools/mysql_setup.py --prepare-test           # 另建 <库名>_test 供验证脚本用

现在只有**一个库、一份表结构脚本**：

    数据面 gw_*     转发一个请求需要读的东西 + 旁路产出的原始事实
    管理面 ctrl_*   管理员与 RBAC、操作审计、账单聚合、告警

两者同库是刻意选择（单机中小规模：改一个字段只动一处）。
将来若要多实例或「管理凭据与数据面物理隔离」，拆分点就是 `ctrl_*` 这一组表。

它做四件事：

1. **建库**（`utf8mb4` / `utf8mb4_0900_ai_ci`）；
2. **执行表结构脚本**，用与运行时**完全相同**的 `split_sql_statements` 切分 ——
   避免「手工用客户端跑通了、代码里跑不通」这种假通过；
3. **核对表数量与表名**（**一个库 11 张**：数据面 gw_* 6 张 + 管理面 ctrl_* 5 张，
   见 `EXPECTED_TABLES`）；
4. **方言复核**：SQLite 与 MySQL 有差异的点逐个实测 —— 这些在 SQLite 上永不暴露。

注意：建表语句都是 `CREATE TABLE IF NOT EXISTS`，所以在**已有旧版库**上重跑这个脚本
等于「增量补齐缺少的表」，不会清空数据。真要清空请显式加 `--recreate`。

密码通过 `--password` 或环境变量 `MYSQL_ROOT_PASSWORD` 传入，不写进代码。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from gateway.db import split_sql_statements  # noqa: E402

DEFAULT_GATEWAY_DB = "llm_gateway"
TEST_SUFFIX = "_test"

CHARSET = "utf8mb4"
COLLATION = "utf8mb4_0900_ai_ci"

SCHEMA_SQL = ROOT / "deploy" / "sql" / "01_gateway.sql"

EXPECTED_TABLES = [
    # 数据面
    "gw_provider",
    "gw_model",
    "gw_api_key",
    "gw_request_log",
    "gw_conversation_log",
    "gw_config_version",
    # 管理面
    "ctrl_admin_user",
    "ctrl_admin_audit",
    "ctrl_billing_daily",
    "ctrl_alert_rule",
    "ctrl_alert_event",
]

failures: list[str] = []


def ok(message: str) -> None:
    print(f"  [通过] {message}")


def bad(message: str) -> None:
    failures.append(message)
    print(f"  [失败] {message}")


def warn(message: str) -> None:
    print(f"  [注意] {message}")


def connect(database: str | None, *, host: str, port: int, user: str, password: str):
    """连接 MySQL。`database=None` 用于建库。

    必须显式传 host/port，**不要传 DSN 字符串** —— PyMySQL 对
    `user:pass@host/db` 形式会先做 DNS SRV 查询，在无 SRV 记录的环境里会额外失败一次。
    """
    import pymysql

    return pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        charset=CHARSET,
        autocommit=True,
        connect_timeout=10,
    )


def create_database(
    name: str, *, host: str, port: int, user: str, password: str, drop_first: bool = False
) -> None:
    conn = connect(None, host=host, port=port, user=user, password=password)
    try:
        with conn.cursor() as cursor:
            if drop_first:
                cursor.execute(f"DROP DATABASE IF EXISTS `{name}`")
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{name}` "
                f"DEFAULT CHARACTER SET {CHARSET} DEFAULT COLLATE {COLLATION}"
            )
    finally:
        conn.close()
    print(f"  [通过] 库就绪：{name}{'（已先删除重建）' if drop_first else ''}")


def apply_schema(database: str, *, host: str, port: int, user: str, password: str) -> None:
    """把表结构脚本应用到指定库。

    脚本里**不含** `CREATE DATABASE` / `USE`（库名由这里决定），
    这样同一份脚本能用于正式库、测试库、任意多套环境。
    """
    statements = split_sql_statements(SCHEMA_SQL.read_text(encoding="utf-8"))
    conn = connect(database, host=host, port=port, user=user, password=password)
    applied = 0
    try:
        with conn.cursor() as cursor:
            for raw in statements:
                stmt = raw.strip()
                if not stmt:
                    continue
                try:
                    cursor.execute(stmt)
                    applied += 1
                except Exception as exc:  # noqa: BLE001
                    head = " ".join(stmt.split())[:110]
                    bad(f"语句失败：{head} …… -> {type(exc).__name__}: {exc}")
    finally:
        conn.close()
    print(f"  [通过] {SCHEMA_SQL.name} → {database}：执行 {applied} 条")


def check_tables(database: str, *, host: str, port: int, user: str, password: str) -> None:
    print("\n[核对] 表数量与表名")
    try:
        conn = connect(database, host=host, port=port, user=user, password=password)
    except Exception as exc:  # noqa: BLE001
        bad(f"{database} 连接失败：{type(exc).__name__}: {exc}")
        return
    try:
        with conn.cursor() as cursor:
            cursor.execute("SHOW TABLES")
            found = {row[0] for row in cursor.fetchall()}
    finally:
        conn.close()
    missing = [name for name in EXPECTED_TABLES if name not in found]
    extra = sorted(found - set(EXPECTED_TABLES))
    if missing:
        bad(f"{database}：缺表 {missing}")
    elif extra:
        warn(f"{database}：表数 {len(found)}，除预期 {len(EXPECTED_TABLES)} 张外还有 {extra}")
    else:
        ok(f"{database}：{len(found)} 张表齐全（数据面 6 + 管理面 5）")


def check_dialect(database: str, *, host: str, port: int, user: str, password: str) -> None:
    """MySQL 方言复核：这些点在 SQLite 上永远不会暴露。"""
    print("\n[复核] MySQL 方言差异（SQLite 上无法暴露的几处）")
    conn = connect(database, host=host, port=port, user=user, password=password)
    try:
        with conn.cursor() as cursor:
            # 1) INSERT IGNORE：审计幂等写入用（SQLite 是 INSERT OR IGNORE）
            cursor.execute("CREATE TEMPORARY TABLE _probe_ignore (id INT PRIMARY KEY, v VARCHAR(8))")
            cursor.execute("INSERT IGNORE INTO _probe_ignore (id, v) VALUES (1, 'a')")
            cursor.execute("INSERT IGNORE INTO _probe_ignore (id, v) VALUES (1, 'b')")
            cursor.execute("SELECT COUNT(*) FROM _probe_ignore")
            count = cursor.fetchone()[0]
            if count == 1:
                ok("INSERT IGNORE 生效（冲突被忽略）")
            else:
                bad(f"INSERT IGNORE 行为异常：重复插入后存在 {count} 行")

            # 2) 占位符翻译（详细边界见 tools/check_placeholder_translation.py）
            from gateway.db.base import to_percent_placeholders

            samples = [
                ("SELECT a FROM t WHERE a = ?", "SELECT a FROM t WHERE a = %s"),
                ("SELECT '?' AS q FROM t WHERE a = ?", "SELECT '?' AS q FROM t WHERE a = %s"),
                ('SELECT "x?y" AS s FROM t WHERE a = ?', 'SELECT "x?y" AS s FROM t WHERE a = %s'),
                ("SELECT `c?d` FROM t WHERE a = ?", "SELECT `c?d` FROM t WHERE a = %s"),
            ]
            if all(to_percent_placeholders(src) == want for src, want in samples):
                ok("占位符 ? → %s 翻译正确（引号内的 ? 未被误替换）")
            else:
                bad("占位符翻译仍有错误，跑 tools/check_placeholder_translation.py 看细节")

            # 3) 列被指定两次会被报错（SQLite 静默容忍 —— 我们踩过这个坑）
            cursor.execute("CREATE TEMPORARY TABLE _probe_dup (id INT PRIMARY KEY, v VARCHAR(8))")
            try:
                cursor.execute("INSERT INTO _probe_dup (id, v, id) VALUES (1, 'a', 2)")
                warn("MySQL 容忍了重复列名（预期会报 1110），请复核 db 层拼 SQL 的逻辑")
            except Exception as exc:  # noqa: BLE001
                if "1110" in str(exc) or "specified twice" in str(exc):
                    ok("重复列名被 MySQL 拒绝（1110）—— SQLite 会静默容忍，所以这条只能在这里验")
                else:
                    bad(f"重复列名报错信息与预期不符：{exc}")

            # 4) DATETIME(3) 毫秒精度
            cursor.execute(
                "CREATE TEMPORARY TABLE _probe_dt (id INT AUTO_INCREMENT PRIMARY KEY, "
                "ts DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3))"
            )
            cursor.execute("INSERT INTO _probe_dt () VALUES ()")
            cursor.execute("SELECT ts FROM _probe_dt")
            ts_value = cursor.fetchone()[0]
            if getattr(ts_value, "microsecond", 0) > 0:
                ok(f"DATETIME(3) 保留毫秒：{ts_value}")
            else:
                warn(f"DATETIME(3) 毫秒为 0：{ts_value}")

            # 5) 驱动返回的是 datetime 对象（不是字符串）—— 这正是当初登录 500 的根因
            cursor.execute(
                "CREATE TEMPORARY TABLE _probe_type (id INT AUTO_INCREMENT PRIMARY KEY, "
                "ts DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            cursor.execute("INSERT INTO _probe_type () VALUES ()")
            cursor.execute("SELECT ts FROM _probe_type")
            raw_ts = cursor.fetchone()[0]
            from gateway.store.common import as_text

            if not isinstance(raw_ts, str) and as_text(raw_ts) is not None:
                ok(f"时间列返回 {type(raw_ts).__name__}，as_text() 能归一成文本（仓储层出口统一处理）")
            else:
                warn(f"时间列返回类型为 {type(raw_ts).__name__}，请确认 as_text() 路径")

            # 6) JSON 列返回类型
            cursor.execute("CREATE TEMPORARY TABLE _probe_json (id INT PRIMARY KEY, j JSON)")
            cursor.execute("INSERT INTO _probe_json (id, j) VALUES (1, %s)", ('["a","b"]',))
            cursor.execute("SELECT j FROM _probe_json WHERE id = 1")
            raw_json = cursor.fetchone()[0]
            from gateway.store.common import load_json

            parsed = load_json(raw_json, None)
            if parsed == ["a", "b"]:
                ok(f"JSON 列读取正常：驱动返回 {type(raw_json).__name__}，load_json 解出 {parsed}")
            else:
                bad(f"JSON 列解析失败：raw={raw_json!r} -> {parsed!r}")

            # 7) 排序规则与唯一键大小写
            cursor.execute("SELECT @@character_set_database, @@collation_database")
            charset, collation = cursor.fetchone()
            cursor.execute("CREATE TEMPORARY TABLE _probe_case (trace_id CHAR(32) NOT NULL UNIQUE)")
            cursor.execute("INSERT INTO _probe_case (trace_id) VALUES (%s)", ("a" * 32,))
            case_insensitive = False
            try:
                cursor.execute("INSERT INTO _probe_case (trace_id) VALUES (%s)", ("A" * 32,))
            except Exception as exc:  # noqa: BLE001
                case_insensitive = "Duplicate" in str(exc) or "1062" in str(exc)
            if case_insensitive:
                ok(f"trace_id 唯一键大小写不敏感（{collation}）—— 与用法一致（trace_id 恒为小写十六进制）")
            else:
                warn(f"trace_id 唯一键大小写敏感（{collation}）：本项目 trace_id 恒为小写，不受影响")
            if charset and "utf8mb4" in str(charset):
                ok(f"库字符集 {charset} / 排序规则 {collation}")
            else:
                warn(f"库字符集为 {charset}，预期 utf8mb4")
    finally:
        conn.close()


def provision(
    *,
    gateway_db: str,
    host: str,
    port: int,
    user: str,
    password: str,
    recreate: bool = False,
) -> None:
    """建库 + 建表（供本工具与验证脚本复用）。"""
    create_database(gateway_db, host=host, port=port, user=user, password=password, drop_first=recreate)
    apply_schema(gateway_db, host=host, port=port, user=user, password=password)


def main() -> int:
    parser = argparse.ArgumentParser(description="MySQL 建库建表 + 方言复核")
    parser.add_argument("--host", default=os.environ.get("MYSQL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MYSQL_PORT", "3306")))
    parser.add_argument("--user", default=os.environ.get("MYSQL_USER", "root"))
    parser.add_argument("--password", default=os.environ.get("MYSQL_ROOT_PASSWORD", ""))
    parser.add_argument("--gateway-db", default=DEFAULT_GATEWAY_DB)
    parser.add_argument(
        "--prepare-test",
        action="store_true",
        help=f"另建测试库（<库名>{TEST_SUFFIX}）并重建，供 verify_gateway.py --mysql 使用",
    )
    parser.add_argument("--recreate", action="store_true", help="先 DROP 再建（**清空数据**）")
    parser.add_argument("--skip-dialect", action="store_true", help="只建库建表，不做方言复核")
    args = parser.parse_args()

    if not args.password:
        print("缺少密码：用 --password 或环境变量 MYSQL_ROOT_PASSWORD 传入", file=sys.stderr)
        return 2

    database = args.gateway_db + (TEST_SUFFIX if args.prepare_test else "")
    recreate = args.recreate or args.prepare_test  # 测试库每次重建，保证干净

    print("=" * 74)
    print("  MySQL 建库建表" + ("（测试库）" if args.prepare_test else ""))
    print(f"  目标：{args.user}@{args.host}:{args.port}    库：{database}")
    print("=" * 74)

    try:
        conn = connect(None, host=args.host, port=args.port, user=args.user, password=args.password)
        with conn.cursor() as cursor:
            cursor.execute("SELECT VERSION(), @@default_authentication_plugin")
            version, plugin = cursor.fetchone()
        conn.close()
        print(f"\n[连接] 成功：MySQL {version}，默认认证插件 {plugin}")
    except Exception as exc:  # noqa: BLE001
        print(f"\n[连接] 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print("\n[建库建表]")
    provision(
        gateway_db=database,
        host=args.host,
        port=args.port,
        user=args.user,
        password=args.password,
        recreate=recreate,
    )

    check_tables(database, host=args.host, port=args.port, user=args.user, password=args.password)

    if not args.skip_dialect:
        check_dialect(database, host=args.host, port=args.port, user=args.user, password=args.password)

    print("\n" + "=" * 74)
    if failures:
        print(f"  失败 {len(failures)} 项：")
        for item in failures:
            print(f"    - {item}")
    else:
        print("  全部通过。")
        if args.prepare_test:
            print("  测试库已就绪，下一步：python tools/verify_gateway.py --mysql")
        else:
            print("  下一步：")
            print("    python tools/check_deploy_ready.py --try-mysql")
            print("    python tools/verify_gateway.py --mysql")
    print("=" * 74)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
