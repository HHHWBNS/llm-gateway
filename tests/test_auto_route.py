"""自动路由（model=auto）的规则与档位选择单测。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gateway.core.auto_route import (  # noqa: E402
    classify_payload,
    decide_auto,
    is_auto_model,
    pick_strong_cheap,
)


def _chat(text: str, **extra: object) -> dict[str, object]:
    return {"model": "auto", "messages": [{"role": "user", "content": text}], **extra}


def test_is_auto_model() -> None:
    assert is_auto_model("auto") and is_auto_model(" AUTO ")
    assert not is_auto_model("qwen3.8-max") and not is_auto_model(None)


def test_simple_greeting_and_short_question_are_simple() -> None:
    assert classify_payload(_chat("你好")).level == "simple"
    assert classify_payload(_chat("什么是向量数据库")).level == "simple"


def test_code_analysis_and_long_text_are_not_simple() -> None:
    assert classify_payload(_chat("请分析对比两种架构方案并总结成报告")).level != "simple"
    assert classify_payload(_chat("```python\nprint(1)\n```")).level != "simple"
    long_text = "请处理这段说明。" * 80
    assert classify_payload(_chat(long_text)).level != "simple"


def test_tools_and_images_force_strong_tier() -> None:
    tools = [{"type": "function", "function": {"name": "ping", "parameters": {}}}]
    tools_decision = decide_auto(
        _chat("你好", tools=tools),
        [("strong", 10), ("cheap", 20)],
    )
    assert tools_decision.needs_tools and tools_decision.model_name == "strong"

    image_payload = {
        "model": "auto",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "你好"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,xx"}},
                ],
            }
        ],
    }
    image_decision = decide_auto(image_payload, [("strong", 10), ("cheap", 20)])
    assert image_decision.has_images and image_decision.model_name == "strong"


def test_pick_strong_cheap_defaults_and_overrides() -> None:
    tiers = [("qwen3.8-max", 98), ("qwen3.8-flash-ly", 99), ("kimi", 100)]
    assert pick_strong_cheap(tiers) == ("qwen3.8-max", "qwen3.8-flash-ly")
    assert pick_strong_cheap(tiers, strong_override="kimi") == ("kimi", "kimi")
    assert pick_strong_cheap(
        tiers, strong_override="qwen3.8-flash-ly", cheap_override="unknown"
    ) == ("qwen3.8-flash-ly", "kimi")
    assert pick_strong_cheap([("only", 1)]) == ("only", "only")


def test_decide_auto_simple_uses_cheap_strong_for_complex() -> None:
    tiers = [("strong", 10), ("cheap", 20)]
    assert decide_auto(_chat("你好"), tiers).model_name == "cheap"
    assert (
        decide_auto(_chat("请分析这段代码并给出详细的架构优化方案"), tiers).model_name
        == "strong"
    )
