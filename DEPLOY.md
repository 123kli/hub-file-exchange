# Hub 文件交换 · 换服务器部署指南（DEPLOY）

> 适用于：拿到 `hub-portable-YYYYMMDD.tar.gz` 后，在一台**全新的 Linux 服务器**上从零部署。
> 全程 3 条命令；遇到问题先看 [§7 常见问题](#7-常见问题换服务器踩坑清单)。

---

## 1. 环境要求

| 项目 | 要求 | 说明 |
|---|---|---|
| 系统 | Linux x86-64（Ubuntu 22.04 / Debian 12 已验证） | 番茄下载器是 Linux x86-64 ELF，其他架构仅该功能不可用，主站正常 |
| Python | 3.9+（推荐 3.10+） | 需带 `venv` 模块（Ubuntu：`python3-venv`） |
| 内存 / 磁盘 | 最低 2 核 1G；磁盘按上传量预留 | 上传文件、RDM 下载、HLS 转码分片都在数据目录 |
| 端口 | 网站默认 `8080`（可改） | 内部另有番茄 `18423`、DSH `3080`（都只监听 127.0.0.1） |
| 出站网络 | 能访问 pip 源、网盘/搜索站点 | 装依赖；外部搜索爬虫 / 网盘直链解析需要 |

> 云服务器：安全组 / 防火墙记得放行 `8080`（或你自定义的端口）。
> `ufw allow 8080/tcp`（或 `firewall-cmd --add-port=8080/tcp --permanent && firewall-cmd --reload`）。

---

## 2. 三步安装（推荐）

```bash
tar -xzf hub-portable-20261227.tar.gz
cd hub-portable

bash install.sh        # ① 安装：建 .venv、装依赖、初始化目录与 .env、检查可选组件
bash start-all.sh 8080 # ② 启动：网站 + 番茄小说下载器（+ 已装的 DSH）
```

③ 打开浏览器访问 `http://服务器IP:8080/`，并用 `curl http://127.0.0.1:8080/api/health` 确认各组件状态。

停止：`bash stop-all.sh`；只启动网站：`bash hub-site/start.sh 8080`。

**install.sh 做了什么**（可重复执行，不覆盖已有 `.env` / 数据库）：

1. 检查 Python 版本；在包根创建独立虚拟环境 `.venv`（绕开系统 Python 的 `externally-managed-environment` 限制）
2. `pip install -r hub-site/requirements.txt`，并做一次关键依赖导入自检
3. 首次生成 `hub-site/.env`（从 `.env.example` 复制，按需修改）
4. 创建数据目录（`uploads/ exchange/ chunks/ downloads/ rdm_downloads/ logs/`）
5. 检查可选组件（ffmpeg / Playwright / 番茄下载器），缺了只给安装命令，不中断

可选参数：

| 参数 | 说明 |
|---|---|
| `bash install.sh --with-playwright` | 额外下载 Playwright Chromium（无头解析功能，约 150MB） |
| `bash install.sh --offline` | 离线安装：提前准备 `wheelhouse/`（`pip download -r hub-site/requirements.txt -d wheelhouse`） |

---

## 3. 系统依赖（可选组件）

| 组件 | 用途 | 安装命令 | 缺失后的表现 |
|---|---|---|---|
| `ffmpeg` / `ffprobe` | MKV 等浏览器的 HLS 实时转码；m4s 音视频合并 | `sudo apt-get install -y ffmpeg` | 视频用 HLS 转码看不了、m4s 合并失败；其它功能正常 |
| Playwright Chromium | 无头浏览器解析（个别资源提取/DSH 远程登录） | `bash install.sh --with-playwright` | `/api/health` 里 `playwright.chromium=false`，相关功能提示失败 |
| 番茄下载器 `tomato-novel` | 小说本地代理（第 10 章之后正文） | 包内自带（`hub-site/tomato-bin/`） | 自动跳过，小说本地代理不可用，不影响主站 |
| DSH 智能体（Node ≥ 24 + `dsh`） | `/dsh-login` AI 编程 Agent（可选） | `nvm install 24 && npm install -g @deepseek-ai/dsh` | `start-all.sh` 自动跳过，不报错 |

> 这些都不影响主站启动；`GET /api/health` 会告诉你当前各组件是否就绪。

---

## 4. 配置 `hub-site/.env`

首次 `install.sh` 已生成，改完重启生效（`bash stop-all.sh && bash start-all.sh`）。常用项：

| 变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | `8080` | 网站端口（命令行参数可覆盖） |
| `HOST` | `0.0.0.0` | 监听地址 |
| `HUB_DATA_DIR` | `hub-site/` | **运行数据目录**（data.db、uploads、rdm_downloads…），可指到独立数据盘 |
| `HUB_TOMATO_DATA` | `~/tomato` | 番茄小说数据目录（`HOME` 不可写时自动回退 `hub-site/tomato-data`） |
| `HUB_WITH_TOMATO` | `1` | `0` = 不启动番茄下载器 |
| `HUB_ENABLE_DSH` | 自动 | `0` = 不启动 DSH；未装 `dsh` 时自动跳过 |
| `DSH_UPSTREAM_HOST` | `127.0.0.1:3080` | DSH 上游地址（改端口时同步改） |
| `DSH_ACCESS_KEY` | 空 | 公网部署建议设置：`/dsh-login?key=xxx` 才放行 |
| `TURN_SECRET` / `TURN_SERVER_URL` | 空 | P2P 跨 NAT 中继（可选） |
| `HUB_CRAWLER_PROXIES` | 空 | 外部搜索爬虫代理池，逗号分隔（可选） |
| `RDM_MERGE_WORKERS` | `8` | m4s 合并并发 |
| `DOWNLOAD_RATE_LIMIT` | `0` | 单连接下载限速（字节/秒，0=不限） |
| `TZ` | 系统 | 建议 `Asia/Shanghai`（日志时间） |

示例：把数据放到独立数据盘

```bash
# hub-site/.env
HUB_DATA_DIR=/data/hub
HUB_TOMATO_DATA=/data/tomato
```

---

## 5. 迁移旧服务器的数据

包本身**只含程序与空数据库模板**（不带上传文件，避免包体几十 GB）。旧服务器的数据这样搬：

**旧服务器：**

```bash
cd hub-portable
bash scripts/export-data.sh          # 生成 hub-data-YYYYmmdd-HHMMSS.tar.gz
# 内容: data.db + pushed_resources.json + uploads/ + downloads/ + exchange/ + 番茄小说数据
# 需要连 rdm_downloads（临时分片，一般不需要）加 --with-rdm
scp hub-data-*.tar.gz root@新服务器:/opt/
```

**新服务器：**

```bash
cd /opt/hub-portable
bash install.sh
bash scripts/import-data.sh /opt/hub-data-YYYYmmdd-HHMMSS.tar.gz
bash start-all.sh 8080
```

`import-data.sh` 会检查服务未运行、然后按 `HUB_DATA_DIR` / `HUB_TOMATO_DATA` 的配置把数据放回对应目录。
> 迁移后旧的上传记录立刻可用（数据库与 `uploads/` 文件一起搬）。

---

## 6. 常驻运行（可选）

### 6.1 systemd（推荐：开机自启）

```ini
# /etc/systemd/system/hub-exchange.service
[Unit]
Description=Hub File Exchange
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/hub-portable/hub-site
EnvironmentFile=-/opt/hub-portable/hub-site/.env
ExecStart=/opt/hub-portable/.venv/bin/python -m uvicorn backend.main:app --host 0.0.0.0 --port 8080
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now hub-exchange
```

> 主站启动时会自动拉起同目录的番茄下载器（找不到就跳过）；若给 systemd 配了非 root 用户，
> 请确保 `HUB_DATA_DIR` / `HUB_TOMATO_DATA` 对该用户可写。

### 6.2 Nginx 反向代理（HTTPS，可选）

```nginx
server {
    listen 80;
    server_name hub.example.com;
    client_max_body_size 0;          # 大文件上传不限制

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;      # P2P WebSocket
        proxy_set_header Connection "upgrade";
        proxy_buffering off;                          # 流式下载/转码不缓冲
        proxy_read_timeout 3600s;
    }
}
```

### 6.3 Docker（可选）

```bash
cd hub-site
docker build -t hub-site .
docker run -d --name hub-site -p 8080:8080 -v hub-data:/data hub-site
# 或：docker compose up -d --build
```

数据统一在容器 `/data`（`HUB_DATA_DIR=/data`），挂卷即持久化；容器内已装 ffmpeg。

---

## 7. 常见问题（换服务器踩坑清单）

| 现象 | 原因 | 处理 / 已做的修复 |
|---|---|---|
| 启动报 `ModuleNotFoundError: aiofiles / requests / websockets` | 旧 `requirements.txt` 漏列依赖，只在原机碰巧装过 | **已补齐** requirements；`install.sh` 装完做导入自检 |
| `pip` 报 `externally-managed-environment`（PEP 668） | 系统 Python 禁止直接 pip | **已改用 `.venv`**（`install.sh` 创建，start 脚本优先用 `.venv`） |
| 播放器样式丢失、视频不能播，F12 里 `cdn.jsdelivr.net` 失败 | 旧页面从 jsDelivr 拉 hls.js / mpegts.js / plyr，国内服务器常打不开 | **已本地化**到 `hub-site/frontend/assets/vendor/`，不依赖外网 |
| 打开 `/hub-preview.html` 返回 500 | 该路由指向包外目录，文件不存在时 `FileResponse` 抛错 | **已修复**：不存在返回 404 |
| MKV 在线播放转圈/失败、m4s 合并失败 | 缺 `ffmpeg` | `sudo apt-get install -y ffmpeg`；`/api/health` 的 `ffmpeg` 字段可查 |
| 无头解析/资源提取失败 | 没装 Playwright Chromium | `bash install.sh --with-playwright` |
| 小说第 10 章后预览空白 | 番茄下载器没启动 / 数据目录不可写 | 自动拉起 + `HUB_TOMATO_DATA`；`HOME` 不可写自动回退 `hub-site/tomato-data` |
| `start-all.sh` 因为找不到 tomato 直接退出，网站也没起 | 旧脚本 `exit 1` 阻断 | **已修**：找不到只提示并继续启网站 |
| 端口 8080 被占，脚本报错看不懂 | 旧脚本直接起 uvicorn 抛异常 | **已加**端口检测，明确提示换端口：`bash start-all.sh 8081` |
| 停止服务把同机别的 uvicorn 也杀了 | 旧 `stop-all.sh` 用 `pkill -f uvicorn` | **已改**：优先读 `logs/*.pid` 精确停止 |
| DSH 启动失败、日志没权限写 `/var/log/dsh` | 旧脚本写死 `/var/log/dsh` 和 workbuddy 域名 | **已改**：日志写 `logs/dsh-web.log`；未装 dsh 自动跳过；公网域名用 `DSH_PUBLIC_HOST` 传 |
| `~/.tomato` 之类路径不可用（服务账号无 HOME） | 旧代码写死 `~/tomato`、`/root`、`/workspace` | **已改**：环境变量优先 + 自动回退 `hub-site/` 下目录 |
| 想放到别的盘/目录，不想全塞系统盘 | 旧代码数据固定放 `hub-site/` | **已支持** `HUB_DATA_DIR=/data/hub` |
| 迁移后列表里一堆点不开的旧文件 | 只拷了 `data.db` 没拷 `uploads/` | 用 `scripts/export-data.sh` + `import-data.sh` 一起搬 |
| P2P 直传跨机器失败 / 页面卡住 | 反代没关缓冲 / 没放行 WebSocket | Nginx 配 `proxy_buffering off` + `Upgrade` 头；或配 `TURN_*` |
| 容器里 `data.db` 不持久化 | 数据没挂卷 | `docker run -v hub-data:/data`（`HUB_DATA_DIR=/data`） |
| 服务重启后不跑 | 没配常驻 | 用 §6.1 systemd 或 `docker run --restart unless-stopped` |

---

## 8. 验证与排查

```bash
# 健康检查（不鉴权，只读）
curl -s http://127.0.0.1:8080/api/health
# → {"ok":true,"version":"2026.12.27","dirs":{...,"writable":true},"ffmpeg":true,
#    "playwright":{"installed":true,"chromium":true},"tomato":{"running":true},...}

# 日志
tail -f logs/server.log        # 网站（含启动自检：目录是否可写 / 缺哪个组件）
tail -f logs/dsh-web.log       # DSH（若启用）

# 常见排查
ss -ltnp | grep :8080          # 端口占用
ss -ltnp | grep :18423         # 番茄下载器
ls -ld hub-site/uploads        # 数据目录权限
df -h .                        # 磁盘余量
```

启动日志里的 `[startup]` 行会直接告诉你：数据目录是否可写、ffmpeg/playwright/番茄是否就绪。

---

## 9. 升级到新版本包

1. `bash stop-all.sh`
2. 备份数据：`bash scripts/export-data.sh`（或直接备份 `HUB_DATA_DIR` 下 `data.db` 和 `uploads/`）
3. 用新包覆盖**程序目录**（`hub-site/backend`、`hub-site/frontend`、`scripts`、`*.sh`、`README*`、`DEPLOY.md`）；
   **不要覆盖** `hub-site/.env`、`data.db`、`uploads/` 等数据
4. 执行 `bash install.sh`（依赖有变化时会补齐）
5. `bash start-all.sh`，再 `curl http://127.0.0.1:8080/api/health` 核对 `version`

---

## 10. 受限网络 / 透明代理环境适配（小说章节预览）

**现象**：小说「详情 → 章节预览」长时间转圈后显示「点击重试」，番茄下载器日志出现
`IID 注册失败 … error sending request for url (https://log.snssdk.com/…)`；
`/api/health` 的 `tomato.running` 为 `true`，但 `/api/novel/preview-chapter` 返回
`available:false`。

**原因**：沙箱/受限网络下出网 TCP 被透明代理（如 iptables `ZEROPROXY_REDIRECT`）截获，
代理用自签 CA 重签 TLS 证书；番茄下载器（Rust / rustls 内置根证书）不信任该 CA，
TLS 握手失败。普通服务器（直连出网、真实证书）不会出现这个问题。

**处理**：仓库自带垫片源码 `tomato/mark/setmark.c`（给本进程 socket 打
`SO_MARK=0x539`，命中沙箱"该 mark 直接 RETURN"的规则 → 直连站点拿真实证书）和
包装脚本 `tomato/tomato-novel`（自动加载垫片；普通服务器上打 mark 无副作用，
无模块时直接执行本体不影响行为）。

条件：`apt-get install -y gcc`（编译垫片用，可提前一次编好）。

```bash
# ① 首次部署：把随包二进制改名，包装脚本接管（仓库里已有包装脚本）
mv tomato/tomato-novel tomato/tomato-novel.real   # 仅当 tomato-novel 还是原始 ELF 时
gcc -shared -fPIC -O2 -o tomato/mark/setmark.so tomato/mark/setmark.c -ldl
bash start-all.sh 8080

# ② 验证
curl -s "http://127.0.0.1:8080/api/novel/preview-chapter?book_id=7256784068786785336&idx=20"
# → 期望 available:true 且 content 非空（约 2k 字）
```

> 无需垫片的环境：`TOMATO_MARK_BYPASS=0` 可让包装脚本跳过加载直接运行本体。
