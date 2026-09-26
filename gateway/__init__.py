"""LLM 网关：OpenAI 兼容的模型接入层。

分层（依赖方向单向向下，不允许反向 import）：

    api/        HTTP 边界：鉴权、请求校验、响应整形
    core/       编排：路由、SSE 透传、旁路统计、告警评估
    adapters/   协议翻译：DeepSeek / OpenAI / Ollama 插件
    ratelimit/  Redis 滑动窗口限流（含内存降级）
    store/      数据访问：MySQL / SQLite 双后端
    db/         数据库契约与方言适配
"""

from .config import Settings, get_settings

__version__ = "1.0.0"

__all__ = ["Settings", "__version__", "get_settings"]
