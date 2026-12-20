"""自动路由（``model="auto"``）：网关侧决定简单/复杂走哪个档位。

平台侧只需要配置 ``base_url`` + API Key + ``model=auto``：

- 按请求体做**规则版复杂度判断**（不调用模型）：简单 → 便宜档，复杂/带工具/带图片 → 高性能档；
- 选定起始档位后，继续走网关已有的候选链：同档跨供应商实例优先，全部失败再按
  ``priority`` 升序降级到下一档（见 ``Gateway._candidates``）。

档位来源：默认取已启用模型优先级（``priority`` 数值最小 = 高性能档，下一档 = 便宜档），
可用 ``GW_AUTO_STRONG_MODEL`` / ``GW_AUTO_CHEAP_MODEL`` 显式覆盖。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..config import AUTO_MODEL_NAME

# 与 agent-backend-ts 的规则版复杂度判断保持一致，避免平台切换后口径漂移
_GREETING = re.compile(
    r"^(?:你好|您好|hi|hello|嗨|在吗|谢谢|多谢|好的|ok|嗯|收到|早上好|晚上好)[\s!！。,.，?？~～]*$",
    re.I,
)
_SIMPLE_QUESTION = re.compile(
    r"^(?:什么是|是谁|多少|几点|今天|现在|介绍一下|解释一下|翻译)[^，。,\n]{0,24}$", re.I
)
_CODE = re.compile(
    r"```|(?:^|\s)(?:npm|pnpm|yarn|git|python|node|tsc)\s|function\s|class\s|import\s|"
    r"const\s|let\s|代码|函数|脚本|报错|异常|堆栈|重构|接口|bug|typescript|javascript",
    re.I,
)
_ANALYSIS = re.compile(
    r"分析|对比|比较|评估|方案|规划|排查|复盘|设计|架构|为什么|原因|深入|详细|论证|取舍|"
    r"优化|建议|策略|拆解|总结成|整理成",
    re.I,
)
_MULTI_STEP = re.compile(
    r"先|然后|接着|再|最后|第一步|第二步|第三步|依次|分别|first|then|finally|after that|step\s*\d",
    re.I,
)
_TOOL_USE = re.compile(
    r"文件|文件夹|目录|路径|读取|写入|修改|删除|移动|复制|运行|执行|命令|终端|搜索|查找|网页|"
    r"链接|下载|上传|天气|气温|降雨|下雨|风力|温度|几度|表格|excel|word|pdf|ppt|邮件|定时任务|"
    r"获客|线索|客户|联系方式|官网|提取|抓取|https?://",
    re.I,
)
_LONG_SCOPE = re.compile(r"长文|全文|整份|整篇|所有|每个|批量|逐条|全部|逐个", re.I)


@dataclass(slots=True)
class Complexity:
    """规则版复杂度判断结果。"""

    level: str  # simple / standard / complex
    score: int
    chars: int
    needs_tools: bool
    has_images: bool
    reasons: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AutoDecision:
    """一次 auto 路由的起始档位决策。"""

    model_name: str
    level: str
    score: int
    chars: int
    needs_tools: bool
    has_images: bool
    strong_model: str
    cheap_model: str
    reasons: list[str] = field(default_factory=list)


def is_auto_model(name: str | None) -> bool:
    """对外模型名是否为自动路由入口。"""
    return str(name or "").strip().lower() == AUTO_MODEL_NAME


def _last_user_content(messages: Any) -> tuple[str, bool]:
    """取最后一条 user 消息的文本与是否含图片。"""
    if not isinstance(messages, list):
        return "", False
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content, False
        if isinstance(content, list):
            texts: list[str] = []
            has_image = False
            for part in content:
                if isinstance(part, str):
                    texts.append(part)
                elif isinstance(part, dict):
                    kind = str(part.get("type") or "").lower()
                    if kind in ("image_url", "input_image", "image") or "image_url" in part:
                        has_image = True
                    text = part.get("text")
                    if isinstance(text, str):
                        texts.append(text)
            return "\n".join(texts), has_image
        return "", False
    return "", False


def classify_payload(payload: dict[str, Any]) -> Complexity:
    """按请求体判断任务复杂度：简单 / 标准 / 复杂。"""
    messages = payload.get("messages") if isinstance(payload, dict) else None
    text, has_images = _last_user_content(messages)
    text = text.strip()
    chars = len(text)
    lines = len(text.splitlines()) if text else 0
    tools = payload.get("tools") if isinstance(payload, dict) else None
    has_tool_defs = isinstance(tools, list) and len(tools) > 0
    needs_tools = bool(_TOOL_USE.search(text)) or has_tool_defs or has_images
    reasons: list[str] = []

    if not text and not has_images and not has_tool_defs:
        return Complexity("simple", 0, 0, False, False, ["空消息"])
    if needs_tools:
        reasons.append("携带工具定义或可能用到工具/图片" if has_tool_defs else "可能需要工具或附件")
    if not text:
        return Complexity("complex" if needs_tools else "simple", 2 if needs_tools else 0, 0, needs_tools, has_images, reasons or ["空消息"])
    if not has_tool_defs and _GREETING.match(text):
        return Complexity("simple", 0, chars, needs_tools, has_images, ["问候或简短回应"])
    if (
        not has_tool_defs
        and chars <= 30
        and not _CODE.search(text)
        and not _ANALYSIS.search(text)
        and not _MULTI_STEP.search(text)
        and not needs_tools
        and not has_images
    ):
        return Complexity("simple", 0, chars, needs_tools, has_images, ["短消息且没有复杂信号"])
    if (
        not has_tool_defs
        and _SIMPLE_QUESTION.match(text)
        and not needs_tools
        and not _MULTI_STEP.search(text)
        and chars <= 60
    ):
        return Complexity("simple", 0, chars, needs_tools, has_images, ["单点事实或解释型问题"])

    score = 0
    if _CODE.search(text):
        score += 4
        reasons.append("包含代码或排查信号")
    if _ANALYSIS.search(text):
        score += 2
        reasons.append("要求分析、规划或比较")
    if _MULTI_STEP.search(text):
        score += 2
        reasons.append("包含多步骤描述")
    if needs_tools:
        score += 2
    if _LONG_SCOPE.search(text):
        score += 2
        reasons.append("要求处理整份或批量内容")
    if chars > 600:
        score += 4
        reasons.append("消息很长")
    elif chars > 200:
        score += 2
        reasons.append("消息偏长")
    elif chars > 100:
        score += 1
    if lines > 8:
        score += 2
        reasons.append("多行内容")
    if has_images:
        score += 1
        reasons.append("带图片")
    if isinstance(messages, list) and len(messages) - 1 > 12:
        score += 1
        reasons.append("对话轮次较多")

    level = "complex" if score >= 5 else "standard" if score >= 2 else "simple"
    if not reasons:
        reasons.append("没有明显复杂信号")
    return Complexity(level, score, chars, needs_tools, has_images, reasons)


def pick_strong_cheap(
    tiers: list[tuple[str, int]],
    strong_override: str = "",
    cheap_override: str = "",
) -> tuple[str, str]:
    """从已启用对外模型档位里选高性能档与便宜档。

    ``tiers`` 为 ``(model_name, min_priority)`` 且按优先级升序。
    """
    if not tiers:
        raise ValueError("没有已启用的模型")
    names = [name for name, _ in tiers]
    priority = {name: tier for name, tier in tiers}
    strong = strong_override.strip() if strong_override.strip() in names else names[0]
    strong_tier = priority[strong]
    cheap = ""
    if cheap_override.strip() in names:
        cheap = cheap_override.strip()
    else:
        for name, tier in tiers:
            if name != strong and tier > strong_tier:
                cheap = name
                break
        if not cheap:
            cheap = strong
    return strong, cheap


def decide_auto(
    payload: dict[str, Any],
    tiers: list[tuple[str, int]],
    *,
    strong_override: str = "",
    cheap_override: str = "",
) -> AutoDecision:
    """决定 auto 请求的起始模型名。"""
    strong, cheap = pick_strong_cheap(tiers, strong_override, cheap_override)
    complexity = classify_payload(payload)
    use_cheap = (
        complexity.level == "simple"
        and not complexity.needs_tools
        and not complexity.has_images
    )
    model_name = cheap if use_cheap else strong
    reasons = list(complexity.reasons)
    if complexity.needs_tools or complexity.has_images:
        reasons.append("需要工具/图片能力 → 高性能档")
    return AutoDecision(
        model_name=model_name,
        level=complexity.level,
        score=complexity.score,
        chars=complexity.chars,
        needs_tools=complexity.needs_tools,
        has_images=complexity.has_images,
        strong_model=strong,
        cheap_model=cheap,
        reasons=reasons,
    )


__all__ = [
    "AUTO_MODEL_NAME",
    "AutoDecision",
    "Complexity",
    "classify_payload",
    "decide_auto",
    "is_auto_model",
    "pick_strong_cheap",
]
