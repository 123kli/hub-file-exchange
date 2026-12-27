"""
RDM - Remote Download Manager  |  服务端下载模块 v2.0
=====================================================
仿 IDM 核心机制:
  1. Range 多线程并发下载（默认 8 线程，可配置）
  2. Cookie / Referer / UA 完整透传
  3. 自定义请求头注入
  4. Range 断点续传（暂停→恢复）
  5. 实时速率 / 进度 / ETA
  6. 下载完成自动入库
"""

import os, json, uuid, asyncio, aiofiles, time, math
from pathlib import Path
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
import aiohttp
import aiosqlite

from backend import rdm_assist as _assist
from backend import rdm_bwprobe as _bwprobe

router = APIRouter(prefix="/api/rdm", tags=["rdm"])

BASE_DIR = Path(__file__).parent.parent
# 运行数据目录（与 main.py 一致：可用 HUB_DATA_DIR 指到独立数据盘）
DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or BASE_DIR).expanduser()
DOWNLOAD_DIR = DATA_DIR / "rdm_downloads"
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "data.db"

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

SPEED_WINDOW = 10  # 速度采样滑动窗口（秒），越大 ETA 越稳定
DEFAULT_THREADS = 8
MIN_SEGMENT_SIZE = 512 * 1024  # 最小分段 512KB

# ── 优化参数 ─────────────────────────────────────────
CHUNK_SMALL = 1024 * 1024      # 小文件/小片段 chunk (1MB)
CHUNK_LARGE = 8 * 1024 * 1024  # 大文件 chunk (8MB, 减少每chunk网络开销)
SMALL_FILE_THRESHOLD = 10 * 1024 * 1024       # <10MB 小文件
STREAM_SEG_HEAD_CONCURRENCY = 20  # HLS TS HEAD 探测并发
MAX_RANGE_THREADS = 32          # Range 多线程上限（云盘限速场景需更多连接）
MAX_HLS_CONCURRENCY = 16        # HLS 并发上限（沙箱适配）
FALLBACK_LARGE_FILE_SIZE = 500 * 1024 * 1024  # 扩展端大小未知时，视频/音频文件的兜底估值 500MB

# ★ 众机加速带宽门控：任务开头的“链接运行带宽”测量窗口
ASSIST_BW_WARMUP_SECS = 6.0       # 至少测这么久（期间服务器独占下载，不让设备领取）
ASSIST_BW_WARMUP_MAX_SECS = 14.0  # 数据太少（慢链）最多等到这么久
ASSIST_BW_MIN_BYTES = 2 * 1024 * 1024  # 窗口内至少下载 2MB 才认为采样有效


def _estimate_fallback_size(task) -> int:
    """当扩展端 content_length=0 且 HEAD 失败时，根据文件名/类型估算大小"""
    name = (task.filename or task.url or '').lower()
    # ★ URL 参数兜底：迅雷等 CDN 用 f= 传精确文件大小（优先级最高）
    import re as _re
    m = _re.search(r'[?&]f=(\d+)', task.url)
    if m:
        size = int(m.group(1))
        if size > 0:
            return max(size, 1024 * 1024)  # 至少 1MB
    video_exts = ('.mp4', '.mkv', '.webm', '.avi', '.mov', '.ts', '.m3u8', '.flv', '.wmv')
    audio_exts = ('.mp3', '.m4a', '.flac', '.wav', '.aac', '.ogg')
    archive_exts = ('.zip', '.rar', '.7z', '.tar', '.gz')
    doc_exts = ('.pdf', '.doc', '.docx', '.xlsx', '.pptx')
    if any(name.endswith(e) for e in video_exts + ('.m3u8',)):
        return FALLBACK_LARGE_FILE_SIZE  # 视频兜底 500MB
    if any(name.endswith(e) for e in audio_exts):
        return 50 * 1024 * 1024  # 音频兜底 50MB
    if any(name.endswith(e) for e in archive_exts):
        return 100 * 1024 * 1024  # 压缩包兜底 100MB
    return 20 * 1024 * 1024  # 其他文件兜底 20MB


class DownloadRequest(BaseModel):
    url: str
    filename: str
    cookies: str = ""
    referer: str = ""
    user_agent: str = ""
    content_type: str = ""
    content_length: int = 0
    task_id: str = ""
    custom_headers: dict = {}
    redirect_chain: list = []       # 302 跳转链
    assist: bool = False            # ★ 众机加速：允许在线设备分担 Range 分段
    assist_client_id: str = ""      # 发起者的客户端 ID（提前注册为在线协助者）
    auto_submit: bool = False       # 扩展自动提交标记
    threads: int = 0                # ★ 指定线程数(0=自适应)，用于 A/B 测试
    rate_limit: float = 0           # ★ 限速 bytes/s (0=不限)，任务级令牌桶
    push_key: str = ""              # ★ 扩展“确认下载”时把该任务挂到推送页的资源 key（pushed_resources/pushed_task_mapping）


class M4sPairRequest(BaseModel):
    """m4s 配对下载请求：两个文件 → ffmpeg 合并 → mp4"""
    url1: str
    url2: str
    filename1: str = ""
    filename2: str = ""
    referer: str = ""
    user_agent: str = ""
    output_filename: str = "merged"
    task_id: str = ""  # 用于进度追踪


class DynamicLimiter:
    """动态并发限流器：AIMD 可在运行中调整允许的并发数。
    asyncio.Semaphore 无法动态修改 value，此实现用 Condition 实现。"""

    def __init__(self, initial: int = 4):
        self.limit = max(1, initial)
        self._active = 0
        self._cond = asyncio.Condition()

    async def __aenter__(self):
        async with self._cond:
            while self._active >= self.limit:
                await self._cond.wait()
            self._active += 1
        return self

    async def __aexit__(self, *args):
        async with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify()

    async def set_limit(self, n: int):
        """AIMD 动态调整并发上限（async 版本，由调用方 await）"""
        async with self._cond:
            self.limit = max(1, int(n))
            self._cond.notify_all()


class RdmTask:
    """下载任务状态机"""

    def __init__(self, req: DownloadRequest):
        self.task_id = req.task_id
        self.url = req.url
        self.filename = req.filename
        self.cookies = req.cookies
        self.referer = req.referer
        self.user_agent = req.user_agent or \
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        self.content_type = req.content_type
        self.content_length = req.content_length
        self.custom_headers = req.custom_headers or {}
        self.redirect_chain = req.redirect_chain or []

        self.status = "pending"
        self.error: Optional[str] = None
        self.create_time = time.time()

        self.downloaded = 0
        self.total_size = req.content_length or 0
        self.progress = 0.0

        self.speed = 0.0
        self.eta = 0.0
        self.threads_active = DEFAULT_THREADS
        self._speed_samples: list[tuple[float, int]] = []

        self.file_path: Optional[Path] = None
        self.file_id: Optional[str] = None

        self._cancel_flag = False
        self._pause_flag = False
        self._resume_pos = 0

        # ★ 限速令牌桶（rate_limit bytes/s, 0=不限速）
        self.rate_limit = getattr(req, 'rate_limit', 0) or 0
        self._bucket_bytes = 0.0
        self._bucket_time = time.time()
        self._bucket_lock = None  # 惰性创建 asyncio.Lock

        # 多线程段进度
        self._segment_progress: list[int] = []
        self._segment_count = 0

        # ★ 合并阶段（status='finalizing'）进度：已写入字节 / 待合并总字节
        self.merge_done = 0
        self.merge_total = 0

        # ★ 众机加速（多设备分担 Range 分段）：租约表 + 客户端心跳
        self.assist_enabled = bool(getattr(req, "assist", False))
        self.assist_segments: list = []
        self.assist_clients: dict = {}
        self.assist_plan: str = ""
        self.assist_lock = None
        # ★ 带宽门控：仅当服务器入口带宽 > 链接运行最大带宽时才启用众机加速
        self.assist_gate = "on"          # pending(测速中) / on(启用) / off(不启用)
        self.assist_gate_reason = ""
        self.assist_link_bps = 0         # 本任务实测链接最大带宽
        self.assist_server_max_bps = 0   # 服务器入口带宽（探测值）
        if self.assist_enabled and getattr(req, "assist_client_id", ""):
            self.assist_clients[req.assist_client_id] = time.time()

        self._skip_save_db = False  # 标记为中间文件(m4s子任务)，跳过入库

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id, "url": self.url, "filename": self.filename,
            "status": self.status, "error": self.error,
            "downloaded": self.downloaded, "total_size": self.total_size,
            "progress": round(self.progress, 2), "speed": round(self.speed, 1),
            "eta": round(self.eta, 0), "content_type": self.content_type,
            "file_id": self.file_id, "threads": self.threads_active,
            "merge_progress": (round(self.merge_done * 100.0 / self.merge_total, 1) if self.merge_total > 0 else 0),
            "merge_done": self.merge_done, "merge_total": self.merge_total,
            "assist": _assist.summary(self),
        }

    def add_speed_sample(self, bytes_delta: int):
        now = time.time()
        self._speed_samples.append((now, bytes_delta))
        cutoff = now - SPEED_WINDOW
        self._speed_samples = [(t, b) for t, b in self._speed_samples if t > cutoff]
        if self._speed_samples:
            elapsed = now - self._speed_samples[0][0]
            self.speed = sum(b for _, b in self._speed_samples) / max(elapsed, 1.0)
        self.eta = (self.total_size - self.downloaded) / self.speed if self.speed > 0 and self.total_size > 0 else 0


tasks: dict[str, RdmTask] = {}
_session: Optional[aiohttp.ClientSession] = None


def sanitize_filename(name: str) -> str:
    import unicodedata
    allowed_special = set("._- ()（）#&@[]")
    result = []
    for c in name:
        if c in allowed_special or unicodedata.category(c).startswith(('L', 'N')):
            result.append(c)
        else:
            result.append('_')
    return "".join(result).strip() or "rdm_download"


async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=600)
        # ★ 优化连接池：每主机上限放到 96（与任务专用池一致，避免高并发下载排队超时）
        connector = aiohttp.TCPConnector(
            limit=256, limit_per_host=96,
            keepalive_timeout=120,
            enable_cleanup_closed=True,
        )
        _session = aiohttp.ClientSession(connector=connector, timeout=timeout,
                                         cookie_jar=_NoBaiduCookieJar())
    return _session


# ═══════════════════ 云盘检测 ═══════════════════

CLOUD_DRIVE_DOMAINS = (
    "aliyundrive.cloud", "aliyundrive.com", "aliyundrive.net", "alibabacloud.com",
    "baidupcs.com", "baidu.com",
    "115.com",
    "quark.cn", "quark.net",
    "xinzhucloud.com", "ctfile.com",
    "weiyun.com", "qq.com",
    "kuaipan.cn",
    "pan.baidu.com",
    "xunlei.com",                  # 迅雷/迅雷网盘/VOD CDN
    "lixian.xunlei.com",
)


def _is_cloud_drive_url(url: str) -> bool:
    """检测是否为网盘直链（单连接限速场景，需要更多线程）"""
    from urllib.parse import urlparse
    try:
        domain = urlparse(url).netloc.lower()
        for cd in CLOUD_DRIVE_DOMAINS:
            if cd in domain:
                return True
        return False
    except Exception:
        return False


def _is_aliyun_drive_url(url: str) -> bool:
    """阿里云盘 OSS 直链（按单连接限速 ~30-45KB/s，需要高并发铺开，实测 32 并发≈1MB/s）。"""
    try:
        from urllib.parse import urlparse
        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        return False
    return ("aliyundrive" in host) or ("alipan" in host)


def _is_xunlei_cdn(url: str) -> bool:
    """迅雷云盘 xdrive / lixian CDN 直链。

    这类 CDN 对单个 IP 有连接/频率风控：超限时返回 403 + 响应头 `X-Xos-Err-Desc: 11`
    （间歇限流，冷却后恢复；`X-Xos-Err-Desc: 12/4` 多为 UA/请求头校验）。
    因此 403 不能当成「永久失败 / 不支持 Range」，要退避重试并压低并发。
    """
    try:
        from urllib.parse import urlparse
        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        return False
    u = (url or "").lower()
    return ("lixian.xunlei.com" in host) or host.endswith("xunlei.com") or ("pk=xdrive" in u)


def _xos_err_desc(resp) -> str:
    """取迅雷 CDN 的 403 原因码（X-Xos-Err-Desc），无则返回空串。"""
    try:
        return str(resp.headers.get("X-Xos-Err-Desc", "") or "")
    except Exception:
        return ""


def _calc_download_params(file_size: int, is_hls: bool = False,
                          is_fallback: bool = False,
                          is_cloud_drive: bool = False) -> dict:
    """
    根据文件类型和大小计算最优下载参数
    返回: {threads, chunk_size, seg_size, strategy}
    - 网盘直链: 用多连接对抗单连接限速，线程数翻倍
    - 普通链接: 保守分配，避免连接浪费
    - is_fallback: 大小是估算值而非精确值，适度增加线程
    """
    if is_hls:
        return {"chunk_size": CHUNK_SMALL, "strategy": "hls",
                "max_concurrency": MAX_HLS_CONCURRENCY}
    # 网盘直链：用更多线程对抗单连接限速
    if is_cloud_drive:
        extra = 4 if is_fallback else 0
        if file_size < SMALL_FILE_THRESHOLD:
            return {"threads": min(8, MAX_RANGE_THREADS), "chunk_size": CHUNK_SMALL,
                    "seg_size": max(256*1024, file_size // 8), "strategy": "multi"}
        if file_size < 50 * 1024 * 1024:
            return {"threads": min(12 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_SMALL,
                    "seg_size": 512*1024, "strategy": "multi"}
        if file_size < 200 * 1024 * 1024:
            return {"threads": min(16 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_LARGE,
                    "seg_size": 1024*1024, "strategy": "multi"}
        if file_size < 500 * 1024 * 1024:
            return {"threads": min(20 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_LARGE,
                    "seg_size": 2*1024*1024, "strategy": "multi"}
        if file_size < 1024 * 1024 * 1024:
            return {"threads": min(24 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_LARGE,
                    "seg_size": 4*1024*1024, "strategy": "multi"}
        return {"threads": MAX_RANGE_THREADS, "chunk_size": CHUNK_LARGE,
                "seg_size": 4*1024*1024, "strategy": "multi"}
    # 普通链接：按连接限速的 CDN 上小文件多连接收益最大，不再对 1-10MB 压成单线程
    extra = 2 if is_fallback else 0
    if file_size < 1024 * 1024:
        return {"threads": 1, "chunk_size": CHUNK_SMALL, "seg_size": file_size,
                "strategy": "single"}
    if file_size < SMALL_FILE_THRESHOLD:
        return {"threads": min(6 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_SMALL,
                "seg_size": 512*1024, "strategy": "multi"}
    if file_size < 50 * 1024 * 1024:
        return {"threads": min(8 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_SMALL,
                "seg_size": 512*1024, "strategy": "multi"}
    if file_size < 200 * 1024 * 1024:
        return {"threads": min(12 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_LARGE,
                "seg_size": 1024*1024, "strategy": "multi"}
    if file_size < 500 * 1024 * 1024:
        return {"threads": min(16 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_LARGE,
                "seg_size": 2*1024*1024, "strategy": "multi"}
    if file_size < 1024 * 1024 * 1024:
        return {"threads": min(20 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_LARGE,
                "seg_size": 4*1024*1024, "strategy": "multi"}
    # >= 1GB → 保守初始 24（AIMD 会自适应攀升到 32）
    if file_size < 5 * 1024 * 1024 * 1024:
        return {"threads": min(24 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_LARGE,
                "seg_size": 6*1024*1024, "strategy": "multi"}
    # >= 5GB
    return {"threads": min(28 + extra, MAX_RANGE_THREADS), "chunk_size": CHUNK_LARGE,
            "seg_size": 8*1024*1024, "strategy": "multi"}


async def _save_to_db(task: RdmTask):
    if task._skip_save_db:
        return
    if not task.file_path or not task.file_path.exists():
        return
    try:
        file_size = task.file_path.stat().st_size
        file_id = uuid.uuid4().hex[:12]
        ext = task.file_path.suffix.lower()
        safe_name = f"{file_id}_{sanitize_filename(task.filename)}"
        cat_map = {
            '.mp4':'视频','.mkv':'视频','.webm':'视频','.avi':'视频','.mov':'视频',
            '.ts':'视频','.m3u8':'视频','.m4v':'视频','.flv':'视频',
            '.mp3':'音频','.m4a':'音频','.ogg':'音频','.wav':'音频','.flac':'音频','.aac':'音频',
            '.jpg':'图片','.jpeg':'图片','.png':'图片','.gif':'图片','.webp':'图片','.bmp':'图片',
            '.zip':'文档','.rar':'文档','.7z':'文档','.tar':'文档','.gz':'文档',
            '.pdf':'文档','.doc':'文档','.docx':'文档','.xls':'文档','.xlsx':'文档',
            '.exe':'文档','.apk':'文档','.msi':'文档','.dmg':'文档',
        }
        category = cat_map.get(ext, '文档')
        mime_map = {'.mp4':'video/mp4','.mkv':'video/x-matroska','.webm':'video/webm',
                    '.mp3':'audio/mpeg','.flac':'audio/flac',
                    '.pdf':'application/pdf','.zip':'application/zip'}
        mime_type = task.content_type or mime_map.get(ext, 'application/octet-stream')

        # ★ 移动文件到 uploads/ 目录（下载 API 查找路径），并删除 rdm_downloads/ 源文件
        target_path = UPLOAD_DIR / safe_name
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.move(str(task.file_path), str(target_path))

        db = await aiosqlite.connect(str(DB_PATH), timeout=10)
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            """INSERT INTO files (id, filename, original_name, category, file_size, actual_size,
               mime_type, upload_time, is_public, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (file_id, safe_name, task.filename, category,
             file_size, file_size, mime_type, datetime.now().isoformat(), 1, 'complete'))
        await db.commit(); await db.close()
        task.file_id = file_id
        task.file_path = target_path
        print(f"[RDM] 入库: {file_id} | {task.filename} | {file_size} bytes → uploads/{safe_name}")
    except Exception as e:
        print(f"[RDM] 入库失败: {e}")


_BAIDU_PCS_UA = "pan.baidu.com"


def _is_baidu_pcs(url: str) -> bool:
    """是否为百度网盘 PCS 直链域名（d.pcs.baidu.com / *.baidupcs.com）。"""
    try:
        from urllib.parse import urlparse
        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        return False
    return host == "pcs.baidu.com" or host.endswith(".pcs.baidu.com") or \
        host == "baidupcs.com" or host.endswith(".baidupcs.com")


def _apply_domain_headers(url: str, headers: dict) -> None:
    """按源站强制修正请求头（不改 URL / 参数）。

    ★ 百度网盘 PCS 直链：必须 `User-Agent: pan.baidu.com`，用浏览器 UA 会被判定
      “user is not authorized, hitcode:119”(31326) → 403（扩展上报的是浏览器 UA，
      直接透传必然失败）。同时改回 pan.baidu.com 的 Referer，并去掉浏览器专属头。
    """
    if not _is_baidu_pcs(url):
        return
    headers["User-Agent"] = _BAIDU_PCS_UA
    headers["Referer"] = "https://pan.baidu.com/"
    # ★ 百度 PCS 的 CDN 不接受压缩协商：带 Accept-Encoding: gzip/deflate/br 的 GET
    #   （含 Range）直接返回 405 Not Allowed。aiohttp 默认会自动加该头，必须显式置为 identity。
    headers["Accept-Encoding"] = "identity"
    # ★ 不能带 Cookie：直链 302 会下发 BAIDUID，后续请求若带上它会被 openresty 判 405。
    #   扩展上报的 pan.baidu.com Cookie（BDUSS 等）同理，一律不带。
    headers.pop("Cookie", None)
    headers.pop("Origin", None)
    for k in ("sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
              "Sec-Fetch-Dest", "Sec-Fetch-Mode", "Sec-Fetch-Site"):
        headers.pop(k, None)


class _NoBaiduCookieJar(aiohttp.CookieJar):
    """CookieJar 子类：对百度 PCS 域名完全丢弃 Cookie，其余站点保持默认行为。

    百度直链首次访问会 302 到 bjbgp0x.baidupcs.com 并下发 BAIDUID；该 Cookie 一旦被
    CookieJar 收下，同一会话后续对 d.pcs.baidu.com 的 Range 请求就会带上它，
    被 openresty 直接返回 405 Not Allowed —— 表现为“多线程分段全部 405、单线程也 405”。
    用 Dummy 行为会破坏其他站点依赖的 Cookie，因此只对百度 PCS 精准屏蔽。
    """
    _BAIDU_HOSTS = ("pcs.baidu.com", "baidupcs.com")

    @staticmethod
    def _is_baidu(host: str) -> bool:
        host = (host or "").lower()
        return any(host == h or host.endswith("." + h) for h in _NoBaiduCookieJar._BAIDU_HOSTS)

    def update_cookies(self, cookies, response_url=None, *args, **kwargs):
        if response_url is None:
            from yarl import URL
            response_url = URL("")
        host = getattr(response_url, "host", "") or ""
        if self._is_baidu(host):
            return
        return super().update_cookies(cookies, response_url, *args, **kwargs)

    def filter_cookies(self, request_url=None, *args, **kwargs):
        if request_url is None:
            from yarl import URL
            request_url = URL("")
        host = getattr(request_url, "host", "") or ""
        if self._is_baidu(host):
            from http.cookies import SimpleCookie
            return SimpleCookie()
        return super().filter_cookies(request_url, *args, **kwargs)


def _build_headers(task: RdmTask, extra_range: str = None, extra: dict = None) -> dict:
    # ★ 默认浏览器 UA：Xunlei 等 CDN 校验 UA，缺失/空 UA 直接 403(x-xos-err-desc:12)
    _ua = (task.user_agent or "").strip() or (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    h = {
        "User-Agent": _ua,
        "Accept": "*/*",
        # ★ 浏览器专属头：Xunlei 等 CDN 校验 sec-ch-ua / Sec-Fetch-* 缺失即拒绝(403)
        "Sec-Fetch-Dest": "video",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Site": "cross-site",
        "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }
    if task.cookies:         h["Cookie"] = task.cookies
    # ★ 自动补齐 Referer：从 URL 提取 scheme://host/
    if not task.referer:
        try:
            p = urlparse(task.url)
            task.referer = f"{p.scheme}://{p.netloc}/"
            h["Referer"] = task.referer
        except Exception:
            pass
    elif task.referer:
        h["Referer"] = task.referer
    # ★ OSS/CDN 防盗链：阿里云盘 OSS 签名要求 Referer 精确匹配
    #   - 必须带尾斜杠: https://www.aliyundrive.com/ ✅
    #   - 不带尾斜杠:    https://www.aliyundrive.com ❌ (SignatureDoesNotMatch)
    #   - details.initiator 返回的是无斜杠版本，需强制补全
    referer_used = task.referer or ''
    try:
        from urllib.parse import urlparse
        domain = urlparse(task.url).hostname or ''
        if 'aliyundrive' in domain or 'alipan' in domain:
            if not referer_used or 'aliyundrive.com' not in referer_used:
                referer_used = 'https://www.aliyundrive.com/'
            else:
                # 确保 Referer 带尾斜杠
                if referer_used.rstrip('/') == 'https://www.aliyundrive.com':
                    referer_used = 'https://www.aliyundrive.com/'
            h["Referer"] = referer_used
            h["Origin"] = 'https://www.aliyundrive.com'
    except Exception:
        pass
    # 从 Referer 推导 Origin（非 aliyundrive 域名的兜底）
    if task.referer and 'Origin' not in h:
        try:
            from urllib.parse import urlparse
            p = urlparse(task.referer)
            h["Origin"] = f"{p.scheme}://{p.netloc}"
        except Exception:
            pass
    if extra_range:          h["Range"] = extra_range
    if task.custom_headers:  h.update(task.custom_headers)
    if extra:                h.update(extra)
    # ★ 源站强校验头（百度网盘 PCS 等）最后统一覆盖
    _apply_domain_headers(task.url, h)
    return h


# ═══════════════════ 多线程 Range 下载 ═══════════════════

async def _throttle(task: RdmTask, bytes_needed: int):
    """严格限速令牌桶：在读取 socket 之前门控，TCP 背压让 CDN 只能按限速值投递"""
    if task.rate_limit <= 0:
        return
    if task._bucket_lock is None:
        task._bucket_lock = asyncio.Lock()
    async with task._bucket_lock:
        while True:
            now = time.time()
            task._bucket_bytes += (now - task._bucket_time) * task.rate_limit
            task._bucket_time = now
            if task._bucket_bytes >= bytes_needed:
                task._bucket_bytes -= bytes_needed
                return
            wait = (bytes_needed - task._bucket_bytes) / task.rate_limit
            await asyncio.sleep(min(wait, 0.25))  # 分片等待，允许 bucket 持续补充


async def _download_segment(task: RdmTask, seg_idx: int, start: int, end: int,
                            seg_file: Path, progress_list: list, chunk_size: int = CHUNK_LARGE,
                            session: aiohttp.ClientSession = None, skip: int = 0):
    """下载一个分段到临时文件（内置重试：瞬时错误自动恢复，4xx永久失败快速放弃）
    ★ session 由调用方传入任务专用连接池（避免共享 session 被播放/预览坏连接污染）
    ★ skip：文件前 skip 字节已由协助端落盘/服务器上次写过（众机加速断点接力），
      只请求剩余区间并从 skip 处续写，不整段重下。"""
    if task._cancel_flag or task._pause_flag:
        return

    total_size = (end - start) if end else 0
    if skip > 0:
        try:
            disk = seg_file.stat().st_size if seg_file.exists() else 0
        except Exception:
            disk = 0
        skip = max(0, min(int(skip), int(disk), total_size))
    # ★ 已经全部落盘 → 无需再请求
    if total_size > 0 and skip >= total_size:
        progress_list[seg_idx] = total_size
        return
    seg_size = total_size - skip

    # ★ 分段级重试：瞬时 5xx/网络抖动 → 重试 ≤3 次；4xx(除408) → 一次即放弃
    for attempt in range(3):
        if task._cancel_flag or task._pause_flag:
            return
        downloaded = 0
        try:
            headers = _build_headers(task, extra_range=f"bytes={start + skip}-{end - 1}" if end else f"bytes={start + skip}-")
            # ★ 局部超时覆盖：段下载 sock_read=180s（快失败，快重试）
            seg_timeout = aiohttp.ClientTimeout(total=900, connect=20, sock_read=180)
            if session is None:
                session = await _get_session()
            async with session.get(task.url, headers=headers, timeout=seg_timeout) as resp:
                if resp.status not in (200, 206):
                    code = resp.status
                    # 503/502/429 → 瞬时错误，重试
                    if code in (429, 502, 503, 504):
                        raise Exception(f"Segment {seg_idx} HTTP {code} (retry)")
                    # ★ 迅雷 xdrive CDN：403 是间歇限流信号（X-Xos-Err-Desc:11），
                    #   重试而非永久放弃（否则 3 段失败即触发批量放弃整单）
                    if code == 403 and ("pk=xdrive" in task.url or "xunlei.com" in task.url):
                        raise Exception(f"Segment {seg_idx} HTTP 403 (retry)")
                    # 4xx → 永久失败
                    raise Exception(f"Segment {seg_idx} HTTP {code} (permanent)")

                # ★ skip>0 时保留已落盘前缀（r+b 不截断），只从 skip 续写
                f = await aiofiles.open(seg_file, "r+b" if skip > 0 else "wb")
                try:
                    if skip > 0:
                        await f.seek(skip)
                    # ★ 严格限速：令牌门控每次小读（256KB），TCP 背压让 CDN 投递受限
                    READ_SIZE = 256 * 1024
                    if task.rate_limit and task.rate_limit > 0:
                        while True:
                            if task._cancel_flag or task._pause_flag:
                                break
                            remaining = seg_size - downloaded
                            if remaining <= 0:
                                break
                            await _throttle(task, min(READ_SIZE, remaining))  # ★ 读前门控
                            chunk = await resp.content.read(min(READ_SIZE, remaining))
                            if not chunk:
                                break
                            await f.write(chunk)
                            downloaded += len(chunk)
                            progress_list[seg_idx] = skip + downloaded
                    else:
                        async for chunk in resp.content.iter_chunked(chunk_size):
                            if task._cancel_flag or task._pause_flag:
                                break
                            remaining = seg_size - downloaded
                            if remaining <= 0:
                                break
                            if len(chunk) > remaining:
                                chunk = chunk[:remaining]
                            await f.write(chunk)
                            downloaded += len(chunk)
                            progress_list[seg_idx] = skip + downloaded
                finally:
                    try: await f.close()
                    except: pass
            # 成功 → 退出重试
            if downloaded > 0 or seg_size == 0:
                return
        except Exception as e:
            err_msg = str(e)
            # ★ 临时调试：打印实际段错误
            print(f"[RDM seg] seg{seg_idx} attempt{attempt} err={err_msg[:120]}", flush=True)
            # 判断是否值得重试
            # ★ (permanent) 标记才放弃；403/404 文本已在上游分类（迅雷403→retry）
            if "(permanent)" in err_msg:
                progress_list[seg_idx] = -1
                return  # 永久失败，不重试
            if attempt < 2:  # 重试 0 和 1，共 3 次尝试
                # ★ 503 限速：冷却更久（3s/6s）让 CDN 恢复，避免同突发重试继续命中限速
                if "503" in err_msg or "429" in err_msg:
                    await asyncio.sleep(3.0 * (attempt + 1))
                elif "403" in err_msg and ("pk=xdrive" in task.url or "xunlei.com" in task.url):
                    # ★ 迅雷403（X-Xos-Err-Desc:11）：CDN 间歇限流，4s/8s 更长冷却重试
                    await asyncio.sleep(4.0 * (attempt + 1))
                else:
                    await asyncio.sleep(0.8 * (attempt + 1))
                # 重建 seg_file（可能部分写入损坏）；★ skip>0 时保留已落盘前缀，从 skip 覆盖重试
                if skip <= 0:
                    try: seg_file.unlink()
                    except: pass
            else:
                progress_list[seg_idx] = -1  # 用完重试，标记失败
                return


async def _execute_hls_download(task: RdmTask):
    """HLS/m3u8 批量下载：解析 playlist → 并发下载 TS → 合并"""
    from urllib.parse import urljoin
    import tempfile

    task.status = "downloading"
    task.downloaded = 0
    task.total_size = 0
    task.speed = 0
    task.eta = 0
    task._speed_samples = []

    try:
        session = await _get_session()
        headers = _build_headers(task)

        # 1. 下载并解析 m3u8
        m3u8_text = ""
        async with session.get(task.url, headers=headers, allow_redirects=True) as resp:
            if resp.status != 200:
                task.status = "error"; task.error = f"m3u8 下载失败 HTTP {resp.status}"; return
            m3u8_text = await resp.text()

        # 2. 解析 TS 片段 URL
        ts_urls = []
        for line in m3u8_text.split('\n'):
            line = line.strip()
            if line and not line.startswith('#'):
                ts_urls.append(urljoin(task.url, line))

        if not ts_urls:
            task.status = "error"; task.error = "m3u8 中未找到 TS 片段"; return

        total_segs = len(ts_urls)
        task.total_size = 0
        task.downloaded = 0
        task.speed = 0
        task.eta = 0
        print(f"[RDM] HLS 解析: {total_segs} 个 TS 片段")

        # ★ 3. 采样探测前几个 TS 片段大小（不阻塞下载，仅用于估算 chunk）
        head_sample_n = min(5, total_segs)
        head_sample = [0] * head_sample_n
        async def _head_sample(idx, url):
            try:
                async with session.head(url, headers=_build_headers(task), allow_redirects=True) as r:
                    if r.status == 200:
                        head_sample[idx] = int(r.headers.get("Content-Length", 0))
            except: pass
        await asyncio.gather(*[_head_sample(i, ts_urls[i]) for i in range(head_sample_n)])
        sample_sizes = [s for s in head_sample if s > 0]
        avg_seg = sum(sample_sizes) / len(sample_sizes) if sample_sizes else 4*1024*1024
        known_total = avg_seg * total_segs
        print(f"[RDM] HLS 采样: {len(sample_sizes)}/{head_sample_n} 有效, avg={avg_seg/1024:.0f}KB, 估算总计={known_total/1024/1024:.0f}MB")
        hls_chunk = CHUNK_LARGE if avg_seg > 10*1024*1024 else (512*1024 if avg_seg > 2*1024*1024 else CHUNK_SMALL)
        hls_conc = min(max(4, total_segs // 5) if total_segs > 30 else min(MAX_HLS_CONCURRENCY, total_segs), total_segs, MAX_HLS_CONCURRENCY)

        # ★ 4. 并发下载 + 流式滑动窗口合并
        seg_files = {}
        completed_idx = 0
        total_bytes = [0]
        speed_time = [time.time()]
        speed_bytes = [0]

        async def _dl_seg(idx, url):
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.ts')
            seg_b = 0
            try:
                async with session.get(url, headers=_build_headers(task), allow_redirects=True) as r:
                    if r.status == 200:
                        async for ck in r.content.iter_chunked(hls_chunk):
                            await asyncio.get_event_loop().run_in_executor(None, tmp.write, ck)
                            seg_b += len(ck)
                        tmp.close()
                        return (idx, tmp.name, True, seg_b)
                    else:
                        tmp.close(); return (idx, None, False, 0)
            except:
                try: tmp.close()
                except: pass
                return (idx, None, False, 0)

        sem = asyncio.Semaphore(hls_conc)
        async def _dl_ws(i, u):
            async with sem: return await _dl_seg(i, u)

        futures = [_dl_ws(i, u) for i, u in enumerate(ts_urls)]
        merged_path = DOWNLOAD_DIR / f"{task.task_id}_merged.ts"
        merge_out = open(merged_path, 'wb')
        try:
            for coro in asyncio.as_completed(futures):
                idx, path, ok, seg_b = await coro
                if task._cancel_flag: break
                if task._pause_flag:
                    task.status = "paused"
                    task.speed = 0; task.eta = 0
                    task._resume_pos = completed_idx
                    break
                if ok and path:
                    seg_files[idx] = path
                    total_bytes[0] += seg_b
                # 滑动窗口合并
                while completed_idx in seg_files:
                    sp = seg_files.pop(completed_idx)
                    with open(sp, 'rb') as sf:
                        while True:
                            ck = sf.read(hls_chunk)
                            if not ck: break
                            merge_out.write(ck)
                    try: os.unlink(sp)
                    except: pass
                    completed_idx += 1
                # 进度
                task.downloaded = total_bytes[0]
                task.progress = min((total_bytes[0] / known_total) * 100, 100) if known_total > 0 else min((completed_idx / total_segs) * 100, 100)
                if known_total > 0: task.total_size = known_total
                now = time.time()
                if now - speed_time[0] >= 1.0:
                    db = total_bytes[0] - speed_bytes[0]
                    task.speed = db / (now - speed_time[0]) if (now - speed_time[0]) > 0 else 0
                    task.add_speed_sample(db)
                    speed_time[0] = now; speed_bytes[0] = total_bytes[0]
                rem = (known_total - total_bytes[0]) if known_total > 0 else (total_segs - completed_idx) * avg_seg
                task.eta = rem / task.speed if task.speed > 0 else 0
        finally:
            merge_out.close()

        # 暂停：清理临时文件后退出
        if task._pause_flag:
            task.status = "paused"
            task.speed = 0; task.eta = 0
            for _, sp in seg_files.items():
                try: os.unlink(sp)
                except: pass
            try: merged_path.unlink()
            except: pass
            print(f"[RDM] HLS 暂停: {task.filename} ({completed_idx}/{total_segs} 段)")
            return

        if task._cancel_flag:
            task.status = "cancelled"
            for _, sp in seg_files.items():
                try: os.unlink(sp)
                except: pass
            try: merged_path.unlink()
            except: pass
            return

        if completed_idx == 0:
            try: merged_path.unlink()
            except: pass
            task.status = "error"; task.error = "HLS all segments failed"
            return

        task.file_path = merged_path
        task.filename = task.filename.replace('.m3u8', '.ts')
        task.status = "completed"
        # ★ 使用合并后实际文件大小（而非分片计数）
        actual_size = merged_path.stat().st_size
        task.total_size = actual_size
        task.downloaded = actual_size
        task.progress = 100.0
        task.speed = 0
        task.eta = 0
        await _save_to_db(task)
        print(f"[RDM] HLS 完成: {task.filename} ({completed_idx}/{total_segs} 段)")

    except Exception as e:
        task.status = "error"
        task.error = f"HLS 处理失败: {str(e)[:200]}"
        print(f"[RDM] HLS 错误: {e}")


async def _execute_single_stream(task: RdmTask):
    """单线程流式下载 — Range 全部失败时的兜底方案"""
    import aiofiles
    safe_name = sanitize_filename(task.filename)
    file_path = DOWNLOAD_DIR / f"{task.task_id}_{safe_name}"
    task.file_path = file_path
    task.status = "downloading"
    task.downloaded = 0
    task.total_size = task.content_length or FALLBACK_LARGE_FILE_SIZE
    task.progress = 0.0
    CHUNK = 4 * 1024 * 1024

    try:
        session = await _get_session()
        headers = _build_headers(task)
        async with session.get(task.url, headers=headers, allow_redirects=True) as resp:
            if resp.status >= 400:
                task.status = "error"
                if resp.status == 403 and _is_xunlei_cdn(task.url):
                    task.error = (f"迅雷 CDN 限流（HTTP 403，X-Xos-Err-Desc:{_xos_err_desc(resp) or '11'}）："
                                  "服务器 IP 被拒绝访问。请稍后点「重试」；或在推送页点「本机直链下载」")
                else:
                    task.error = f"HTTP {resp.status}"
                return
            async with aiofiles.open(file_path, "wb") as f:
                last_update = time.time()
                last_bytes = 0
                async for chunk in resp.content.iter_chunked(CHUNK):
                    await f.write(chunk)
                    task.downloaded += len(chunk)
                    now = time.time()
                    if now - last_update >= 1.0:
                        task.speed = (task.downloaded - last_bytes) / (now - last_update)
                        if task.total_size > 0:
                            task.progress = min(99.5, task.downloaded / task.total_size * 100)
                        task.eta = (task.total_size - task.downloaded) / task.speed if task.speed > 0 else 0
                        last_update, last_bytes = now, task.downloaded
    except Exception as e:
        task.status = "error"
        task.error = f"流下载失败: {str(e)[:200]}"
        try: file_path.unlink()
        except: pass
        return

    task.total_size = task.downloaded
    task.progress = 100.0
    task.speed = 0
    task.eta = 0
    task.status = "completed"
    await _save_to_db(task)
    print(f"[RDM] 单线程完成: {task.filename} ({task.total_size/1024/1024:.1f} MB)")


async def _execute_download_multi(task: RdmTask, thread_count: int = 0):
    """多线程 Range 并发下载"""
    task.status = "downloading"
    safe_name = sanitize_filename(task.filename)
    file_path = DOWNLOAD_DIR / f"{task.task_id}_{safe_name}"
    task.file_path = file_path

    # ★ HLS/m3u8 流媒体：批量下载 TS → 合并为完整视频
    if safe_name.lower().endswith('.m3u8'):
        await _execute_hls_download(task)
        return

    resume_pos = task._resume_pos

    session = None
    try:
        # ★ 任务专用连接池：不共享全局 session，避免被播放/预览等请求的半开坏连接污染
        #   （共享池出现死连接时，新请求复用会 connect 超时，导致整单失败）
        # ★ 每主机连接上限必须 ≥ 协助并发（36/48），否则超出的线程在连接池排队，
        #   connect=20s 超时会被误判为源站 Connection timeout → AIMD 崩半（实测 48 并发 + lph=32 有 37 条 20.4s 超时）
        _conn = aiohttp.TCPConnector(limit=256, limit_per_host=96, keepalive_timeout=120,
                                     enable_cleanup_closed=True)
        session = aiohttp.ClientSession(
            connector=_conn,
            timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=600),
            cookie_jar=_NoBaiduCookieJar(),
        )
        accepts_ranges = False  # 默认不支持 Range，下文逐步确认
        probe_xunlei_403 = False  # ★ 1.1.23：迅雷 CDN 探测阶段被 403 限流（不能当成“不支持 Range”）

        # 1. 获取文件大小（HEAD → Range GET 降级；HEAD 超时/异常同样降级，避免死连接卡死任务）
        print(f"[RDM diag] 开始探测: total_size={task.total_size} resume_pos={resume_pos}", flush=True)
        probe_timeout = aiohttp.ClientTimeout(total=30, connect=8, sock_read=15)
        if task.total_size == 0 or resume_pos > 0:
            head_headers = _build_headers(task)
            if resume_pos > 0:
                head_headers["Range"] = "bytes=0-0"
            head_ok = False
            try:
                print(f"[RDM diag] HEAD -> {task.url[:60]}", flush=True)
                async with session.head(task.url, headers=head_headers, allow_redirects=True, timeout=probe_timeout) as resp:
                    print(f"[RDM diag] HEAD resp={resp.status} CL={resp.headers.get('Content-Length','?')} AR={resp.headers.get('Accept-Ranges','?')}", flush=True)
                    if resp.status == 403 and _is_xunlei_cdn(task.url):
                        probe_xunlei_403 = True
                        print(f"[RDM diag] 迅雷 CDN HEAD 403 (X-Xos-Err-Desc={_xos_err_desc(resp)})", flush=True)
                    if resp.status in (200, 206):
                        # ★ 顺手记录 Range 能力，避免下面对同一 URL 再发一次 HEAD
                        if resp.headers.get("Accept-Ranges", "").lower() == "bytes":
                            accepts_ranges = True
                        cl = int(resp.headers.get("Content-Length", 0))
                        if resume_pos > 0:
                            # ★ 续传时这里只能取「文件真实总大小」：带 Range: bytes=0-0 的 HEAD 返回 206
                            #   （Content-Length 只有 1），不带 Range 的 200 Content-Length 才是完整大小。
                            #   旧逻辑写 task.total_size = resume_pos + cl → 总长被放大「已下载量」，
                            #   effective_total 跟着虚高 → 分段尾部越过真实文件末尾 → 源站 416。
                            total_now = 0
                            cr0 = resp.headers.get("Content-Range", "")
                            if "/" in cr0:
                                try: total_now = int(cr0.split("/")[-1])
                                except Exception: total_now = 0
                            if total_now <= 0 and resp.status == 200 and cl > 0:
                                total_now = cl
                            if total_now <= 0:
                                # 退一步：再发一次不带 Range 的 HEAD，Content-Length 即完整大小
                                try:
                                    async with session.head(task.url, headers=_build_headers(task), allow_redirects=True, timeout=probe_timeout) as r2:
                                        if r2.status == 200:
                                            total_now = int(r2.headers.get("Content-Length", 0) or 0)
                                        if total_now <= 0:
                                            cr2 = r2.headers.get("Content-Range", "")
                                            if "/" in cr2:
                                                total_now = int(cr2.split("/")[-1])
                                except Exception:
                                    pass
                            if total_now > 0:
                                task.total_size = total_now
                            elif task.total_size <= resume_pos:
                                task.total_size = resume_pos + max(cl, 1)
                        elif cl > 0 and task.total_size == 0:
                            task.total_size = cl
                        head_ok = True
            except Exception as e:
                print(f"[RDM diag] HEAD 异常({type(e).__name__}:{str(e)[:40]}) → 降级 Range GET", flush=True)
            if not head_ok:
                # ★ Range GET bytes=0-0 探测（新建连接路径，不受 HEAD 死连接影响）
                try:
                    print(f"[RDM] HEAD 失败/超时 → Range GET bytes=0-0", flush=True)
                    get_headers = _build_headers(task, extra_range="bytes=0-0")
                    async with session.get(task.url, headers=get_headers, allow_redirects=True, timeout=probe_timeout) as r2:
                        print(f"{r2.status} CR={r2.headers.get('Content-Range','?')}", flush=True)
                        if r2.status == 206:
                            cr = r2.headers.get("Content-Range", "")
                            if "/" in cr:
                                task.total_size = int(cr.split("/")[-1])
                            elif r2.headers.get("Content-Length"):
                                task.total_size = int(r2.headers["Content-Length"])
                            accepts_ranges = True
                        elif r2.status == 403 and _is_xunlei_cdn(task.url):
                            probe_xunlei_403 = True
                            task.total_size = task.content_length or 0
                            print(f"[RDM diag] 迅雷 CDN Range 探测 403 (X-Xos-Err-Desc={_xos_err_desc(r2)})", flush=True)
                        elif r2.status >= 400:
                            task.total_size = task.content_length or 0
                        else:
                            cl = int(r2.headers.get("Content-Length", 0))
                            if cl > 0: task.total_size = cl
                            else: task.total_size = task.content_length or 0
                except Exception as e:
                    print(f"[RDM diag] Range GET 探测也异常: {type(e).__name__} {str(e)[:60]}", flush=True)

        # 2. 检查是否支持 Range（仅当上一步未确认时才用 HEAD 探测）
        if not accepts_ranges:
            try:
                async with session.head(task.url, headers=_build_headers(task), allow_redirects=True, timeout=probe_timeout) as resp:
                    if resp.status in (200, 206):
                        accepts_ranges = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            except:
                pass

        # ★ 2b. 未确认 Range → 无条件 Range GET 探测（阈值 50MB → 1MB）
        #   很多 CDN/对象存储的 HEAD 响应不带 Accept-Ranges，旧逻辑只对 ≥50MB 探测，
        #   导致 1~49MB 的普通文件被误判为不支持 Range → 退化成单线程下载
        if not accepts_ranges and task.total_size >= 1024 * 1024:
            print(f"[RDM] Range未确认，主动探测 GET bytes=0-0...", end=' ', flush=True)
            try:
                get_headers = _build_headers(task, extra_range="bytes=0-0")
                async with session.get(task.url, headers=get_headers, allow_redirects=True, timeout=probe_timeout) as r3:
                    print(f"{r3.status} CR={r3.headers.get('Content-Range','?')}", flush=True)
                    if r3.status == 206:
                        accepts_ranges = True
                    elif r3.status == 403 and _is_xunlei_cdn(task.url):
                        probe_xunlei_403 = True
                        print(f"403 X-Xos-Err-Desc={_xos_err_desc(r3)}", flush=True)
            except Exception as pe:
                print(f"FAIL: {pe}", flush=True)
                pass

        # ★★★ 1.1.23 迅雷 CDN 403 限流（X-Xos-Err-Desc:11）：
        #   旧逻辑：探测 403 → accepts_ranges=False → 退化成单线程、一次 403 就直接报错；
        #   预览 proxy_play 也把 Range 请求压到 1 次，于是「既无法下载也无法预览」。
        #   实际 403 是 CDN 对服务器 IP 的间歇限流（冷却后可恢复），且 xdrive CDN 支持 Range。
        #   这里的策略：先冷却 1.5s / 3s / 6s 重试探测；
        #   - 任一次 206 → 恢复 Range 多线程；
        #   - 任一次 200（节点忽略 Range）→ 交给单线程重试封装（_execute_download_single_retry）；
        #   - 仍然 403 → 直接快速失败并给出可读错误，由推送页的「本机直链下载」兜底。
        #     （不再把 64 段 × 每次 3 轮(4s/8s) 全跑一遍：那要 ~13 分钟才知道失败，且仍会 403）
        xunlei_limited = probe_xunlei_403
        if probe_xunlei_403 and not accepts_ranges:
            for _w in (1.5, 3.0, 6.0):
                await asyncio.sleep(_w)
                try:
                    async with session.get(task.url, headers=_build_headers(task, extra_range="bytes=0-1023"),
                                           allow_redirects=True, timeout=probe_timeout) as rr:
                        print(f"[RDM diag] 迅雷 403 冷却探测: {rr.status}", flush=True)
                        if rr.status == 206:
                            accepts_ranges = True
                            crr = rr.headers.get("Content-Range", "")
                            if "/" in crr:
                                try: task.total_size = int(crr.split("/")[-1])
                                except Exception: pass
                            xunlei_limited = False
                            break
                        if rr.status == 200:
                            # 节点忽略 Range 返回整文件：不强行多线程，交给单线程重试封装
                            xunlei_limited = False
                            break
                except Exception as _e:
                    print(f"[RDM diag] 迅雷冷却探测异常: {type(_e).__name__}", flush=True)
            if xunlei_limited:
                print("[RDM diag] 迅雷 CDN 仍限流(403) → 快速失败，提示稍后重试 / 本机直链下载", flush=True)
                task.status = "error"
                task.error = ("迅雷 CDN 限流（HTTP 403，X-Xos-Err-Desc:11）：服务器 IP 被拒绝访问，"
                              "冷却重试 3 次仍未恢复。请稍后点「重试」；或点「本机直链下载」用你的浏览器直接下载")
                return

        # ★ 一致性保险：若状态里残留着被虚高的 total_size（历史 resume 算法把它 + 了 resume_pos），
        #   而推送时记录的 content_length 更小且仍大于续传位点 → 以 content_length 为准，避免段尾越界 416
        if task.content_length and task.content_length > 0 and task.total_size > task.content_length \
                and task.content_length > resume_pos:
            print(f"[RDM diag] total_size 虚高校正: {task.total_size} → {task.content_length} (content_length)", flush=True)
            task.total_size = task.content_length
        effective_total = task.total_size - resume_pos if resume_pos > 0 else task.total_size

        # ★ 扩展端大小不准确/为 0 时的兜底策略
        is_fallback = False
        if effective_total < SMALL_FILE_THRESHOLD and task.content_length < SMALL_FILE_THRESHOLD:
            # 视频/音频扩展名但大小很小 → 可能扩展端没传对
            ext = (task.filename or '').lower()
            video_audio_exts = ('.mp4', '.mkv', '.webm', '.avi', '.mov', '.ts',
                                '.flv', '.wmv', '.mp3', '.m4a', '.flac', '.wav',
                                '.aac', '.ogg', '.m3u8')
            if any(ext.endswith(e) for e in video_audio_exts):
                fallback = _estimate_fallback_size(task)
                print(f"[RDM] 大小可能不准确: content_length={task.content_length} "
                      f"effective={effective_total} → 使用兜底估值 {fallback:,d} bytes")
                effective_total = max(effective_total, fallback)
                is_fallback = True

        # 3. 不支持 Range 或小文件 → 单线程（已优化chunk=4MB+同步I/O）
        print(f"[RDM diag] 决策: accepts_ranges={accepts_ranges} effective={effective_total} min_seg={MIN_SEGMENT_SIZE*2}", flush=True)
        if not accepts_ranges or effective_total < MIN_SEGMENT_SIZE * 2:
            print(f"[RDM diag] → 单线程下载", flush=True)
            task.threads_active = 1
            if _is_xunlei_cdn(task.url):
                # ★ 1.1.23：迅雷 CDN 403 是间歇限流，单线程也要退避重试几次，别一次 403 就判死
                await _execute_download_single_retry(task)
            else:
                await _execute_download_single(task)
            return

        # ★★★ 自适应并发引擎（AIMD）— 信号量版（2026-07-31 重构）
        #   修复：并发控制改为 DynamicLimiter 后，AIMD 调整真实生效。
        #   不再一刀切固定 8 线程：从 4 渐进起步，成功攀升到 32（IDM 式"由慢到快"），
        #   遇 403/503 减半 + 冷却，CDN 恢复后重新爬升。
        is_cd = _is_cloud_drive_url(task.url)
        is_aliyun = _is_aliyun_drive_url(task.url)
        params = _calc_download_params(effective_total, is_fallback=is_fallback, is_cloud_drive=is_cd)
        max_threads = min(params["threads"], 32)
        # ★ 众机加速任务：这类链接本身就是“单连接 ~10KB/s”的限速 CDN（夸克实测：1 路 11.9KB/s、
        #   16 路 158KB/s、48 路 473KB/s 仍线性），20~32 线程远吃不满入口带宽。
        #   把服务器侧上限提到 48~64（配合 4MB 更细分段），否则“服务器自己反而比不过多台设备之和”。
        if getattr(task, "assist_enabled", False):
            # 实测 44 并发会触发 CDN 连接超时（aiohttp Connection timeout）→ AIMD 崩回 4；
            # 36 是“线性收益仍在、但不再触发超时”的稳定上限
            max_threads = max(max_threads, 48)
        # 起始线程: 渐进起步（模拟 IDM 慢启动，避免突发连接触发 CDN 风控）
        # ★ 小文件提速：旧逻辑 <100MB 一律压到 4 起步，且 1-10MB 参数表 threads=1 →
        #   max_threads=1 < min_threads=4，AIMD 收敛后整单退化成单连接
        # ★ 阿里云盘例外：OSS 按“单连接”限速（实测 ~30-45KB/s/连接，32 并发≈1MB/s），
        #   而大文件分段是 100MB 级，AIMD 靠“段完成”永远爬不上去（一直卡 4 连接）。
        #   这里直接用高并发起步，再由时间驱动爬升补齐到 32。
        if is_aliyun and effective_total >= 1024 * 1024 * 1024:
            base_threads = min(max_threads, 16)
        elif effective_total < 50 * 1024 * 1024:
            base_threads = min(max_threads, 6)
        elif effective_total < 1024 * 1024 * 1024:
            base_threads = min(max_threads, 8)
        else:
            base_threads = min(max_threads, 4)  # ≥1GB: 从 4 起步，让 AIMD 自己爬升
        if getattr(task, "assist_enabled", False):
            # ★ 协助任务直接 24 起步：慢链接（每连接 10KB/s）就该一开始多开连接；
            #   再交给 AIMD 爬到 36（封顶）
            base_threads = max(base_threads, min(max_threads, 24))
        threads = max(1, base_threads)
        min_threads = min(4, max_threads)        # ★ 保证 min ≤ max（不再出现 max=1/min=4 的矛盾）
        # ★ 1.1.23 迅雷 CDN 限流中（探测 403）：低并发起步等待冷却，避免一起手就把风控续上
        if xunlei_limited:
            max_threads = min(max_threads, 8)
            threads = 1
            min_threads = 1
            print(f"[RDM diag] 迅雷限流保护: 单路起步 max={max_threads}", flush=True)
        # ★ 显式指定线程数（A/B 测试）：固定并发，禁用 AIMD 增长
        if thread_count > 0:
            threads = max(2, min(thread_count, 32))
            max_threads = threads
            min_threads = max(2, threads // 4)
        task._adaptive_max = max_threads
        task._adaptive_min = min_threads
        chunk_size = params["chunk_size"]

        # ★ 段大小动态化: 固定目标段大小而非固定段数，大文件自然产生更多段
        # ★ 众机加速：段是协助端领取/交回的最小单位，为了让慢设备（几百 KB/s）也能
        #   在几十秒内完成一段、快设备可并行多段，把分段上限从 64 提到 256
        #   （10GB 文件每段约 40MB，而不是 160MB）；非协助任务保持 64 不变。
        seg_cap = 256 if getattr(task, "assist_enabled", False) else 64
        if effective_total < 200 * 1024 * 1024:
            # ★ 小文件：按并发上限的 2 倍切段（每段不低于 MIN_SEGMENT_SIZE=512KB），
            #   让 AIMD 爬升并发时有段可接力；旧逻辑固定 4MB/段 → 20MB 只有 5 段，
            #   网盘 12 线程、普通 8 线程上限都被段数卡死
            by_min_seg = max(2, effective_total // MIN_SEGMENT_SIZE)
            want = max(max_threads * 2, 4)
            seg_count = max(1, min(want, by_min_seg, seg_cap))
        else:
            target_seg = 8 * 1024 * 1024
            # ★ 众机加速 + 中文件（≤600MB）：把段切到 3MB（258MB → 86 段），
            #   服务器与设备才有足够多的段去开并发（1 段 = 1 条连接，段数就是并发天花板）：
            #   服务器 48 + 页面 10 + 扩展 10 + 手机 16 ≈ 84 条连接，86 段刚好铺满
            if getattr(task, "assist_enabled", False) and effective_total <= 600 * 1024 * 1024:
                target_seg = 3 * 1024 * 1024
            seg_count = max(max_threads, min(math.ceil(effective_total / target_seg), seg_cap))
        actual_seg_size = effective_total // seg_count
        task.threads_active = min(seg_count, 64)
        print(f"[RDM diag] → 自适应多线程: initial={threads} max={max_threads} segs={seg_count} seg_size={actual_seg_size//1024}KB", flush=True)

        # ★ 重新计算 segments（对齐动态段大小）
        segments = []
        for i in range(seg_count):
            start = resume_pos + i * actual_seg_size
            end = resume_pos + (i + 1) * actual_seg_size - 1 if i < seg_count - 1 else resume_pos + effective_total - 1
            if start > end:
                break
            segments.append((i, start, end + 1))
        seg_count = len(segments)
        task._segment_count = seg_count
        task._segment_progress = [0] * seg_count
        seg_files = [file_path.with_suffix(f"{file_path.suffix}.part{i}") for i in range(seg_count)]

        # ★ 众机加速：分段确定后建立租约表，供在线设备领取
        gate_ctx = {"start": time.time(), "decided": False, "samples": [], "last_sample": 0.0}
        if task.assist_enabled:
            _assist.init_segments(task, segments, seg_files)
            # ★ 带宽门控：只决定“用户协助机能不能来帮忙”，绝不阻塞服务器下载。
            #   - 服务器从第一秒起直接多线程下载（gate=pending 时 probe() 对服务器恒返回 take）
            #   - 服务器入口带宽先用缓存值，未命中则后台探测（不再 await 阻塞启动）
            #   - 测速窗口结束、且入口带宽已知后再判定是否放开设备领取
            _assist.begin_gate(task)
            _smax = _bwprobe.cached_bps() or 0
            if _smax <= 0:
                try:
                    asyncio.create_task(_bwprobe.get_server_max_bps())
                except Exception:
                    pass
            task.assist_server_max_bps = int(_smax or 0)
            print(f"[RDM assist] 带宽门控: 服务器入口 {task.assist_server_max_bps / 1024 / 1024:.1f} MB/s，"
                  f"服务器先行下载并测链接带宽（{ASSIST_BW_WARMUP_SECS:.0f}s 窗口）...", flush=True)

        def _assist_resume_pos():
            """众机加速下分段可能乱序完成 → 续传点只能取"从起点起连续完成"的字节数"""
            p = 0
            for i, (idx, start, end) in enumerate(segments):
                size = end - start
                prog = task._segment_progress[i] if i < len(task._segment_progress) else 0
                if size > 0 and prog >= size:
                    p += size
                else:
                    break
            return resume_pos + p

        print(f"[RDM] 多线程下载: {task.filename} | {seg_count}段 chunk={chunk_size//1024}KB | "
              f"{task.total_size:,d} bytes | 每段 {actual_seg_size//1024}KB")

        # ★ 自适应并发跟踪 (AIMD)
        _aimd_window = []      # 最近 N 段成功 (1) / 失败 (0)
        _aimd_winsize = 4      # 小窗口快速反应
        _aimd_lock = asyncio.Lock()
        _rate_limited = False  # 检测到 503 限速后，禁止继续追加并发
        _last_err_ts = [0.0]   # 最近一次段失败/限速时刻（阿里云盘时间驱动爬升用）

        async def _record_aimd(success: bool, was_503: bool = False):
            nonlocal threads, _rate_limited
            async with _aimd_lock:
                if (not success) or was_503:
                    _last_err_ts[0] = time.time()
                _aimd_window.append(1 if success else 0)
                if len(_aimd_window) > _aimd_winsize:
                    _aimd_window.pop(0)
                rate = sum(_aimd_window) / len(_aimd_window) if _aimd_window else 1.0
                if was_503:
                    # 503/403 = CDN 限速 → 立即减半 + 进入 120s 冷却（CDN 实际冷却 3-5 分钟）
                    threads = max(2, threads // 2)
                    _rate_limited = True
                    task._cooldown_until = time.time() + 120
                    print(f"[RDM aimd] 限速 ↓ {threads} 冷却120s", flush=True)
                elif rate >= 0.75 and not _rate_limited and len(_aimd_window) >= 3:
                    threads = min(threads + 2, max_threads)
                    print(f"[RDM aimd] ↑ {threads} (rate={rate:.0%})", flush=True)
                elif rate < 0.5 and len(_aimd_window) >= 3:
                    threads = max(min_threads, threads // 2)
                    _rate_limited = True  # 大量失败 → 进入冷却
                    print(f"[RDM aimd] ↓ {threads} (rate={rate:.0%})", flush=True)
                elif len(_aimd_window) >= 4 and rate == 1.0:
                    _rate_limited = False  # 连续全成功 → 解除冷却
                # ★ 将调整后的并发应用到限流器（信号量版 AIMD 真实生效）
                await _limiter.set_limit(threads)

        async def _seg_wrapper(seg_idx, start, end, seg_file, skip=0):
            was_503 = False
            try:
                await _download_segment(task, seg_idx, start, end, seg_file, task._segment_progress, chunk_size, session, skip=skip)
                ok = task._segment_progress[seg_idx] > 0
            except Exception as e:
                err_str = str(e)
                # ★ 403 也作为限速信号（迅雷 X-Xos-Err-Desc:11），AIMD 据此减并发
                was_503 = ("503" in err_str) or ("403" in err_str)
                is_permanent = "(permanent)" in err_str
                # ★ 迅雷 xdrive：403 是间歇限流（已转为 retry），禁止"智能快速失败"批量放弃
                #   否则 CDN 抖动瞬间放弃 60+ 段，整单失败
                is_xunlei = "pk=xdrive" in task.url or "xunlei.com" in task.url
                if is_permanent and is_xunlei:
                    # 仅标记当前段失败，绝不批量放弃未开始段
                    pass
                elif is_permanent:
                    # ★ 智能快速失败（非迅雷）：已 ≥3 段失败且都是 4xx → 标记剩余未开始段
                    failed = sum(1 for p in task._segment_progress if p < 0) + 1
                    if failed >= 3:
                        for i in range(len(task._segment_progress)):
                            if task._segment_progress[i] == 0:
                                task._segment_progress[i] = -2  # 永久失败标记
                        # ★ 众机加速：失败段立刻放回可领池，在线设备可在主阶段收尾/抢救前就接手
                        #   （否则这些段要等 gather 完成进入抢救轮才可领，期间设备整机闲置）
                        if task.assist_enabled:
                            try:
                                _assist.revive_failed(task)
                            except Exception:
                                pass
                ok = False
                task._segment_progress[seg_idx] = -1
            await _record_aimd(ok, was_503)

        task._cooldown_until = 0

        # ★★ 阿里云盘时间驱动爬升并发
        #   OSS 按单连接限速（~30-45KB/s/连接），而大文件分段是 100MB 级：
        #   AIMD 只在“段完成”时提升并发，但 4 条连接跑完 100MB 要几十分钟 → 永远卡在 4 连接。
        #   改为按时间（每 2.5s +4，无报错且已开始出数据）爬升到 max_threads（32），
        #   实测 32 并发 ≈ 1MB/s；遇限速/失败自动停 8s 并回落到半数。
        _last_ramp_ts = [time.time()]

        async def _maybe_ramp_aliyun():
            nonlocal threads, _rate_limited
            if not is_aliyun or threads >= max_threads:
                return
            now_t = time.time()
            if now_t - _last_ramp_ts[0] < 2.5:
                return
            if now_t < (task._cooldown_until or 0):
                return
            if now_t - _last_err_ts[0] < 8.0:
                return
            if sum(max(0, p) for p in task._segment_progress) < 512 * 1024:
                return   # 还在建连/TTFB 阶段，先不盲目加连接
            _last_ramp_ts[0] = now_t
            threads = min(max_threads, threads + 4)
            _rate_limited = False
            await _limiter.set_limit(threads)
            print(f"[RDM ramp] ↑ {threads}/{max_threads}（阿里云盘单连接限速：时间驱动提升并发）", flush=True)

        # ★★ 众机加速：时间驱动爬升服务器并发（2026-12-26）
        #   AIMD 只在“段完成”时 +2，协助任务 3MB 分段 + 源站单连接 ~10KB/s → 一段几分钟，
        #   threads 一直卡在起步值 24。改为按时间：每 3s 无最近错误 +2，爬到 max_threads(36)。
        _last_assist_ramp_ts = [time.time()]

        async def _maybe_ramp_assist():
            nonlocal threads, _rate_limited
            if not getattr(task, "assist_enabled", False) or threads >= max_threads:
                return
            now_t = time.time()
            if now_t - _last_assist_ramp_ts[0] < 3.0:
                return
            if now_t < (task._cooldown_until or 0):
                return
            if now_t - _last_err_ts[0] < 8.0:
                return
            if sum(max(0, p) for p in task._segment_progress) < 512 * 1024:
                return   # 还在建连/TTFB 阶段，先不盲目加连接
            _last_assist_ramp_ts[0] = now_t
            threads = min(max_threads, threads + 2)
            _rate_limited = False
            await _limiter.set_limit(threads)
            print(f"[RDM ramp] ↑ {threads}/{max_threads}（众机加速：时间驱动提升服务器并发）", flush=True)

        # ★ 统一进度刷新闭包（批次循环/监控循环/rescue轮共用）
        #   修复：此前进度只在"等待所有批次完成"的监控循环里更新，
        #   批次创建期间(8-16s)进度恒为0 → "开始长时间进度为零"；
        #   rescue轮期间不更新 → "进度延时很久才更新"
        _last_sample_bytes = [0]
        _last_sample_time = [time.time()]

        def _refresh_progress():
            total_dl = sum(max(0, p) for p in task._segment_progress)
            task.downloaded = resume_pos + total_dl
            if task.total_size > 0:
                task.progress = min((task.downloaded / task.total_size) * 100, 100.0)
            # ★ 动态修正：实际下载超过预估 total_size 时，用实际值更新
            if task.downloaded > task.total_size and task.total_size > 0:
                task.total_size = task.downloaded + max(
                    task.downloaded // 4, 10 * 1024 * 1024)  # 预留 25% 余量
            # 速率采样（1s 窗口）
            now = time.time()
            if now - _last_sample_time[0] >= 1.0:
                task.add_speed_sample(total_dl - _last_sample_bytes[0])
                _last_sample_bytes[0] = total_dl
                _last_sample_time[0] = now
            # ★ 带宽门控测速采样（0.5s 粒度；仅测速期内）
            if task.assist_enabled and not gate_ctx["decided"] and now - gate_ctx["last_sample"] >= 0.5:
                gate_ctx["last_sample"] = now
                gate_ctx["samples"].append((now, total_dl))

        def _gate_link_peak_bps():
            """测速窗口内的链接峰值带宽：取 ≥2s 滑动窗口的平均速率的最大值（跳过前 1s 建连爬升）。"""
            sm = gate_ctx["samples"]
            if len(sm) < 3:
                return 0.0
            t0 = gate_ctx["start"]
            peak = 0.0
            for i in range(len(sm)):
                if sm[i][0] - t0 < 1.0:
                    continue
                b0 = None
                for j in range(i, -1, -1):
                    if sm[i][0] - sm[j][0] >= 2.0:
                        b0 = sm[j]
                        break
                if b0 and sm[i][0] > b0[0]:
                    r = (sm[i][1] - b0[1]) / (sm[i][0] - b0[0])
                    if r > peak:
                        peak = r
            return peak

        def _maybe_decide_gate(force=False):
            """测速窗结束后比较：服务器入口带宽 > 链接运行最大带宽 → 启用众机加速，否则不启用。"""
            if not task.assist_enabled or gate_ctx["decided"]:
                return
            elapsed = time.time() - gate_ctx["start"]
            if not force and elapsed < ASSIST_BW_WARMUP_SECS:
                return
            samples = gate_ctx["samples"]
            got = (samples[-1][1] - samples[0][1]) if len(samples) >= 2 else 0
            if not force and got < ASSIST_BW_MIN_BYTES and elapsed < ASSIST_BW_WARMUP_MAX_SECS:
                return
            link_bps = _gate_link_peak_bps()
            smax = int(task.assist_server_max_bps or 0)
            if smax <= 0:
                smax = int(_bwprobe.cached_bps() or 0)
                if smax > 0:
                    task.assist_server_max_bps = smax
            if not force and smax <= 0 and elapsed < ASSIST_BW_WARMUP_MAX_SECS + 6.0:
                # 入口带宽后台探测还没回来：只推迟“放开协助机”的判定，服务器照常下载
                return
            gate_ctx["decided"] = True
            g = _assist.decide_gate(task, link_bps, smax)
            print(f"[RDM assist] 带宽门控: 链接 {link_bps / 1024 / 1024:.1f} MB/s vs 服务器最大 "
                  f"{smax / 1024 / 1024:.1f} MB/s → "
                  f"{'启用' if g == 'on' else '不启用'}众机加速（{task.assist_gate_reason}）", flush=True)

        # ★★★ 并发控制（2026-07-31 重构）：DynamicLimiter 严格限制同时活跃段数
        #   修复：原"批次循环"从不 await 每批 gather → 协程创建即并发执行，
        #   所有批次最终同时活跃 → 实际并发 = 全部分段数(64)，远超设置的 threads，
        #   触发迅雷 CDN 突发连接风控限速（IDM 32线程全速=恒定连接渐进建立）。
        #   信号量版：并发 = threads，段完成释放、新段替补；
        #   AIMD 通过 set_limit 动态调节并发上限（4 → 32 渐进爬升）。
        _limiter = DynamicLimiter(threads)

        async def _seg_ltd(seg_idx, start, end, seg_file):
            # ★ 冷却：获取许可前等待 CDN 恢复
            while task._cooldown_until and time.time() < task._cooldown_until:
                if task._cancel_flag or task._pause_flag:
                    return
                await asyncio.sleep(1)
            if task._cancel_flag or task._pause_flag:
                return

            if not task.assist_enabled:
                async with _limiter:
                    if task._cancel_flag or task._pause_flag:
                        return
                    await _seg_wrapper(seg_idx, start, end, seg_file)
                return

            # ★★ 众机加速 + 异构网络调度：
            #   probe() 非阻塞判定（done/wait/take），等待协助端期间 **不占用** 服务器
            #   并发槽（服务器稳定带宽用来推进其它可下载段）；只有判 take 才进 limiter，
            #   拿到许可后再确认一次（防止刚被协助端领走/完成），接管时按 skip=已落盘
            #   前缀续传，不重下已由慢设备贡献的部分。
            while True:
                if task._cancel_flag or task._pause_flag:
                    return
                if task._cooldown_until and time.time() < task._cooldown_until:
                    await asyncio.sleep(0.5)
                    continue
                try:
                    decision, skip = _assist.probe(task, seg_idx)
                except Exception as _ae:
                    print(f"[RDM assist] probe err: {_ae}", flush=True)
                    decision, skip = "take", 0
                if decision == "done":
                    return
                if decision == "wait":
                    await asyncio.sleep(0.25)
                    continue
                async with _limiter:
                    if task._cancel_flag or task._pause_flag:
                        return
                    try:
                        d2, skip2 = _assist.probe(task, seg_idx)
                    except Exception:
                        d2, skip2 = "take", skip
                    if d2 == "done":
                        return
                    if d2 == "wait":
                        continue
                    _assist.mark_server_running(task, seg_idx)
                    await _seg_wrapper(seg_idx, start, end, seg_file, skip=skip2)
                    try:
                        if task._segment_progress[seg_idx] > 0:
                            _assist.mark_done(task, seg_idx)
                        elif task._segment_progress[seg_idx] < 0:
                            _assist.mark_failed(task, seg_idx)
                    except Exception:
                        pass
                    return

        coros = []
        for i in range(len(segments)):
            idx, start, end = segments[i]
            coros.append(_seg_ltd(idx, start, end, seg_files[i]))
        gather_tasks = [asyncio.gather(*coros)]

        if task._cancel_flag or task._pause_flag:
            for g in gather_tasks:
                try: g.cancel()
                except: pass
            if task._pause_flag:
                task.status = "paused"
                task._resume_pos = _assist_resume_pos() if task.assist_enabled else task.downloaded
            else:
                task.status = "cancelled"
            for sf in seg_files:
                try: sf.unlink()
                except: pass
            try: file_path.unlink()
            except: pass
            return

        # 等待所有批次完成，同时监控进度
        # 循环监控
        all_done = False
        while not all_done:
            all_done = all(g.done() for g in gather_tasks)
            await asyncio.sleep(0.3)

            # ★ 统一进度刷新（含 downloaded/progress/speed/eta）
            _refresh_progress()
            _maybe_decide_gate()
            await _maybe_ramp_aliyun()
            await _maybe_ramp_assist()

            if task._pause_flag:
                for g in gather_tasks:
                    try: g.cancel()
                    except: pass
                task.status = "paused"
                task.speed = 0; task.eta = 0
                task._resume_pos = _assist_resume_pos() if task.assist_enabled else task.downloaded
                for sf in seg_files:
                    try: sf.unlink()
                    except: pass
                return

            if task._cancel_flag:
                for g in gather_tasks:
                    try: g.cancel()
                    except: pass
                task.status = "cancelled"
                for sf in seg_files:
                    try: sf.unlink()
                    except: pass
                try: file_path.unlink()
                except: pass
                return

        # 等待所有批次完成
        for g in gather_tasks:
            await g

        # ★ 测速窗还没走完任务就结束/失败了：
        #   若仍有缺口（失败/未完成）→ 按已有测速结果立即判定（无有效速度=链接慢 → 允许设备协助）；
        #   若已全部完成 → 无需加速，标记 off 方便展示。
        if task.assist_enabled and not gate_ctx["decided"]:
            _refresh_progress()
            has_gap = any(task._segment_progress[i] < (segments[i][2] - segments[i][1])
                          for i in range(len(segments)))
            if has_gap:
                _maybe_decide_gate(force=True)
            else:
                gate_ctx["decided"] = True
                task.assist_gate = "off"
                task.assist_gate_reason = "completed"
                task.assist_link_bps = int(_gate_link_peak_bps())

        # ★★ 完整性闸门：gather 只等服务器协程，而协助端“复活/接管”的段可能在 gather 结束后
        #   仍在 PUT 中（其服务器协程早已返回）。必须等这些在途租约落完（最多 20s），并把仍有
        #   缺口的段判为失败走抢救，绝不能带着缺口直接进入合并（否则产物缺字节却标 completed）。
        if task.assist_enabled:
            tw = time.time()
            while time.time() - tw < 20:
                gap_leased = False
                for i in range(len(segments)):
                    sz = segments[i][2] - segments[i][1]
                    if task._segment_progress[i] < sz and _assist.seg_is_leased(task, i):
                        gap_leased = True
                        break
                if not gap_leased:
                    break
                await asyncio.sleep(0.5)
                _refresh_progress()
        for i in range(len(segments)):
            sz = segments[i][2] - segments[i][1]
            if task._segment_progress[i] < sz:
                task._segment_progress[i] = -1

        failed = [i for i, p in enumerate(task._segment_progress) if p < 0]
        if failed:
            # ★ 全部失败 → 降级单线程（CDN 不支持 Range）
            if len(failed) == len(task._segment_progress):
                print(f"[RDM] Range 全部失败，降级单线程: {task.filename}")
                for sf in seg_files:
                    try: sf.unlink()
                    except: pass
                await _execute_single_stream(task)
                return

            # ★ 部分失败 → 抢救轮：重试失败的段（独立并发，不阻塞成功段）
            print(f"[RDM] {len(failed)}/{len(task._segment_progress)} 段失败，启动抢救轮...")
            # ★ 众机加速：进入抢救前先把失败段放回可领池，让协助端在服务器冷却等待期间
            #   也能继续从 have 续拉（服务器 403 冷却 120s 时设备不再干等/闲置）
            if task.assist_enabled:
                try:
                    _assist.revive_failed(task)
                except Exception:
                    pass
            # ★ 若处于 503 冷却，等待冷却结束再抢救（避免立即重试继续命中限速）
            #   等待期间持续刷新进度；若协助端已把失败段全部拉完则提前结束等待
            if task._cooldown_until:
                wait_s = max(0, task._cooldown_until - time.time())
                if wait_s > 0:
                    print(f"[RDM] 等待 CDN 冷却 {wait_s:.0f}s 后抢救（协助端可继续领取）...")
                    tw = time.time()
                    while time.time() - tw < wait_s:
                        if task._cancel_flag or task._pause_flag:
                            break
                        if not any(p < 0 for p in task._segment_progress):
                            break
                        await asyncio.sleep(1)
                        _refresh_progress()
            else:
                await asyncio.sleep(2)

            async def _rescue_seg(i, use_skip=False):
                """抢救单段；完成后同步租约表状态（done / failed）。"""
                if task._cancel_flag or task._pause_flag:
                    return
                sk = _assist.safe_skip(task, i) if (use_skip and task.assist_enabled) else 0
                await _seg_wrapper(i, segments[i][1], segments[i][2], seg_files[i], skip=sk)
                if task.assist_enabled:
                    try:
                        if task._segment_progress[i] > 0:
                            _assist.mark_done(task, i)
                        elif task._segment_progress[i] < 0:
                            _assist.mark_failed(task, i)
                    except Exception:
                        pass

            if task.assist_enabled:
                # ★★ 众机加速抢救轮：失败段放回可领池（revive_failed），在线协助设备可从 have
                #   续拉 → 设备不再在抢救期闲置；服务器仍按「每批 2 段、间隔 2s」小批量兜底，
                #   只处理未被设备租用的段（被租用的段不碰，避免双写）。多轮直到清零或无进展。
                rescue_round = 0
                last_left = None
                while True:
                    failed = [i for i, p in enumerate(task._segment_progress) if p < 0]
                    if not failed:
                        break
                    rescue_round += 1
                    if rescue_round > 3:
                        break
                    leased_now = any(_assist.seg_is_leased(task, i) for i in failed)
                    if (last_left is not None and len(failed) >= last_left and not leased_now):
                        break   # 上一轮无任何进展且没有在途租约 → 不再空转
                    last_left = len(failed)
                    try:
                        _assist.revive_failed(task)
                    except Exception:
                        pass
                    # 有可用设备时先等它抢一轮（最多 3s；无设备立即开始服务器兜底）
                    if _assist.has_active_clients(task):
                        tw = time.time()
                        while time.time() - tw < 3.0:
                            if any(_assist.seg_is_leased(task, i) for i in failed):
                                break
                            await asyncio.sleep(0.25)
                    # 服务器小批量兜底（每批 2 段，间隔 2s；被设备租用的段跳过）
                    for rstart in range(0, len(failed), 2):
                        if task._cancel_flag or task._pause_flag:
                            break
                        batch = []
                        for i in failed[rstart:rstart+2]:
                            if _assist.seg_is_leased(task, i):
                                continue
                            if task._segment_progress[i] >= 0:
                                continue
                            _assist.mark_server_running(task, i)
                            batch.append(_rescue_seg(i, use_skip=True))
                        if batch:
                            await asyncio.gather(*batch)
                        # ★ 抢救轮期间同步刷新进度（统一入口）
                        _refresh_progress()
                        if rstart + 2 < len(failed):
                            await asyncio.sleep(2)
                    # 等协助端把手上的租约跑完（租约 15s，最多等 20s），期间持续刷新进度
                    if any(_assist.seg_is_leased(task, i) for i in failed):
                        tw = time.time()
                        while time.time() - tw < 20:
                            if not any(_assist.seg_is_leased(task, i) for i in failed):
                                break
                            await asyncio.sleep(0.5)
                            _refresh_progress()
                    _refresh_progress()
            else:
                # ★ 抢救轮用小批量串行（每次 2 个），避免再次触发限速
                for rstart in range(0, len(failed), 2):
                    if task._cancel_flag or task._pause_flag:
                        break
                    rbatch = [_rescue_seg(i) for i in failed[rstart:rstart+2]]
                    await asyncio.gather(*rbatch)
                    # ★ 抢救轮期间同步刷新进度（统一入口）
                    _refresh_progress()
                    if rstart + 2 < len(failed):
                        await asyncio.sleep(2)

            # 再检查
            still_failed = [i for i, p in enumerate(task._segment_progress) if p < 0]
            if not still_failed:
                print(f"[RDM] 抢救轮成功，全部段恢复")
            else:
                # ★ 仍有失败 → 不判死，保存进度供 resume
                task.status = "error"
                # ★ xdrive 链接 + 高失败率 → 明确告知用户 CDN 限速（非代码问题）
                is_xdrive = ("pk=xdrive" in task.url) or ("xunlei.com" in (task.url or ""))
                ratio = len(still_failed) / max(len(task._segment_progress), 1)
                if is_xdrive and ratio > 0.3:
                    if task.downloaded > 0:
                        task.error = (f"迅雷 CDN 对当前服务器 IP 限流（已下载 {task.downloaded//1048576}MB 后触发）。"
                                      "进度已保留，请稍后点「继续/重试」；或在手机/电脑浏览器直接打开该迅雷直链下载")
                    else:
                        task.error = ("迅雷 CDN 拒绝服务器访问（HTTP 403，X-Xos-Err-Desc:11 限流），已自动冷却重试仍未恢复。"
                                      "请稍后重试；或在手机/电脑浏览器直接打开该迅雷直链下载")
                else:
                    task.error = f"{len(still_failed)} 段失败: {still_failed[:5]}"
                # 计算已下载总量
                total_dl = sum(max(0, p) for p in task._segment_progress)
                task.downloaded = resume_pos + total_dl
                task._resume_pos = _assist_resume_pos() if task.assist_enabled else task.downloaded  # ★ 保存续传位点
                task.progress = min((task.downloaded / max(task.total_size, 1)) * 100, 99.0)
                task.speed = 0
                task.eta = 0
                print(f"[RDM] 部分失败但保留进度: downloaded={task.downloaded:,d} failed={still_failed}")
                return  # ★ 不删 .part，不判死

        # 6. 合并分段 + 校验
        # ★ 预期总字节数：以各段实际下载量之和为准
        expected_total = sum(max(0, p) for p in task._segment_progress)

        # ★ 合并阶段（finalizing）：分片全部下完，但合成一个大文件还要几十秒。
        #   显式上报状态 + 合并进度，避免「进度 100% 却还显示下载中」看起来像卡死。
        task.status = "finalizing"
        task.merge_total = expected_total
        task.merge_done = 0
        task.speed = 0; task.eta = 0

        # ★ 合并提速：预分配 + 多线程按字节偏移写（旧实现单线程 copyfileobj 顺序拷 29GB）
        #   pread/pwrite 直接按偏移读写（不依赖文件偏移，线程安全）；线程间只累加 merge_done。
        import concurrent.futures as _cf
        import threading as _thr

        # 断点续传：目标文件已有内容时从文件末尾继续拼接
        base_off = 0
        try:
            if resume_pos > 0 and file_path.exists():
                base_off = file_path.stat().st_size
        except Exception:
            base_off = 0
        try:
            MERGE_WORKERS = max(1, min(8, int(os.environ.get("RDM_MERGE_WORKERS", "8") or 8)))
        except Exception:
            MERGE_WORKERS = 8
        MERGE_CHUNK = 4 * 1024 * 1024

        def _merge_segments():
            jobs = []
            off = base_off
            for sf in seg_files:
                try:
                    sz = sf.stat().st_size
                except Exception:
                    sz = 0
                jobs.append((sf, off, sz))
                off += sz
            total_bytes = sum(j[2] for j in jobs)
            copied = [0]
            fd = os.open(str(file_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                try:
                    os.posix_fallocate(fd, 0, base_off + total_bytes)   # 预分配，避免边写边扩 inode
                except Exception:
                    pass
                lock = _thr.Lock()

                def _copy(job):
                    src, dst_off, sz = job
                    with open(src, "rb") as inp:
                        src_fd = inp.fileno()
                        pos = 0
                        while pos < sz:
                            n = min(MERGE_CHUNK, sz - pos)
                            buf = os.pread(src_fd, n, pos)
                            if not buf:
                                break
                            os.pwrite(fd, buf, dst_off + pos)
                            pos += len(buf)
                            with lock:
                                task.merge_done += len(buf)
                                copied[0] += len(buf)
                    try:
                        src.unlink()
                    except Exception:
                        pass

                if jobs:
                    with _cf.ThreadPoolExecutor(max_workers=min(MERGE_WORKERS, len(jobs))) as ex:
                        list(ex.map(_copy, jobs))
                try:
                    os.ftruncate(fd, base_off + total_bytes)
                except Exception:
                    pass
            finally:
                os.close(fd)
            return copied[0]

        _merge_t0 = time.time()
        _merge_fut = asyncio.get_event_loop().run_in_executor(None, _merge_segments)
        while not _merge_fut.done():
            await asyncio.sleep(0.5)   # 事件循环保持响应：对外汇报 merge_done/merge_total
        total_written = await _merge_fut
        print(f"[RDM] 合并完成: {total_written / 1048576:.0f} MB, 用时 {time.time() - _merge_t0:.1f}s, 并行 {MERGE_WORKERS}", flush=True)

        # ★ 合并期间被取消：按取消语义删除产物
        if task._cancel_flag:
            try:
                file_path.unlink()
            except Exception:
                pass
            task.status = "cancelled"
            task.speed = 0; task.eta = 0
            print(f"[RDM] 合并期间取消，已删除产物: {task.filename}")
            return

        # ★ 合并校验：字节数不匹配则标记异常（但不判死，已是最佳结果）
        if total_written != expected_total and expected_total > 0:
            print(f"[RDM] ⚠ 合并校验: written={total_written} expected={expected_total} diff={abs(total_written-expected_total)}")
        task.downloaded = base_off + total_written
        task.progress = 100.0
        task.speed = 0; task.eta = 0
        task.status = "completed"

        await _save_to_db(task)
        print(f"[RDM] 多线程完成: {task.filename} ({task.downloaded:,d} bytes, {len(segments)} threads)")

    except aiohttp.ClientError as e:
        task.status = "error"; task.error = f"网络错误: {str(e)[:100]}"
        import traceback as _tb
        print(f"[RDM] ★ 网络错误 traceback:\n{_tb.format_exc()[:2000]}", flush=True)
    except asyncio.CancelledError:
        task.status = "cancelled"
    except Exception as e:
        task.status = "error"; task.error = f"未知错误: {str(e)[:200]}"
        print(f"[RDM] 异常: {task.error}")
    finally:
        # ★ 关闭任务专用 session（独立连接池，不留死连接给其他任务）
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass


async def _execute_download_single(task: RdmTask, chunk_size: int = CHUNK_SMALL):
    """单线程流式下载"""
    file_path = task.file_path
    resume_pos = task._resume_pos

    headers = _build_headers(task)
    if resume_pos > 0:
        headers["Range"] = f"bytes={resume_pos}-"

    try:
        session = await _get_session()
        async with session.get(task.url, headers=headers) as resp:
            if resp.status not in (200, 206):
                task.status = "error"
                if resp.status == 403 and _is_xunlei_cdn(task.url):
                    # 记下 X-Xos-Err-Desc，供重试包装/上层区分「CDN 限流」与普通 403
                    task.error = f"HTTP 403 X-Xos-Err-Desc={_xos_err_desc(resp)}"
                else:
                    task.error = f"HTTP {resp.status}"
                return

            cl = int(resp.headers.get("Content-Length", 0))
            if cl > 0 and task.total_size == 0:
                # 206 的 Content-Length 是「剩余量」，才需加 resume_pos；200 是完整大小
                task.total_size = (resume_pos + cl) if resp.status == 206 and resume_pos > 0 else cl

            # ★ 同步文件 I/O（线程池执行），比 aiofiles 逐块 await 快
            loop = asyncio.get_event_loop()
            mode = "ab" if resume_pos > 0 else "wb"
            sync_file = open(file_path, mode)
            try:
                last_sample_bytes = task.downloaded
                last_sample_time = time.time()
                async for chunk in resp.content.iter_chunked(chunk_size):
                    if task._pause_flag:
                        await loop.run_in_executor(None, sync_file.close)
                        task.status = "paused"; task._resume_pos = task.downloaded
                        task.speed = 0; task.eta = 0
                        return
                    if task._cancel_flag:
                        await loop.run_in_executor(None, sync_file.close)
                        task.status = "cancelled"
                        try: file_path.unlink()
                        except: pass
                        return
                    await loop.run_in_executor(None, sync_file.write, chunk)
                    clen = len(chunk)
                    task.downloaded += clen; task._resume_pos = task.downloaded
                    if task.total_size > 0:
                        task.progress = (task.downloaded / task.total_size) * 100
                    now = time.time()
                    if now - last_sample_time >= 1.0:
                        task.add_speed_sample(task.downloaded - last_sample_bytes)
                        last_sample_bytes = task.downloaded; last_sample_time = now
            finally:
                try:
                    await loop.run_in_executor(None, sync_file.close)
                except: pass

            task.status = "completed"; task.progress = 100.0
            task.speed = 0; task.eta = 0
            await _save_to_db(task)
            print(f"[RDM] 完成: {task.filename} ({task.downloaded} bytes)")

    except aiohttp.ClientError as e:
        task.status = "error"; task.error = f"网络错误: {str(e)[:100]}"
    except asyncio.CancelledError:
        task.status = "cancelled"
    except Exception as e:
        task.status = "error"; task.error = f"未知错误: {str(e)[:200]}"


async def _execute_download_single_retry(task: RdmTask):
    """★ 1.1.23 单线程下载 + 迅雷 CDN 403 退避重试。

    迅雷 xdrive CDN 的 403（X-Xos-Err-Desc:11）是「间歇限流」，旧逻辑单线程一遇 403 就
    task.error='HTTP 403' 结束；这里等 3s/6s/12s 再试，最多 4 轮，仍失败给出可读的限流提示。
    """
    delays = (3.0, 6.0, 12.0)
    last_err = ""
    for i in range(len(delays) + 1):
        task.status = "downloading"
        task.error = None
        await _execute_download_single(task)
        last_err = task.error or ""
        if task.status != "error" or "403" not in last_err:
            break
        if i < len(delays):
            print(f"[RDM] 迅雷 CDN 403（{last_err}），{delays[i]:.0f}s 后重试单线程 {i + 2}/{len(delays) + 1}", flush=True)
            await asyncio.sleep(delays[i])
    if task.status == "error" and "403" in (task.error or ""):
        task.error = ("迅雷 CDN 拒绝访问（HTTP 403，X-Xos-Err-Desc:11 限流），已重试 "
                      f"{len(delays) + 1} 次仍未恢复。请稍后重试；或在手机/电脑浏览器直接打开该迅雷直链下载")


async def _execute_rdm_file(task: RdmTask, file_id: str, safe_name: str):
    """.rdm 文件投递下载：执行下载 → 替换 DB 条目"""
    await _execute_download_multi(task)

    try:
        db = await aiosqlite.connect(str(DB_PATH), timeout=10)
        await db.execute("PRAGMA journal_mode=WAL")
        if task.status == 'completed' and task.file_path and task.file_path.exists():
            file_size = task.file_path.stat().st_size
            new_name = file_id + '_' + sanitize_filename(task.filename)
            target_path = UPLOAD_DIR / new_name
            import shutil
            shutil.move(str(task.file_path), str(target_path))
            await db.execute(
                "UPDATE files SET filename=?, original_name=?, file_size=?, actual_size=?, status=? WHERE id=?",
                (new_name, task.filename, file_size, file_size, 'complete', file_id))
            print(f"[RDM] .rdm 完成入库: {file_id} → {task.filename} ({file_size} bytes)")
        else:
            await db.execute("UPDATE files SET status=? WHERE id=?",
                             ('error', file_id))
            print(f"[RDM] .rdm 下载失败: {file_id} status={task.status}")
        await db.commit(); await db.close()
    except Exception as e:
        print(f"[RDM] .rdm 后处理失败: {e}")
    finally:
        if task.task_id in tasks:
            del tasks[task.task_id]


# ─── 共享核心：创建下载任务 ─────────────────────────

async def _start_download_task(req: DownloadRequest) -> dict:
    """核心：创建下载任务并启动异步下载，返回 task info dict"""
    task_id = req.task_id or f"rdm_{uuid.uuid4().hex[:12]}"

    # ★ 扩展“确认下载”：任务建立后立即登记 资源key → task_id 映射，
    #   推送页 syncDownloadProgress 就能把这个任务接进资源卡片显示进度/操作
    if getattr(req, "push_key", ""):
        pushed_task_mapping[req.push_key] = task_id

    if task_id in tasks:
        existing = tasks[task_id]
        if existing.status in ("downloading", "starting", "pending"):
            return {"ok": True, "task_id": task_id, "status": existing.status}

    task = RdmTask(req)
    task.task_id = task_id  # ★ 修复：生成 ID 未回写 task.task_id → list 返回空
    task.status = "starting"
    tasks[task_id] = task

    # ★ 支持指定线程数（A/B 测试用）
    if req.threads and req.threads > 0:
        asyncio.create_task(_execute_download_multi(task, thread_count=req.threads))
    else:
        asyncio.create_task(_execute_download_multi(task))

    tag = "[AUTO]" if req.auto_submit else ""
    use_threads = req.threads or DEFAULT_THREADS
    print(f"[RDM] {tag} 任务: {task_id} | {req.filename} | threads={use_threads} | {req.url[:80]}")

    return {"ok": True, "task_id": task_id, "status": "starting", "threads": use_threads}


# ─── API 路由 ─────────────────────────────────────────

@router.post("/download")
async def start_download(req: DownloadRequest):
    if not req.url or not req.filename:
        missing = []
        if not req.url: missing.append("url")
        if not req.filename: missing.append("filename")
        print(f"[RDM] ⚠ 400 请求体异常 | 缺少: {missing} | url={req.url!r} filename={req.filename!r} task_id={req.task_id}")
        raise HTTPException(400, f"缺少 {'/'.join(missing)} — url={req.url!r}, filename={req.filename!r}")
    return await _start_download_task(req)


@router.get("/download")
async def start_download_get(
    url: str = Query(default=""),
    filename: str = Query(default=""),
    task_id: str = Query(default=""),
):
    if not url or not filename:
        raise HTTPException(400, "缺少 url 或 filename 参数")
    req = DownloadRequest(url=url, filename=filename, task_id=task_id)
    return await _start_download_task(req)


# ═══════════════════ m4s 配对下载 + ffmpeg 合并 ═══════════════════

async def _execute_m4s_merge(req: M4sPairRequest):
    """下载两个 m4s 文件，下载后按大小区分音视频 → ffmpeg 合并为 mp4"""
    import subprocess
    import shutil
    from datetime import datetime

    task_id = req.task_id or f"m4s_{uuid.uuid4().hex[:12]}"
    safe_name = sanitize_filename(req.output_filename or 'merged') + '.mp4'
    output_path = DOWNLOAD_DIR / f"{task_id}_{safe_name}"

    print(f"[RDM m4s] 开始配对: {req.output_filename} | task_id={task_id}")

    class M4sTrackTask:
        def to_dict(self):
            return {
                "task_id": task_id, "url": req.url1, "filename": safe_name,
                "status": self.status, "error": self.error,
                "downloaded": self.downloaded, "total_size": self.total_size or 1,
                "progress": round(self.progress, 2), "speed": round(self.speed, 1),
                "eta": round(self.eta, 0), "content_type": "video/mp4",
                "file_id": self.file_id or None, "threads": 2,
            }
        def __init__(self):
            self.status = "starting"; self.error = None
            self.downloaded = 0; self.total_size = 0; self.progress = 0.0
            self.speed = 0.0; self.eta = 0.0; self.file_id = None
            self._last_update = time.time(); self._prev_bytes = 0
            self._cancel_flag = False; self._pause_flag = False

    # ★ 续传断点：恢复前先保存旧 track 的子任务进度
    _old_track = tasks.get(task_id)
    _sub_resume1 = getattr(_old_track, '_subtask1_pos', 0) if _old_track else 0
    _sub_resume2 = getattr(_old_track, '_subtask2_pos', 0) if _old_track else 0

    track = M4sTrackTask()
    tasks[task_id] = track
    # ★ 保存原始请求数据，供恢复时重建子任务
    track._req_data = {
        'url1': req.url1, 'url2': req.url2,
        'filename1': req.filename1, 'filename2': req.filename2,
        'referer': req.referer, 'user_agent': req.user_agent,
        'output_filename': req.output_filename
    }

    try:
        # 构造两个临时任务，复用多线程下载框架（含 Cookie/Referer/UA 透传）
        req1 = DownloadRequest(
            url=req.url1, filename=f"{task_id}_1.m4s",
            referer=req.referer, user_agent=req.user_agent,
            cookies="", task_id=f"{task_id}_1"
        )
        req2 = DownloadRequest(
            url=req.url2, filename=f"{task_id}_2.m4s",
            referer=req.referer, user_agent=req.user_agent,
            cookies="", task_id=f"{task_id}_2"
        )

        task1 = RdmTask(req1)
        task2 = RdmTask(req2)
        task1._skip_save_db = True
        task2._skip_save_db = True
        # ★ 应用续传断点
        if _sub_resume1 > 0:
            task1._resume_pos = _sub_resume1
            task1.downloaded = getattr(_old_track, '_subtask1_dl', 0) if _old_track else 0
        if _sub_resume2 > 0:
            task2._resume_pos = _sub_resume2
            task2.downloaded = getattr(_old_track, '_subtask2_dl', 0) if _old_track else 0

        # HEAD 探测大小
        session = await _get_session()
        for t in [task1, task2]:
            try:
                async with session.head(t.url, headers=_build_headers(t), allow_redirects=True) as r:
                    if r.status == 200:
                        t.total_size = int(r.headers.get("Content-Length", 0))
                    elif r.status >= 400:
                        t.total_size = _estimate_fallback_size(t)
            except: pass

        track.total_size = (task1.total_size or 0) + (task2.total_size or 500*1024*1024)
        track.status = "downloading"

        async def _sync_m4s_progress():
            while task1.status in ("downloading","starting","pending") or task2.status in ("downloading","starting","pending"):
                # ★ 传播暂停/取消标记到子任务
                if track._pause_flag and not task1._pause_flag:
                    task1._pause_flag = True; task2._pause_flag = True
                if track._cancel_flag and not task1._cancel_flag:
                    task1._cancel_flag = True; task2._cancel_flag = True
                # ★ 如果传播后子任务开始暂停，track 也跟着暂停
                if (task1._pause_flag or task2._pause_flag) and not track._pause_flag:
                    track._pause_flag = True
                if (task1._cancel_flag or task2._cancel_flag) and not track._cancel_flag:
                    track._cancel_flag = True
                if track._pause_flag or track._cancel_flag:
                    break
                track.downloaded = (task1.downloaded or 0) + (task2.downloaded or 0)
                track.total_size = max(track.total_size or 1, (task1.total_size or 0) + (task2.total_size or 0))
                track.progress = (track.downloaded / track.total_size * 100) if track.total_size > 0 else 0
                track.speed = (task1.speed or 0) + (task2.speed or 0)
                rem = track.total_size - track.downloaded
                track.eta = (rem / track.speed) if track.speed > 0 and rem > 0 else 0
                await asyncio.sleep(1)

        # 并行多线程下载两个 m4s + 进度同步
        await asyncio.gather(
            _execute_download_multi(task1, thread_count=1),
            _execute_download_multi(task2, thread_count=1),
            _sync_m4s_progress()
        )

        # ★ 暂停是正常退出，不视为错误
        if task1.status == "paused" or task2.status == "paused":
            track.status = "paused"
            track.speed = 0; track.eta = 0
            # ★ 保存子任务断点位置，供恢复时续传
            track._subtask1_pos = task1._resume_pos
            track._subtask2_pos = task2._resume_pos
            track._subtask1_dl = task1.downloaded
            track._subtask2_dl = task2.downloaded
            print(f"[RDM m4s] 暂停: {task_id} | pos1={task1._resume_pos} pos2={task2._resume_pos}")
            return

        # ★ 取消也是正常退出
        if task1.status == "cancelled" or task2.status == "cancelled":
            track.status = "cancelled"
            track.speed = 0; track.eta = 0
            print(f"[RDM m4s] 已取消: {task_id}")
            return

        if task1.status != "completed" or task2.status != "completed":
            raise Exception(f"m4s 下载失败: 1={task1.status} 2={task2.status}")

        # 按大小区分音视频
        p1, p2 = task1.file_path, task2.file_path
        s1 = p1.stat().st_size if p1.exists() else 0
        s2 = p2.stat().st_size if p2.exists() else 0
        # ★ 验证文件有效性
        for p_name, p_path in [("audio", p1), ("video", p2)]:
            if not p_path.exists() or p_path.stat().st_size == 0:
                raise Exception(f"m4s {p_name} 文件为空或不存在: {p_path}")
            # 检查文件头（前 4 字节应为 ftyp box）
            try:
                with open(p_path, 'rb') as pf:
                    hdr = pf.read(8)
                    if hdr[4:8] != b'ftyp':
                        print(f"[RDM m4s] ⚠ {p_name} 文件可能无效: header={hdr.hex()}")
            except Exception as ve:
                print(f"[RDM m4s] ⚠ 无法读取 {p_name} 文件头: {ve}")

        # 按大小区分音视频（小=音频，大=视频）
        audio_path = str(p1) if s1 < s2 else str(p2)
        video_path = str(p2) if s1 < s2 else str(p1)
        print(f"[RDM m4s] 合并: audio={min(s1,s2):,d} video={max(s1,s2):,d}")

        cmd = ['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', audio_path, video_path]
        fprobe = await asyncio.create_subprocess_exec(
            *cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        fout, ferr = await fprobe.communicate()
        streams = fout.decode().strip().split('\n') if fout else []
        print(f"[RDM m4s] 流分析: {streams}")

        cmd = ['ffmpeg', '-i', audio_path, '-i', video_path,
               '-c', 'copy', '-movflags', '+faststart', '-y', str(output_path)]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        _, ferr = await proc.communicate()
        if proc.returncode != 0:
            err_msg = ferr.decode('utf-8', errors='replace')[:500] if ferr else ""
            raise Exception(f"ffmpeg 失败 code={proc.returncode}: {err_msg}")

        for p in [p1, p2]:
            try: p.unlink()
            except: pass

        track.status = "completed"
        track.downloaded = output_path.stat().st_size
        track.total_size = track.downloaded
        track.progress = 100.0

        # 入库
        file_id = uuid.uuid4().hex[:12]
        new_name = file_id + '_' + safe_name
        shutil.move(str(output_path), str(UPLOAD_DIR / new_name))
        db = await aiosqlite.connect(str(DB_PATH), timeout=10)
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            "INSERT INTO files (id, filename, original_name, category, file_size, actual_size, mime_type, upload_time, is_public, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'complete')",
            (file_id, new_name, req.output_filename + '.mp4', '视频',
             track.downloaded, track.downloaded, 'video/mp4',
             datetime.now().isoformat()))
        await db.commit(); await db.close()
        track.file_id = file_id
        print(f"[RDM m4s] 完成: {file_id} | {safe_name} ({track.downloaded:,d} bytes)")

    except Exception as e:
        track.status = "error"
        track.error = str(e)[:200]
        print(f"[RDM m4s] 失败: {e}")

@router.post("/download_m4s")
async def start_m4s_download(req: M4sPairRequest):
    if not req.url1 or not req.url2:
        raise HTTPException(400, "缺少 url1 或 url2")
    await _execute_m4s_merge(req)
    # ★ 返回任务实际状态（可能已完成/暂停/取消，扩展据此判断）
    if req.task_id and req.task_id in tasks:
        return tasks[req.task_id].to_dict()
    return {"ok": True, "task_id": req.task_id}


@router.get("/progress/{task_id}")
async def get_progress(task_id: str):
    task = tasks.get(task_id)
    if not task:
        return {"task_id": task_id, "status": "not_found", "error": "任务不存在"}
    return task.to_dict()


@router.post("/pause/{task_id}")
async def pause_download(task_id: str):
    task = tasks.get(task_id)
    if not task: raise HTTPException(404, "任务不存在")
    if task.status not in ("downloading", "starting"):
        return {"ok": False, "error": f"任务状态 '{task.status}' 不支持暂停"}
    task._pause_flag = True
    return {"ok": True, "status": "pausing"}


@router.post("/resume/{task_id}")
async def resume_download(task_id: str):
    task = tasks.get(task_id)
    if not task: raise HTTPException(404, "任务不存在")
    if task.status != "paused":
        return {"ok": False, "error": f"任务状态 '{task.status}' 不支持继续"}
    task._pause_flag = False
    task.status = "starting"
    # ★ m4s 合并任务：用保存的请求数据重建子任务
    if hasattr(task, '_req_data') and task._req_data:
        rd = task._req_data
        req = M4sPairRequest(
            url1=rd['url1'], url2=rd['url2'],
            filename1=rd.get('filename1',''), filename2=rd.get('filename2',''),
            referer=rd.get('referer',''), user_agent=rd.get('user_agent',''),
            output_filename=rd.get('output_filename',''),
            task_id=task_id
        )
        asyncio.create_task(_execute_m4s_merge(req))
    else:
        asyncio.create_task(_execute_download_multi(task))
    return {"ok": True, "status": "resuming", "resume_pos": task._resume_pos}


@router.post("/cancel/{task_id}")
async def cancel_download(task_id: str):
    task = tasks.get(task_id)
    if not task: raise HTTPException(404, "任务不存在")
    task._cancel_flag = True
    # ★ 立即标记 cancelled（无论当前状态，避免刷新后残留显示）
    task.status = "cancelled"
    # ★ 清理映射（否则前端刷新时 syncDownloadProgress 仍能找到映射）
    keys_to_del = [k for k,v in pushed_task_mapping.items() if v == task_id]
    for k in keys_to_del:
        del pushed_task_mapping[k]
    return {"ok": True, "status": "cancelling"}


@router.get("/list")
async def list_tasks():
    return {"ok": True, "tasks": [t.to_dict() for t in tasks.values()]}


# ★ 临时调试端点：查看段进度数组（定位进度显示问题）
@router.get("/debug_progress")
async def debug_progress():
    result = []
    for tid, t in tasks.items():
        segs = getattr(t, "_segment_progress", None)
        seg_count = getattr(t, "_segment_count", 0)
        result.append({
            "task_id": tid,
            "status": t.status,
            "downloaded": t.downloaded,
            "seg_count": seg_count,
            "seg_progress_len": len(segs) if segs is not None else -1,
            "seg_progress_head": list(segs[:20]) if segs is not None else None,
            "seg_progress_sum": sum(max(0, p) for p in segs) if segs is not None else -1,
            "resume_pos": getattr(t, "_resume_pos", 0),
        })
    return {"ok": True, "debug": result}


# ═══════════════════ 推送信息（不下载，仅存储） ═══════════════════

class PushResource(BaseModel):
    key: str
    url: str
    filename: str
    contentLength: int = 0
    contentType: str = ""
    cookies: str = ""
    referer: str = ""
    userAgent: str = ""
    sourceDomain: str = ""
    icon: str = "📎"
    _type: str = "other"    # video/audio/image/other

pushed_resources: dict[str, dict] = {}  # key → resource
pushed_task_mapping: dict[str, str] = {}  # resource_key → task_id

# ★ 推送资源持久化：进程重启（改后端/更新站点）后自动从磁盘恢复，不必在浏览器里重新推送
_PUSHED_STATE_FILE = DATA_DIR / "pushed_resources.json"


def _save_pushed_resources() -> None:
    try:
        tmp = _PUSHED_STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(list(pushed_resources.values()), ensure_ascii=False), encoding="utf-8")
        tmp.replace(_PUSHED_STATE_FILE)
    except Exception as e:
        try:
            print(f"[RDM] 保存 pushed_resources 失败: {e}", flush=True)
        except Exception:
            pass


def _load_pushed_resources() -> None:
    try:
        if _PUSHED_STATE_FILE.exists():
            arr = json.loads(_PUSHED_STATE_FILE.read_text(encoding="utf-8"))
            for r in arr or []:
                k = (r or {}).get("key")
                if k:
                    pushed_resources[k] = r
            print(f"[RDM] 已从磁盘恢复 {len(pushed_resources)} 条推送资源", flush=True)
    except Exception as e:
        try:
            print(f"[RDM] 恢复 pushed_resources 失败: {e}", flush=True)
        except Exception:
            pass


_load_pushed_resources()


@router.post("/push_info")
async def push_info(req: dict):
    """扩展端推送资源信息至服务器（不执行下载）"""
    items = req.get("items", [])
    if not items:
        raise HTTPException(400, "缺少 items")
    added = 0
    for item in items:
        key = item.get("key", "")
        if not key: continue
        # ★ 自动补齐 Referer
        referer = item.get("referer", "")
        if not referer:
            try:
                from urllib.parse import urlparse
                u = urlparse(item.get("url", ""))
                referer = f"{u.scheme}://{u.netloc}/"
            except: pass
        # ★ 自动识别视频/音频类型（扩展端可能未正确设置 type 字段）
        item_type = item.get("type", "other")
        if item_type == "other":
            url = item.get("url", "")
            content_type = item.get("contentType", "").lower()
            filename = item.get("filename", "").lower()
            import re as _re
            # URL 参数检测（迅雷 mtp=video_x_matroska 等）
            mtp = _re.search(r'[?&]mtp=([a-z_]+)', url, _re.I)
            if mtp:
                mtp_val = mtp.group(1).lower()
                if mtp_val.startswith("video_"):
                    item_type = "video"
                elif mtp_val.startswith("audio_"):
                    item_type = "audio"
            # contentType 检测
            if item_type == "other" and ("video/" in content_type or "mp4" in content_type):
                item_type = "video"
            if item_type == "other" and "audio/" in content_type:
                item_type = "audio"
            # 文件名后缀检测
            video_exts = (".mp4", ".mkv", ".webm", ".ts", ".m3u8", ".avi", ".mov", ".flv", ".wmv")
            audio_exts = (".mp3", ".m4a", ".flac", ".wav", ".aac", ".ogg")
            if item_type == "other" and any(filename.endswith(e) for e in video_exts):
                item_type = "video"
            if item_type == "other" and any(filename.endswith(e) for e in audio_exts):
                item_type = "audio"

        pushed_resources[key] = {
            "key": key,
            "url": item.get("url", ""),
            "filename": item.get("filename", ""),
            "contentLength": item.get("contentLength", 0),
            "contentType": item.get("contentType", ""),
            "cookies": item.get("cookies", ""),
            "referer": referer,
            "userAgent": item.get("userAgent", ""),
            "sourceDomain": item.get("sourceDomain", ""),
            "icon": item.get("icon", "📎"),
            "type": item_type,
            "corsInject": item.get("corsInject", False),
            "pushedAt": time.time(),
        }
        added += 1
    _save_pushed_resources()
    return {"ok": True, "added": added, "total": len(pushed_resources)}


@router.get("/pushed_resources")
async def list_pushed_resources():
    return {"ok": True, "resources": list(pushed_resources.values())}


@router.delete("/pushed_resources/{key}")
async def delete_pushed_resource(key: str):
    if key in pushed_resources:
        del pushed_resources[key]
        _save_pushed_resources()
        return {"ok": True}
    raise HTTPException(404, "资源不存在")


@router.patch("/pushed_resources/{key}")
async def update_pushed_resource(key: str, data: dict):
    """更新推送资源的元信息（文件名、URL、类型、大小等）"""
    if key not in pushed_resources:
        raise HTTPException(404, "资源不存在")
    r = pushed_resources[key]
    # 允许修改的字段白名单
    allowed_fields = ["filename", "type", "contentLength", "contentType",
                      "url", "sourceDomain", "cookies", "referer", "userAgent"]
    for field in allowed_fields:
        if field in data and data[field] is not None:
            r[field] = data[field]
    _save_pushed_resources()
    return {"ok": True}


async def _baidu_refresh_resource(r: dict) -> None:
    """百度网盘 PCS 直链：用链接内 access_token 调 xpan filemetas，补全真实文件名/大小，
    并用最新签名的 dlink 替换（dlink 本身不带 token，下载时必须拼接 access_token）。
    失败时静默保留原值，不影响下载流程。"""
    url = r.get("url", "") or ""
    if not _is_baidu_pcs(url):
        return
    try:
        from urllib.parse import urlparse, parse_qs, quote
        qs = parse_qs(urlparse(url).query)
        tok = (qs.get("access_token") or [""])[0].strip()
        fid = (qs.get("fid") or [""])[0].strip()
        fs_id = fid.split("-")[-1] if fid else ""
        if not tok or not fs_id.isdigit():
            return
        session = await _get_session()
        timeout = aiohttp.ClientTimeout(total=6, connect=4)
        async with session.get(
            "https://pan.baidu.com/rest/2.0/xpan/multimedia",
            params={"method": "filemetas", "access_token": tok,
                    "fsids": f"[{fs_id}]", "dlink": "1"},
            headers={"User-Agent": _BAIDU_PCS_UA},
            timeout=timeout,
        ) as resp:
            if resp.status != 200:
                return
            data = await resp.json(content_type=None)
        lst = (data or {}).get("list") or []
        if not lst:
            return
        item = lst[0]
        fn = (item.get("filename") or "").strip()
        if fn:
            r["filename"] = fn
        size = int(item.get("size") or 0)
        if size > 0:
            r["contentLength"] = size
        dlink = (item.get("dlink") or "").strip()
        if dlink:
            r["url"] = dlink + ("&" if "?" in dlink else "?") + \
                "access_token=" + quote(tok, safe="")
    except Exception as e:
        print(f"[RDM baidu] meta refresh skip: {e}", flush=True)


@router.post("/pushed_download")
async def start_pushed_download(req: dict):
    """批量下载推送的资源（复用 _start_download_task 核心逻辑）"""
    keys = req.get("keys", [])
    if not keys:
        raise HTTPException(400, "缺少 keys")
    started = []
    mapping = {}
    for key in keys:
        r = pushed_resources.get(key)
        if not r: continue
        await _baidu_refresh_resource(r)
        download_req = DownloadRequest(
            url=r["url"],
            filename=r["filename"],
            cookies=r.get("cookies", ""),
            referer=r.get("referer", ""),
            user_agent=r.get("userAgent", ""),
            content_type=r.get("contentType", ""),
            content_length=r.get("contentLength", 0),
            assist=bool(req.get("assist")),
            assist_client_id=str(req.get("client_id") or "")[:64],
        )
        result = await _start_download_task(download_req)
        if result.get("ok"):
            task_id = result["task_id"]
            started.append(task_id)
            mapping[key] = task_id
            pushed_task_mapping[key] = task_id  # 持久化映射，供刷新后恢复进度
    return {"ok": True, "started": started, "mapping": mapping, "total": len(started)}


@router.get("/pushed_task_mapping")
async def get_pushed_task_mapping():
    """返回推送资源 key → task_id 的映射，用于刷新后恢复下载进度"""
    return {"ok": True, "mapping": dict(pushed_task_mapping)}

@router.get("/proxy_download/{key}")
async def proxy_download(key: str, request: Request, fetch_url: str = Query(default="")):
    """代理下载：服务端转发远程资源到客户端，解决 CORS/鉴权问题。
    支持 Range 请求转发，实现客户端多线程代理下载。
    fetch_url: 可选，指定要代理的 URL（用于 m3u8 TS 片段等）"""
    import aiohttp as aiohttp_mod
    from urllib.parse import quote as _quote

    r = pushed_resources.get(key)
    if not r:
        raise HTTPException(404, "资源不存在")

    url = fetch_url or r["url"]
    cookies = r.get("cookies", "")
    referer = r.get("referer", "")
    # ★ 运行时补齐 Referer（兼容旧推送数据）
    if not referer:
        try:
            p = urlparse(url)
            referer = f"{p.scheme}://{p.netloc}/"
        except: pass
    user_agent = r.get("userAgent", "") or \
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    filename = r.get("filename", "download")

    fwd_headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
        "Accept-Encoding": "identity",  # 不解压，透传原始数据
    }
    if cookies:
        fwd_headers["Cookie"] = cookies
    if referer:
        fwd_headers["Referer"] = referer
    _apply_domain_headers(url, fwd_headers)

    # ★ 转发客户端 Range 请求头
    range_header = request.headers.get("Range", "")
    if range_header:
        fwd_headers["Range"] = range_header

    # ★ 先建立上游连接，获取响应状态码和关键头
    #   使用共享 session 但每请求用专用超时（大文件下载需要更长 sock_read）
    dl_timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=120)
    session = await _get_session()

    # ★ 上游重试（与 proxy_play 一致）
    upstream_resp = None
    resp_status = 0
    last_err = None
    for _attempt in range(3):
        try:
            upstream_resp = await session.get(url, headers=fwd_headers, allow_redirects=True, timeout=dl_timeout)
            resp_status = upstream_resp.status
            if resp_status < 500 or resp_status in (200, 206, 416):
                break
            try: upstream_resp.release()
            except: pass
            upstream_resp = None
            resp_status = 0
        except Exception as e:
            last_err = e
            upstream_resp = None
        await asyncio.sleep(0.5 * (2 ** _attempt))

    if upstream_resp is None:
        raise HTTPException(502, f"上游连接失败: {str(last_err)[:60]}" if last_err else "上游持续返回 5xx")

    if resp_status >= 400:
        raise HTTPException(502, f"上游返回 {resp_status}")
    resp_headers = {
        "Content-Disposition": f'attachment; filename*=UTF-8\'\'{_quote(filename)}',
        "Cache-Control": "no-cache",
        "Accept-Ranges": "bytes",
    }

    # ★ 206 Partial Content：透传 Content-Range 和 Content-Length
    if resp_status == 206:
        cr = upstream_resp.headers.get("Content-Range", "")
        if cr:
            resp_headers["Content-Range"] = cr
        cl = upstream_resp.headers.get("Content-Length", "")
        if cl:
            resp_headers["Content-Length"] = cl
    elif resp_status == 200:
        cl = upstream_resp.headers.get("Content-Length", "")
        if cl:
            resp_headers["Content-Length"] = cl

    CHUNK = 4 * 1024 * 1024  # ★ 4MB chunk 减少循环开销，提升吞吐

    async def stream_body():
        try:
            if resp_status >= 400:
                yield f'{{"error":"HTTP {resp_status}"}}'.encode()
                return
            async for chunk in upstream_resp.content.iter_chunked(CHUNK):
                yield chunk
        finally:
            pass  # 共享 session，不关闭

    return StreamingResponse(
        stream_body(),
        status_code=resp_status if resp_status in (200, 206) else 502,
        media_type="application/octet-stream",
        headers=resp_headers,
    )


# ═══════════════════ 实时播放代理（新增） ═══════════════════

@router.get("/proxy_play/{key}")
async def proxy_play(key: str, request: Request, fetch_url: str = Query(default="")):
    """播放代理：为 pushed.html 视频/音频资源提供浏览器可播放的流。
    与 proxy_download 的区别：
     - 使用上游正确的 Content-Type（如 video/mp4）
     - 更友好的缓存头
     - 更大的读取超时（缓冲场景）
     - fetch_url: 可选，指定要代理的具体 URL（用于 m3u8 TS 片段）
    """
    from urllib.parse import quote as _quote

    r = pushed_resources.get(key)
    if not r:
        raise HTTPException(404, "资源不存在或已过期")

    url = r["url"]
    # fetch_url 覆盖原始 URL（m3u8 重写后 TS 片段走 fetch_url，FastAPI 已自动解码）
    if fetch_url:
        url = fetch_url
    cookies = r.get("cookies", "")
    referer = r.get("referer", "")
    if not referer:
        try:
            from urllib.parse import urlparse
            p = urlparse(url)
            referer = f"{p.scheme}://{p.netloc}/"
        except:
            pass
    user_agent = r.get("userAgent", "") or \
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    filename = r.get("filename", "play")
    content_type = r.get("contentType", "")

    fwd_headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        # ★ 浏览器专属头：Xunlei CDN 缺失则 403
        "Sec-Fetch-Dest": "video",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Site": "cross-site",
        "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }
    # fetch_url 场景（m3u8 TS 片段）：使用 URL 中的 at token 鉴权，不转发旧 Cookie
    if cookies:
        fwd_headers["Cookie"] = cookies
    if referer:
        fwd_headers["Referer"] = referer
    _apply_domain_headers(url, fwd_headers)

    # ★ 转发客户端 Range 请求头（浏览器 seek/渐进式播放）
    # fetch_url 场景（m3u8 TS 片段）：URL 已包含 rg= 范围参数，不再转发 Range 头避免冲突
    range_header = request.headers.get("Range", "")
    if range_header and not fetch_url:
        fwd_headers["Range"] = range_header

    # ★★★ 秒播优化（2026-08-01）：首次请求 → 并行 4×2MB
    FIRST_CHUNK = 8 * 1024 * 1024    # 总 8MB
    PARALLEL_COUNT = 4               # 分 4 路并发
    use_parallel = False
    if not range_header and not fetch_url:
        # curl/非浏览器首次请求（无 Range）→ 并行
        range_header = f"bytes=0-{FIRST_CHUNK - 1}"
        fwd_headers["Range"] = range_header
        use_parallel = True
        print(f"[proxy_play] 秒播→{PARALLEL_COUNT}路并行 {FIRST_CHUNK//1048576}MB", flush=True)
    # ★ 浏览器首次带 Range → 不并行（浏览器 Range 与并行流分片不兼容）

    # ★ 使用共享 aiohttp session
    session = await _get_session()

    # ★ 播放专用超时（首次加载更短 cancel，快失败让浏览器重试）
    quick_timeout = aiohttp.ClientTimeout(total=None, connect=8, sock_read=15)

    # ★ 分场景策略
    if use_parallel:
        max_attempts = 5             # ★ 首次 5 次重试（CDN 间歇 403/5xx 可短至 2-3s）
        backoff_base = 0.15
        STREAM_CHUNK = 128 * 1024
        play_timeout = quick_timeout
    elif range_header and not use_parallel:
        # ★ 1.1.23 迅雷 CDN：Range 请求（浏览器 seek/首帧）遇 403 是间歇限流，退避重试几次；
        #   以前 Range 只发 1 次 → 一次 403 直接 502，页面「无法在线预览播放」
        if _is_xunlei_cdn(url):
            max_attempts = 3
            backoff_base = 0.5
        else:
            max_attempts = 1         # Seek 1 次直发
            backoff_base = 0.1
        STREAM_CHUNK = 256 * 1024
        play_timeout = quick_timeout
    else:
        max_attempts = 3
        backoff_base = 0.15
        STREAM_CHUNK = 256 * 1024
        play_timeout = quick_timeout

    upstream_resp = None
    resp_status = 0
    last_err = None
    last_xos = ""
    for _attempt in range(max_attempts):
        try:
            upstream_resp = await session.get(url, headers=fwd_headers, allow_redirects=True, timeout=play_timeout)
            resp_status = upstream_resp.status
            # ★ 仅 200/206/416 视为成功；403/5xx 等一律重试
            if resp_status in (200, 206, 416):
                break
            if resp_status == 403:
                last_xos = _xos_err_desc(upstream_resp)
            try: upstream_resp.release()
            except: pass
            upstream_resp = None
            resp_status = 0
        except Exception as e:
            last_err = e
            upstream_resp = None
        await asyncio.sleep(backoff_base * (2 ** _attempt))  # 退避间隔

    if upstream_resp is None:
        # ★ Range 全部失败 → 回退到无 Range GET（部分 CDN 节点不支持 Range）
        if use_parallel and fwd_headers.get("Range"):
            del fwd_headers["Range"]
            range_header = ""
            print(f"[proxy_play] Range不支持→回退无Range GET", flush=True)
            # ★ 回退 GET 同样 5 次重试（CDN 限速场景）
            for _attempt in range(max_attempts):
                try:
                    upstream_resp = await session.get(url, headers=fwd_headers, allow_redirects=True, timeout=play_timeout)
                    resp_status = upstream_resp.status
                    if resp_status in (200, 206, 416):
                        break
                    try: upstream_resp.release()
                    except: pass
                    upstream_resp = None
                except Exception as e:
                    last_err = e
                    upstream_resp = None
                await asyncio.sleep(backoff_base * (2 ** _attempt))
            if upstream_resp is None:
                if _is_xunlei_cdn(url):
                    raise HTTPException(502, f"迅雷 CDN 限流（HTTP 403，X-Xos-Err-Desc:{last_xos or '11'}），已重试 {max_attempts} 次仍未恢复。请稍后重试；或在手机/电脑浏览器直接打开该迅雷直链播放/下载")
                raise HTTPException(502, f"CDN 不可用(Range+GET均{max_attempts}次重试耗尽)")
        else:
            if _is_xunlei_cdn(url):
                print(f"[proxy_play] 迅雷 CDN 403 X-Xos-Err-Desc={last_xos or '11'} key={key}", flush=True)
                raise HTTPException(502, f"迅雷 CDN 拒绝了服务器访问（HTTP 403，X-Xos-Err-Desc:{last_xos or '11'} 限流），"
                                         f"已重试 {max_attempts} 次仍未恢复。请稍后重试；或在手机/电脑浏览器直接打开该迅雷直链播放/下载")
            raise HTTPException(502, f"CDN 暂时不可用（{max_attempts}次重试耗尽）")

    if resp_status >= 400:
        # ★ 1.1.23 迅雷 xdrive/lixian CDN：403（X-Xos-Err-Desc 11）是 CDN 对服务器 IP 的限流/风控，
        #   不是「需要 Cookie」也不是参数错误 → 直接给出可读原因，提示稍后重试/本机直连
        if resp_status == 403 and _is_xunlei_cdn(url):
            _xos = last_xos or "11"
            print(f"[proxy_play] 迅雷 CDN 403 X-Xos-Err-Desc={_xos} key={key}", flush=True)
            raise HTTPException(502, f"迅雷 CDN 拒绝了服务器访问（HTTP 403，X-Xos-Err-Desc:{_xos} 限流），"
                                     f"已重试 {max_attempts} 次仍未恢复。请稍后重试；或在手机/电脑浏览器直接打开该迅雷直链播放/下载")
        # ★ 首次加载 / 无 Range → 快速失败（上游重试已足够，Cookie/Referer 舞无意义）
        if use_parallel or not range_header:
            raise HTTPException(502, f"上游返回 {resp_status}")
        retry_headers = fwd_headers.copy()
        attempts = [
            {'del': 'Cookie', 'reason': 'Cookie'},
            {'del': 'Referer', 'reason': 'Referer'},
            {'del': 'Cookie', 'reason': 'both'},
        ]
        # 第一次已带 Cookie，第二次去 Cookie，第三次去 Referer，第四次同时去
        if cookies and resp_status in (401, 403, 502, 503):
            try: del retry_headers["Cookie"]
            except: pass
            try:
                upstream_resp2 = await session.get(url, headers=retry_headers, allow_redirects=True, timeout=play_timeout)
                if upstream_resp2.status < 400:
                    upstream_resp = upstream_resp2
                    resp_status = upstream_resp.status
                else:
                    await upstream_resp2.release()
            except: pass
        if resp_status >= 400 and referer and resp_status in (401, 403, 502, 503):
            try: del retry_headers["Referer"]
            except: pass
            try:
                upstream_resp2 = await session.get(url, headers=retry_headers, allow_redirects=True, timeout=play_timeout)
                if upstream_resp2.status < 400:
                    upstream_resp = upstream_resp2
                    resp_status = upstream_resp.status
                else:
                    await upstream_resp2.release()
            except: pass
        if resp_status >= 400:
            raise HTTPException(502, f"上游返回 {resp_status}")

    # ★ 构建响应头 — 使用上游 Content-Type 让浏览器识别视频/音频
    upstream_ct = (upstream_resp.headers.get("Content-Type", "") or content_type).split(";")[0].strip()
    # 无法识别的通用类型 → 从文件名/URL 推断 MIME
    is_generic = not upstream_ct or upstream_ct in ("application/octet-stream", "binary/octet-stream")
    if is_generic:
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    else:
        ext = ""  # 上游已返回明确类型，不需要额外推断
    # 从 URL 推断格式（无论上游是否返回了通用类型，URL 参数可能是更准确的信源）
    url_hint = ""
    # URL 参数格式提示
    if "mtp=video_mpegts" in url or "mtp=video_mp2t" in url:
        url_hint = "ts"
    elif "mtp=video_mp4" in url:
        url_hint = "mp4"
    elif "mtp=video_webm" in url:
        url_hint = "webm"
    elif "mtp=video_" in url:
        # ★ 通用 mtp=video_* 参数（迅雷 mtp=video_x_matroska → mkv 等）
        import re
        m = re.search(r'mtp=video_(\w+)', url)
        url_hint = m.group(1).lower() if m else ""
    elif "fext=m3u8" in url or ".m3u8" in url:
        url_hint = "m3u8"
    elif "fext=" in url:
        # 提取 fext 的值
        import re
        m = re.search(r'fext=([a-z0-9]+)', url, re.I)
        if m: url_hint = m.group(1).lower()
    if not ext and url_hint:
        ext = url_hint
    mime_map = {
        "mp4": "video/mp4", "webm": "video/webm", "ogv": "video/ogg",
        "mov": "video/quicktime", "m4v": "video/mp4", "mkv": "video/x-matroska",
        "ts": "video/mp2t", "m3u8": "application/vnd.apple.mpegurl",
        "mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac",
        "aac": "audio/aac", "ogg": "audio/ogg", "m4a": "audio/mp4",
        "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
        "gif": "image/gif", "webp": "image/webp",
    }
    if is_generic or url_hint:
        detected = mime_map.get(ext, "video/mp4")
        if detected != upstream_ct or is_generic:
            upstream_ct = detected  # override with stronger hint

    resp_headers = {
        "Content-Type": upstream_ct,
        "Accept-Ranges": "bytes",
    }
    # ★ 透传上游 Content-Length（浏览器需要它估算时长、启用 seek）
    #   缺失时 video 元素按直播流处理 → 无法拖动进度条、无时长显示
    upstream_cl = upstream_resp.headers.get("Content-Length", "")
    if upstream_cl:
        resp_headers["Content-Length"] = upstream_cl
    # 透传 Content-Range（206 响应时浏览器需要它解析已传输范围）
    upstream_cr = upstream_resp.headers.get("Content-Range", "")
    if upstream_cr:
        resp_headers["Content-Range"] = upstream_cr

    if range_header:
        # ★ Range 请求短期缓存（2026-07-31 优化）：
        #   原 no-store 导致每次 seek 都穿透到上游 CDN → 连续拖动卡顿。
        #   改为 max-age=30 + immutable：相邻 seek 复用已缓存的字节范围，
        #   大幅降低代理往返延迟。30s 后过期，刷新获取最新数据。
        resp_headers["Cache-Control"] = "public, max-age=30"
    else:
        resp_headers["Cache-Control"] = "public, max-age=300"

    # ★ 上游返回 416 (Range Not Satisfiable) → 无 Range 重试
    if resp_status == 416:
        try: del fwd_headers["Range"]
        except: pass
        try:
            upstream_retry = await session.get(url, headers=fwd_headers, allow_redirects=True, timeout=play_timeout)
            if upstream_retry.status < 400:
                upstream_resp = upstream_retry
                resp_status = upstream_resp.status
            else:
                await upstream_retry.release()
        except: pass

    if resp_status == 206:
        cr = upstream_resp.headers.get("Content-Range", "")
        if cr:
            resp_headers["Content-Range"] = cr
        cl = upstream_resp.headers.get("Content-Length", "")
        if cl:
            resp_headers["Content-Length"] = cl
    elif resp_status == 200:
        cl = upstream_resp.headers.get("Content-Length", "")
        if cl:
            resp_headers["Content-Length"] = cl

    CHUNK = 4 * 1024 * 1024

    # ★ m3u8 特殊处理：重写 TS 片段 URL 为代理路径
    if upstream_ct == "application/vnd.apple.mpegurl":
        try:
            raw_bytes = await upstream_resp.content.read()
            raw = raw_bytes.decode("utf-8", errors="replace")
            import re as _re
            def _rewrite_url(m):
                seg_url = m.group(0)
                if seg_url.startswith("#"):
                    return seg_url
                # 不重写已经指向本代理的 URL（防止嵌套重写）
                if "proxy_play/" in seg_url and "fetch_url=" in seg_url:
                    return seg_url
                quoted = _quote(seg_url, safe='')
                # 使用相对路径（避免 request.base_url 在内网访问时返回 localhost）
                return f"/api/rdm/proxy_play/{key}?fetch_url={quoted}"
            rewritten = _re.sub(r'(https?://\S+)', _rewrite_url, raw)
            raw_bytes = rewritten.encode("utf-8")
            await upstream_resp.release()
            from fastapi.responses import Response as _Resp
            return _Resp(content=raw_bytes, media_type=upstream_ct, headers=resp_headers)
        except Exception as e:
            print(f"[proxy_play] m3u8 rewrite failed: {e}", flush=True)

    # ★ 单路流（seek / 非首次请求）
    async def _stream_single():
        try:
            async for chunk in upstream_resp.content.iter_chunked(STREAM_CHUNK):
                if await request.is_disconnected():
                    if upstream_resp: await upstream_resp.close()
                    break
                yield chunk
        except asyncio.CancelledError:
            if upstream_resp: await upstream_resp.close()
            raise
        except Exception:
            pass

    # ★ 并行流（首次加载）：4×2MB 并发，共用共享 session
    async def _stream_parallel():
        seg_size = FIRST_CHUNK // PARALLEL_COUNT
        results = [None] * PARALLEL_COUNT

        async def _fetch(i):
            start = i * seg_size
            end = start + seg_size - 1
            h = dict(fwd_headers)
            h["Range"] = f"bytes={start}-{end}"
            for attempt in range(2):
                try:
                    async with session.get(url, headers=h, allow_redirects=True, timeout=play_timeout) as r:
                        if r.status in (200, 206):
                            results[i] = await r.content.read()
                            return
                except Exception:
                    pass
                if attempt < 1:
                    await asyncio.sleep(0.15)

        await asyncio.gather(*[_fetch(i) for i in range(PARALLEL_COUNT)])

        for i in range(PARALLEL_COUNT):
            if await request.is_disconnected():
                break
            if results[i] is not None:
                yield results[i]

    stream_body = _stream_parallel if use_parallel else _stream_single

    return StreamingResponse(
        stream_body(),
        status_code=resp_status,
        media_type=upstream_ct,
        headers=resp_headers,
    )
