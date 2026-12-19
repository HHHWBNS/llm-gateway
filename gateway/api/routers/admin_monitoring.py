"""管理面：监控大盘、审计日志、账单报表、告警规则。

数据来源分三类，页面上要分得清（数字对不上时要能归因）：

1. **落库事实**（`gw_request_log` 聚合）：请求量、token、成本、错误率、TTFT 分位；
2. **进程实时指标**（`MetricsWindow` / `Router`）：活跃 SSE 连接、在飞并发、熔断器。
   多实例部署时这是**单实例视角**，响应里用 `scope=instance` 明确标注；
3. **限流后端状态**：是否降级到内存限流 —— 直接决定配额数字是否可信。

现在数据面与管理面同库，所以审计/账单**直接查事实表**，没有「副本 + 水位线」这一层
（拆分方案里那是为了不在网关库跑报表查询，单机规模下是纯开销）。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from ...store.billing import month_bounds, report_to_csv
from ...store.common import as_text, day_start, load_json, utcnow
from ..admin_common import (
    Pagination,
    governance_of,
    jobs_of,
    paged,
    parse_time_param,
    store_of,
)
from ..admin_schemas import AlertRuleCreate, AlertRuleUpdate
from ..admin_security import CurrentAdmin, require_permission, require_read

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin-monitoring"])

_WINDOWS = {"5m": 300, "15m": 900, "1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}


def _window_seconds(name: str | None, default: int = 900) -> int:
    if not name:
        return default
    return _WINDOWS.get(name, default)


def _csv_response(text: str, filename: str) -> PlainTextResponse:
    """CSV 带 BOM，Excel 打开才不乱码。"""
    return PlainTextResponse(
        "\ufeff" + text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# --------------------------------------------------------------------------- #
# 大盘
# --------------------------------------------------------------------------- #
@router.get("/dashboard/overview", summary="大盘总览")
async def overview(
    request: Request,
    window: str = Query(default="15m", description="5m/15m/1h/6h/24h/7d"),
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    gateway = getattr(request.app.state, "gw_gateway", None)
    settings = getattr(request.app.state, "settings", None)
    seconds = _window_seconds(window)

    snapshot = await store.logs.snapshot(seconds)
    runtime: dict[str, Any] = {}
    if gateway is not None:
        live = gateway.runtime_snapshot()
        router_snapshot = gateway.router.snapshot()
        limiter = gateway.limiter
        runtime = {
            "activeStreams": live["active_streams"],
            "totalStreams": live["total_streams"],
            "ttftP95Ms": live["ttft_p95_ms"],
            "auditQueue": live["ledger"],
            "breakers": router_snapshot.breakers,
            "inflight": router_snapshot.inflight,
            "counters": router_snapshot.counts,
            "limiter": {
                "backend": limiter.backend,
                "degraded": limiter.degraded,
                "reason": limiter.degrade_reason,
            },
            # 多实例部署时以上只是本实例视角
            "scope": "instance",
        }

    providers = await store.providers.list_all()
    models = await store.models.list_all()
    _keys, key_total = await store.keys.list_paged(limit=1, offset=0)
    events, _event_total = await store.alerts.list_events(limit=10)
    jobs = jobs_of(request)

    return {
        "window": window,
        "windowSec": seconds,
        "generatedAt": utcnow().isoformat(),
        "metrics": snapshot.as_dict,
        "byModel": await store.logs.by_model(seconds, limit=10),
        "byKey": await store.logs.by_key(seconds, limit=10),
        "statusBreakdown": await store.logs.status_breakdown(seconds),
        "gatewayRuntime": runtime,
        "configVersion": await store.config_version(),
        "protection": {
            "breakerFailuresThreshold": getattr(settings, "breaker_failure_threshold", None),
            "breakerCooldownSec": getattr(settings, "breaker_cooldown_sec", None),
            "maxFailoverAttempts": getattr(settings, "max_failover_attempts", None),
            "retryLimit": getattr(settings, "retry_limit", None),
            "retryBackoffMs": getattr(settings, "retry_backoff_ms", None),
        },
        "backgroundJobs": (
            {
                "configReloads": jobs.stats.get("configReloads"),
                "healthChecks": jobs.stats.get("healthChecks"),
                "alertsFired": jobs.stats.get("alertsFired"),
                "lastRollup": jobs.stats.get("lastRollup"),
                "purgedRows": jobs.stats.get("purgedRows"),
                "lastPurge": jobs.stats.get("lastPurge"),
            }
            if jobs is not None
            else None
        ),
        "retention": {
            "logRetentionDays": getattr(settings, "log_retention_days", None),
            "conversationRetentionDays": getattr(settings, "conversation_retention_days", None),
            "note": "0 表示永久保留；清理由进程内后台任务按 GW_RETENTION_INTERVAL_SEC 周期执行",
        },
        "inventory": {
            "providers": len(providers),
            "providersEnabled": sum(1 for p in providers if p.enabled),
            "providersUnhealthy": sum(
                1 for p in providers if p.health_state in ("down", "degraded")
            ),
            "models": len(models),
            "modelsEnabled": sum(1 for m in models if m.enabled),
            "keys": key_total,
        },
        "recentAlerts": [_shape_alert_event(e) for e in events],
    }


@router.get("/dashboard/timeseries", summary="时间序列（请求/错误/token/成本/TTFT）")
async def timeseries(
    request: Request,
    window: str = Query(default="1h"),
    buckets: int = Query(default=12, ge=2, le=96),
    model_name: str | None = Query(default=None, max_length=128, alias="modelName"),
    _: CurrentAdmin = Depends(require_read),
):
    seconds = _window_seconds(window, 3600)
    series = await store_of(request).logs.timeseries(
        seconds, buckets=buckets, model_name=model_name
    )
    return {"window": window, "windowSec": seconds, "buckets": buckets, "series": series}


@router.get("/dashboard/models", summary="分模型指标明细（含候选实例与熔断状态）")
async def model_metrics(
    request: Request,
    window: str = Query(default="1h"),
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    gateway = getattr(request.app.state, "gw_gateway", None)
    seconds = _window_seconds(window, 3600)
    rows = await store.logs.by_model(seconds, limit=50)
    records = await store.models.list_all()
    breakers: dict[str, dict[str, Any]] = {}
    inflight: dict[str, int] = {}
    if gateway is not None:
        snapshot = gateway.router.snapshot()
        breakers = {item["key"]: item for item in snapshot.breakers}
        inflight = snapshot.inflight

    enriched = []
    for row in rows:
        name = row.get("modelName") or ""
        instances = []
        for record in records:
            if record.model_name != name:
                continue
            breaker = breakers.get(f"{record.provider_id}:{record.id}")
            instances.append(
                {
                    "modelId": record.id,
                    "providerId": record.provider_id,
                    "providerName": record.provider_name,
                    "plugin": record.plugin,
                    "weight": record.weight,
                    "priority": record.priority,
                    "enabled": record.enabled,
                    "health": record.health_state,
                    "p95TtftMs": record.p95_ttft_ms,
                    "breaker": breaker["state"] if breaker else "closed",
                    "inflight": int(inflight.get(str(record.provider_id), 0) or 0),
                }
            )
        enriched.append({**row, "instances": instances})
    return {"window": window, "windowSec": seconds, "models": enriched}


@router.post("/dashboard/breakers/reset", summary="重置所有熔断器")
async def reset_breakers(
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    gateway = getattr(request.app.state, "gw_gateway", None)
    if gateway is None:  # pragma: no cover
        raise HTTPException(status_code=503, detail="网关核心未初始化")
    count = gateway.router.reset_breakers()
    await governance_of(request, admin).audit(
        "breaker.reset", target_type="gateway", after={"cleared": count}
    )
    return {"ok": True, "cleared": count, "message": "熔断器已全部重置为闭合状态"}


@router.post("/dashboard/flush", summary="立即刷盘审计队列")
async def flush_ledger(
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    gateway = getattr(request.app.state, "gw_gateway", None)
    if gateway is None:  # pragma: no cover
        raise HTTPException(status_code=503, detail="网关核心未初始化")
    written = await gateway.ledger.flush_once()
    await governance_of(request, admin).audit(
        "gateway.flush", target_type="gateway", after={"written": written}
    )
    return {"ok": True, "written": written, "pending": gateway.ledger.pending}


@router.get("/dashboard/config-version", summary="配置版本")
async def config_version(request: Request, _: CurrentAdmin = Depends(require_read)):
    return {"version": await store_of(request).config_version(), "serverTime": utcnow().isoformat()}


# --------------------------------------------------------------------------- #
# 审计日志
# --------------------------------------------------------------------------- #
@router.get("/logs/requests", summary="请求审计日志")
async def list_request_logs(
    request: Request,
    trace_id: str | None = Query(default=None, max_length=64, alias="traceId"),
    key_id: int | None = Query(default=None, ge=1, alias="keyId"),
    model_name: str | None = Query(default=None, max_length=128, alias="modelName"),
    status_filter: str | None = Query(default=None, alias="status", max_length=32),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    pagination: Pagination = Depends(),
    _: CurrentAdmin = Depends(require_read),
):
    rows, total = await store_of(request).logs.search(
        trace_id=trace_id,
        key_id=key_id,
        model_name=model_name,
        status=status_filter,
        start=parse_time_param(start),
        end=parse_time_param(end, end_of_day=True),
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return paged([_shape_log(r) for r in rows], total, pagination)


@router.get("/logs/requests/{trace_id}", summary="按 traceId 检索详情（含对话采样）")
async def get_request_log(
    trace_id: str,
    request: Request,
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    record = await store.logs.get_by_trace(trace_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"未找到 traceId={trace_id} 的记录")
    audits, _total = await store.audit.search(target_id=trace_id, limit=50, offset=0)
    return {
        "source": "gateway",
        "request": _shape_log(record),
        "conversation": record.get("conversation"),
        "relatedAdminActions": [_shape_audit(a) for a in audits],
    }


@router.get("/logs/admin", summary="管理端操作审计")
async def list_admin_audits(
    request: Request,
    actor: str | None = Query(default=None, max_length=64),
    action: str | None = Query(default=None, max_length=64),
    result: str | None = Query(default=None, max_length=16),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    pagination: Pagination = Depends(),
    _: CurrentAdmin = Depends(require_read),
):
    rows, total = await store_of(request).audit.search(
        actor=actor,
        action=action,
        result=result,
        start=parse_time_param(start),
        end=parse_time_param(end, end_of_day=True),
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return paged([_shape_audit(r) for r in rows], total, pagination)


@router.get("/logs/conversations", summary="对话采样日志")
async def list_conversations(
    request: Request,
    model_name: str | None = Query(default=None, max_length=128, alias="modelName"),
    pagination: Pagination = Depends(),
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    where = ""
    params: tuple = ()
    if model_name:
        where = " WHERE model_name = ?"
        params = (model_name,)
    total = int(
        await store.db.fetch_val(f"SELECT COUNT(*) FROM gw_conversation_log{where}", params) or 0
    )
    rows = await store.db.fetch_all(
        "SELECT id, trace_id, key_id, model_name, messages, response_text, created_at "
        f"FROM gw_conversation_log{where} ORDER BY id DESC "
        f"LIMIT {int(pagination.limit)} OFFSET {int(pagination.offset)}",
        params,
    )
    return paged([_shape_conversation(r) for r in rows], total, pagination)


@router.get("/logs/stats", summary="日志概览（状态分布与旁路队列）")
async def log_stats(
    request: Request,
    window: str = Query(default="1h"),
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    gateway = getattr(request.app.state, "gw_gateway", None)
    settings = getattr(request.app.state, "settings", None)
    seconds = _window_seconds(window, 3600)
    return {
        "window": window,
        "windowSec": seconds,
        "statusBreakdown": await store.logs.status_breakdown(seconds),
        "ledger": gateway.ledger.stats.as_dict if gateway is not None else None,
        "conversationSampleRate": getattr(settings, "conversation_sample_rate", None),
        "retention": {
            "logRetentionDays": getattr(settings, "log_retention_days", None),
            "conversationRetentionDays": getattr(settings, "conversation_retention_days", None),
        },
    }


@router.post("/logs/purge", summary="按保留期立即清理日志（也可只做演练）")
async def purge_logs(
    request: Request,
    days: int | None = Query(default=None, ge=1, le=3650, description="请求日志保留天数，缺省用配置值"),
    conversation_days: int | None = Query(
        default=None, ge=1, le=3650, alias="conversationDays", description="对话采样保留天数"
    ),
    dry_run: bool = Query(default=False, alias="dryRun", description="只统计会删多少行，不真删"),
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    """手动触发保留期清理。

    两个用途：
    - **运维**：磁盘告警时立刻清一次，不必等后台任务的下一个周期；
    - **演练**：`dryRun=true` 先看会删多少行 —— 删除不可逆，
      「先看再删」比事后解释容易得多。

    注意清理的是**审计事实表**：删掉就查不到了。保留期的取舍属于合规决策，
    不是技术决策，所以这里把 `days` 开放出来让调用方显式指定。
    """
    store = store_of(request)
    settings = getattr(request.app.state, "settings", None)
    log_days = days if days is not None else int(getattr(settings, "log_retention_days", 30) or 30)
    conv_days = (
        conversation_days
        if conversation_days is not None
        else int(getattr(settings, "conversation_retention_days", 7) or 7)
    )
    log_cutoff = _cutoff(log_days)
    conv_cutoff = _cutoff(conv_days)

    if dry_run:
        logs_count = await _count_before(store, "gw_request_log", log_cutoff)
        conv_count = await _count_before(store, "gw_conversation_log", conv_cutoff)
        return {
            "dryRun": True,
            "logRetentionDays": log_days,
            "conversationRetentionDays": conv_days,
            "wouldDelete": {"requests": logs_count, "conversations": conv_count},
            "note": "演练未删除任何数据",
        }

    removed_logs = await store.logs.purge_before(log_cutoff)
    removed_conv = await store.conversations.purge_before(conv_cutoff)
    await governance_of(request, admin).audit(
        "logs.purge",
        target_type="gateway",
        after={
            "logRetentionDays": log_days,
            "conversationRetentionDays": conv_days,
            "deletedRequests": removed_logs,
            "deletedConversations": removed_conv,
        },
    )
    logger.warning(
        "管理员 %s 手动清理日志：请求 %d 行（>%d 天）、对话 %d 行（>%d 天）",
        admin.name,
        removed_logs,
        log_days,
        removed_conv,
        conv_days,
    )
    return {
        "dryRun": False,
        "logRetentionDays": log_days,
        "conversationRetentionDays": conv_days,
        "deleted": {"requests": removed_logs, "conversations": removed_conv},
    }


def _cutoff(days: int) -> str:
    from datetime import timedelta

    return (utcnow() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


async def _count_before(store, table: str, cutoff: str) -> int:  # type: ignore[no-untyped-def]
    return int(
        await store.db.fetch_val(
            f"SELECT COUNT(*) FROM {table} WHERE created_at < ?", (cutoff,)
        )
        or 0
    )


# --------------------------------------------------------------------------- #
# 账单
# --------------------------------------------------------------------------- #
@router.get("/billing/report", summary="成本报表")
async def billing_report(
    request: Request,
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    key_id: int | None = Query(default=None, ge=1, alias="keyId"),
    model_name: str | None = Query(default=None, max_length=128, alias="modelName"),
    source: str = Query(default="realtime", pattern="^(realtime|daily)$"),
    _: CurrentAdmin = Depends(require_read),
):
    start_date = (start or day_start(6))[:10]
    end_date = (end or day_start(0))[:10]
    return await store_of(request).billing.report(
        start_date=start_date,
        end_date=end_date,
        key_id=key_id,
        model_name=model_name,
        source=source,
    )


@router.get("/billing/monthly", summary="本月用量总览（密钥维度含配额占比）")
async def billing_monthly(
    request: Request,
    month: str | None = Query(default=None, description="YYYY-MM，缺省本月"),
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    target = month or utcnow().strftime("%Y-%m")
    start, end = month_bounds(target)
    report = await store.billing.report(start_date=start, end_date=end, source="realtime")

    # 只取「本月有配额或有用量」的密钥；不吊销的、已吊销的都列出，
    # 让运维能看出「配额被谁吃掉了」以及历史密钥的残留用量。
    keys, _total = await store.keys.list_paged(limit=500, offset=0)
    rows = []
    for key in keys:
        tokens, _requests = await store.logs.tokens_and_requests_since(
            f"{target}-01 00:00:00", key_id=key.id
        )
        rows.append(
            {
                "keyId": key.id,
                "name": key.name,
                "keyPrefix": key.key_prefix,
                "status": key.status,
                "monthTokensUsed": tokens,
                "monthlyTokenQuota": key.monthly_token_quota,
                "usageRatio": (
                    round(tokens / key.monthly_token_quota, 4) if key.monthly_token_quota > 0 else None
                ),
            }
        )
    return {"month": target, "range": {"start": start, "end": end}, "report": report, "keys": rows}


@router.get("/billing/export", summary="导出成本报表 CSV")
async def export_billing(
    request: Request,
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    key_id: int | None = Query(default=None, ge=1, alias="keyId"),
    model_name: str | None = Query(default=None, max_length=128, alias="modelName"),
    source: str = Query(default="daily", pattern="^(realtime|daily)$"),
    admin: CurrentAdmin = Depends(require_permission("billing.export")),
):
    store = store_of(request)
    start_date = (start or day_start(29))[:10]
    end_date = (end or day_start(0))[:10]
    if source == "daily":
        try:
            # 导出前先滚今天与昨天，保证最新数据在报表里
            await store.billing.rollup_day(day_start(0))
            await store.billing.rollup_day(day_start(1))
        except Exception as exc:  # noqa: BLE001 - 滚动失败不阻断导出
            logger.warning("导出前滚动账单失败（用已有聚合数据继续）：%s", exc)

    report = await store.billing.report(
        start_date=start_date,
        end_date=end_date,
        key_id=key_id,
        model_name=model_name,
        source=source,
    )
    await governance_of(request, admin).audit(
        "billing.export",
        target_type="billing",
        target_id=f"{start_date}~{end_date}",
        after={"source": source, "requests": report["summary"]["requests"], "cost": report["summary"]["cost"]},
    )
    return _csv_response(report_to_csv(report), f"billing-{start_date}_{end_date}.csv")


@router.post("/billing/rollup", summary="立即滚动账单聚合")
async def rollup(
    request: Request,
    days: int = Query(default=2, ge=1, le=90),
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    rows = await store.billing.rollup_range(days)
    await governance_of(request, admin).audit(
        "billing.rollup", target_type="billing", after={"days": days, "rows": rows}
    )
    return {"ok": True, "days": days, "rows": rows}


# --------------------------------------------------------------------------- #
# 告警
# --------------------------------------------------------------------------- #
@router.get("/alerts/rules", summary="告警规则列表")
async def list_alert_rules(request: Request, _: CurrentAdmin = Depends(require_read)):
    return [_rule_view(r) for r in await store_of(request).alerts.list_all()]


@router.post("/alerts/rules", status_code=201, summary="新增告警规则")
async def create_alert_rule(
    payload: AlertRuleCreate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("alert.write")),
):
    store = store_of(request)
    rule_id = await store.alerts.create(payload.model_dump())
    await governance_of(request, admin).audit(
        "alert.create", target_type="alert", target_id=rule_id, after=payload.model_dump()
    )
    rule = await store.alerts.get(rule_id)
    assert rule is not None
    return _rule_view(rule)


@router.patch("/alerts/rules/{rule_id}", summary="修改告警规则")
async def update_alert_rule(
    rule_id: int,
    payload: AlertRuleUpdate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("alert.write")),
):
    store = store_of(request)
    before = await store.alerts.get(rule_id)
    if before is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    changes = payload.model_dump(exclude_unset=True)
    await store.alerts.update(rule_id, changes)
    await governance_of(request, admin).audit(
        "alert.update",
        target_type="alert",
        target_id=rule_id,
        before={"threshold": before.threshold, "enabled": before.enabled, "metric": before.metric},
        after=changes,
    )
    rule = await store.alerts.get(rule_id)
    assert rule is not None
    return _rule_view(rule)


@router.delete("/alerts/rules/{rule_id}", summary="删除告警规则")
async def delete_alert_rule(
    rule_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("alert.write")),
):
    store = store_of(request)
    before = await store.alerts.get(rule_id)
    await store.alerts.delete(rule_id)
    await governance_of(request, admin).audit(
        "alert.delete", target_type="alert", target_id=rule_id, before={"name": before.name} if before else None
    )
    return {"ok": True}


@router.get("/alerts/events", summary="告警事件列表")
async def list_alert_events(
    request: Request,
    severity: str | None = Query(default=None),
    pagination: Pagination = Depends(),
    _: CurrentAdmin = Depends(require_read),
):
    events, total = await store_of(request).alerts.list_events(
        limit=pagination.limit, offset=pagination.offset, severity=severity
    )
    return paged([_shape_alert_event(e) for e in events], total, pagination)


@router.get("/alerts/evaluate", summary="立即评估告警规则")
async def evaluate_now(request: Request, _: CurrentAdmin = Depends(require_read)):
    from ...core.alerts_eval import evaluate_rules

    gateway = getattr(request.app.state, "gw_gateway", None)
    fired = await evaluate_rules(store_of(request), gateway)
    return {"fired": fired, "count": len(fired)}


def _rule_view(rule) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return {
        "id": rule.id,
        "name": rule.name,
        "metric": rule.metric,
        "scopeType": rule.scope_type,
        "scopeValue": rule.scope_value,
        "comparator": rule.comparator,
        "threshold": rule.threshold,
        "windowSec": rule.window_sec,
        "minSamples": rule.min_samples,
        "severity": rule.severity,
        "enabled": rule.enabled,
        "createdAt": rule.created_at,
        "updatedAt": rule.updated_at,
    }


def _shape_audit(row: dict[str, Any]) -> dict[str, Any]:
    """管理操作审计行。

    `before_json` / `after_json` 在库里是文本，这里解析成对象再返回：
    让浏览器拿到「已经是 JSON 的东西」，而不是一段还得自己 `JSON.parse` 的字符串。
    `createdAt` 必须过 `as_text` —— MySQL 的 DATETIME 返回的是 `datetime` 对象。
    """
    return {
        "id": row.get("id"),
        "actorId": row.get("actor_id"),
        "actorName": row.get("actor_name"),
        "action": row.get("action"),
        "targetType": row.get("target_type"),
        "targetId": row.get("target_id"),
        "before": load_json(row.get("before_json"), None),
        "after": load_json(row.get("after_json"), None),
        "result": row.get("result"),
        "message": row.get("message"),
        "clientIp": row.get("client_ip"),
        "createdAt": as_text(row.get("created_at")),
    }


def _shape_conversation(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "traceId": row.get("trace_id"),
        "keyId": row.get("key_id"),
        "modelName": row.get("model_name"),
        "messages": load_json(row.get("messages"), []),
        "responseText": row.get("response_text"),
        "createdAt": as_text(row.get("created_at")),
    }


def _shape_alert_event(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "ruleId": row.get("rule_id"),
        "ruleName": row.get("rule_name"),
        "metric": row.get("metric"),
        "scopeType": row.get("scope_type"),
        "scopeValue": row.get("scope_value"),
        "value": row.get("value"),
        "threshold": row.get("threshold"),
        "severity": row.get("severity"),
        "message": row.get("message"),
        "createdAt": as_text(row.get("created_at")),
    }


def _shape_log(row: dict[str, Any]) -> dict[str, Any]:
    """把库行整成前端友好形状（camelCase + 布尔化）。

    注意 `createdAt` 用 `as_text` 归一：MySQL 的 DATETIME 会返回 datetime 对象，
    直接给前端会变成不可读的序列化结果。
    """
    return {
        "id": row.get("id"),
        "traceId": row.get("trace_id"),
        "keyId": row.get("key_id"),
        "keyPrefix": row.get("key_prefix"),
        "modelName": row.get("model_name"),
        "providerId": row.get("provider_id"),
        "providerName": row.get("provider_name"),
        "upstreamModel": row.get("upstream_model"),
        "isStream": bool(row.get("is_stream")),
        "status": row.get("status"),
        "httpStatus": row.get("http_status"),
        "errorCode": row.get("error_code"),
        "errorMessage": row.get("error_message"),
        "promptTokens": row.get("prompt_tokens"),
        "completionTokens": row.get("completion_tokens"),
        "totalTokens": row.get("total_tokens"),
        "usageSource": row.get("usage_source"),
        "ttftMs": row.get("ttft_ms"),
        "durationMs": row.get("duration_ms"),
        "retryCount": row.get("retry_count"),
        "candidateIndex": row.get("candidate_index"),
        "cost": float(row.get("cost") or 0),
        "clientIp": row.get("client_ip"),
        "userAgent": row.get("user_agent"),
        "requestId": row.get("request_id"),
        "clientAborted": bool(row.get("client_aborted")),
        "createdAt": as_text(row.get("created_at")),
    }
