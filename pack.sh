#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  生成可迁移发布包：hub-portable-YYYYMMDD.tar.gz
#
#  用法: bash pack.sh [输出目录]      # 默认输出到上一级目录
#
#  包内 = 程序 + 脚本 + 文档 + 空库模板（不含用户上传、日志、备份、__pycache__、*.bak）
#       - 历史数据用 scripts/export-data.sh 单独导出/导入
#       - data.db 仅保留表结构（首次启动会自动建表）
# ════════════════════════════════════════════════════════════════
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUTDIR="${1:-$(dirname "$ROOT")}"
STAMP="$(date +%Y%m%d)"
NAME="hub-portable-$STAMP"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "== 组装 $NAME（临时目录 $WORK）=="
mkdir -p "$WORK/$NAME/hub-site"
# 用 tar 管道复制并排除运行数据（uploads/rdm_downloads 可能几十 GB，绝不拷进包）
tar -C "$ROOT" \
  --exclude='hub-site/uploads' --exclude='hub-site/rdm_downloads' \
  --exclude='hub-site/chunks' --exclude='hub-site/downloads' --exclude='hub-site/exchange' \
  --exclude='hub-site/tomato-data' --exclude='hub-site/.env' \
  --exclude='hub-site/server.log' --exclude='hub-site/__pycache__' \
  --exclude='hub-site/backend/__pycache__' --exclude='*.bak*' --exclude='*.pyc' \
  -cf - hub-site | tar -C "$WORK/$NAME" -xf -
[ -d "$ROOT/tomato" ] && cp -a "$ROOT/tomato" "$WORK/$NAME/tomato"
[ -d "$ROOT/scripts" ] && cp -a "$ROOT/scripts" "$WORK/$NAME/scripts"
for f in start-all.sh stop-all.sh start-dsh.sh install.sh DEPLOY.md README.md pack.sh; do
  [ -f "$ROOT/$f" ] && cp -a "$ROOT/$f" "$WORK/$NAME/$f"
done

echo "== 清理：备份文件 / 缓存 / 运行数据 =="
cd "$WORK/$NAME"
find . -name '*.bak*' -type f -delete
find . -name '__pycache__' -type d -prune -exec rm -rf {} +
find . -name '*.pyc' -delete
rm -rf .venv logs
cd "$WORK/$NAME/hub-site"
rm -rf uploads rdm_downloads chunks downloads exchange tomato-data logs server.log .env
mkdir -p uploads exchange chunks downloads rdm_downloads
rm -f data.db-shm data.db-wal

echo "== 生成空库模板 data.db（只保留表结构）=="
rm -f "$WORK/$NAME/hub-site/data.db"
python3 - "$ROOT/hub-site/data.db" "$WORK/$NAME/hub-site/data.db" <<'PY'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
con = sqlite3.connect(src)
sqls = [r[0] for r in con.execute(
    "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")]
con.close()
new = sqlite3.connect(dst)
for s in sqls:
    new.execute(s)
new.commit()
tables = [r[0] for r in new.execute("SELECT name FROM sqlite_master WHERE type='table'")]
new.close()
print("  空库模板表:", tables)
PY

cd "$WORK"
tar -czf "$OUTDIR/$NAME.tar.gz" "$NAME"
cd "$OUTDIR"
sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256"

SIZE="$(du -sh "$OUTDIR/$NAME.tar.gz" | awk '{print $1}')"
echo ""
echo "✅ 打包完成: $OUTDIR/$NAME.tar.gz ($SIZE)"
cat "$OUTDIR/$NAME.tar.gz.sha256"
echo "   目标服务器上: tar -xzf $NAME.tar.gz && cd $NAME && bash install.sh && bash start-all.sh 8080"
