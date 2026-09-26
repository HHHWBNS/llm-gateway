"""旁路统计账本。

设计要点：**请求链路一次数据库写都不做**。
审计日志、token 计数、账单增量先进入无锁队列，由后台任务按间隔批量落库。
队列满时丢最旧的一条并计数告警，绝不阻塞 SSE 转发 —— 审计可以丢，
业务流不能卡。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from ..config import Settings
from ..store import Store
from ..store.logs import ConversationLogStore, RequestLog, RequestLogStore

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class LedgerStats:
    queued: int = 0
    flushed: int = 0
    dropped: int = 0
    failed: int = 0
    conversations_queued: int = 0
    last_flush_at: float | None = None
    last_error: str | None = None

    @property
    def as_dict(self) -> dict[str, object]:
        return {
            "queued": self.queued,
            "flushed": self.flushed,
            "dropped": self.dropped,
            "failed": self.failed,
            "conversations_queued": self.conversations_queued,
            "last_flush_at": self.last_flush_at,
            "last_error": self.last_error,
        }


@dataclass(slots=True)
class ConversationSample:
    trace_id: str
    key_id: int | None
    model_name: str | None
    messages: object
    response_text: str


class UsageLedger:
    """审计日志与用量的旁路缓冲。"""

    def __init__(self, store: Store, settings: Settings) -> None:
        self._store = store
        self._settings = settings
        self._queue: asyncio.Queue[RequestLog] = asyncio.Queue(
            maxsize=max(100, settings.metrics_queue_max)
        )
        self._conv_queue: asyncio.Queue[ConversationSample] = asyncio.Queue(maxsize=1000)
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self.stats = LedgerStats()

    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        if self._task is None:
            self._stopping.clear()
            self._task = asyncio.create_task(self._flush_loop(), name="gw-usage-flush")

    async def stop(self) -> None:
        """停止后台刷盘，并把队列里剩下的全部落库。

        这一步不能省：请求路径上是异步投递，进程退出时队列里可能还有记录。
        不在这里强制 flush，就会出现「客户端明明拿到了响应，审计里查不到」的对账事故。
        """
        self._stopping.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
        # stop() 可能被调用多次（重复 lifespan），循环到队列真的空为止
        for _ in range(50):
            if self._queue.empty() and self._conv_queue.empty():
                break
            try:
                await self.flush_once()
            except Exception:  # noqa: BLE001 - 停机路径不能因为刷盘失败而抛错
                logger.exception("停机刷盘失败，仍在队列中的记录会丢失")
                break

    # ------------------------------------------------------------------ #
    def record(self, log: RequestLog) -> None:
        """非阻塞投递。绝不能在请求路径上 await。"""
        try:
            self._queue.put_nowait(log)
        except asyncio.QueueFull:
            # 丢最旧的一条，保住最新的（最近的账更有用）
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(log)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass
            self.stats.dropped += 1
            if self.stats.dropped % 100 == 1:
                logger.error("审计队列已满，累计丢弃 %d 条（检查数据库是否变慢）", self.stats.dropped)
        self.stats.queued += 1

    def record_conversation(self, sample: ConversationSample) -> None:
        try:
            self._conv_queue.put_nowait(sample)
            self.stats.conversations_queued += 1
        except asyncio.QueueFull:
            pass

    # ------------------------------------------------------------------ #
    async def _flush_loop(self) -> None:
        interval = max(0.1, self._settings.metrics_flush_interval_sec)
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break
            try:
                await self.flush_once()
            except Exception as exc:  # noqa: BLE001 - 后台任务必须活下去
                self.stats.failed += 1
                self.stats.last_error = str(exc)[:255]
                logger.exception("审计刷盘失败（下一轮重试）")

    async def flush_once(self) -> int:
        logs = self._drain(self._queue)
        convs = self._drain(self._conv_queue)
        if not logs and not convs:
            return 0

        written = 0
        if logs:
            try:
                written = await self._write_logs(logs)
            except Exception as exc:  # noqa: BLE001
                self.stats.failed += 1
                self.stats.last_error = str(exc)[:255]
                raise
        if convs:
            try:
                await self._write_conversations(convs)
            except Exception as exc:  # noqa: BLE001
                self.stats.failed += 1
                self.stats.last_error = str(exc)[:255]
                logger.warning("对话采样写入失败：%s", exc)

        self.stats.flushed += written
        self.stats.last_flush_at = asyncio.get_running_loop().time()
        return written

    async def _write_logs(self, logs: list[RequestLog]) -> int:
        store: RequestLogStore = self._store.logs
        # 先按 trace_id 去重：一次请求可能先因候选失败投递一行、成功后又被改写。
        # 批量 INSERT 撞唯一键会整批失败，去重比「失败后逐条重试」便宜得多。
        # 同一 traceId 取**最后一条**（后到的通常带 updates，语义更完整）。
        deduped: dict[str, RequestLog] = {}
        for log in logs:
            deduped[log.trace_id] = log
        try:
            return await store.upsert_many(list(deduped.values()))
        except Exception:
            # 兜底：逐条写入，坏的单独计数，不拖垮整批
            logger.warning("批量写入审计日志失败，降级为逐条写入（%d 条）", len(deduped))
            ok = 0
            for log in deduped.values():
                try:
                    await store.upsert_many([log])
                    ok += 1
                except Exception as exc:  # noqa: BLE001
                    self.stats.failed += 1
                    self.stats.last_error = str(exc)[:255]
            return ok

    async def _write_conversations(self, samples: list[ConversationSample]) -> int:
        store: ConversationLogStore = self._store.conversations
        payload = [
            {
                "trace_id": s.trace_id,
                "key_id": s.key_id,
                "model_name": s.model_name,
                "messages": s.messages,
                "response_text": s.response_text[: self._settings.conversation_max_chars],
            }
            for s in samples
        ]
        return await store.insert_many(payload)

    @staticmethod
    def _drain(queue: asyncio.Queue) -> list:
        items: list = []
        while True:
            try:
                items.append(queue.get_nowait())
            except asyncio.QueueEmpty:
                break
            if len(items) >= 5000:  # 单批上限，避免一次事务过大
                break
        return items

    @property
    def pending(self) -> int:
        return self._queue.qsize()


@dataclass(slots=True)
class MetricsWindow:
    """进程内近实时指标（不查库），用于 dashboard 的「当前」区块。"""

    ttft_samples: list[int] = field(default_factory=list)
    active_streams: int = 0
    total_streams: int = 0

    def observe_ttft(self, ms: int | None) -> None:
        if ms is None:
            return
        self.ttft_samples.append(int(ms))
        if len(self.ttft_samples) > 2000:
            del self.ttft_samples[:1000]

    def p95(self) -> int | None:
        if not self.ttft_samples:
            return None
        ordered = sorted(self.ttft_samples)
        idx = min(len(ordered) - 1, int(round((len(ordered) - 1) * 0.95)))
        return ordered[idx]


__all__ = ["ConversationSample", "LedgerStats", "MetricsWindow", "UsageLedger"]
