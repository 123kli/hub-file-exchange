#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  Hub 文件交换 + 小说下载工具（番茄下载器）— 一键启动
#
#  用法:
#    bash start-all.sh            # 默认 8080（或 hub-site/.env 的 PORT）
#    bash start-all.sh 9000       # 自定义端口
#
#  环境变量（可写入 hub-site/.env）:
#    HUB_WITH_TOMATO=0     不启动番茄下载器（只跑网站）
#    HUB_ENABLE_DSH=0      不启动 DSH 智能体（未安装 dsh 时自动跳过）
#    HUB_TOMATO_DATA=...   番茄数据目录（默认 ~/tomato）
#    HUB_DATA_DIR=...      站点运行数据目录（默认 hub-site/，可指到独立数据盘）
#
#  停止: bash stop-all.sh        查看状态: curl http://127.0.0.1:8080/api/health
# ════════════════════════════════════════════════════════════════
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SITE="$DIR/hub-site"
LOGS="$DIR/logs"
cd "$DIR"

# 加载 .env（环境变量优先：调用方已显式设置的同名变量不会被 .env 覆盖）
load_env_file() {
  local f="$1" line key val
  [ -f "$f" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    line="${line#export }"
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in ''|*[!A-Za-z0-9_]*) continue ;; esac
    if [ -z "${!key:-}" ]; then
      export "$key=$val"
    fi
  done < "$f"
}
load_env_file "$SITE/.env"

PORT="${1:-${PORT:-8080}}"
HOST="${HOST:-0.0.0.0}"
TOMATO_API="${HUB_TOMATO_API:-http://127.0.0.1:18423}"
mkdir -p "$LOGS"

# ── 选择 Python 并确保依赖已装 ───────────────────────────────
PY="python3"
if [ -x "$DIR/.venv/bin/python" ]; then PY="$DIR/.venv/bin/python"; fi
if ! "$PY" -c "import fastapi, uvicorn, aiosqlite, aiohttp, aiofiles" >/dev/null 2>&1; then
  echo "[0/4] 未检测到运行依赖，自动执行 install.sh ..."
  bash "$DIR/install.sh"
  if [ -x "$DIR/.venv/bin/python" ]; then PY="$DIR/.venv/bin/python"; fi
fi

# 两个小工具：HTTP 可达 / 端口被占（用 python 实现，不依赖 curl）
http_ok() {
  "$PY" - "$1" <<'PYEOF' >/dev/null 2>&1
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=2) as r:
        sys.exit(0 if r.status < 500 else 1)
except Exception:
    sys.exit(1)
PYEOF
}
port_open() {
  "$PY" - "$1" <<'PYEOF' >/dev/null 2>&1
import socket, sys
s = socket.socket()
s.settimeout(0.4)
try:
    s.connect(("127.0.0.1", int(sys.argv[1]))); sys.exit(0)
except Exception:
    sys.exit(1)
finally:
    s.close()
PYEOF
}

echo "============================================"
echo "  Hub 文件交换 + 小说下载工具  (v$(cat "$SITE/VERSION" 2>/dev/null || echo '?'))"
echo "============================================"

# ── [1/4] DSH 智能体（可选，未安装则跳过）────────────────────
if [ "${HUB_ENABLE_DSH:-auto}" = "0" ]; then
  echo "[1/4] 跳过 DSH 智能体（HUB_ENABLE_DSH=0）"
elif command -v dsh >/dev/null 2>&1 && [ -f "$DIR/start-dsh.sh" ]; then
  echo "[1/4] 启动 DSH 智能体..."
  bash "$DIR/start-dsh.sh" 2>&1 | sed 's/^/      /' || echo "      ⚠️ DSH 未启动（不影响主站）"
else
  echo "[1/4] 跳过 DSH 智能体（未安装 dsh，可选组件）"
fi

# ── [2/4] 小说下载工具：番茄下载器 (端口 18423) ───────────────
# 优先用站点自带副本 hub-site/tomato-bin/，其次包根 tomato/
TOMATO_BIN=""
for cand in "$SITE/tomato-bin/tomato-novel" "$DIR/tomato/tomato-novel"; do
  if [ -f "$cand" ]; then TOMATO_BIN="$cand"; break; fi
done

if [ "${HUB_WITH_TOMATO:-1}" = "0" ]; then
  echo "[2/4] 跳过番茄下载器（HUB_WITH_TOMATO=0）"
elif http_ok "$TOMATO_API/api/jobs"; then
  echo "[2/4] 番茄下载器已在运行（$TOMATO_API）"
elif [ -z "$TOMATO_BIN" ]; then
  echo "[2/4] ⚠️ 未找到 tomato-novel，跳过番茄下载器（仅小说本地代理不可用，不影响主站）"
else
  TOMATO_DATA="${HUB_TOMATO_DATA:-$HOME/tomato}"
  if ! mkdir -p "$TOMATO_DATA" 2>/dev/null; then
    echo "      ⚠️ 默认数据目录 $TOMATO_DATA 不可写，改用 $SITE/tomato-data"
    TOMATO_DATA="$SITE/tomato-data"
    mkdir -p "$TOMATO_DATA"
    export HUB_TOMATO_DATA="$TOMATO_DATA"
  fi
  CFG="$(dirname "$TOMATO_BIN")/config.yml"
  if [ -f "$CFG" ] && [ ! -f "$TOMATO_DATA/config.yml" ]; then
    cp "$CFG" "$TOMATO_DATA/config.yml"
  fi
  chmod +x "$TOMATO_BIN" 2>/dev/null || true
  echo "[2/4] 番茄下载器启动中（$TOMATO_API，数据目录 $TOMATO_DATA）..."
  # ★ 必须在数据目录内启动：番茄 v2.4.x 把章节/epub 输出到进程工作目录
  ( cd "$TOMATO_DATA" && exec "$TOMATO_BIN" --server --data-dir "$TOMATO_DATA" ) \
      >> "$TOMATO_DATA/tomato-server.log" 2>&1 &
  echo $! > "$LOGS/tomato.pid"
  READY=0
  for _ in $(seq 1 20); do
    sleep 1
    if http_ok "$TOMATO_API/api/jobs"; then READY=1; break; fi
  done
  if [ "$READY" = "1" ]; then
    echo "      ✅ 番茄下载器已就绪"
  else
    echo "      ⚠️ 番茄下载器未就绪，日志: $TOMATO_DATA/tomato-server.log（不影响主站其它功能）"
  fi
fi

# ── [3/4] 网站服务 ───────────────────────────────────────────
if http_ok "http://127.0.0.1:$PORT/api/health"; then
  echo "[3/4] 网站已在运行（http://127.0.0.1:$PORT）"
else
  if port_open "$PORT"; then
    echo "[3/4] ❌ 端口 $PORT 已被其它程序占用，无法启动。"
    echo "      换端口: bash start-all.sh 9000     查看占用: ss -ltnp | grep :$PORT"
    exit 1
  fi
  DATA_ROOT="${HUB_DATA_DIR:-$SITE}"
  mkdir -p "$DATA_ROOT/uploads" "$DATA_ROOT/exchange" "$DATA_ROOT/chunks" \
           "$DATA_ROOT/downloads" "$DATA_ROOT/rdm_downloads"
  export HUB_DATA_DIR="$DATA_ROOT"
  echo "[3/4] 启动网站服务（端口 $PORT，数据目录 $DATA_ROOT）..."
  ( cd "$SITE" && exec "$PY" -m uvicorn backend.main:app --host "$HOST" --port "$PORT" ) \
      >> "$LOGS/server.log" 2>&1 &
  echo $! > "$LOGS/hub-site.pid"
  READY=0
  for _ in $(seq 1 30); do
    sleep 1
    if http_ok "http://127.0.0.1:$PORT/api/health"; then READY=1; break; fi
  done
  if [ "$READY" = "1" ]; then
    echo "      ✅ 网站已就绪"
  else
    echo "      ⚠️ 网站启动失败，日志尾部（$LOGS/server.log）："
    tail -15 "$LOGS/server.log" 2>/dev/null || true
    exit 1
  fi
fi

# ── [4/4] 访问信息 ───────────────────────────────────────────
LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
[ -z "$LAN_IP" ] && LAN_IP="<服务器IP>"
echo ""
echo "  网站首页    : http://$LAN_IP:$PORT/"
echo "  工具箱      : http://$LAN_IP:$PORT/tools.html"
echo "  小说下载器  : http://$LAN_IP:$PORT/tools/novel.html"
echo "  健康检查    : curl http://127.0.0.1:$PORT/api/health"
echo "  日志目录    : $LOGS"
echo "  停止服务    : bash $DIR/stop-all.sh"
echo "============================================"
