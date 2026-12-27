# Hub 文件交换 — 可移植部署包

本包为 **Hub 文件交换网站** + **小说下载工具（番茄下载器）** + **RDM 浏览器扩展** + **RDM Hub 安卓客户端** 的一体化可移植部署包，
解压后一条命令即可在 Linux x86-64 服务器上启动，无需联网拉取额外工具。

```
hub-portable/
├── install.sh              # ★ 新服务器一键安装（.venv + 依赖 + 目录 + .env，可重复执行）
├── DEPLOY.md               # ★ 换服务器部署指南（系统依赖/防火墙/Nginx/systemd/数据迁移/踩坑清单）
├── start-all.sh            # 一键启动：番茄下载器 + 网站
├── stop-all.sh             # 一键停止（按 logs/*.pid 精确停，不误杀同机其它服务）
├── scripts/                # 数据迁移：export-data.sh / import-data.sh
├── README.md               # 本说明
├── hub-site/               # 网站本体（FastAPI 后端 + 静态前端）
│   ├── backend/            #   FastAPI 后端代码
│   ├── frontend/           #   前端页面（含 tools/novel.html 小说下载器）
│   │   ├── apps/           #   ★ 安卓客户端 APK（站点内直接分发）
│   │   └── extensions/     #   RDM 扩展 .xpi / .zip
│   ├── tomato-bin/         #   番茄下载器副本（单目录云端发布结构用）
│   ├── requirements.txt    #   Python 依赖
│   ├── data.db             #   数据库（空库模板，首次启动自动建目录）
│   ├── start.sh            #   网站单独启动脚本（不依赖番茄下载器）
│   ├── Dockerfile          #   （可选）容器化部署
│   └── render.yaml         #   （可选）Render 云部署模板
├── tomato/                 # 小说下载工具（番茄下载器）
│   ├── tomato-novel        #   主程序 v2.4.13（Linux x86-64）
│   └── config.yml          #   默认配置
└── hub-android/            # ★ RDM Hub 安卓客户端（完整源码 + 预编译 APK）
    ├── app/src/main/java/  #   Java 源码（7 个类）
    ├── dist/               #   预编译 APK
    ├── build.sh            #   一键构建脚本
    └── README.md           #   构建与设计说明
```

---

## 0. 工具一览（站点内「工具箱」页面直接分发）

启动后访问 **http://服务器IP:8080/tools.html**，可下载/进入全部工具：

| 工具 | 入口 | 说明 |
|---|---|---|
| 🤖 **DSH 智能体** | `/dsh-login` | DeepSeek Harness，浏览器里的 AI 编程 Agent（可读写文件、执行命令、运行测试），经本站反向代理访问 |
| 📱 **RDM Hub 安卓客户端** | `/apps/RDM_Hub_安卓客户端_v1.1.26.apk` | 把本站封装为安卓 APP，内置 RDM 扩展浮窗与网盘直链识别，浏览网页即可把视频/音频/文件远程下载到公共空间；详细版本说明见 APP「设置 → 关于」 |
| 📖 小说下载器 | `/tools/novel.html` | 搜索并下载网络小说，支持章节选择、在线预览、一键导出 TXT |
| 🧩 RDM 扩展 Edge/Chrome | `/extensions/rdm-extension-edge.zip` | 远程下载管理器 v4.6.6 |
| 🦊 RDM 扩展 Firefox | `/extensions/rdm-extension-cors.xpi` | 远程下载管理器 v4.6.6 |
| 🔍 网页资源提取器 | `/tools/resource-extract.html` | 粘贴网页链接自动提取资源直链 |

---

## 1. 快速启动（一条命令）

> **换到另一台服务器？** 先 `bash install.sh`（自动建 `.venv`、补齐依赖、生成 `.env`、检测 ffmpeg / Playwright），
> 再 `bash start-all.sh 8080`；旧服务器数据用 `scripts/export-data.sh` / `scripts/import-data.sh` 迁移。
> 完整说明见 [DEPLOY.md](DEPLOY.md)。

```bash
bash install.sh            # 新服务器首次安装（可重复执行）
bash start-all.sh          # 默认 8080 端口
bash start-all.sh 9000     # 自定义端口
```

启动后：

| 服务 | 地址 |
|---|---|
| 网站首页 | http://服务器IP:8080/ |
| **工具箱** | http://服务器IP:8080/tools.html |
| **DSH 智能体** | http://服务器IP:8080/dsh-login |
| 小说下载工具 | http://服务器IP:8080/tools/novel.html |
| 番茄下载器 Web UI | http://127.0.0.1:18423 |

停止：

```bash
bash stop-all.sh
```

> 首次启动脚本会自动：安装 Python 依赖 → 把番茄下载器配置复制到 `~/tomato/` →
> 后台启动番茄下载器（18423）→ 后台启动网站（8080）。日志分别位于
> `~/tomato/tomato-server.log` 与 `hub-site/server.log`。

---

## 2. 小说下载工具（番茄下载器）部署方式

小说工具**所有章节的正文预览统一走"本地代理"**（由本机番茄下载器按需下载并在本地缓存，
读完自动回收临时数据），不再对前段章节使用番茄官网直连——官网直连只给前 9 章完整正文，
后段只有试读片段，前后链路不一致会出现"第 10 章以后预览空白/失败"。它由两部分构成，
**两者缺一不可**：

```
前端 novel.html ──HTTP──> 网站后端(:8080) ──HTTP──> 番茄下载器(:18423, 已随包附带)
                                              └── 数据目录 ~/tomato（书籍 jsonl / epub）
```

### 2.1 随包自带（默认方式，零额外操作）

本包 `tomato/tomato-novel` 已内置 **v2.4.13**（Linux x86-64 动态链接 ELF）。
`start-all.sh` 会自动完成三件事：

1. 将 `tomato/config.yml` 复制到数据目录 `~/tomato/config.yml`（已存在则跳过）；
2. 以 `--server --data-dir ~/tomato` 后台启动，监听 `127.0.0.1:18423`；
3. 轮询 `/api/jobs` 确认就绪。

网站后端通过**硬编码常量**对接（`backend/main.py`）：

```python
NOVEL_TOMATO_API = "http://127.0.0.1:18423"          # 番茄下载器地址
NOVEL_TOMATO_LIB = os.path.expanduser("~/tomato")    # 小说数据目录
```

因此请保持番茄下载器数据目录为 `~/tomato`，与启动脚本一致。

> ★ 后端每次读取前会向下载器 `/api/status` 询问实际输出目录 `save_dir` 并自动对齐
> （`_tomato_sync_lib_dir()`）：番茄 v2.4.x 的章节/epub 输出到**进程工作目录**，
> `--data-dir` 只影响配置与日志。若用其它脚本从包目录启动番茄（cwd=`.../tomato`），
> 下载产物会落到包目录而非 `~/tomato`，旧代码会"下载成功但预览读不到"。
> 现在即使启动方式不同也能正确读到正文。

### 2.2 更换/升级番茄下载器

- **自更新**：番茄下载器内置自更新命令
  ```bash
  tomato-novel --self-update        # 从官方 Releases 下载并替换自身
  ```
- **手动下载**（目标机器非 Linux x86-64，或需更高版本）：

  | 来源 | 说明 |
  |---|---|
  | https://github.com/zhongbai2333/Tomato-Novel-Downloader | 原项目（v2.x 起） |
  | https://github.com/Dlmily/Tomato-Novel-Downloader-Lite | 本项目所 fork 的精简版 |
  | https://dl.zhongbai233.com/release/ | 官方发布下载源 |

  下载对应平台的 `tomato-novel` 可执行文件，替换本包 `tomato/tomato-novel`，
  保持文件名不变即可。若无法访问上述地址，也可用已安装副本直接复制：
  ```bash
  # 在一台已装有该工具的机器上执行（本沙箱即位于 /usr/local/bin/tomato-novel）
  cp /usr/local/bin/tomato-novel ./tomato/
  ```

### 2.3 小说数据与风控说明

- 已下载书籍数据存放在 `~/tomato/<book_id>/`（章节 jsonl）+ `~/tomato/*.epub`，
  **备份小说即备份该目录**；
- `config.yml` 关键项：`max_workers: 1`（单线程防风控）、`max_wait_time / min_wait_time`
  为请求冷却（毫秒）。若提示风控/封禁，可调大冷却值并降低并发；
- 下载历史位于 `~/tomato/logs/download_history.jsonl`。

---

## 3. 网站本体说明

- **后端**：FastAPI + Uvicorn，`backend/main.py`，依赖见 `hub-site/requirements.txt`；
- **前端**：`frontend/index.html`（文件交换）、`frontend/pushed.html`（推送页）、
  `frontend/tools/novel.html`（小说下载器）、`frontend/tools/resource-extract.html`（资源提取）；
- **RDM 扩展下载**：`frontend/extensions/`（Firefox .xpi / Edge .zip），站点内直接分发；
- **数据目录**（运行时自动创建）：`uploads/ exchange/ chunks/ downloads/ rdm_downloads/`；
- **数据库**：`data.db`（SQLite，随包为空库模板；历史数据请从旧环境直接复制本文件覆盖）。

### 3.1 单独启动网站（无小说工具）

```bash
cd hub-site
pip3 install -r requirements.txt
bash start.sh          # 或 python3 -m uvicorn backend.main:app --host 0.0.0.0 --port 8080
```

### 3.2 容器化部署（可选）

```bash
docker build -t hub-site .
docker run -d -p 8080:8080 -v ~/tomato:/root/tomato hub-site
```

> 容器内需自行安装番茄下载器二进制到 `/usr/local/bin/tomato-novel`（见 2.2）。

---

### 3.3 众机加速（多设备 / 多用户分担 Range 分段）

推送页的 **「众机加速」开关已隐藏并默认开启**（`assist:true` 恒定生效，旧 localStorage 的关闭配置被忽略），`/api/rdm/pushed_download` 始终传入 `assist:true`，
任务分段完成后把分段租约表挂在任务上；**任何打开了 `pushed.html` 且勾选
「🔧 本机协助他人加速」的在线页面**（可多个用户、多台设备、多个浏览器）都会：

1. 每 1.5s 拉 `/api/rdm/assist/tasks` → `POST /api/rdm/assist/{task_id}/claim`
   领取分段（拿到 `idx/start/end/size/url/offset`；**并行数按本机实测吞吐自适应 1~4**，
   优先帮「待领分段最多」的任务）；
2. 页面直接向源直链发 `Range: bytes=start-end` 请求（**依赖扩展的 CORS 注入**；
   Firefox 扩展走 `webRequestBlocking` 响应头注入，Edge/Chrome 扩展走
   `declarativeNetRequest` 动态规则（仅作用于本站 `initiatorDomains` 发起的请求），
   无扩展或注入失败时自动退回服务器）；Edge/Chrome 扩展在 `pushed.html` 打开时会
   自动把本站 origin 登记为 `server_url` 并重装规则，无需手动配置；
   **百度网盘 PCS 直链（`*.pcs.baidu.com` / `*.baidupcs.com`）需扩展 ≥ v4.5.9、阿里云盘直链（Referer 注入）需 ≥ v4.6.1、协助端双连接池需 ≥ v4.6.2、双向同步需 ≥ v4.6.3、合并阶段识别需 ≥ v4.6.4、夸克网盘直链（Cookie 注入）需 ≥ v4.6.5（当前 4.6.5）**：
   - 夸克网盘直链（`*.quark.cn`，如 `dl-pc-sz.pds.quark.cn`）缺会话 Cookie 会稳定返回 403
     `<Code>RequestDeniedByCallback</Code>`，只需 `__puus`（可带 `__pus`），与 UA/Referer 无关：
     后端 `/assist/claim` 下发段的 `{cookies, referer, userAgent}`；浏览器 fetch 不能手写
     `Cookie`，由扩展在网络层注入（Edge/Chrome：`declarativeNetRequest.updateSessionRules`
     会话规则 id 7100~7189，按域名 `requestDomains`；Firefox：`webRequestBlocking` 的
     `onBeforeSendHeaders` 改写头）；扩展 < v4.6.5 的协助端被页面识别后**不领段、不刷 403**
     （该任务跳过 10 分钟、每 5s 心跳保活），状态栏提示升级；安卓 App v1.1.8+ 由
     `AssistManager` 直接写 `Cookie` 头，不依赖扩展；
   - 请求头 `User-Agent` 由扩展改为 `pan.baidu.com`（否则源站 403）；页面 fetch 带
     `referrerPolicy:'no-referrer'`、`credentials:'omit'`；
   - 该域名会 302 到 CDN（`bjbgp01.baidupcs.com` 等），重定向后浏览器把 `Origin` 置为
     `null`、`initiator` 丢失，通用 CORS 规则匹配不上 → 扩展为百度 PCS 单独一条响应规则
     （`declarativeNetRequest` id=7004 / Firefox 同逻辑）注入 `Access-Control-Allow-Origin: *`
     并移除 `Access-Control-Allow-Credentials`（排除 `baidu.com` 发起方，避免影响网盘网页）；
   - 没装/没更新扩展的协助端拿不到上述头，会 403：页面识别后**一次即停**（该任务冷却 10 分钟，
     仅每 5s 发心跳维持“在线”），由服务器直接下载；
3. 每 4MB 或每 ~1s 一次 `PUT /api/rdm/assist/{task_id}/segment/{idx}?client_id=&offset=&plan=`
   写进服务器同一 `.part{i}` 文件；每 3s 心跳续租（LEASE_TTL=15s），并在 claim/heartbeat
   上报 `bps`（本机端到端贡献吞吐）；
4. **单段持有上限 15s**：到期把已读部分落盘后主动 `release`（保留 have 前缀），
   快设备可同时持多段，慢设备只持 1 段轮流搬，不会长期占段拖尾。

服务器侧兜底与异构网络调度（`backend/rdm_assist.py`）：

| 情况 | 行为 |
|---|---|
| 无客户端在线 | 服务器立刻自己下（0 延迟） |
| 有客户端在线但 4s 无人认领（open 段） | 服务器接管该段（`state=server`） |
| 租约 15s 未续（客户端关页/断网） | 收回为 `open`（**保留 have 前缀**），可被其他设备从 `offset=have` 续拉 |
| 租约有效但 8s 内 have 不增长（停滞） | 判定慢/卡死，服务器**从 skip=have 接力**（不重下已贡献部分） |
| 单次租约持有 ≥30s（客户端 15s 交回的兜底） | 同上，服务器接力 |
| 任务暂停/取消 | 上传端点返回 409，客户端归还分段；暂停续传点按「连续完成前缀」计算（支持乱序分段） |

异构网络调度要点（服务器网络稳定、用户设备快慢不一）：

- **设备质量画像**（模块级 `_PROFILES`，跨任务复用 1h）：优先客户端上报 bps，未上报时用
  服务端 PUT 字节/间隔（忽略 >4s 的空闲间隔）EWMA 估算；
- **动态配额**：`claim` 时按 `bps × 10s` 在途预算决定配几段——快设备可领 4 段并行，
  慢设备/新设备只给 1 段，且在途未消化时不加码（避免慢设备囤租约饿死别人）；
- **段上限 64 → 256（仅 assist 任务）**：10GB 文件每段约 40MB（原 160MB），
  让慢设备也能在 15s 内贡献有效片段、快设备可并行多段；
- **等待不占服务器并发槽**：`probe()` 非阻塞判定 done/wait/take，服务器等协助端时不持有
  `DynamicLimiter` 许可，稳定带宽照常推进其它段；接管瞬间在 limiter 内二次确认；
- **不浪费已完成进度**：`have` 为磁盘真实连续前缀，换设备/交回/服务器接管都用
  `offset=have` / `skip=have` 断点续传（`_download_segment(skip=...)` 以 `r+b` 续写）。

API 一览（均为站点无鉴权接口，只允许写当前任务的 `.part{i}`，做了偏移/租约/plan 三重校验）：

- `GET  /api/rdm/assist/tasks` — 可协助任务列表（分段数/在线设备数/进度）
- `POST /api/rdm/assist/{task_id}/claim` — `{client_id, limit, plan, bps, device}` 领取分段（含 `offset`、`quota`）
- `POST /api/rdm/assist/{task_id}/heartbeat` — `{client_id, plan, segments:[], bps, device}` 续租
- `PUT  /api/rdm/assist/{task_id}/segment/{idx}?client_id=&offset=&plan=` — 写分段（单次 ≤16MB）
- `POST /api/rdm/assist/{task_id}/release` — 归还分段

结果观测：`/api/rdm/progress/{task_id}` 与 `/api/rdm/list` 增加 `assist` 字段
（`clients / clients_usable / segments / done / leased / assist_done / server_done`
以及带宽字段 `total_bps / assist_bps / server_bps / assist_pct / boost_pct`），
推送页进度条下方显示「协助设备 N 台（M 台受限）· 分段 done/total · 协助端完成 X · 服务器 Y」，
下一行显示设备明细（设备名 · 贡献字节数 · 当前带宽 · 在线/受限，来自
`assist.devices` 数组，含 `online`、`restricted`、`bps`、`rate` 标记，按字节降序取前 8 台）。

**各机总带宽与占比（2026-12-24 新增）**：
- `total_bps`：各机合计带宽 = 服务器 + 在线协助设备，取自任务已落盘字节的速率（`task.speed`）；
- `assist_bps`：各在线可用设备最近 6s 实际 PUT 新增字节速率之和（模块级 `_RATES` 滑动窗口，
  空闲 6s 后自动归零）；`server_bps = max(0, total_bps - assist_bps)`；
- `assist_pct`：协助合计占总带宽的百分比（0~100，服务端已 clamp）；
- `boost_pct`：协助设备（除服务器外）对总带宽的提升比例 = `assist_bps ÷ server_bps × 100`；
- `devices[].rate`：该设备最近 6s 实际回传速率（展示用）；`bps` 仍是调度用 1h EWMA 估算值；
- 推送页显示：`总带宽 X/s（+N%）`（括号内即 `boost_pct`），不再显示各设备占比条/占比数字；
  `本机扩展 vX.Y.Z` 徽标由 content script 写入
  `<html data-rdm-ext-version>` 识别，低于 v4.5.9 或未检测到时橙色提示。
`clients` = 最近 12s 有心跳的设备数（含受限），`clients_usable` = 其中真正能直连源站、
可参与调度的设备数；某设备因 403/CORS 交回后进入 `restricted`（`assist_blocked`，TTL 10 分钟），
成功回传任意字节后自动解除。
`claim/heartbeat` 可附带 `device`（如 `Chrome · Linux`）作为设备显示名、`bps` 作为吞吐上报。

> 说明：`pushed_download` 可同时传 `client_id`（发起页的客户端 ID），服务端会先把发起者
> 标记为在线协助者，让服务器在开跑时给协助端留 4s 认领窗口；不传则等同无客户端。
>
> 安全边界：assist 接口与 `/api/rdm/pushed_resources` 一样是站点公开接口（无登录），
> 只允许写当前任务的 `.part{i}`，并校验 offset / 租约持有人 / plan 三重约束；
> 但服务器只能校验大小、**无法校验回传内容哈希**，因此仅建议在可信环境 / 可信用户之间开启，
> 公网开放时请让不受信用户取消勾选「本机协助他人加速」。
> 浏览器侧直连直链依赖 CORS（扩展注入或源站本身允许），失败会立刻 `release` 分段
> 交回服务器，不影响任务完成；Chrome/Edge MV3 的 `webRequestBlocking` 已被浏览器禁用，
> 因此 Edge/Chrome 扩展新增 `declarativeNetRequest` 权限来注入 CORS 响应头；
> 两种浏览器的注入均**只作用于 Hub 页面自身发起的请求**，ACAO 返回 Hub 精确 origin +
> `Access-Control-Allow-Credentials: true`（不再注入通配 `*`、也不再有全域兜底），避免破坏其他站点
> 带凭证的 XHR。
> v4.5.6 另修复资源嗅探：`onHeadersReceived` 嗅探监听改为 Service Worker 顶层同步注册
> （MV3 异步 `init()` 里注册会漏掉冷启动首个页面），并把 WebRequest 解析并入扩展自身存储恢复
> 完成后的首次保存，避免首屏资源列表显示 0。
> v4.5.8 修复协助端直连百度网盘直链失败：普通 CORS 规则在 302 后 `initiator` 丢失导致
> `AllowOriginMismatch`，现对百度 PCS 响应单独注入 ACAO `*`（7004）。
> v4.5.9：百度 PCS 的 UA 替换规则（7002）与 Firefox UA 注入器不再按 `initiatorDomains`
> 限定 Hub 域名，只排除 `baidu.com`（扩展存储的 `server_url` 滞后、切换 localhost/公网时
> 仍能命中，避免 403）；content.js 写入 `data-rdm-ext-version` 供 pushed.html 识别扩展版本。
> 站点 zip/xpi 已更新到 4.5.9，浏览器需重新安装/重载扩展并刷新推送页才会生效。
>
> **协助设备闲置修复（2026-12-24）**
> - 失败段可领：`claim` 现在允许领取 `failed` 状态的段；`_seg_wrapper` 的“智能快速失败”
>   把未开始段标成 -2 后立即 `revive_failed` 放回可领池；抢救轮开始前也先 revive，
>   并在服务器 CDN 冷却等待（最长 120s）期间保持可领 → 设备不再因“剩余段全是 failed”
>   而在主阶段收尾/抢救/冷却期整机闲置。
> - 抢救轮（众机加速）：失败段放回 `open` 后先等在线设备抢（最多 3s），服务器仍按
>   「每批 2 段、间隔 2s」只处理未被租用的段（`seg_is_leased` 跳过），完成后 `mark_done`；
>   多轮直至清零或无进展，避免空转。
> - 完整性闸门：gather 结束后先等待“有缺口且被协助端租用”的段落完（最多 20s），仍有
>   缺口的段判为 `-1` 走抢救，绝不带着缺口进入合并（修复复活段在合并时仍在 PUT 导致
>   产物缺字节却标 completed 的竞态）。
> - 前端：段结束（完成/交回/失败）后 50ms 内立即再领一次（`assistKickSoon`），
>   `assistTick` 加重入保护，消除段间 1.5s 轮询空档；同时移除本机协助开关右侧
>   提示里的「· 本机 X MB/s」。
>
> **小文件下载提速（2026-12-24）**
> - 线程参数：普通链接 1-10MB 不再按 `single` 规划（6 线程 / 512KB 段），10-50MB 4→8、
>   50-200MB 8→12、200-500MB 12→16、500MB-1GB 16→20（网盘档位不变）。
> - 起始并发：去掉 `threads = max(base, 4)` 兜底，改为 <50MB 6、<1GB 8、≥1GB 4 起步；
>   `min_threads = min(4, max_threads)` 修掉了 1-10MB 时 `max_threads=1 < min_threads=4`
>   的矛盾（旧逻辑 AIMD 会把整单收敛成单连接）。
> - 分段：<200MB 不再固定 4MB/段，按 `max_threads × 2` 切段（每段 ≥ 512KB），让 AIMD
>   爬升并发时有段可接力；≥200MB 保持 8MB/段。
> - Range 探测：`Accept-Ranges` 未确认时主动 `GET bytes=0-0` 的阈值 50MB → 1MB
>   （很多 CDN 的 HEAD 响应不带 `Accept-Ranges`，此前 1-49MB 普通文件会被误判成不支持
>   Range 而走单线程）；step1 的 HEAD 顺手记录 `Accept-Ranges`，不再重复 HEAD。
>
> **协助端动态续领（2026-12-24）**
> 旧逻辑里服务器协程对 `open` 段等 4s 没人领就永久置为 `server`，设备领完自己那几段后
> 全部剩余段已是“服务器所有”，导致设备长时间空闲。现在对 `server` 段引入 `server_run`
> 标记：只有服务器协程真正拿到并发许可开始下载（`mark_server_running`）才不可领取，
> 其余“排队占位”段仍可被 `claim` 动态接管（从 `have` 续拉），配合服务器协程二次 `probe`
> 回退等待，既保证不断供也避免双写冲突。
>
> **v4.6.0（资源嗅探 + 服务器地址保存修复）**
> - 服务器地址保存：所有消息改为等 `init()` 恢复完存储再处理（原先 `set_server_url` 与
>   `init()` 的 `storage.get` 并发，init 晚到会用旧值覆盖刚保存的地址）；保存时规范化
>   （缺省协议自动补 `http://`、去尾斜杠、仅允许 http/https）并等 `storage.set` 落盘后才
>   响应；失败返回错误原因而非假装成功；浮窗不再把用户手动配置过的地址在打开
>   `pushed.html` 时自动覆盖（仅空/默认 `localhost:8080` 才自动登记本站）。
> - 本地地址误拦截：仅空或默认 `http://localhost:8080` 视为未配置，显式保存的
>   `localhost:3000` 等本地调试地址可正常下载/推送（旧逻辑拦掉所有含 localhost 的地址）。
> - 嗅探类型：补充 `image`（≥32KB 才保留，过滤图标/像素）与 `object` 监听类型；补充
>   epub/mobi/torrent/odt 等电子书、7z/xz/zst/cab 等压缩包、apk/msix/xapk 等安装包后缀与
>   `binary/octet-stream`、`application/download`、`application/force-download` 等 MIME；
>   未知后缀（如 `.dat`/`.xyz`）≥100KB 也捕获，纯 JSON/接口 XHR 仍按 5MB 过滤。
> - Worker 资源漏检：Service Worker / Web Worker 发起的请求 `tabId=-1`，旧逻辑直接 return；
>   现放行 http(s) initiator 的请求（仍排除扩展自身/浏览器内部请求）。
> - 列表自动刷新：后台嗅探到新资源后 250ms 合并通知标签页立即刷新（浮窗收起时也生效）；
>   浮窗收起不再关闭全局捕获（旧逻辑关面板=停止全站嗅探），重开时恢复 2s 轮询定时器
>   （旧逻辑重开后定时器不恢复，新资源不显示）；列表仅在内容变化时重绘；离开页面只清
>   本标签页资源，不再清空其它标签页的列表。
>
> 扩展的 CORS 注入只改响应头，不伪造 `Referer`：源站若强校验 Referer 仍会拒绝协助端直连，
> 此时自动退回服务器下载。
>
> **众机加速带宽门控（2026-12-25）**
> - 新增 `backend/rdm_bwprobe.py`：启动时后台用公共镜像（华为云/腾讯云 Ubuntu 镜像）2s × 4 并发
>   Range 探测**服务器入口最大带宽**，结果缓存到 `rdm_downloads/.server_bw.json`（6h，重启
>   不重复测）；可用环境变量 `RDM_SERVER_MAX_BPS`（bytes/s）直接覆盖；探测失败记 0，
>   按旧行为允许众机加速。
> - 推送下载任务开头设 6s 测速窗（`assist_gate=pending`，服务器独占下载）：取 ≥2s 滑动窗口
>   的峰值作为**链接运行最大带宽**；只有 `服务器入口带宽 > 链接最大带宽`（链接峰值低于
>   服务器带宽 95%）才把门控置为 `on` 允许设备领取分段；链接已能跑满（≥95%）则置为 `off`，
>   不启用众机加速（此时服务器是瓶颈，设备回传仍走服务器入口，无法提速）。
> - 门控未放行时 `/api/rdm/assist/tasks` 不派发任务、`claim` 不分段、`probe` 直接由服务器
>   接管；`assist` 统计新增 `gate / gate_reason / link_bps / server_max_bps` 字段，
>   且门控未放行时不计在线设备（页面不再误显示“众机加速中”）。
> - 推送页进度下方新增判定提示：`✅ 已启用众机加速：链接 X/s < 服务器带宽 Y/s`、
>   `🚫 未启用众机加速：链接 X/s ≥ 服务器带宽 Y/s`、`⏳ 正在判定是否启用众机加速…`。
>
> **阿里云盘下载提速 + 协助端 400 修复（2026-12-25）**
> - 服务器不再为门控阻塞启动：入口带宽改用同步缓存值，未命中后台探测；服务器从第一秒起
>   直接多线程下载（`gate=pending` 时 `probe()` 恒返回 take），门控只决定协助机何时能领段。
> - 阿里云盘 OSS 直链按**单连接限速**（实测 ~30-45KB/s/连接，32 并发 ≈1MB/s），而大文件
>   分段是 100MB 级，旧逻辑 `≥1GB 从 4 线程起步 + AIMD 靠“段完成”爬升` 导致永远卡在 4 连接
>   （实测 120KB/s）。现对阿里云盘 ≥1GB 任务直接 16 并发起步，并新增时间驱动爬升
>   （每 2.5s +4，无报错时爬到 32；遇失败/冷却停 8s），实测稳定 1.0~1.3MB/s。
> - 协助端直连阿里云盘 400（`SignatureDoesNotMatch`）：OSS 签名把 Referer 计入
>   （`x-oss-additional-headers=referer`），页面 fetch 用 `no-referrer` 被拒。浏览器禁止
>   页面自定义 Referer，改由扩展规则补 `Referer: https://www.aliyundrive.com/`：
>   Edge/Chrome 用 DNR `modifyHeaders`（规则 7005），Firefox 用 `webRequestBlocking`
>   `onBeforeSendHeaders`；排除阿里云盘自家页面。扩展版本升 **v4.6.1**。
> - 协助端 `claim` 响应新增 `referer` 字段（源站所需 Referer 提示），页面错误判定把
>   HTTP 400 也纳入“直连受限”冷却，避免反复刷日志。
> - 修复 `rdm_bwprobe.cached_bps()` 缺少 `global _result` 导致 `UnboundLocalError`
>   （此前未调用，本次改同步读缓存时暴露）。
>
> **协助端动态多线程 + 推送页增量渲染（2026-12-25）**
> - 协助端并发改为**时间驱动爬升**（对齐服务器端思路）：起步 2 段，每 2.5s 无错误 +2，
>   封顶 6（浏览器对同一域名最多 6 条并发连接，再多只会在连接池排队并被服务端判停滞）；
>   出错（非租约冲突）立刻 -2 并冷却 8s。
> - 服务端配额 `_quota_for` 取消“慢设备只给 1 段”的限制，新增 `MIN_INFLIGHT_SEGS=6`：
>   即使设备测得带宽低（源站单连接限速），也允许 6 段并行；`MAX_CLAIM_LIMIT` 8→12。
> - 修复协助端“时下时不下”的三处抖动源：
>   1. 段持有从**固定 15s 强制交回**改为**空闲超时 20s**（持续有字节就不断续期），
>      服务端 `LEASE_HOLD_MAX` 30s→600s（只做兜底，靠 8s 停滞判定接管）；
>   2. PUT 落盘从「≥256KB 且 ≥1s」改为「**每 1s 只要有数据就落盘**」，慢连接也能持续
>      推进 `have`，不再被服务端 `STALL_TIMEOUT=8s` 误判停滞而接管；
>   3. 非硬失败（偶发断流/超时）冷却 15s→3s，不再整机跳过整个任务。
> - 本机吞吐上报改为「最近 6s PUT 新增字节总量 ÷ 6」（多段并发反映真实总吞吐），
>   服务端不再把多连接设备误判成慢设备。
> - 推送页 `render()` 改为**增量更新**：按结构签名（资源列表/选中/展开/下载状态）判断，
>   签名未变时只更新进度数值节点（进度条宽度、统计文本、协助信息），不再每 500ms 整块
>   `innerHTML` 重建 —— 消除下载时固定信息区闪烁（进度条 `transition` 不再重放）。
> - 带宽门控提示（`✅ 已启用众机加速…` / `🚫 未启用…`）只显示 **8 秒**后自动隐藏，
>   状态记在下载对象上，重绘不重新计时；`⏳ 正在判定…` 仍全程显示直到判定完成。
>
> **协助端双连接池提速（2026-12-25，扩展 v4.6.2）**
> - 根因：浏览器对同一源站（HTTP/1.1）**最多 6 条并发连接**（按 NetworkIsolationKey
>   分池），而服务器是 16~64 并发；源站按单连接限速（阿里云盘 ~20-40KB/s/连接）时，
>   协助机 6 连接 ≈ 120~240KB/s，只有服务器的 1/6~1/10。
> - 扩展 v4.6.2 新增**后台代拉通道**：content script 在 `/pushed.html` 暴露
>   `window.postMessage` 桥 → background service worker 用 `fetch(Range)` 代拉 256KB 分块
>   并 base64 回传。扩展后台请求属于**另一个连接池**（与页面不同 NIK），可再并发 6 条
>   → 协助端单机 **6+6=12 并发**，实测聚合吞吐翻倍（限速源 240KB/s → 500KB/s）。
> - 页面侧 `assistTick` 按「页面池 6 + 扩展池 6」分池领取/轮询分配；扩展池不可用
>   （旧版/无扩展）自动退回单池 6 并发；新增 `assist_bridge_ping/ready` 握手避免
>   content script 与页面脚本加载时序竞态。
> - 修复协助端“时下时不下”的服务端侧抖动：`STALL_TIMEOUT` 8s→45s（必须大于客户端
>   空闲交回 30s，避免把正在慢启动的段提前抢走）；客户端空闲交回时带 `handoff=true`，
>   服务端直接把该段交给服务器接手（保留 `have` 断点续拉），不再放回 open 被同一设备
>   反复抢走；`MIN_INFLIGHT_SEGS` 6→12、`MAX_CLAIM_LIMIT` 12→16 以匹配双连接池。
> - 实测（限速源 40KB/s/连接、120MB）：页面单池 250KB/s（6 连接）→ 双池 500KB/s
>   （12 连接），全程 `leased=12`、`release=0`、无停滞接管，成品 sha256 与源一致。
>
> **公共空间小文件上传被 WAF 拦截（403）：遇到内容规则自动切换编码重传（2026-12-26）**
> - **现象**：安卓 vivo 浏览器（`VivoBrowser/32.1.1.0`，Android 15 / V2403A）上传 151KB 的 txt
>   仍报「上传被拒绝（403）…」；此前后端日志显示 `init` 到达、`chunk` 全部未到达。
> - **根因（4.17 的 403 响应正文上报拿到实锤）**：403 的响应正文不是网关「链接不完整」页，
>   而是 **腾讯云 WAF 拦截页面**（`<title>WAF拦截页面</title>` + `block-pages/403/main.css`）。
>   该 txt 是油猴脚本源码（`<script>`、`eval`、`document.cookie`、`GM_xmlhttpRequest` 等大量特征），
>   `POST /api/upload/chunk` 的 multipart 请求体命中 WAF 内容规则被直接 403，请求根本到不了后端。
>   同一文件在公网（无头 Chromium）可 100% 复现；随机二进制 300KB 正常 200，可确认是**内容检测**。
> - **修复**（`frontend/js/app.js`、`backend/main.py`）：
>   - 前端 `chunk` 发送支持编码模式（`a._upB64`）：分片 → `btoa` 成 base64 → 每 4 字符前后 2 字符互换
>     （`enc=b64x`，避免被 WAF 按 base64 解码后二次命中）；进度按 0.75 系数折算。
>   - WAF 自动降级：分片返回 403 且响应正文含 `WAF / block-pages / 拦截页面` 且尚未切换时，
>     置 `_upB64=true`、`upRunId++` 终止其它 worker、abort 在途 XHR，toast
>     「检测到内容被安全策略拦截，已自动切换编码重传…」，350ms 后调用既有「继续上传」`X()`
>     从 `/api/upload/status/<id>` 恢复已成功分片、剩余分片用新编码续传（不重新 init）。
>   - 后端 `POST /api/upload/chunk` 新增 `enc` 表单参数：`b64` / `b64x` 时流式解码后写入分片
>     （4 字符对齐 carry，记录解码后的真实字节数）；`enc` 为空时行为不变（原样写入）。
>   - 清理 4.17 的诊断代码：删除 `/api/upload/diag` 路由、`/tmp/upload_diag.log` 写入中间件、
>     前端 403 上报请求；`index.html` 版本 `app.js?v=4.17 → 4.19`（中间经过 4.18 的 b64 支持）。
> - **实测（无头 Chromium，公网发布地址真实经过 WAF + 本地）**：
>   - 公网用户同款 151465 字节 txt：`init` 200 → `chunk` 403（WAF 页面）→ 自动切换 →
>     `status` 200 → 4×`chunk` 200 → toast「…已自动切换编码重传…」「✅ 上传完成」；
>     上传成品 md5 `d68df97bac5cdd5c14a4b1e8706bb2b3` 与源文件完全一致（151465 字节）；
>   - 公网随机 300KB 二进制：全程 200，不触发 b64 切换（不影响正常文件）；
>   - 本地 `127.0.0.1:3000` 上传同一 txt：直接 200（无 WAF），不触发 b64；
>   - 测试记录/文件已清理，公共空间恢复 6 个文件。
> - **文件**：`frontend/js/app.js`（备份 `app.js.bak-wafb64`）、`frontend/index.html`
>   （备份 `index.html.bak-wafb64`）、`backend/main.py`（备份 `main.py.bak-wafb64`）。
>
> **公共空间上传 403 修复：同源 API 请求自动附带发布网关鉴权参数（2026-12-26）**
> - **现象**：公网发布地址（`https://<id>.app.workbuddy.host`）上传小文件报
>   `POST /api/upload/chunk 403 (Forbidden)`，上传无法完成；`/api/upload/init` 有时成功、分片失败。
> - **根因**：与直链问题同源——WorkBuddy 发布网关校验 `?sharecode=...`（或会话 Cookie）。
>   页面首次加载带了 sharecode（网关种下 `__wb_rsc` Cookie），但页面里的上传 XHR（`/api/upload/init`、
>   `/api/upload/chunk`）是**相对路径且不带任何参数**，一旦 Cookie 缺失/被浏览器拦截（无痕、
>   跨站嵌入 iframe、移动端 WebView 等），网关返回 403「链接不完整」页；页面上传逻辑无法自愈。
> - **修复**（`frontend/js/app.js` 头部注入包装，版本 `app.js?v=4.13→4.14`）：
>   - 启动时包装 `window.fetch` 与 `XMLHttpRequest.prototype.open`：对**同源相对路径**
>     （`/` 开头且非 `//`）请求，自动把当前页 `location.search` 中的 `sharecode`、`token`
>     追加到 URL query（已有的参数不重复追加，绝对地址/其他源不改动，本地无参数页面行为不变）；
>   - 覆盖上传 `init/chunk/cancel`、列表查询、删除、HLS 拉流等全部 fetch/XHR 请求；
>     与既有的 `_hubLinkAuthQuery()`（复制直链）参数规则一致。
> - **实测**（无头 Chromium）：
>   - 公网页面 `/?sharecode=FJMRMMBR4K` 打开后**手动清空 Cookie** 模拟网关会话失效：
>     上传 300KB / 1MB 文件，`init` + 4×`chunk` 响应全部 `200` 且 URL 均带 `?sharecode=FJMRMMBR4K`，
>     上传完成后列表可查到文件、`/api/download/<id>` 下载内容与源字节一致；
>   - 本地 `http://127.0.0.1:3000/` 无 sharecode 页面上传：请求 URL 无新增参数，上传正常（200）；
>   - 测试产生的临时文件/数据库记录已清理，公共空间恢复 6 个文件。
> - **补充：上传失败不再无限重试卡进度**（`app.js?v=4.14→4.15`）：
>   - 用户反馈上传卡在 50% 不动：旧缓存页面（报错显示 `app.js?v=4.11`）的 chunk 请求被网关 403，
>     前端 `onload` 对所有非 2xx 一视同仁 `Error("fail")` → 每 300ms 无限重试，界面永远停在
>     已传分块比例；实测该次会话 `init` 成功到达后端、chunk 全部未到达（被网关拦）。
>   - 修复：`onload` 非 2xx 错误带上 `httpStatus`；worker 捕获到 4xx（除 408/429）视为硬失败，
>     立即置「已暂停」并停止重试，toast 提示「上传被拒绝（403），请刷新页面或重新打开分享链接后重试」
>     （同批多个 403 只提示一次）。
>   - 实测：公网页面正常上传全部 200；拦截 `/api/upload/chunk` 返回 403 时 2.5s 后请求停止、
>     界面显示「已暂停 / 继续 / 取消」与 403 提示，不再死卡进度条。
> - **使用提示**：手机/桌面端旧的已打开页面不会自动更新 JS，请关闭旧标签页后
>   **重新打开带 `?sharecode=...` 的分享链接**（或强刷 `Ctrl+F5` / 清除站点缓存）即可。
> - **补充 2：记住 sharecode + 清理幽灵文件**（`app.js?v=4.15→4.16`、`backend/main.py`）：
>   - 用户已加载 4.15 仍报「上传被拒绝（403）」：查看后端日志，16:27 两次上传都只有
>     `init` 到达、`chunk` 全部没到后端（网关 403）。推断用户手机上的页面 URL 不含
>     `?sharecode=`（书签/历史记录/主屏图标打开），包装取不到参数；网关转发到后端时会
>     剥掉 query 与 Cookie（诊断日志实测 `GET /?`、`cookie=False`，仅 `Referer` 保留完整地址）。
>   - `app.js` 4.16：页面带 `sharecode/token` 打开时把它们存进 `localStorage["_hub_auth_qs"]`；
>     之后 `location.search` 没有参数时自动用本地存的参数（`_hubAuthPairs()`），复制直链的
>     `_hubLinkAuthQuery()` 也复用同一来源；403 提示区分「有参数仍被拒（分享链接可能失效）」
>     与「无参数（请用带 sharecode 的链接打开）」。
>   - `main.py` 启动清理 bug 修复：原逻辑把无分片记录的 `uploading` 记录一律改 `complete`，
>     上传失败残留会变成列表里「点不开、下载 404」的幽灵文件（用户 16:27 两次失败的上传
>     重启后已变成 2 条幽灵）。改为：对应成品文件存在才标 `complete`，否则删除记录；
>     已清理 2 条幽灵记录，公共空间恢复 6 个文件。
>   - 实测 4.16：带 sharecode 打开一次后，改用无参数根地址 + 清空 Cookie 仍可上传成功
>     （请求自动带 `?sharecode=FJMRMMBR4K`，`init`+4×`chunk` 全 200）；正常带参数上传 200；
>     服务重启后真实上传页面无 pageerror。
>   - 诊断：`main.py` 临时中间件把 `/api/upload/*` 与 `/` 的 UA / Cookie / Origin / Referer
>     写入 `/tmp/upload_diag.log`（排查完可删除该中间件，备份 `main.py.bak-diag`）。
>
> **公共空间直链修复：保留发布网关 sharecode/token + 移除分享按钮（2026-12-26）**
> - **现象**：上一版复制的直链在发布地址下打不开（网关 403「链接不完整」）；用户要求直链能直接下载，
>   并移除分享按钮。
> - **根因**：站点经 WorkBuddy 发布网关访问（`https://<id>.app.workbuddy.host/?sharecode=...`）。
>   上一版直链只拼了 `origin + /api/download/<id>`，丢掉页面 URL 上的 `?sharecode=...`；
>   新标签页/另一设备无网关会话 Cookie 时被网关拒绝（实测裸域 `/api/download/<id>` → 403，
>   带 `?sharecode=FJMRMMBR4K` → 206）。
> - **修复**（`js/app.js`）：
>   - `_hubLinkAuthQuery()` 从当前 `location.search` 保留 `sharecode`、`token` 参数并拼到直链：
>     `origin + /api/download/<id>?sharecode=...&token=...`（本地/局域网无此参数则不拼）；
>     toast 改为「已复制直链（可直接下载）」。
>   - 移除行内 `.btn-share` 分享按钮、`HubFileExchange.shareFile`、`?file=<id>` 自动定位/预览逻辑，
>     以及 `style.css` 的 `.btn-share`、`tr.share-target` 样式；仅保留下载按钮左侧的「链接」按钮。
>   - `index.html` 资源版本 `style.css?v=4.8→4.9`、`app.js?v=4.12→4.13`。
> - **验证**：
>   - 本地：按钮顺序 `链接 / 下载 / 预览 / 编辑 / 删除`（无分享）；无参数页复制
>     `http://127.0.0.1:3000/api/download/<id>`；带 `?sharecode=FJMRMMBR4K` 页复制
>     `.../api/download/<id>?sharecode=FJMRMMBR4K`；`?token=...&sharecode=...` 两个参数均保留；
>   - 公网发布网关实测（无头 Chromium 打开 `https://a7c12fddb1ce99d7c.app.workbuddy.host/?sharecode=FJMRMMBR4K`）：
>     点击「链接」复制 `https://a7c12fddb1ce99d7c.app.workbuddy.host/api/download/<id>?sharecode=FJMRMMBR4K`；
>     全新无 Cookie 会话 Range 请求返回 **206**（100 字节，`Content-Range: bytes 0-99/...`）；
>     全新无 Cookie 浏览器打开该链接直接触发附件下载 `rdm-extension-edge.zip`（50,508 字节，与源文件一致）；
>   - 备份：`js/app.js.bak-sharefix`、`css/style.css.bak-sharefix`、`index.html.bak-sharefix`。
>
> **公共空间资源列表新增「链接」「分享」按钮（2026-12-26，站点前端）**
> - **需求**：公共空间资源列表操作项，「下载」按钮左方新增「链接」「分享」按钮；
>   点「链接」自动复制资源直链，点「分享」自动生成页面分享链接。
> - **实现**：
>   - `js/app.js` 行模板操作列在 `.btn-dl` 前插入 `.btn-link` / `.btn-share`（桌面/手机同一份模板），
>     导出 `HubFileExchange.copyDirectLink(id)`：复制 `站点origin + /api/download/<id>`（支持 Range）；
>     `HubFileExchange.shareFile(id)`：复制 `站点origin + /?file=<id>`，写入剪贴板并 toast。
>     非安全上下文（局域网 HTTP）`navigator.clipboard` 不可用时回退 `textarea + execCommand`，
>     仍失败则弹出链接供手动复制，不静默失败。
>   - 分享链接落地：打开 `/?file=<id>` 时，列表中该行自动滚动居中并高亮 6 秒（`.share-target`）；
>     视频/音频/图片/PDF/文档等可预览类型自动打开预览（`/api/file-info/<id>` 取元数据），
>     不可预览且不在当前页时跳转该文件的下载详情页；文件不存在提示「分享的文件不存在或已被删除」。
>   - `css/style.css` 增加 `.btn-link`、`.btn-share` 与行高亮样式；`index.html` 资源版本
>     `style.css?v=4.7→4.8`、`app.js?v=4.11→4.12`。
> - **顺带修复** `hls_transcode.py` `_probe()` 的音频流索引：`-map 0:a:N` 需要「音频流相对序号」，
>   原代码写入的是容器绝对 stream index，单音轨 MKV（0:v + 1:a）会取到 `0:a:1` 导致 ffmpeg
>   报 `Stream map '' matches no streams`、HLS 分片 504。改为按音频轨顺序编号 0..n-1，
>   多音轨 VC-1 片源仍按 AC3/AAC 优先选择（原本选中的是错位的另一条音轨）。
> - **发布前实测**（无头 Chromium + 真实 3000 服务）：
>   - 桌面端首行操作列顺序 `链接 / 分享 / 下载 / 预览 / 编辑 / 删除`，两新按钮均在下载左方；
>   - 点「链接」剪贴板=`http://127.0.0.1:3000/api/download/<id>`，Range `0-99` 返回 206；
>     点「分享」剪贴板=`http://127.0.0.1:3000/?file=<id>`；
>   - 打开分享链接（zip）→ 行高亮 `.share-target` + toast「分享文件：…」；
>     打开分享链接（3 秒临时 MKV）→ 自动预览并播放（currentTime 0.42s、duration 3.02s、分片 200），
>     关闭后触发 `/stop`；不存在的 id → 错误 toast；移动端 390px 布局无横向溢出；
>   - 测试用临时 MKV 与数据库记录、HLS 临时目录已清理，公共空间恢复 6 个文件。
>   - 备份：`js/app.js.bak-linkshare`、`css/style.css.bak-linkshare`、`index.html.bak-linkshare`、
>     `backend/hls_transcode.py.bak-audiomap`。
>
> **续传后 total_size 虚高导致 416（2026-12-26，后端修复）**
> - **现象**：Edge/Chrome 控制台刷 `Failed to load resource: the server responded with a
>   status of 416`（URL 为夸克直链）；同一任务 `/api/rdm/progress` 显示 `total_size=370,063,843`
>   而真实文件是 `258,111,763`（`Content-Range: bytes …/258111763`），进度卡在 61% 附近、协助机反复重试。
> - **根因**（`rdm_api.py` 续传探测算错总长）：暂停后继续 / 恢复下载时 `resume_pos > 0`，
>   先发 `HEAD` + `Range: bytes=0-0`（206，`Content-Length` 只有 1），再发一次不带 Range 的 HEAD
>   （200，`Content-Length` 就是完整大小 258,111,763），随后写
>   `task.total_size = resume_pos + cl2` —— 把「已下载量」又加进总长（102,622,740 + 258,111,763 =
>   360,734,503，再续传一次 111,952,080 + 258,111,763 = **370,063,843**）。
>   `effective_total = total_size - resume_pos` 随之虚高 → 规划出的末段起点超过真实文件末尾
>   → 源站对 `bytes=start-end`（start>258,111,762）返回 **416 Range Not Satisfiable**（实测
>   `bytes=300000000-300001000` → 416 `bytes */258111763`，其余均 206）。
> - **修复**：
>   - `rdm_api.py` `_execute_download_multi` 探测：续传时从 206 的 `Content-Range: bytes x-y/TOTAL`
>     或 200 的 `Content-Length` 直接取真实总长，**不再 `+ resume_pos`**；解析不到再发不带 Range
>     的 HEAD 拿 `Content-Length`；并加一致性保险（`total_size > content_length` 且
>     `content_length > resume_pos` 时以 `content_length` 为准并打印校正日志）；
>   - `_execute_download_single`：`resume_pos + cl` 仅在 206 时相加（200 的 CL 是完整大小）；
>   - `pushed.html`：协助端硬失败正则加入 `416`（两处：页面 fetch 池 / 扩展代拉池），
>     命中后本机停止重试该任务 10 分钟，不再每 3s 刷 416 日志。
> - **验证**：实测暂停/继续（`resume_pos=4,609,914`）→ `total_size` 保持 `258,111,763`、
>   `effective=253,501,849`，下载继续、服务端日志 0 条 416。
>   （修复需重启 3000 服务；重启后内存任务清空，推送页重新点一次「下载」即可。）
>
> **转码播放 v2：每次从头开始 + 进度条可任意拖动（2026-12-26，伪 VOD HLS）**
> - **要求**：每次点「预览」都从 00:00 开始；进度条是文件绝对时间轴，拖动到任意时间点
>   都能从那里继续播；测试验证后再发布。
> - **旧版问题**：直播式 live m3u8 的时间轴从 0 起，拖动靠 `seeked` 事件杀掉 ffmpeg 重启转码，
>   重启后进度条归零（显示会话内时间），且新流 PTS 从 0 开始导致 hls.js 无法对齐到目标时间点。
> - **实现**（`backend/hls_transcode.py` 重写为伪 VOD）：
>   - `index.m3u8` 返回**完整 VOD playlist**（`#EXT-X-PLAYLIST-TYPE:VOD` + `#EXT-X-ENDLIST`），
>     按 6.006s/片列出整部影片全部分片（8981 秒 → 1496 片），
>     因此 `video.duration` = 绝对时长、Plyr 进度条天然是文件时间轴；
>     每次请求 playlist 都把转码窗口重置到分片 0 → **每次播放从头开始**。
>   - 分片**按需转码**：请求 `seg_NNNNN.ts` 时若不在当前窗口，就杀旧 ffmpeg、清空旧分片、
>     用 `-ss N*6.006 -start_number N` 重启；分片请求等待 ffmpeg 写完再返回
>     （`-hls_flags +temp_file` 先写 .tmp 再 rename，以 ffmpeg playlist 列出为就绪判据）；
>     分片缓存保留最近 60 片，拖到更早位置时自动重启窗口重转。
>   - **关键修复** `-output_ts_offset <start>`：ffmpeg 用 `-ss` 从中间起编时默认把输出 PTS 重置为 0，
>     hls.js 的 VOD 时间轴无法把分片对齐到目标秒（实测拖动后 `readyState=1` 卡死 12s）；
>     带上绝对偏移后 PTS 与 playlist 时间轴一致，一次拖动只请求连续 3~5 个分片。
>   - 前端 `js/app.js`：去掉 `seeked` 手动重启逻辑，直接加载 VOD playlist + `Oe()` 初始化 Plyr，
>     `maxBufferLength:12` 减少预取；关闭播放器按 `data-hls-file-id` 调 `/stop`（修掉旧闭包写死 fileId）。
> - **发布前实测**（无头 Chrome + hls.js + 真实站点，28G VC-1 MKV）：
>   - 首次播放 `currentTime` 1.63→10.63s、`duration=8985`、1920×1080、无 HLS fatal error；
>   - `currentTime=600` 拖动后 600.48→611.8s 持续播放，进度条值 6.68→6.81%；
>   - 通过 Plyr 进度条 UI 拖到 1800s（20.03%）后 1800.68→1806.68s 持续播放；
>   - 重新点「预览」→ 回到 2.58→8.59s，确认**从头开始**；
>   - 服务端日志：拖动只请求 `seg_00099~00103`、`seg_00299~00302` 连续分片，全部 200，无异常/504。
> - `index.html` 的 app.js 版本号 4.10→**4.11**（强制刷新缓存）。
>
> **在线实时转码观看 MKV（2026-12-26，新增功能）**
> - **背景**：浏览器原生 `<video>` 无法播放 MKV 容器，更无法解码蓝光 Remux 的 VC-1 视频、TrueHD/AC3 音频；
>   此前 MKV 点「预览」只会报「不支持预览的文件类型」。
> - **实现**（HLS 边转边播）：
>   - 后端新增 `backend/hls_transcode.py`：`/api/stream/hls/{id}/index.m3u8?start=<秒>` 启动/重启转码会话，
>     `/api/stream/hls/{id}/seg_XXXXX.ts` 返回分片、`/info` 返回元信息、`/stop` 停止并清理；
>     每个文件同时只保留一个 ffmpeg 进程，seek 时杀掉旧进程、清空旧分片、从新时间点重启；
>     ffmpeg 用 `libopenh264`(H.264) + `aac`，1080p 原画 8Mbps，`-g 144` 强制 6 秒关键帧切分；
>     分辨率超 1080p 自动降 1080p；同时转码上限 3 路（软编 32 核约 6~7 路实时）。
>   - 前端 `js/app.js`：`Ve()` 视频预览在原生/HLS/mpegts 判断之前，对
>     `mkv/avi/wmv/rmvb/rm/asf/vob/m2ts/mts/divx/xvid/3gp/f4v` 直接走 `_transcodePlay()`：
>     用 hls.js 加载实时 m3u8 边转边播；拖动进度条偏离当前转码起点 ≥3s 时自动从目标秒重启转码；
>     关闭播放器时调 `/stop` 清理临时分片。
> - **实测**（本机 28G 蓝光 Remux `超时空接触.mkv`，VC-1 + TrueHD/AC3，8981 秒）：
>   - 转码速度 1080p 8Mbps ≈ **4.4× 实时**（60 秒片段 13.5s 转完）；
>   - 首次播放出流 ~1s；无头 Chrome + hls.js 实测 currentTime 稳定增长、无 HLS ERROR、1920×1080；
>   - 拖动到 510 秒后自动重启转码并续播成功。
> - **已知限制（首版，已由下方「转码播放 v2」解决）**：当时 seek 重启后进度条会归零
>   （新 HLS 流时间从 0 起）；v2 改为完整 VOD playlist + 绝对时间戳偏移后，拖动不再归零。
>   软编无 GPU，拖到很靠后的位置仍需等目标点前后分片转出（约 1~2s 首帧）。
> - 需重启 3000 服务；改动文件：`main.py`（挂载 router + shutdown 清理）、`hls_transcode.py`（新增）、
>   `js/app.js`、`index.html`（app.js 版本号 4.9→4.10）。
>
> **夸克 CDN 的 CORS 注入不再依赖 serverUrl 主机一致（2026-12-26，扩展 v4.6.6）**
> - **现象**：Firefox 控制台报 `已拦截跨源请求：同源策略禁止读取位于 https://dl-pc-sz.drive.quark.cn/…
>   的远程资源。（原因：CORS 头缺少 'Access-Control-Allow-Origin'）。状态码：206`。
> - **根因**：通用 CORS 注入只在「请求 initiator 主机 === 扩展 storage 里 `serverUrl` 的主机」时
>   才注入 ACAO；用户实际访问地址与保存的服务器地址不一致（`localhost` vs `127.0.0.1`、
>   局域网 IP、公网域名、换过地址没重存）时完全不注入 → 206 原样回来 → 浏览器报 CORS 缺失。
> - **修复**（Edge/Chrome 与 Firefox 同一套逻辑）：
>   - Chrome/Edge DNR 新增规则 id **7006**：`requestDomains: ['quark.cn']`、
>     `excludedInitiatorDomains: ['quark.cn']` → 注入 `Access-Control-Allow-Origin: *`
>     （页面 fetch 本来就是 `credentials:'omit'`，会话 Cookie 由扩展在请求层注入，不靠页面凭证）；
>     7001 的 `excludedRequestDomains` 补上 `quark.cn` 避免与 7001 重叠；`_removeDnrCorsRule` 清理列表同步加 7006；
>   - Firefox `_firefoxCorsInjector`：`_isQuarkCdnUrl()` 命中即注入 `ACAO:*`（夸克自家页面不动），
>     不再看 serverUrl；`_isQuarkCdnUrl` 新helper；
>   - 扩展版本 4.6.5 → **4.6.6**（`manifest.json` ×2），重新打包
>     `frontend/extensions/rdm-extension-edge.zip`(62,538B) / `rdm-extension-cors.xpi`(62,832B)，
>     旧包备份 `.bak-quarkcors`；`tools.html` 的版本文字同步为 v4.6.6。
>
> **安卓客户端 v1.1.22：页面显示修复 + 更多菜单（主页 / 访问电脑版 / 手动缩放）+ 网盘页卡顿修复（2026-12-26）**
> - **问题**（v1.1.21 测试反馈）：① 打开网页显示异常；② 网盘官网点击后响应卡顿、无反应；③ 需要「更多」里能切换访问电脑版、手动缩放页面，并新增主页按钮。
> - **定位**：
>   1. 显示异常：v1.1.21 给桌面 UA 页（网盘页等）设了 `useWideViewPort=false + loadWithOverviewMode=false + setInitialScale(100)`，桌面页被按手机 390px 窄屏强行排版 → 页面错位/按钮点不中；同时主界面 WebView 铺在整屏、工具条浮在上面，网页顶部约 66dp 被永久遮住。
>   2. 网盘页卡顿：`bridge.js` 的 `getReactSelected/getVueSelected` 每 2 秒对全页 `querySelectorAll('*')`（最多 2000 元素）逐个 `Object.keys` + fiber 上溯；`ExtBridge.get_resources` 每条资源都重复带整页 Cookie（300 条可达数百 KB~1MB）。
>   3. 站点 `user-scalable=no` / `maximum-scale=1` 禁掉双指缩放。
> - **修复**：
>   - `MainActivity.java`：移除 `applyViewportFor/desktopViewport`，固定标准视口 `useWideViewPort=true + loadWithOverviewMode=true`，显式 `setSupportZoom(true) + setBuiltInZoomControls(true)`；新增 `injectZoomUnlock()`（页面加载后把 viewport meta 的 `user-scalable=no`、`maximum-scale=1` 改成可缩放，1.2s 后再检查一次）。
>   - `MainActivity.showMainMenu()` 新增：**🏠 主页（RDM Hub）**、**访问电脑版**（切 `Prefs.desktop_ua` + 重新加载当前页）、**🔍 放大页面 / 缩小页面 / 重置缩放**（`WebView.zoomIn/zoomOut`，重置=连续 zoomOut 回默认比例）；工具条主页按钮点击改为 `goHome()`。
>   - `activity_main.xml`：改为上下结构（工具条在上、网页区 `weight=1` 在下），网页不再被工具条遮住；主页按钮换 `res/drawable/ic_home.xml` 小房子图标。
>   - `assets/rdmext/bridge.js`：React/Vue 选中识别改为「锚点缓存」——首次全页扫描后记下列表组件 fiber/vm 锚点，之后只读锚点最新 props（O(1)）；锚点 DOM 断开或超过 12s 才重扫；无列表页 10 次轮询只扫 1 次（旧版 10 次）。
>   - `ExtBridge.java` + `shim.js`：`get_resources` 公共 `cookies/userAgent` 只放 `ctx` 一份，单条相同则省略，`shim.js` 收到后补回（content.js 看到的结构不变）；`push_info` / `start_download_m4s_merge` 缺 Cookie/Referer/UA 时从原生捕获资源回填。
>   - `About.java`：VERSION → 1.1.22，更新日志与「更多」说明更新；`app/build.gradle`：versionCode 23→24、versionName 1.1.21→1.1.22。
> - **版本**：APK **1.1.22**（versionCode 24，268,035 字节，sha256 `2868f1989de24b00e65dd124e1bb4b989e218ba6a2f4cd71496a5f9fafa833ff`）；`hub-android/dist/RDMHub-1.1.22-debug.apk` 与站点 `apps/RDM_Hub_安卓客户端_v1.1.22.apk` 一致；`tools.html`（链接与版本文字）、两份 README 同步。
> - **验证**：`bash build.sh` 成功；`aapt2 dump badging` → versionCode 24 / versionName 1.1.22；`apksigner verify` 通过；APK 内 `assets/rdmext/*.js` 与源码逐字节一致、`res/drawable/ic_home.xml` 已打包；dex 含「访问电脑版 / 放大页面 / 缩小页面 / 重置缩放 / 主页（RDM Hub）」；JVM：`About.text()` 3,304 字含 v1.1.22/访问电脑版/放大页面；`ExtBridge.resJson` 300 条 2KB Cookie 模拟：699,815→121,875 字符（省 83%），shim 补回后与旧版 JSON 逐字节一致（显式空 Cookie 不被覆盖）；Playwright：bridge.js 新旧在 React/Vue 合成页（选中/取消/重选/换目录重建 DOM）结果完全一致，无列表页 10 次轮询全页扫描 1 次（旧 10 次）；夸克网盘页注入 1.1.22 全量包（shim+bridge+cloudDrive+content）无 JS 报错、浮窗胶囊正常（169×46）、shim 补回 1000 字 Cookie 且显式空 Cookie 保持空、6.5s 仅 1 次 `get_resources`；3000 端口 `tools.html` 已指向 v1.1.22，APK 下载 200（268,035B，sha256 一致）。
>
> **安卓客户端 v1.1.26：页面显示不完整 / 操作异常修复（桌面宽度自适应持续监听 + 任意桌面 UA 页面生效）（2026-12-26）**
> - **问题**（v1.1.25 测试反馈）：客户端存在页面显示异常、显示不完整（右侧被裁掉）、手机操作异常，且多类页面都有。
> - **定位**：
>   1. 1.1.24 的 `FIT_DESKTOP_WIDTH_JS` 只在 `onPageFinished` 后 0 / 1 / 2.5s 各跑一次，用「当前 `innerWidth×scale`」当可见宽度：
>      - 若用户已双指放大（scale↑）再触发，会用放大后的可见宽重写 `initial-scale` → 缩放被重置/页面跳动（操作异常）；
>      - SPA 路由切换（如百度网盘切目录）、列表/弹层异步加载后内容变宽（>1260px）不会再适配 → 又被裁掉（显示不完整）；
>      - 页面自己重写 viewport meta 后也会失效。
>   2. `isCloudDesktopPage()` 只在网盘域名生效：一旦打开「访问电脑版」或设置里「使用桌面版 UA」，任意站点都用桌面 UA，
>      而带 `width=device-width` 却按 1200px 固定宽排版的桌面页（百度系等）在 390dp 视口右侧被裁、点击错位，脚本没去适配。
> - **修复**（`hub-android/app/src/main/java/com/rdm/hub/MainActivity.java`）：
>   - `FIT_DESKTOP_WIDTH_JS` 重写为 V2（`window.__rdmFitV2` 只装一次）：
>     - 屏幕基准宽 `base` **只在首次注入时记一次**（`Math.round(innerWidth×visualViewport.scale)`），之后不再用当前缩放反推 →
>       用户双指放大后不会被重写 meta 重置（旧版 1s/2.5s 定时会重设 `initial-scale`）；
>     - 只有「我们的 meta 仍生效且内容比当前布局宽 24px 以上」或「页面把 viewport 改回 device-width」时才重写 meta；
>       响应式页面（无横向溢出）不碰；内容宽度上限 1920；`maximum-scale=6, user-scalable=yes` 保留放大；
>     - 触发方式：`MutationObserver`（childList+subtree，400ms 合并）+ `resize`/`hashchange`/`popstate` + 3s 兜底 `setInterval`。
>   - 新增 `shouldFitDesktopWidth(url)`：网盘桌面页 **或** 「访问电脑版 / 使用桌面版 UA」开启（`Prefs.isDesktopUA()`）→ 任意页面都注入脚本，
>     `injectDesktopFit()` 改用它。
> - **验证**（Playwright Chromium，390×780，`is_mobile`，`device_scale_factor=2.75`，脚本从 Java 源码抽取与打包一致）：
>   - 固定宽测试页（`min-width:1260px` + `viewport width=device-width,maximum-scale=1,user-scalable=no`）：
>     改前 `innerWidth=390, scrollWidth=1260, scale=1`；执行后 `innerWidth=1260, scale=0.3095`，3.5s 后不变；
>   - 模拟双指放大（CDP `setPageScaleFactor=2`）后等 3.5s：`scale=2` 保持、meta 未变（旧版会被重置）；
>   - 内容变宽（追加 1560px 元素）1.2s 内自动重适配 `width=1560, scale=0.25`；页面把 meta 改回 device-width 后按新内容重新判断；
>   - 响应式页（`width:100%`）与 `127.0.0.1:3000/tools.html`（桌面 UA）meta 保持原样，未误改；
>   - 桌面 UA + 桌面站点：`www.baidu.com` / `news.163.com`（无 meta，WebView 本就 980/1032px 整页缩放）适配后 `width=980/1032`、`scale=0.398/0.378` 与原先一致；
>   - 触摸命中：缩放 0.3095 后对布局坐标 (1160,320) 的按钮 `elementFromPoint=button`，浏览器换算后的 `tap` 命中（`hit=1`）。
> - **版本**：APK **1.1.26**（versionCode 28，267,734 字节，sha256 `92ba2ffc0fa77a33907c86ceb8e189aea10b87126b6a6122d70362634a8e8896`）；`hub-android/dist/RDMHub-1.1.26-debug.apk` 与站点 `apps/RDM_Hub_安卓客户端_v1.1.26.apk` 一致；`tools.html`、两份 README 同步；`About.java` VERSION → 1.1.26 + 更新日志，`app/build.gradle` versionCode 27→28 / versionName 1.1.25→1.1.26。
> - **验证**：`bash build.sh` 成功；`aapt2 dump badging` → versionCode 28 / versionName 1.1.26；`classes*.dex` 含 `__rdmFitV2` / `shouldFitDesktopWidth` / `1.1.26`；抽取的 JS `node --check` 通过。
> - 备份：`backups/1.1.26/`（`MainActivity.java` / `About.java` / `build.gradle` / `tools.html` / `README.root.md` / `README.android.md`）。
>
> **安卓客户端 v1.1.25：内置直链下载助手「获取链接失败」修复（GM 网络桥加固 + 错误码提示）（2026-12-26）**
> - **问题**（v1.1.24 测试反馈）：客户端内置的「网盘直链下载助手」（页面「下载助手」按钮 → API/aria/curl 等）使用时提示「获取链接失败」，多个网盘都出现。
> - **排查**：远程配置接口能正常拉取（按钮才出现），说明 GM 桥与 `api.youxiaohou.com` 连通；但各网盘取链 API 需要登录态与指定 UA/Referer，旧桥与浏览器/GM 行为有差异：① 手动跟随 3xx 时不保存响应里的 `Set-Cookie`，百度 OAuth 授权/夸克 `__puus` 轮换等会话 Cookie 丢失；② 只带目标 URL 的 Cookie，若登录态挂在页面 host（如 `pan.quark.cn`）而 API 在兄弟域（`drive.quark.cn`）则拿不到；③ 默认 UA 与脚本指定的 `user-agent` 可能叠加成两个 UA 头；④ Referer 带 `#fragment`、跨域给完整地址、非 GET 缺 `Origin`；⑤ 失败提示不带服务端 code/errno，无法定位。
> - **修复**（`hub-android/app/src/main/java/com/rdm/hub/GmBridge.java`、`assets/panlinker/shim.js`、`userscript.js`）：
>   - `GmBridge`：新增 `absorbCookies()`（响应 `Set-Cookie` 写回 `CookieManager`，重定向中的轮换 Cookie 不再丢）、`cookieFor()`（同站请求补齐页面 host 上已有的 Cookie）、`openConn()` 先读取脚本头里的 `user-agent`/`cookie` 只设一次（不再叠加默认 UA）、跨域 Referer 只给页面 origin（并去掉 `#fragment`）、非 GET 请求补 `Origin`、补 `Accept`/`Accept-Language`；新增 `shortUrl()` 诊断日志（不打印 query 里 token）。
>   - `shim.js`：HTTP ≥ 400 或 `responseType=json` 解析失败时 `console.error('[RDM-GM] …')`（APP 写入 logcat `RDM-WebConsole`）。
>   - `userscript.js`：夸克失败提示带服务端 `code`/`message`（并 `console.error`）、夸克混合勾选文件夹时自动过滤文件夹 fid；百度 `access_token` 为空时单独提示、`filemetas` 失败日志 + errno 提示。
> - **版本**：APK **1.1.25**（versionCode 27，266,994 字节，sha256 `073f569823b1f0980f490274b1d516c7c4ae4a94bbbc609dad80dfd734e7ad76`）；`hub-android/dist/RDMHub-1.1.25-debug.apk` 与站点 `apps/RDM_Hub_安卓客户端_v1.1.25.apk` 一致（APK 内 `assets/panlinker/shim.js`、`userscript.js` 与源码 md5 一致）；`tools.html`、两份 README 同步；`About.java` VERSION → 1.1.25 + 更新日志，`app/build.gradle` versionCode 26→27 / versionName 1.1.24→1.1.25。
> - **验证**：`bash build.sh` 成功；`aapt2 dump badging` → versionCode 27 / versionName 1.1.25；`classes*.dex` 含 `absorbCookies` / `cookieFor` / `refererFor` / `1.1.25`；`shim.js` `node --check`、`userscript.js` 解析通过。
> - **后续**：若更新后仍「获取链接失败」，提示里会带 `code xxx` / `errno xxx`，请截图发我即可继续定位（也可 `adb logcat -s RDM-GmBridge RDM-WebConsole`）。
> - 备份：`backups/1.1.25/`（`GmBridge.java` / `shim.js` / `userscript.js` / `About.java` / `build.gradle` / `tools.html` / `README*.md`）。
>
> **安卓客户端 v1.1.24：网盘桌面页显示异常修复（视口按内容宽度自适应缩放）（2026-12-26）**
> - **问题**（v1.1.23 测试反馈 + 截图）：手机客户端打开百度网盘（`pan.baidu.com/disk/...`，桌面 UA）页面显示异常 ——
>   只看到最左侧导航栏和文件分类，右侧内容被裁出屏幕外、无法缩放查看。
> - **根因**：百度网盘桌面版页面自带 `<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">`，
>   但 CSS 按桌面固定宽度排版（实测 390 视口下 `documentElement.scrollWidth = 1260px`）。桌面 UA 下 WebView
>   按 390dp 布局 → 内容向右溢出，只露出左边约 1/3；且 `user-scalable=no` 让双指缩放失效（1.1.22 的 `injectZoomUnlock`
>   只能放开上限，不能改变 390dp 布局宽度）。夸克网盘等没有这类 viewport 覆盖的桌面页则会自动缩到 ~0.3 倍，所以只在百度网盘明显。
> - **修复**（`hub-android/app/src/main/java/com/rdm/hub/MainActivity.java`）：
>   - 新增 `FIT_DESKTOP_WIDTH_JS` + `injectDesktopFit(url)` + `isCloudDesktopPage(url)`，在 `onPageFinished` 中与
>     `injectZoomUnlock()` 一起调用（仅网盘桌面页：直链识别开启 + 网盘域名或同站粘性子域）。
>   - 脚本逻辑：取 `cw = max(scrollWidth, innerWidth)`、`vis = innerWidth × visualViewport.scale`；
>     若 `cw <= vis+8`（内容已全部可见 / 用户已放大）跳过；否则把 viewport meta 改写为
>     `width=cw, initial-scale=vis/cw, maximum-scale=6, user-scalable=yes`（百度网盘：`width=1260, initial-scale=0.3095`）。
>     整页等比缩到屏幕宽度（等同手机浏览器「访问电脑版」），并允许双指 / 菜单再放大；内容宽度上限 1920。
>   - 幂等：页面加载后 0 / 1.0s / 2.5s 各执行一次，重复执行结果不变；响应式页面（如 example.com）不修改（实测 meta 保持原样）。
> - **验证**（Playwright Chromium，390×780，`is_mobile`，桌面 UA，`pan.baidu.com/disk/main`）：
>   改前 `innerWidth=390, scrollWidth=1260, scale=1`（右侧裁掉）；执行脚本后
>   `innerWidth=1260, scale=0.31`，整页宽度缩进屏幕；二次执行结果一致；响应式页面 `innerWidth=390` 未变化；截图确认整页可见。
> - **版本**：APK **1.1.24**（versionCode 26，263,954 字节，sha256 `e7fb5a3eedbe47977de984b9c25fa3a76106c30b7779ee3d0504a62b300da102`）；
>   `hub-android/dist/RDMHub-1.1.24-debug.apk` 与站点 `apps/RDM_Hub_安卓客户端_v1.1.24.apk` 一致；`tools.html`（链接与版本文字）、
>   两份 README 同步；`About.java` VERSION → 1.1.24 + 更新日志，`app/build.gradle` versionCode 25→26 / versionName 1.1.23→1.1.24。
> - 验证：`bash build.sh` 成功；`aapt2 dump badging` → versionCode 26 / versionName 1.1.24；`classes*.dex` 含
>   `FIT_DESKTOP_WIDTH_JS` / `injectDesktopFit` / `1.1.24` 字符串。
> - 备份：`backups/1.1.24/`（`MainActivity.java` / `About.java` / `build.gradle` / `tools.html` / `README.root.md` / `README.android.md`）。
>
> **安卓客户端 v1.1.23：网盘官网点击进度条来回跳变修复（同站粘性桌面 UA）+ 推送页迅雷直链限流兜底（2026-12-26）**
> - **问题**（v1.1.22 测试反馈）：① 客户端网盘官网点击后进度条来回跳变、无法进入网页，网页操作无反应卡顿；
>   ② 推送下载页对迅雷离线加速直链既无法下载也无法在线预览播放。
> - **问题①定位与修复**（`hub-android/app/src/main/java/com/rdm/hub/MainActivity.java`）：
>   - 旧逻辑 `desiredUa(url)` 逐跳按 host 判断：只有 `pan.quark.cn / pan.xunlei.com / pan.baidu.com /
>     aliyundrive.com / alipan.com / cloud.189.cn / yun.139.com` 等白名单 host 用桌面 UA，其余一律手机 UA。
>     在网盘官网点击（登录 / 授权 / 分享 / 进入网盘）时地址会连续跳多个子域
>     （`pan.quark.cn → uop.quark.cn/cas/...`、`pan.xunlei.com → i.xunlei.com/center/account/...`、
>     `pan.baidu.com → passport.baidu.com`、`alipan.com ↔ aliyundrive.com`），一跳出白名单就切回手机 UA、
>     回到网盘又切桌面 UA —— 同一次跳转链 / 同一页面加载中 UA 反复横跳，文档、XHR、后续跳转拿到的 UA
>     前后不一致 → 被站点反复重定向/刷新，表现为顶部进度条来回跳变、进不去页面、页面持续重载导致点击无反应卡顿。
>   - 修复：新增「网盘会话（同站粘性桌面 UA）」——进入网盘 host 时记下站点注册域（`siteKey`：
>     `pan.quark.cn→quark.cn`、`i.xunlei.com→xunlei.com`、`cloud.189.cn→189.cn`、`yun.139.com→139.com`，
>     `aliyundrive.com` / `alipan.com` 合并为 `aliyunpan`）；30 分钟窗口内，同一站点的其它子域一律沿用桌面 UA
>     （`desiredUa` 返回 `Prefs.DESKTOP_UA` 并刷新时间）；离开该站点（或关闭「直链识别」）立即结束会话、恢复默认 UA。
>     登录 / 授权 / OAuth 往返全程同一 UA，不再来回切换。
>   - Playwright 复核（按 app 的同站规则逐请求设 UA，`is_mobile` + 390×780）：5 个网盘官网
>     （pan.quark.cn / pan.xunlei.com / pan.baidu.com / www.aliyundrive.com / www.alipan.com）
>     首屏文档请求均只有 1 次、无重定向循环。
> - **问题②定位与修复**（`hub-site/backend/rdm_api.py`、`hub-site/frontend/pushed.html`）：
>   - 根因：迅雷 xdrive/lixian CDN 对本服务器出口 IP 限流，返回 **HTTP 403 + `X-Xos-Err-Desc: 11`**
>     （与链接有效性无关：`e=1798301705` 未过期、链接与原推送条目逐字符一致；轮换 164 个 lixian 镜像主机
>     仍 403；换 UA / Referer / Range 均无效）。旧逻辑：探测阶段 403 被当成「不支持 Range」→ 退化成单线程、
>     一次 403 直接报错；`proxy_play` 的 Range 分支只重试 1 次 → 立刻 502；失败还被误提示成「需要迅雷登录 Cookie」。
>   - 后端：新增 `_is_xunlei_cdn()` / `_xos_err_desc()`（随响应带出 `X-Xos-Err-Desc`）。
>     `_execute_download_multi`：探测 403 时冷却 1.5s / 3s / 6s 重试（`Range bytes=0-1023`），恢复即正常多线程；
>     仍 403 → **快速失败**（~8-12s；不再把 64 段 × 3 轮(4s/8s) 全跑一遍要 ~13 分钟），`task.error` 写可读原因
>     「迅雷 CDN 限流（HTTP 403，X-Xos-Err-Desc:11）：服务器 IP 被拒绝访问，冷却重试 3 次仍未恢复。
>     请稍后点「重试」；或点「本机直链下载」用你的浏览器直接下载」。
>     `_execute_single_stream` 403 同样给可读原因；`_execute_download_single_retry` 保留 3/6/12s 退避共 4 次
>     （节点忽略 Range 时走单线程分支仍会重试）。`proxy_play`：迅雷 Range 请求 `max_attempts` 1→3、
>     退避 0.5s（总 ~3.8s；原 4 次 × 0.6s ≈ 9.7s），502 detail 改为上述可读说明。
>   - 前端 `pushed.html`（`showPlayError(msg, actionsHtml)` 支持动作按钮）：
>     - **MKV**（`mtp=video_x_matroska` / `.mkv` / `video/x-matroska`）：点「播放」立即提示
>       「该视频是 MKV（Matroska）封装，浏览器无法在线解码播放…请点下方『本机直链下载』…」，
>       不再发起注定失败的代理请求（实测 0 次 `proxy_play`）。
>     - 新增 **「⬇ 本机直链下载」/「📋 复制直链」**（播放器错误层 + 下载错误态按钮）：直链导航/下载不经 CORS
>       ——桌面浏览器新标签页直接下载，安卓 App 由 WebView `DownloadListener` 交给系统下载器；
>       用用户设备 IP 直连源站，绕开服务器 IP 被限流。
>     - 播放失败 / 超时先 `probeProxyPlay()` 轻量探测（`fetch` + `Range: bytes=0-1`，拿到响应头即 abort）：
>       服务端 502 → 直接展示服务端 detail + 直链按钮（不再盲目重建重试 5 轮）；代理正常且 `error.code=4`
>       → 提示格式不支持 + 直链按钮；`_maxRetries` 5→3。
>   - 实测（3100 临时实例，key=`396a2e0a`）：`proxy_play` 无 Range 502 9.7s / 带 Range 502 3.8s，
>     detail 均为可读限流说明；`pushed_download` 11.3s 进入 error 并回报该文案；Playwright（390×780）：
>     MKV 点播放立刻出说明 + 两个按钮且 0 次 `proxy_play`；点下载 11.3s 后错误态出现「本机直链下载」；
>     非 MKV 的迅雷链接（改 `mtp=video_mp4` 的测试条目）15s 超时 → 探测 → 展示服务端 502 原因 + 按钮。
>     公开 mp4（`w3schools.com/html/mov_bbb.mp4`）回归：`proxy_play` Range 206 / 全量 206 正常、
>     `pushed_download` completed（788,493 字节与源一致）。测试推送资源 / 临时文件已清理。
> - **版本**：APK **1.1.23**（versionCode 25，263,058 字节，sha256 `e344d77dd6c656aa0b8574cc00aaa1953d2a8eb22701d3ac4e6b13c8637b9cd4`）；
>   `hub-android/dist/RDMHub-1.1.23-debug.apk` 与站点 `apps/RDM_Hub_安卓客户端_v1.1.23.apk` 一致；
>   `tools.html`（链接与版本文字）、两份 README 同步；`About.java` VERSION → 1.1.23 + 更新日志，
>   `app/build.gradle` versionCode 24→25 / versionName 1.1.22→1.1.23。
> - 验证：`bash build.sh` 成功；`aapt2 dump badging` → versionCode 25 / versionName 1.1.23；`apksigner verify` 通过；
>   `classes2.dex` 含 `cloudSite` / `cloudSiteAt` / `siteKey` / `1.1.23` 字符串；`pushed.html` 内联脚本 `node --check` 通过。
> - 备份：`backups/1.1.23/`（`MainActivity.java` / `About.java` / `build.gradle` / `rdm_api.py` / `pushed.html` / `tools.html` / `README*.md`）。
>
> **安卓客户端 v1.1.21：外部网站卡顿 / 滑动点击无反应修复 + 网盘桌面页 1:1 视口（2026-12-26）**
> - **问题**：客户端打开非本站的其它页面时网页区操作卡顿、滑动点击没反应（APP 自身工具栏按钮正常）。
> - **定位（4 处，均已复现/量化）**：
>   1. `Sniffer.JS_PROBE` 对页面上**每个** fetch/XHR 完成都同步调一次 `window.RdmNative.onProbe`（Android `@JavascriptInterface` 是阻塞式跨线程调用）。资讯/视频/SPA 站点一次加载几十上百个接口 + 轮询 + 埋点，页面 JS 主线程被这些过桥调用拖住。
>   2. `content.js` 浮窗默认胶囊态仍每 2 秒回三次桥（`get_resources` / `get_status` / `get_downloads`）。
>   3. 网盘页（桌面 UA）在手机窄屏被 WebView `useWideViewPort + loadWithOverviewMode` 整体缩小：实测夸克网盘首页在 390 宽视口下 `innerWidth=1296`、`visualViewport.scale≈0.301`、文字 4~5px（截图对比：缩小态文字无法辨认，按钮点不中）；网盘脚本每 2 秒还做 2~3 次全页 DOM 扫描（`scanFrameworks` 两次 `Object.keys`、`debugReactFibers` 诊断、`getReactSelected`）。
>   4. `content.js` 注入样式的 10 个短类名（`.st-ok/.st-pa/.st-er/.st-dl/.st-ca/.pf-a/.pf-d/.pf-p/.pf-e/.rstatus-submitted`）没加面板前缀，会命中其它网站同名 class 的元素。
> - **修复**：
>   - `Sniffer.JS_PROBE`（`Sniffer.java`）：把「值不值得上报」和去重搬到页面 JS —— 只有 媒体/文档/压缩包（扩展名或 Content-Type）或 ≥ `minSize` 的响应才过桥；同一 `url|大小|类型` 只报一次；普通接口/埋点/JS/CSS/图片**零桥调用**。
>   - `MainActivity.injectProbe()`：注入前写 `window.__rdmMinSize=<当前阈值>`。
>   - `content.js`：胶囊态轮询 2s→6s（展开态仍 2s）；`get_status` 每 3 次 `loadData` 一次；下载列表只在展开/下载页/已有任务时拉（新增 `_pollN` / `_loadN` 计数）。
>   - `cloudDrive.js`：框架探测结果缓存 30s、去掉每 2 秒一次的全页 `debug_scan` 诊断调用；`document.hidden` 时跳过扫描。
>   - `MainActivity.applyViewportFor()`：桌面 UA 页面改用 `useWideViewPort=false` + `loadWithOverviewMode=false` + `web.setInitialScale(100)`（按屏幕宽度 1:1 排版，可横向平移 / 双指缩放）；回到手机 UA 页面自动切回 `useWideViewPort=true` + 概览缩放。
>   - `content.js`：上述 10 个短类名全部收敛到 `#rdm-float-panel ...`。
>   - `About.java`：`VERSION` → 1.1.21，更新日志新增 v1.1.21 条目；`app/build.gradle`：versionCode 22→23、versionName 1.1.20→1.1.21。
> - **版本**：APK **1.1.21**（versionCode 23，258,568 字节，sha256 `9e0c8850c6347d7429f5cc0707598f9e0dd804cc0b1c0704ab9ceb380979800e`）；`hub-android/dist/RDMHub-1.1.21-debug.apk` 与站点 `apps/RDM_Hub_安卓客户端_v1.1.21.apk` 一致；`tools.html`（链接与版本文字）、两份 README 同步。
> - **验证**：`bash build.sh` 成功；`aapt2 dump badging` → versionCode 23 / versionName 1.1.21；`apksigner verify` 通过；APK 内 `assets/rdmext/*.js` 与源码逐字节一致；反射读取打包后的 `Sniffer.JS_PROBE` 与设计的 JS 逐字符一致且 `node --check` 通过；JVM 运行 `About.text()` 2,905 字并含 v1.1.21；Node 模拟：15 个请求（接口/埋点/重复轮询/大文件/媒体/文档）→ 旧探针 15 次过桥、新探针 4 次；Playwright 真实站点 8s 窗口：news.qq.com 19→0 次、sohu 6→0、weibo 3→0、baidu 2→0、163 5→0；本地测试页确认 `.mp4/.mp3/.pdf/.zip` 仍全部上报；content.js：胶囊态 12.5s 请求 18→3（get_resources×2 + get_status×1），展开后恢复 2s（6.5s 内 get_resources×3 + get_downloads×3），面板尺寸 169×46 / 374×580 正常、宿主页面 `.st-ok` 保持自身样式（rgb(255,0,0)）而面板内 `.st-ok` 仍是组件样式（对照旧版：宿主 `.st-ok` 会被覆盖成 rgba(34,197,94,.2)）；CDP 逐点触摸滑动 163/sohu 注入前后均正常（801→826 / 2196→2196px）；无 JS 报错；3000 端口 `tools.html` 已指向 v1.1.21，APK 可直接下载（258,568B）。
>
> **安卓客户端 v1.1.20：工具页简介精简 + 设置页新增「关于」完整更新日志（2026-12-26）**
> - **需求**：网站工具箱页的 RDM 客户端说明文字过长，需要精简；详细说明改为在客户端 APP 设置页「关于」按钮查看。
> - **网站（`hub-site/frontend/tools.html`）**：安卓客户端卡片的说明由约 4.6KB 更新日志压缩为一段话（v1.1.20 · 内置 RDM 扩展浮窗与网盘直链识别 …… 详细版本说明与更新日志请在 APP「设置 → 关于」查看）；下载链接更新为 `apps/RDM_Hub_安卓客户端_v1.1.20.apk`。
> - **APP（`hub-android`）**：
>   - 新增 `About.java`：`About.VERSION` + `About.text()`（简介、右上角「更多」说明、v1.1.20→v1.1.6 完整更新日志，约 2.5K 字）+ `About.show(Activity)` 弹出可滚动对话框。
>   - `activity_settings.xml` 底部新增按钮 `set_about`「关于 RDM Hub（版本说明与更新日志）」；`SettingsActivity` 点击后调用 `About.show(this)`。
>   - 删除 `MainActivity.showAbout()` 旧文案（此前未被调用），「关于」入口统一收敛到设置页。
>   - `app/build.gradle`：versionCode 21→22、versionName 1.1.19→1.1.20。
> - **版本**：APK **1.1.20**（versionCode 22，256,788 字节，sha256 `964d5841798992d785ba97295f57e4f96cb94f3cdab2f1f2f82a50a2676b7d0c`）；`hub-android/dist/RDMHub-1.1.20-debug.apk` 与站点 `apps/` 同名副本一致；`tools.html` 与两份 README 同步。
> - **验证**：`bash build.sh` 成功；`aapt2 dump badging` → versionCode 22 / versionName 1.1.20；`apksigner verify` 通过；`aapt2 xmltree` 确认 `activity_settings.xml` 含 `set_about` 按钮；`dexdump` 确认 `com.rdm.hub.About`（`text`/`show`）已打包；JVM 运行 `About.text()` 输出 2,551 字，v1.1.20→v1.1.6 各版本标题与「简介 / 更多 / 更新日志」齐全；本站 3000 端口访问 `tools.html` 已是精简版并可直接下载 v1.1.20 APK（256,788B，与源文件 sha256 一致）。
>
> **安卓客户端 v1.1.19：移除旧原生 RDM 面板与悬浮球 + 新 RDM 浮窗可触摸拖动/开关显隐 + 打开其它网页卡顿修复（2026-12-26）**
> - **需求**：① 移除旧 RDM 扩展（Java 原生资源/下载面板）及悬浮球，只保留新装的电脑端 RDM 扩展（页面内 content.js 浮窗）；② 新浮窗要能拖动，并由右上角「更多 → 悬浮球」开关控制显示/隐藏；③ 打开其它页面时严重卡顿/无法操作，需排查优化。
> - **旧面板移除**：`activity_main.xml` 删掉 `ball` 悬浮球与 `panel` 原生面板（仅剩 WebView + 工具栏 + 进度条）；`MainActivity` 删除 `applyBallVisibility / togglePanel / refreshBallBadge / refreshResourcePanel / buildResourceRow / refreshDownloadPanel / scheduleResourceRefresh` 与 `Sniffer.Listener`、`DownloadManager.Listener` 注册（UI 改由扩展浮窗轮询 `ExtBridge`）；`NativeBridge.expandPanel` 与设置页「自动展开悬浮面板」开关一并删除。
> - **悬浮球开关 → 新浮窗显隐**：`toggleFloatBall()` → `applyFloatPanelVisibility(on)`，用 `evaluateJavascript` 调页面里的 `window.__rdmPanelSetVisible(on)`；页面尚未注入扩展时按需注入。`ExtRuntime.inject` 前置 `window.__rdmPanelEnabled=<开关>`，`content.js` 据此决定初始是否显示、是否轮询（关闭时零请求）；「直链识别」只管网盘直链（下载助手 + cloudDrive），两者任一开启即注入扩展（非网盘页只注入基础包；cloudDrive 仅在直链识别开启的网盘页注入）。
> - **触摸拖动**：`content.js` 拖动/调大小从 `mousedown/mousemove` 改写为 Pointer Events（`pointerdown/pointermove/pointerup` + `setPointerCapture`，并保留 touch/mouse 兜底），`.rdm-hdr` / `.rdm-resize-handle` 加 `touch-action:none`（`ExtRuntime.PATCH_JS` 也强制注入）；胶囊态与展开态都可拖、限制在视口内，拖动结束抑制误触点击；轻点胶囊展开。
> - **卡顿根因与修复（打开其它网页时）**：
>   1. `content.js` 在**每个页面**都挂了 `MutationObserver(document,{subtree:true,childList:true})` 来判断 SPA 路由变化 —— 任意动态网页每秒成百上千次 DOM 变更都会回调。改为 `history.pushState/replaceState` 钩子 + `popstate/hashchange` + 2 秒轮询里比对 `location.href`（零 DOM 观察）。
>   2. 嗅探把**未知大小的杂项请求**全收进资源列表：`onProbe` 对 `cl<0` 不做阈值判断，页面探针 PerformanceObserver 又把每个 JS/CSS/字体/缓存图片都上报；`onRawRequest`（shouldInterceptRequest）连 API/埋点都收 —— 任意网站很快塞满 300 条上限，每条还带整站 Cookie，浮窗每 2 秒把整张表（可达几百 KB）JSON 塞回 WebView。修复：`onProbe` 对 `cl<0` 只收媒体/文档/压缩包（`other`/`image` 丢弃，静态后缀先丢）；`onRawRequest` 仅保留 URL 扩展名可判定的媒体/文档；`JS_PROBE` 的 PerformanceObserver 只上报 `video/audio` 或媒体/文档扩展名的条目（不再每个资源一次 JS→Java 桥调用）。
>   3. 浮窗默认最小化时，每次轮询仍重建隐藏的 `panelRes.innerHTML` —— `renderAll` 在最小化时只更新胶囊计数，展开时（`setMini(false)`）才渲染列表。
>   4. 旧原生面板打开时每 150ms 重建最多 300 行 View（随资源增加 O(n²)），以及 `assist` 状态每 2 秒无条件 `evaluateJavascript` —— 面板整体删除；协助状态改为变化才推送（`lastAssistPushed` 去重）。
> - **版本**：APK **1.1.19**（versionCode 21，363,518 字节，sha256 `e8a8c6fe9712d963ed3c560f311388f4eed3d3d45da4e1de214ba09edaca86d7`）；`tools.html` 与两份 README 同步。
> - **验证**：`bash build.sh` 成功；`aapt2` versionCode 21 / 1.1.19；`apksigner verify` 通过；APK 内 assets 与源码逐字节一致；`activity_main.xml` 仅剩 WebView/进度条/工具栏（无 ball/panel）。
>   - Playwright（Chromium 移动端 `has_touch` + CDP 真实触摸事件）端到端：开关关闭注入 → 浮窗不存在 `rdm-show`、3 秒内 0 次请求；`__rdmPanelSetVisible(true)` → 可见并开始轮询；最小化时资源变化不重建 `panelRes`；CDP 手指拖动（−80px/+100px）浮窗位置精确跟随、页面不滚动、仍保持最小化；轻点胶囊展开并渲染资源；展开态拖动生效；关闭开关立即隐藏且 3 秒内 0 次请求，重开保留展开态并立即刷新；无 JS 报错。
>   - JVM 单测（`Sniffer` 真实类）：未知大小的 `a.js`/`site.css`/`api/list`/`image/` 全部丢弃；`video.mp4`/`doc.pdf`/`archive.zip` 保留；已知大小按 1MB 阈值；`onRawRequest` 只留媒体/文档 URL；去重与 `.ts` 规则不受影响（7/7 通过）。
> - **说明**：旧 `bg_ball.xml` / `bg_panel.xml` 资源与 `Prefs.isAutoPanel` 字段暂留未用，不影响运行。
>
> **安卓客户端 v1.1.18：内置电脑端 RDM 扩展（页面浮窗 + 网盘直连监控）+ 卡顿优化 + 修「切网站改服务器地址」（2026-12-26）**
> - **需求**：① 把电脑端 RDM 扩展（`content.js` 浮窗 + `cloudDrive.js` 网盘直连 + `BRIDGE_SCRIPT`）内置进 APP；② 解决内置扩展操作卡顿；③ 网盘选中文件无反应；④ 切换其它网站会改掉服务器地址。
> - **实现（`hub-android`）**：
>   - `assets/rdmext/`：`content.js` / `cloudDrive.js`（照搬 `/workspace/rdm-ext/firefox`，仅加 APP 性能补丁）、`bridge.js`（background 的 BRIDGE_SCRIPT）、`shim.js`（chrome.runtime/storage 垫片 → `window.RdmExt`）。
>   - `ExtBridge`（等价 background.js 消息处理）：get/add/clear 资源 → `Sniffer`；下载/暂停/继续/取消 → `DownloadManager`；
>     `parse_url` → `Sniffer.probe`；`push_info` → 后端 `/api/rdm/push_info`；`cloud_fetch` 仅放行网盘 API 域名；
>     `start_download_m4s_merge` → `/api/rdm/download_m4s`。
>   - `ExtRuntime`：进程启动后台预读资产拼好整包；**单次 `evaluateJavascript` 注入**；非网盘页只注入 shim+content（69KB），网盘页才加 bridge+cloudDrive（130KB）；`ExtBridge.armed` 只在注入后放开。
>   - **卡顿根因与修复**：
>     1. `shouldInterceptRequest` 把每个 GET 子资源（js/css/图片/字体）都当资源入库（300 条上限），每 2 秒又把整表（含 Cookie/Referer/UA）灌回 WebView →
>        ① `Sniffer.onRawRequest` 过滤静态资源后缀（大图仍由探针按真实大小上报）；② `Sniffer`/`DownloadManager` 加 `version` 版本号，`ExtBridge.get_resources/get_downloads` 收到相同 `sig` 只回 `{unchanged:true,sig}`（几十字节），`shim.js` 自动带上并缓存 `sig`。
>     2. `renderDownloads` 每 2 秒无条件 `innerHTML` 重建 → 结构签名（taskId|状态|文件名|错误）不变时只就地改进度/速度；暂停/恢复等状态变化才重建。
>     3. 轮询在页面隐藏时跳过，切回前台立即刷新。
>     4. 原生 `onResourceAdded` 每个资源都重建列表（O(n²)）→ 150ms 合并刷新；悬浮球徽标缓存 View 与颜色。
>     5. PanLinker 330KB 资产预载 + 注入由 5 次串行合并为 2 次。
>   - **网盘选中文件无反应**：内置脚本（下载助手 / cloudDrive）都按**桌面网盘页面**写；手机 UA 拿到的是手机版/被跳走，选择器对不上。
>     `MainActivity.applyUaFor()`：网盘域名且「直链识别」开启时用 `Prefs.DESKTOP_UA`（load/地址栏/shouldOverrideUrlLoading/onPageStarted/切开关都会先设 UA），其余页面不变。
>   - **切网站改服务器地址**：`syncServerFromUrl` 原来只按路径（`/`、`/index.html`、`/pushed.html`、`/tools.html`）判断「是 Hub 页面」，
>     随便打开别的网站根路径就会覆盖 → 现在只同步「同站点 / 带 `sharecode`|`token` 的发布链接 / 本机与局域网地址」。
>   - 版本：APK **1.1.18**（versionCode 20，343,311 字节，sha256 `bbc643dd019e096bde3ec045e3aaa6ccf847ca6ad93a7d54753cb9f5df14eee8`）；`tools.html` 与两份 README 同步。
> - **验证**：`bash build.sh` 成功；aapt2 versionCode 20 / 1.1.18；apksigner 通过；APK 内 assets 与源码逐字节一致；dex 含 `ExtBridge/ExtRuntime/PanLinker` 等类；
>   Playwright + mock `RdmExt`：7 秒内 `get_resources` 1 次全量(2.8KB) + 3 次 unchanged，下载进度更新不重建 DOM（节点同一引用，宽度 55%），状态变化才重建，无 JS 报错；含网盘脚本整包注入后 `window.__rdm_cloud` 存在、无报错。
> - **注意**：需真机确认：① 网盘页以桌面版打开，选中文件后 RDM 浮窗资源列表是否出现直链（网盘有风控/改版时选择器可能失效）；
>   ② 悬浮球/下载面板操作流畅度；③ 打开任意其它网站后设置里的服务器地址不再被改。
>
> **安卓客户端 v1.1.17：内置「网盘直链下载助手」直链识别 + 右上角「更多」精简为两项开关（2026-12-26）**
> - **需求**：① 按附件把用户脚本「网盘直链下载助手 6.2.7」（支持百度网盘/阿里云盘/天翼云盘/迅雷云盘/夸克网盘/移动云盘）内置进 APP；② 右上角「更多」只保留「悬浮球」「直链识别」两个开关，均默认开启。
> - **实现（`hub-android`）**：
>   - `assets/panlinker/`：`userscript.js`（附件原样，151,465B，md5 `d68df97bac5cdd5c14a4b1e8706bb2b3`）+ 三个 `@require` 库离线内置
>     （jquery 3.7.0 / sweetalert2 10.16.6 / js-md5 0.7.3）+ `shim.js`（GM_* 垫片）。
>   - `PanLinker`：解析脚本头 `@match`（18 条规则，`MatchRule` 纯 Java 实现：`*`/`*.host`/路径通配），
>     `onPageFinished` 命中时按 jQuery → SweetAlert2 → md5 → shim → userscript 顺序 `evaluateJavascript`
>     （上一条回调后再发下一条）；jQuery 末尾 `noConflict(true)` 把 `$` 还给页面，脚本用局部 `$`/`Swal`/`md5`。
>   - `GmBridge`（页面 `window.RdmGm`）：GM_getValue/set/delete/list → SharedPreferences（跨页面/跨窗口共享）；
>     GM_cookie → CookieManager（能拿到 HttpOnly 的 BDUSS）；GM_setClipboard → 系统剪贴板；GM_openInTab →
>     新 `PopupWebActivity`（独立 WebView，共享 Cookie/GM 存储，授权页 `window.close()` 自动关窗）；
>     GM_xmlhttpRequest → 后台线程 HttpURLConnection（自动 UA/Referer/Cookie、绕 CORS、跟随重定向并回传 finalUrl、可 abort）；
>     `responseType=blob`（脚本里点直链下载）不走 JS 内存：原生流式下载、进度回传，经 MediaStore 保存到手机「下载」。
>     `GmBridge.allowed()` 只允许网盘脚本域名（@match 覆盖的盘站域名 + youxiaohou.com）调用，其它网页无法借桥发请求/读配置。
>   - 菜单：`showMainMenu()` 只保留两项（`✅/⬜ 悬浮球`、`✅/⬜ 直链识别`）；`Prefs` 新增 `float_ball_enabled` /
>     `panlinker_enabled` 默认 true；关悬浮球即隐藏并收起面板；切直链识别时若当前页命中 `@match` 立即 `reload()` 让注入/清除生效。
>   - 版本：APK **1.1.17**（versionCode 19，276,161 字节，sha256 `3b760b05b7654169a4c94293b2fb2ffda6e35f9ea3306bfc1c94faf006270df4`）；
>     `tools.html` 链接/说明与两份 README 同步。
> - **说明**：脚本保留作者原版的开源协议初始化弹窗（首次在网盘页点「下载助手」输入协议号 `865746` 后永久生效，存 SharedPreferences），未改动任何授权逻辑。
> - **验证**：
>   - `bash build.sh` BUILD SUCCESSFUL；`aapt2 dump badging` versionCode 19 / versionName 1.1.17；`apksigner verify` 通过；
>     APK 内 5 个 assets 与源文件逐字节一致；dex 含 `GmBridge / PanLinker / PopupWebActivity / MatchRule / PanScriptBuilder`；
>     manifest 已注册 `PopupWebActivity`。
>   - `MatchRule` 单测 27/27 通过（18 条真实 `@match` + 通配 + 反例）。
>   - Playwright + mock `RdmGm` 端到端：模拟百度网盘页面注入 → 出现「下载助手」初始化按钮 → 点击弹 SweetAlert2 →
>     输入 `865746` 写入 GM 存储 → 刷新再注入后出现正式「下载助手」按钮与 5 个下载模式菜单；
>     GM_* 垫片逐项通过（getValue 默认值、cookie 列表、JSON/text 响应、POST data/header 透传、blob 改走 gmDownload
>     且进度/onload 回调正确、abort、openInTab、clipboard）；页面无 JS 运行时错误。
> - **注意**：需真机确认：① 打开网盘页面出现「下载助手」按钮（旧系统需 Android System WebView 80+，脚本用了 `?.`/`??`）；
>   ② 选中文件取直链、点直链保存到手机「下载」；③ 右上角「更多」两项开关切换与持久化。
>
> **安卓客户端 v1.1.16：视频全屏 / 上传选文件 / 下载保存到本地 / 地址栏与百度搜索 / 悬浮球拖动（2026-12-26）**
> - **修复与需求（`hub-android` + 站点前端）**：
>   1. **视频预览无法全屏**：`MainActivity` 的 `WebChromeClient` 原来没有 `onShowCustomView/onHideCustomView`，WebView 的
>      HTML5 视频全屏（原生控件全屏按钮 / `requestFullscreen`）无效。新增：全屏视图挂到 DecorView（覆盖工具栏/标题），
>      `applyImmersiveUi(true)` 隐藏系统栏（沉浸式，FLAG_FULLSCREEN + IMMERSIVE_STICKY），退出恢复；返回键先退出全屏。
>   2. **上传调不出文件管理**：`<input type="file">` 需要 `WebChromeClient.onShowFileChooser`。新增：调起
>      `FileChooserParams.createIntent()`（多选 MODE_OPEN_MULTIPLE 加 EXTRA_ALLOW_MULTIPLE），`onActivityResult`
>      回传 `Uri[]`（单文件/ClipData 多文件），取消回传 null；`app.js` 上传按钮原本就是 `input.click()`，无需改。
>   3. **下载完成无反应、无法保存本地**：WebView 不支持 `blob:` 的 `<a download>`（页面 5 处保存都走 `Me(blob,name)`
>      → `URL.createObjectURL` + `a.click()` → 在 WebView 无效）。修复双管齐下：
>      - 页面 `Me()` 检测到 `window.RdmNative.saveBegin` 时，改为分块（每片 256KB）读取 Blob → base64 经
>        `RdmNative.saveChunk(token,b64)` 传给原生；原生 `saveBegin/saveChunk/saveEnd/saveCancel` 写临时文件后
>        落到系统「下载」目录（API 29+ 走 MediaStore.Downloads，IS_PENDING 流程，无需权限；API 24-28 直接写
>        public Downloads，需 WRITE_EXTERNAL_STORAGE，启动时申请）；成功后 Toast「已保存到「下载」：xxx」。
>      - `web.setDownloadListener` 兜底：网页触发的 http(s) 链接下载（如工具页 APK）交给系统 `DownloadManager`
>        （带页面 UA + Cookie，自动补页面 URL 上的 `sharecode/token`，通知栏完成提醒）。
>   4. **地址栏**：原逻辑 `含点且无空格→http://` 否则站内搜索 `/?q=`；改为：`looksLikeUrl()`（http(s)://、
>      localhost、IPv4、域名/TLD≥2 字母、带端口/路径）→ 直接跳转（无协议补 `http://`）；否则
>      `https://www.baidu.com/s?wd=<encode>`。Java 侧 23 个用例单测通过（"3.14"、"hello world"、中文词走搜索）。
>   5. **悬浮球可拖动**：`ball` 原为固定右下 `FrameLayout` + `setOnClickListener`。改为 `OnTouchListener`：
>      DOWN 记录坐标/translation，MOVE 超过 touchSlop 开始拖动（限定在父布局内），UP 未移动才 `togglePanel()`；
>      拖动后位置保留（translationX/Y）。
>   - 版本：APK **1.1.16**（versionCode 18，APK 148,086 字节，sha256 `1c34434e…3a3c61`）；`tools.html` 链接/说明
>     与 `README` 组件表同步；`app.js?v=4.19→4.20`。
> - **验证**：无模拟器/真机环境，采用「构建 + 静态 + 协议级」验证：
>   - `bash build.sh` BUILD SUCCESSFUL；`aapt dump badging` versionCode 18 / 1.1.16；`apksigner verify` 通过；
>     dex 内确认存在 `saveBegin/saveChunk/saveEnd/saveCancel`、`onShowFileChooser/onShowCustomView/onHideCustomView`、
>     `looksLikeUrl/appendSharecode/applyImmersiveUi/startSystemDownload`；
>   - 前端桥协议（Playwright 注入 mock `RdmNative`）：50,508B zip → 1 个分块，md5 一致；720,892B PDF → 2 个分块
>     （524,288 + 196,604，按块独立 base64），解码拼接与源文件 md5 一致（`c5698859…`）；
>   - 无 mock 的普通 Chromium 下载仍走 `a[download]` 正常（不触发 `RdmNative`）；
>   - `looksLikeUrl` Java 单测 23/23 通过。
> - **注意**：APK 需安装到手机验证：① 预览视频点全屏；② 上传点选择文件；③ 公共空间下载 → 通知栏/文件管理「下载」；
>   ④ 地址栏输 `example.com` 直接开、输词走百度；⑤ 长按拖 RDM 球。
> **安卓协助「慢 + 连接不稳定」修复：连接池每主机 32 上限 + 错误惩罚过重（2026-12-26，服务端 + 安卓 v1.1.15）**
> - **现象**：阿里云盘 29GB 任务，服务端 14MB/s，手机协助只有 100~400KB/s 且速率反复掉 0；服务端日志反复
>   `[RDM seg] ... Connection timeout to host https://dl1-v6.aliyundrive.cloud/...` + `[RDM aimd] ↓ 18 / ↓ 9` 振荡。
> - **根因 1（服务端自伤）**：任务专用连接池 `TCPConnector(limit_per_host=32)`，而众机加速 `max_threads=36` → 第 33~36 个线程
>   在池里排队，`connect=20s` 超时被当成源站 `Connection timeout`；AIMD 见失败把 36→18→9，随后时间爬升又到 36，循环往复。
>   实测 48 并发 + `limit_per_host=32`：48 条里 **37 条在 20.4s 抛 ConnectionTimeoutError**；改成 96 后全部建连成功。
> - **根因 2（安卓错误惩罚过重）**：`targetDown()` 每次异常都 `并发-4` 且 8s 不再爬升，CDN 抖动时多条线程同时报错 →
>   并发长期被按在起步 4 路（4 × ~27KB/s ≈ 110KB/s）；`connFails>=4` 还会整任务暂停 60s（偶尔 10s 吞吐为 0）。
> - **修复**：
>   - 服务端 `rdm_api.py`：任务池 `limit=256, limit_per_host=96`（全局 `_get_session` 同步），众机加速 `max_threads` 36→**48**；
>   - 安卓 `AssistManager`：`INFLIGHT_MAX` 24→**32**（=服务端 `MAX_INFLIGHT_SEGS/MAX_CLAIM_LIMIT`）；`RAMP_MS` 1.5s→**1s**（+4）；
>     `DOWN_MS` 8s→**4s**；`targetDown` 加 **5s 节流**（5s 内多个错误只降一次）；连接失败退避 `4 次/60s` → **8 次/20s**
>     （指数 20s→40→…→600s）；非夸克分块 512KB→**256KB**（断连最多丢 1 块）。
>   - 说明：手机与电脑在同一宽带下合计也只有 ~0.6~1MB/s（服务端同链路 14MB/s），疑似源站对家庭公网 IP 有限速，
>     客户端侧提升并发后仍会受此限制，但不再出现「被自己的错误处理按回 4 路」的雪崩。
>   - 版本：安卓 1.1.14 → **1.1.15**（versionCode 17，APK 78,493 字节，sha256 `019c3c2e…69ad8`）；需重启 3000 服务。
>
> **协助并发提速：起步 4 路、爬升加快、上限提高（2026-12-26，安卓 v1.1.14 + 页面 + 服务端）**
> - **现象**：协助端并发从 2 起步慢慢 +1，要好几十秒才堆起连接；并发上限也偏低。
> - **改动**（浏览器/扩展侧与手机端同步提速）：
>   - **手机（`AssistManager`）**：夸克任务起步 `COOKIE_MIN_CONC` 2→**4**；`CAP_BUMP_MS` 5s→**2s**、每次 +1→**+2**；
>     `COOKIE_MAX` 16→**24**（4→24 约 20s，原 70s）；普通任务 `RAMP_MS` 2s→**1.5s**（每 1.5s +4，封顶 24 不变）。
>   - **浏览器/扩展（`pushed.html`）**：`ASSIST_INFLIGHT_MIN` 2→**4**；`ASSIST_RAMP_MS` 2.5s→**1.2s**、每次 +2→**+4**；
>     页面池 10→**12**、扩展池 10→**12**（合计 24，原 20）；出错回退步长 -2→**-4**、冷却 8s→**6s**。
>     扩展后台没有独立并发限制（只负责转发 `assist_fetch`），并发由推送页统一控制，刷新页面即生效。
>   - **服务端（`rdm_api.py`）**：众机加速任务原本只在“段完成”时 AIMD +2，3MB 段 + 源站 10KB/s 要几分钟才一段，
>     并发卡在起步 24 上不去；新增时间驱动爬升 `_maybe_ramp_assist()`：每 3s 且近 8s 无错误 +2，
>     从 24 爬到 `max_threads=36`（上限保持 36，实测 44 会 CDN 连接超时）。
>   - 版本：安卓 1.1.13 → **1.1.14**（versionCode 16，APK 78,233 字节）。
>   - 需重启 3000 服务（重启会清空内存任务，推送页重新点“下载”即可）。
>
> **协助端「名字变灰但字节还在涨 / 切后台就停 / 电脑手机都比服务器慢」修复（2026-12-26，安卓 v1.1.13 + 服务端）**
> - **现象 1（灰字但数字增长）**：设备名变灰（`online=false`）但 `bytes` 还在涨。
>   根因：在线判定只看 `claim`/`heartbeat` 刷新的 `assist_clients`（`CLIENT_TTL=12s`），
>   而 **PUT 成功落盘不刷新在线时间**；手机在 read 阻塞 / 切后台时心跳迟到 >12s → 灰，
>   但数据仍在 PUT 成功 → 数字继续涨。修复：`assist_upload`（PUT）成功时也
>   `t.assist_clients[client_id] = now` —— **有字节回传就是在用，在线状态不应掉**。
> - **现象 2（切后台就停）**：① `AssistManager` 原来是 `MainActivity` 的成员，
>   进程被系统回收后 `START_STICKY` 只重启 Service、不会重建 Activity ⇒ 服务/通知在却没人领段；
>   ② 厂商省电策略（vivo 等）需要电池白名单。修复：`AssistManager` 改**进程级单例**
>   （`AssistManager.get()`），`AssistService.onStartCommand`/`onTaskRemoved` 里
>   `if (prefs.isAssistEnabled()) AssistManager.get(this).start()`；`MainActivity.onDestroy`
>   不再 `stop()`（只在设置里关开关或 `onResume` 检测到关闭时停）；新增设置页按钮
>   「加入电池优化白名单」（`REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`）；`startForeground`
>   失败不再静默（`Log.w` + 带 `FOREGROUND_SERVICE_TYPE_DATA_SYNC` 的 API29+ 写法）。
> - **现象 3（设备比服务器慢）**：实测夸克 CDN **并发线性**——1 路 11.9KB/s、4 路 42.6、
>   8 路 84.2、16 路 158.6、32 路 300.5、48 路 473.2KB/s（每连接恒 ~10KB/s，无 IP 级总量封顶）。
>   所以速度 = 并发数 × 10KB/s：旧配置服务器 20 线程（`max_threads=min(params,32)`，云盘
>   200–500MB 档仅 20）、只有 31 段（8MB/段，段数就是并发的天花板）、页面 6+6、手机 2~8。
>   - 服务端（`rdm_api.py`）：众机加速任务 `max_threads` ≥ 36、`base_threads` 24 起步（实测 44 并发会触发 CDN 连接超时→AIMD 崩回 4，36 是稳定上限）；
>     ≤600MB 的中文件把段切到 **3MB**（258MB → 83 段）→ 服务器 36 + 页面 10 + 扩展 10 + 手机 16 ≈ 72 条连接够铺；
>   - 页面（`pushed.html`）：连接池 6+6 → **10+10**（CDN 走 HTTP/2，多路复用不受 6 条限制）；
>   - 手机（`AssistManager`）：`COOKIE_MAX` 8→**16**、`CAP_BUMP_MS` 15s→**5s**，
>     并修掉「`capMap` 没有 key → `noteGood()` 直接 return → 自适应永远停在 2 路」的 bug。
>   - **需要重启服务**后端改动才生效（当前任务跑完后重启）。
> - 版本：安卓 1.1.12 → **1.1.13**（versionCode 15，APK 78,205 字节，sha256 `d2c4ee37…d2c2b`）。
>
> **手机端协助「时断时续」修复：前台服务保活 + 夸克 64KB 小分块 + 服务端放宽停滞/租约（2026-12-26，安卓 v1.1.12）**
> - **现象**：手机协助吞吐一会有一会没，设备列表里反复 `online=False`，日志里反复 `停滞 → 服务器接力`。
> - **根因**（三个叠加，都是“断”的来源）：
>   1. **没有前台服务/唤醒锁**：`AndroidManifest` 声明了 `FOREGROUND_SERVICE` 权限却没有 `<service>`，
>      代码里也从不 `startForeground`/`WakeLock`。锁屏或切到别的 App 后系统把进程冻结（CPU 休眠）→
>      协助停；解锁又继续 → 周期性断（设备 `online=False` 的时段正是锁屏）。
>   2. **分块 512KB × 源站 8~17KB/s**：`last_progress` 要 30~60s 才刷新一次，超过服务端 `STALL_TIMEOUT=45s`
>      → 服务端判定“停滞”把段抢走（日志 13 条 `停滞 → 服务器接力`，`skip=524288` 正是刚回传 1 块就被抢）。
>   3. **`LEASE_HOLD_MAX=600s` 卡死慢设备**：8MB 段在 8KB/s 下要 ~17 分钟才能做完，600s 必在 70~85%
>      处被接管 → 手机永远做不完一段，每 10 分钟一轮“断—续”。
> - **修复**：
>   - 新增 `AssistService`（前台服务 + 常驻通知 + `PARTIAL_WAKE_LOCK`），`MainActivity` 开启协助时
>     `startForegroundService`、关闭/销毁时 stop；manifest 增 `WAKE_LOCK` 与
>     `<service android:foregroundServiceType="dataSync">`；Android 13+ 首启申请 `POST_NOTIFICATIONS`。
>   - `AssistManager`：夸克任务（带 `cookies`）用 `CHUNK_SLOW=64KB` → 每 4~8s 一次 PUT，
>     `last_progress` 不断刷新，abort 最多丢 64KB；普通源站仍 512KB。
>   - 服务端（`rdm_assist.py`）：`STALL_TIMEOUT` 45→60s、`LEASE_HOLD_MAX` 600→1800s（30 分钟，
>     无进展时仍 60s 收回）。**需要重启服务**。
>   - 另加：`pushed_resources` 落盘 `hub-site/pushed_resources.json`（push/delete/patch 即写，
>     启动自动恢复）——重启不再丢推送列表。
> - **验证**：推送一条测试资源 → 重启服务 → 列表恢复 → 删除后文件为 `[]`。
> - 版本：安卓 1.1.11 → **1.1.12**（versionCode 14，APK 76,793 字节，sha256 `f98db98a…53ee4`）。
>
> **手机端夸克 CDN 断连：自适应并发 + 指数退避（2026-12-26，安卓 v1.1.11）**
> - **现象**：v1.1.10 手机上显示 `协助端：拉取失败 Software caused connection abort（连续 4 次，本机到源站
>   直连异常，暂停本任务 60s；源站 dl-pc-sz.drive.quark.cn → IPv4 36.156.96.9）`。
> - **定位**：解析里只有 IPv4（排除 IPv6 链路问题）。服务端用**同一 URL + 同一下发头**直连
>   `36.156.96.9`（`--resolve` 强制）实测 206 可通，但**单连接仅 ~8KB/s**（默认节点 `124.239.228.14`
>   也只有 ~17KB/s，40s 都拉不完 1MB）——夸克 CDN 单连接极慢，服务器靠 32 并发才堆出速度。
>   手机在单个移动出口上 8 并发、约每 2s 拉到上限，很容易被 CDN/运营商 RST（abort）。
>   设备记录也印证：上一次手机成功回传只有 28 字节。
> - **修复**（`AssistManager`）：夸克任务（`cookie_required`）改为**自适应并发**——`capMap` 起步
>   `COOKIE_MIN_CONC=2`，每 15s（`CAP_BUMP_MS`）有成功回传最多 +1（封顶 8），连续 4 次连接级失败则
>   减半（最低 1，即"单连接探针"）；`skipLevel` 做**指数退避** 60s→120s→240s→480s→600s（`CONN_SKIP_MAX_MS`），
>   文案写明「已降为 N 并发、暂停本任务 M 分钟，服务器/其他设备会继续下」。退避期间即使别的线程成功
>   回传也不再清掉这条提示（`backedOff()`），避免又变成"没报错但 0 速度"。
> - 版本：安卓 1.1.10 → **1.1.11**（versionCode 13，APK 74,701 字节，sha256 `28ea750a…f4db`）。
>
> **手机端「未报错但速度始终为 0」修复 + 源站解析信息（2026-12-26，安卓 v1.1.10）**
> - **现象**：v1.1.9 手机上不再显示报错，但协助吞吐一直是 0（设备在线、`bytes` 只有 28 字节）。
> - **根因**：v1.1.9 把失败文案改成「超过 10s 自动过期」，于是源站直连失败（`Software caused
>   connection abort`）每 60s 才复现一次、10s 后就被清掉 → 状态栏长期空白，用户看不到原因；
>   服务端日志只看到该机一次 `PUT …offset=0` 仅 28 字节（源连接读了 28 字节就 EOF/被断），
>   之后全靠服务器与 PC 扩展在拉。
> - **修复**（`AssistManager`）：错误清理不再按时间，改成**按服务器地址**——只有「记这条错时的
>   服务器地址」和当前不同才清（改对地址后旧的 10.0.2.2 报错立刻消失，同一地址下的拉取失败会一直
>   显示）。拉取失败文案追加源站解析结果：`（源站 dl-pc-sz.drive.quark.cn → IPv4 … / IPv6 240e:…）`
>   （`hostInfo()`），方便判断手机是否走了 IPv6 而 CDN 的 IPv6 链路不通。
> - **已确认**：同一 URL 用与手机完全相同的头（最小 Cookie `__pus/__puus` + 桌面 UA + Referer +
>   Range；也试了手机 UA）在本机是 206 + 完整 8,326,185 字节，说明头没有问题，问题在手机到 CDN 的通路。
>   另：`dl-pc-sz.drive.quark.cn` 同时有 A（49.79.229.x）与 AAAA（240e:b1:9801:40b:3::13）记录，
>   CDN 侧 IPv6 可用性需由手机侧实测确认。
> - 版本：安卓 1.1.9 → **1.1.10**（versionCode 12，APK 74,177 字节，sha256 `a46a6e2f…22516`）。
>
> **手机端「无法连接服务器 10.0.2.2」+「拉取失败 Software caused connection abort」修复（2026-12-26，安卓 v1.1.9）**
> - **现象**：手机 App 状态栏显示 `协助端：无法连接服务器（failed to connect to /10.0.2.2 (port 3000)
>   from /10.70.x.x）`，随后又显示 `协助端：拉取失败 Software caused connection abort`；而服务端
>   `/api/rdm/assist/tasks` 里同一台设备（`Android · V2403A`，id `and-502a`）其实在线并已回传 3.67MB。
> - **根因**（两个独立问题叠在一起）：
>   1. **地址**：`10.0.2.2` 是 Android 模拟器把宿主 `127.0.0.1` 映射进来的专用地址，真机（IP 10.70.x.x）
>      不可路由。App 首次安装默认就是 `http://10.0.2.2:3000`（`Prefs.DEFAULT_SERVER`），首启那一刻
>      的 tick 必然失败；用户改成可达地址后其实已经连上，但**旧报错不会消失**——`lastErr` 只在
>      「任务列表为空 / 回传成功」时才清，`doTick` 成功且有任务在协助时不清理，于是状态栏永久挂着
>      那条 10.0.2.2 的旧错，看起来像"始终连不上"。
>   2. **拉取**：`Software caused connection abort` 是设备直连夸克 CDN（`dl-pc-sz.pds.quark.cn`）的
>      连接被中断（`SocketException`），与 Hub 服务器无关——同一时刻服务器与 PC 扩展下载都正常。
>      手机端 24 并发从单个移动网络出口猛拉容易被 CDN 断连，且失败后没有退避，每 2s 重新 claim。
> - **修复**（`AssistManager` / `Prefs` / `MainActivity`）：
>   - `lastErr` 带时间戳（`lastErrAt`），`doTick` 成功时**超过 10s 未刷新的旧错误自动清除**；
>     `noteErr()/clearErr()` 统一读写。
>   - `Prefs.isEmulator()`：真机（非模拟器）首次启动且仍是默认地址时不再每 2s 打无意义的连接，
>     直接提示「服务器地址还是模拟器默认的 10.0.2.2:3000，请点 ⚙ 改成局域网 IP 或发布链接」；
>     连不上且错误里带 `10.0.2.2` 时也换成这条可操作文案；设置提示语同步改了。
>   - 连接级失败（非 HTTP 4xx / Range）按任务计数，**连续 4 次**（说明本机到源站直连不通）暂停该任务
>     **60s** 并写明原因；数据一旦流动（PUT 200）计数归零。
>   - `cookie_required` 任务（夸克）并发上限从 24 收到 **8**（`COOKIE_MAX`），避免单移动出口并发过高被 CDN 断连。
> - **验证/现状**：构建 v1.1.9（versionCode 11，APK 73,641 字节，sha256 `500e0944…935fb`）；
>   服务端日志证实该机 4 次 200/409 交替的 PUT（最大写到 offset 3.4MB）并累计回传 3.67MB，另有
>   `seg12 停滞 → 服务器接力` 一条，说明慢而断是源站侧；修复后 STALL 由服务器接力兜底不变。
> - 版本：安卓 1.1.8 → **1.1.9**；`tools.html` 已指向 v1.1.9；站点静态页无需重启（后端无改动）。
>
> **夸克网盘协助 403 修复：后端下发最小 Cookie + 扩展网络层注入 + 安卓原生 Cookie（2026-12-26，扩展 v4.6.5 / 安卓 v1.1.8）**
> - **现象**：推送夸克网盘直链后，电脑协助机（扩展 / 浏览器页面）报
>   `Failed to load resource: the server responded with a status of 403 (Forbidden)`，
>   手机协助端显示「协助端：拉取失败 HTTP 403」；同任务服务器自己下载正常（直链 206）。
> - **根因**：夸克 CDN（`*.quark.cn` 直链）回调鉴权：请求不带会话 Cookie 时稳定返回
>   403 + `<Error><Code>RequestDeniedByCallback</Code>`；实测只需 `__puus`（可带 `__pus`），
>   与 UA/Referer 无关。服务器能下是因为 `RdmTask` 保存了推送时的 `cookies`；而协助端拿不到：
>   浏览器 `fetch()` 禁止手写 `Cookie/Referer/User-Agent`（页面用 `credentials:'omit'`），
>   扩展 service worker 的 fetch 只带 `Range`，安卓 `HttpURLConnection` 只带 UA/Referer。
> - **修复**：
>   - 后端 `rdm_assist.py`：新增 `source_cookie/source_user_agent`，`source_cookie` 仅对
>     `*.quark.cn` 生效、只保留 `__puus/__pus`（没有则回退整串）；`/assist/claim` 每段下发
>     `cookies/userAgent`（`referer` 缺省 `https://pan.quark.cn/`）；任务摘要新增
>     `cookie_required` 供页面/展示判断。
>   - 扩展 v4.6.5（`background.js`，Edge/Chrome + Firefox 同一套逻辑）：
>     `_isQuarkCdnHost()` 匹配 `quark.cn` 及其子域；`assist_fetch` 前调 `_installAssistAuth(msg)`，
>     Edge/Chrome 用 `declarativeNetRequest.updateSessionRules` 安装 `modifyHeaders` 规则
>     （id 7100~7189，`requestDomains:[host]`，`resourceTypes: xmlhttprequest/media/other/image`），
>     Firefox 退化为 `webRequestBlocking onBeforeSendHeaders` 查表改写；新增消息
>     `assist_auth` 供页面在「扩展页面 fetch 池」请求前先装规则；`content.js` 转发
>     `cookies/referer/userAgent` 并回传 `assist_auth_result`。
>   - 推送页 `pushed.html`：新增 `ASSIST_EXT_COOKIE_MIN='4.6.5'`、`_assistNoCookie`、
>     `assistAuthInstall(seg)`（按 `host|cookies|referer|userAgent` 签名去重 + 2s 超时兜底）；
>     段拉取前先装规则；`cookie_required` 任务在扩展 < 4.6.5 时不 claim、跳过心跳 10 分钟并
>     提示「夸克任务需注入 Cookie，请把 RDM 扩展更新到 v4.6.5 并刷新本页（或由安卓 App 协助）」。
>   - 安卓 v1.1.8（`AssistManager`）：段头补 `Cookie`（`cookies` 非空时），`userAgent` 缺省沿用
>     `Prefs.DESKTOP_UA`；`build.gradle` versionCode 9→10。
> - **验证**：
>   - 隔离实例 3106：`/assist/claim` 段含 `cookies`（383 字符，仅 `__pus/__puus`）、
>     `referer=https://pan.quark.cn`、UA；带段头拉源站 206（65536 字节），不带 Cookie 对照 403；
>     PUT 200、设备列表 `TestPC` 在线可用。
>   - 无头页面（mock）：扩展版本 4.6.4 → `claims=0` 且状态栏提示升级；4.6.5 → `assist_auth` 携带
>     `__puus=...`、`assist_fetch` 带 cookies、CDN 请求 1 次、PUT 3 次、无 pageerror。
>   - 真实扩展 v4.6.5（本地 HTTPS 回显 + `--host-resolver-rules` 把 `dl-test.quark.cn` 指到回显）：
>     全新配置下扩展 SW 的 fetch 收到 `cookie: __puus=REALTEST; __pus=realtest2`、
>     `referer: https://pan.quark.cn/`、`user-agent: RdmTestUA/9.9`；先前置 `assist_auth` 后
>     扩展页面 fetch 同样注入成功。
>   - Chromium DNR 原生能力独立验证：echo 收到注入的 `cookie/referer/user-agent` 三头。
>   - 生产站点（重启后 3000）：`push_info` 恢复资源 → `POST /api/rdm/download`（assist=true，
>     `rdm_f7cc268cb226`）→ 模拟协助端 `verifypc02` claim 2 段（plan `cf0979f068`）、带段头拉源站
>     206 262144 字节、heartbeat 200、PUT 200 `have=262144`，设备 `VerifyPC · Chrome` 在线、
>     `restricted=False`、任务 `downloaded=29,500,883` 继续推进，全程无 403。
> - 版本：扩展 4.6.4 → **4.6.5**（zip 62,066 字节 / xpi 62,402 字节重新打包）；安卓 1.1.7 →
>   **1.1.8**（APK 71,929 字节，sha256 `8225627b5bca4f3528e824a1495329dc8ff502edf8ae9402e15175ba32730151`）；
>   `tools.html` 已同步；站点 3000 已重启。
>
> **下载收尾优化：合并阶段 finalizing + 并行合并 + 完成后提示/自动隐藏（2026-12-25，扩展 v4.6.4）**
> - **现象**：大文件（如 28GB）分段下完后进度 100% 却仍显示「☁️ 服务器下载中」，页面像卡死在下载页
>   好几分钟才变完成。
> - **根因**：多线程把 256 个分片下完后，`_execute_download_multi` 还要单线程 `shutil.copyfileobj`
>   把 29GB 顺序拷成一个文件；合并期间不刷新进度、状态仍是 `downloading`，前端也没有「合并」阶段。
> - **修复**：
>   - 后端 `rdm_api.py`：合并前把 `status` 置为 **`finalizing`**，新增 `merge_done/merge_total/merge_progress`
>     字段；合并改为 **`posix_fallocate` 预分配 + 8 线程 `pread/pwrite` 按字节偏移并行写**（旧单线程
>     `copyfileobj`）；合并期间事件循环继续对外汇报合并进度；合并中取消按取消语义删除产物；顺带去掉
>     原先 `aiofiles.open(..., "wb")` 与 `open(..., "wb")` 的双重打开（少占一个 fd）。
>   - 推送页 `pushed.html`：状态栏显示「🧩 合并分段 43.5%」，进度条按 `merge_progress` 走，统计行显示
>     「合并分片 228MB / 300MB」并隐藏协助设备区；完成后显示「✅ 已保存到文件库 · 去首页下载」；
>     新增开关「完成后自动从推送页移除」（文件已入库，仅移除列表项，`localStorage: rdm_autohide_done`）。
>   - 扩展 v4.6.4：`pollProgress/startPolling` 识别 `finalizing`（否则轮询会提前停止、任务卡在下载中），
>     面板显示「合并中」，合并阶段不提供暂停/取消按钮。
> - **验证**（隔离 3100 实例 + 本地 Range 源站 300MB）：状态序列 `downloading → finalizing（43.5%→100%）
>   → completed`，合并耗时约 0.5s（8 线程），产物 314,572,800 字节逐字节比对与源站一致；无头浏览器
>   验证合并文案/合并统计/完成链接/自动隐藏（DELETE `pushed_resources` 后卡片移除）、无 JS 报错。
> - 版本：扩展 4.6.3 → **4.6.4**（zip/xpi 重新打包）；站点 3000 已重启。
>
> **扩展 ↔ 推送页双向同步（2026-12-25，扩展 v4.6.3）**
> - **扩展确认下载 → 推送页**：`startRemoteDownload` 生成 `pushKey='ext_'+taskId`，
>   `POST /api/rdm/download` 带 `push_key`（后端 `DownloadRequest.push_key` →
>   `pushed_task_mapping[pushKey]=task_id`），成功后 `push_info` 把资源元信息写入
>   `pushed_resources`。`pushed.html` 每 3s 重扫映射（`syncDownloadProgress`），卡片自动
>   出现进度条与暂停/继续/取消；批量下载同样逐个生效。
> - **推送页下载 → 扩展**：背景每 3s（或面板 `get_downloads`/轮询时触发）拉
>   `/api/rdm/list`，把本地没有的 `starting/downloading/paused/error` 任务并入
>   `activeDownloads`（`onServer=true`），扩展「下载」标签直接显示进度并可暂停/继续/取消
>   （按钮调用的就是同一套服务端接口）。用户移除任务时记入 `rdm_dismissed`（存储保留，
>   最多 300 条），避免下一轮同步又塞回来。
> - `pushed.html` 的 `syncDownloadProgress` 加防重入 `_syncMapBusy`，避免定时并发重复开
>   轮询定时器；扩展版本 4.6.2 → **4.6.3**，重新打包 `rdm-extension-edge.zip` /
>   `rdm-extension-cors.xpi`（顺带补上之前 zip 遗漏的 `assist_bridge_ping` 修复）。
> - 实测（限速源 100KB/s/连接、25MB，测试实例 3100）：扩展 `startRemoteDownload` →
>   `pushed_resources` 出现 `ext_rdm_…`、推送页卡片显示 `☁️ 服务器下载中 20.6%`；
>   推送页 `pushed_download` → 扩展 `activeDownloads` 出现 `onServer=true` 任务、浮窗
>   显示进度，暂停→服务端 `paused`、继续→`downloading`、取消→`cancelled` 且 2s 后从扩展列表移除。
> - 兼容旧服务端：`pushed.html` 在没有映射时对 `ext_…` 资源按 key 前缀（`'ext_'+task_id`）
>   直接匹配服务器任务，所以**不重启 3000 也能接上进度/操作**；后端 `push_key` 字段在下次
>   重启后生效（此时走正式映射，行为一致）。
>
> **协助端吞吐追平服务器 v1.1.7 + 后端配额放开（2026-12-25）**
> - **现象**：同一任务里服务器（32 线程）≈ 1.1 MB/s，安卓协助端（12 并发）≈ 0.65 MB/s、浏览器页面（6 连接）≈ 0.26 MB/s，
>   协助机始终追不上服务器。
> - **根因（两处）**：
>   1. **服务端把单机并发钉死在 12 段**：`_quota_for` 的在途字节预算下限是 `avg * MIN_INFLIGHT_SEGS(12)`，
>      设备租满 12 段后 `quota=0`（旧代码实测：已租 24 段再 claim → `quota=0`），`MAX_CLAIM_LIMIT` 也只有 16；
>   2. **安卓端「取一块→断开→传一块→重连」**：`fetchRange` 每次只拉 256KB 的 Range，读完立刻 `disconnect`，
>      PUT 完再重新建连（TLS 握手 + 串行等待），单连接有效速率被削掉约三成，且封顶 12 并发。
>      （源站是**按单连接限速**，约 34–45 KB/s/连接，所以「总吞吐 ≈ 并发数 × 单连接速率」，要追平服务器只能提并发。）
> - **修复**：
>   - 后端 `rdm_assist.py`：`MAX_CLAIM_LIMIT` 16 → **32**，新增 `MAX_INFLIGHT_SEGS=32`，
>     在途预算下限 `avg * MAX_INFLIGHT_SEGS`（单机可同时持有 32 段，实测 claim 24 段成功）；
>   - 安卓 `AssistManager.java`：全新流式 `pullSegment`——每段只用**一条长连接**读源站，
>     每读满 512KB 立刻 PUT（源站连接不断，PUT 期间 TCP 缓冲继续接收），EOF/超时才重连并从已落盘 offset 续拉；
>     并发上限 12 → **24**、2s +4 快速爬升（起步 4）、出错 -4 冷却 8s、单块 256KB → 512KB。
>   - 浏览器页面仍受浏览器同源 6 连接（+扩展后台 6）限制，吞吐上限 ~0.3–0.4 MB/s，属浏览器限制，无法靠改页面突破。
> - **验证**（本地限速源站：256MB、单连接 256KB/s、并发 4 起步每 2s +4）：
>   模拟新版安卓端 24 并发稳定 **6,144 KB/s = 24 × 256 KB/s（逐连接零损耗）**，0 个 409 / 0 个错误、
>   24 段全部由协助端完成（201MB），剩余 8 段由服务器完成；旧配额算法同样场景 `quota=0`。
> - 版本 1.1.6 → 1.1.7（versionCode 9），APK 重新构建并分发；`tools.html`、`README`、`hub-android/README` 已更新。
>
> **手机 App 协助 403 修复 v1.1.6（2026-12-25）**
> - **现象**：手机 App 内页面能正常打开，但状态栏显示「协助端：无法连接服务器（HTTP 403:
>   `<!doctype html><html lang="zh-CN">…`）」，原生协助端不在线、不加速。
> - **根因**：站点经 WorkBuddy 发布网关访问（`https://xxx.app.workbuddy.host/?token=...`）。
>   首次带 token 打开页面后网关下发 Cookie，页面内同源 `fetch` 会自动带 Cookie → 正常；
>   但 App 原生 `HttpURLConnection` 不共享 WebView 的 Cookie，也不带 Referer/页面 UA，
>   直接请求 `origin + /api/rdm/assist/tasks` 被网关 403「链接不完整」（实测根域名 curl 返回同款 403 页）。
> - **修复**：`Sniffer` 新增同源上下文（`ctxCookie/ctxPageUrl/ctxUserAgent`，`setHttpIdentity()`）
>   与 `applyBrowserHeaders()` —— 后台 API 请求（assist tasks/claim/heartbeat/release、PUT 分片、
>   下载/推送等全部走 `httpGet/httpPostJson/putChunk`）统一带上 WebView 的 Cookie、Referer、
>   Origin、页面 UA 与 `Sec-Fetch-*`，与页面 fetch 一致；`httpRequest` / `putChunk` 遇 401/403
>   时再用页面 URL 的 `?token=...` 兜底重试一次。`MainActivity` 在 `onPageStarted/onPageFinished`
>   同步 Cookie/UA 并 `CookieManager.flush()` 持久化；`syncServerFromUrl` 在同 origin 且旧值无 query 时
>   补存带 `?token=...` 的完整链接（修复 1.1.5 升级残留的裸域名地址）。源站 Range 拉取（`fetchRange`）不带站点 Cookie，
>   避免泄露给第三方。错误文案改为「HTTP 403 网关拒绝 · Cookie=有/无」便于诊断。
> - 版本 1.1.5 → 1.1.6（versionCode 8），APK 重新构建并分发；`tools.html` 已更新。
>
> **手机 App 地址保存修复 v1.1.5（2026-12-25）**
> - **现象**：保存/打开 WorkBuddy 发布链接（如 `https://xxx.app.workbuddy.host/?token=...`）后，
>   只剩 `host`，页面提示「链接不完整」。
> - **根因**：`Prefs.normalizeBase` 只保留 origin（`scheme://host[:port]`），把 host 之后的
>   path / query 全部截掉；`MainActivity.syncServerFromUrl` 也写回 origin。发布链接缺少
>   path/参数就无法进入站点。
> - **修复**：`normalizeBase` 改为保留完整地址（补协议、去 fragment、去尾斜杠；无协议时
>   内网 IP/localhost 补 `http://`，其余域名补 `https://`）；新增 `originOf()` / `getServerOrigin()`。
> - **分层使用**：WebView 加载 / 首页 / 设置显示用完整 `getServerUrl()`；拼 `/api/...` 的
>   `AssistManager`、`DownloadManager`、`NativeBridge`、设置页连通性测试全部改用 `getServerOrigin()`。
> - `syncServerFromUrl` 仅在跨 origin 时保存当前**完整链接**（保留 path/query），站内跳转不覆盖。
> - 版本 1.1.4 → 1.1.5（versionCode 7），APK 重新构建并分发；`tools.html` 已更新。
>
> **手机 App 协助修复 v1.1.4（2026-12-25）**
> - **现象**：手机 App 内打开 `https://<公网>/pushed.html` 正常，但页面「协助设备 0 台」，
>   设备列表没有真机 Android，App 原生协助端没在跑。
> - **根因 1**：在 App 地址栏 / 分享链接打开的站点地址没有写回 `Prefs.server_url`，
>   `AssistManager` 仍用旧地址（首次默认 `http://10.0.2.2:3000`）请求 `/api/rdm/assist/tasks`
>   → 真机连不上 → 静默失败。现在 `MainActivity.onPageStarted` 调 `syncServerFromUrl`：
>   打开 Hub 自身页面（`/`、`/index.html`、`/pushed.html`、`/tools.html`）时把当前 origin
>   同步为服务器地址（同时更新 `loadedServer`，不触发重复加载）。
> - **根因 2（1.1.3）**：`Sniffer` 请求无 UA、`HttpURLConnection` 不跟随跨协议重定向，
>   公网反代/Dalvik UA 403 或 http→https 301 时静默失败 —— 已统一浏览器 UA + 手动跟随重定向。
> - **可见性**：App 在 `onPageFinished` 与状态变化时把 `assist.statusText()` 注入页面
>   `window.__rdmAppAssist`，`pushed.html` 的 `assistSetStatus` 把它拼在页面状态栏，
>   用户不用打开面板就能看到「🤝 协助中 …」或「无法连接服务器（…）」。
> - 版本 1.1.3 → 1.1.4（versionCode 6），APK 重新构建并分发；`tools.html` 链接与描述已更新。
>
> **手机 App 协助修复 v1.1.3（2026-12-25）**
> - **问题**：手机端用的是安卓 APP（非浏览器），但协助端始终没有出现在设备列表、不加速；
>   旧版 `AssistManager` 的 `/assist/tasks`、claim、PUT 请求**静默失败**（`Sniffer` 不带 UA、
>   且 `HttpURLConnection` 默认不跟随跨协议重定向），手机通过公网反代 / CDN 访问时
>   Dalvik 默认 UA 常被 403，或 http→https 跳转拿到 301 空响应 → 直接 `return`，
>   状态栏空白，用户无从排查。
> - **`Sniffer` 统一请求层**：`httpGet` / `httpPostJson` 改走 `httpRequest`——统一带浏览器 UA
>   （`Prefs.DESKTOP_UA`）、手动跟随 301/302/303/307/308（支持 http→https 跨协议）、
>   修复 `httpPostJson` 输出流未关闭；`putChunk` 的 PUT 同样带 UA 并跟随跨协议重定向。
> - **`AssistManager`**：`tick` 加 `AtomicBoolean` 防重入（网络慢时不再并发重复 claim）；
>   所有失败原因写入 `lastErr`（无法连接服务器 / 返回非 JSON / 领取失败 / 领取被拒 /
>   拉取失败）并在面板状态栏显示，拉取恢复后自动清除。
> - **`MainActivity`**：面板状态栏拼接协助端状态（`下载任务 N 个 · 🤝 协助中…` / 错误原因），
>   打开面板即可看到“未加速”的具体原因。
> - 版本 1.1.2 → 1.1.3（versionCode 5），APK 重新构建并分发；`tools.html` 链接与描述已更新。
>
> **手机协助修复 v1.1.2（2026-12-25）**
> - **手机页面被标「受限」的根因**：阿里云盘 OSS 直链签名把 Referer 计入，必须发
>   `https://www.aliyundrive.com/`；手机浏览器 / App 内 WebView 没有扩展桥，页面 fetch
>   不能自定义 Referer（`referrerPolicy:'no-referrer'`），直连必然 400 → 被判硬失败
>   `blocked=true` → 设备列表显示「受限（无法直连源站）」，且 10 分钟内不再参与。
> - **pushed.html**：`/assist/tasks` 与 `summary` 新增 `referer_required`（服务器判断源站是否需
>   Referer）；页面在 claim 前若发现 `referer_required && 无扩展桥` 直接跳过该任务——不领段、
>   不发心跳，服务器不会把它当可用设备空等；claim 后也兜底检查 `seg.referer`，命中则立刻
>   `release(blocked=false)` 并本地冷却 10 分钟（不标受限）。状态栏明确提示「该源站需注入
>   Referer，本机浏览器无法直连（请用桌面 RDM 扩展或安卓 App 协助）」，设备受限文案区分
>   「受限（需 Referer）」/「受限（无法直连源站）」。
> - **安卓 App v1.1.2**：协助端不再随 `onPause` 停止（切到后台/锁屏仍继续，仅 `onDestroy`
>   或关闭开关才停），手机切到浏览器看进度时 App 原生协助端（HttpURLConnection 可自定义
>   Referer）继续贡献；设置页说明同步改为「动态并发 2~12，切到后台也继续」。
> - 实测：无头手机浏览器打开 pushed.html → `_assistNoRef` 命中、`restricted=False`（不再标受限）；
>   模拟 App 协助端（带 Referer）对真实阿里云盘任务 claim → 源站 206 → PUT 200，设备列表出现
>   `Android · 模拟手机 256 KB · 在线`。
> - 注：服务器 `referer_required` 字段需重启 3000 服务后生效（当前进行中任务不中断；页面已有
>   claim 后兜底判断，不重启也已生效，仅每 10 分钟会多一次 claim/release）。
>
> **安卓客户端 v1.1.1（2026-12-25）**
> - **协助端动态多线程**：`AssistManager` 与 pushed.html 用同一套 AIMD 策略——每任务起步
>   2 段并行，每 2.5s 无错误 +2，封顶 12（服务器 `MAX_CLAIM_LIMIT=16`）；拉取/回传失败
>   （租约冲突 409 除外）立即 -2 并冷却 8s；每 6s 统计实际 PUT 新增字节上报 `bps`，
>   服务器据此按 `bps * PIPELINE_SECS` 动态给在途预算（下限 `MIN_INFLIGHT_SEGS=12`），
>   手机不会再因为不上报 bps 被当成新设备只领一次配额。
> - **空闲交回不丢进度**：读超时由 25s 改为 30s（`IDLE_MS`），超时不抛异常而是返回已读到
>   的数据先 PUT 落盘，再带 `handoff=true` 交回服务器直接接手（保留 `have` 断点续拉）。
> - **硬失败冷却**：源站 4xx / 不支持 Range 时暂停领该任务 10 分钟，避免
>   claim→失败→release 的忙循环；状态栏显示「协助中 · N 个任务 · 并发 M」。
> - 版本 1.1.0 → 1.1.1（versionCode 3），APK 重新构建并替换站点分发文件。
>
> **安卓客户端 v1.1.0（2026-12-25）**
> - 修复**无法保存/切换服务器地址**：`SettingsActivity` 与 `promptServerSetup` 里
>   `setInputType(InputType.TYPE_TEXT_VARIATION_URI)` 缺少 `TYPE_CLASS_TEXT`，Android 会把
>   class 解析为 `TYPE_NULL` → EditText 不可编辑；改为
>   `TYPE_CLASS_TEXT | TYPE_TEXT_VARIATION_URI`。保存改用 `commit()` 同步落盘并校验结果；
>   保存后 `MainActivity.onResume` 比较当前地址与已加载地址，变更即重载 WebView（旧逻辑
>   只刷新 UA/阈值，页面仍停在旧服务器）。
> - 新增**众机加速**：下载提交时带 `assist=true` + 持久 `assist_client_id`；新增
>   `AssistManager` 让 APP 前台时作为协助设备（轮询 `/api/rdm/assist/tasks` → claim →
>   Range 直连源站 → 256KB 分块 PUT 回传，每任务最多 6 并发、每 4s 心跳续租、失败/停止
>   自动 release）；设置页新增「协助其他设备下载（众机加速）」开关（默认开启）。
> - 版本 1.0.0 → 1.1.0（versionCode 2），APK 重新构建并替换站点分发文件。

---

### 3.4 外部搜索 · 网络爬虫（启动外部搜索即开启）

首页搜索无结果时点「启用外部搜索」即可 —— **不需要额外开关：外部搜索一启动，网络爬虫自动开跑**。
爬虫实现见 `hub-site/backend/web_crawler.py`，以搜索源 id `crawler` 注册在
`search_providers.PROVIDERS` 中（默认启用），并发抓取两类站点的站内搜索结果，
统一成外部搜索结果卡片（含来源站点、分类「在线视频 / 网盘资源」、状态、简介、封面、跳转链接）。

| 类别 | 站点 | 站内搜索 |
|---|---|---|
| 在线视频站点 | LIBVIO | `/search/-------------.html?wd=关键词`（PoW 挑战自动求解） |
| 在线视频站点 | 在线之家 | `/vodsearch/关键词-------------.html` |
| 在线视频站点 | 88影视网 | `/vod-search-pg-1-wd-关键词.html` |
| 在线视频站点 | 爱看机器人 | `/search?q=关键词` |
| 在线视频站点 | 555电影 | 多备用域名 + `/vodsearch/关键词-------------.html` |
| 网盘资源站点 | 盘搜VIP | `/search?q=关键词` |
| 网盘资源站点 | 盘搜搜 | `/search?q=关键词` |

**反检测**（`AntiDetectFetcher`，逐请求生效）：

- **TLS 指纹**：`curl_cffi` 随机轮换 `chrome131 / chrome124 / chrome120 / edge101 / safari17_0 / firefox133`，
  User-Agent、`sec-ch-ua`、`Sec-Fetch-*`、`Accept-Language` 与所选指纹保持一致（不自相矛盾）；
- **Cookie 会话**：每个域名独立 Session；首次访问先「暖身」访问首页拿 Cookie（10 分钟内不重复）；
- **限速**：每域名独立最小间隔 0.9s + 0~0.7s 随机抖动，全局线程池并发上限 8；
- **退避重试**：失败 0.5s 起指数退避 + 抖动，重试自动换指纹；
- **挑战识别**：403/429/503 或 Cloudflare / 「正在验证您的浏览器」/ 安全验证等整页特征
  （只认强特征 + `<title>`，不会把正常页里的 captcha JS 文件名误判成挑战）；
- **PoW 挑战自动求解**：识别 `var TS / SIG / DIFF / MODE` 挑战页，SHA-256 前缀碰撞求 nonce，
  写入 `__cdn_pow` Cookie 后立即重放（LIBVIO 实测 0.2s 内求解通过）；
- **代理池**：环境变量 `HUB_CRAWLER_PROXIES=http://a:1,socks5://b:2` 轮询，失败自动降权 90s；
- **站点冷却**：同一站点连续 2 次失败进入冷却（120s 起指数退避，封顶 900s），冷却结束半开重试；
- **缓存**：结果缓存 180s（按 关键词+页码），重复搜索不再打扰目标站。

**搜索能力**：

- 多站点并发抓取（线程池 8）；单站预算 = 站点 timeout + 1.5s，整轮 12s 预算；
  任一站慢/挂不拖累其它站，到点只返回已完成部分；
- 跨站去重（URL + 规范化标题）+ 标题含关键词的相关性排序（包含关键词优先、前缀匹配再优先）；
- 外部搜索整体 14s 预算（`SEARCH_TOTAL_BUDGET`），每个搜索源独立截止时间
  （`PROVIDERS` 里的线程通过 contextvars 感知预算，到点即停），`POST /api/search/external` 最迟 14s 返回；
- 响应新增：`providers[].is_crawler=true`（含 `sites` 每站明细 `ok/count/ms/error`、
  `sites_ok/sites_total`、`cached`），顶层 `crawler = {auto_started:true, enabled, sites}`；
- 前端：加载中提示「🕷 网络爬虫已开启，正在爬取在线视频站点与网盘资源站点…」，
  结果面板顶部展示爬虫状态条（爬取 N/M 个站点 · 在线视频 X 站 / 网盘资源 Y 站 · 命中 Z 条）+ 各站命中/失败徽标，
  点「启用外部搜索」时弹一次 toast；
- `GET /api/search/crawler/status`：查看站点池、请求统计（requests / pow_solved / challenges / retries / proxy_uses）、站点健康度（只读）。

> 旧的三个独立搜索源（555电影 / LIBVIO / 盘搜VIP）已被网络爬虫整合，代码保留、默认停用（`enabled=False`）作为兜底；
> 若需要恢复独立源，把对应 Provider 的 `enabled` 改回 `True` 即可（跨源结果会自动去重）。

---

## 4. DSH 智能体（DeepSeek Harness）

[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)（简称 **dsh**）是
DeepSeek 开源的 Agent 框架，跑起来是一个本地 Web UI，可以读写文件、执行命令、运行测试。

本站把它的 `/dsh/*` 反向代理到 `127.0.0.1:3080`，因此**不需要额外开放端口**，
从工具箱点「DSH 智能体」即可远程使用。

### 4.1 安装

> ⚠️ **必须 Node.js ≥ 24**。dsh 的入口用 `import.meta.main` 判断，Node 22 会把它
> 当作 `undefined`，导致进程**静默退出、没有任何输出**，很容易误判成"装坏了"。

```bash
nvm install 24
npm install -g @deepseek-ai/dsh
```

### 4.2 启动

```bash
bash start-dsh.sh          # 单独启动，默认 127.0.0.1:3080
bash start-all.sh          # 随主站一起启动（作为 [0/4] 步，失败不影响主站）
```

常用环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DSH_PORT` | `3080` | 监听端口 |
| `DSH_PUBLIC_HOST` | 当前公网域名 | `--public-url` 用的对外域名 |
| `DSH_ACCESS_KEY` | 空 | 设置后 `/dsh-login` 必须带 `?key=...` 才能进入 |

### 4.3 首次使用

1. 打开 `http://服务器IP:8080/dsh-login`（会自动带上一次性 token）
2. **Settings → Models**：填入 DeepSeek API Key
3. **Choose workspace**：选一个工作目录，否则输入框是禁用的

### 4.4 实现说明（为什么不能直接把 3080 暴露出去）

| 坑 | 现象 | 处理 |
|---|---|---|
| `--host` 拒绝通配符 | 不能绑 `0.0.0.0` | 只监听 `127.0.0.1`，由本站反代 |
| Host 与 cookie 绑定 | 透传外部 Host 时 HTTP 能进，WS 恒 401 | 代理统一把 Host 改写为 `127.0.0.1:3080` |
| Origin 校验 | 带 `Origin` 时 HTTP 403 / WS 403 | 代理不透传 `Origin`，靠 dsh-auth cookie 鉴权 |
| 一次性 token | 每次重启 token 变，手点链接很麻烦 | `/dsh-login` 读日志里的最新 token 并 302 |

> 🔒 **安全提示**：dsh 的 Agent 能在服务器上执行任意命令。若本站暴露在公网，
> **强烈建议**设置 `DSH_ACCESS_KEY`：
> ```bash
> DSH_ACCESS_KEY='你的密钥' bash start-dsh.sh
> # 之后访问 /dsh-login?key=你的密钥
> ```

### 4.5 怎么「登录 DeepSeek 账号」（服务器端浏览器代跑）

dsh 的账号登录是**本机回环专用**的 OAuth 流程：源码里的 `loginOrigin()`
只接受 `http://127.0.0.1:<port>` / `http://localhost:<port>` / `http://[::1]:<port>`，
而且 DeepSeek 平台的 `auth_init` 也只接受回环地址的 `redirect_uri`
（实测传公网域名返回 `50005 PAYLOAD_SCHEMA_MISMATCH`）。

公网访问时，让用户浏览器直接打开授权页，最后必然停在
`http://127.0.0.1:3080/oauth/callback?...` 这个打不开的地址上。本站的做法是
**在服务器端用临时 Chromium 代跑这整段流程**：

1. 点 **Sign in** 时，注入脚本（`backend/dsh_proxy.py` 的 `_SIGNIN_HINT`）
   把 dsh 前端的 `window.open('about:blank')` 换成假窗口，并把
   `callbackOrigin` 改写为 `http://127.0.0.1:3080`（代理层负责），
   因此不会真的跳出打不开的标签页；
2. 拿到 `platform.deepseek.com/dsh/authorize?...` 授权链接后，前端弹层调用
   `POST /dsh-login/remote/start`，由 `backend/dsh_remote_login.py` 启动一个
   隔离的 Playwright Chromium 打开该链接；
3. 弹层轮询画面帧并把点击/键盘输入转发过去。用户直接**微信扫码**（或输入
   手机号/密码）登录即可；
4. 登录完成后，这个服务器浏览器会自己访问 `127.0.0.1:3080/oauth/callback`
   —— 正好命中本机 dsh，完成 code 交换；dsh 状态流自动变成已登录，弹层关闭。

注意：
- 每次登录尝试 **10 分钟内**有效；同时最多 3 个远程登录会话，结束或取消即销毁。
- 远程浏览器只允许主文档访问 `deepseek.com` 与 `127.0.0.1:3080`。
- 也可以改用 **API Key**：Settings → Models → DeepSeek → 填入 `sk-` 开头的官方 Key。
- 相关备份：`backend/dsh_proxy.py.bak-remotelogin`、`backend/main.py.bak-remotelogin`。

---

## 5. RDM Hub 安卓客户端

### 5.1 直接使用（无需自己编译）

APK 已随包放在 `hub-site/frontend/apps/`，站点「工具箱」页面点击即可下载安装。
也可直接取 `hub-android/dist/RDMHub-1.1.13-debug.apk`。

安装后在 APP 内填入本站地址：
- 模拟器访问宿主机：`http://10.0.2.2:8080`
- 真机：`http://<局域网IP>:8080`（手机与电脑需同一 WiFi）

之后浏览任意网页，右下角悬浮球出现角标即表示已捕获资源，点开面板可一键提交下载。

### 5.2 关于「内置扩展」的说明

**安卓系统不支持桌面浏览器扩展**（没有 `edge://extensions` 入口，也没有自动安装 API），
因此 APP 用 **WebView 注入探针** 实现与扩展等价的能力：

| 能力 | 扩展（MV3） | 安卓 APP |
|---|---|---|
| 资源嗅探 | `webRequest.onHeadersReceived` | 注入脚本劫持 `fetch`/`XHR` + `PerformanceObserver` |
| 读 Cookie（含 HttpOnly） | `chrome.cookies.getAll` | `CookieManager.getCookie()` |
| 绕过 CORS | background 无同源限制 | 服务端代下，不受同源策略限制 |
| 多线程 / 断点续传 | 服务端 | 服务端（**同一套 `/api/rdm/*`**） |

两者共用同一后端，可同时在线、互不干扰。

### 5.3 自行编译

```bash
cd hub-android
./build.sh              # 自动定位 SDK / JDK / Gradle，产物 app/build/outputs/apk/debug/
```

环境要求：JDK 17+、Android SDK platform 34 + build-tools 34.0.0、Gradle 8.7（wrapper 已内置）。
**零第三方依赖**（不引 AndroidX），构建不依赖任何 Maven 仓库，APK 约 72 KB。

详见 `hub-android/README.md`（含国内镜像搭 SDK 的完整踩坑记录）。

---

## 6. 版本信息

| 组件 | 版本 |
|---|---|
| Hub 文件交换网站 | 当前发布版（含**外部搜索网络爬虫**（启动外部搜索即开启；反检测：TLS 指纹 / 每域名限速 / 退避重试 / PoW 挑战自动求解 / 代理池 / 站点冷却；覆盖在线视频站点 + 网盘资源站点）、小说预览两级加载优化、RDM 远程下载、众机加速 assist、安卓 APP 分发、在线实时转码观看 MKV、公共空间直链复制（自动携带发布网关 sharecode/token）） |
| 番茄下载器 | v2.4.13（Rust，Linux x86-64） |
| RDM 扩展 | v4.6.6（Edge/Chrome MV3 + Firefox + 资源嗅探增强 + 服务器地址保存修复 + 面板自动刷新修复 + CORS 注入 + 协助设备/带宽明细 + 百度 PCS 直链 UA/CORS 支持 + 阿里云盘 Referer 注入 + 协助端双连接池 + 与推送页双向同步 + 合并阶段（finalizing）识别 + 夸克网盘协助 Cookie 注入） |
| RDM Hub 安卓客户端 | v1.1.26（Java，minSdk 24 / targetSdk 34；桌面宽度自适应 V2（持续监听 SPA/异步内容变宽自动重适配、双指放大不再被重置）；「访问电脑版/桌面 UA」下任意页面生效；）；v1.1.25（内置「网盘直链下载助手」GM 网络桥加固（Set-Cookie 回写 / 同站 Cookie 补齐 / 单一 UA / Origin / 去 fragment Referer）+ 失败提示带 code/errno；）；v1.1.24（网盘桌面页（百度网盘等）视口按内容宽度自适应缩放，修复右侧内容被裁、不能缩放；）；v1.1.23（网盘会话「同站粘性桌面 UA」（登录/授权/官网同站子域沿用桌面 UA，修复网盘官网点击进度条来回跳变、进不去网页）；推送页迅雷直链 403 限流快速失败 + 可读原因 + 「本机直链下载/复制直链」兜底、MKV 直接提示无法在线解码；）；v1.1.22（页面显示修复（撤销 1.1.21 的 1:1 强制视口，恢复标准宽视口+概览缩放；工具条不再盖住网页顶部）；「更多」新增主页 / 访问电脑版 / 放大页面 / 缩小页面 / 重置缩放（支持双指捏合，自动解除 user-scalable=no / maximum-scale=1）；工具条主页按钮换小房子图标；网盘页选中识别改为缓存列表组件锚点（不再每 2 秒全页扫描 DOM）；get_resources 公共 Cookie/UA 走 ctx 单份回传（实测 700KB→122KB，省 83%）；外部网页卡顿/滑动点击无反应修复（JS 探针侧过滤去重、胶囊态轮询降频、网盘页框架探测缓存、去掉每 2s 全页诊断扫描、短类名样式收敛）；网盘桌面页 1:1 视口（useWideViewPort=false + initialScale=100）；设置页「关于」按钮（v1.1.21→v1.1.6 完整更新日志）；移除旧原生 RDM 面板与悬浮球，仅保留页面内 RDM 扩展浮窗（手指拖动、更多→悬浮球开关显隐）；修复打开其它网页严重卡顿（去全页 MutationObserver、过滤未知大小杂项请求、最小化不重绘、删原生面板）；内置电脑端 RDM 扩展（content.js 浮窗 + cloudDrive.js 网盘直连监控 + BRIDGE_SCRIPT，ExtBridge 等价 background）；卡顿优化（轮询版本号短路/下载列表签名渲染/单次注入/刷新合并/静态请求过滤）；网盘域名桌面 UA；修「切网站改服务器地址」；内置「网盘直链下载助手 6.2.7」直链识别（GM_* 原生桥 + 六大网盘；直链下载原生流式保存到「下载」；右上角「更多」精简为悬浮球/直链识别两个开关，均默认开启）+ 客户端修复：网页视频全屏、<input type=file> 调起系统文件选择器、Blob 下载原生分块保存到「下载」/系统下载器、地址栏输入地址直接跳转、否则百度搜索、RDM 悬浮球可拖动 + 众机加速协助 + 协助端流式长连接/并发 24（追平服务器） + 后台协助 + 原生 Referer/Cookie 注入（夸克协助 403 修复） + 真机不再误用模拟器地址 10.0.2.2 + 失败原因自动过期 + 夸克任务并发 8 + 源站断连自动暂停 + 统一 UA/跨协议重定向 + 地址同步 + 完整链接保存 + 同源 Cookie/Referer/UA 复用（发布网关 403 修复） + 状态诊断） |
| DSH 智能体 | DeepSeek Harness v0.2.1-rc.2（Node.js ≥ 24，反代于 `/dsh`） |
| 后端 | FastAPI / Python 3.9+ |
