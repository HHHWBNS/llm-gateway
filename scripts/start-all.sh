#!/usr/bin/env bash
# =============================================================================
#  启动单服务网关(8001) + 管理控制台(5175)
#
#  架构说明：网关是**一个进程两个面** —— 业务面 /v1/*（API Key）与管理面
#  /admin/v1/*（管理员 token）。控制台是**独立前端工程**，不由网关托管：
#  SSE 长连接的稳定性不该被前端构建产物与静态资源拖累。
#
#  用法：
#    scripts/start-all.sh              全部启动（后台，日志写到 var/log/）
#    scripts/start-all.sh gateway      前台启动网关
#    scripts/start-all.sh console      前台启动控制台
#    scripts/start-all.sh stop         停止全部
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${PY:-python3}"
LOG_DIR="$ROOT/var/log"
PID_DIR="$ROOT/var/run"
TARGET="${1:-all}"

start_gateway() {
  echo "[网关] 业务面 http://127.0.0.1:8001/v1  管理面 http://127.0.0.1:8001/admin/v1"
  echo "        接口文档 http://127.0.0.1:8001/docs"
  "$PY" -m uvicorn gateway.main:app --host 127.0.0.1 --port 8001
}

start_console() {
  echo "[控制台] http://127.0.0.1:5175"
  cd "$ROOT/web"
  if [ ! -d node_modules ]; then
    echo "[错误] 缺少 web/node_modules，请先在 web/ 下执行 pnpm install"
    exit 1
  fi
  node_modules/.bin/vite --host 127.0.0.1 --port 5175
}

start_background() {
  local name="$1"; shift
  mkdir -p "$LOG_DIR" "$PID_DIR"
  nohup "$@" > "$LOG_DIR/$name.log" 2>&1 &
  echo $! > "$PID_DIR/$name.pid"
  echo "  $name 已启动（pid $(cat "$PID_DIR/$name.pid")，日志 var/log/$name.log）"
}

stop_all() {
  for name in gateway console; do
    local pid_file="$PID_DIR/$name.pid"
    if [ -f "$pid_file" ]; then
      local pid
      pid="$(cat "$pid_file")"
      if kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null || true
        echo "  已停止 $name（pid $pid）"
      fi
      rm -f "$pid_file"
    fi
  done
  echo "完成。"
}

case "$TARGET" in
  gateway) start_gateway ;;
  console) start_console ;;
  stop) stop_all ;;
  all)
    start_background "gateway" "$PY" -m uvicorn gateway.main:app --host 127.0.0.1 --port 8001
    sleep 3
    start_background "console" bash -c "cd '$ROOT/web' && node_modules/.bin/vite --host 127.0.0.1 --port 5175"
    echo
    echo "全部启动完成。控制台：http://127.0.0.1:5175"
    echo "网关首次启动的超级管理员初始密码在 var/log/gateway.log 里（只输出一次）。"
    ;;
  *)
    echo "未知参数：$TARGET（可用：gateway / console / stop / 空）"
    exit 1
    ;;
esac
