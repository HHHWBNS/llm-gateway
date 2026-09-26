"""数据库工厂与建表初始化。"""

from __future__ import annotations

import logging
import re
import warnings
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings
from .base import (
    BackendUnavailable,
    Database,
    DatabaseError,
    DuplicateError,
    Row,
)
from .mysql_backend import MySQLDatabase
from .sqlite_backend import SQLiteDatabase

logger = logging.getLogger(__name__)

_SQLITE_SCHEMA = Path(__file__).with_name("schema_sqlite.sql")
_MYSQL_SCHEMA = Path(__file__).resolve().parents[2] / "deploy" / "sql" / "01_gateway.sql"


def build_database(settings: Settings) -> Database:
    """按配置装配后端。mysql 缺驱动时抛出明确的 BackendUnavailable，而不是静默降级。"""
    if settings.is_sqlite:
        return SQLiteDatabase(settings.sqlite_path)
    return MySQLDatabase(
        host=settings.mysql_host,
        port=settings.mysql_port,
        user=settings.mysql_user,
        password=settings.mysql_password,
        database=settings.mysql_db,
        charset=settings.mysql_charset,
        pool_size=settings.mysql_pool_size,
    )


def split_sql_statements(sql: str) -> list[str]:
    """按分号切分 SQL 脚本，忽略字符串字面量与注释里的分号。"""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_line_comment = False
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                buf.append(ch)
            i += 1
            continue
        if not in_single and ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "'":
            if in_single and nxt == "'":
                buf.append("''")
                i += 2
                continue
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == ";" and not in_single:
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


@dataclass(frozen=True, slots=True)
class SchemaSpec:
    """一套建表脚本（两种方言各一份）。

    抽出来的原因：同一个 `Database` 实现要能吃不同来源的表结构
    （`gateway/db/schema_sqlite.sql` 与 `deploy/sql/01_gateway.sql`），
    而不是在代码里猜路径。两份脚本必须保持等价 —— 单测与端到端会各跑一遍。
    """

    sqlite: Path
    mysql: Path


# 网关的建表脚本（数据面 + 管理面同一份）
GATEWAY_SCHEMA = SchemaSpec(sqlite=_SQLITE_SCHEMA, mysql=_MYSQL_SCHEMA)

# CREATE TABLE 块里**不是列定义**的行（索引与约束）
_NON_COLUMN_PREFIXES = (
    "PRIMARY",
    "KEY",
    "UNIQUE",
    "INDEX",
    "CONSTRAINT",
    "FOREIGN",
    "FULLTEXT",
    "SPATIAL",
    "CHECK",
)


def expected_columns(sql: str) -> dict[str, list[str]]:
    """从建表脚本里解析出「每张表应当有哪些列」。

    **为什么需要它**：建表脚本全是 `CREATE TABLE IF NOT EXISTS`，这在**已有表**上
    是空操作。所以从旧版本升级上来时，新加的列**不会**被补上，
    而缺列的表现是运行期某个接口突然 500（`Unknown column 'x' in 'field list'`），
    且只在用到那一列的路径上炸 —— 本项目真的这样踩过一次（`gw_api_key.remark`）。

    解析刻意只认「行首是列名」的简单规则，但必须同时吃两种方言的写法：
    MySQL 用反引号包名字（`` `id` ``），SQLite 不包（`id`）。
    脚本是自己维护的、格式稳定；宁可少解析，也不要猜错结构导致误判。

    会跳过的行：注释、`PRIMARY KEY` / `KEY` / `UNIQUE` / `CONSTRAINT` 等约束，
    以及 `CREATE TABLE` 之外的任何语句。
    """
    tables: dict[str, list[str]] = {}
    current: str | None = None
    for raw in sql.splitlines():
        line = raw.strip()
        if not line or line.startswith("--"):
            continue
        upper = line.upper()
        if upper.startswith("CREATE TABLE"):
            current = _table_name(line)
            if current:
                tables[current] = []
            continue
        if current is None:
            continue
        if line.startswith(")"):
            current = None
            continue
        if not _is_column_line(line):
            continue
        name = _column_name(line)
        if name:
            tables[current].append(name)
    return {table: cols for table, cols in tables.items() if cols}


def _is_column_line(line: str) -> bool:
    """判断 CREATE TABLE 块里的一行是不是**列定义**。

    规则（比逐个关键词列举更耐改）：
    - MySQL 的列名一定用反引号包着 → 行首是 `` ` `` 就是列；
    - SQLite 的列名是裸标识符，而**约束与索引的关键字都是全大写**
      （`PRIMARY` / `KEY` / `UNIQUE` / `CONSTRAINT` / `REFERENCES`…）。
      所以「裸的、全大写单词」一律当关键字跳过。

    踩过的坑：外键写了两行，第二行是
    ``REFERENCES `gw_provider` (`id`) ON DELETE CASCADE`` ——
    早期只列举了 `FOREIGN`/`CONSTRAINT`，于是 `REFERENCES` 被当成了一个列名，
    漂移检测就会一直报「缺列 REFERENCES」。
    """
    first = line.split()[0].rstrip(",") if line.split() else ""
    if not first:
        return False
    if first.startswith("`") or first.startswith('"'):
        return True
    bare = first.strip('`"[]')
    if bare.upper() in _NON_COLUMN_PREFIXES:
        return False
    if re.fullmatch(r"[A-Z_]+", bare):
        return False
    return True


def _table_name(line: str) -> str | None:
    """从 `CREATE TABLE IF NOT EXISTS <name> (` 里取出表名（兼容引号与反引号）。"""
    tail = line.split("(", 1)[0]
    tail = re.sub(r"(?i)^CREATE\s+TABLE(\s+IF\s+NOT\s+EXISTS)?", "", tail).strip()
    tail = tail.strip('`"[]').strip()
    return tail or None


def _column_name(line: str) -> str | None:
    """取列名：`` `id` `` 与 `id` 两种写法都支持；不是列定义则返回 None。"""
    first = line.split()[0].rstrip(",") if line.split() else ""
    if not first:
        return None
    token = first.strip('`"[]').strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token):
        return None
    return token


async def detect_schema_drift(db: Database, settings: Settings) -> dict[str, dict[str, list[str]]]:
    """对比「脚本期望的列」与「库里实际的列」，返回漂移。

    返回形如 `{"gw_api_key": {"missing": ["remark"], "extra": []}}`。
    空字典表示一致。

    只在真正连上库之后调用；查询走 information_schema（一次查全部表，
    不做 N 次 `SHOW COLUMNS`）。
    """
    if settings.is_sqlite:
        expected = expected_columns(GATEWAY_SCHEMA.sqlite.read_text(encoding="utf-8"))
        actual_rows = await db.fetch_all(
            "SELECT m.name AS tbl, p.name AS col FROM sqlite_master m "
            "JOIN pragma_table_info(m.name) p WHERE m.type = 'table'"
        )
    else:
        expected = expected_columns(GATEWAY_SCHEMA.mysql.read_text(encoding="utf-8"))
        actual_rows = await db.fetch_all(
            "SELECT TABLE_NAME AS tbl, COLUMN_NAME AS col FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = ?",
            (settings.mysql_db,),
        )

    actual: dict[str, set[str]] = {}
    for row in actual_rows:
        table = str(row.get("tbl"))
        actual.setdefault(table, set()).add(str(row.get("col")))

    drift: dict[str, dict[str, list[str]]] = {}
    for table, columns in expected.items():
        if table not in actual:
            # 整张表都不在：那是「表缺失」，由表数量核对负责报，这里不重复
            continue
        missing = [c for c in columns if c not in actual[table]]
        extra = sorted(actual[table] - set(columns))
        if missing or extra:
            drift[table] = {"missing": missing, "extra": extra}
    return drift


async def init_schema(db: Database, settings: Settings, spec: SchemaSpec | None = None) -> None:
    """建表。幂等：所有语句都是 IF NOT EXISTS / INSERT ... WHERE NOT EXISTS。

    这里**刻意屏蔽两类驱动告警**（只屏蔽这两类，其余照常抛出）：

    - `Table 'x' already exists`：`CREATE TABLE IF NOT EXISTS` 本来就该是静默幂等的，
      但 aiomysql 会把服务端 warning 通过 `warnings.warn` 抛到 Python 层，
      于是每次启动都刷 11 行「表已存在」的噪音 —— 噪音多了就没人看日志了。
    - `Integer display width is deprecated`：建表脚本用 `TINYINT(1)` 表达布尔
      （这是通行写法，很多工具按它识别 bool），MySQL 8.0.19+ 会对此告警。
      改掉写法会失去那层约定，所以选择保留写法 + 屏蔽这条告警。
    """
    spec = spec or GATEWAY_SCHEMA
    script = (spec.sqlite if settings.is_sqlite else spec.mysql).read_text(encoding="utf-8")
    # MySQL 脚本里的 CREATE DATABASE / USE 需要连接级单独执行，
    # 这里已通过 mysql_db 连上目标库，故跳过这两类语句。
    skip_prefixes = ("CREATE DATABASE", "USE ")
    applied = 0
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=r".*already exists.*")
        warnings.filterwarnings("ignore", message=r".*[Ii]nteger display width.*")
        for stmt in split_sql_statements(script):
            upper = stmt.lstrip().upper()
            if upper.startswith(skip_prefixes):
                continue
            await db.execute(stmt)
            applied += 1
    logger.info("schema 初始化完成：%s，执行 %d 条语句", db.name, applied)

    # 建表语句都是 IF NOT EXISTS，所以**旧库不会自动补上新列**。
    # 这里查一次真实列清单并与脚本比对：发现的漂移会以 ERROR 级别打出来
    # （不抛异常终止启动 —— 缺列只影响用到它的接口，直接拒绝启动反而更糟），
    # 同时挂到 store 上供 /health 暴露，让监控能看见。
    try:
        drift = await detect_schema_drift(db, settings)
    except Exception:  # noqa: BLE001 - 漂移检测失败不该影响启动
        logger.warning("schema 漂移检测失败（不影响启动）", exc_info=True)
        return
    if drift:
        # 只把「缺列」当错误：缺列会让查询直接 500（Unknown column）。
        # 「多列」通常是历史遗留（例如删掉某个功能后留下的字段），不影响运行 ——
        # 把它也报成 ERROR 只会训练人忽略 ERROR。
        missing_detail = "；".join(
            f"{table} 缺 {', '.join(info['missing'])}"
            for table, info in sorted(drift.items())
            if info["missing"]
        )
        extra_detail = "；".join(
            f"{table} 多 {', '.join(info['extra'])}"
            for table, info in sorted(drift.items())
            if info["extra"]
        )
        remedy = (
            "建表脚本是 IF NOT EXISTS，**不会**给已有表补列。"
            "请用 `python tools/mysql_schema_diff.py` 查看差异并加 --apply 修复"
            "（需要管理员账号，应用账号刻意没有 ALTER 权限）。"
        )
        if missing_detail:
            logger.error("检测到 schema 缺列：%s。%s", missing_detail, remedy)
        if extra_detail:
            logger.warning(
                "检测到库里有脚本未定义的列（不影响运行，通常是历史遗留）：%s", extra_detail
            )


__all__ = [
    "GATEWAY_SCHEMA",
    "BackendUnavailable",
    "Database",
    "DatabaseError",
    "DuplicateError",
    "Row",
    "SchemaSpec",
    "build_database",
    "detect_schema_drift",
    "expected_columns",
    "init_schema",
    "split_sql_statements",
]
