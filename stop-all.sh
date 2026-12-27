#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  停止 Hub 文件交换 / 番茄下载器 / DSH 智能体
#  优先使用 logs/*.pid 精确停止，避免误杀同机其它服务；
#  兜底（PID 文件缺失时）：bash stop-all.sh --force
# ════════════════════════════════════════════════════════════════
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGS="$DIR/logs"

stop_pid() {
  local name="$1" pidfile="$2" pid=""
  if [ -f "$pidfile" ]; then
    pid="$(cat "$pidfile" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      echo "停止 $name (pid $pid)..."
      kill "$pid" 2>/dev/null || true
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.5
      done
      if kill -0 "$pid" 2>/dev/null; then kill -9 "$pid" 2>/dev/null || true; fi
      echo "  ✅ 已停止 $name"
    else
      echo "  $name 未运行（清理旧 PID 文件）"
    fi
    rm -f "$pidfile"
  else
    echo "  $name 无 PID 文件（可能未通过 start-all.sh 启动）"
  fi
}

echo "== 停止 Hub 文件交换 =="
stop_pid "网站服务"   "$LOGS/hub-site.pid"
stop_pid "番茄下载器" "$LOGS/tomato.pid"
stop_pid "DSH 智能体" "$LOGS/dsh.pid"

# 旧的 DSH 若没写 pid 文件，按 3080 端口找到对应 node 进程停止
DSH_PID="$(ss -tlnp 2>/dev/null | grep -E ':3080[[:space:]]' | grep -oP 'pid=\K[0-9]+' | head -1 || true)"
if [ -n "${DSH_PID:-}" ]; then
  echo "停止 DSH 智能体 (端口 3080, pid $DSH_PID)..."
  kill "$DSH_PID" 2>/dev/null || true
  sleep 1
  if kill -0 "$DSH_PID" 2>/dev/null; then kill -9 "$DSH_PID" 2>/dev/null || true; fi
  echo "  ✅ 已停止 DSH"
fi

# 兜底：PID 文件丢失时按项目路径匹配清理（不会误杀同机其它 uvicorn）
if [ "${1:-}" = "--force" ]; then
  pkill -f "$DIR/hub-site" 2>/dev/null && echo "  （兜底）已清理站点进程" || true
  pkill -f "$DIR/tomato" 2>/dev/null && echo "  （兜底）已清理番茄进程" || true
fi
echo "完成。"
