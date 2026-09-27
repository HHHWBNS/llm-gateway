# ADR-0002 · 限流默认走进程内存，Redis 只在使用方显式开启时接入

- 状态：已接受
- 日期：2026-09-26（归位记录：2026-09-27，P13-21）
- 相关：`gateway/ratelimit/`（`memory_limiter.py` / `redis_limiter.py` / `ResilientLimiter`）、
  `gateway/config.py`（`redis_enabled` / `rate_limit_memory_fallback`）、
  erp-agent 的 [ADR-0005](../../../erp-agent/docs/adr/0005-llm-gateway-的-redis-依赖降为可选.md)、
  [KNOWN-GAPS G3](../KNOWN-GAPS.md)

## 背景

网关要对每个 API Key 限流（RPM / TPM / 月度 token 配额 / 并发流数）。常见默认答案是 Redis：
跨进程共享、带过期、原子扣减。但本项目有两条约束：

1. 工程标准（手册 01 §1.1.2）明确**不随意引入组件**：一个单人维护的系统，多一个有状态依赖
   就多一处"上线要装什么、挂了怎么办"；
2. 网关的实际部署形态是**单实例**（[ADR-0004](0004-单进程双监听器共享状态.md)），
   单实例下进程内存就能给出一致的语义。

## 决策

**默认 `GW_REDIS_ENABLED=false`**，限流全部由进程内存实现；Redis 是"要用才开"的选项：

- 默认：`ResilientLimiter(None, MemoryLimiter())` —— `backend=memory`、
  **`degraded=True` 会出现在 `/health` 与管理端**（降级必须看得见，不能静默）；
- 打开：`GW_REDIS_ENABLED=true` 时先 `ping`，通了走 Redis 滑窗，不通则按
  `GW_RATE_LIMIT_MEMORY_FALLBACK` 决定是否降级（默认降级 + WARNING）；
- 连续 3 次 Redis 命令失败才判定降级（避免一次网络抖动就把精确配额换成进程内存）。

## 代价与风险

- **内存限流是单实例语义**：计数只在本进程内。多实例部署会**按实例数放大配额**
  （每个实例各算一份），跨重启也会归零——所以"月度 token 配额"在多实例下**不精确**。
- 这个代价是**明示**的：`/health` 里 `limiter.degraded=true`、启动日志有说明、
  管理端首页有标志位；测试 `tests/test_critical_paths.py::test_memory_limiter_semantics_when_redis_is_disabled`
  把"两个实例互不可见"钉住，防止有人把它当 bug 顺手"修"掉。

## 推翻条件

- 真的要**多实例**（横向扩容、或滚动发布期间两个实例并存）→ 必须 `GW_REDIS_ENABLED=true`，
  且此时"跨实例精确月度配额"才成立；
- 出现"单实例被自己的限流误伤"（热 key 抖动）的实测证据 → 重新评估窗口算法。

## 证据

- `gateway/ratelimit/__init__.py::build_limiter`：不开启 Redis 时**不构造 Redis 客户端**（连不上也不阻塞启动）；
- `gateway/ratelimit/memory_limiter.py`：滑动窗口 RPM/TPM、月度配额、并发流槽；
- `tests/test_rate_limit.py`：内存语义 5 项常跑；Redis 语义 6 项在有 Redis 时跑；
- `tests/test_critical_paths.py`：入口级限流（429 且不转发）+ 内存单实例语义；
- 容器实测 `/health`：`{"limiter":{"backend":"memory","degraded":true,...}}`（与"降级要看得见"一致）。
