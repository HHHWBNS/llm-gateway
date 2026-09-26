#!/usr/bin/env bash
# =============================================================================
#  本地门禁：把「提交前该跑的东西」一次跑完
#
#  用法（在 llm-gateway 目录）：
#      scripts/check-all.sh            只跑不需要外部服务的部分
#      scripts/check-all.sh --full     再加上需要 Redis/MySQL 的端到端
#
#  为什么要有这个脚本：现在 84 项端到端 + 16 项端口隔离 + 16 项单测全靠人手记着跑，
#  漏跑一项的代价是「上一个通过的版本」其实没验过。这个脚本就是 CI 的最小定义，
#  本地与 CI 跑的是同一串命令。
#
#  --full 需要：Redis 在 127.0.0.1:6379；MySQL 见 .env（且要 MYSQL_ROOT_PASSWORD
#  用于准备/清理测试库）。
#
#  注意 [6/7] 会**按 .env 真起一次服务**（连真库），所以要求 8001 端口空闲。
#  它用 GW_BOOTSTRAP_ADMIN_ENABLED=false 起服务，不会创建管理员账号。
# =============================================================================
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${PY:-python3}"
FULL=0
[ "${1:-}" = "--full" ] && FULL=1

FAILED=0
step() {
  echo
  echo "============================================================"
  echo "  $1"
  echo "============================================================"
}

step "[1/6] Python 语法编译"
"$PY" - <<'EOF' || FAILED=1
import pathlib, py_compile
for path in pathlib.Path(".").rglob("*.py"):
    if any(part in (".venv", "node_modules", "__pycache__") for part in path.parts):
        continue
    py_compile.compile(str(path), doraise=True)
print("编译通过")
EOF

step "[2/6] 单元测试（限流 + 旁路指标契约）"
"$PY" -m pytest tests -q || FAILED=1

step "[3/6] SQL 占位符翻译边界"
"$PY" tools/check_placeholder_translation.py || FAILED=1

step "[4/6] 中文文件编码体检"
"$PY" tools/check_encoding_health.py || FAILED=1

step "[5/6] 管理面独立端口（16 项，不需要 Redis/MySQL）"
"$PY" tools/verify_admin_port.py || FAILED=1

step "[6/7] 配置生效核对（真起一次服务，读 /health 反查）"
"$PY" tools/verify_config.py || FAILED=1

step "[7/8] 前端类型检查（需要 web/node_modules）"
if [ -d "web/node_modules/vue-tsc" ]; then
  (cd web && node_modules/.bin/vue-tsc --noEmit) || FAILED=1
else
  echo "  [跳过] web/node_modules 不存在（先在 web/ 下 pnpm install）"
fi

step "[8/9] 控制台真浏览器渲染（需要 Edge/Chrome；截图给人看）"
"$PY" tools/verify_console_render.py --out var/shots
rc=$?
if [ "$rc" = "2" ]; then
  echo "  [跳过] 没找到浏览器 —— 这一项无法用别的方式替代"
elif [ "$rc" != "0" ]; then
  FAILED=1
fi

step "[9/9] 控制台交互（在浏览器里点探活与导入）"
"$PY" tools/verify_console_actions.py
rc=$?
if [ "$rc" = "2" ]; then
  echo "  [跳过] 没找到浏览器"
elif [ "$rc" != "0" ]; then
  FAILED=1
fi

if [ "$FULL" = "1" ]; then
  step "[full] 端到端（SQLite，需要 Redis）"
  "$PY" tools/verify_gateway.py || FAILED=1

  step "[full] 端到端（MySQL，需要 .env 指向 MySQL）"
  "$PY" tools/verify_gateway.py --mysql || FAILED=1
  "$PY" tools/mysql_cleanup.py --apply || true
fi

echo
echo "============================================================"
if [ "$FAILED" = "0" ]; then
  echo "  全部通过。"
else
  echo "  有失败项，见上方输出。"
fi
echo "============================================================"
exit "$FAILED"
