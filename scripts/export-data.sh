#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  导出站点运行数据（迁移到另一台服务器用）
#
#  用法:
#    bash scripts/export-data.sh [输出文件] [--with-rdm]
#
#  默认打包:  data.db + pushed_resources.json + uploads/ + downloads/ + exchange/
#            + 番茄小说数据目录（默认 ~/tomato）
#  --with-rdm: 额外包含 rdm_downloads/（大体积的下载临时分片，通常不需要）
#
#  说明: 必须在旧服务器（有数据的那台）执行；输出为 tar.gz，传到新服务器后
#        用 scripts/import-data.sh 导入。
# ════════════════════════════════════════════════════════════════
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITE="$DIR/hub-site"

# 读取 .env（如果有）
if [ -f "$SITE/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$SITE/.env"
  set +a
fi

DATA_ROOT="${HUB_DATA_DIR:-$SITE}"
TOMATO_DATA="${HUB_TOMATO_DATA:-$HOME/tomato}"

WITH_RDM=0
OUT=""
for a in "$@"; do
  case "$a" in
    --with-rdm) WITH_RDM=1 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) OUT="$a" ;;
  esac
done
OUT="${OUT:-$DIR/hub-data-$(date +%Y%m%d-%H%M%S).tar.gz}"

ITEMS=()
[ -f "$DATA_ROOT/data.db" ] && ITEMS+=("data.db")
[ -f "$DATA_ROOT/pushed_resources.json" ] && ITEMS+=("pushed_resources.json")
for d in uploads downloads exchange; do
  [ -d "$DATA_ROOT/$d" ] && ITEMS+=("$d")
done
if [ "$WITH_RDM" = "1" ] && [ -d "$DATA_ROOT/rdm_downloads" ]; then
  ITEMS+=("rdm_downloads")
fi

if [ "${#ITEMS[@]}" -eq 0 ]; then
  echo "❌ 没有可导出的站点数据（DATA_ROOT=$DATA_ROOT）"
  exit 1
fi

UP_SIZE="$(du -sh "$DATA_ROOT/uploads" 2>/dev/null | awk '{print $1}' || echo '0')"
echo "== 导出站点数据（数据目录: $DATA_ROOT）=="
echo "   条目: ${ITEMS[*]}    uploads 体积: $UP_SIZE"
echo "   输出: $OUT"

TAR_ARGS=(-C "$DATA_ROOT" "${ITEMS[@]}")
EXCLUDES=()
if [ -d "$TOMATO_DATA" ]; then
  echo "== 追加番茄小说数据: $TOMATO_DATA =="
  # 排除运行日志，避免把日志/临时文件带过去
  TOMATO_NAME="$(basename "$TOMATO_DATA")"
  EXCLUDES+=(--exclude="$TOMATO_NAME/tomato-server.log")
  TAR_ARGS+=(-C "$(dirname "$TOMATO_DATA")" "$TOMATO_NAME")
fi

tar -czf "$OUT" "${EXCLUDES[@]}" "${TAR_ARGS[@]}"
echo ""
echo "✅ 导出完成: $OUT ($(du -sh "$OUT" | awk '{print $1}'))"
echo "   新服务器上执行: bash scripts/import-data.sh $(basename "$OUT")"
