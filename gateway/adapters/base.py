"""模型适配器契约。

一句话边界：适配器**只负责翻译**（OpenAI 语义 ↔ 上游私有语义）与**解析用量**，
不做路由、不做限流、不碰 SSE 转发。转发由 `core/proxy.py` 统一完成，
这样「流原样透传」只有一处实现，不会因为适配器不同而行为漂移。

关键约束：`stream()` 解析出的 usage 只用于**记账**；实际写给客户端的内容
永远是上游原始字节，适配器不得改写下游流。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(slots=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    source: str = "upstream"  # upstream | estimated | none

    @property
    def is_empty(self) -> bool:
        return self.prompt_tokens == 0 and self.completion_tokens == 0


@dataclass(slots=True)
class StreamEvent:
    """从上游 SSE 数据块解析出的旁路信息，绝不用于改写下游内容。"""

    kind: str  # "text" | "usage" | "done" | "error"
    text: str = ""
    usage: Usage | None = None
    finish_reason: str | None = None
    raw: str = ""
    error: str | None = None


@dataclass(slots=True)
class PreparedRequest:
    """适配器翻译后的上游请求。`body` 已含上游要求的全部字段。"""

    url: str
    headers: dict[str, str]
    body: dict[str, Any]
    timeout_ms: int
    connect_ms: int
    # 上游返回体是否是 SSE（决定用流式解析还是整包解析）
    expect_stream: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


class AdapterError(RuntimeError):
    """适配器层失败：上游 4xx/5xx、响应体无法解析、缺配置。"""

    def __init__(self, message: str, *, status: int = 502, retriable: bool = True) -> None:
        super().__init__(message)
        self.status = status
        self.retriable = retriable


class ModelAdapter(Protocol):
    """插件契约。新增一家上游 = 新增一个实现 + 在 registry 注册。"""

    key: str
    display_name: str
    default_base_url: str
    requires_api_key: bool

    def prepare_chat(
        self,
        *,
        base_url: str,
        api_key: str | None,
        payload: dict[str, Any],
        upstream_model: str,
        stream: bool,
        extra: dict[str, Any],
        timeout_ms: int,
        connect_ms: int,
    ) -> PreparedRequest: ...

    async def parse_non_stream_usage(self, body: dict[str, Any]) -> Usage | None: ...

    def parse_stream_chunk(self, data: str) -> StreamEvent: ...

    async def health(
        self,
        *,
        base_url: str,
        api_key: str | None,
        extra: dict[str, Any],
        timeout_ms: int,
    ) -> tuple[bool, str | None]: ...

    async def probe_tools(
        self,
        *,
        base_url: str,
        api_key: str | None,
        extra: dict[str, Any],
        timeout_ms: int,
        upstream_model: str,
    ) -> tuple[bool | None, str | None]: ...


# 由适配器注册的「SSE 分帧器」：把上游任一协议的流切成 (event, data) 对
FrameParser = Callable[[], "SSEFramer"]


class SSEFramer:
    """把字节流切成 SSE 事件。

    只做分帧，不改内容。`feed()` 返回本次可完整取出的事件列表，
    `flush()` 处理流结束时残留的不完整事件。
    """

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        self._buf += chunk
        events: list[tuple[str, str]] = []
        while True:
            idx, sep_len = _find_separator(self._buf)
            if idx < 0:
                break
            block = self._buf[:idx]
            self._buf = self._buf[idx + sep_len :]
            parsed = _parse_block(block)
            if parsed is not None:
                events.append(parsed)
        return events

    def flush(self) -> list[tuple[str, str]]:
        if not self._buf.strip():
            self._buf = ""
            return []
        parsed = _parse_block(self._buf)
        self._buf = ""
        return [parsed] if parsed else []


def _find_separator(buf: str) -> tuple[int, int]:
    """找 SSE 事件分隔（空行）。返回 (位置, 分隔符长度)。"""
    candidates = [("\r\n\r\n", 4), ("\n\n", 2), ("\r\r", 2)]
    best: tuple[int, int] = (-1, 0)
    for token, length in candidates:
        pos = buf.find(token)
        if pos != -1 and (best[0] == -1 or pos < best[0]):
            best = (pos, length)
    return best


def _parse_block(block: str) -> tuple[str, str] | None:
    """解析一个 SSE 事件块，返回 (event_name, data)。"""
    event = "message"
    data_lines: list[str] = []
    for line in block.splitlines():
        if not line or line.startswith(":"):
            continue
        if ":" in line:
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
        else:
            field, value = line, ""
        if field == "event":
            event = value
        elif field == "data":
            data_lines.append(value)
    if not data_lines and event == "message":
        return None
    return event, "\n".join(data_lines)


__all__ = [
    "AdapterError",
    "FrameParser",
    "ModelAdapter",
    "PreparedRequest",
    "SSEFramer",
    "StreamEvent",
    "Usage",
]
