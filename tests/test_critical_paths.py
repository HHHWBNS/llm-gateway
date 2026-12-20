"""关键路径单测（P13-20）：鉴权 / 配额 / 故障转移 / SSE 透传。

为什么这四条单独成篇——它们是网关"替上游挡事"的全部边界：

1. **鉴权**：密钥的四种状态（缺失 / 无效 / 禁用 / 过期）都必须被挡住，且失败要留审计；
2. **配额**：RPM/TPM 入口限流与月度 token 配额，必须挡在**转发之前**（不能白烧上游 token）；
   以及 Redis 关闭时的**进程内存语义**（单实例够用、多实例会放大配额——这是显式选择，不是缺陷）；
3. **故障转移**：首选挂了要切备选，请求量少时上游 4xx 不该把供应商熔断，
   熔断打开后要"跳过而不是删除"候选；
4. **SSE 透传**：下游拿到的字节必须与上游**逐字节一致**（不插入、不重排、不改写），
   唯一例外是显式开启的 usage 追加事件，且它只追加在末尾。

跑法（在 llm-gateway 目录；本仓没有独立 venv）：
    ..\\erp-agent\\.venv\\Scripts\\python.exe -m pytest tests/test_critical_paths.py -q

设计取舍：**只假上游，不假网关**。用 `httpx.MockTransport` 顶掉出网那一层，
所以适配器准备请求、非流式/流式两条转发路径、候选排序、熔断、审计记账都是真代码在跑；
SQLite 用临时库，不碰开发数据。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gateway.api.routers.chat_router import _iter_stream  # noqa: E402
from gateway.config import Settings  # noqa: E402
from gateway.core.gateway import _month_key  # noqa: E402
from gateway.main import create_app  # noqa: E402
from gateway.store.keys import hash_secret  # noqa: E402

SECRET = "sk-gw-test-secret"
MODEL = "test-model"


# --------------------------------------------------------------------------- #
# 测试装置
# --------------------------------------------------------------------------- #


def _settings(tmp_path: Path, **overrides) -> Settings:
    """一份**完全本机化**的配置：临时 SQLite、关 Redis、关健康检查、不建管理员。"""
    base = dict(
        db_backend="sqlite",
        sqlite_path=str(tmp_path / "gateway.db"),
        redis_enabled=False,
        rate_limit_memory_fallback=True,
        health_check_enabled=False,
        admin_port=0,
        bootstrap_admin_enabled=False,
        metrics_flush_interval_sec=0.05,
        config_poll_interval_sec=0.05,
        retention_interval_sec=3600.0,
        log_level="WARNING",
    )
    base.update(overrides)
    return Settings(**base)


def _sse_chunks(*texts: str) -> list[bytes]:
    chunks = [
        f'data: {json.dumps({"id": "c1", "choices": [{"delta": {"content": text}}]})}\n\n'.encode()
        for text in texts
    ]
    chunks.append(b"data: [DONE]\n\n")
    return chunks


def _completion(text: str = "ok") -> dict:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "up-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }


class _AsyncChunks(httpx.AsyncByteStream):
    """把若干字节分片当成一个**流式**上游响应。

    为什么不能直接 `content=iter(chunks)`：httpx 的异步客户端要求
    `response.stream` 是 `AsyncByteStream`，传同步迭代器会直接 `AssertionError`。
    """

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


class FakeUpstream:
    """假上游：按 host 分流、记录每次调用、按脚本返回（JSON 或 SSE）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        #: host -> 非流式应答 (status, body)；缺省 200 + 正常补全
        self.json_reply: dict[str, tuple[int, dict]] = {}
        #: host -> 非流式应答队列（按顺序消费；用于验证重试/先失败后成功）
        self.json_sequence: dict[str, list[tuple[int, dict]]] = {}
        #: host -> 流式分片；缺省 200 + 两段文本
        self.sse_reply: dict[str, list[bytes]] = {}
        self.stream_headers: dict[str, dict[str, str]] = {}

    def calls_to(self, host: str) -> list[dict]:
        return [body for called_host, body in self.calls if called_host == host]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        body = json.loads(request.content or b"{}")
        self.calls.append((host, body))
        if body.get("stream"):
            chunks = self.sse_reply.get(host) or _sse_chunks("你", "好")
            return httpx.Response(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "x-request-id": "req-stream",
                    **self.stream_headers.get(host, {}),
                },
                stream=_AsyncChunks(chunks),
            )
        queued = self.json_sequence.get(host)
        if queued:
            status, payload = queued.pop(0)
        else:
            status, payload = self.json_reply.get(host, (200, _completion()))
        return httpx.Response(status, json=payload, headers={"x-request-id": "req-1"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)


class Ctx:
    """一次测试要用到的一切（避免每个用例重复取 app.state）。"""

    def __init__(self, app, upstream: FakeUpstream, client: httpx.AsyncClient) -> None:
        self.app = app
        self.gw = app.state.gw_gateway
        self.store = app.state.gw_store
        self.upstream = upstream
        self.client = client

    async def seed(
        self,
        *,
        hosts: tuple[str, ...] = ("p1.test",),
        model: str = MODEL,
        rpm_limit: int = 0,
        tpm_limit: int = 0,
        quota: int = 0,
        concurrency_limit: int = 0,
        allowed_models: list[str] | None = None,
        expires_at: str | None = None,
        supports_stream: bool = True,
        provider_extra: dict | None = None,
        provider_name: str | None = None,
    ) -> int:
        """建一个密钥 + 若干供应商/模型（按 hosts 顺序给递增 priority，保证首选确定）。"""
        key_id = await self.store.keys.create_with_hash(
            name="测试密钥",
            secret_hash=hash_secret(SECRET),
            prefix="sk-gw",
            last4="cret",
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            monthly_token_quota=quota,
            concurrency_limit=concurrency_limit,
            allowed_models=allowed_models,
            expires_at=expires_at,
        )
        for index, host in enumerate(hosts):
            provider_id = await self.store.providers.create(
                name=provider_name or f"prov-{host}",
                plugin="openai",
                base_url=f"https://{host}/v1",
                api_key="up-key",
                extra=provider_extra,
            )
            await self.store.models.create(
                provider_id=provider_id,
                model_name=model,
                upstream_model="up-model",
                priority=10 * (index + 1),
                weight=100,
                supports_stream=supports_stream,
            )
        await self.store.bump_version()
        return key_id

    async def chat(
        self,
        *,
        secret: str | None = SECRET,
        stream: bool = False,
        model: str = MODEL,
        extra_headers: dict[str, str] | None = None,
        messages: list[dict] | None = None,
        extra_body: dict | None = None,
    ):
        headers = {"authorization": f"Bearer {secret}"} if secret else {}
        headers.update(extra_headers or {})
        payload = {
            "model": model,
            "messages": messages or [{"role": "user", "content": "你好"}],
        }
        payload.update(extra_body or {})
        if stream:
            payload["stream"] = True
        return await self.client.post("/v1/chat/completions", json=payload, headers=headers)

    async def logs(self) -> list[dict]:
        """把审计队列写库后读出全部请求日志。"""
        await self.gw.ledger.flush_once()
        return list(await self.store.db.fetch_all("SELECT * FROM gw_request_log ORDER BY id ASC"))


@pytest.fixture
async def ctx(tmp_path: Path):
    settings = _settings(tmp_path, breaker_failure_threshold=1)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        upstream = FakeUpstream()
        await app.state.gw_gateway._client.aclose()
        app.state.gw_gateway._client = httpx.AsyncClient(transport=upstream.transport())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as client:
            yield Ctx(app, upstream, client)
        await app.state.gw_gateway._client.aclose()


# --------------------------------------------------------------------------- #
# 一、鉴权
# --------------------------------------------------------------------------- #


async def test_health_reports_the_package_version(ctx: Ctx) -> None:
    """`/health` 报的版本必须等于包版本（版本号只有一处真相源）。

    回归背景：`gateway/main.py` 曾自己写死一份 `__version__`，发 v1.0.1 时容器探活实测到
    "镜像里是 1.0.1、`/health` 报 1.0.0"——发布出去的版本号对不上，是最难事后补救的一类错误。
    """
    import gateway

    response = await ctx.client.get("/health")

    assert response.status_code == 200
    assert response.json()["version"] == gateway.__version__


async def test_missing_key_is_rejected_without_touching_upstream(ctx: Ctx) -> None:
    """没有密钥：401 且**一次上游都不许调**（鉴权必须在转发之前）。"""
    await ctx.seed()

    response = await ctx.chat(secret=None)

    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"
    assert ctx.upstream.calls == []


async def test_missing_key_body_is_openai_shaped(ctx: Ctx) -> None:
    """缺密钥也必须是 OpenAI 兼容形状（ADR-0006）。

    这条此前是"如实记录现状"的反向断言（那时它返回 `{"detail": ...}`）；
    P14-4 统一后改成正向断言——客户端 SDK 只认 `error.code` / `error.message`。
    """
    await ctx.seed()

    body = (await ctx.chat(secret=None)).json()

    assert "detail" not in body
    assert body["error"]["code"] == "missing_api_key"
    assert body["error"]["type"] == "authentication_error"
    assert body["error"]["message"], "文案要给到人看，别只有 code"


async def test_oversized_body_is_rejected_in_openai_shape(ctx: Ctx) -> None:
    """请求体过大（413）同样走统一形状——别再让某一条路径"漏出去"。"""
    await ctx.seed()
    limit = ctx.gw.settings.max_request_bytes

    response = await ctx.client.post(
        "/v1/chat/completions",
        content=b"x" * (limit + 1),
        headers={"authorization": f"Bearer {SECRET}", "content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"
    assert ctx.upstream.calls == [], "超大请求体在读体阶段就被挡下，不转发"


async def test_invalid_key_is_rejected_and_audited(ctx: Ctx) -> None:
    await ctx.seed()

    response = await ctx.chat(secret="sk-not-a-real-key")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"
    assert ctx.upstream.calls == [], "无效密钥不该有机会转发"
    rows = await ctx.logs()
    assert [row["status"] for row in rows] == ["auth_error"]
    assert rows[0]["key_id"] is None, "未知密钥没有 key_id"
    assert rows[0]["key_prefix"].startswith("invalid:"), "未知密钥记哈希短摘要，绝不记明文"
    assert SECRET not in json.dumps(rows, ensure_ascii=False)


async def test_disabled_key_is_rejected(ctx: Ctx) -> None:
    key_id = await ctx.seed()
    await ctx.store.db.execute("UPDATE gw_api_key SET enabled = 0 WHERE id = ?", (key_id,))
    ctx.app.state.gw_key_cache.clear()

    response = await ctx.chat()

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "api_key_disabled"


async def test_revoked_key_is_rejected(ctx: Ctx) -> None:
    key_id = await ctx.seed()
    await ctx.store.db.execute(
        "UPDATE gw_api_key SET revoked_at = '2026-09-27T00:00:00+08:00' WHERE id = ?", (key_id,)
    )
    ctx.app.state.gw_key_cache.clear()

    response = await ctx.chat()

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "api_key_disabled", "吊销与禁用同一个出口"


async def test_expired_key_is_rejected(ctx: Ctx) -> None:
    # 库里的时间列是 UTC naive 的 `%Y-%m-%d %H:%M:%S`（`store/common.py::parse_ts` 只认这种）
    await ctx.seed(expires_at="2020-01-01 00:00:00")

    response = await ctx.chat()

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "api_key_expired"


async def test_model_not_allowed_is_403_and_not_forwarded(ctx: Ctx) -> None:
    """密钥白名单外的模型：403，且不转发（越权在网关内就要挡掉）。"""
    await ctx.seed(allowed_models=["another-model"])

    response = await ctx.chat()

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"
    assert ctx.upstream.calls == []


async def test_valid_key_passes_and_carries_trace_and_attempt_headers(ctx: Ctx) -> None:
    await ctx.seed()

    response = await ctx.chat(extra_headers={"x-trace-id": "trace-critical-1"})

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "ok"
    assert response.headers["x-trace-id"] == "trace-critical-1", "调用方标识必须沿用"
    assert response.headers["x-gateway-attempts"] == "1"
    rows = await ctx.logs()
    assert rows[-1]["status"] == "ok" and rows[-1]["total_tokens"] == 10


async def test_non_ascii_provider_name_is_percent_encoded_in_headers(ctx: Ctx) -> None:
    """中文供应商名不能把响应头编码弄崩（真实上游「阿里百炼」曾因此 500）。"""
    await ctx.seed(provider_name="阿里百炼")

    response = await ctx.chat()

    assert response.status_code == 200
    assert unquote(response.headers["x-gateway-provider"]) == "阿里百炼"

    streamed = await ctx.chat(stream=True)

    assert streamed.status_code == 200
    assert unquote(streamed.headers["x-gateway-provider"]) == "阿里百炼"


# --------------------------------------------------------------------------- #
# 二、配额与限流（含 Redis 关闭时的内存语义）
# --------------------------------------------------------------------------- #


async def test_rpm_limit_blocks_before_forwarding(ctx: Ctx) -> None:
    """RPM 超限：第三次 429，且**上游只被调了两次**（限流的意义就是别白烧上游）。"""
    await ctx.seed(rpm_limit=2)

    first = await ctx.chat()
    second = await ctx.chat()
    third = await ctx.chat()

    assert (first.status_code, second.status_code) == (200, 200)
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limit_exceeded"
    assert "X-RateLimit" in "".join(third.headers.keys()) or third.headers.get("retry-after")
    assert len(ctx.upstream.calls) == 2
    rows = await ctx.logs()
    assert rows[-1]["status"] == "rate_limited"


async def test_monthly_quota_exhausted_returns_429_with_header(ctx: Ctx) -> None:
    key_id = await ctx.seed(quota=100)
    decision = await ctx.gw.limiter.consume_monthly(key_id, 100, month_key=_month_key(), quota=100)
    assert decision.allowed, "先把配额用满，再请求"

    response = await ctx.chat()

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "quota_exceeded"
    assert response.headers["x-gateway-quota"] == "exhausted"
    assert ctx.upstream.calls == []


async def test_stream_concurrency_slot_is_released_after_the_stream(ctx: Ctx) -> None:
    """流读完后并发槽要还回去（否则一个密钥几次请求就把自己锁死）。"""
    key_id = await ctx.seed(concurrency_limit=1)

    response = await ctx.chat(stream=True)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    usage = await ctx.gw.limiter.peek(key_id)
    assert usage.get("concurrency_used", 0) == 0, "流结束后槽位必须归还"


async def test_stream_concurrency_limit_blocks_when_the_slot_is_held(ctx: Ctx) -> None:
    """槽位被占满时第二个流必须 429（用限流器直接占位来模拟"上一个流还没结束"）。"""
    key_id = await ctx.seed(concurrency_limit=1)
    assert (await ctx.gw.limiter.acquire_stream_slot(key_id, 1)).allowed

    blocked = await ctx.chat(stream=True)

    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "concurrency_exceeded"
    assert ctx.upstream.calls == [], "被并发闸挡下的请求不该打到上游"


async def test_memory_limiter_semantics_when_redis_is_disabled(tmp_path: Path) -> None:
    """Redis 关闭时的内存语义（显式选择，不是缺陷）：

    * 后端自报 `memory` 且 `degraded=True`（降级标志要让人看得见）；
    * 计数**只在本进程内**：另一个限流器实例看不到前一个的用量——这正是
      "多实例部署会放大配额"的原因，也是 ADR-0005 要求跨实例精确配额时必须开 Redis 的理由。
    """
    from gateway.ratelimit import build_limiter

    settings = _settings(tmp_path)
    first = await build_limiter(settings)
    second = await build_limiter(settings)
    try:
        assert first.backend == "memory"
        assert first.degraded is True, "关闭 Redis 也算降级：必须显式可见"
        assert (await first.acquire(1, rpm_limit=5, tpm_limit=0)).allowed
        assert (await second.peek(1)).get("rpm_used", 0) == 0, "内存计数不跨实例"
    finally:
        await first.close()
        await second.close()


# --------------------------------------------------------------------------- #
# 三、故障转移与熔断
# --------------------------------------------------------------------------- #


async def test_failover_to_second_provider_after_upstream_500(ctx: Ctx) -> None:
    await ctx.seed(hosts=("p1.test", "p2.test"))
    ctx.upstream.json_reply["p1.test"] = (500, {"error": {"message": "boom"}})

    response = await ctx.chat()

    assert response.status_code == 200
    assert response.headers["x-gateway-attempts"] == "2"
    assert response.headers["x-gateway-provider"] == "prov-p2.test", "最终命中备选"
    assert len(ctx.upstream.calls_to("p1.test")) == 1
    assert len(ctx.upstream.calls_to("p2.test")) == 1
    rows = [row for row in await ctx.logs() if row["trace_id"] == response.headers["x-trace-id"]]
    assert len(rows) == 1, "同一个标识只留一行：先记失败、成功后**改写**为最终状态"
    assert rows[0]["status"] == "ok"
    assert rows[0]["retry_count"] == 1, "换过一次备选要能被审计看出来"
    assert rows[0]["provider_name"] == "prov-p2.test"


async def test_all_candidates_failing_returns_upstream_error(ctx: Ctx) -> None:
    await ctx.seed(hosts=("p1.test", "p2.test"))
    ctx.upstream.json_reply["p1.test"] = (503, {"error": {"message": "down"}})
    ctx.upstream.json_reply["p2.test"] = (503, {"error": {"message": "down"}})

    response = await ctx.chat()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "upstream_503"
    assert len(ctx.upstream.calls) == 2, "两个候选都试过才报错"


async def test_client_error_does_not_failover_or_open_breaker(ctx: Ctx) -> None:
    """上游 4xx 是调用方的问题：**不重试下一个候选、也不记供应商故障**。

    反例的代价：把 400 也算供应商故障，一次写错参数的请求就能把正常供应商熔断掉。
    """
    await ctx.seed(hosts=("p1.test", "p2.test"))
    ctx.upstream.json_reply["p1.test"] = (400, {"error": {"message": "bad model"}})

    response = await ctx.chat()

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "upstream_400"
    assert ctx.upstream.calls_to("p2.test") == [], "4xx 不该切备选"
    counts = ctx.gw.router.snapshot().counts
    assert counts.get("breaker_open", 0) == 0


async def test_breaker_skips_the_failed_provider_on_the_next_request(ctx: Ctx) -> None:
    """熔断阈值 1（见 fixture）：首选失败一次即打开，下一次直接走备选、只尝试一次。"""
    await ctx.seed(hosts=("p1.test", "p2.test"))
    ctx.upstream.json_reply["p1.test"] = (500, {"error": {"message": "boom"}})

    first = await ctx.chat()
    second = await ctx.chat()

    assert first.headers["x-gateway-attempts"] == "2"
    assert second.headers["x-gateway-attempts"] == "1", "熔断后不再浪费一次尝试"
    assert second.headers["x-gateway-provider"] == "prov-p2.test"
    assert len(ctx.upstream.calls_to("p1.test")) == 1
    breakers = ctx.gw.router.snapshot().breakers
    states = {item["state"] for item in breakers}
    assert "open" in states, f"熔断状态要能被观测到（实际 {breakers}）"


async def test_breaker_does_not_delete_candidates_when_everything_is_open(ctx: Ctx) -> None:
    """全部熔断时仍然尝试（宁可打一次可能失败的请求，也不要直接 503 给客户端）。"""
    await ctx.seed(hosts=("p1.test",))
    ctx.upstream.json_reply["p1.test"] = (500, {"error": {"message": "boom"}})

    assert (await ctx.chat()).status_code == 500
    retry = await ctx.chat()

    assert retry.status_code == 500, "候选被跳过但没被删除：还会被尝试"
    assert len(ctx.upstream.calls_to("p1.test")) == 2
    assert ctx.gw.router.snapshot().counts.get("breaker_open", 0) >= 1


async def test_unknown_model_is_404(ctx: Ctx) -> None:
    await ctx.seed()

    response = await ctx.chat(model="not-registered")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert ctx.upstream.calls == []


# --------------------------------------------------------------------------- #
# 四、SSE 原样透传
# --------------------------------------------------------------------------- #


async def test_stream_bytes_are_passed_through_verbatim(ctx: Ctx) -> None:
    """透传的判据是**逐字节相等**：不插入、不重排、不改写。"""
    await ctx.seed()
    chunks = _sse_chunks("ERP", " 助手")
    ctx.upstream.sse_reply["p1.test"] = chunks

    response = await ctx.chat(stream=True)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.content == b"".join(chunks)
    assert response.text.endswith("data: [DONE]\n\n"), "[DONE] 原样保留"


async def test_stream_request_asks_upstream_for_usage(ctx: Ctx) -> None:
    await ctx.seed()

    await ctx.chat(stream=True)

    sent = ctx.upstream.calls_to("p1.test")[0]
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}, "不注入该字段部分上游不回 usage"


async def test_usage_tail_is_appended_after_the_original_bytes(ctx: Ctx) -> None:
    """显式开启 `synthesize_usage` 时：只**追加**一个事件，已有字节序列不变。"""
    await ctx.seed(provider_extra={"synthesize_usage": True})
    chunks = _sse_chunks("hi")
    ctx.upstream.sse_reply["p1.test"] = chunks

    response = await ctx.chat(stream=True)

    original = b"".join(chunks)
    assert response.content.startswith(original), "原字节是前缀：追加而非改写"
    tail = response.content[len(original):].decode()
    assert "gateway_usage" in tail and "data: " in tail
    assert response.content.count(b"data: [DONE]") == 1


async def test_stream_without_usage_tail_adds_nothing(ctx: Ctx) -> None:
    """没开追加开关时，一个字节都不许多出来（严格解析的客户端最怕多帧）。"""
    await ctx.seed()
    chunks = _sse_chunks("hi")
    ctx.upstream.sse_reply["p1.test"] = chunks

    response = await ctx.chat(stream=True)

    assert response.content == b"".join(chunks)


async def test_upstream_stream_error_status_fails_over_before_any_bytes(ctx: Ctx) -> None:
    """流式也要能换供应商：上游在建连阶段就 500 时，下游还没收到任何字节。"""
    await ctx.seed(hosts=("p1.test", "p2.test"))
    ctx.upstream.stream_headers["p1.test"] = {"x-fail": "1"}

    original_handler = ctx.upstream._handle

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "p1.test":
            ctx.upstream.calls.append(("p1.test", json.loads(request.content or b"{}")))
            return httpx.Response(500, json={"error": {"message": "stream boom"}})
        return original_handler(request)

    await ctx.gw._client.aclose()
    ctx.gw._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    response = await ctx.chat(stream=True)

    assert response.status_code == 200
    assert response.headers["x-gateway-attempts"] == "2"
    assert response.headers["x-gateway-provider"] == "prov-p2.test"


async def test_closing_the_downstream_generator_closes_the_upstream() -> None:
    """客户端断开 → 关闭下游生成器 → 立刻关闭上游（这就是"取消上游、停止烧 token"的落点）。"""

    class FakeStream:
        def __init__(self) -> None:
            self.closed = False
            self.sent = 0

        def __aiter__(self):
            return self

        async def __anext__(self) -> bytes:
            self.sent += 1
            if self.sent > 3:
                raise StopAsyncIteration
            return b"data: x\n\n"

        async def aclose(self) -> None:
            self.closed = True

    stream = FakeStream()
    generator = _iter_stream(type("Result", (), {"stream": stream})())

    assert await generator.__anext__() == b"data: x\n\n"
    await generator.aclose()

    assert stream.closed is True
    assert stream.sent == 1, "断开后不该继续从上游拉数据"


# --------------------------------------------------------------------------- #
# 五、agent-backend-ts 接入兼容与网关侧可靠性回归
# --------------------------------------------------------------------------- #


async def test_assistant_tool_call_message_with_null_content_is_accepted(ctx: Ctx) -> None:
    """OpenAI 允许 assistant 发起工具调用时 content=null（agent 会原样回传）。"""
    await ctx.seed()
    messages = [
        {"role": "user", "content": "查一下天气"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "weather", "arguments": '{"city":"sh"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"temp":20}'},
    ]

    response = await ctx.chat(messages=messages)

    assert response.status_code == 200
    sent = ctx.upstream.calls_to("p1.test")[0]
    assert sent["messages"][1]["content"] is None
    assert sent["messages"][1]["tool_calls"][0]["id"] == "call_1"


async def test_null_content_without_tool_calls_is_still_rejected(ctx: Ctx) -> None:
    await ctx.seed()

    response = await ctx.chat(messages=[{"role": "assistant", "content": None}])

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "empty_content"
    assert ctx.upstream.calls == []


def test_thinking_switch_fields_are_forwarded_to_upstream() -> None:
    """Qwen/GLM 的思考开关字段必须透传，未知字段仍然丢弃。"""
    from gateway.adapters.openai_adapter import OpenAIAdapter

    body = OpenAIAdapter().build_body(
        {
            "messages": [{"role": "user", "content": "hi"}],
            "enable_thinking": False,
            "thinking": {"type": "disabled"},
            "unknown_field": "drop-me",
        },
        "up-model",
        True,
        {},
    )

    assert body["enable_thinking"] is False
    assert body["thinking"] == {"type": "disabled"}
    assert "unknown_field" not in body


def test_thinking_fields_are_normalized_by_upstream_model() -> None:
    """对外别名与上游模型不同族时，思考开关要翻成上游认识的字段。"""
    from gateway.adapters.openai_adapter import OpenAIAdapter

    adapter = OpenAIAdapter()
    base = {"messages": [{"role": "user", "content": "hi"}]}

    # 对外 qwen3.8-max（调用方发 enable_thinking）→ 上游 glm-5.4：GLM-5 不能关闭思考，丢弃
    body = adapter.build_body({**base, "enable_thinking": False}, "glm-5.4", True, {})
    assert "enable_thinking" not in body
    assert "thinking" not in body

    body = adapter.build_body({**base, "enable_thinking": True}, "glm-5.4", True, {})
    assert "enable_thinking" not in body
    assert body["thinking"] == {"type": "enabled"}

    # 反向：调用方按 GLM 发 thinking.type → 上游 qwen3 需要布尔 enable_thinking
    body = adapter.build_body({**base, "thinking": {"type": "disabled"}}, "qwen3-32b", True, {})
    assert body["enable_thinking"] is False
    assert "thinking" not in body


async def test_stream_finishes_releases_provider_slot_and_records_provider(ctx: Ctx) -> None:
    """流式结束后必须归还供应商并发位，审计日志也要带上真实供应商/上游模型。"""
    await ctx.seed()

    response = await ctx.chat(stream=True)

    assert response.status_code == 200
    for _ in range(10):
        await asyncio.sleep(0)
    assert ctx.gw.router.snapshot().inflight == {}
    rows = await ctx.logs()
    row = rows[-1]
    assert row["provider_name"] == "prov-p1.test"
    assert row["upstream_model"] == "up-model"


async def test_transient_error_retries_same_candidate_before_failover(ctx: Ctx) -> None:
    await ctx.seed(hosts=("p1.test", "p2.test"))
    ctx.gw._settings.breaker_failure_threshold = 5
    ctx.gw._settings.retry_limit = 1
    ctx.gw._settings.retry_backoff_ms = 0
    ctx.upstream.json_sequence["p1.test"] = [
        (500, {"error": {"message": "temporary boom"}}),
        (200, _completion("retried")),
    ]

    response = await ctx.chat()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "retried"
    assert response.headers["x-gateway-attempts"] == "2"
    assert response.headers["x-gateway-provider"] == "prov-p1.test"
    assert len(ctx.upstream.calls_to("p1.test")) == 2
    assert ctx.upstream.calls_to("p2.test") == []


async def test_client_error_is_not_retried_even_when_retry_enabled(ctx: Ctx) -> None:
    await ctx.seed(hosts=("p1.test", "p2.test"))
    ctx.gw._settings.breaker_failure_threshold = 5
    ctx.gw._settings.retry_limit = 1
    ctx.gw._settings.retry_backoff_ms = 0
    ctx.upstream.json_reply["p1.test"] = (400, {"error": {"message": "bad request"}})

    response = await ctx.chat()

    assert response.status_code == 400
    assert len(ctx.upstream.calls_to("p1.test")) == 1
    assert ctx.upstream.calls_to("p2.test") == []


async def test_admin_auth_disabled_only_on_loopback(tmp_path: Path) -> None:
    """本地免登录开关：回环地址下 /auth/me 可直接返回 local-admin；非回环仍要求登录。"""
    for admin_host, expected_status, expected_user in (
        ("127.0.0.1", 200, "local-admin"),
        ("0.0.0.0", 401, None),
    ):
        case_dir = tmp_path / admin_host.replace(".", "_")
        case_dir.mkdir(parents=True, exist_ok=True)
        settings = _settings(case_dir, admin_auth_disabled=True, admin_host=admin_host)
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as client:
                response = await client.get("/admin/v1/auth/me")
                assert response.status_code == expected_status
                if expected_user:
                    body = response.json()
                    assert body["username"] == expected_user
                    assert body["authDisabled"] is True
                    assert "admin.write" in body["permissions"]


async def test_stream_retries_same_candidate_before_failover(ctx: Ctx) -> None:
    """流式请求在建连阶段失败同样按 retry_limit 重试，且不泄漏并发位。"""
    await ctx.seed(hosts=("p1.test", "p2.test"))
    ctx.gw._settings.breaker_failure_threshold = 5
    ctx.gw._settings.retry_limit = 1
    ctx.gw._settings.retry_backoff_ms = 0
    attempts = {"p1": 0}
    original_handler = ctx.upstream._handle

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "p1.test":
            attempts["p1"] += 1
            if attempts["p1"] == 1:
                ctx.upstream.calls.append(("p1.test", json.loads(request.content or b"{}")))
                return httpx.Response(502, json={"error": {"message": "stream boom"}})
        return original_handler(request)

    await ctx.gw._client.aclose()
    ctx.gw._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    response = await ctx.chat(stream=True)

    assert response.status_code == 200
    assert response.headers["x-gateway-attempts"] == "2"
    assert response.headers["x-gateway-provider"] == "prov-p1.test"
    assert len(ctx.upstream.calls_to("p1.test")) == 2
    assert ctx.upstream.calls_to("p2.test") == []
    for _ in range(10):
        await asyncio.sleep(0)
    assert ctx.gw.router.snapshot().inflight == {}


async def test_model_404_degrades_to_next_priority_model(ctx: Ctx) -> None:
    """模型 ID 不可用（上游 404）时降级到下一优先级模型，且审计记真实上游模型。"""
    await ctx.seed()
    provider = (await ctx.store.providers.list_all())[0]
    await ctx.store.models.create(
        provider_id=provider.id,
        model_name="cheap-model",
        upstream_model="up-cheap",
        priority=20,
        weight=100,
        supports_stream=True,
    )
    ctx.upstream.json_sequence["p1.test"] = [
        (404, {"error": {"message": "model not found"}}),
        (200, _completion("cheap-ok")),
    ]

    response = await ctx.chat()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "cheap-ok"
    assert [call["model"] for call in ctx.upstream.calls_to("p1.test")] == [
        "up-model",
        "up-cheap",
    ]
    assert response.headers["x-gateway-attempts"] == "2"
    rows = await ctx.logs()
    assert rows[-1]["model_name"] == MODEL, "审计仍记调用方请求的对外模型名"
    assert rows[-1]["upstream_model"] == "up-cheap"


async def test_stream_model_404_also_degrades_to_next_priority_model(ctx: Ctx) -> None:
    """流式建连失败（模型 404）同样降级到下一优先级模型，而不是直接返回错误。"""
    await ctx.seed()
    provider = (await ctx.store.providers.list_all())[0]
    await ctx.store.models.create(
        provider_id=provider.id,
        model_name="cheap-model",
        upstream_model="up-cheap",
        priority=20,
        weight=100,
        supports_stream=True,
    )
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        seen.append(str(body.get("model")))
        if body.get("model") == "up-model":
            return httpx.Response(404, json={"error": {"message": "model not found"}})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_AsyncChunks(_sse_chunks("degraded-ok")),
        )

    await ctx.gw._client.aclose()
    ctx.gw._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    response = await ctx.chat(stream=True)

    assert response.status_code == 200
    assert "degraded-ok" in response.text
    assert seen == ["up-model", "up-cheap"]


async def test_same_tier_second_provider_tried_before_lower_priority_tier(ctx: Ctx) -> None:
    """同档第二个供应商实例先做「高性能↔高性能」切换，都失败后才降级到下一档。"""
    await ctx.seed(hosts=("p1.test", "p2.test"))
    provider = next(
        item for item in await ctx.store.providers.list_all() if item.name == "prov-p1.test"
    )
    await ctx.store.models.create(
        provider_id=provider.id,
        model_name="cheap-model",
        upstream_model="up-cheap",
        priority=30,
        weight=100,
        supports_stream=True,
    )
    ctx.upstream.json_reply["p1.test"] = (500, {"error": {"message": "boom"}})

    response = await ctx.chat()

    assert response.status_code == 200
    assert response.headers["x-gateway-provider"] == "prov-p2.test"
    assert response.headers["x-gateway-attempts"] == "2"
    assert ctx.upstream.calls_to("p2.test")[0]["model"] == "up-model"
    assert all(call.get("model") != "up-cheap" for _, call in ctx.upstream.calls)


async def test_provider_marked_down_is_tried_after_healthy_provider(ctx: Ctx) -> None:
    """供应商整体 health=down 时优先走健康供应商，不再先浪费一次请求。"""
    await ctx.seed(hosts=("p1.test", "p2.test"))
    provider = next(
        item for item in await ctx.store.providers.list_all() if item.name == "prov-p1.test"
    )
    await ctx.store.providers.mark_health(provider.id, "down", "connection refused")

    response = await ctx.chat()

    assert response.status_code == 200
    assert response.headers["x-gateway-provider"] == "prov-p2.test"
    assert ctx.upstream.calls_to("p1.test") == []


async def _add_extra_model(ctx: Ctx, model_name: str, upstream_model: str, priority: int) -> None:
    provider = (await ctx.store.providers.list_all())[0]
    await ctx.store.models.create(
        provider_id=provider.id,
        model_name=model_name,
        upstream_model=upstream_model,
        priority=priority,
        weight=100,
        supports_stream=True,
    )


async def test_auto_routes_simple_to_cheap_and_complex_to_strong(ctx: Ctx) -> None:
    """model=auto：简单消息选便宜档，复杂消息选高性能档；审计记实际命中的模型名。"""
    await ctx.seed()
    await _add_extra_model(ctx, "cheap-model", "up-cheap", 20)

    simple = await ctx.chat(model="auto", messages=[{"role": "user", "content": "你好"}])
    assert simple.status_code == 200
    assert simple.headers["x-gateway-model"] == "cheap-model"
    assert ctx.upstream.calls[-1][1]["model"] == "up-cheap"

    complex_prompt = "请分析并对比两种架构方案，输出详细的多步骤排查计划，并总结成报告。"
    complex_resp = await ctx.chat(model="auto", messages=[{"role": "user", "content": complex_prompt}])
    assert complex_resp.status_code == 200
    assert complex_resp.headers["x-gateway-model"] == MODEL
    assert ctx.upstream.calls[-1][1]["model"] == "up-model"

    rows = await ctx.logs()
    assert [row["model_name"] for row in rows[-2:]] == ["cheap-model", MODEL]


async def test_auto_forces_strong_tier_when_tools_are_present(ctx: Ctx) -> None:
    """携带 tools 的请求必须走高性能档（便宜档不支持强制函数调用）。"""
    await ctx.seed()
    await _add_extra_model(ctx, "cheap-model", "up-cheap", 20)

    response = await ctx.chat(
        model="auto",
        extra_body={
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "ping",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ]
        },
    )

    assert response.status_code == 200
    assert response.headers["x-gateway-model"] == MODEL
    assert ctx.upstream.calls[-1][1]["model"] == "up-model"


async def test_auto_simple_degrades_from_cheap_to_next_priority(ctx: Ctx) -> None:
    """auto 选到便宜档后若失败，按优先级降级到下一档（不升级回高性能档）。"""
    await ctx.seed()
    await _add_extra_model(ctx, "cheap-model", "up-cheap", 20)
    await _add_extra_model(ctx, "kimi-model", "up-kimi", 30)
    ctx.upstream.json_sequence["p1.test"] = [
        (500, {"error": {"message": "boom"}}),
        (200, _completion("fallback-ok")),
    ]

    response = await ctx.chat(model="auto", messages=[{"role": "user", "content": "你好"}])

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "fallback-ok"
    assert response.headers["x-gateway-model"] == "kimi-model"
    assert [call["model"] for call in ctx.upstream.calls_to("p1.test")] == [
        "up-cheap",
        "up-kimi",
    ]


async def test_auto_complex_degrades_to_cheap_on_model_404(ctx: Ctx) -> None:
    """auto 选到高性能档后上游报模型不可用，降级到便宜档。"""
    await ctx.seed()
    await _add_extra_model(ctx, "cheap-model", "up-cheap", 20)
    ctx.upstream.json_sequence["p1.test"] = [
        (404, {"error": {"message": "model not found"}}),
        (200, _completion("cheap-ok")),
    ]

    response = await ctx.chat(
        model="auto",
        messages=[{"role": "user", "content": "请分析这段代码的架构问题，给出详细重构方案和排查步骤。"}],
    )

    assert response.status_code == 200
    assert response.headers["x-gateway-model"] == "cheap-model"
    assert [call["model"] for call in ctx.upstream.calls_to("p1.test")] == [
        "up-model",
        "up-cheap",
    ]


async def test_models_list_exposes_auto(ctx: Ctx) -> None:
    await ctx.seed()

    response = await ctx.client.get("/v1/models", headers={"authorization": f"Bearer {SECRET}"})

    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["data"]]
    assert "auto" in ids and MODEL in ids
