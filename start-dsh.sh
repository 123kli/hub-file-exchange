#!/bin/bash
# ═══════════════════════════════════════════════════════════════
#  DSH（DeepSeek Harness）Web 服务 — 启动脚本（可选组件）
#
#  用法:
#    bash start-dsh.sh                    # 默认 127.0.0.1:3080
#    DSH_PORT=3081 bash start-dsh.sh      # 同时设主站 DSH_UPSTREAM_HOST=127.0.0.1:3081
#    DSH_PUBLIC_HOST=hub.example.com bash start-dsh.sh   # 公网域名（生成公网回调地址）
#
#  依赖:
#    - Node.js >= 24（dsh 入口使用 import.meta.main，低版本会静默退出）
#    - npm install -g @deepseek-ai/dsh
#
#  说明:
#    - 新服务器未安装 dsh 时本脚本直接退出（start-all.sh 会自动跳过，不影响主站）；
#    - 日志默认写 <包根>/logs/dsh-web.log（不再依赖 /var/log/dsh 写权限）。
# ═══════════════════════════════════════════════════════════════
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${DSH_PORT:-3080}"
HOST="${DSH_HOST:-127.0.0.1}"
PUBLIC_HOST="${DSH_PUBLIC_HOST:-}"
LOG_DIR="${DSH_LOG_DIR:-$DIR/logs}"
LOG="$LOG_DIR/dsh-web.log"

mkdir -p "$LOG_DIR"

# ── 已在运行则直接返回 ────────────────────────────────────────
if curl -s -o /dev/null --max-time 2 "http://$HOST:$PORT/" 2>/dev/null; then
  echo "DSH 已在运行: http://$HOST:$PORT"
  exit 0
fi

# ── 定位 Node（优先用 nvm 里的高版本）────────────────────────
export NVM_DIR="$HOME/.nvm"
if [ -s "$NVM_DIR/nvm.sh" ]; then
  # shellcheck disable=SC1091
  . "$NVM_DIR/nvm.sh" >/dev/null 2>&1 || true
fi

# 若默认 node 版本过低，尝试切到 nvm 中已安装的最高版本
NODE_MAJOR=$(node -v 2>/dev/null | sed 's/^v\([0-9]*\).*/\1/')
if [ -z "$NODE_MAJOR" ] || [ "$NODE_MAJOR" -lt 24 ]; then
  for v in $(ls "$NVM_DIR/versions/node" 2>/dev/null | sort -V -r); do
    major=$(echo "$v" | sed 's/^v\([0-9]*\).*/\1/')
    if [ "$major" -ge 24 ]; then
      nvm use "$v" >/dev/null 2>&1 || true
      break
    fi
  done
fi

NODE_MAJOR=$(node -v 2>/dev/null | sed 's/^v\([0-9]*\).*/\1/')
if [ -z "$NODE_MAJOR" ] || [ "$NODE_MAJOR" -lt 24 ]; then
  echo "跳过 DSH：需要 Node.js >= 24（当前 $(node -v 2>/dev/null || echo '未安装')）"
  echo "      安装方法: nvm install 24 && npm install -g @deepseek-ai/dsh"
  exit 1
fi

if ! command -v dsh >/dev/null 2>&1; then
  echo "跳过 DSH：未找到 dsh 命令（npm install -g @deepseek-ai/dsh）"
  exit 1
fi

# ── 组装启动参数 ────────────────────────────────────────────
ARGS=(web --host "$HOST" --port "$PORT" --no-open)
if [ -n "$PUBLIC_HOST" ]; then
  ARGS+=(--public-url "https://$PUBLIC_HOST/dsh/" --trusted-host "$PUBLIC_HOST")
fi
# 主站反向代理会把 Host 改写为上游地址，必须信任它
ARGS+=(--trusted-host "$HOST:$PORT" --trusted-host "127.0.0.1:3080" --trusted-host "localhost:3080")

# ── 启动 ────────────────────────────────────────────────────
echo "DSH 启动中 (Node $(node -v), http://$HOST:$PORT) ..."
nohup dsh "${ARGS[@]}" > "$LOG" 2>&1 &
echo $! > "$LOG_DIR/dsh.pid"

for _ in $(seq 1 40); do
  sleep 1
  if curl -s -o /dev/null --max-time 2 "http://$HOST:$PORT/" 2>/dev/null; then
    break
  fi
done

if curl -s -o /dev/null --max-time 2 "http://$HOST:$PORT/" 2>/dev/null; then
  echo "      ✅ DSH 已就绪（访问入口: /dsh-login，日志: $LOG）"
  grep -o "token=[A-Za-z0-9_-]*" "$LOG" 2>/dev/null | tail -1 | sed 's/^/      登录令牌: /' || true
else
  echo "      ⚠️ DSH 启动失败，日志: $LOG"
  tail -5 "$LOG" 2>/dev/null || true
  exit 1
fi
