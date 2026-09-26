"""DeepSeek 适配器。

协议与 OpenAI 完全兼容，差异只在默认地址、默认端点前缀和一个可选字段：
- `reasoning_content`（deepseek-reasoner 的思维链）由基类计入 token、不计入正文；
- 官方端点前缀是 `/v1`，与 OpenAI 一致，因此只改默认 base_url。
"""

from __future__ import annotations

from typing import Any

from .base import AdapterError, PreparedRequest, StreamEvent
from .openai_adapter import OpenAIAdapter, extract_usage


class DeepSeekAdapter(OpenAIAdapter):
    key = "deepseek"
    display_name = "DeepSeek"
    default_base_url = "https://api.deepseek.com/v1"
    requires_api_key = True

    def build_body(
        self,
        payload: dict[str, Any],
        upstream_model: str,
        stream: bool,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        body = super().build_body(payload, upstream_model, stream, extra)
        # deepseek-reasoner 不支持 temperature / top_p / presence_penalty 等采样参数，
        # 传了会 400。这是已知的上游限制，在这里挡掉而不是让每个调用方各自记着。
        if str(upstream_model).startswith("deepseek-reasoner"):
            for unsupported in (
                "temperature",
                "top_p",
                "presence_penalty",
                "frequency_penalty",
                "logit_bias",
                "logprobs",
                "top_logprobs",
            ):
                body.pop(unsupported, None)
        return body

    def parse_stream_chunk(self, data: str) -> StreamEvent:
        event = super().parse_stream_chunk(data)
        # 思维链增量在基类里已并入 text（用于 token 估算），这里保留原样返回，
        # 因为下游写的是上游原始字节，网关不重写内容。
        return event

    async def health(
        self,
        *,
        base_url: str,
        api_key: str | None,
        extra: dict[str, Any],
        timeout_ms: int,
    ) -> tuple[bool, str | None]:
        from .openai_adapter import probe_http

        # DeepSeek 的 /models 同样存在；401 表示地址通、密钥错
        return await probe_http(
            base_url=base_url,
            api_key=api_key,
            extra=extra,
            timeout_ms=timeout_ms,
            path="/models",
            accept_statuses=(200, 401, 403),
        )


__all__ = ["AdapterError", "DeepSeekAdapter", "extract_usage"]
