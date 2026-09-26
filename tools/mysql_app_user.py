"""创建/更新网关的专用 MySQL 账号（最小权限），并当场验证权限边界。

用法（在 llm-gateway 目录）：

    set MYSQL_ROOT_PASSWORD=<管理员密码>
    python tools/mysql_app_user.py                      # 生成随机密码并创建
    python tools/mysql_app_user.py --password 'xxx'     # 指定密码（会覆盖旧密码）
    python tools/mysql_app_user.py --check              # 只检查现状，不做任何改动
    python tools/mysql_app_user.py --dry-run            # 只打印将执行的 SQL
    python tools/mysql_app_user.py --with-alter         # 额外授 ALTER（跑列变更迁移时用）
    python tools/mysql_app_user.py --write-env .env     # 顺带把 GW_MYSQL_* 写进 .env

**为什么要单独建账号，而不是继续用 root**：网关进程只要能连库，就等价于拿到了
整个 MySQL 实例的钥匙 —— 能读别的库（比如同一台机器上的业务库）、能 `DROP DATABASE`、
能建账号。一旦网关被攻破或配置写错（比如 `GW_MYSQL_DB` 少写一个字符），
损失边界是「整个实例」而不是「这一个库」。

**权限是怎么推出来的**（不凭感觉，逐条对应代码）：

    SELECT / INSERT / UPDATE / DELETE   11 张表的日常读写
    CREATE                              启动时 `init_schema` 跑 `CREATE TABLE IF NOT EXISTS`
                                        （`gateway/db/__init__.py::init_schema`）
    REFERENCES                          `gw_model` 有外键指向 `gw_provider`
                                        （`deploy/sql/01_gateway.sql` 的 fk_model_provider），
                                        没有这条会报 1142，而**表建不出来是启动失败**

**刻意不授的**（每条都有理由，不是省事）：

    ALTER       默认不授。只有「改表结构」的迁移才需要，那时显式加 --with-alter。
                预授等于让被攻破的网关能改表结构，而现在没有任何代码路径需要它。
    DROP        应用从不删表；删库/删表应该由人用管理员账号做。
    GRANT / CREATE USER / SUPER / FILE / PROCESS
                这些是「管理员能力」，与转发请求无关，授出去等于放弃隔离的意义。

脚本是**幂等**的：重复执行会把该账号重置成上面这套权限 + 指定密码
（先 REVOKE ALL 再 GRANT，所以手工加过的多余权限会被收回）。
加 `--write-env .env` 时，生成的密码只写进配置文件、**不在终端回显** ——
终端输出常被贴进工单与聊天记录，回显一次等于多泄漏一处。
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

DEFAULT_APP_USER = "llm_gw"
DEFAULT_DATABASE = "llm_gateway"
# 默认同时覆盖两种回环写法：TCP 连 127.0.0.1 时，MySQL 可能把来源解析成
# 'localhost' 也可能解析成 '127.0.0.1'（取决于 skip_name_resolve 与 hosts 文件）。
DEFAULT_HOSTS = ["127.0.0.1", "localhost"]

BASE_PRIVILEGES = ["SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "REFERENCES"]

failures: list[str] = []


def ok(message: str) -> None:
    print(f"  [通过] {message}")


def bad(message: str) -> None:
    failures.append(message)
    print(f"  [失败] {message}")


def warn(message: str) -> None:
    print(f"  [注意] {message}")


def quote_literal(value: str) -> str:
    """把字符串转成 MySQL 字符串字面量。

    `CREATE USER ... IDENTIFIED BY` 不支持占位符参数，只能拼字符串，
    所以必须自己转义：反斜杠与单引号。（自动生成的密码是 URL-safe 的
    `[A-Za-z0-9_-]`，天然不需要转义；这条是给用户手工传 --password 兜底的。）
    """
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def quote_ident(value: str) -> str:
    return "`" + value.replace("`", "``") + "`"


def connect(database: str | None, *, host: str, port: int, user: str, password: str):
    import pymysql

    return pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=10,
    )


def build_statements(
    *, app_user: str, password: str, hosts: list[str], database: str, privileges: list[str]
) -> list[str]:
    grant_list = ", ".join(privileges)
    statements: list[str] = []
    for host_pattern in hosts:
        account = f"{quote_literal(app_user)}@{quote_literal(host_pattern)}"
        # IF NOT EXISTS 不会改已有账号的密码，所以紧跟一条 ALTER USER 保证幂等 + 可轮换
        statements.append(f"CREATE USER IF NOT EXISTS {account} IDENTIFIED BY {quote_literal(password)}")
        statements.append(f"ALTER USER {account} IDENTIFIED BY {quote_literal(password)}")
        # 先收回全部权限：这样手工加过的多余权限会被清掉，脚本结果可预期
        statements.append(f"REVOKE ALL PRIVILEGES, GRANT OPTION FROM {account}")
        statements.append(
            f"GRANT {grant_list} ON {quote_ident(database)}.* TO {account}"
        )
    statements.append("FLUSH PRIVILEGES")
    return statements


def provision(
    *,
    admin_user: str,
    admin_password: str,
    host: str,
    port: int,
    app_user: str,
    password: str,
    hosts: list[str],
    database: str,
    with_alter: bool,
    dry_run: bool,
) -> bool:
    privileges = list(BASE_PRIVILEGES)
    if with_alter:
        privileges.append("ALTER")
    statements = build_statements(
        app_user=app_user, password=password, hosts=hosts, database=database, privileges=privileges
    )

    print("\n[将执行]")
    print(f"  账号        ：{app_user}@{'/'.join(hosts)}")
    print(f"  授权库      ：{database}.*")
    print(f"  权限        ：{', '.join(privileges)}")
    if not with_alter:
        print("  （未授 ALTER/DROP/GRANT/CREATE USER —— 见本脚本 docstring 的理由）")
    for stmt in statements:
        # 密码不回显，避免它出现在终端历史/截图里
        print(f"    {stmt.replace(quote_literal(password), '********')};")

    if dry_run:
        print("\n[dry-run] 未执行任何语句。")
        return True

    try:
        conn = connect(None, host=host, port=port, user=admin_user, password=admin_password)
    except Exception as exc:  # noqa: BLE001
        print(f"\n[连接] 管理员连接失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return False
    try:
        with conn.cursor() as cursor:
            for stmt in statements:
                try:
                    cursor.execute(stmt)
                except Exception as exc:  # noqa: BLE001
                    bad(f"语句失败：{stmt.split(' ON ')[0][:80]} …… -> {type(exc).__name__}: {exc}")
            if failures:
                return False
    finally:
        conn.close()
    ok(f"账号已就绪：{app_user}@{'/'.join(hosts)}")
    return True


def verify(
    *, host: str, port: int, app_user: str, password: str, database: str, expected: list[str]
) -> None:
    """用新账号连一次，逐条确认「该能做的能做、不该能做的做不了」。

    这一节是本脚本的核心价值：`GRANT` 写错了不会报错，只会在运行时某个
    罕见路径上炸（比如第一次建表时才发现缺 REFERENCES）。
    """
    print("\n[验证] 用新账号实测权限边界")
    try:
        conn = connect(database, host=host, port=port, user=app_user, password=password)
    except Exception as exc:  # noqa: BLE001
        bad(f"用 {app_user} 连接 {database} 失败：{type(exc).__name__}: {exc}")
        return

    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1")
            if cursor.fetchone()[0] == 1:
                ok("能连上目标库并执行 SELECT 1")

            cursor.execute("SHOW GRANTS FOR CURRENT_USER()")
            grants = [row[0] for row in cursor.fetchall()]
            print("  [信息] 实际授权：")
            for line in grants:
                print(f"         {line}")
            joined = " ".join(grants).upper()
            missing = [p for p in expected if p not in joined]
            if missing:
                bad(f"授权里缺少：{', '.join(missing)}")
            else:
                ok(f"必需权限齐全（{'/'.join(expected)}）")
            if "ALL PRIVILEGES" in joined:
                bad("授予了 ALL PRIVILEGES —— 与最小权限相悖，请复核")

            # 11 张表都要能读（表不存在时会是 1146，那也是「权限够但表没建」，区分对待）
            cursor.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = %s", (database,))
            table_count = cursor.fetchone()[0]
            if table_count:
                ok(f"能看到目标库的表（{table_count} 张）")
            else:
                warn("目标库现在没有表 —— 网关启动时会用该账号自己建（需 CREATE 权限）")

            # 边界 1：读不到别人家的库
            try:
                cursor.execute("SELECT COUNT(*) FROM mysql.user")
                bad("竟然能读 mysql.user —— 权限过大")
            except Exception as exc:  # noqa: BLE001
                if "denied" in str(exc).lower() or "1044" in str(exc) or "1142" in str(exc):
                    ok("读不到 mysql 库（跨库访问被拒）")
                else:
                    warn(f"读 mysql.user 的报错与预期不同：{exc}")

            # 边界 2：建不了库
            probe_db = f"{database}_privilege_probe"
            try:
                cursor.execute(f"CREATE DATABASE {quote_ident(probe_db)}")
                bad(f"竟然能 CREATE DATABASE {probe_db} —— 权限过大（请立刻手工删掉它）")
            except Exception as exc:  # noqa: BLE001
                if "denied" in str(exc).lower() or "1044" in str(exc):
                    ok("建不了新库（CREATE DATABASE 被拒）")
                else:
                    warn(f"CREATE DATABASE 的报错与预期不同：{exc}")

            # 边界 3：建不了账号（防提权）
            try:
                cursor.execute("CREATE USER 'llm_gw_privilege_probe'@'%' IDENTIFIED BY 'x'")
                bad("竟然能 CREATE USER —— 权限过大（请立刻手工删掉该账号）")
            except Exception as exc:  # noqa: BLE001
                if "denied" in str(exc).lower() or "1227" in str(exc) or "1044" in str(exc):
                    ok("建不了新账号（CREATE USER 被拒）")
                else:
                    warn(f"CREATE USER 的报错与预期不同：{exc}")
    finally:
        conn.close()


def check_only(*, admin_user: str, admin_password: str, host: str, port: int, app_user: str,
               database: str) -> None:
    """只读检查：账号是否存在、有哪些权限、目标库表数。不改任何东西。"""
    print("\n[检查] 现状（不做任何改动）")
    try:
        conn = connect(None, host=host, port=port, user=admin_user, password=admin_password)
    except Exception as exc:  # noqa: BLE001
        bad(f"管理员连接失败：{type(exc).__name__}: {exc}")
        return
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT user, host, plugin FROM mysql.user WHERE user = %s ORDER BY host", (app_user,)
            )
            rows = cursor.fetchall()
            if rows:
                for user, host_pattern, plugin in rows:
                    ok(f"账号存在：{user}@{host_pattern}（认证插件 {plugin}）")
                    cursor.execute(f"SHOW GRANTS FOR {quote_literal(user)}@{quote_literal(host_pattern)}")
                    for (line,) in cursor.fetchall():
                        print(f"         {line}")
            else:
                warn(f"账号 {app_user} 不存在 —— 运行本脚本（不加 --check）创建")

            cursor.execute(
                "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = %s", (database,)
            )
            print(f"  [信息] {database} 现有表数：{cursor.fetchone()[0]}")
    finally:
        conn.close()


def write_env(path: Path, *, host: str, port: int, user: str, password: str, database: str) -> None:
    """把 GW_MYSQL_* 写进 .env（已存在则就地替换这些键，其它内容保持不动）。

    只动这几个键：.env 里还有管理员密钥、采样率等配置，整体覆盖会把它们清掉。
    """
    wanted = {
        "GW_DB_BACKEND": "mysql",
        "GW_MYSQL_HOST": host,
        "GW_MYSQL_PORT": str(port),
        "GW_MYSQL_USER": user,
        "GW_MYSQL_PASSWORD": password,
        "GW_MYSQL_DB": database,
    }
    if not path.exists():
        example = ROOT / ".env.example"
        if not example.exists():
            raise SystemExit(f"{path} 不存在，且找不到 .env.example 作为模板")
        path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"  [通过] 已从 .env.example 生成 {path}")

    lines = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in wanted:
            out.append(f"{key}={wanted[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in wanted.items():
        if key not in seen:
            out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"  [通过] 已写入 {path}：{', '.join(sorted(wanted))}")


def main() -> int:
    parser = argparse.ArgumentParser(description="创建/更新网关专用 MySQL 账号（最小权限）")
    parser.add_argument("--host", default=os.environ.get("MYSQL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MYSQL_PORT", "3306")))
    parser.add_argument("--admin-user", default=os.environ.get("MYSQL_USER", "root"),
                        help="管理账号（默认 root），需要 CREATE USER / GRANT 权限")
    parser.add_argument("--admin-password", default=os.environ.get("MYSQL_ROOT_PASSWORD", ""))
    parser.add_argument("--app-user", default=DEFAULT_APP_USER)
    parser.add_argument("--password", default="", help="应用账号密码；留空则自动生成")
    parser.add_argument("--database", default=os.environ.get("GW_MYSQL_DB", DEFAULT_DATABASE))
    parser.add_argument("--host-pattern", action="append", default=None,
                        help=f"可重复；默认 {'/'.join(DEFAULT_HOSTS)}。远程库用 %")
    parser.add_argument("--with-alter", action="store_true", help="额外授予 ALTER（仅在跑列变更迁移时需要）")
    parser.add_argument("--check", action="store_true", help="只检查现状，不做任何改动")
    parser.add_argument("--dry-run", action="store_true", help="只打印将执行的 SQL")
    parser.add_argument("--write-env", default="", help="把 GW_MYSQL_* 写进该文件（如 .env）")
    args = parser.parse_args()

    if not args.admin_password:
        print("缺少管理员密码：用 --admin-password 或环境变量 MYSQL_ROOT_PASSWORD", file=sys.stderr)
        return 2

    hosts = args.host_pattern or list(DEFAULT_HOSTS)
    print("=" * 74)
    print("  MySQL 应用账号（最小权限）")
    print(f"  目标实例：{args.host}:{args.port}    库：{args.database}")
    print("=" * 74)

    if args.check:
        check_only(admin_user=args.admin_user, admin_password=args.admin_password,
                   host=args.host, port=args.port, app_user=args.app_user, database=args.database)
        return 1 if failures else 0

    password = args.password or secrets.token_urlsafe(24)
    generated = not args.password

    if not provision(
        admin_user=args.admin_user,
        admin_password=args.admin_password,
        host=args.host,
        port=args.port,
        app_user=args.app_user,
        password=password,
        hosts=hosts,
        database=args.database,
        with_alter=args.with_alter,
        dry_run=args.dry_run,
    ):
        print("\n" + "=" * 74)
        print("  失败，未完成。")
        for item in failures:
            print(f"    - {item}")
        print("=" * 74)
        return 1

    if args.dry_run:
        if generated:
            print(f"\n  （本次生成的密码：{password}）")
        return 0

    expected = list(BASE_PRIVILEGES) + (["ALTER"] if args.with_alter else [])
    verify(host=args.host, port=args.port, app_user=args.app_user, password=password,
           database=args.database, expected=expected)

    if args.write_env:
        print("\n[写入配置]")
        write_env(Path(args.write_env), host=args.host, port=args.port, user=args.app_user,
                  password=password, database=args.database)

    print("\n" + "=" * 74)
    if failures:
        print(f"  失败 {len(failures)} 项：")
        for item in failures:
            print(f"    - {item}")
        print("=" * 74)
        return 1

    print("  全部通过。")
    if generated and args.write_env:
        # 已经落到配置文件里了，就不再往终端回显 —— 终端输出常被贴进工单/聊天记录
        print(f"\n  生成的密码已写入 {args.write_env}（未在此回显）。")
        print("  请把它同时存进你的密码管理器：那份文件是明文，且是本机唯一的副本。")
    elif generated:
        print("\n  【请立刻保存这个密码 —— 只显示这一次】")
        print(f"    GW_MYSQL_USER={args.app_user}")
        print(f"    GW_MYSQL_PASSWORD={password}")
        print("\n  没有写到 .env 的话，下次要用同一密码请加 --password 重跑（会重置密码）。")
    print("  下一步：")
    print("    python tools/check_deploy_ready.py --try-mysql")
    print("    python tools/verify_gateway.py --mysql      # 用应用账号跑一遍端到端")
    print("=" * 74)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
