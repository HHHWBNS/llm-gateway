"""管理面路由汇总（`/admin/v1/*`）。

整个管理面只有这一处装配点：新增模块 = 加一个 `admin_*.py` + 这里 include。

**刻意不用 router 级 `dependencies=[Depends(...)]`**：FastAPI 0.141 下这会让同路由里
`settings: Settings = Depends(get_settings)` 这类参数被误判成请求体字段，
合成 `Body_*` 包裹模型，调用方只看到难查的 422。权限用**参数级**依赖逐路由挂，
内网来源校验放在每个路由必经的 `get_store` 里（外加 main.py 的中间件双保险）。
"""

from __future__ import annotations

from fastapi import APIRouter

from . import admin_auth, admin_config, admin_keys, admin_monitoring

admin_router = APIRouter(prefix="/admin/v1")

admin_router.include_router(admin_auth.router)
admin_router.include_router(admin_config.router)
admin_router.include_router(admin_keys.router)
admin_router.include_router(admin_monitoring.router)


@admin_router.get("/ping", tags=["admin"], summary="管理面探活（含来源校验）")
async def admin_ping():
    return {"ok": True, "scope": "admin"}


__all__ = ["admin_router"]
