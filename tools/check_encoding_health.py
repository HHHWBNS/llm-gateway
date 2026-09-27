"""核对文档与代码文件的编码健康度（避免 PowerShell 文本管线造成的静默损坏）。

检查：
  · 能以 UTF-8 解码（否则是编码被写坏）
  · 没有替换字符 U+FFFD
  · 没有典型 mojibake 痕迹（UTF-8 被按 GBK 解码后的特征序列）
  · 含中文（对应当含中文的文件）
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

# 应含中文的文件（文档、含中文注释的源码、示例配置）
MUST_HAVE_CHINESE = [
    "README.md",
    "docs/checklists/部署上线.md",
    "docs/checklists/改动自检.md",
    "docs/checklists/README.md",
    "docs/adr/README.md",
    "docs/adr/0001-数据层默认-sqlite-可切-mysql.md",
    "docs/adr/0005-sse-原样透传契约.md",
    "docs/KNOWN-GAPS.md",
    ".env.example",
    "gateway/core/sse.py",
    "gateway/core/router.py",
    "gateway/store/logs.py",
    "gateway/api/admin_common.py",
    "gateway/api/routers/admin_monitoring.py",
    "web/src/views/DashboardView.vue",
]

# 纯 ASCII 或允许无中文的文件（脚本、SQL、前端配置）
OTHER = [
    "requirements.txt",
    ".gitignore",
    "web/package.json",
    "web/vite.config.ts",
    "deploy/sql/01_gateway.sql",
    "tools/mysql_setup.py",
    "tools/verify_gateway.py",
    "tools/check_deploy_ready.py",
    "tools/check_placeholder_translation.py",
    "tools/mysql_cleanup.py",
]

MOJIBAKE_TOKENS = ("缃戝叧", "閿", "缂冩", "锛堜", "鑾峰彇", "鏂囨。")

# 注意：本文件自身不列入检查列表 —— 它的 MOJIBAKE_TOKENS 常量里**就是**这些乱码串，
# 列进来会被自己判成 mojibake（踩过一次）。


def check(relative: str, *, expect_chinese: bool) -> bool:
    path = ROOT / relative
    if not path.exists():
        print(f"  [缺失] {relative}")
        return False
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(f"  [编码错误] {relative}: {exc}")
        return False
    replaced = text.count("\ufffd")
    mojibake = [t for t in MOJIBAKE_TOKENS if t in text]
    has_chinese = any("\u4e00" <= ch <= "\u9fff" for ch in text)
    problems = []
    if replaced:
        problems.append(f"替换字符 {replaced} 处")
    if mojibake:
        problems.append(f"mojibake 痕迹 {mojibake}")
    if expect_chinese and not has_chinese:
        problems.append("应含中文但没有")
    if problems:
        print(f"  [异常] {relative}: {'; '.join(problems)}")
        return False
    print(f"  [正常] {relative}  ({len(text.splitlines())} 行)")
    return True


def check_batch_files_are_ascii() -> bool:
    """`.cmd` / `.bat` 必须是纯 ASCII。

    **这不是洁癖，是 Windows 的真实约束**：cmd.exe 按 **OEM 代码页**
    （zh-CN 上是 936/GBK）逐行解析批处理文件。UTF-8 的一个汉字是 3 字节，
    按 GBK 解码时这些字节可能落成 `&` `|` `>` `<` 之类的 ASCII 字符，
    把命令行从中间劈开 —— 表现是 `'启动网关与控制台' is not recognized as an
    internal or external command` 这类「明明写在 echo 里却被当命令执行」的怪错。

    本项目踩过一次：`scripts/start-all.cmd` 与 `check-all.cmd` 用了 UTF-8 中文注释，
    直接跑不起来（而且因为一直没人跑过，没被发现）。`chcp 65001` 在输出被重定向时
    反而更容易崩，所以正确做法是**批处理里不写非 ASCII**，中文说明放 README/docs。
    """
    problems: list[str] = []
    checked = 0
    for path in sorted(ROOT.rglob("*.cmd")) + sorted(ROOT.rglob("*.bat")):
        if any(part in ("node_modules", ".venv", "__pycache__") for part in path.parts):
            continue
        checked += 1
        raw = path.read_bytes()
        bad = [(i, b) for i, b in enumerate(raw) if b > 0x7F]
        if bad:
            preview = "".join(chr(b) if b < 0x80 else "?" for _, b in bad[:8])
            problems.append(f"{path.relative_to(ROOT)}（{len(bad)} 个非 ASCII 字节，如 {preview!r}）")
    if problems:
        for item in problems:
            print(f"  [异常] {item}")
        print("        批处理必须纯 ASCII：cmd.exe 用 OEM 代码页解析，非 ASCII 字节会劈开命令行。")
        print("        把中文说明移到 README.md / docs/，或改用 .ps1 / .sh。")
        return False
    print(f"  [正常] 批处理文件共 {checked} 个，均为纯 ASCII")
    return True


def main() -> int:
    print("应含中文的文件：")
    failed = 0
    for item in MUST_HAVE_CHINESE:
        if not check(item, expect_chinese=True):
            failed += 1
    print("\n其他文件：")
    for item in OTHER:
        if not check(item, expect_chinese=False):
            failed += 1
    print("\n批处理文件（必须纯 ASCII）：")
    if not check_batch_files_are_ascii():
        failed += 1
    print()
    print(f"共检查 {len(MUST_HAVE_CHINESE) + len(OTHER)} 个文件 + 批处理，异常 {failed} 个")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
