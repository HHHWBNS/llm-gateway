# ADR-0006 · 对外错误体统一 OpenAI 兼容形状

- 状态：已接受（**偏离已清除**：2026-09-27，P14-4）
- 日期：2026-09-27（P13-21 记录决策；P14-4 统一实现）
- 相关：`gateway/api/routers/chat_router.py`（`_error_response` / `PayloadTooLarge`）、
  `gateway/core/gateway.py::GatewayError.body`、[KNOWN-GAPS G20.2](../KNOWN-GAPS.md)、
  erp-agent 的待办 §七.26

## 背景

网关对外就是"一个 OpenAI 兼容端点"，调用方几乎都是现成 SDK（OpenAI SDK、LangChain、
各家自研客户端）。这些客户端**只认一种错误体**：

```json
{"error": {"message": "...", "type": "authentication_error", "code": "invalid_api_key", "param": null}}
```

如果某条错误路径返回别的形状（例如 FastAPI 默认的 `{"detail": "..."}`），
SDK 会取不到 `error.message`，把它显示成"未知错误"——**排障时最难查的一类问题**：
状态码是对的，报错文案是空的。

## 决策

**对外错误一律走 OpenAI 兼容形状**，并且：

- 上游错误经 `GatewayError` → `_error_response(...)`，带上 `code` 与 `type`
  （例如 `upstream_503` / `rate_limit_exceeded` / `quota_exceeded` / `model_not_found`）；
- 鉴权分支显式分码：`invalid_api_key` / `api_key_disabled` / `api_key_expired`（都 `401`）；
- 限流与配额带可机读的响应头（`X-RateLimit-*`、`X-Gateway-Quota`），
  让客户端不用解析文案就能知道"该退避还是该充值"；
- **内部异常兜底也走同一形状**（`internal_error`），并回写 `X-Trace-Id`——
  错误体形状统一的意义就是"客户端不需要为不同错误写不同解析"。

### 曾经的偏离（已于 2026-09-27 P14-4 清除）

**缺少密钥**那条分支原先写的是 `raise HTTPException(401, ...)`，因此返回 `{"detail": ...}`，
与上面承诺的形状不一致；**请求体过大**（413）同样如此。两处都已改成走 `_error_response`：

| 场景 | 现在返回 |
|---|---|
| 缺少密钥 | `401` + `error.code = missing_api_key`，并**保留** `WWW-Authenticate: Bearer` |
| 请求体超过 `GW_MAX_REQUEST_BYTES` | `413` + `error.code = request_too_large`（`PayloadTooLarge` 异常在端点里翻译） |

为什么现在才改：P13-20 的关键路径测试先把它**如实记下来**（避免"知道有问题但没人记得"），
P14-4 在 v1.0.1 冻结前统一——那时改一次即可，不用连带把四维准出重跑两遍。
教训写进 [KNOWN-GAPS G20.2](../KNOWN-GAPS.md)：**同一面上混两种错误形状**这种事，
只有"逐条路径断言形状"的测试才能发现。

## 代价与风险

- 统一形状意味着**不能用 FastAPI 的 `HTTPException` 表达对外错误**（它的 `detail` 形状固定），
  所以错误处理集中在 `_error_response` 一处——好处是"改一处、全对外生效"。
- 错误文案是**给用户看的**：文案里不要带上游 URL、密钥前缀等敏感信息
  （密钥相关一律只在审计里记哈希短摘要，见 [ADR-0007](0007-密钥只存哈希加短ttl缓存.md)）。

## 推翻条件

- 若将来要同时兼容多种客户端协议（例如 Anthropic Messages 形状）→ 按路径分协议解析，
  但每一路**仍然要自成一致**，不允许同一路上混两种形状。

## 证据

- `tests/test_critical_paths.py`：无效/禁用/过期/越权/限流/配额/上游错误各自断言
  `error.code` 与状态码；**缺密钥**（`missing_api_key`）与**请求体过大**（`request_too_large`）
  也各有一条正向断言（P14-4 之前，缺密钥那条是如实记录现状的反向断言）；
- `gateway/api/routers/chat_router.py`：模块 docstring 里"错误体是 OpenAI 兼容形状"这句
  现在**没有例外**，并写明两处曾偏离、何时统一。
