"""外部搜索 Provider 模块。

每个搜索源只需要实现统一的 search(keyword, page, page_size) 方法，
并返回统一结果结构，前端不关心外部网站的页面结构。
"""

from __future__ import annotations

import asyncio
import contextvars
import random
import re
import socket
import time
from dataclasses import dataclass
from html import unescape
from typing import Any
from urllib.parse import quote, urljoin
from backend.web_crawler import CRAWLER as _CRAWLER


@dataclass
class SearchProvider:
    id: str
    name: str
    base_url: str
    enabled: bool = True

    async def search(self, keyword: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        raise NotImplementedError


# ─── 外部搜索整体时间预算（秒）─────────────────────────────
# 搜索源再慢也不能把整次搜索拖死：到点就返回已经完成的源，未完成的标记 timeout。
SEARCH_TOTAL_BUDGET = 14.0
PROVIDER_TIMEOUT = 12.0

_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("external_search_deadline", default=None)


def _budget_left(default: float = 0.0) -> float:
    """距离本次外部搜索截止还有多少秒；未设置截止时间时返回 default。"""
    deadline = _DEADLINE.get()
    if deadline is None:
        return default
    return max(0.0, deadline - time.monotonic())


def _clean_text(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _abs_url(base_url: str, url: str) -> str:
    return urljoin(base_url.rstrip("/") + "/", url or "")


# ─── 浏览器指纹模拟 ─────────────────────────────────────────

# User-Agent 池：随机轮换以减少指纹关联
_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

# 浏览器级请求头模板
_BROWSER_HEADERS_TEMPLATE = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "DNT": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

# requests.Session 池：每个会话自动管理 Cookie
_SESSION = None


def _get_session():
    global _SESSION
    if _SESSION is None:
        import requests
        _SESSION = requests.Session()
        _SESSION.headers.update(_BROWSER_HEADERS_TEMPLATE)
        # 限制连接池，避免资源泄漏
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        adapter = HTTPAdapter(pool_connections=2, pool_maxsize=4,
                              max_retries=Retry(total=1, backoff_factor=0.5))
        _SESSION.mount("https://", adapter)
        _SESSION.mount("http://", adapter)
    return _SESSION


def _build_headers(referer: str = "") -> dict[str, str]:
    """每次请求随机生成一组浏览器级请求头。"""
    headers = dict(_BROWSER_HEADERS_TEMPLATE)
    headers["User-Agent"] = random.choice(_UA_POOL)
    # 随机微调 Accept-Language
    if random.random() < 0.3:
        headers["Accept-Language"] = "zh-CN,zh;q=0.9"
    if referer:
        headers["Referer"] = referer
        headers["Sec-Fetch-Site"] = "same-origin" if referer else "none"
    return headers


def _fetch_url(url: str, timeout: int = 15, referer: str = "") -> str | None:
    """使用 requests.Session + 浏览器级头 + curl_cffi 指纹获取 URL。

    优先用 curl_cffi（真实浏览器 TLS 指纹），
    回退到 requests（标准 TLS 指纹但有 Cookie 持久化）。
    """
    headers = _build_headers(referer)
    try:
        # 方案 A：curl_cffi — 模拟 Chrome 真实 TLS 指纹 (JA3)
        from curl_cffi import requests as c_req
        resp = c_req.get(url, headers=headers, timeout=timeout,
                         impersonate="chrome131", verify=False)
        if resp.status_code == 200 and resp.text and len(resp.text) > 500:
            # 同步 Cookie 到 _SESSION
            for c in resp.cookies:
                _get_session().cookies.set(c.name, c.value)
            return resp.text
        return None
    except Exception:
        pass

    try:
        # 方案 B：requests.Session — Cookie 持久化 + 标准 TLS
        session = _get_session()
        # 先访问首页获取 Cookie（如果 referer 为空且是首次访问）
        if not referer:
            try:
                from urllib.parse import urlparse
                base = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
                session.get(base, headers=headers, timeout=timeout//2)
            except Exception:
                pass
        resp = session.get(url, headers=headers, timeout=timeout)
        if resp.status_code == 200 and resp.text and len(resp.text) > 500:
            return resp.text
        return None
    except Exception:
        return None


def _paced_delay(base: float = 0.5, jitter: float = 1.0) -> None:
    """随机延迟，模拟人类浏览间隔，避免触发限频；超出搜索预算时不再等待。"""
    delay = base + random.uniform(0, jitter)
    if _DEADLINE.get() is not None:
        remain = _budget_left()
        if remain <= 1.2:
            return
        delay = min(delay, remain - 1.0)
    time.sleep(max(0.0, delay))


def _fetch_with_retry(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 12,
    max_retries: int = 2,
    retry_delay: float = 1.0,
) -> str | None:
    """带重试和延迟的 URL 获取，返回 HTML 或 None。

    改进：
    - 不再使用 urllib（缺浏览器指纹），改用 _fetch_url
    - 每次重试前随机延迟
    - 首次重试使用较短延迟
    """
    last_err = None
    for attempt in range(max_retries):
        if _DEADLINE.get() is not None:
            remain = _budget_left()
            if remain <= 1.2:
                break
            timeout = max(1, min(int(timeout), int(remain - 0.3)))
        if attempt > 0:
            _paced_delay(retry_delay, 1.5)
        html = _fetch_url(url, timeout=timeout)
        if html:
            return html
        last_err = f"attempt {attempt+1} failed"
    return None


class FiveDyProvider(SearchProvider):
    """555电影搜索 Provider。

    只提取搜索结果的标题、状态、封面、摘要等关键信息，不向前端暴露外部详情页内容。
    使用多个备选域名以提高可用性。启动时会从官方发布页的 data-info 中提取最新域名列表。
    """

    # 静态域名兜底（当发布页无法获取时的 fallback）
    BASE_URLS = [
        "https://www.555k31.com",
        "https://www.555k41.com",
        "https://5k12.top",
        "https://www.5k20.top",
    ]

    # 发布页 URL，用于动态获取最新域名列表
    RELEASE_PAGE_URLS = [
        "https://55dy50.com",
        "https://www.55dy50.com",
        "https://55dy19.com",
    ]

    def __init__(self) -> None:
        # 已由「网络爬虫」整合（反检测更强），默认停用，保留代码作为兜底
        super().__init__(id="5dy10", name="555电影", base_url=self.BASE_URLS[0], enabled=False)
        self._bootstrapped = False

    def _bootstrap_domains(self) -> None:
        """从发布页 data-info 中提取最新视频站域名，动态更新 BASE_URLS。"""
        import base64, json

        bootstrap_urls = []
        for page_url in self.RELEASE_PAGE_URLS:
            html = _fetch_with_retry(page_url, timeout=8, max_retries=1, retry_delay=0.5)
            if not html:
                continue
            m = re.search(r'data-info="([^"]+)"', html)
            if not m:
                continue
            try:
                decoded = base64.b64decode(m.group(1)).decode("utf-8")
                data = json.loads(decoded)
                extracted = []
                for key in ["site_main", "site_1", "site_2", "site_3"]:
                    domain = data.get(key, "")
                    if domain and not domain.startswith("http"):
                        extracted.append(f"https://{domain}")
                    elif domain:
                        extracted.append(domain)
                if extracted:
                    bootstrap_urls = extracted
                    self._bootstrapped = True
                    break
            except Exception:
                continue

        if bootstrap_urls:
            # 将动态提取的域名放在前面，静态兜底放后面
            self.BASE_URLS = bootstrap_urls + [u for u in self.BASE_URLS if u not in bootstrap_urls]
            self.base_url = self.BASE_URLS[0]

    async def search(self, keyword: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return await asyncio.to_thread(self._search_sync, keyword, page, page_size)

    def _search_sync(self, keyword: str, page: int, page_size: int) -> dict[str, Any]:
        keyword = (keyword or "").strip()
        if not keyword:
            return {"ok": True, "results": [], "count": 0}

        html = None
        last_err = None

        # 第1轮：优先使用静态 BASE_URLS（域名间添加随机延迟避免限频）
        for i, base_url in enumerate(self.BASE_URLS):
            if i > 0:
                _paced_delay(0.8, 1.2)
            url = f"{base_url}/vodsearch/{quote(keyword, safe='')}-------------.html"
            html = _fetch_with_retry(url, timeout=10, max_retries=2, retry_delay=0.5)
            if html:
                self.base_url = base_url
                break
            last_err = f"域名 {base_url} 请求失败"

        # 第2轮：静态域名全部无效，尝试从发布页动态获取最新域名并重试
        if not html:
            self._bootstrap_domains()
            for i, base_url in enumerate(self.BASE_URLS):
                if i > 0:
                    _paced_delay(1.0, 1.5)
                url = f"{base_url}/vodsearch/{quote(keyword, safe='')}-------------.html"
                html = _fetch_with_retry(url, timeout=10, max_retries=2, retry_delay=0.5)
                if html:
                    self.base_url = base_url
                    break
                last_err = f"域名 {base_url} 请求失败"

        if not html:
            return {"ok": False, "results": [], "count": 0, "error": f"获取搜索结果失败: {last_err}"}

        results = self._parse_results(html, page_size)
        return {
            "ok": True if results else False,
            "results": results,
            "count": len(results),
            "provider_url": self.base_url,
        }

    def _parse_results(self, html: str, page_size: int) -> list[dict[str, Any]]:
        try:
            from bs4 import BeautifulSoup
        except Exception:
            return self._parse_results_fallback(html, page_size)

        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select(".module-card-item.module-item")
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        for card in cards:
            detail = card.select_one('a[href*="/voddetail/"]')
            if not detail:
                continue
            href = detail.get("href") or ""
            if not href or href in seen:
                continue
            seen.add(href)

            img = card.find("img")
            title_el = card.select_one(".module-card-item-title, .module-item-title")
            title = _clean_text(title_el.get_text(" ", strip=True) if title_el else "")
            if not title:
                title = _clean_text(detail.get("title") or detail.get_text(" ", strip=True))
            if not title or title in {"详情", "播放"}:
                links = card.select('a[href*="/voddetail/"]')
                for link in links:
                    candidate = _clean_text(link.get("title") or link.get_text(" ", strip=True))
                    if candidate and candidate not in {"详情", "播放"}:
                        title = candidate
                        break
            if not title:
                continue

            # 提取封面：优先 data-original（懒加载真实地址），其次 data-src、src
            cover_url = ""
            if img:
                cover_url = img.get("data-original") or img.get("data-src") or img.get("src") or ""
            if cover_url:
                cover_url = _abs_url(self.base_url, cover_url)

            card_text = _clean_text(card.get_text(" ", strip=True))
            parts = [p for p in card_text.split(" ") if p and p not in {"播放", "详情"}]
            category = parts[0] if parts else "视频"
            status = parts[1] if len(parts) > 1 else ""
            description = card_text
            description = re.sub(r"^(电影|连续剧|动漫|综艺|纪录片|视频)\s+", "", description)
            description = re.sub(r"\s*(播放|详情)\s*$", "", description).strip()

            results.append(
                {
                    "id": f"5dy10:{href.strip('/')}",
                    "title": title,
                    "source": self.name,
                    "provider": self.id,
                    "category": category,
                    "status": status,
                    "description": description[:260],
                    "cover": cover_url,
                    "source_url": _abs_url(self.base_url, href),
                    "actions": ["copy", "fill_download"],
                }
            )
            if len(results) >= page_size:
                break
        return results

    def _parse_results_fallback(self, html: str, page_size: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        pattern = re.compile(r'<a[^>]+href="(?P<href>/voddetail/[^"]+)"[^>]*>(?P<body>.*?)</a>', re.S)
        for match in pattern.finditer(html):
            href = match.group("href")
            if href in seen:
                continue
            title = _clean_text(match.group("body"))
            if not title or title in {"详情", "播放"}:
                continue
            seen.add(href)
            results.append(
                {
                    "id": f"5dy10:{href.strip('/')}",
                    "title": title,
                    "source": self.name,
                    "provider": self.id,
                    "category": "视频",
                    "status": "",
                    "description": title,
                    "cover": "",
                    "source_url": _abs_url(self.base_url, href),
                    "actions": ["copy", "fill_download"],
                }
            )
            if len(results) >= page_size:
                break
        return results


class LibvioProvider(SearchProvider):
    """LIBVIO 搜索 Provider。

    URL 模式: /search/-------------.html?wd=关键词
    搜索结果在 <ul class="stui-vodlist clearfix"> 内的 <li> 中。
    使用多个备选域名以提高可用性。
    """

    BASE_URLS = ["https://www.libvio.io", "https://libvio.io", "https://www.libvio.info",
                 "https://libvio.cc", "https://www.libvio.cc"]

    def __init__(self) -> None:
        # 已由「网络爬虫」整合（自动解 PoW 挑战），默认停用，保留代码作为兜底
        super().__init__(id="libvio", name="LIBVIO", base_url=self.BASE_URLS[0], enabled=False)

    async def search(self, keyword: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return await asyncio.to_thread(self._search_sync, keyword, page, page_size)

    def _search_sync(self, keyword: str, page: int, page_size: int) -> dict[str, Any]:
        keyword = (keyword or "").strip()
        if not keyword:
            return {"ok": True, "results": [], "count": 0}

        html = None
        last_err = None
        for base_url in self.BASE_URLS:
            url = f"{base_url}/search/-------------.html?wd={quote(keyword, safe='')}"
            html = _fetch_with_retry(url, timeout=10, max_retries=2, retry_delay=0.5)
            if html:
                self.base_url = base_url
                break
            last_err = f"域名 {base_url} 请求失败"

        if not html:
            return {"ok": False, "results": [], "count": 0, "error": f"获取搜索结果失败: {last_err}"}

        results = self._parse_results(html, page_size)
        return {
            "ok": True if results else False,
            "results": results,
            "count": len(results),
            "provider_url": self.base_url,
        }

    def _parse_results(self, html: str, page_size: int) -> list[dict[str, Any]]:
        try:
            from bs4 import BeautifulSoup
        except Exception:
            return self._parse_results_fallback(html, page_size)

        soup = BeautifulSoup(html, "html.parser")
        items = soup.select("ul.stui-vodlist.clearfix > li")
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        for li in items:
            thumb = li.select_one("a.stui-vodlist__thumb")
            if not thumb:
                continue
            href = thumb.get("href") or ""
            if not href or href in seen:
                continue
            seen.add(href)

            title = _clean_text(thumb.get("title") or "")
            if not title:
                title_el = li.select_one('a[href*="/detail/"]:not(.stui-vodlist__thumb)')
                if title_el:
                    title = _clean_text(title_el.get_text(" ", strip=True))

            # 封面图片：尝试多个懒加载属性
            cover = thumb.get("data-original") or thumb.get("src") or thumb.get("data-src") or ""

            # 从 li 文本提取状态和分类
            li_text = _clean_text(li.get_text(" ", strip=True))
            status = ""
            category = "视频"
            if li_text:
                status_match = re.match(
                    r'(已完结|连载中|更新至\d+|4KDR下载|HD|BD|高清|TC|TS)',
                    li_text,
                )
                if status_match:
                    status = status_match.group(1)
                    rest = li_text[len(status):].strip()
                    score_match = re.match(r'([\d.]+)', rest)
                    if score_match:
                        status += " " + score_match.group(0)

            description = li_text[:260] if li_text else title

            results.append(
                {
                    "id": f"libvio:{href.strip('/')}",
                    "title": title,
                    "source": self.name,
                    "provider": self.id,
                    "category": category,
                    "status": status,
                    "description": description,
                    "cover": _abs_url(self.base_url, cover) if cover else "",
                    "source_url": _abs_url(self.base_url, href),
                    "actions": [],
                }
            )
            if len(results) >= page_size:
                break
        return results

    def _parse_results_fallback(self, html: str, page_size: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        # 匹配 <a class="stui-vodlist__thumb ..." href="/detail/...html" title="..." data-original="...">
        pattern = re.compile(
            r'<a[^>]*class="stui-vodlist__thumb[^"]*"[^>]*href="(?P<href>/detail/[^"]+)"[^>]*title="(?P<title>[^"]*)"[^>]*(?:data-original="(?P<cover>[^"]*)")?',
            re.I,
        )
        for match in pattern.finditer(html):
            href = match.group("href")
            if href in seen:
                continue
            title = _clean_text(match.group("title"))
            if not title:
                continue
            seen.add(href)
            cover = match.group("cover") or ""
            results.append(
                {
                    "id": f"libvio:{href.strip('/')}",
                    "title": title,
                    "source": self.name,
                    "provider": self.id,
                    "category": "视频",
                    "status": "",
                    "description": title,
                    "cover": _abs_url(self.base_url, cover) if cover else "",
                    "source_url": _abs_url(self.base_url, href),
                    "actions": [],
                }
            )
            if len(results) >= page_size:
                break
        return results


class PansoProvider(SearchProvider):
    """盘搜VIP (panso.vip) 网盘资源搜索 Provider。

    聚合多个网盘（夸克、百度、阿里等）的分享链接搜索。
    搜索结果包含网盘类型、分享时间、分享用户等元数据。
    """

    BASE_URLS = ["https://panso.vip", "https://www.panso.vip"]

    def __init__(self) -> None:
        # 已由「网络爬虫」整合（同时覆盖盘搜VIP + 盘搜搜），默认停用，保留代码作为兜底
        super().__init__(id="panso", name="盘搜VIP", base_url=self.BASE_URLS[0], enabled=False)

    async def search(self, keyword: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return await asyncio.to_thread(self._search_sync, keyword, page, page_size)

    def _search_sync(self, keyword: str, page: int, page_size: int) -> dict[str, Any]:
        keyword = (keyword or "").strip()
        if not keyword:
            return {"ok": True, "results": [], "count": 0}

        html = None
        last_err = None
        for base_url in self.BASE_URLS:
            url = f"{base_url}/search?q={quote(keyword, safe='')}"
            html = _fetch_with_retry(url, timeout=10, max_retries=2, retry_delay=0.5)
            if html:
                self.base_url = base_url
                break
            last_err = f"域名 {base_url} 请求失败"

        if not html:
            return {"ok": False, "results": [], "count": 0, "error": f"获取搜索结果失败: {last_err}"}

        results = self._parse_results(html, page_size)
        return {
            "ok": True if results else False,
            "results": results,
            "count": len(results),
            "provider_url": self.base_url,
        }

    def _parse_results(self, html: str, page_size: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        # 匹配 search-item 块
        # 每个 item 包含: head(logo+title), info, tags, metadata
        item_pattern = re.compile(
            r'<div class="search-item">'
            r'.*?<div class="search-item-head">'
            r'.*?<img[^>]*class="search-item-logo"[^>]*alt="([^"]*)"[^>]*>'
            r'.*?<a class="search-item-title"[^>]*href="([^"]*)"[^>]*title="([^"]*)"[^>]*>(.*?)</a>'
            r'.*?<p class="search-item-info">(.*?)</p>'
            r'.*?<div class="search-item-tags">(.*?)</div>'
            r'.*?<div class="search-item-metadata">(.*?)</div>'
            r'.*?</div>',
            re.S,
        )

        for match in item_pattern.finditer(html):
            disk_type = _clean_text(match.group(1))
            href = match.group(2)
            title = _clean_text(match.group(3))
            # 如果 title 为空，用链接文本
            if not title:
                title = _clean_text(re.sub(r"<[^>]+>", "", match.group(4)))

            if not href or href in seen:
                continue
            seen.add(href)

            info_html = match.group(5)
            info = _clean_text(re.sub(r"<[^>]+>", "", info_html))

            tags_html = match.group(6)
            # 提取标签文本
            tags = re.findall(r'<span>([^<]+)</span>', tags_html)
            tags_str = ", ".join(tags)

            meta_html = match.group(7)
            # 提取元数据: 网盘类型、日期、用户
            meta_items = re.findall(r'<span>([^<]+)</span>', meta_html)
            share_date = ""
            share_user = ""
            for m in meta_items:
                m = m.strip()
                if re.match(r"\d{4}-\d{2}-\d{2}", m):
                    share_date = m
                elif m and m not in {"屏蔽", "[屏蔽]"} and not m.startswith("i-"):
                    share_user = m

            # 构建描述
            description = info
            if tags_str:
                description += " | 标签: " + tags_str
            if share_date:
                description += " | 分享时间: " + share_date
            if share_user:
                description += " | 分享者: " + share_user

            results.append(
                {
                    "id": f"panso:{href.strip('/').replace('/', '_')}",
                    "title": title,
                    "source": self.name,
                    "provider": self.id,
                    "category": disk_type or "网盘资源",
                    "status": share_date[:10] if share_date else "",
                    "description": description[:260],
                    "cover": "",
                    "source_url": _abs_url(self.base_url, href),
                    "actions": ["copy", "fill_download"],
                }
            )
            if len(results) >= page_size:
                break

        return results



PROVIDERS: dict[str, SearchProvider] = {
    # ★ 网络爬虫：注册在这里即默认启用 —— 用户一启动外部搜索，爬虫就自动开跑
    #   （并发爬取在线视频站点 + 网盘资源站点，带反检测）
    "crawler": _CRAWLER,
    "5dy10": FiveDyProvider(),
    "libvio": LibvioProvider(),
    "panso": PansoProvider(),
}


def _norm_title_key(title: str) -> str:
    return re.sub(r"[\s\-_·:：,，.。!！?？()（）\[\]【】]+", "", (title or "").lower())


async def external_search(
    keyword: str,
    provider_ids: list[str] | None = None,
    page: int = 1,
    page_size: int = 20,
    budget: float = SEARCH_TOTAL_BUDGET,
) -> dict[str, Any]:
    """外部搜索聚合入口。

    约定：
      * 每个 provider 并发执行，并受整体时间预算（默认 14s）约束，超时只返回已完成部分；
      * 网络爬虫（crawler）默认参与 —— 「启动外部搜索即开启」；
      * 跨源结果按 URL + 标题去重，轮流取数保证每个源都有展示机会。
    """
    provider_ids = provider_ids or list(PROVIDERS.keys())
    selected = [PROVIDERS[pid] for pid in provider_ids if pid in PROVIDERS and PROVIDERS[pid].enabled]
    if not selected:
        selected = [p for p in PROVIDERS.values() if p.enabled]
    provider_reports: list[dict[str, Any]] = []
    all_results: list[dict[str, Any]] = []

    # 每个 provider 内部抓取更多结果（如100条），不限制在 page_size
    internal_page_size = 100

    deadline = time.monotonic() + max(1.0, budget)

    async def _search_one(provider: SearchProvider) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        t0 = time.monotonic()
        # 单源截止时间：既不超过全局预算，也不超过单源上限（留 0.6s 余量给结果回收）
        local_deadline = min(deadline, t0 + PROVIDER_TIMEOUT - 0.6)
        _DEADLINE.set(local_deadline)
        try:
            remain = max(0.5, local_deadline - time.monotonic())
            data = await asyncio.wait_for(
                provider.search(keyword, page, internal_page_size),
                timeout=remain + 0.3,
            )
            results = data.get("results", []) if data.get("ok") else []
            report: dict[str, Any] = {
                "id": provider.id,
                "name": provider.name,
                "ok": True,
                "count": len(results),
                "ms": int((time.monotonic() - t0) * 1000),
            }
            if provider.id == "crawler":
                # 网络爬虫：附带每站明细，前端用来展示「爬虫已开启 · 站点/命中」
                report.update(
                    {
                        "is_crawler": True,
                        "sites": data.get("sites", []),
                        "sites_total": data.get("sites_total", 0),
                        "sites_ok": data.get("sites_ok", 0),
                        "crawler_ms": data.get("elapsed_ms", 0),
                        "cached": data.get("cached", False),
                        "note": "启动外部搜索已自动开启",
                    }
                )
            return report, results
        except asyncio.TimeoutError:
            return (
                {
                    "id": provider.id,
                    "name": provider.name,
                    "ok": False,
                    "count": 0,
                    "error": "timeout",
                    "ms": int((time.monotonic() - t0) * 1000),
                },
                [],
            )
        except Exception as exc:  # noqa: BLE001
            return (
                {
                    "id": provider.id,
                    "name": provider.name,
                    "ok": False,
                    "count": 0,
                    "error": str(exc)[:160],
                    "ms": int((time.monotonic() - t0) * 1000),
                },
                [],
            )

    tasks = [asyncio.create_task(_search_one(p)) for p in selected]
    if tasks:
        done, pending = await asyncio.wait(tasks, timeout=max(0.5, deadline - time.monotonic()))
        for t in pending:
            t.cancel()
        finished_ids: set[str] = set()
        for t in done:
            try:
                report, results = t.result()
            except Exception:
                continue
            finished_ids.add(report["id"])
            provider_reports.append(report)
            all_results.extend(results)
        for p in selected:
            if p.id not in finished_ids:
                provider_reports.append(
                    {"id": p.id, "name": p.name, "ok": False, "count": 0, "error": "timeout", "ms": None}
                )
        # 报告顺序与 PROVIDERS 声明顺序一致（crawler 在最前）
        order = {p.id: i for i, p in enumerate(selected)}
        provider_reports.sort(key=lambda r: order.get(r.get("id"), 999))

    # 按 provider 分组，然后轮流取结果，确保每个 provider 都有展示机会
    provider_groups: dict[str, list[dict[str, Any]]] = {}
    for r in all_results:
        pid = r.get("provider", "unknown")
        provider_groups.setdefault(pid, []).append(r)

    # 轮流从每个 provider 取结果，同资源跨源去重（URL 或规范化标题相同视为重复）
    merged: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    provider_ids_ordered = list(provider_groups.keys())
    idx = 0
    while True:
        added = False
        for pid in provider_ids_ordered:
            group = provider_groups.get(pid, [])
            if idx < len(group):
                item = group[idx]
                added = True
                url_key = (item.get("source_url") or "").split("#")[0].rstrip("/")
                title_key = _norm_title_key(item.get("title") or "")
                dup = (url_key and url_key in seen_urls) or (len(title_key) >= 2 and title_key in seen_titles)
                if not dup:
                    if url_key:
                        seen_urls.add(url_key)
                    if title_key:
                        seen_titles.add(title_key)
                    merged.append(item)
        if not added:
            break
        idx += 1

    # 服务端分页：只返回当前页的结果
    total = len(merged)
    start = (page - 1) * page_size
    end = start + page_size
    page_results = merged[start:end]

    return {
        "ok": bool(provider_reports) or bool(merged),
        "keyword": keyword,
        "results": page_results,
        "total": total,
        "page": page,
        "page_size": page_size,
        "providers": provider_reports,
        "crawler": {
            "auto_started": True,
            "enabled": any(p.id == "crawler" for p in selected),
            "sites": next((r for r in provider_reports if r.get("id") == "crawler"), {}).get("sites", []),
        },
    }
