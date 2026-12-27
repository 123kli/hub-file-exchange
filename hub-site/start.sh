#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  Hub 文件交换 — 网站单独启动脚本（前台运行，Ctrl+C 停止）
#
#  用法:  bash start.sh [端口号]      默认 8080（也可用 .env 的 PORT）
#  环境变量: PORT / HOST / HUB_DATA_DIR 等，见 .env.example
#  依赖:  先执行包根 install.sh（会建 .venv 并安装 requirements.txt）
# ════════════════════════════════════════════════════════════════
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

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
load_env_file "$SCRIPT_DIR/.env"

PORT="${1:-${PORT:-8080}}"
HOST="${HOST:-0.0.0.0}"

# 选择解释器：包根虚拟环境优先，其次站点目录内 .venv，最后系统 python3
PY="python3"
for cand in "$SCRIPT_DIR/../.venv/bin/python" "$SCRIPT_DIR/.venv/bin/python"; do
  if [ -x "$cand" ]; then PY="$cand"; break; fi
done
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "❌ 未找到 python3，请先安装 Python 3.9+"
  exit 1
fi

# 依赖自检（避免启动到一半才报 ModuleNotFoundError）
if ! "$PY" -c "import fastapi, uvicorn, aiohttp, aiosqlite, aiofiles" >/dev/null 2>&1; then
  echo "❌ Python 依赖未安装或不全。请先执行："
  echo "   bash $(cd "$SCRIPT_DIR/.." && pwd)/install.sh"
  echo "   （或：$PY -m pip install -r $SCRIPT_DIR/requirements.txt）"
  exit 1
fi

# 数据目录（支持 HUB_DATA_DIR 外置到独立数据盘）
DATA_ROOT="${HUB_DATA_DIR:-$SCRIPT_DIR}"
mkdir -p "$DATA_ROOT/uploads" "$DATA_ROOT/exchange" "$DATA_ROOT/chunks" \
         "$DATA_ROOT/downloads" "$DATA_ROOT/rdm_downloads" "$SCRIPT_DIR/../logs"
export HUB_DATA_DIR="$DATA_ROOT"

# 端口占用检查（新服务器常见：8080 被别的服务占了 → 这里给出明确提示而不是莫名报错）
if "$PY" - "$PORT" <<'EOF'
import socket, sys
s = socket.socket()
s.settimeout(0.4)
try:
    s.connect(("127.0.0.1", int(sys.argv[1])))
except Exception:
    sys.exit(1)
finally:
    s.close()
sys.exit(0)
EOF
then
  echo "❌ 端口 $PORT 已被占用！换端口启动（bash start.sh 8081），或先停掉占用进程："
  echo "   ss -ltnp | grep :$PORT"
  exit 1
fi

echo "============================================"
echo "  Hub 文件交换系统  (v$(cat "$SCRIPT_DIR/VERSION" 2>/dev/null || echo '?'))"
echo "============================================"
echo "  ➜ 本地访问  : http://localhost:${PORT}/"
echo "  ➜ 局域网    : http://$(hostname -I 2>/dev/null | awk '{print $1}' || echo 'YOUR_IP'):${PORT}/"
echo "  ➜ 健康检查  : http://127.0.0.1:${PORT}/api/health"
echo "  ➜ 数据目录  : ${DATA_ROOT}"
echo "  ➜ 按 Ctrl+C 停止服务"
echo "============================================"

exec "$PY" -m uvicorn backend.main:app --host "$HOST" --port "$PORT"
