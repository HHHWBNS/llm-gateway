"""管理面：供应商与模型实例。

同库同进程，所以**没有下发这一步** —— 写进 `gw_provider` / `gw_model` 就是
网关读的那份数据，写完 `bump_version()` 让各实例清缓存重建即可。

模型实例的语义（和之前一致，容易混淆所以重复一遍）：
- 一条模型实例 = 「对外模型名 × 供应商」；
- 同一个对外名挂多条实例 = 负载均衡 + 故障转移；
- `priority` 越小越先尝试；同优先级内按 `weight` 平滑加权轮询；
- `weight = 0` 表示该实例不参与调度（临时摘除而不删配置）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ...adapters import get as get_adapter
from ...adapters import presets as presets
from ...core.capability_probe import probe_model_capabilities
from ...store.common import mask_secret, now_iso
from ..admin_common import (
    Pagination,
    governance_of,
    model_to_view,
    paged,
    plugins_view,
    provider_to_view,
    store_of,
)
from ..admin_schemas import (
    ModelBulkDelete,
    ModelCreate,
    ModelImport,
    ModelUpdate,
    ProviderCreate,
    ProviderProbe,
    ProviderUpdate,
    QuickAdd,
)
from ..admin_security import CurrentAdmin, require_permission, require_read

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin-config"])

_HEALTH_TIMEOUT_MS = 8000
# 拉模型清单比探活稍宽松：有的上游 /models 要遍历远端，慢一点
_PROBE_TIMEOUT_MS = 12000


@router.get("/plugins", summary="可用模型适配器插件")
async def list_plugins(_: CurrentAdmin = Depends(require_read)):
    """插件清单。**带默认上游地址** —— 控制台用它自动填「上游地址」，
    省得用户去翻文档记 `https://api.deepseek.com/v1` 这种字符串。"""
    return plugins_view()


@router.get("/provider-presets", summary="常见上游的预填信息（快速接入用）")
async def list_provider_presets(_: CurrentAdmin = Depends(require_read)):
    """常见上游的「名字 + 地址 + 要不要密钥」预填表。

    界面上的「快速接入」用它把「选一家 → 地址自动带上」这一步做成一次点击。
    这些**只是预填值**，页面上可改；上游改域名也不影响已有配置。
    """
    return presets.describe()


@router.post("/providers/probe", summary="探测上游：通不通、有哪些模型")
async def probe_upstream_candidate(
    payload: ProviderProbe,
    request: Request,
    # 需要 model.write：这是配置流程里的一步，且会把用户给的密钥发往该地址
    _: CurrentAdmin = Depends(require_permission("model.write")),
):
    """给「填地址」和「选模型」这两步用的探测接口。

    解决的问题很具体：**新增供应商时没人记得住 baseUrl，加模型实例时也没人知道
    上游有哪些模型 ID**。所以这里一次做两件事：

      1. 拿表单里的 plugin + baseUrl + apiKey（**不必先保存**）去请求上游的
         模型清单端点，把「地址对不对、密钥对不对」当场判出来；
      2. 把上游的模型 ID 列表返回给控制台，让用户**勾选**而不是手打。

    传了 `providerId` 且 `apiKey` 为空时，用库里已存的那个密钥 ——
    编辑已保存的供应商时不必重新输入密钥。

    **探测失败不等于不能接**：有些上游没有模型清单端点（HTTP 404），
    这种情况我们明确告诉用户可以手填模型名，对话调用不受影响。
    """
    store = store_of(request)
    api_key = payload.api_key

    if payload.provider_id is not None:
        existing = await store.providers.get(payload.provider_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="供应商不存在")
        if not api_key:
            api_key = existing.api_key
        # 地址留空表示"用已保存的那份"
        if not payload.base_url:
            payload.base_url = existing.base_url

    adapter = get_adapter(payload.plugin)
    started = time.monotonic()
    try:
        models, error = await adapter.list_models(
            base_url=payload.base_url,
            api_key=api_key,
            extra={},
            timeout_ms=_PROBE_TIMEOUT_MS,
        )
    except Exception as exc:  # noqa: BLE001 - 探测要把任何异常变成结论
        models, error = [], f"{type(exc).__name__}: {exc}"
    latency_ms = int((time.monotonic() - started) * 1000)

    # **刻意不写审计**：这是一个只读探测（不改任何数据），而控制台每次打开
    # 导入弹窗都会调它。给读操作写审计会把审计表刷成噪音 ——
    # 实测后果是「登录/建供应商」这些真正要紧的记录被挤出第一页，
    # 而审计日志的价值恰恰在于「能一眼看到谁改了什么」。
    # 写操作（quick-add / import / provider.create…）照常逐条留痕。
    return {
        "ok": error is None,
        "plugin": payload.plugin,
        "baseUrl": payload.base_url,
        "latencyMs": latency_ms,
        "count": len(models),
        "models": models,
        "error": error,
        # 给前端的行动建议，避免每种失败各写一套判断
        "hint": (
            "可以勾选下面的模型直接建实例"
            if error is None
            else (
                "这个上游没有模型清单端点。不影响对话调用：请手工填「上游模型名」"
                "（例如 deepseek-chat / gpt-4o-mini），或联系上游确认模型名"
                if "404" in (error or "")
                else "请检查上游地址与密钥是否正确、以及网关到上游的网络是否通"
            )
        ),
    }


# --------------------------------------------------------------------------- #
# 供应商
# --------------------------------------------------------------------------- #
@router.get("/providers", summary="供应商列表")
async def list_providers(
    request: Request,
    keyword: str | None = Query(default=None, max_length=64),
    enabled: bool | None = Query(default=None),
    pagination: Pagination = Depends(),
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    providers = await store.providers.list_all()
    models = await store.models.list_all()
    counts: dict[int, int] = {}
    for model in models:
        counts[model.provider_id] = counts.get(model.provider_id, 0) + 1

    items = providers
    if keyword:
        lowered = keyword.lower()
        items = [p for p in items if lowered in p.name.lower() or lowered in p.base_url.lower()]
    if enabled is not None:
        items = [p for p in items if p.enabled is enabled]
    total = len(items)
    page_items = items[pagination.offset : pagination.offset + pagination.limit]
    return paged(
        [provider_to_view(p, model_count=counts.get(p.id, 0)) for p in page_items],
        total,
        pagination,
    )


@router.post("/providers", status_code=201, summary="新增供应商")
async def create_provider(
    payload: ProviderCreate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    if await store.providers.get_by_name(payload.name) is not None:
        raise HTTPException(status_code=409, detail=f"供应商名已存在：{payload.name}")

    provider_id = await store.providers.create(
        name=payload.name,
        plugin=payload.plugin,
        base_url=payload.base_url,
        api_key=payload.api_key,
        extra=payload.extra,
        timeout_ms=payload.timeout_ms,
        connect_ms=payload.connect_ms,
        max_conns=payload.max_conns,
        enabled=payload.enabled,
        remark=payload.remark,
    )
    version = await store.bump_version(admin.name)
    await governance.audit(
        "provider.create",
        target_type="provider",
        target_id=provider_id,
        # 审计里也不能出现上游明文密钥
        after={
            "name": payload.name,
            "plugin": payload.plugin,
            "baseUrl": payload.base_url,
            "apiKey": mask_secret(payload.api_key or "") if payload.api_key else None,
            "enabled": payload.enabled,
        },
    )
    provider = await store.providers.get(provider_id)
    assert provider is not None
    return {**provider_to_view(provider), "configVersion": version}


@router.patch("/providers/{provider_id}", summary="修改供应商")
async def update_provider(
    provider_id: int,
    payload: ProviderUpdate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    before = await store.providers.get(provider_id)
    if before is None:
        raise HTTPException(status_code=404, detail="供应商不存在")

    changes: dict[str, Any] = {}
    for key, value in payload.model_dump(exclude_unset=True).items():
        if key == "api_key":
            # 三态：不传 = 不动；传空串 = 清除；传值 = 覆盖
            if value is None:
                continue
            changes["api_key_enc"] = value or None
        elif key == "extra":
            changes["extra_json"] = value or {}
        else:
            changes[key] = value
    if "name" in changes and changes["name"] != before.name:
        existing = await store.providers.get_by_name(changes["name"])
        if existing is not None and existing.id != provider_id:
            raise HTTPException(status_code=409, detail=f"供应商名已存在：{changes['name']}")

    await store.providers.update(provider_id, changes)
    version = await store.bump_version(admin.name)
    await governance.audit(
        "provider.update",
        target_type="provider",
        target_id=provider_id,
        before={
            "name": before.name,
            "baseUrl": before.base_url,
            "enabled": before.enabled,
            "timeoutMs": before.timeout_ms,
            "maxConns": before.max_conns,
        },
        after={k: ("***" if k == "api_key_enc" else v) for k, v in changes.items()},
    )
    provider = await store.providers.get(provider_id)
    assert provider is not None
    return {**provider_to_view(provider), "configVersion": version}


@router.delete("/providers/{provider_id}", summary="删除供应商（连带其模型实例）")
async def delete_provider(
    provider_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    before = await store.providers.get(provider_id)
    if before is None:
        raise HTTPException(status_code=404, detail="供应商不存在")
    cascade = [m.model_name for m in await store.models.list_all() if m.provider_id == provider_id]
    await store.providers.delete(provider_id)
    version = await store.bump_version(admin.name)
    await governance.audit(
        "provider.delete",
        target_type="provider",
        target_id=provider_id,
        before={"name": before.name, "baseUrl": before.base_url, "cascadeModels": cascade},
    )
    return {"ok": True, "deletedModels": len(cascade), "configVersion": version}


@router.post("/providers/{provider_id}/health", summary="立即健康检查该供应商")
async def check_provider_health(
    provider_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    provider = await store.providers.get(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="供应商不存在")
    state, error = await probe_provider(provider)
    await store.providers.mark_health(provider_id, state, error)
    await governance.audit(
        "provider.health",
        target_type="provider",
        target_id=provider_id,
        after={"state": state, "error": error},
    )
    return {"providerId": provider_id, "state": state, "error": error}


@router.post("/health-check", summary="批量健康检查所有启用供应商")
async def health_check_all(
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    providers = [p for p in await store.providers.list_all() if p.enabled]
    results = await asyncio.gather(*(probe_provider(p) for p in providers), return_exceptions=True)
    records = await store.models.list_all()
    summary: list[dict[str, Any]] = []
    for provider, result in zip(providers, results, strict=False):
        if isinstance(result, BaseException):
            state, error = "down", f"{type(result).__name__}: {result}"[:255]
        else:
            state, error = result
        await store.providers.mark_health(provider.id, state, error)
        # 调度按模型实例走，所以模型级健康要跟随供应商
        for record in records:
            if record.provider_id == provider.id:
                await store.models.mark_health(
                    record.id, state if state == "healthy" else "degraded", error=error
                )
        summary.append(
            {"providerId": provider.id, "name": provider.name, "state": state, "error": error}
        )
    healthy = sum(1 for item in summary if item["state"] == "healthy")
    await governance.audit(
        "gateway.health_check",
        target_type="gateway",
        after={"total": len(summary), "healthy": healthy},
    )
    return {"total": len(summary), "healthy": healthy, "items": summary}


async def probe_provider(provider) -> tuple[str, str | None]:  # type: ignore[no-untyped-def]
    """探测单个供应商，返回 (health_state, error)。

    - `healthy`：地址通、凭据可用；
    - `degraded`：地址通但被上游拒绝（多为密钥/权限问题）—— 要和「地址不通」区分开，
      否则运维会去查网络而不是查密钥；
    - `down`：连不上或超时。
    """
    adapter = get_adapter(provider.plugin)
    try:
        ok, error = await adapter.health(
            base_url=provider.base_url,
            api_key=provider.api_key,
            extra=provider.extra,
            timeout_ms=min(_HEALTH_TIMEOUT_MS, provider.timeout_ms),
        )
    except Exception as exc:  # noqa: BLE001 - 探活必须把任何异常变成结论
        return "down", f"{type(exc).__name__}: {exc}"[:255]
    if ok:
        return "healthy", None
    text = (error or "")[:255]
    return ("degraded" if "401" in text or "403" in text else "down"), text


# --------------------------------------------------------------------------- #
# 模型实例
# --------------------------------------------------------------------------- #
@router.get("/models", summary="模型实例列表")
async def list_models(
    request: Request,
    model_name: str | None = Query(default=None, max_length=128, alias="modelName"),
    provider_id: int | None = Query(default=None, ge=1, alias="providerId"),
    enabled: bool | None = Query(default=None),
    keyword: str | None = Query(default=None, max_length=64),
    pagination: Pagination = Depends(),
    _: CurrentAdmin = Depends(require_read),
):
    store = store_of(request)
    records = await store.models.list_all()
    # 控制台列表按**优先级升序**排 —— 这一列的语义就是「越小越先尝试」，
    # 按它排，表头往下读就是故障转移的尝试顺序。
    # 注意 `list_all()` 原本是 `ORDER BY model_name, priority, id`（先按对外模型名分组），
    # 那种排法优先级列看起来是乱的（99 / 1 / 100）。这里显式重排掉。
    # 次序键用 (对外模型名, id) 兜底：同优先级的行位置必须稳定，
    # 否则翻页时顺序会漂，用户会以为数据变了。
    # **必须在分页之前排** —— 只排当前页等于没排。
    records.sort(key=lambda m: (m.priority, m.model_name, m.id))
    if model_name:
        records = [m for m in records if model_name in m.model_name]
    if provider_id:
        records = [m for m in records if m.provider_id == provider_id]
    if enabled is not None:
        records = [m for m in records if m.enabled is enabled]
    if keyword:
        # 控制台搜索框是三个字段一起搜（对外名 / 上游名 / 供应商名）。
        # 只给 modelName 的话，搜供应商名会「明明配了却搜不到」——
        # 分页之后这个坑更隐蔽：前端不再有全量数据兜底，搜不到就是真的搜不到。
        needle = keyword.lower()
        records = [
            m
            for m in records
            if needle in m.model_name.lower()
            or needle in m.upstream_model.lower()
            or needle in (m.provider_name or "").lower()
        ]
    total = len(records)
    page_items = records[pagination.offset : pagination.offset + pagination.limit]
    return paged([model_to_view(m) for m in page_items], total, pagination)


@router.get("/route-table", summary="路由视图：对外模型名 → 候选链")
async def route_table(request: Request, _: CurrentAdmin = Depends(require_read)):
    store = store_of(request)
    records = await store.models.list_all(only_enabled=True)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        grouped.setdefault(record.model_name, []).append(
            {
                "modelId": record.id,
                "providerId": record.provider_id,
                "provider": record.provider_name,
                "plugin": record.plugin,
                "upstreamModel": record.upstream_model,
                "weight": record.weight,
                "priority": record.priority,
                "health": record.health_state,
                "supportsStream": record.supports_stream,
            }
        )
    return {
        "models": [
            {
                "modelName": name,
                "candidates": sorted(candidates, key=lambda c: (c["priority"], -c["weight"])),
            }
            for name, candidates in sorted(grouped.items())
        ]
    }


async def _create_model_instances(
    store,  # type: ignore[no-untyped-def]
    *,
    provider_id: int,
    upstream_models: list[str],
    aliases: dict[str, str] | None = None,
    weight: int,
    priority: int,
    enabled: bool = True,
    supports_stream: bool = True,
    price_in: float = 0.0,
    price_out: float = 0.0,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, str]]]:
    """批量建模型实例，返回 (created, skipped, failed)。

    抽出来给 `/models/import` 与 `/quick-add` 共用 —— 两处的语义必须一致：
    **已存在的跳过而不是报错**，单条失败不影响其它条，失败原因逐条带回去。
    """
    existing = {
        m.model_name
        for m in await store.models.list_all()
        if m.provider_id == provider_id
    }
    aliases = aliases or {}
    created: list[dict[str, Any]] = []
    skipped: list[str] = []
    failed: list[dict[str, str]] = []

    for upstream in upstream_models:
        upstream = (upstream or "").strip()
        if not upstream:
            continue
        outward = (aliases.get(upstream) or upstream).strip()[:128]
        if outward in existing:
            skipped.append(outward)
            continue
        try:
            model_id = await store.models.create(
                provider_id=provider_id,
                model_name=outward,
                upstream_model=upstream[:128],
                weight=weight,
                priority=priority,
                enabled=enabled,
                supports_stream=supports_stream,
                price_in=price_in,
                price_out=price_out,
            )
        except Exception as exc:  # noqa: BLE001 - 逐条失败不影响其它条
            failed.append({"model": outward, "error": f"{type(exc).__name__}: {exc}"})
            continue
        existing.add(outward)
        created.append({"id": model_id, "modelName": outward, "upstreamModel": upstream})
    return created, skipped, failed


async def _unique_provider_name(store, base: str) -> str:  # type: ignore[no-untyped-def]
    """给供应商取一个没被占用的名字（`deepseek` → `deepseek-2` → …）。

    为什么要自动改名而不是报 409：快速接入的目标就是"少问用户"，
    而"名字重复"对用户毫无意义 —— 它只是个标识。自动加后缀，用户想改随时能改。
    """
    candidate = base
    for _ in range(50):
        if await store.providers.get_by_name(candidate) is None:
            return candidate
        candidate = f"{base}-{len(candidate) + 1}"
    return f"{base}-{int(time.time())}"


@router.post("/quick-add", status_code=201, summary="快速接入：填密钥 + 选模型，一次建好")
async def quick_add(
    payload: QuickAdd,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    """像 IDE 里加模型那样接入一家上游。

    顺序：**先验证上游可连通**（拉一次模型清单）→ 再落库。
    反过来的话，一个拼错的地址会先在库里留下一条永远不健康的供应商，
    用户还得回头删掉。所以这里宁可让失败停在"什么都没建"。

    只填 key 与模型名也能用：地址由控制台的预设带上（预设来自
    `/provider-presets`），模型名由「抓取清单」选出来 —— 人要输入的只有密钥。
    """
    store = store_of(request)
    governance = governance_of(request, admin)

    # 1) 先探一次，确认地址与密钥是可用的
    adapter = get_adapter(payload.plugin)
    try:
        models, error = await adapter.list_models(
            base_url=payload.base_url,
            api_key=payload.api_key,
            extra={},
            timeout_ms=_PROBE_TIMEOUT_MS,
        )
    except Exception as exc:  # noqa: BLE001
        models, error = [], f"{type(exc).__name__}: {exc}"
    if error is not None:
        # 上游没实现 /models 时不阻塞（有人就是想手填模型名）——只要他给了模型名
        if not payload.models:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"连不上或取不到模型清单：{error}。"
                    "可以改成手工指定模型名后再试（模型清单端点不是所有上游都有）"
                ),
            )
        logger.warning("快速接入：探测失败但用户已指定模型名，继续。原因=%s", error)

    if not payload.models and models:
        # 用户没勾：默认取清单第一个，避免建出一条"没有模型"的空供应商
        payload.models = [models[0]]

    # 2) 建供应商（名字重复就自动加后缀）
    base_name = payload.name or (presets.get(payload.preset or "") or {}).get("key") or payload.plugin
    name = await _unique_provider_name(store, base_name)
    provider_id = await store.providers.create(
        name=name,
        plugin=payload.plugin,
        base_url=payload.base_url,
        api_key=payload.api_key,
        extra={},
        timeout_ms=300_000,
        connect_ms=10_000,
        max_conns=64,
        enabled=True,
        remark=f"快速接入（{payload.preset or payload.plugin}）",
    )

    # 3) 建模型实例
    created, skipped, failed = await _create_model_instances(
        store,
        provider_id=provider_id,
        upstream_models=payload.models,
        weight=payload.weight,
        priority=payload.priority,
        price_in=payload.price_in,
        price_out=payload.price_out,
    )
    version = await store.bump_version(f"{admin.name}:quick-add")
    await governance.audit(
        "provider.quick_add",
        target_type="provider",
        target_id=provider_id,
        # 审计里绝不出现上游密钥
        after={
            "preset": payload.preset,
            "name": name,
            "plugin": payload.plugin,
            "baseUrl": payload.base_url,
            "apiKey": mask_secret(payload.api_key or "") if payload.api_key else None,
            "models": [item["modelName"] for item in created],
            "skipped": skipped,
            "failed": failed,
        },
    )
    logger.info(
        "快速接入完成：%s（%s）地址=%s 新建模型 %d 条",
        name,
        payload.plugin,
        payload.base_url,
        len(created),
    )

    provider = await store.providers.get(provider_id)
    assert provider is not None
    return {
        "provider": provider_to_view(provider, model_count=len(created)),
        "created": created,
        "createdCount": len(created),
        "skipped": skipped,
        "failed": failed,
        "availableModels": models,
        "configVersion": version,
    }


@router.post("/models/import", status_code=201, summary="从上游模型清单批量建模型实例")
async def import_models(
    payload: ModelImport,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    """勾选上游模型 → 一次建好实例。

    解决的问题：**加模型实例时没人知道上游有哪些模型 ID**。
    控制台先调 `/providers/probe` 拿到清单，用户勾几个，再调这里批量落地。

    语义刻意做成「幂等 + 可解释」：
      · 对外模型名默认等于上游名（所见即所得），`aliases` 可以改成别名；
      · 已存在（同供应商 + 同对外名）的**跳过而不是报错**，并在响应里列出来，
        这样重复点「导入」不会炸，也不会悄悄多建一条；
      · 一次事务外逐条创建，任一条失败不影响其它条，失败原因逐条返回。

    价格是**导入后逐条改**的：不同模型单价差很多，这里只接受一个统一默认值，
    免得让人以为「导入时就配好了账单口径」。
    """
    store = store_of(request)
    governance = governance_of(request, admin)
    provider = await store.providers.get(payload.provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="供应商不存在")

    existing = {
        m.model_name
        for m in await store.models.list_all()
        if m.provider_id == payload.provider_id
    }

    created, skipped, failed = await _create_model_instances(
        store,
        provider_id=payload.provider_id,
        upstream_models=payload.upstream_models,
        aliases=payload.aliases,
        weight=payload.weight,
        priority=payload.priority,
        enabled=payload.enabled,
        supports_stream=payload.supports_stream,
        price_in=payload.price_in,
        price_out=payload.price_out,
    )

    version = await store.bump_version(f"{admin.name}:model.import")
    await governance.audit(
        "model.import",
        target_type="provider",
        target_id=payload.provider_id,
        after={
            "provider": provider.name,
            "requested": len(payload.upstream_models),
            "created": [item["modelName"] for item in created],
            "skipped": skipped,
            "failed": failed,
        },
    )
    logger.info(
        "从上游导入模型：供应商=%s 新建 %d 条，跳过已存在 %d 条，失败 %d 条",
        provider.name,
        len(created),
        len(skipped),
        len(failed),
    )
    return {
        "providerId": payload.provider_id,
        "providerName": provider.name,
        "created": created,
        "createdCount": len(created),
        "skipped": skipped,
        "failed": failed,
        "configVersion": version,
    }


@router.post("/models", status_code=201, summary="新增模型实例")
async def create_model(
    payload: ModelCreate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    if await store.providers.get(payload.provider_id) is None:
        raise HTTPException(status_code=404, detail="供应商不存在")
    if await store.models.routes_for(payload.model_name) and any(
        m.provider_id == payload.provider_id and m.model_name == payload.model_name
        for m in await store.models.list_all()
    ):
        raise HTTPException(
            status_code=409, detail=f"该供应商下已存在对外模型名 {payload.model_name}"
        )

    model_id = await store.models.create(
        provider_id=payload.provider_id,
        model_name=payload.model_name,
        upstream_model=payload.upstream_model,
        weight=payload.weight,
        priority=payload.priority,
        enabled=payload.enabled,
        supports_stream=payload.supports_stream,
        max_tokens_cap=payload.max_tokens_cap,
        context_window=payload.context_window,
        unit=payload.unit,
        price_in=payload.price_in,
        price_out=payload.price_out,
    )
    version = await store.bump_version(admin.name)
    await governance.audit(
        "model.create",
        target_type="model",
        target_id=model_id,
        after=payload.model_dump(),
    )
    record = await store.models.get(model_id)
    assert record is not None
    return {**model_to_view(record), "configVersion": version}


@router.patch("/models/{model_id}", summary="修改模型实例")
async def update_model(
    model_id: int,
    payload: ModelUpdate,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    before = await store.models.get(model_id)
    if before is None:
        raise HTTPException(status_code=404, detail="模型实例不存在")
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("provider_id") and await store.providers.get(changes["provider_id"]) is None:
        raise HTTPException(status_code=404, detail="供应商不存在")

    await store.models.update(model_id, changes)
    version = await store.bump_version(admin.name)
    await governance.audit(
        "model.update",
        target_type="model",
        target_id=model_id,
        before={
            "modelName": before.model_name,
            "upstreamModel": before.upstream_model,
            "weight": before.weight,
            "priority": before.priority,
            "enabled": before.enabled,
            "priceIn": before.price_in,
            "priceOut": before.price_out,
        },
        after=changes,
    )
    record = await store.models.get(model_id)
    assert record is not None
    return {**model_to_view(record), "configVersion": version}


@router.delete("/models/{model_id}", summary="删除模型实例")
async def delete_model(
    model_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    before = await store.models.get(model_id)
    if before is None:
        raise HTTPException(status_code=404, detail="模型实例不存在")
    await store.models.delete(model_id)
    version = await store.bump_version(admin.name)
    await governance.audit(
        "model.delete",
        target_type="model",
        target_id=model_id,
        before={"modelName": before.model_name, "provider": before.provider_name},
    )
    return {"ok": True, "configVersion": version}


@router.post("/models/bulk-delete", summary="批量删除模型实例（多选）")
async def bulk_delete_models(
    payload: ModelBulkDelete,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    """一次删掉勾选的多条模型实例。

    **为什么不是让控制台循环打 `DELETE /models/{id}`**：
      · 勾 181 条 = 181 次往返、**181 次配置版本推进**、**181 条审计**。
        版本每推进一次，其它网关实例就要重载一次配置 —— 删一批模型能刷屏；
      · 中途失败会留下「删了一半」的状态，而且没人知道删到哪了。

    这里一次事务、一次版本推进、一条审计（带完整 id 列表，事后能还原删了什么）。
    已经不存在的 id **不算错误**，放进 `notFound` 原样回报 ——
    多选状态下另一个管理员可能刚删过同一条，报 500 只会让人重试。
    """
    store = store_of(request)
    governance = governance_of(request, admin)

    wanted = set(payload.model_ids)
    records = [r for r in await store.models.list_all() if r.id in wanted]
    missing = sorted(wanted - {r.id for r in records})

    for record in records:
        await store.models.delete(record.id)

    version = await store.bump_version(f"{admin.name}:model.bulk-delete") if records else 0
    if records:
        await governance.audit(
            "model.bulk-delete",
            target_type="model",
            after={
                "count": len(records),
                "modelIds": [r.id for r in records],
                "modelNames": [r.model_name for r in records],
                "notFound": missing,
            },
        )
    logger.info(
        "批量删除模型实例：请求 %d 条，实际删除 %d 条，不存在 %d 条",
        len(wanted),
        len(records),
        len(missing),
    )
    return {"deleted": len(records), "notFound": missing, "configVersion": version}


# --------------------------------------------------------------------------- #
# 能力探测：能不能被「强制函数调用」的调用方用
# --------------------------------------------------------------------------- #
async def _probe_one_model(store, record):  # type: ignore[no-untyped-def]
    """探测一条模型实例，落库并返回 (supported, detail)。

    供应商配置变了（换地址/换密钥）之后能力也可能变，所以探测永远现打现测，
    不缓存结论 —— 代价是一次上游调用，换的是「结论不会过期」。
    """
    provider = await store.providers.get(record.provider_id)
    if provider is None:
        supported, detail = None, "供应商不存在"
    else:
        adapter = get_adapter(provider.plugin)
        probe = getattr(adapter, "probe_tools", None)
        if probe is None:
            supported, detail = None, f"适配器 {provider.plugin} 不支持能力探测"
        else:
            try:
                supported, detail = await probe(
                    base_url=provider.base_url,
                    api_key=provider.api_key,
                    extra=provider.extra,
                    timeout_ms=min(_HEALTH_TIMEOUT_MS, provider.timeout_ms),
                    upstream_model=record.upstream_model,
                )
            except Exception as exc:  # noqa: BLE001 - 探测必须把任何异常变成结论
                supported, detail = None, f"{type(exc).__name__}: {exc}"[:255]
    await store.models.mark_tools_probe(record.id, supported, detail)
    return supported, detail


@router.post("/models/{model_id}/tools-probe", summary="探测该模型能否用于强制函数调用")
async def probe_model_tools(
    model_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    """真发一次带 `tool_choice` 的最小请求，把结论落到 `gw_model`。

    和「健康检查」是**两件事**：健康只证明上游活着、模型能对话；
    而调用方（如 erp-agent）每次结构化调用都强制走函数调用，
    很多模型能聊天却拒绝 `tool_choice`。这类模型必须在选型时就筛掉。
    """
    store = store_of(request)
    governance = governance_of(request, admin)
    record = await store.models.get(model_id)
    if record is None:
        raise HTTPException(status_code=404, detail="模型实例不存在")
    supported, detail = await _probe_one_model(store, record)
    await governance.audit(
        "model.tools_probe",
        target_type="model",
        target_id=model_id,
        after={"modelName": record.model_name, "supportsTools": supported, "detail": detail},
    )
    fresh = await store.models.get(model_id)
    assert fresh is not None
    return {
        "modelId": model_id,
        "modelName": fresh.model_name,
        "upstreamModel": fresh.upstream_model,
        "supportsTools": supported,
        "detail": detail,
        "probedAt": fresh.tools_probe_at,
    }


# --------------------------------------------------------------------------- #
# 统一能力探测：对话 / 流式 / 工具 / 推理 / JSON / 视觉
# --------------------------------------------------------------------------- #
async def _run_capability_probe(store, record):  # type: ignore[no-untyped-def]
    provider = await store.providers.get(record.provider_id)
    if provider is None:
        result: dict[str, Any] = {
            "probedAt": now_iso(),
            "results": {
                key: {"status": "unknown", "detail": "供应商不存在", "latencyMs": None}
                for key in (
                    "chat",
                    "stream",
                    "tools",
                    "tools_auto",
                    "reasoning",
                    "json",
                    "vision",
                )
            },
        }
    else:
        result = await probe_model_capabilities(provider, record)
    await store.models.mark_capabilities(record.id, result)
    tools_result = result.get("results", {}).get("tools", {})
    tools_status = tools_result.get("status")
    supported = (
        True if tools_status == "supported" else False if tools_status == "unsupported" else None
    )
    await store.models.mark_tools_probe(record.id, supported, tools_result.get("detail"))
    return result


def _capability_status_summary(result: dict[str, Any]) -> dict[str, str]:
    return {
        key: str(value.get("status") or "unknown")
        for key, value in (result.get("results") or {}).items()
        if isinstance(value, dict)
    }


@router.post(
    "/models/{model_id}/capability-probe",
    summary="探测模型对话/流式/工具/推理/JSON/视觉能力",
)
async def probe_model_capabilities_api(
    model_id: int,
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    record = await store.models.get(model_id)
    if record is None:
        raise HTTPException(status_code=404, detail="模型实例不存在")
    result = await _run_capability_probe(store, record)
    await governance.audit(
        "model.capability_probe",
        target_type="model",
        target_id=model_id,
        after={
            "modelName": record.model_name,
            "statuses": _capability_status_summary(result),
            "probedAt": result.get("probedAt"),
        },
    )
    fresh = await store.models.get(model_id)
    assert fresh is not None
    return {
        "modelId": model_id,
        "modelName": fresh.model_name,
        "upstreamModel": fresh.upstream_model,
        "capabilities": result,
        "probedAt": result.get("probedAt"),
        "supportsTools": fresh.supports_tools,
    }


@router.post("/models/capability-probe", summary="批量探测所有启用模型的完整能力")
async def probe_all_models_capabilities(
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    records = [m for m in await store.models.list_all() if m.enabled]
    results = await asyncio.gather(
        *(_run_capability_probe(store, r) for r in records), return_exceptions=True
    )
    items: list[dict[str, Any]] = []
    status_counts: dict[str, dict[str, int]] = {}
    for record, result in zip(records, results, strict=False):
        if isinstance(result, BaseException):
            result = {
                "probedAt": now_iso(),
                "results": {
                    "chat": {
                        "status": "unknown",
                        "detail": f"{type(result).__name__}: {result}"[:240],
                    }
                },
            }
        summary = _capability_status_summary(result)
        for capability, status in summary.items():
            bucket = status_counts.setdefault(capability, {})
            bucket[status] = bucket.get(status, 0) + 1
        items.append(
            {
                "modelId": record.id,
                "modelName": record.model_name,
                "upstreamModel": record.upstream_model,
                "provider": record.provider_name,
                "capabilities": result,
                "probedAt": result.get("probedAt"),
            }
        )
    await governance.audit(
        "gateway.capability_probe",
        target_type="gateway",
        after={"total": len(items), "statuses": status_counts},
    )
    return {
        "total": len(items),
        "probedAt": now_iso(),
        "summary": status_counts,
        "items": items,
    }


@router.post("/models/tools-probe", summary="批量探测所有启用模型能否用于强制函数调用")
async def probe_all_models_tools(
    request: Request,
    admin: CurrentAdmin = Depends(require_permission("model.write")),
):
    store = store_of(request)
    governance = governance_of(request, admin)
    records = [m for m in await store.models.list_all() if m.enabled]
    results = await asyncio.gather(
        *(_probe_one_model(store, r) for r in records), return_exceptions=True
    )
    items: list[dict[str, Any]] = []
    for record, result in zip(records, results, strict=False):
        if isinstance(result, BaseException):
            supported, detail = None, f"{type(result).__name__}: {result}"[:255]
        else:
            supported, detail = result
        items.append(
            {
                "modelId": record.id,
                "modelName": record.model_name,
                "upstreamModel": record.upstream_model,
                "provider": record.provider_name,
                "supportsTools": supported,
                "detail": detail,
            }
        )
    usable = sum(1 for item in items if item["supportsTools"] is True)
    await governance.audit(
        "gateway.tools_probe",
        target_type="gateway",
        after={"total": len(items), "usable": usable},
    )
    return {"total": len(items), "usable": usable, "items": items}
