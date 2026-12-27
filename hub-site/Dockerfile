# ═══════════════════════════════════════════════════════════════
#  Hub 文件交换 — 容器镜像（可选部署方式）
#
#  在 hub-site/ 目录下构建：
#    docker build -t hub-site .
#    docker run -d --name hub-site -p 8080:8080 -v hub-data:/data hub-site
#
#  - 运行数据（data.db / uploads / rdm_downloads …）统一放在 /data，挂卷即持久化；
#  - 数据库首次启动自动建表，无需手动初始化；
#  - 容器内已含 ffmpeg（HLS 转码 / m4s 合并）；
#  - Playwright Chromium 体积大（~150MB 下载），按需打开下面注释行。
# ═══════════════════════════════════════════════════════════════
FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    HUB_DATA_DIR=/data \
    HUB_TOMATO_DATA=/data/tomato \
    TZ=Asia/Shanghai

# 系统依赖：ffmpeg（HLS 实时转码 / m4s 合并）、curl（健康检查）
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg curl ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

# Python 依赖
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 可选：安装无头浏览器（无头解析功能需要，体积较大，按需取消注释）
# RUN pip install --no-cache-dir playwright \
#     && playwright install --with-deps chromium

# 应用代码（frontend/backend 必须；tomato-bin 用于小说本地代理，可删）
COPY backend/ ./backend/
COPY frontend/ ./frontend/
COPY tomato-bin/ ./tomato-bin/
COPY .env.example ./

# 运行数据目录（统一放 /data，挂卷持久化）
RUN mkdir -p /data/uploads /data/exchange /data/chunks /data/downloads /data/rdm_downloads \
             /data/tomato /data/logs
VOLUME ["/data"]

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8080/api/health || exit 1

CMD ["python", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8080"]
