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

# 与 erp-agent 的版本**对齐发布**：v1.0.0-rc.1 = 两个仓库同一个候选版（SemVer 预发布，05 §5.4.1）。
# 正式发布时两边一起改成 1.0.0——版本号不一致会让"这次装的是哪一版"说不清。
__version__ = "1.0.0-rc.1"

__all__ = ["Settings", "__version__", "get_settings"]
