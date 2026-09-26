#!/usr/bin/env python
"""配完自检：一条命令回答「网关和调用方这两侧，名字配对齐了吗」。

**它解决的具体问题**：网关接进来以后，链路上有 5 处名字，其中 2 处必须逐字相同 ——

    ① 平台侧登记的「模型 ID」        ←→  ② 网关侧模型实例的「对外模型名」
    ③ 网关侧模型实例的「上游模型名」（发给上游的，可以和 ② 不同）
    ④ 网关侧供应商的「上游地址 + 上游密钥」
    ⑤ 网关侧密钥的「绑定模型」（留空 = 允许全部；填了就必须等于 ①）

不一致时的报错码各不相同（401 / 403 / 404 / 400），而且**失败是静默的**：
调用方会在自己那边熔断+兜底，用户只看到「没反应/变傻了」。这个脚本把
「哪一处没对齐、会报什么错」直接打出来，不用再去翻两个日志。

设计约定：

* **默认只读**：不写库、不改配置、不发对话请求；
* `--probe` 会真发一次上游的「强制函数调用」探测（**仍然不写库**），
  用来回答「这个模型能不能被需要强制函数调用的调用方用」；
* 平台侧（erp-agent）是可选的：找不到就跳过那一段并说明，
  **不猜、不假装检查过**。

退出码：0 = 没发现问题（可能有 WARN）；1 = 有 FAIL；2 = 自身出错。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from gateway.adapters import get as get_adapter  # noqa: E402
from gateway.config import load_settings  # noqa: E402
from gateway.store import Store  # noqa: E402

OK, WARN, FAIL, INFO = "通过", "注意", "失败", "信息"
_ICON = {OK: "[OK ]", WARN: "[WARN]", FAIL: "[FAIL]", INFO: "[ -- ]"}

_FINDINGS: list[tuple[str, str, str]] = []


def say(level: str, title: str, detail: str = "") -> None:
    _FINDINGS.append((level, title, detail))
    print(f"  {_ICON[level]} {title}" + (f"\n         {detail}" if detail else ""))


def head(title: str) -> None:
    print(f"\n{'=' * 74}\n  {title}\n{'=' * 74}")


# --------------------------------------------------------------------------- #
# 平台侧（erp-agent）只读读取：SQLite + .env，不 import 对方代码
# --------------------------------------------------------------------------- #
def default_platform_dir() -> Path | None:
    """网关和平台通常是同一个工作区下的兄弟目录；找不到就返回 None（不猜）。"""
    candidate = ROOT.parent / "erp-agent"
    if (candidate / "var" / "platform.db").is_file():
        return candidate
    return None


def read_platform(platform_dir: Path) -> dict[str, Any]:
    """读平台的供应商/模型登记与 .env 里的档位兜底模型名。

    **只读**：用 `mode=ro` 打开 SQLite，连 WAL 锁都不参与，不会打扰正在跑的进程。
    """
    db_path = platform_dir / "var" / "platform.db"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        providers = [dict(r) for r in conn.execute("SELECT * FROM llm_provider").fetchall()]
        models = [dict(r) for r in conn.execute("SELECT * FROM llm_model").fetchall()]
    finally:
        conn.close()

    env: dict[str, str] = {}
    env_path = platform_dir / ".env"
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip()
    return {"providers": providers, "models": models, "env": env, "db": db_path}


def platform_requests(platform: dict[str, Any]) -> list[dict[str, str]]:
    """按平台自己的路由规则**推算**「一次调用会请求哪个模型名」。

    规则（平台文档与代码一致）：档位供应商 → 默认供应商 → 其余启用的供应商；
    取该供应商下 `tier` 匹配且启用的模型，取不到就回落到 `.env` 的
    `MODEL_CHEAP` / `MODEL_STRONG`。

    这是**推算**而不是调用对方代码：规则哪天变了，这份输出会跟着偏，
    所以结果里标注了来源（`db` / `env`），和平台的 trace 用语一致。
    """
    providers = platform["providers"]
    models = platform["models"]
    env = platform["env"]

    def tier_model(provider_id: str, tier: str) -> str | None:
        for m in models:
            if m["provider_id"] == provider_id and (m.get("tier") or "") == tier and m.get("enabled"):
                return m["model_id"]
        return None

    out: list[dict[str, str]] = []
    for tier, env_key in (("cheap", "MODEL_CHEAP"), ("strong", "MODEL_STRONG")):
        tier_match = next((p for p in providers if (p.get("tier") or "") == tier and p.get("enabled")), None)
        default_match = next((p for p in providers if p.get("is_default")), None)
        ordered = []
        for p in (tier_match, default_match):
            if p is not None and p["id"] not in [x["id"] for x in ordered]:
                ordered.append(p)
        ordered += [
            p
            for p in providers
            if p.get("enabled") and p["id"] not in [x["id"] for x in ordered]
        ]
        for p in ordered:
            model = tier_model(p["id"], tier)
            if model:
                out.append(
                    {"tier": tier, "provider": p["name"], "model": model, "source": "db", "base_url": p["base_url"]}
                )
                break
            fallback = env.get(env_key, "")
            if fallback:
                out.append(
                    {
                        "tier": tier,
                        "provider": p["name"],
                        "model": fallback,
                        "source": "env",
                        "base_url": p["base_url"],
                    }
                )
                break
    return out


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
async def run(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = await Store.open(settings)
    try:
        head("一、网关这一侧（真实来源，非推算）")
        print(f"  后端：{store.db.name}")
        providers = await store.providers.list_all()
        models = await store.models.list_all()
        keys, _total = await store.keys.list_paged(limit=500, offset=0)

        print(f"\n  供应商 {len(providers)} 个：")
        for p in providers:
            key_state = "已配密钥" if p.has_key else "缺密钥"
            print(
                f"    #{p.id:<3} {p.name:<14} {p.plugin:<9} {p.base_url:<48} "
                f"{'启用' if p.enabled else '停用'} · {key_state} · 健康 {p.health_state}"
            )

        print(f"\n  模型实例 {len(models)} 个（对外名 → 上游名）：")
        for m in models:
            tools = {True: "函数调用支持", False: "函数调用不支持", None: "未探测"}[m.supports_tools]
            print(
                f"    #{m.id:<3} {m.model_name:<22} → {m.upstream_model:<26} @{m.provider_name:<10} "
                f"{'启用' if m.enabled else '停用'} · {tools}"
            )
            if m.supports_tools is False and m.tools_probe_error:
                print(f"         ↳ {m.tools_probe_error[:100]}")

        print(f"\n  密钥 {len(keys)} 个：")
        for k in keys:
            bound = "全部模型" if not k.allowed_models else "、".join(k.allowed_models)
            print(
                f"    #{k.id:<3} {k.name:<14} {k.key_prefix:<14} {k.status:<9} "
                f"rpm={k.rpm_limit} tpm={k.tpm_limit} 绑定={bound}"
            )

        gateway_names = {m.model_name for m in models if m.enabled}
        by_name = {m.model_name: m for m in models}

        # ------------------------------------------------------------------ #
        platform_dir = None if args.no_platform else Path(args.platform_dir) if args.platform_dir else default_platform_dir()
        if platform_dir is None:
            head("二、调用方（平台）这一侧")
            say(
                WARN,
                "没找到平台侧的 var/platform.db，已跳过对齐检查",
                "用 --platform-dir 指定平台目录，或加 --no-platform 明确跳过。"
                "**没有检查过 ≠ 检查通过**，别把这段当成 OK。",
            )
        else:
            platform = read_platform(platform_dir)
            head(f"二、调用方（平台）这一侧：{platform_dir}")

            # ① 平台请求的模型名 ←→ ② 网关的对外模型名
            print("\n  平台推算出的「一次调用会请求什么」：")
            requests = platform_requests(platform)
            for req in requests:
                mark = "在网关存在" if req["model"] in gateway_names else "**网关里没有这个名字**"
                print(
                    f"    {req['tier']:<7} {req['provider']:<14} 请求 {req['model']:<24} "
                    f"(来源 {req['source']}) → {mark}"
                )
            for req in requests:
                if req["model"] not in gateway_names:
                    say(
                        FAIL,
                        f"平台请求的模型名「{req['model']}」在网关没有启用中的模型实例",
                        f"来源：{req['tier']} 档 → {req['provider']}（{req['source']}）。"
                        "这个请求会被网关回 404；调用方连续失败还会触发自己的熔断。",
                    )
                else:
                    record = by_name[req["model"]]
                    if record.supports_tools is False:
                        say(
                            FAIL,
                            f"模型「{req['model']}」标记为不支持强制函数调用",
                            (record.tools_probe_error or "需要强制函数调用的调用方会在上游收到 400。")[:160],
                        )
                    elif record.supports_tools is None:
                        say(
                            WARN,
                            f"模型「{req['model']}」还没做过函数调用能力探测",
                            "在控制台对它点一次「探测能力」，或本脚本加 --probe 现测。"
                            "不探测的话，第一次真调用才发现不支持。",
                        )
                    else:
                        say(OK, f"模型「{req['model']}」在网关存在且支持强制函数调用")

            # ④ 平台供应商地址是否指向网关
            print("\n  平台登记的供应商：")
            for p in platform["providers"]:
                base = (p.get("base_url") or "").rstrip("/")
                key = p.get("api_key") or ""
                state = "启用" if p.get("enabled") else "停用"
                print(
                    f"    {p['name']:<14} {base:<34} {state} · "
                    f"密钥 {'已配(' + key[:11] + '…)' if key else '未配'} · 档位 {p.get('tier') or '-'}"
                    + ("（默认）" if p.get("is_default") else "")
                )

            gateway_urls = {f"http://127.0.0.1:{settings.port}/v1", f"http://localhost:{settings.port}/v1"}
            gw_providers = [p for p in platform["providers"] if (p.get("base_url") or "").rstrip("/") in gateway_urls]
            if not gw_providers:
                say(
                    FAIL,
                    "平台里没有任何供应商指向本网关的业务面",
                    f"期望地址形如 http://127.0.0.1:{settings.port}/v1（当前 GW_PORT={settings.port}）。"
                    "也就是说：**流量根本没经过网关**。",
                )
            else:
                say(
                    OK,
                    f"平台有 {len(gw_providers)} 个供应商指向本网关",
                    "、".join(p["name"] for p in gw_providers),
                )

            # ⑤ 平台那把 gw- 密钥，网关认不认
            for p in gw_providers:
                raw = p.get("api_key") or ""
                if len(raw) < 11:
                    say(FAIL, f"平台供应商「{p['name']}」没配密钥", "请求会被网关回 401。")
                    continue
                prefix = raw[:11]
                match = next((k for k in keys if k.key_prefix == prefix), None)
                if match is None:
                    say(
                        FAIL,
                        f"平台用的密钥 {prefix}… 在网关里不存在",
                        "对不上就是 401（密钥无效）——通常是被删掉或换了别的网关实例的库。",
                    )
                    continue
                if match.status != "active":
                    say(FAIL, f"平台用的密钥 {prefix}… 状态是 {match.status}", "吊销/停用的密钥会被网关拒绝。")
                elif match.allowed_models:
                    missing = [r["model"] for r in requests if r["model"] not in match.allowed_models]
                    if missing:
                        say(
                            FAIL,
                            f"密钥 {prefix}… 绑定了模型白名单，但平台会请求白名单外的名字",
                            f"不在白名单里的：{'、'.join(sorted(set(missing)))}。"
                            "网关会回 403 —— 这是最难查的一个错，因为请求审计里可能连记录都没有。",
                        )
                    else:
                        say(OK, f"密钥 {prefix}… 有效，且白名单覆盖平台会请求的模型名")
                else:
                    say(OK, f"密钥 {prefix}… 有效，未绑定模型白名单（允许全部）")

            # 上游额度这类外部状态提示
            if any((p.get("base_url") or "").find("dashscope") >= 0 for p in platform["providers"]):
                say(
                    INFO,
                    "上游是阿里云百炼：免费额度是**按模型**算的，用尽后所有调用 403",
                    "界面上看不出来，只能实测。本脚本加 --probe 会顺带暴露这个问题。",
                )

        # ------------------------------------------------------------------ #
        if args.probe:
            head("三、现测上游「强制函数调用」能力（不写库）")
            targets = [m for m in models if m.enabled]
            if not targets:
                say(WARN, "没有启用中的模型实例，没什么可测")
            for m in targets:
                provider = next((p for p in providers if p.id == m.provider_id), None)
                if provider is None:
                    say(WARN, f"{m.model_name}：供应商不存在，跳过")
                    continue
                adapter = get_adapter(provider.plugin)
                probe = getattr(adapter, "probe_tools", None)
                if probe is None:
                    say(WARN, f"{m.model_name}：适配器 {provider.plugin} 不支持能力探测")
                    continue
                supported, detail = await probe(
                    base_url=provider.base_url,
                    api_key=provider.api_key,
                    extra=provider.extra,
                    timeout_ms=min(30000, provider.timeout_ms),
                    upstream_model=m.upstream_model,
                )
                if supported is True:
                    say(OK, f"{m.model_name}（上游 {m.upstream_model}）支持强制函数调用")
                elif supported is False:
                    say(FAIL, f"{m.model_name}（上游 {m.upstream_model}）不能用于强制函数调用", detail or "")
                else:
                    say(WARN, f"{m.model_name}（上游 {m.upstream_model}）无法判定", detail or "")

        head("结论")
        fails = [f for f in _FINDINGS if f[0] == FAIL]
        warns = [f for f in _FINDINGS if f[0] == WARN]
        if fails:
            print(f"  {len(fails)} 项失败、{len(warns)} 项注意 —— 链路现在**配歪了**，逐条看上面的 [FAIL]。")
            return 1
        if warns:
            print(f"  0 项失败、{len(warns)} 项注意 —— 能跑，但上面 [WARN] 那几条值得处理。")
            return 0
        print("  全部通过。")
        return 0
    finally:
        await store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="配完自检：检查网关与调用方的模型名/密钥是否对齐",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--platform-dir",
        default="",
        help="调用方（erp-agent）目录，默认自动找同级目录 erp-agent",
    )
    parser.add_argument("--no-platform", action="store_true", help="只检查网关这一侧")
    parser.add_argument(
        "--probe",
        action="store_true",
        help="额外真发一次上游能力探测（只读：结论只打印，不写库）",
    )
    return parser


def main() -> int:
    if os.name == "nt":
        # 本机控制台默认 GBK，表意字符会炸；这里不假设调用方设了 PYTHONIOENCODING
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
    args = build_parser().parse_args()
    try:
        return asyncio.run(run(args))
    except Exception as exc:  # noqa: BLE001
        print(f"\n自检自身出错：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
