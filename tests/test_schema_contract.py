"""表结构脚本的解析与「两个方言保持一致」的契约测试。

两件事在这里被钉死：

1. **解析器认得对**（`expected_columns` / `column_definitions`）。
   它们现在不只是工具用，还挂在启动时的漂移检测上 —— 解析错了会让检查失真。

2. **两份脚本必须等价**（`deploy/sql/01_gateway.sql` 与 `gateway/db/schema_sqlite.sql`）。
   同一个 `Database` 抽象吃两份脚本，任何一边加了表/加了列而另一边忘了改，
   表现就是「SQLite 上好好的、MySQL 上 500」，而且只在特定接口炸。
   这类问题本项目真踩过（`gw_api_key.remark` 在 MySQL 正式库里缺失，
   三个管理接口同时 500），所以值得用一条测试直接挡住。
"""

from __future__ import annotations

from pathlib import Path

from gateway.db import GATEWAY_SCHEMA, expected_columns

# 数据面 6 张 + 管理面 5 张
EXPECTED_TABLE_COUNT = 11


def read_sql(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_mysql_schema_parses_all_tables() -> None:
    tables = expected_columns(read_sql(GATEWAY_SCHEMA.mysql))
    assert len(tables) == EXPECTED_TABLE_COUNT, sorted(tables)
    assert "gw_api_key" in tables
    # 这两列是「漂移事故」的事主，必须出现在期望集合里，否则检测不出来
    assert "remark" in tables["gw_api_key"]
    assert "owner_id" in tables["gw_api_key"]
    # 索引/约束行不能被误当成列
    assert "PRIMARY" not in tables["gw_api_key"]
    assert all(not col.isupper() for cols in tables.values() for col in cols)


def test_sqlite_and_mysql_schemas_are_equivalent() -> None:
    """两个方言的表与列必须一一对应（顺序无关，集合必须相等）。"""
    mysql = {t: set(c) for t, c in expected_columns(read_sql(GATEWAY_SCHEMA.mysql)).items()}
    sqlite = {t: set(c) for t, c in expected_columns(read_sql(GATEWAY_SCHEMA.sqlite)).items()}

    assert set(mysql) == set(sqlite), (
        f"表不一致：仅 MySQL 有 {sorted(set(mysql) - set(sqlite))}，"
        f"仅 SQLite 有 {sorted(set(sqlite) - set(mysql))}"
    )
    for table in sorted(mysql):
        assert mysql[table] == sqlite[table], (
            f"{table} 列不一致：仅 MySQL 有 {sorted(mysql[table] - sqlite[table])}，"
            f"仅 SQLite 有 {sorted(sqlite[table] - mysql[table])}"
        )


def test_column_definitions_cover_every_column() -> None:
    """`column_definitions` 必须覆盖 `expected_columns` 的全部列。

    前者用于生成 `ALTER TABLE ... ADD COLUMN`。若某个列解析不出定义，
    补列语句就会退化成占位注释，`--apply` 会失败或补错 —— 所以这里直接断言。
    """
    from tools.mysql_schema_diff import column_definitions

    text = read_sql(GATEWAY_SCHEMA.mysql)
    names = expected_columns(text)
    defs = column_definitions(text)

    assert set(names) == set(defs)
    for table, columns in names.items():
        missing = [c for c in columns if c not in defs[table]]
        assert not missing, f"{table} 缺列定义：{missing}"
        for column in columns:
            definition = defs[table][column]
            assert definition.startswith(f"`{column}` "), definition
            assert len(definition) > len(column) + 3, definition
