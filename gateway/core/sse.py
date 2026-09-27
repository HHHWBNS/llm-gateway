"""SSE 原样透传 + 旁路统计。

三条硬约束，用代码结构保证而不是靠自觉：

1. **原样透传**：下游拿到的字节永远是 `aiter_raw()` 返回的原始分片。
   适配器解析出的文本只进 `StreamUsageCollector`，没有任何路径能改写下游内容；
   就连 usage 补齐也是**追加**一个独立事件，不动已有字节序列。
2. **旁路不阻塞**：解析只碰内存缓冲（微秒级），审计与用量走独立队列，
   转发路径上一次数据库写都不做。
3. **断连即取消上游**：调用方关闭本流时 `aclose()` 立刻退出上游响应上下文，
   httpx 随即关闭连接，上游模型侧能尽早收到取消、停止继续生成。

故障转移的关键在 `UpstreamStream.open()`：把「建连 + 校验状态码 + 读到首个
数据块」合成一次操作。因为一旦向客户端写出响应头就不能再换供应商，
所以「上游不可用」必须在**还没写任何字节**时就被判定出来。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import httpx

from ..adapters import AdapterError, Usage
from ..adapters.base import ModelAdapter

logger = logging.getLogger(__name__)

MetricsCallback = Callable[["StreamMetrics"], None]


@dataclass(slots=True)
class StreamMetrics:
    """一次流式请求的旁路统计结果。"""

    ttft_ms: int | None = None
    duration_ms: int = 0
    usage: Usage | None = None
    completion_chars: int = 0
    events: int = 0
    client_aborted: bool = False
    upstream_error: str | None = None
    finish_reason: str | None = None
    raw_bytes: int = 0

    def estimated_completion_tokens(self) -> int:
        """上游不报 usage 时的输出估算：约 2 字符/token。

        CJK 与拉丁文的 token 密度差别很大，这里取偏保守的折算：
        宁可高估（对配额保护更安全）也不低估。结果一定带
        `usage.source='estimated'`，绝不冒充实测值。
        """
        return max(0, round(self.completion_chars / 2))


class StreamUsageCollector:
    """边转发边解析 usage。解析失败只记日志，绝不影响转发。"""

    def __init__(self, adapter: ModelAdapter, *, frame_kind: str = "sse") -> None:
        self._adapter = adapter
        self._framer = adapter.make_framer()  # type: ignore[attr-defined]
        self._frame_kind = frame_kind
        self.metrics = StreamMetrics()

    def feed(self, chunk: bytes) -> None:
        self.metrics.raw_bytes += len(chunk)
        try:
            text = chunk.decode("utf-8", "ignore")
            events = self._framer.feed(text)
        except Exception as exc:  # noqa: BLE001 - 解析异常不影响转发
            logger.debug("流解析异常（忽略）：%s", exc)
            return
        for _name, data in events:
            self._handle(data)

    def finish(self) -> StreamMetrics:
        try:
            for _name, data in self._framer.flush():
                self._handle(data)
        except Exception as exc:  # noqa: BLE001
            logger.debug("流收尾解析异常（忽略）：%s", exc)
        return self.metrics

    def _handle(self, data: str) -> None:
        payload = data.strip()
        if not payload:
            return
        self.metrics.events += 1
        if self._frame_kind == "sse" and payload == "[DONE]":
            return
        try:
            event = self._adapter.parse_stream_chunk(payload)
        except Exception as exc:  # noqa: BLE001 - 任何解析失败都不能中断业务
            logger.debug("解析上游事件失败（忽略）：%s", exc)
            return
        if event.usage is not None:
            self.metrics.usage = event.usage
        if event.text:
            self.metrics.completion_chars += len(event.text)
        if event.finish_reason:
            self.metrics.finish_reason = event.finish_reason
        if event.kind == "error" and event.error:
            self.metrics.upstream_error = event.error


class UpstreamStream:
    """上游流式响应：首包确认 + 透明转发。"""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: dict,
        timeout: httpx.Timeout,
        adapter: ModelAdapter,
        frame_kind: str = "sse",
        usage_tail: bool = False,
        usage_model: str | None = None,
        on_metrics: MetricsCallback | None = None,
    ) -> None:
        self._client = client
        self._method = method
        self._url = url
        self._headers = headers
        self._json = json_body
        self._timeout = timeout
        self._adapter = adapter
        self._frame_kind = frame_kind
        self._usage_tail = usage_tail
        self._usage_model = usage_model
        self.on_metrics = on_metrics

        self._collector = StreamUsageCollector(adapter, frame_kind=frame_kind)
        self._cm: object | None = None
        self._response: httpx.Response | None = None
        # httpx 的流只能被消费一次：`aiter_raw()` 每次调用返回新迭代器，
        # 第二次取就会抛 StreamConsumed。因此必须缓存同一个迭代器对象。
        self._iterator: AsyncIterator[bytes] | None = None
        self._started = 0.0
        self._finalized = False
        self._metrics_emitted = False
        self._buffer: bytes | None = None
        self._tail: bytes | None = None
        self._closed = False
        self._completed = False

    # ------------------------------------------------------------------ #
    @property
    def metrics(self) -> StreamMetrics:
        return self._collector.metrics

    async def open(self) -> UpstreamStream:
        """建连并读到首个数据块。失败时尚未产生任何下游副作用，可安全换候选。"""
        self._started = time.monotonic()
        try:
            self._cm = self._client.stream(
                self._method,
                self._url,
                headers=self._headers,
                json=self._json,
                timeout=self._timeout,
            )
            self._response = await self._cm.__aenter__()  # type: ignore[union-attr]
        except httpx.HTTPError as exc:
            raise AdapterError(f"上游连接失败：{exc}", status=502, retriable=True) from exc

        status = self._response.status_code
        if status >= 400:
            body = await self._response.aread()
            text = body.decode("utf-8", "ignore")[:400]
            await self._close_upstream()
            raise AdapterError(
                f"上游返回 HTTP {status}: {text}",
                status=status,
                retriable=status >= 500 or status == 429,
            )

        iterator = self._response.aiter_raw()
        self._iterator = iterator
        try:
            first = await iterator.__anext__()
        except StopAsyncIteration:
            first = b""
        except httpx.HTTPError as exc:
            await self._close_upstream()
            raise AdapterError(f"上游读取失败：{exc}", status=502, retriable=True) from exc
        if first:
            self._observe(first)
        self._buffer = first
        return self

    def _observe(self, chunk: bytes) -> None:
        if self._collector.metrics.ttft_ms is None:
            self._collector.metrics.ttft_ms = int((time.monotonic() - self._started) * 1000)
        self._collector.feed(chunk)

    # ------------------------------------------------------------------ #
    def __aiter__(self) -> UpstreamStream:
        return self

    async def __anext__(self) -> bytes:
        if self._tail is not None:
            tail, self._tail = self._tail, None
            return tail
        if self._buffer is not None:
            buffered, self._buffer = self._buffer, None
            if buffered:
                return buffered
        if self._closed:
            raise StopAsyncIteration
        assert self._iterator is not None
        try:
            chunk = await self._iterator.__anext__()
        except StopAsyncIteration:
            await self._finish_stream()
            if self._tail is not None:
                tail, self._tail = self._tail, None
                return tail
            raise
        except httpx.HTTPError as exc:
            self._collector.metrics.upstream_error = str(exc)[:255]
            await self._emit_metrics()
            raise
        if chunk:
            self._observe(chunk)
        return chunk or b""

    async def _finish_stream(self) -> None:
        """上游正常结束：先算指标，再决定是否追加 usage 事件。

        **必须幂等**（`_finalized` 早退）。原因：`__anext__` 在「上游迭代器耗尽」时调用它，
        而尾部还有一个追加事件要返回，于是下一次 `__anext__` 会再次撞上 `StopAsyncIteration`
        并**第二次**走到这里——如果不早退，`_tail` 会被反复重新赋值，
        客户端就永远读不到流结束（P13-20 的关键路径测试抓到的真 bug：开 `synthesize_usage`
        的供应商会让 SSE 流无限循环）。
        """
        if self._finalized:
            return
        self._completed = True
        metrics = self._collector.finish()
        metrics.duration_ms = int((time.monotonic() - self._started) * 1000)
        self._backfill_estimated(metrics)
        self._finalized = True
        if (
            self._usage_tail
            and metrics.usage is not None
            and self._frame_kind == "sse"
        ):
            self._tail = synthesize_usage_event(
                metrics.usage, frame_kind=self._frame_kind, model=self._usage_model
            )
        await self._emit_metrics()

    def _backfill_estimated(self, metrics: StreamMetrics) -> None:
        if metrics.usage is None and metrics.completion_chars:
            tokens = metrics.estimated_completion_tokens()
            metrics.usage = Usage(
                prompt_tokens=0,
                completion_tokens=tokens,
                total_tokens=tokens,
                source="estimated",
            )

    async def _emit_metrics(self) -> None:
        if self._metrics_emitted:
            return
        self._metrics_emitted = True
        if self.on_metrics is not None:
            try:
                self.on_metrics(self._collector.metrics)
            except Exception:  # noqa: BLE001 - 统计回调异常不能影响响应
                logger.exception("流式统计回调失败")

    async def aclose(self) -> None:
        """收尾。若上游尚未读完就走到这里，说明是客户端断开。"""
        if not self._completed:
            self._collector.metrics.client_aborted = True
        self._closed = True
        if not self._finalized:
            metrics = self._collector.finish()
            metrics.duration_ms = int((time.monotonic() - self._started) * 1000)
            self._backfill_estimated(metrics)
            self._finalized = True
        await self._emit_metrics()
        await self._close_upstream()

    async def _close_upstream(self) -> None:
        """关闭上游。客户端断开时这一步就是「取消上游请求」。"""
        if self._cm is not None:
            cm, self._cm = self._cm, None
            self._response = None
            try:
                await cm.__aexit__(None, None, None)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                logger.debug("关闭上游响应失败", exc_info=True)


async def relay_stream(*, stream: UpstreamStream) -> AsyncIterator[bytes]:
    """转发一个已建连的上游流；异常/断连时保证关闭上游。"""
    try:
        async for chunk in stream:
            yield chunk
    finally:
        await stream.aclose()


def synthesize_usage_event(
    usage: Usage, *, frame_kind: str = "sse", model: str | None = None
) -> bytes:
    """构造「仅含 usage」的追加事件（OpenAI 兼容形状）。"""
    if frame_kind == "ndjson":
        payload = {
            "model": model,
            "done": True,
            "prompt_eval_count": usage.prompt_tokens,
            "eval_count": usage.completion_tokens,
            "gateway_usage": True,
        }
        return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

    payload = {
        "id": "chatcmpl-gateway-usage",
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [],
        "usage": {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
        },
        "gateway_usage": True,
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


__all__ = [
    "StreamMetrics",
    "StreamUsageCollector",
    "UpstreamStream",
    "relay_stream",
    "synthesize_usage_event",
]
