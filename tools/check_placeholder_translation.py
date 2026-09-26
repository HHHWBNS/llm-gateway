"""占位符翻译的边界用例（SQLite 上暴露不出来，必须单独测）。

跑法：
    python tools/check_placeholder_translation.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from gateway.db.base import to_percent_placeholders  # noqa: E402

# (输入, 期望输出, 说明)
CASES: list[tuple[str, str, str]] = [
    (
        "SELECT * FROM gw_model WHERE model_name = ? AND enabled = ?",
        "SELECT * FROM gw_model WHERE model_name = %s AND enabled = %s",
        "普通占位符",
    ),
    (
        "SELECT id FROM t WHERE a = ? LIMIT 1",
        "SELECT id FROM t WHERE a = %s LIMIT 1",
        "单个占位符",
    ),
    (
        "SELECT '?' AS q FROM t WHERE a = ?",
        "SELECT '?' AS q FROM t WHERE a = %s",
        "单引号字面量内的 ? 不动",
    ),
    (
        "SELECT 'it''s ?' AS s FROM t WHERE a = ?",
        "SELECT 'it''s ?' AS s FROM t WHERE a = %s",
        "单引号转义（''）内的 ? 不动",
    ),
    (
        'SELECT "x?y" AS s FROM t WHERE a = ?',
        'SELECT "x?y" AS s FROM t WHERE a = %s',
        "双引号内的 ? 不动（MySQL 上曾误替换为 %s）",
    ),
    (
        'SELECT "co""l?umn" AS s FROM t WHERE a = ?',
        'SELECT "co""l?umn" AS s FROM t WHERE a = %s',
        "双引号转义（\"\"）内的 ? 不动",
    ),
    (
        "SELECT `weird?col` FROM t WHERE a = ?",
        "SELECT `weird?col` FROM t WHERE a = %s",
        "反引号标识符内的 ? 不动",
    ),
    (
        "SELECT a FROM t WHERE a = ? -- 这里写个 ? 注释\nAND b = ?",
        "SELECT a FROM t WHERE a = %s -- 这里写个 ? 注释\nAND b = %s",
        "行注释内的 ? 不动",
    ),
    (
        "SELECT a FROM t WHERE name LIKE ? AND b = ?",
        "SELECT a FROM t WHERE name LIKE %s AND b = %s",
        "LIKE 的占位符正常替换",
    ),
    (
        "UPDATE t SET a = ? WHERE b = ?",
        "UPDATE t SET a = %s WHERE b = %s",
        "UPDATE 语句",
    ),
    (
        "INSERT INTO t (a, b) VALUES (?, ?)",
        "INSERT INTO t (a, b) VALUES (%s, %s)",
        "INSERT 语句",
    ),
    (
        "SELECT '未闭合的单引号 ? 后面还有 ?",
        "SELECT '未闭合的单引号 ? 后面还有 ?",
        "未闭合引号：整段按字面量处理，不做任何替换（错误留给数据库报，好过改坏 SQL）",
    ),
    ("SELECT 1", "SELECT 1", "没有占位符时不改动"),
    ("", "", "空串"),
]


def main() -> int:
    failed = 0
    for src, want, note in CASES:
        got = to_percent_placeholders(src)
        if got == want:
            print(f"  [通过] {note}")
        else:
            failed += 1
            print(f"  [失败] {note}")
            print(f"         输入: {src!r}")
            print(f"         期望: {want!r}")
            print(f"         实际: {got!r}")
    print()
    print(f"共 {len(CASES)} 项，失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
