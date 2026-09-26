"""`.env` 文件解析与加载（**纯标准库，不依赖 pydantic**）。

单独放一个模块的原因有两个：

1. **工具与运行时必须用同一份解析器**。`tools/check_deploy_ready.py` 也要读 `.env`；
   如果它自己再实现一遍，两边对同一份文件的理解就可能分叉，症状是
   「自检说配好了，服务读出来不是那个值」——这类分歧极其难查。
2. 解析本身与配置模型无关，放在这里就不必为了读一个文本文件而拖进 pydantic。

**光有 `.env` 文件不等于配置生效**（本项目踩过）：曾经工具写好了 `.env`、
自检脚本读着 `.env` 报「已使用专用账号」，而网关进程其实连的是 SQLite ——
因为没有任何代码把 `.env` 读进进程环境。所以 `load_env_file()` 真的去写
`os.environ`，并且 `tools/verify_config.py` 会从**进程实际行为**反查是否生效。

优先级：**进程环境 > `.env` > 内置默认值**。`.env` 是兜底，不是唯一来源 ——
部署侧常用 systemd `Environment=` / Docker `-e` 覆盖单个变量，
若 `.env` 反过来盖掉它们，就会出现「改了服务配置却不生效」。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

#: 默认读取项目根目录的 `.env`（不在 cwd 里找：部署时 cwd 常常不是项目根）
DEFAULT_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

_loaded_env_file: Path | None = None
_env_file_keys: set[str] = set()


def parse_env_file(path: Path) -> dict[str, str]:
    """解析 `.env`，返回键值对（文件不存在则返回空字典）。

    刻意保守，只支持 `KEY=VALUE`：
    `#` 开头的整行注释、空行、值两侧的单/双引号会被处理；**忽略 BOM**。
    不支持的写法（多行值、变量插值、`export ` 前缀）按普通文本处理 ——
    宁可少解析，也不要解析出与直觉不同的结果。

    BOM 处理是必需的：Windows 上用 PowerShell 的 `Set-Content -Encoding utf8`
    或 `Out-File` 写出来的文件开头会带 `\\ufeff`，那样第一行的键名会变成
    `\\ufeffGW_ADMIN_TOKEN_SECRET`，看起来「配了却读不到」。
    """
    data: dict[str, str] = {}
    if not path.exists():
        return data
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        data[key] = value.strip().strip('"').strip("'")
    return data


def load_env_file(path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """把 `.env` 灌进 `os.environ`，返回**本次实际生效**的键值。

    `override=False`（默认）：已有的进程环境变量优先，只补缺失的键。
    """
    global _loaded_env_file, _env_file_keys

    target = path or DEFAULT_ENV_FILE
    values = parse_env_file(target)
    applied: dict[str, str] = {}
    for key, value in values.items():
        if override or key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    if values:
        _loaded_env_file = target
        _env_file_keys = set(applied)
        logger.debug(
            "已读取 %s：共 %d 个键，其中 %d 个生效（其余被进程环境覆盖）",
            target,
            len(values),
            len(applied),
        )
    return applied


def env_file_status() -> dict[str, object]:
    """本次进程的 `.env` 加载情况。

    暴露在 `/health` 里：排查「配置没生效」时，第一件想知道的事就是
    「你到底读了哪个文件、生效了几个键」。
    """
    return {
        "path": str(_loaded_env_file) if _loaded_env_file else None,
        "appliedKeys": sorted(_env_file_keys),
        "count": len(_env_file_keys),
    }


def reset_status() -> None:
    """仅供测试：清掉加载状态记录。"""
    global _loaded_env_file, _env_file_keys
    _loaded_env_file = None
    _env_file_keys = set()


__all__ = [
    "DEFAULT_ENV_FILE",
    "env_file_status",
    "load_env_file",
    "parse_env_file",
    "reset_status",
]
