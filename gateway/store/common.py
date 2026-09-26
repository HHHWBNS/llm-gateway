"""仓储层公共工具：时间口径、JSON 列编解码、分页。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

# 全库统一 UTC 存储；对外展示由前端按本地时区渲染
UTC = timezone.utc

SQLITE_TS = "%Y-%m-%d %H:%M:%S"


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None) -> str | None:
    """写入库的时间格式：UTC naive 字符串，两种后端都能比较。"""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.strftime(SQLITE_TS)


def now_iso() -> str:
    return iso(utcnow()) or ""


def parse_ts(value: Any) -> datetime | None:
    """把库里的时间列解析成带 UTC 时区的 datetime。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace("T", " ")
        if "." in text:
            text = text.split(".", 1)[0]
        for fmt in (SQLITE_TS, "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def as_text(value: Any) -> str | None:
    """把库里的时间列归一成文本（`YYYY-MM-DD HH:MM:SS`）。

    **为什么必须有这个函数**：两类驱动返回的时间类型不同 ——

    - SQLite（标准库 `sqlite3`）：`TEXT` 列原样返回 `str`
    - MySQL（PyMySQL/aiomysql）：`DATETIME` 列返回 `datetime.datetime` 对象

    代码里从库读出来后往往直接塞进 Pydantic 响应模型（`created_at: str | None`），
    于是 **MySQL 上必然报 ResponseValidationError（登录直接 500），SQLite 上永远正常**。
    这是典型的"单后端测试发现不了"的兼容性缺陷，所以统一在仓储层出口归一。

    注意与 `iso()` 的分工：`iso()` 用于**写入**（接受 datetime，输出 UTC 文本），
    `as_text()` 用于**读出**（接受两种驱动的返回，统一成文本）。
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return iso(value)
    return str(value)


def window_start(seconds: int) -> str:
    return iso(utcnow() - timedelta(seconds=seconds)) or ""


def day_start(days_ago: int = 0) -> str:
    dt = utcnow() - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%d")


def load_json(value: Any, default: Any = None) -> Any:
    """JSON 列解码：MySQL 驱动可能已返回 dict/list，SQLite 返回字符串。"""
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def dump_json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def mask_secret(value: str | None, keep: int = 4) -> str:
    """密钥类字段的展示脱敏，永不回显原文。"""
    if not value:
        return ""
    if len(value) <= keep:
        return "*" * len(value)
    return "*" * (len(value) - keep) + value[-keep:]


def page_bounds(page: int, page_size: int, *, max_page_size: int = 200) -> tuple[int, int, int]:
    """返回 (limit, offset, page)。页码从 1 开始。"""
    page = max(1, int(page or 1))
    size = min(max(1, int(page_size or 20)), max_page_size)
    return size, (page - 1) * size, page
