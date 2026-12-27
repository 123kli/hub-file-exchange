# Hub 文件交换系统

一站式文件交换、远程下载、P2P 直传平台。

## 功能概览

| 功能 | 说明 |
|------|------|
| 文件上传/下载 | 支持单文件、分片上传，公共空间与密钥交换双模式 |
| 远程下载 (RDM) | 多线程 Range 并发下载、HLS/m3u8 流媒体、m4s 配对合并 |
| 推送下载 | 浏览器扩展嗅探资源 → 推送到服务器后台下载 → 完成自动入库 |
| P2P 快速直传 | WebRTC 点对点传输，不经服务端中转，支持 STUN/TURN |
| CORS 代理 | 自动注入 CORS 头、Referer/Origin/UA 伪装，解决跨域限制 |
| 资源提取 | 网页内嵌视频/音频解析、外部搜索引擎聚合 |
| 外部搜索 · 网络爬虫 | 启动外部搜索即自动开启；反检测爬取在线视频站点 + 网盘资源站点（TLS 指纹/限速/退避/PoW 挑战求解/代理池/站点冷却） |

## 部署

### 快速安装（新服务器）

```bash
bash ../install.sh          # 在包根执行：建 .venv + 安装依赖 + 初始化目录/.env（可重复执行）
bash ../start-all.sh 8080   # 全功能启动；或 bash start.sh 8080（仅网站）
```

> 完整部署指南（系统依赖、防火墙、Nginx、systemd、数据迁移、换机踩坑清单）见包根 [`DEPLOY.md`](../DEPLOY.md)。
> 安装完成后用 `GET /api/health` 自检各组件状态。

### 快速启动

```bash
pip install -r requirements.txt
python -m uvicorn backend.main:app --host 0.0.0.0 --port 8080
```

或使用一键脚本：

```bash
bash start.sh [端口号，默认8080]
```

### Docker

```bash
docker build -t hub-site .
docker run -d -p 8080:8080 -v hub-data:/data hub-site   # 运行数据统一在 /data
# 或：docker compose up -d --build
```

### 环境变量

配置写在 `hub-site/.env`（模板见 `.env.example`），start 脚本自动加载。

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `PORT` / `HOST` | 监听端口 / 地址 | `8080` / `0.0.0.0` |
| `HUB_DATA_DIR` | 运行数据目录（data.db / uploads / rdm_downloads…），可放独立数据盘 | 站点目录 `hub-site/` |
| `HUB_TOMATO_DATA` | 番茄小说数据目录；`HOME` 不可写时自动回退 `hub-site/tomato-data` | `~/tomato` |
| `HUB_TOMATO_API` | 番茄下载器 API 地址 | `http://127.0.0.1:18423` |
| `HUB_WITH_TOMATO` | `0` = start-all 不启动番茄下载器 | `1` |
| `HUB_ENABLE_DSH` | `0` = 不启动 DSH 智能体；未装 dsh 自动跳过 | 自动 |
| `DSH_UPSTREAM_HOST` | DSH 上游地址 | `127.0.0.1:3080` |
| `DSH_ACCESS_KEY` | `/dsh-login` 访问密钥（公网建议设置） | 空（不校验） |
| `DOWNLOAD_RATE_LIMIT` | 下载限速 (bytes/s) | 0（不限速） |
| `RDM_SERVER_MAX_BPS` | 服务器入口带宽 (bytes/s)，用于众机加速门控；不设则自动探测并缓存 6h | 0（自动） |
| `RDM_MERGE_WORKERS` | m4s 合并并发 worker 数（1~8） | 8 |
| `TURN_SECRET` | TURN 中继服务器密钥 | 空（仅 STUN） |
| `TURN_SERVER_URL` | TURN 服务器地址 | 空 |
| `HUB_CRAWLER_PROXIES` | 网络爬虫代理池（逗号分隔，如 `http://a:1,socks5://b:2`），轮询+失败降权 | 空（直连） |

## 扩展安装

Chrome/Edge 和 Firefox 扩展存放于 `frontend/extensions/` 目录，支持：
- 自动嗅探网页资源（video/audio/archive/document）
- 一键推送到 Hub 服务器下载
- CORS 请求头注入
- m4s 流媒体合并
- 阿里云盘/夸克网盘文件检测

## 技术栈

- **后端**: Python 3.11+ / FastAPI / Uvicorn / aiosqlite
- **前端**: 纯静态 HTML/CSS/JS（无框架依赖）
- **文件存储**: 本地文件系统（`uploads/`、`exchange/`、`rdm_downloads/`）
- **P2P 直传**: WebRTC + WebSocket 信令 + STUN/TURN
- **远程下载**: aiohttp 并发 Range 请求，动态线程分配（1~32 线程）
- **众机加速**: 协助端领取 Range 分段直连源站 → 分块 PUT 回传；单机最多 32 段、单次 claim 上限 32（`MAX_CLAIM_LIMIT`），在途预算下限 `avg * MAX_INFLIGHT_SEGS(32)`；服务器按 `link_bps / bps` 门控是否放行协助

## 目录结构

```
hub-site/
├── backend/           # FastAPI 后端
│   ├── main.py        # 主路由、文件上传/下载、P2P 信令
│   ├── rdm_api.py     # 远程下载引擎 (RDM)
│   ├── search_providers.py  # 外部搜索聚合（crawler 搜索源默认参与）
│   ├── web_crawler.py       # 外部搜索 · 反检测网络爬虫（在线视频站点 + 网盘资源站点）
│   ├── resource_extract.py  # 资源解析
│   └── novel_decoder.py     # 小说解码
├── frontend/          # 静态前端
│   ├── index.html     # 主页面
│   ├── pushed.html    # 推送下载页面
│   ├── tools.html     # 工具页面
│   ├── js/            # JavaScript
│   │   ├── app.js     # 主应用逻辑
│   │   └── p2p.js     # P2P 直传逻辑
│   ├── assets/vendor/ # 本地化的第三方前端库（hls.js / mpegts.js / plyr，不依赖外网 CDN）
│   └── css/style.css  # 样式
├── .env.example       # 环境变量模板（install.sh 会复制为 .env）
├── VERSION            # 站点版本号
├── uploads/           # 公共空间文件（可用 HUB_DATA_DIR 移到数据盘）
├── exchange/          # 交换文件
├── rdm_downloads/     # RDM 下载临时文件
├── chunks/            # 分片上传临时目录
└── data.db            # SQLite 数据库（首次启动自动建表）
```

## API 路由

### 健康检查
| 方法 | 路由 | 说明 |
|------|------|------|
| GET | `/api/health` | 部署自检（无鉴权、只读）：数据目录可写性 / 数据库 / ffmpeg / Playwright / 番茄下载器 / 版本号 |

### 文件操作
| 方法 | 路由 | 说明 |
|------|------|------|
| POST | `/api/upload/direct` | 直接上传 |
| POST | `/api/upload/init` | 初始化分片上传 |
| POST | `/api/upload/chunk` | 上传分片 |
| GET | `/api/download/{file_id}` | 下载文件（支持 Range） |
| GET | `/api/files` | 文件列表 |
| DELETE | `/api/files/{file_id}` | 删除文件 |

### P2P 直传
| 方法 | 路由 | 说明 |
|------|------|------|
| POST | `/api/p2p/create` | 创建直传房间 |
| GET | `/api/p2p/room/{room_id}` | 查询房间状态 |
| POST | `/api/p2p/cancel/{room_id}` | 取消直传 |
| WS | `/api/p2p/ws/{room_id}` | 信令 WebSocket |
| GET | `/api/p2p/turn-config` | 获取 ICE/TURN 配置 |

### 远程下载 (RDM)
| 方法 | 路由 | 说明 |
|------|------|------|
| POST | `/api/rdm/download` | 创建下载任务 |
| GET | `/api/rdm/progress/{task_id}` | 查询进度 |
| POST | `/api/rdm/pause/{task_id}` | 暂停 |
| POST | `/api/rdm/resume/{task_id}` | 恢复 |
| POST | `/api/rdm/cancel/{task_id}` | 取消 |
| GET | `/api/rdm/list` | 任务列表 |
| POST | `/api/rdm/push_info` | 推送资源信息 |
| GET | `/api/rdm/pushed_resources` | 推送资源列表 |
| POST | `/api/rdm/pushed_download` | 批量下载推送资源 |
| POST | `/api/rdm/download_m4s` | m4s 配对下载 + ffmpeg 合并 |
| GET | `/api/rdm/proxy_download/{key}` | 代理下载（CORS 绕过） |

### 外部搜索 / 网络爬虫
| 方法 | 路由 | 说明 |
|------|------|------|
| POST | `/api/search/external` | 外部搜索聚合（启动即自动开启网络爬虫，14s 整体预算，超时返回已完成部分） |
| GET | `/api/search/crawler/status` | 网络爬虫状态：站点池 / 请求统计 / 站点健康度（只读） |

> 外部搜索的站点池与反检测机制详见根目录 `README.md` 的「3.4 外部搜索 · 网络爬虫」。
> 旧的三个独立源（555电影 / LIBVIO / 盘搜VIP）已被爬虫整合，代码保留、默认停用。

## 许可证

MIT
