#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  导入站点运行数据（来自 export-data.sh 的备份包）
#
#  用法:
#    bash stop-all.sh                      # 先停服务
#    bash scripts/import-data.sh hub-data-YYYYmmdd-HHMMSS.tar.gz
#    bash start-all.sh
#
#  说明:
#    - 会覆盖 data.db / pushed_resources.json；uploads 等目录按包内内容解压合并；
#    - 导入前请确保旧数据目录已备份（或已是新服务器）；
#    - 若包内含 tomato/（番茄小说数据），解压到 HUB_TOMATO_DATA 的父目录。
# ════════════════════════════════════════════════════════════════
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITE="$DIR/hub-site"

if [ $# -lt 1 ]; then
  echo "用法: bash scripts/import-data.sh <数据包.tar.gz>"
  exit 1
fi
ARCH="$1"
if [ ! -f "$ARCH" ]; then
  echo "❌ 找不到备份文件: $ARCH"
  exit 1
fi

if [ -f "$SITE/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$SITE/.env"
  set +a
fi
DATA_ROOT="${HUB_DATA_DIR:-$SITE}"
TOMATO_DATA="${HUB_TOMATO_DATA:-$HOME/tomato}"
PORT="${PORT:-8080}"

# 检测本站是否还在运行（防止边写边读）：
#   1) 本项目 logs/hub-site.pid 指向的进程是否存活（start-all.sh 启动的场景）
#   2) 端口上的 /api/health 是否就是本站（start.sh 前台启动、无 pid 文件的场景）
RUNNING=0
if [ -f "$DIR/logs/hub-site.pid" ]; then
  pid="$(cat "$DIR/logs/hub-site.pid" 2>/dev/null || true)"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then RUNNING=1; fi
fi
if [ "$RUNNING" = "0" ] && command -v curl >/dev/null 2>&1; then
  if curl -s --max-time 2 "http://127.0.0.1:$PORT/api/health" 2>/dev/null | grep -q '"service"[[:space:]]*:[[:space:]]*"hub-site"'; then
    RUNNING=1
  fi
fi
if [ "$RUNNING" = "1" ]; then
  echo "❌ 检测到本站服务正在运行，请先停服再导入："
  echo "   bash $DIR/stop-all.sh"
  exit 1
fi

mkdir -p "$DATA_ROOT" "$(dirname "$TOMATO_DATA")"

echo "== 查看备份包内容 =="
tar -tzf "$ARCH" | head -20
echo "..."

# 顶层成员名（去重）
mapfile -t MEMBERS < <(tar -tzf "$ARCH" | awk -F/ '{print $1}' | sort -u)
SITE_MEMBERS=()
TOMATO_MEMBER=""
for m in "${MEMBERS[@]}"; do
  if [ "$m" = "$(basename "$TOMATO_DATA")" ]; then
    TOMATO_MEMBER="$m"
  else
    SITE_MEMBERS+=("$m")
  fi
done

if [ "${#SITE_MEMBERS[@]}" -gt 0 ]; then
  echo "== 导入站点数据 → $DATA_ROOT =="
  tar -xzf "$ARCH" -C "$DATA_ROOT" "${SITE_MEMBERS[@]}"
fi

if [ -n "$TOMATO_MEMBER" ]; then
  echo "== 导入番茄小说数据 → $(dirname "$TOMATO_DATA")/$TOMATO_MEMBER =="
  tar -xzf "$ARCH" -C "$(dirname "$TOMATO_DATA")" "$TOMATO_MEMBER"
fi

echo ""
echo "✅ 导入完成。启动服务：bash $DIR/start-all.sh"
echo "   启动后检查：curl http://127.0.0.1:8080/api/health"
