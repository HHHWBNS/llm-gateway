"""旁路指标快照与告警取值的契约测试。

**为什么要单独测这两个纯函数**：这条链路上出过一次"静默失效"——
`evaluate_rules` 把 `MetricsSnapshot` **dataclass** 传给 `AlertRule.metric_value`
（后者按 dict 取值），每条规则都抛 `AttributeError`，又被评估循环的 `except` 吞掉。
症状是「告警一条都不触发」，日志里只有一条 warning，页面完全正常。

所以这里把「快照字典的键名」与「告警规则按这些键取值」直接钉在一起：
只要有人单方面改掉一边的命名，这个测试立刻红。
"""

from __future__ import annotations

import pytest

from gateway.store.alerts import AlertRule
from gateway.store.logs import MetricsSnapshot


def make_snapshot() -> MetricsSnapshot:
    return MetricsSnapshot(
        window_sec=900,
        requests=90,
        success=88,
        errors=2,
        client_aborted=1,
        prompt_tokens=1000,
        completion_tokens=500,
        total_tokens=1500,
        cost=1.25,
        ttft_avg_ms=420.0,
        ttft_p50_ms=400,
        ttft_p95_ms=1200,
        duration_avg_ms=2500.0,
        stream_requests=70,
    )


def make_rule(metric: str, *, comparator: str = "gt", threshold: float = 0.0) -> AlertRule:
    return AlertRule(
        id=1,
        name="test",
        metric=metric,
        scope_type="global",
        scope_value=None,
        comparator=comparator,
        threshold=threshold,
        window_sec=900,
        min_samples=1,
        severity="warning",
        enabled=True,
    )


def test_snapshot_dict_is_camel_case() -> None:
    data = make_snapshot().as_dict
    expected = {
        "windowSec",
        "requests",
        "success",
        "errors",
        "errorRate",
        "clientAborted",
        "promptTokens",
        "completionTokens",
        "totalTokens",
        "cost",
        "ttftAvgMs",
        "ttftP50Ms",
        "ttftP95Ms",
        "durationAvgMs",
        "streamRequests",
    }
    assert set(data) == expected
    # 反面：任何 snake_case 键都不该出现（前端与告警都按 camelCase 读）
    assert not [key for key in data if "_" in key]
    assert data["totalTokens"] == 1500
    assert data["errorRate"] == pytest.approx(2 / 90, abs=1e-6)


def test_alert_rule_reads_snapshot_dict() -> None:
    data = make_snapshot().as_dict

    assert make_rule("ttft_p95_ms").metric_value(data) == 1200.0
    assert make_rule("ttft_avg_ms").metric_value(data) == 420.0
    assert make_rule("error_rate").metric_value(data) == pytest.approx(2 / 90, abs=1e-6)
    assert make_rule("requests").metric_value(data) == 90.0
    assert make_rule("qps").metric_value(data) == pytest.approx(90 / 900)
    assert make_rule("tokens_per_min").metric_value(data) == pytest.approx(1500 / (900 / 60))
    assert make_rule("active_streams").metric_value(data, active_streams=7) == 7.0


def test_alert_rule_unknown_metric_returns_none() -> None:
    """取不到就返回 None（= 不评估），绝不能是 0 —— 0 会让「小于」类阈值误触发。"""
    assert make_rule("no_such_metric").metric_value(make_snapshot().as_dict) is None


def test_alert_rule_compare() -> None:
    rule = make_rule("requests", comparator="gt", threshold=10)
    assert rule.compare(11) is True
    assert rule.compare(10) is False
    assert make_rule("requests", comparator="gte", threshold=10).compare(10) is True
    assert make_rule("requests", comparator="lt", threshold=10).compare(9) is True
    assert make_rule("requests", comparator="lte", threshold=10).compare(10) is True


def test_metric_value_rejects_dataclass() -> None:
    """回归钉子：传 dataclass 必须炸，而不是悄悄返回 None。

    这条断言看起来多余，但它记录的是真实事故的根因 —— 当初若有人写了这条测试，
    就会立刻发现 `evaluate_rules` 的调用方式是错的。
    """
    with pytest.raises(AttributeError):
        make_rule("requests").metric_value(make_snapshot())  # type: ignore[arg-type]
