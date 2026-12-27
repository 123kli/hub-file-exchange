#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  Hub 文件交换 — 新服务器安装脚本（幂等，可重复执行）
#
#  用法:
#    bash install.sh                   # 安装依赖 + 初始化目录/配置
#    bash install.sh --with-playwright # 额外安装 Playwright Chromium（无头浏览器解析用）
#    bash install.sh --offline         # 离线安装（需提前准备 wheelhouse/ 目录）
#
#  说明:
#    - 优先在包根创建独立虚拟环境 .venv（避免污染系统 Python、绕开 PEP 668 限制）；
#    - 系统软件（ffmpeg 等）不会自动 apt 安装，缺失时给出明确命令；
#    - 可重复执行：依赖已安装会跳过，不覆盖已有 .env / data.db。
# ════════════════════════════════════════════════════════════════
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SITE="$ROOT/hub-site"
VENV="$ROOT/.venv"
WITH_PLAYWRIGHT=0
OFFLINE=0

for arg in "$@"; do
  case "$arg" in
    --with-playwright) WITH_PLAYWRIGHT=1 ;;
    --offline)         OFFLINE=1 ;;
    -h|--help)         sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "未知参数: $arg（可用: --with-playwright --offline）"; exit 2 ;;
  esac
done

# ── [1/5] 运行环境 ───────────────────────────────────────────
echo "== [1/5] 检查运行环境 =="
if ! command -v python3 >/dev/null 2>&1; then
  echo "❌ 未找到 python3。请先安装 Python 3.9+："
  echo "   Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip"
  echo "   CentOS/Rocky : sudo dnf install -y python3 python3-pip"
  exit 1
fi
python3 - <<'PY' || { echo "❌ Python 版本低于 3.9，请升级 Python"; exit 1; }
import sys
if sys.version_info < (3, 9):
    sys.stderr.write("当前 Python: %s\n" % sys.version.split()[0])
    sys.exit(1)
print("   ✅ Python", sys.version.split()[0], "(", sys.executable, ")")
PY

# ── [2/5] 虚拟环境 ───────────────────────────────────────────
echo "== [2/5] 准备虚拟环境 .venv =="
if [ -x "$VENV/bin/python" ]; then
  echo "   ✅ 已存在: $VENV"
else
  if python3 -m venv "$VENV" >/dev/null 2>&1; then
    echo "   ✅ 已创建: $VENV"
  else
    echo "   ⚠️ 创建 venv 失败（可能缺 python3-venv）→ 退回系统 Python（可用 apt-get install -y python3-venv 修复）"
  fi
fi
if [ -x "$VENV/bin/python" ]; then
  PY="$VENV/bin/python"
else
  PY="$(command -v python3)"
fi
echo "   使用解释器: $PY"

# ── [3/5] Python 依赖 ────────────────────────────────────────
echo "== [3/5] 安装 Python 依赖 =="
if [ "$OFFLINE" = "1" ]; then
  if [ -d "$ROOT/wheelhouse" ]; then
    "$PY" -m pip install --no-index --find-links "$ROOT/wheelhouse" -r "$SITE/requirements.txt" -q
    echo "   ✅ 离线安装完成（wheelhouse/）"
  else
    echo "❌ --offline 需要 wheelhouse/ 目录。"
    echo "   在可联网机器执行：pip download -r hub-site/requirements.txt -d wheelhouse"
    exit 1
  fi
else
  if ! "$PY" -m pip install -r "$SITE/requirements.txt" -q; then
    echo "   ⚠️ 常规 pip 安装失败，尝试 --break-system-packages / --user 兜底 ..."
    "$PY" -m pip install --break-system-packages -r "$SITE/requirements.txt" -q \
      || "$PY" -m pip install --user --break-system-packages -r "$SITE/requirements.txt" -q \
      || { echo "❌ 依赖安装失败。请检查网络/代理，或改用 --offline 离线安装"; exit 1; }
  fi
  echo "   ✅ 依赖安装完成"
fi

"$PY" - <<'PY' || { echo "❌ 依赖导入自检失败，请检查上面的报错"; exit 1; }
import importlib
need = ["fastapi", "uvicorn", "aiohttp", "aiosqlite", "aiofiles", "bs4",
        "curl_cffi", "httpx", "pydantic", "multipart", "requests", "websockets"]
bad = []
for m in need:
    try:
        importlib.import_module(m)
    except Exception as e:
        bad.append(f"{m} ({e})")
if bad:
    raise SystemExit("缺少依赖: " + ", ".join(bad))
print("   ✅ 关键依赖导入通过")
PY

# ── [4/5] 数据目录与配置 ─────────────────────────────────────
echo "== [4/5] 初始化数据目录与配置 =="
if [ -f "$SITE/.env" ]; then
  echo "   ✅ 已存在 $SITE/.env（不覆盖）"
else
  if [ -f "$SITE/.env.example" ]; then
    cp "$SITE/.env.example" "$SITE/.env"
    echo "   ✅ 已生成 $SITE/.env（按需修改端口/数据目录等）"
  fi
fi
# 若 .env 指定了 HUB_DATA_DIR，则在其下建目录；否则在 hub-site/ 下建
set -a
# shellcheck disable=SC1091
[ -f "$SITE/.env" ] && . "$SITE/.env"
set +a
DATA_ROOT="${HUB_DATA_DIR:-$SITE}"
mkdir -p "$DATA_ROOT" "$DATA_ROOT/uploads" "$DATA_ROOT/exchange" "$DATA_ROOT/chunks" \
         "$DATA_ROOT/downloads" "$DATA_ROOT/rdm_downloads" "$ROOT/logs"
echo "   ✅ 数据目录就绪: $DATA_ROOT"

chmod +x "$ROOT/start-all.sh" "$ROOT/stop-all.sh" "$ROOT/install.sh" 2>/dev/null || true
chmod +x "$SITE/start.sh" 2>/dev/null || true
[ -f "$ROOT/start-dsh.sh" ] && chmod +x "$ROOT/start-dsh.sh" 2>/dev/null || true

# ── [5/5] 可选组件检查 ───────────────────────────────────────
echo "== [5/5] 检查可选组件（缺失不影响主站，只影响对应功能）=="
for tool in ffmpeg ffprobe; do
  if command -v "$tool" >/dev/null 2>&1; then
    echo "   ✅ $tool"
  else
    echo "   ⚠️ 未安装 $tool → HLS 实时转码 / m4s 合并不可用"
    echo "      Ubuntu/Debian: sudo apt-get install -y ffmpeg    |  CentOS/Rocky: sudo dnf install -y ffmpeg"
  fi
done

if [ "$WITH_PLAYWRIGHT" = "1" ]; then
  if "$PY" -m playwright install chromium >/dev/null 2>&1; then
    echo "   ✅ Playwright Chromium 已安装"
  else
    echo "   ⚠️ Playwright Chromium 安装失败（需要联网下载 ~150MB；可稍后手动执行）"
    echo "      $PY -m playwright install chromium"
  fi
fi
PW_DIR="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}"
if ls -d "$PW_DIR"/chromium* >/dev/null 2>&1; then
  echo "   ✅ Playwright Chromium 已就绪"
else
  echo "   ⚠️ 未安装 Playwright Chromium → 无头浏览器解析不可用（bash install.sh --with-playwright 可装）"
fi

if [ -x "$SITE/tomato-bin/tomato-novel" ] || [ -x "$ROOT/tomato/tomato-novel" ]; then
  echo "   ✅ 番茄下载器（小说本地代理）已就绪"
else
  echo "   ⚠️ 未找到 tomato-novel（小说本地代理不可用，其它功能不受影响）"
fi

echo ""
echo "════════════════════════════════════════════════════════════"
echo " 安装完成 ✔"
echo ""
echo " 启动全功能 : bash $ROOT/start-all.sh 8080"
echo " 仅启动网站 : bash $SITE/start.sh 8080"
echo " 健康检查   : curl http://127.0.0.1:8080/api/health"
echo " 部署文档   : $ROOT/DEPLOY.md"
echo "════════════════════════════════════════════════════════════"
