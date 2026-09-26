"""探测一个上游端点「能不能给这个网关用」，并指出会踩到哪几个坑。

用法（在 llm-gateway 目录）：

    python tools/probe_upstream.py --base-url http://your-cloud:8000/v1 --api-key sk-xxx
    python tools/probe_upstream.py --base-url https://api.deepseek.com/v1 --api-key sk-xxx
    python tools/probe_upstream.py --base-url http://127.0.0.1:11434/v1        # 无需密钥

**为什么需要它**：网关不关心上游是 DeepSeek、OpenAI 还是你自己云上的服务 ——
只要它说 OpenAI 的 HTTP 契约（`POST {base}/chat/completions`）就能接。
但实际接上去之前，有四件事**必须**先问清楚，否则你会遇到「配好了但时好时坏」：

  1. `GET {base}/models` 有没有？—— 网关的**健康检查**就靠它。
     没有这个端点不会导致调用失败，但页面上的「健康」会一直显示不可达，
     运维会以为上游挂了（这是最容易误判的一条）。
  2. 非流式调用能不能通、**返不返回 usage**？—— 不返回 usage 时网关按字符数估算，
     审计里会标 `estimated`，**账单口径会偏**。
  3. 流式 SSE 是不是标准形状（`data: {...}` + 末尾 `data: [DONE]`）？
     流式是网关的主路径，形状不对就没法原样透传。
  4. **接不接受 `stream_options.include_usage`**？网关为了保证流式也能拿到 usage，
     会**无条件**注入这个字段。部分自建实现（老版本 vLLM、一些代理）会因此 400。
     本脚本会分别试「带」和「不带」这个字段，明确告诉你是哪一种情况。

它只读：只发探活与两次最小对话请求（max_tokens 很小），不写任何数据。
退出码 0 = 这个上游能接；非 0 = 有阻塞项。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

PASSED: list[str] = []
FAILED: list[str] = []
WARNED: list[str] = []


def ok(name: str, detail: str = "") -> None:
    PASSED.append(name)
    print(f"  [通过] {name}{(' —— ' + detail) if detail else ''}")


def bad(name: str, detail: str = "") -> None:
    FAILED.append(f"{name} :: {detail}")
    print(f"  [阻塞] {name}{(' —— ' + detail) if detail else ''}")


def warn(name: str, detail: str = "") -> None:
    WARNED.append(f"{name} :: {detail}")
    print(f"  [注意] {name}{(' —— ' + detail) if detail else ''}")


def headers_for(api_key: str, extra_header: list[str]) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    for item in extra_header:
        if ":" in item:
            key, _, value = item.partition(":")
            headers[key.strip()] = value.strip()
    return headers


def main() -> int:
    parser = argparse.ArgumentParser(description="探测上游端点是否符合网关的要求")
    parser.add_argument("--base-url", required=True, help="上游基址，如 http://host:8000/v1")
    parser.add_argument("--api-key", default="", help="上游密钥（不需要就留空）")
    parser.add_argument("--model", default="", help="上游模型名；留空则用 /models 里的第一个")
    parser.add_argument("--header", action="append", default=[],
                        help="额外请求头，可重复：--header 'X-Api-Version: 2'")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    print("=" * 74)
    print("  上游端点探测（判断它能不能直接接进网关）")
    print(f"  基址：{base}")
    print(f"  鉴权：{'Bearer ***' if args.api_key else '（无）'}")
    print("=" * 74)

    try:
        import httpx
    except ImportError:
        print("需要 httpx（项目已依赖）：pip install httpx", file=sys.stderr)
        return 2

    headers = headers_for(args.api_key, args.header)
    model = args.model

    with httpx.Client(timeout=args.timeout) as client:
        # ---------- 1. /models ---------- #
        print("\n[1] GET {}/models（网关的健康检查就用它）".format(base))
        started = time.monotonic()
        try:
            resp = client.get(f"{base}/models", headers=headers)
            elapsed = int((time.monotonic() - started) * 1000)
            if resp.status_code == 200:
                try:
                    data = resp.json().get("data") or []
                except ValueError:
                    data = []
                ids = [str(item.get("id")) for item in data if isinstance(item, dict)][:10]
                ok("/models 可用", f"{elapsed}ms，报告 {len(data)} 个模型")
                if ids:
                    print(f"         前几个：{', '.join(ids)}")
                    if not model:
                        model = ids[0]
                        print(f"         （未指定 --model，用第一个：{model}）")
                else:
                    warn("/models 返回里没有 data[].id", "网关健康检查只看状态码，不受影响")
            elif resp.status_code in (401, 403):
                warn(
                    f"/models 返回 {resp.status_code}",
                    "网关会判为 degraded（地址通、凭据不对）。请核对 --api-key；"
                    "如果这个端点本来就不校验密钥，可以忽略",
                )
            elif resp.status_code == 404:
                warn(
                    "/models 返回 404",
                    "**这条最容易被误判**：对话调用通常是好的，但网关健康检查会一直显示"
                    "「不可达」。不影响请求，只是页面上的健康状态不可信",
                )
            else:
                warn(f"/models 返回 {resp.status_code}", resp.text[:120])
        except Exception as exc:  # noqa: BLE001
            bad("连不上上游", f"{type(exc).__name__}: {exc}")
            print("\n基址或网络有问题，后面的检查跳过。")
            return _summary()

        if not model:
            model = "default"

        payload = {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 8}

        # ---------- 2. 非流式 ---------- #
        print(f"\n[2] POST {base}/chat/completions（非流式，model={model}）")
        usage_seen = None
        try:
            started = time.monotonic()
            resp = client.post(f"{base}/chat/completions", headers=headers, json=payload)
            elapsed = int((time.monotonic() - started) * 1000)
            if resp.status_code == 200:
                body = resp.json()
                text = ""
                choices = body.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    text = str((choices[0].get("message") or {}).get("content") or "")[:40]
                ok("非流式调用可用", f"{elapsed}ms，返回内容={text!r}")
                usage_seen = body.get("usage")
                if isinstance(usage_seen, dict) and (
                    usage_seen.get("total_tokens") or usage_seen.get("prompt_tokens")
                ):
                    ok(
                        "返回 usage",
                        f"prompt={usage_seen.get('prompt_tokens')} "
                        f"completion={usage_seen.get('completion_tokens')} "
                        f"total={usage_seen.get('total_tokens')}",
                    )
                else:
                    warn(
                        "没有返回 usage",
                        "网关会退化成按字符数估算（审计里 usageSource=estimated），"
                        "**账单口径会偏**。若要用它做计量，需确认上游能否开启 usage 返回",
                    )
            else:
                bad("非流式调用失败", f"HTTP {resp.status_code}: {resp.text[:160]}")
        except Exception as exc:  # noqa: BLE001
            bad("非流式调用异常", f"{type(exc).__name__}: {exc}")

        # ---------- 3. 流式（带 stream_options，网关的默认行为） ---------- #
        def try_stream(use_stream_options: bool) -> tuple[int, int, bool, dict | None, str]:
            body = {**payload, "stream": True}
            if use_stream_options:
                body["stream_options"] = {"include_usage": True}
            chunks = 0
            done = False
            usage = None
            text_parts: list[str] = []
            try:
                with client.stream("POST", f"{base}/chat/completions", headers=headers, json=body) as resp:
                    if resp.status_code != 200:
                        return resp.status_code, 0, False, None, resp.read().decode("utf-8", "replace")[:160]
                    for line in resp.iter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            done = True
                            continue
                        chunks += 1
                        try:
                            obj = json.loads(data)
                        except ValueError:
                            continue
                        if isinstance(obj.get("usage"), dict):
                            usage = obj["usage"]
                        for choice in obj.get("choices") or []:
                            delta = (choice or {}).get("delta") or {}
                            if isinstance(delta.get("content"), str):
                                text_parts.append(delta["content"])
                return 200, chunks, done, usage, "".join(text_parts)[:40]
            except Exception as exc:  # noqa: BLE001
                return 0, chunks, done, usage, f"{type(exc).__name__}: {exc}"

        print("\n[3] 流式 SSE（网关默认会注入 stream_options.include_usage）")
        status, chunks, done, usage, text = try_stream(True)
        if status == 200 and chunks:
            ok("流式可用", f"{chunks} 个 data 分片，[DONE]={done}，内容={text!r}")
            if not done:
                warn("流里没有 data: [DONE]", "网关会按上游结束处理，但部分客户端依赖这个标记")
            if usage:
                ok("流式也返回 usage", f"total={usage.get('total_tokens')}")
            else:
                warn("流式没有返回 usage", "即使注入了 stream_options，记账仍会退化成估算")
        else:
            bad("流式失败", f"HTTP {status} {text}")

            # 区分「不支持流式」与「不接受 stream_options」
            print("\n[3b] 同上但**不**注入 stream_options（定位到底是哪一类不兼容）")
            status2, chunks2, done2, usage2, text2 = try_stream(False)
            if status2 == 200 and chunks2:
                bad(
                    "上游不接受 stream_options.include_usage",
                    "不注入时流式正常 → 说明是它拒收这个字段。"
                    "网关当前会无条件注入它，所以**流式会 400**，需要给适配器加一个开关",
                )
            else:
                bad("上游流式本身不可用", f"HTTP {status2} {text2}")

    return _summary()


def _summary() -> int:
    print("\n" + "=" * 74)
    print(f"  通过 {len(PASSED)} 项 · 注意 {len(WARNED)} 项 · 阻塞 {len(FAILED)} 项")
    if FAILED:
        print("\n  必须先解决：")
        for item in FAILED:
            print(f"    - {item}")
    if WARNED:
        print("\n  需要人工确认：")
        for item in WARNED:
            print(f"    - {item}")
    if not FAILED:
        print("\n  结论：这个上游可以接。在控制台「模型管理 → 新增供应商」里填：")
        print("        适配器插件 = openai（泛指一切 OpenAI 兼容实现）")
        print("        上游地址   = 你刚才传的 --base-url（**要含 /v1 这类版本前缀**）")
        print("        上游密钥   = 你的 API Key（不需要鉴权就留空）")
        print("        然后「新增模型实例」：对外模型名 自己起，上游模型名 填真实模型名")
    print("=" * 74)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
