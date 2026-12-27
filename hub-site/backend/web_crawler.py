"""外部搜索 · 反检测网络爬虫。

用户启动「外部搜索」时，本模块的 CrawlerProvider 会自动随其它搜索源一起执行
（注册在 search_providers.PROVIDERS 的 "crawler" 键下，默认启用）。

爬取范围（两类站点）：
  * 在线视频站点：LIBVIO、在线之家、爱看机器人、555电影
  * 网盘资源站点：盘搜VIP、盘搜搜

反检测设计（AntiDetectFetcher）：
  1. curl_cffi 浏览器 TLS 指纹，随机轮换 chrome131 / chrome124 / chrome120 /
     edge101 / safari17_0 / firefox133
  2. 与指纹一致的浏览器级请求头（User-Agent / sec-ch-ua / Sec-Fetch-* /
     Accept-Language 随机化）
  3. 每个域名独立的 Cookie 会话，首次访问先「暖身」访问首页拿 Cookie
  4. 每域名限速（最小间隔 + 随机抖动），全局并发受控
  5. 失败指数退避 + 抖动，重试时自动切换指纹与代理
  6. 反爬挑战识别：403/429/503、Cloudflare / 浏览器验证页特征
  7. Proof-of-Work 挑战自动求解（SHA-256 前缀碰撞，写入 __cdn_pow Cookie 后重放）
  8. 代理池轮换（环境变量 HUB_CRAWLER_PROXIES，失败自动降权）
  9. 站点健康度：连续失败进入冷却（冷却结束半开重试），避免反复撞墙
 10. 结果缓存（TTL 180s），重复关键词不再打扰目标站
"""

from __future__ import annotations

import hashlib
import os
import random
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor
from concurrent.futures import wait as cf_wait
from dataclasses import dataclass, field
from html import unescape
from typing import Any
from urllib.parse import quote, urljoin, urlparse

try:  # curl_cffi：真实浏览器 TLS 指纹（JA3）
    from curl_cffi import requests as cffi_requests
except Exception:  # pragma: no cover - 依赖缺失时退化为普通 requests
    cffi_requests = None

try:
    from bs4 import BeautifulSoup
except Exception:  # pragma: no cover
    BeautifulSoup = None

_LOG_PREFIX = "[crawler]"


def _log(*args: Any) -> None:
    try:
        print(_LOG_PREFIX, *args, flush=True)
    except Exception:
        pass


# ─── 浏览器指纹池 ────────────────────────────────────────────
# impersonate 必须与 UA/sec-ch-ua 版本一致，否则请求头自相矛盾反而更像机器人。
_PROFILES: list[dict[str, str]] = [
    {
        "impersonate": "chrome131",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "ch_ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "platform": '"Windows"',
    },
    {
        "impersonate": "chrome124",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "ch_ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "platform": '"Windows"',
    },
    {
        "impersonate": "chrome120",
        "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "ch_ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
        "platform": '"macOS"',
    },
    {
        "impersonate": "edge101",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/101.0.4951.67 Safari/537.36 Edg/101.0.1210.53",
        "ch_ua": '"Microsoft Edge";v="101", "Chromium";v="101", "Not A(Brand";v="99"',
        "platform": '"Windows"',
    },
    {
        "impersonate": "safari17_0",
        "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
        "ch_ua": "",
        "platform": '"macOS"',
    },
    {
        "impersonate": "firefox133",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
        "ch_ua": "",
        "platform": '"Windows"',
    },
]

_ACCEPT_HTML = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"
_ACCEPT_LANGS = [
    "zh-CN,zh;q=0.9,en;q=0.8",
    "zh-CN,zh;q=0.9",
    "zh-CN,zh;q=0.95,en-US;q=0.6,en;q=0.5",
    "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
]

# 典型反爬挑战页特征（命中即视为被拦截，走退避 / 换指纹 / PoW 求解）
# 注意：只收「整页级」强特征；像 "captcha" 这种会出现在正常页面 JS 文件名里的词，
# 只在 <title> 里判定，避免把正常结果页误判成挑战页。
_STRONG_CHALLENGE_MARKERS = (
    "正在验证您的浏览器",
    "just a moment",
    "checking your browser",
    "cf-chl-bypass",
    "verify you are human",
    "verify you are a human",
    "unusual traffic",
    "安全验证",
    "访问异常",
    "访问验证",
    "请完成验证",
    "滑动验证",
    "人机验证",
    "操作过于频繁",
    "访问频率过高",
    "请求过于频繁",
)
_TITLE_CHALLENGE_PATTERNS = (
    "captcha",
    "验证",
    "just a moment",
    "attention required",
    "access denied",
    "too many requests",
)

_POW_MARKER = "var TS ="
_POW_MARKER2 = "SIG ="


# ─── 反检测请求器 ────────────────────────────────────────────
class _DomainRateLimiter:
    """每域名独立限速：上一次请求完成后至少间隔 min_interval + 随机抖动。"""

    def __init__(self, min_interval: float = 0.9, jitter: float = 0.7) -> None:
        self._min = min_interval
        self._jitter = jitter
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}

    def acquire(self, host: str, extra: float = 0.0) -> None:
        now = time.monotonic()
        with self._lock:
            nxt = self._next.get(host, 0.0)
            wait_s = max(0.0, nxt - now) + extra
            self._next[host] = max(now, nxt) + self._min + random.uniform(0.0, self._jitter)
        if wait_s > 0:
            time.sleep(wait_s)


class _ProxyPool:
    """代理池：HUB_CRAWLER_PROXIES=https://a:1,http://b:2，轮询 + 失败降权。"""

    def __init__(self) -> None:
        raw = os.environ.get("HUB_CRAWLER_PROXIES", "") or os.environ.get("CRAWLER_PROXIES", "")
        self._proxies: list[str] = [p.strip() for p in raw.split(",") if p.strip()]
        self._bad_until: dict[str, float] = {}
        self._idx = 0
        self._lock = threading.Lock()

    def enabled(self) -> bool:
        return bool(self._proxies)

    def pick(self) -> str | None:
        if not self._proxies:
            return None
        now = time.monotonic()
        with self._lock:
            n = len(self._proxies)
            for _ in range(n):
                p = self._proxies[self._idx % n]
                self._idx += 1
                if self._bad_until.get(p, 0.0) <= now:
                    return p
            return None  # 全部处于降权期：本轮不走代理

    def mark_bad(self, proxy: str | None) -> None:
        if not proxy:
            return
        with self._lock:
            self._bad_until[proxy] = time.monotonic() + 90.0


class _SiteHealth:
    """站点健康度：连续失败进入冷却，冷却结束半开重试；成功即清零。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: dict[str, int] = {}
        self._cooldown: dict[str, float] = {}

    def in_cooldown(self, site_id: str) -> bool:
        with self._lock:
            return time.monotonic() < self._cooldown.get(site_id, 0.0)

    def success(self, site_id: str) -> None:
        with self._lock:
            self._fails.pop(site_id, None)
            self._cooldown.pop(site_id, None)

    def failure(self, site_id: str) -> int:
        with self._lock:
            n = self._fails.get(site_id, 0) + 1
            self._fails[site_id] = n
            if n >= 2:
                # 2 次连续失败进入冷却：120s 起，每多一次翻倍，封顶 900s
                cool = min(900.0, 120.0 * (2 ** min(n - 2, 3)))
                self._cooldown[site_id] = time.monotonic() + cool
            return n

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            return {
                "fails": dict(self._fails),
                "cooling": {k: round(v - now, 1) for k, v in self._cooldown.items() if v > now},
            }


def _headers_for(profile: dict[str, str], referer: str = "") -> dict[str, str]:
    """按指纹生成一整套自洽的浏览器请求头。"""
    headers = {
        "User-Agent": profile["ua"],
        "Accept": _ACCEPT_HTML,
        "Accept-Language": random.choice(_ACCEPT_LANGS),
        "Upgrade-Insecure-Requests": "1",
        "Cache-Control": "max-age=0",
        "DNT": "1",
    }
    if profile.get("ch_ua"):
        headers["sec-ch-ua"] = profile["ch_ua"]
        headers["sec-ch-ua-mobile"] = "?0"
        headers["sec-ch-ua-platform"] = profile["platform"]
    headers["Sec-Fetch-Dest"] = "document"
    headers["Sec-Fetch-Mode"] = "navigate"
    headers["Sec-Fetch-User"] = "?1"
    if referer:
        headers["Referer"] = referer
        headers["Sec-Fetch-Site"] = "cross-site"
    else:
        headers["Sec-Fetch-Site"] = "none"
    return headers


def _looks_like_challenge(status: int, text: str) -> bool:
    """判断响应是否为反爬挑战 / 风控拦截页。"""
    if status in (403, 429, 503):
        return True
    if status != 200 or not text:
        return False
    low = text[:30000].lower()
    if any(m in low for m in _STRONG_CHALLENGE_MARKERS):
        return True
    m = re.search(r"<title[^>]*>(.*?)</title>", text[:4000], re.S | re.I)
    if m:
        title = m.group(1).strip().lower()
        if any(p in title for p in _TITLE_CHALLENGE_PATTERNS):
            return True
    return False


def _solve_pow(html_text: str, max_iters: int = 3_000_000, budget_s: float = 2.5) -> tuple[str, str] | None:
    """求解 Proof-of-Work 挑战。

    协议（如 libvio 的「正在验证您的浏览器」页）：
        var TS = "1798330985", SIG = "<hex>", DIFF = "0000", MODE = "auto";
        cookie POW = TS + "_" + MODE + "_" + nonce + "_" + SIG
        其中 nonce 为最小非负整数，使 sha256(SIG + str(nonce)) 以 DIFF 开头。
    """
    m_ts = re.search(r'var TS = "(\d+)"', html_text)
    m_sig = re.search(r'SIG = "([0-9a-fA-F]{16,})"', html_text)
    m_diff = re.search(r'DIFF = "([0-9a-fA-F]+)"', html_text)
    m_mode = re.search(r'MODE = "(\w+)"', html_text)
    m_pow = re.search(r'var POW = "([^"]+)"', html_text)
    if not (m_ts and m_sig and m_diff and m_mode and m_pow):
        return None
    ts, sig, diff, mode, pow_name = m_ts.group(1), m_sig.group(1), m_diff.group(1), m_mode.group(1), m_pow.group(1)
    t0 = time.monotonic()
    for i in range(max_iters):
        if i and i % 8192 == 0 and time.monotonic() - t0 > budget_s:
            return None
        digest = hashlib.sha256((sig + str(i)).encode("utf-8", "ignore")).hexdigest()
        if digest.startswith(diff):
            return pow_name, f"{ts}_{mode}_{i}_{sig}"
    return None


class AntiDetectFetcher:
    """带反检测能力的 HTTP 抓取器（线程安全，进程内复用）。"""

    def __init__(self) -> None:
        self._sessions: dict[str, Any] = {}
        self._session_lock = threading.Lock()
        self._warmed: dict[str, float] = {}
        self._limiter = _DomainRateLimiter()
        self._proxy_pool = _ProxyPool()
        self._health = _SiteHealth()
        # 统计
        self._stat_lock = threading.Lock()
        self.stats: dict[str, int] = {
            "requests": 0,
            "pow_solved": 0,
            "challenges": 0,
            "retries": 0,
            "proxy_uses": 0,
        }

    # 兼容外部调用的只读健康快照
    def health_snapshot(self) -> dict[str, Any]:
        return self._health.snapshot()

    def _session(self, host: str):
        with self._session_lock:
            s = self._sessions.get(host)
            if s is None:
                if cffi_requests is not None:
                    s = cffi_requests.Session()
                else:  # pragma: no cover
                    import requests as _rq  # type: ignore
                    s = _rq.Session()
                self._sessions[host] = s
            return s

    def _warm(self, url: str, host: str, referer: str) -> None:
        """首次访问某域名时先访问首页拿 Cookie（10 分钟内不重复暖身）。"""
        now = time.monotonic()
        with self._session_lock:
            if now - self._warmed.get(host, 0.0) < 600.0:
                return
        try:
            parsed = urlparse(url)
            base = f"{parsed.scheme}://{parsed.netloc}/"
            sess = self._session(host)
            profile = random.choice(_PROFILES)
            headers = _headers_for(profile)
            self._limiter.acquire(host)
            kwargs: dict[str, Any] = {"headers": headers, "timeout": 5.0, "allow_redirects": True}
            if profile.get("impersonate"):
                kwargs["impersonate"] = profile["impersonate"]
            sess.get(base, **kwargs)
        except Exception:
            pass
        finally:
            with self._session_lock:
                self._warmed[host] = time.monotonic()

    def _bump(self, key: str) -> None:
        with self._stat_lock:
            self.stats[key] = self.stats.get(key, 0) + 1

    def fetch(
        self,
        url: str,
        *,
        referer: str = "",
        timeout: float = 6.0,
        max_attempts: int = 2,
        kind: str = "html",
        site_id: str = "",
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """抓取 URL，自动处理限速 / 指纹 / 退避 / 挑战 / PoW。

        返回 {"ok", "status", "text", "url", "error", "challenge", "elapsed_ms"}。
        """
        t0 = time.monotonic()
        host = urlparse(url).netloc
        result: dict[str, Any] = {
            "ok": False,
            "status": 0,
            "text": "",
            "url": url,
            "error": "",
            "challenge": False,
            "elapsed_ms": 0,
        }
        if kind == "html":
            self._warm(url, host, referer)

        last_error = ""
        for attempt in range(max(1, max_attempts)):
            if deadline is not None:
                remain = deadline - time.monotonic()
                if remain <= 0.7:
                    last_error = last_error or "budget exhausted"
                    break
                timeout = min(timeout, max(0.9, remain - 0.2))
            if attempt > 0:
                self._bump("retries")
                backoff = 0.5 * (2 ** (attempt - 1)) + random.uniform(0.0, 0.6)
                time.sleep(min(backoff, max(0.0, (deadline - time.monotonic() - 0.8)) if deadline else backoff))
            self._limiter.acquire(host)
            profile = random.choice(_PROFILES)
            headers = _headers_for(profile, referer=referer or "")
            if referer:
                headers["Referer"] = referer
                headers["Sec-Fetch-Site"] = "same-origin" if urlparse(referer).netloc == host else "cross-site"
            proxy = self._proxy_pool.pick()
            if proxy:
                self._bump("proxy_uses")
            sess = self._session(host)
            self._bump("requests")
            try:
                kwargs: dict[str, Any] = {
                    "headers": headers,
                    "timeout": timeout,
                    "allow_redirects": True,
                }
                if profile.get("impersonate"):
                    kwargs["impersonate"] = profile["impersonate"]
                if proxy:
                    kwargs["proxies"] = {"http": proxy, "https": proxy}
                if not cffi_requests:  # pragma: no cover
                    kwargs.pop("impersonate", None)
                resp = sess.get(url, **kwargs)
                status = int(resp.status_code)
                text = resp.text or ""
                result["status"] = status
                result["url"] = str(resp.url)

                # 1) Proof-of-Work 挑战：求解后写 Cookie 并立即重放
                if status in (403, 429, 503) and _POW_MARKER in text and _POW_MARKER2 in text:
                    solved = _solve_pow(text)
                    if solved:
                        pow_name, pow_value = solved
                        try:
                            for d_cookie in {host, urlparse(url).netloc, "." + ".".join(host.split(".")[-2:])}:
                                try:
                                    sess.cookies.set(pow_name, pow_value, domain=d_cookie, path="/")
                                except Exception:
                                    pass
                        except Exception:
                            pass
                        self._bump("pow_solved")
                        _log("PoW solved", host, pow_name)
                        # 用同一指纹、带上 Cookie 立即重放（不计入退避）
                        try:
                            kwargs.pop("proxies", None)
                            resp2 = sess.get(
                                url,
                                headers=_headers_for(profile, referer=referer or ""),
                                timeout=timeout,
                                allow_redirects=True,
                                **({"impersonate": profile["impersonate"]} if profile.get("impersonate") else {}),
                            )
                            status = int(resp2.status_code)
                            text = resp2.text or ""
                            result["status"] = status
                            result["url"] = str(resp2.url)
                        except Exception as exc:  # pragma: no cover
                            last_error = f"pow replay: {exc}"

                # 2) 普通反爬挑战：记录、退避重试（换指纹）
                if _looks_like_challenge(status, text):
                    self._bump("challenges")
                    result["challenge"] = True
                    last_error = f"HTTP {status} 反爬挑战"
                    if attempt < max_attempts - 1:
                        continue
                    result["error"] = last_error
                    result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
                    self._proxy_pool.mark_bad(proxy)
                    return result

                if status == 200 and len(text) > 200:
                    result.update(ok=True, text=text, error="")
                    result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
                    return result

                last_error = f"HTTP {status} (len={len(text)})"
                if status in (404, 410):
                    break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
                self._proxy_pool.mark_bad(proxy)
                continue

        result["error"] = last_error or "request failed"
        result["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return result


# ─── 站点定义 ────────────────────────────────────────────────
@dataclass
class Site:
    id: str
    name: str
    kind: str  # "video" | "pan"
    base_urls: list[str]
    search: str  # URL 模板，含 {base} 与 {q}
    parser: str
    timeout: float = 6.0
    enabled: bool = True
    tags: list[str] = field(default_factory=list)


SITES: list[Site] = [
    # ── 在线视频站点 ──
    Site(
        id="libvio",
        name="LIBVIO",
        kind="video",
        base_urls=["https://www.libvio.io"],
        search="{base}/search/-------------.html?wd={q}",
        parser="stui",
        timeout=7.0,
        tags=["影视", "在线播放"],
    ),
    Site(
        id="zxzj",
        name="在线之家",
        kind="video",
        base_urls=["https://www.zxzj.run", "https://www.zxzjys.com"],
        search="{base}/vodsearch/{q}-------------.html",
        parser="stui",
        timeout=6.0,
        tags=["美剧", "日韩剧", "在线播放"],
    ),
    Site(
        id="88ys",
        name="88影视网",
        kind="video",
        base_urls=["https://www.88ystv.net"],
        search="{base}/vod-search-pg-1-wd-{q}.html",
        parser="88ys",
        timeout=6.0,
        tags=["电影", "剧集", "在线播放"],
    ),
    Site(
        id="ikanbot",
        name="爱看机器人",
        kind="video",
        base_urls=["https://www.ikanbot.com"],
        search="{base}/search?q={q}",
        parser="ikanbot",
        timeout=6.0,
        tags=["影视聚合", "在线播放"],
    ),
    Site(
        id="5dy10",
        name="555电影",
        kind="video",
        base_urls=["https://www.555k31.com", "https://www.555k41.com", "https://5k12.top", "https://www.5k20.top"],
        search="{base}/vodsearch/{q}-------------.html",
        parser="module",
        timeout=4.0,
        tags=["电影", "剧集", "在线播放"],
    ),
    # ── 网盘资源站点 ──
    Site(
        id="panso",
        name="盘搜VIP",
        kind="pan",
        base_urls=["https://panso.vip", "https://www.panso.vip"],
        search="{base}/search?q={q}",
        parser="search-item",
        timeout=6.0,
        tags=["夸克网盘", "百度网盘", "阿里云盘"],
    ),
    Site(
        id="pansouso",
        name="盘搜搜",
        kind="pan",
        base_urls=["https://pansouso.com", "https://www.pansouso.com"],
        search="{base}/search?q={q}",
        parser="search-item",
        timeout=6.0,
        tags=["夸克网盘", "百度网盘", "阿里云盘"],
    ),
]

KIND_LABEL = {"video": "在线视频", "pan": "网盘资源"}


# ─── 工具函数 ────────────────────────────────────────────────
def _clean_text(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _abs_url(base: str, url: str) -> str:
    try:
        return urljoin(base.rstrip("/") + "/", (url or "").strip())
    except Exception:
        return url or ""


def _is_placeholder_img(src: str) -> bool:
    s = (src or "").strip().lower()
    return (not s) or s.startswith("data:") or "svg" in s[:60] or s.startswith("about:")


def _norm_title(t: str) -> str:
    return re.sub(r"[\s\-_·:：,，.。!！?？()（）\[\]【】]+", "", (t or "").lower())


# ─── 解析器 ──────────────────────────────────────────────────
def _parse_stui(html_text: str, base_url: str, site: Site) -> list[dict[str, Any]]:
    """stui-vodlist 模板（LIBVIO / 在线之家 等）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html_text, "html.parser")
        items = soup.select("ul.stui-vodlist.clearfix > li") or soup.select("ul.stui-vodlist > li")
        for li in items:
            thumb = li.select_one("a.stui-vodlist__thumb") or li.select_one("a[href*='/detail/'], a[href*='/voddetail/']")
            if not thumb:
                continue
            href = (thumb.get("href") or "").strip()
            if not href or href in seen:
                continue
            seen.add(href)
            title = _clean_text(thumb.get("title") or "")
            if not title:
                title = _clean_text(thumb.get_text(" ", strip=True))
            if not title:
                continue
            cover = ""
            img = thumb if thumb.name == "img" else thumb.find("img")
            if img is not None:
                cover = img.get("data-original") or img.get("data-src") or img.get("src") or ""
            if _is_placeholder_img(cover):
                cover = ""
            li_text = _clean_text(li.get_text(" ", strip=True))
            status = ""
            m = re.search(r"(已完结|连载中|更新至\s*\d+\s*[集话期]?|全\s*\d+\s*集|\d+\s*集全|HD|BD|4K|高清|超清|TC|TS)", li_text)
            if m:
                status = m.group(1)
            desc = li_text[:260] if li_text else title
            out.append(
                {
                    "title": title,
                    "href": _abs_url(base_url, href),
                    "cover": _abs_url(base_url, cover) if cover else "",
                    "category": KIND_LABEL["video"],
                    "status": status,
                    "description": desc,
                }
            )
    else:  # pragma: no cover - 无 bs4 时正则兜底
        for m in re.finditer(r'<a[^>]+href="([^"]*(?:/detail/|/voddetail/)[^"]*)"[^>]*title="([^"]+)"', html_text):
            href, title = m.group(1), _clean_text(m.group(2))
            if href in seen or not title:
                continue
            seen.add(href)
            out.append(
                {
                    "title": title,
                    "href": _abs_url(base_url, href),
                    "cover": "",
                    "category": KIND_LABEL["video"],
                    "status": "",
                    "description": title,
                }
            )
    return out


def _parse_ikanbot(html_text: str, base_url: str, site: Site) -> list[dict[str, Any]]:
    """爱看机器人：div.media 列表，标题含年份，span.label 为线路数。"""
    out: list[dict[str, Any]] = []
    if BeautifulSoup is None:  # pragma: no cover
        return out
    soup = BeautifulSoup(html_text, "html.parser")
    seen: set[str] = set()
    for block in soup.select("div.media"):
        a = block.select_one("h5.media-heading a.title-text") or block.select_one("a.title-text") or block.select_one("a.cover-link")
        if not a:
            continue
        href = (a.get("href") or "").strip()
        if not href or href in seen:
            continue
        seen.add(href)
        raw_title = _clean_text(a.get_text(" ", strip=True))
        year = ""
        title = raw_title
        m = re.search(r"(\d{4})\s*$", raw_title)
        if m:
            year = m.group(1)
            title = raw_title[: m.start()].strip() or raw_title
        img = block.select_one("img.media-pic") or block.select_one("img")
        cover = ""
        if img is not None:
            cover = img.get("data-src") or img.get("data-original") or img.get("src") or ""
        if _is_placeholder_img(cover):
            cover = ""
        label = block.select_one("span.label")
        status = _clean_text(label.get_text(" ", strip=True)).strip("[]【】") if label else year
        smalls = [_clean_text(s.get_text(" ", strip=True)) for s in block.select("span.small")]
        desc = " | ".join([s for s in smalls if s])[:260] or title
        out.append(
            {
                "title": title,
                "href": _abs_url(base_url, href),
                "cover": _abs_url(base_url, cover) if cover else "",
                "category": KIND_LABEL["video"],
                "status": status,
                "description": desc,
            }
        )
    return out


def _parse_module(html_text: str, base_url: str, site: Site) -> list[dict[str, Any]]:
    """555电影（module-card-item 模板）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if BeautifulSoup is None:  # pragma: no cover
        return out
    soup = BeautifulSoup(html_text, "html.parser")
    cards = soup.select(".module-card-item.module-item") or soup.select(".module-card-item") or soup.select(".module-item")
    for card in cards:
        detail = card.select_one('a[href*="/voddetail/"]')
        if not detail:
            continue
        href = (detail.get("href") or "").strip()
        if not href or href in seen:
            continue
        seen.add(href)
        title = ""
        t_el = card.select_one(".module-card-item-title, .module-item-title")
        if t_el:
            title = _clean_text(t_el.get_text(" ", strip=True))
        if not title:
            title = _clean_text(detail.get("title") or detail.get_text(" ", strip=True))
        if not title or title in {"详情", "播放"}:
            for link in card.select('a[href*="/voddetail/"]'):
                cand = _clean_text(link.get("title") or link.get_text(" ", strip=True))
                if cand and cand not in {"详情", "播放"}:
                    title = cand
                    break
        if not title:
            continue
        img = card.find("img")
        cover = ""
        if img is not None:
            cover = img.get("data-original") or img.get("data-src") or img.get("src") or ""
        if _is_placeholder_img(cover):
            cover = ""
        card_text = _clean_text(card.get_text(" ", strip=True))
        parts = [p for p in card_text.split(" ") if p and p not in {"播放", "详情"}]
        category = parts[0] if parts else KIND_LABEL["video"]
        status = parts[1] if len(parts) > 1 else ""
        desc = re.sub(r"^(电影|连续剧|动漫|综艺|纪录片|视频)\s+", "", card_text)
        desc = re.sub(r"\s*(播放|详情)\s*$", "", desc).strip()
        out.append(
            {
                "title": title,
                "href": _abs_url(base_url, href),
                "cover": _abs_url(base_url, cover) if cover else "",
                "category": KIND_LABEL["video"] if category in {"电影", "连续剧", "动漫", "综艺", "纪录片", "视频"} else category,
                "status": status,
                "description": (desc or title)[:260],
            }
        )
    return out


def _parse_search_item(html_text: str, base_url: str, site: Site) -> list[dict[str, Any]]:
    """盘搜VIP / 盘搜搜：article.search-item / div.search-item 通用结构。"""
    out: list[dict[str, Any]] = []
    if BeautifulSoup is None:  # pragma: no cover
        return out
    soup = BeautifulSoup(html_text, "html.parser")
    seen: set[str] = set()
    cards = soup.select("article.search-item") or soup.select("div.search-item") or soup.select(".search-item")
    for card in cards:
        a = card.select_one("a.search-item-title")
        if not a:
            continue
        href = (a.get("href") or "").strip()
        if not href or href in seen:
            continue
        seen.add(href)
        title = _clean_text(a.get("title") or a.get_text(" ", strip=True))
        if not title:
            continue
        logo = card.select_one(".search-item-logo")
        pan = ""
        if logo is not None:
            pan = _clean_text(logo.get("title") or logo.get("alt") or logo.get_text(" ", strip=True))
        info_el = card.select_one(".search-item-info")
        info = _clean_text(info_el.get_text(" ", strip=True)) if info_el else ""
        tags = [_clean_text(t.get_text(" ", strip=True)) for t in card.select(".search-item-tag")]
        meta_items = [_clean_text(s.get_text(" ", strip=True)) for s in card.select(".search-item-meta, .search-item-meta-item span, .search-item-meta-item")]
        share_date = ""
        share_user = ""
        for m in meta_items:
            if not m:
                continue
            if re.match(r"\d{4}-\d{2}-\d{2}", m):
                share_date = m[:10]
            elif m not in {pan, "屏蔽", "[屏蔽]"} and not m.startswith("i-") and not share_user:
                share_user = m
        user_el = card.select_one(".search-item-user a, .search-item-user-link")
        if user_el is not None:
            share_user = _clean_text(user_el.get_text(" ", strip=True)) or share_user
        if not pan:
            pan = "网盘"
        desc = info
        if tags:
            desc += " | 标签: " + ", ".join(tags[:6])
        if share_date:
            desc += " | 分享时间: " + share_date
        if share_user:
            desc += " | 分享者: " + share_user
        status = pan
        if share_date:
            status = f"{pan} · {share_date}"
        out.append(
            {
                "title": title,
                "href": _abs_url(base_url, href),
                "cover": "",
                "category": KIND_LABEL["pan"],
                "status": status,
                "description": desc.strip(" |")[:260],
                "pan": pan,
            }
        )
    return out


def _parse_88ys(html_text: str, base_url: str, site: Site) -> list[dict[str, Any]]:
    """88影视网：ul > li.p1.m1 卡片（a.link-hover 带 title / 封面 / 状态）。"""
    out: list[dict[str, Any]] = []
    if BeautifulSoup is None:  # pragma: no cover
        return out
    soup = BeautifulSoup(html_text, "html.parser")
    seen: set[str] = set()
    for li in soup.select("li.p1.m1") or soup.select(".index-area li"):
        a = li.select_one("a.link-hover") or li.select_one("a[title]") or li.select_one("a[href]")
        if not a:
            continue
        href = (a.get("href") or "").strip()
        if not href or href in seen:
            continue
        seen.add(href)
        title = _clean_text(a.get("title") or "")
        if not title:
            name_el = li.select_one(".name")
            title = _clean_text(name_el.get_text(" ", strip=True)) if name_el else ""
        if not title:
            continue
        img = li.find("img")
        cover = ""
        if img is not None:
            cover = img.get("data-original") or img.get("data-src") or img.get("src") or ""
        if _is_placeholder_img(cover):
            cover = ""
        status_el = li.select_one("i")
        status = _clean_text(status_el.get_text(" ", strip=True)) if status_el else ""
        actor_parts = [_clean_text(x.get_text(" ", strip=True)) for x in li.select(".actor")]
        desc = " | ".join([x for x in actor_parts if x]) or title
        out.append(
            {
                "title": title,
                "href": _abs_url(base_url, href),
                "cover": _abs_url(base_url, cover) if cover else "",
                "category": KIND_LABEL["video"],
                "status": status,
                "description": desc[:260],
            }
        )
    return out


_PARSERS = {
    "stui": _parse_stui,
    "88ys": _parse_88ys,
    "ikanbot": _parse_ikanbot,
    "module": _parse_module,
    "search-item": _parse_search_item,
}


# ─── 结果缓存 ────────────────────────────────────────────────
_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 180.0
_CACHE_MAX = 256


def _cache_get(key: tuple[str, int]) -> dict[str, Any] | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if not item:
            return None
        ts, data = item
        if now - ts > _CACHE_TTL:
            _CACHE.pop(key, None)
            return None
        return data


def _cache_put(key: tuple[str, int], data: dict[str, Any]) -> None:
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            # 淘汰最旧的一批
            for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: max(1, _CACHE_MAX // 4)]:
                _CACHE.pop(k, None)
        _CACHE[key] = (time.monotonic(), data)


# ─── 爬虫主体 ────────────────────────────────────────────────
class CrawlerProvider:
    """外部搜索的「网络爬虫」搜索源。

    与 SearchProvider 接口一致：async search(keyword, page, page_size) -> dict
    """

    id = "crawler"
    name = "网络爬虫"
    enabled = True
    base_url = "https://www.libvio.io"

    TOTAL_BUDGET = 12.0  # 整体时间预算（秒），超时只返回已完成部分

    def __init__(self) -> None:
        self.fetcher = AntiDetectFetcher()
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="crawler")
        self._last_report: dict[str, Any] = {}

    # -- 单站点抓取（在线程池中执行）--------------------------------
    def _crawl_site(self, site: Site, keyword: str, page: int, page_size: int) -> dict[str, Any]:
        t0 = time.monotonic()
        # 单站总预算：站点 timeout + 1.5s 余量，避免某个站拖垮整轮搜索
        deadline = t0 + max(2.5, site.timeout + 1.5)
        report: dict[str, Any] = {
            "id": site.id,
            "name": site.name,
            "kind": site.kind,
            "ok": False,
            "count": 0,
            "ms": 0,
            "error": "",
            "status": "error",
        }
        q = quote(keyword, safe="")
        items: list[dict[str, Any]] = []
        last_err = ""
        last_challenge = False
        reachable = False  # 是否成功拿到搜索页（拿到但 0 条 ≠ 站点失败）
        for base in site.base_urls[:2]:
            remain = deadline - time.monotonic()
            if remain <= 1.0:
                last_err = last_err or "budget exhausted"
                break
            url = site.search.format(base=base.rstrip("/"), q=q)
            referer = base.rstrip("/") + "/"
            r = self.fetcher.fetch(
                url,
                referer=referer,
                timeout=min(site.timeout, max(1.5, remain - 0.4)),
                max_attempts=2,
                site_id=site.id,
                deadline=deadline,
            )
            if r.get("ok"):
                reachable = True
                parser = _PARSERS.get(site.parser)
                if parser:
                    try:
                        items = parser(r["text"], base.rstrip("/"), site)
                    except Exception as exc:  # pragma: no cover
                        last_err = f"parse: {exc}"
                        items = []
                if items:
                    break
                last_err = last_err or "未解析到结果"
                last_challenge = bool(r.get("challenge"))
            else:
                last_err = r.get("error") or "request failed"
                last_challenge = bool(r.get("challenge"))

        if items:
            self.fetcher._health.success(site.id)
            report.update(ok=True, count=len(items), status="ok")
        elif reachable and not last_challenge:
            # 搜索页正常返回、只是没有匹配结果：算站点可用，不计入失败/冷却
            self.fetcher._health.success(site.id)
            report.update(ok=True, count=0, status="empty", error="无匹配结果")
        else:
            self.fetcher._health.failure(site.id)
            report.update(ok=False, count=0, error=last_err[:120], status="challenge" if last_challenge else "error")
        report["ms"] = int((time.monotonic() - t0) * 1000)
        return {"report": report, "items": items}

    # -- 同步主流程（在线程池中调用）------------------------------
    def search_sync(self, keyword: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        keyword = (keyword or "").strip()
        if not keyword:
            return {"ok": True, "results": [], "count": 0, "sites": [], "sites_total": 0, "sites_ok": 0, "elapsed_ms": 0}
        # 爬虫一次性抓全部结果（分页由聚合层切片），缓存键不带 page —— 翻页直接命中缓存
        cache_key = (keyword.lower(), page_size)
        cached = _cache_get(cache_key)
        if cached is not None:
            out = dict(cached)
            out["cached"] = True
            return out

        t0 = time.monotonic()
        deadline = t0 + self.TOTAL_BUDGET

        # 冷却中的站点跳过；如果全部在冷却，则忽略冷却做半开重试
        sites = [s for s in SITES if s.enabled]
        active = [s for s in sites if not self.fetcher._health.in_cooldown(s.id)]
        if not active:
            active = sites
        incognito = not any(not self.fetcher._health.in_cooldown(s.id) for s in sites)

        futs = {self._pool.submit(self._crawl_site, s, keyword, page, page_size): s for s in active}
        pending = set(futs)
        reports: list[dict[str, Any]] = []
        items_by_site: dict[str, list[dict[str, Any]]] = {}
        while pending:
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            done, pending = cf_wait(pending, timeout=remain, return_when=FIRST_COMPLETED)
            for f in done:
                site = futs[f]
                try:
                    res = f.result()
                except Exception as exc:  # pragma: no cover
                    res = {"report": {"id": site.id, "name": site.name, "kind": site.kind, "ok": False, "count": 0,
                                      "ms": int((time.monotonic() - t0) * 1000), "error": str(exc)[:120], "status": "error"},
                           "items": []}
                reports.append(res["report"])
                items_by_site[site.id] = res["items"]

        for f in pending:
            site = futs[f]
            reports.append({"id": site.id, "name": site.name, "kind": site.kind, "ok": False, "count": 0,
                            "ms": int((time.monotonic() - t0) * 1000), "error": "timeout", "status": "timeout"})

        # 合并结果：先按站点顺序（视频 → 网盘），再做相关性排序与去重
        kw_norm = _norm_title(keyword)
        merged: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        seen_titles: set[str] = set()
        for site in active:
            for item in items_by_site.get(site.id, []):
                href = item.get("href") or ""
                nt = _norm_title(item.get("title") or "")
                if not href or not nt:
                    continue
                key_url = href.split("#")[0].rstrip("/")
                if key_url in seen_urls:
                    continue
                # 跨站标题去重：仅对短标题（避免误杀同名不同资源）做完全一致判断
                if len(nt) >= 2 and nt in seen_titles:
                    continue
                seen_urls.add(key_url)
                seen_titles.add(nt)
                rid = "crawler:" + site.id + ":" + hashlib.md5(key_url.encode("utf-8", "ignore")).hexdigest()[:10]
                merged.append(
                    {
                        "id": rid,
                        "title": item["title"],
                        "source": site.name,
                        "provider": "crawler",
                        "category": item.get("category") or KIND_LABEL.get(site.kind, "资源"),
                        "status": item.get("status") or "",
                        "description": item.get("description") or item["title"],
                        "cover": item.get("cover") or "",
                        "source_url": href,
                        "actions": ["copy", "fill_download"],
                        "site": site.id,
                        "kind": site.kind,
                    }
                )

        # 相关性：标题包含关键词的排前面；同分保持站点顺序（稳定排序）
        def _score(r: dict[str, Any]) -> int:
            t = _norm_title(r.get("title", ""))
            s = 0
            if kw_norm and kw_norm in t:
                s += 2
            if kw_norm and (t.startswith(kw_norm) or kw_norm.startswith(t)):
                s += 1
            return -s

        merged.sort(key=_score)

        reports.sort(key=lambda r: (0 if r.get("kind") == "video" else 1, -int(r.get("count") or 0)))
        sites_ok = sum(1 for r in reports if r.get("ok"))
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        data = {
            "ok": bool(merged) or sites_ok > 0,
            "results": merged,
            "count": len(merged),
            "sites": reports,
            "sites_total": len(active),
            "sites_ok": sites_ok,
            "elapsed_ms": elapsed_ms,
            "incognito": incognito,
            "cached": False,
            "stats": dict(self.fetcher.stats),
        }
        if merged:
            _cache_put(cache_key, data)
        self._last_report = data
        _log(
            f"keyword={keyword!r} sites={sites_ok}/{len(active)} results={len(merged)} "
            f"elapsed={elapsed_ms}ms pow={self.fetcher.stats.get('pow_solved', 0)} "
            f"challenges={self.fetcher.stats.get('challenges', 0)}"
        )
        return data

    async def search(self, keyword: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        import asyncio

        return await asyncio.to_thread(self.search_sync, keyword, page, page_size)

    # 给 API 的补充信息（前端可展示爬虫状态）
    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "sites": [{"id": s.id, "name": s.name, "kind": s.kind, "tags": s.tags} for s in SITES],
            "stats": dict(self.fetcher.stats),
            "health": self.fetcher.health_snapshot(),
        }


CRAWLER = CrawlerProvider()
