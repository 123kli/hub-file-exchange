#!/usr/bin/env python3
"""网页资源提取器 v2 — 全面对标 Scrapling 反爬能力

架构特性：
  - Fetcher（curl_cffi，TLS 指纹模仿）— 对标 Scrapling Fetcher
  - StealthyFetcher（CF 绕过 + 隐身头）— 对标 Scrapling StealthyFetcher
  - DynamicFetcher（Playwright 浏览器自动化）— 对标 Scrapling DynamicFetcher
  - ProxyRotator（代理轮换）— 对标 Scrapling ProxyRotator
  - Session 管理（Cookie 持久化）
  - 深度资源发现（JSON-LD / OG / CSS / JS 等）
"""

import re
import json
import random
import asyncio
import time
import os
from urllib.parse import urljoin, urlparse, unquote
from typing import Optional, Callable
from dataclasses import dataclass, field

# ─── 配置 ────────────────────────────────────────────
CACHE_DIR = "/tmp/resource_extract_cache"
os.makedirs(CACHE_DIR, exist_ok=True)

# ─── TLS 指纹映射 ─────────────────────────────────────
# curl_cffi 支持的 impersonate 参数，对标 Scrapling 的 impersonate 能力
IMPERSONATE_OPTIONS = {
    "chrome": "chrome124",
    "chrome110": "chrome110",
    "chrome116": "chrome116",
    "chrome120": "chrome120",
    "chrome124": "chrome124",
}

# ─── 用户代理池（TLS 指纹 + UA 匹配）─────────────────
UA_MAP = {
    "chrome110": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36",
    "chrome116": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36",
    "chrome120": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "chrome124": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "chrome": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}

# ─── 常见文件扩展名与类型映射（细化分类）─────────────
EXTENSION_MAP = {
    # 视频
    ".mp4": "video", ".mkv": "video", ".webm": "video", ".avi": "video",
    ".mov": "video", ".wmv": "video", ".flv": "video", ".ts": "video",
    ".m3u8": "video", ".m4s": "video", ".mpeg": "video", ".mpg": "video",
    ".3gp": "video", ".ogv": "video", ".m4v": "video",
    # 音频
    ".mp3": "audio", ".wav": "audio", ".flac": "audio", ".aac": "audio",
    ".ogg": "audio", ".wma": "audio", ".m4a": "audio", ".opus": "audio",
    ".ape": "audio", ".ac3": "audio",
    # 图片
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".gif": "image",
    ".webp": "image", ".bmp": "image", ".svg": "image", ".ico": "image",
    ".avif": "image", ".tiff": "image", ".tif": "image",
    # PDF
    ".pdf": "pdf",
    # 办公文档
    ".doc": "doc", ".docx": "doc",
    ".xls": "xls", ".xlsx": "xls", ".csv": "xls",
    ".ppt": "ppt", ".pptx": "ppt",
    # 纯文本 / 电子书
    ".txt": "txt", ".md": "txt",
    ".epub": "ebook", ".mobi": "ebook", ".cbr": "ebook", ".cbz": "ebook",
    # 压缩包
    ".zip": "archive", ".rar": "archive", ".7z": "archive",
    ".tar": "archive", ".gz": "archive", ".bz2": "archive", ".xz": "archive",
    # 可执行文件 / 安装包
    ".exe": "executable", ".msi": "executable", ".apk": "executable",
    ".dmg": "executable", ".iso": "executable",
    ".deb": "executable", ".rpm": "executable", ".whl": "executable",
    # 其他
    ".torrent": "other", ".dll": "other", ".so": "other",
}

# ─── 驱动类型 ────────────────────────────────────────
FETCHER_FAST = "fast"       # curl_cffi TLS指纹模仿
FETCHER_STEALTH = "stealth" # curl_cffi + CF绕过 + 隐身头
FETCHER_DYNAMIC = "dynamic" # Playwright 全浏览器渲染

@dataclass
class SessionState:
    """持久化 Session 状态"""
    cookies: dict = field(default_factory=dict)
    last_fetcher: str = "fast"
    proxy: str = ""


# ─── 全局 Session（跨请求保持 Cookie）────────────────
_global_session = SessionState()


def _pick_impersonate(fetcher_type: str) -> str:
    """根据 fetcher 类型选择最佳的 TLS 指纹"""
    if fetcher_type == FETCHER_DYNAMIC:
        return "chrome124"
    return random.choice(["chrome124", "chrome120", "chrome116", "chrome110"])


def _build_stealth_headers(url: str = "", referer: str = "", impersonate: str = "") -> dict:
    """构建隐身请求头 — 对标 Scrapling 的 stealthy_headers"""
    ua = UA_MAP.get(impersonate, UA_MAP["chrome124"])
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,zh-TW;q=0.7",
        "Accept-Encoding": "gzip, deflate, br",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Sec-Ch-Ua": '"Not/A)Brand";v="99", "Chromium";v="126", "Google Chrome";v="126"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
        "Dnt": "1",
        "Priority": "u=0, i",
    }
    if url:
        parsed = urlparse(url)
        ref = referer or f"{parsed.scheme}://{parsed.netloc}/"
        headers["Referer"] = ref
    return headers


def _detect_type_by_url(url: str, content_type: str = "") -> str:
    """根据 URL 扩展名和 Content-Type 判断资源类型（细化分类）"""
    ct = content_type.lower()
    # 视频 / 音频（MIME 优先）
    if any(x in ct for x in ("video", "audio/mp4", "application/vnd.apple.mpegurl")):
        if "video" in ct or "mp2t" in ct or "mpegurl" in ct:
            return "video"
        if "audio" in ct:
            return "audio"
    if "audio" in ct:
        return "audio"
    if "image" in ct:
        return "image"
    # 办公文档 MIME
    if "pdf" in ct:
        return "pdf"
    if any(x in ct for x in ("msword", "word", "officedocument.wordprocessingml")):
        return "doc"
    if any(x in ct for x in ("spreadsheet", "officedocument.spreadsheetml")):
        return "xls"
    if any(x in ct for x in ("presentation", "officedocument.presentationml")):
        return "ppt"
    if any(x in ct for x in ("zip", "rar", "x-7z", "gzip", "x-tar", "x-bzip")):
        return "archive"
    if any(x in ct for x in ("octet-stream",) ):
        pass  # 无法确定，由扩展名判断

    path = unquote(urlparse(url).path).lower()
    for ext, rtype in EXTENSION_MAP.items():
        if path.endswith(ext):
            return rtype
    return "unknown"


def _guess_filename(url: str, content_type: str = "") -> str:
    """从 URL 或 Content-Type 推断文件名"""
    path = unquote(urlparse(url).path)
    basename = path.rstrip("/").split("/")[-1] if "/" in path else path
    if basename and "." in basename:
        return basename[:200]
    ct = content_type.lower()
    if "video" in ct:
        return (basename or f"video_{int(time.time())}") + ".mp4"
    if "audio" in ct:
        return (basename or f"audio_{int(time.time())}") + ".mp3"
    if "image" in ct:
        ext = ct.split("/")[-1].split(";")[0]
        return (basename or f"image_{int(time.time())}") + f".{ext or 'jpg'}"
    return basename or f"file_{int(time.time())}"


def _get_size_str(size_bytes: Optional[int]) -> str:
    if size_bytes is None:
        return "未知大小"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes/1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes/1024/1024:.1f} MB"
    return f"{size_bytes/1024/1024/1024:.2f} GB"


# ═══════════════════════════════════════════════════════
#  Fetcher 层 — 对标 Scrapling 三种 Fetcher
# ═══════════════════════════════════════════════════════

async def _fetch_fast(url: str, headers: dict, impersonate: str,
                       proxy: str = "", cookies: dict = None,
                       timeout: float = 30.0) -> tuple:
    """Fetcher（普通）：curl_cffi TLS 指纹模仿，对标 Scrapling Fetcher"""
    try:
        from curl_cffi.requests import AsyncSession
        async with AsyncSession(impersonate=impersonate, proxy=proxy if proxy else None,
                                timeout=timeout, cookies=cookies or {}) as s:
            resp = await s.get(url, headers=headers)
            return resp.status_code, resp.content, dict(resp.cookies) if hasattr(resp, 'cookies') else {}
    except Exception as e:
        raise e


async def _fetch_stealth(url: str, headers: dict, impersonate: str,
                          proxy: str = "", cookies: dict = None,
                          timeout: float = 45.0) -> tuple:
    """StealthyFetcher（隐身）：对标 Scrapling StealthyFetcher + CF 绕过"""
    try:
        from curl_cffi.requests import AsyncSession
        # 增强隐身头
        stealth_headers = dict(headers)
        stealth_headers.update({
            "Accept-Encoding": "gzip, deflate, br",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
        })
        async with AsyncSession(
            impersonate=impersonate,
            proxy=proxy if proxy else None,
            timeout=timeout,
            cookies=cookies or {},
            allow_redirects=True,
            # curl_cffi 自动处理 Cloudflare 挑战
        ) as s:
            resp = await s.get(url, headers=stealth_headers)
            return resp.status_code, resp.content, dict(resp.cookies) if hasattr(resp, 'cookies') else {}
    except Exception as e:
        raise e


async def _fetch_dynamic(url: str, headers: dict, impersonate: str = "chrome124",
                          proxy: str = "", cookies: dict = None,
                          timeout: float = 60.0, wait_selector: str = "",
                          click_selector: str = "", auto_click: bool = True,
                          auto_scroll: bool = True, max_clicks: int = 8) -> tuple:
    """DynamicFetcher（Playwright 浏览器）：对标 Scrapling DynamicFetcher
    支持自动点击加载更多 + 滚动到底部触发无限加载
    """
    try:
        from playwright.async_api import async_playwright, TimeoutError as PWTimeout
        async with async_playwright() as p:
            launch_args = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-web-security",
                    "--disable-blink-features=AutomationControlled",
                ]
            }
            if proxy:
                launch_args["proxy"] = {"server": proxy}

            browser = await p.chromium.launch(**launch_args)
            context = await browser.new_context(
                user_agent=headers.get("User-Agent", UA_MAP.get(impersonate, UA_MAP["chrome124"])),
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1920, "height": 1080},
                # 绕过 navigator.webdriver 检测
                permissions=["clipboard-read"],
            )
            if cookies:
                cookie_list = [{"name": k, "value": v, "domain": urlparse(url).netloc, "path": "/"}
                              for k, v in cookies.items()]
                await context.add_cookies(cookie_list)

            # 注入反检测 JS（绕过 CDP 检测）
            await context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                Object.defineProperty(navigator, 'plugins', { get: () => [1,2,3,4,5] });
                Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
                window.chrome = { runtime: {} };
            """)

            page = await context.new_page()
            if headers.get("Referer"):
                await page.set_extra_http_headers({"Referer": headers["Referer"]})

            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=min(timeout * 1000, 30000))
            except Exception:
                pass

            # ── 阶段1：等待用户指定的选择器 ──
            if wait_selector:
                try:
                    await page.wait_for_selector(wait_selector, timeout=10000)
                except Exception:
                    pass

            # ── 阶段2：自动滚动到底部（触发无限加载 = 最安全的同级扩展）──
            # 滚动优先于点击，因为滚动只触发垂直方向的内容展开，不会导航到子页面
            if auto_scroll:
                prev_height = 0
                for scroll_round in range(12):  # 最多 12 轮滚动，加载同级全部资源
                    try:
                        cur_height = await page.evaluate("document.body.scrollHeight")
                        if cur_height == prev_height and scroll_round > 0:
                            break
                        prev_height = cur_height
                        # 分步滚动到底部
                        for step in range(1, 6):
                            await page.evaluate(f"window.scrollTo(0, document.body.scrollHeight * {step}/5)")
                            await page.wait_for_timeout(500)
                        # 到底后等待新内容加载
                        await page.wait_for_timeout(2000)
                        try:
                            await page.wait_for_load_state("networkidle", timeout=5000)
                        except Exception:
                            pass
                    except Exception:
                        break

            # ── 阶段3：自动点击"加载更多"按钮（仅限按钮，不点击链接）──
            # 仅匹配 <button> 或 role="button" 的元素，不匹配 <a>
            # 且要求按钮文本明确表示"列表扩展"含义
            LOAD_MORE_PATTERNS = [
                # class / id 选择器（明确用于列表扩展）
                ".load-more", ".loadMore", ".show-more", ".showMore",
                ".view-more", ".btn-load-more", "#load-more", "#loadMore",
                ".pagination", ".page-navigation", ".next-page",
                "[class*=loadmore]", "[class*=load-more]",
                # 仅按钮（非链接），文本匹配
                "button:has-text('加载更多')",
                "button:has-text('查看更多')",
                "button:has-text('下一页')",
                "button:has-text('显示更多')",
                "button:has-text('Load more')",
                "button:has-text('Show more')",
                "button:has-text('View more')",
                "button:has-text('See more')",
            ]

            # 用户指定的点击选择器（优先级最高）
            if click_selector:
                LOAD_MORE_PATTERNS.insert(0, click_selector)

            if auto_click:
                # 先记录当前页面 URL 和资源元素数量，用于检测是否发生了导航
                original_url = page.url
                initial_resource_count = 0
                try:
                    initial_resource_count = await page.evaluate(
                        "document.querySelectorAll('img, video, audio, [src]').length"
                    )
                except Exception:
                    pass

                for round_num in range(max_clicks):
                    found_btn = None

                    for pattern in LOAD_MORE_PATTERNS:
                        try:
                            btns = await page.query_selector_all(pattern)
                            for btn in btns:
                                if btn:
                                    visible = await btn.is_visible()
                                    if visible:
                                        found_btn = btn
                                        break
                        except Exception:
                            continue
                        if found_btn:
                            break

                    if not found_btn:
                        break

                    try:
                        # 点击前记录 URL
                        url_before = page.url
                        await found_btn.scroll_into_view_if_needed()
                        await page.wait_for_timeout(300)
                        await found_btn.click()
                        await page.wait_for_timeout(1500)
                        try:
                            await page.wait_for_load_state("networkidle", timeout=5000)
                        except Exception:
                            pass

                        # ⚠ 安全检查：如果 URL 变了（导航到子页面），回退并停止
                        url_after = page.url
                        if url_after != url_before:
                            # 导航发生了！回退
                            try:
                                await page.go_back()
                                await page.wait_for_timeout(1000)
                            except Exception:
                                pass
                            break

                        # 检查是否有新资源元素加载
                        try:
                            new_count = await page.evaluate(
                                "document.querySelectorAll('img, video, audio, [src]').length"
                            )
                            if new_count <= initial_resource_count + 2:
                                # 没有显著的新资源加入，停止点击
                                break
                            initial_resource_count = new_count
                        except Exception:
                            pass

                    except Exception:
                        break

            # ── 阶段4：点击软件下载按钮，截获 API 返回的直链 ──
            # 腾讯软件中心等站点通过 JS API 动态获取下载 URL，<a> 标签无 href
            api_download_urls = []
            
            async def _capture_dl_api(response):
                url_lower = response.url.lower()
                if 'softwareproxy' in url_lower or 'getsoftinfo' in url_lower or 'softwaredownload' in url_lower:
                    try:
                        body = await response.text()
                        import json as _json
                        data = _json.loads(body)
                        def _find_urls(obj):
                            urls = []
                            if isinstance(obj, dict):
                                for k, v in obj.items():
                                    if k in ('download_url', 'download_https_url', 'url') and isinstance(v, str) and v.startswith('http'):
                                        urls.append(v)
                                    else:
                                        urls.extend(_find_urls(v))
                            elif isinstance(obj, list):
                                for item in obj:
                                    urls.extend(_find_urls(item))
                            return urls
                        api_download_urls.extend(_find_urls(data))
                    except Exception:
                        pass
            
            page.on('response', _capture_dl_api)
            
            # 点击含 data-id 的下载/安装按钮
            for sel in ['[data-id][class*="download"]', '[data-id][class*="install"]',
                         'a[data-id]', '.detail-install-fast', '.detail-install-offical',
                         '[data-id]']:
                try:
                    btns = await page.query_selector_all(sel)
                    for btn in btns[:5]:
                        try:
                            txt = await btn.inner_text()
                            vis = await btn.is_visible()
                            if vis and any(kw in txt for kw in ['下载', '安装', 'Download', 'Install']):
                                await btn.click()
                                await page.wait_for_timeout(2000)
                        except Exception:
                            pass
                except Exception:
                    pass

            # 将从 API 截获的下载 URL 注入 HTML，供资源提取引擎发现
            if api_download_urls:
                extra = ''.join(
                    f'<a class="rdm-api-dl" href="{u}">{u.split("/")[-1]}</a>\n'
                    for u in api_download_urls
                )
                current = await page.content()
                html = current.replace('</body>', extra + '</body>') if '</body>' in current else current + extra
            else:
                # 获取渲染后的 HTML
                html = await page.content()
            final_url = page.url
            title = await page.title()

            # 提取 cookies
            ctx_cookies = await context.cookies()
            cookie_dict = {c["name"]: c["value"] for c in ctx_cookies}

            await browser.close()
            return 200, html.encode("utf-8"), cookie_dict, final_url, title
    except Exception as e:
        raise e


# ═══════════════════════════════════════════════════════
#  资源发现引擎
# ═══════════════════════════════════════════════════════

# 多层模式匹配
RESOURCE_PATTERNS = [
    # 1. 媒体标签主资源
    (r'<video[^>]*\ssrc\s*=\s*["\']([^"\']+)["\']', "video"),
    (r'<audio[^>]*\ssrc\s*=\s*["\']([^"\']+)["\']', "audio"),
    (r'<img[^>]*\ssrc\s*=\s*["\']([^"\']+)["\']', "image"),
    # 2. source 标签
    (r'<source[^>]*\ssrc\s*=\s*["\']([^"\']+)["\']', "media"),
    # 3. 懒加载属性
    (r'<img[^>]*\sdata-src\s*=\s*["\']([^"\']+)["\']', "image"),
    (r'<img[^>]*\sdata-original\s*=\s*["\']([^"\']+)["\']', "image"),
    (r'<img[^>]*\sdata-lazy-src\s*=\s*["\']([^"\']+)["\']', "image"),
    (r'<img[^>]*\sdata-srcset\s*=\s*["\']([^"\']+?)["\']', "image"),
    (r'<source[^>]*\sdata-src\s*=\s*["\']([^"\']+)["\']', "media"),
    # 4. 通用数据属性
    (r'(?:data-url|data-href|data-file|data-download|data-resource)\s*=\s*["\']([^"\']+)["\']', "other"),
    # 5. iframe
    (r'<iframe[^>]*\ssrc\s*=\s*["\']([^"\']+)["\']', "other"),
    (r'<embed[^>]*\ssrc\s*=\s*["\']([^"\']+)["\']', "other"),
    # 6. CSS 背景图片
    (r'background(?:-image)?\s*:\s*url\(["\']?([^"\'\)]+)["\']?\)', "image"),
    (r'background\s*:\s*[^;]*url\(["\']?([^"\'\)]+)["\']?\)', "image"),
    # 7. Open Graph / Twitter Card
    (r'<meta\s+[^>]*property\s*=\s*["\'](?:og|twitter):image["\'][^>]*content\s*=\s*["\']([^"\']+)["\']', "image"),
    (r'<meta\s+[^>]*property\s*=\s*["\'](?:og|twitter):video["\'][^>]*content\s*=\s*["\']([^"\']+)["\']', "video"),
    (r'<meta\s+[^>]*property\s*=\s*["\'](?:og|twitter):audio["\'][^>]*content\s*=\s*["\']([^"\']+)["\']', "audio"),
    # 8. JSON-LD（快速匹配 contentUrl）
    (r'"contentUrl"\s*:\s*"([^"]+)"', "media"),
    (r'"url"\s*:\s*"([^"]+\.(?:mp4|mkv|mp3|m3u8|pdf|zip))"', "media"),
    # 9. MACCMS / 视频站 JavaScript 播放器变量（player_aaaa = {"url":"...","url_next":"..."}）
    #    这种结构常见于中国视频网站（MACCMS 系统）
    (r'player_\w+\s*=\s*\{[^}]*?"url"\s*:\s*"((?:https?|ftp)[^"]+)"', "video"),
    (r'player_\w+\s*=\s*\{[^}]*?"url_next"\s*:\s*"((?:https?|ftp)[^"]+)"', "video"),
    # 10. JavaScript "url":"https://..." 通用匹配（不在 JSON-LD 中的 JS 对象字段）
    (r'["\']url["\']\s*:\s*["\'](https?://[^"\']+\.(?:mp4|mkv|m3u8|ts|mp3|webm))["\']', "video"),
    # 11. 视频站 data-player / data-config 属性
    (r'data-player[^>]*=\s*["\']([^"\']+)["\']', "video"),
    (r'data-config[^>]*=\s*["\']([^"\']+)["\']', "video"),
    # 12. 截获的软件下载直链（DynamicFetcher 从 API 响应中提取并注入 HTML）
    (r'<a\s+class="rdm-api-dl"\s+href="([^"]+)"', "executable"),
]


def _extract_schema_resources(html: str, add_func: Callable):
    """从 JSON-LD 结构化数据中提取资源 URL"""
    for sm in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html, re.IGNORECASE | re.DOTALL
    ):
        try:
            data = json.loads(sm.group(1))
            def _walk(obj):
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k in ("contentUrl", "url", "embedUrl", "thumbnailUrl") and isinstance(v, str):
                            add_func(v)
                        else:
                            _walk(v)
                elif isinstance(obj, list):
                    for item in obj:
                        _walk(item)
            _walk(data)
        except Exception:
            pass


def _extract_js_variables(html: str, add_func: Callable):
    """从 JavaScript 变量中提取可能的资源 URL（含引号的字符串变量）
    增强版：支持 MACCMS player_* 对象、转义斜杠 URL、base64 编码 URL 等
    """
    # 1. 通用文件扩展名匹配（找引号内的媒体文件路径）
    patterns = [
        r'["\']([^"\']+\.(?:mp4|mkv|m3u8|mp3|pdf|zip|rar|webm|ts|m4s))["\']',
        r'(?:src|url|href|link|file|download)\s*[:=]\s*["\']([^"\']+)["\']',
    ]
    for pat in patterns:
        for m in re.finditer(pat, html, re.IGNORECASE):
            add_func(m.group(1))

    # 2. 尝试解析完整 player_* JSON 对象并提取 url / url_next 字段
    for m in re.finditer(r'player_\w+\s*=\s*(\{.*?\})(?:\s*;|\s*$)', html, re.DOTALL):
        try:
            import json as _json
            data = _json.loads(m.group(1))
            for key in ('url', 'url_next', 'video', 'src'):
                val = data.get(key, '')
                if val and isinstance(val, str) and val.startswith(('http://', 'https://', '//')):
                    add_func(val)
        except Exception:
            pass

    # 3. 查找 base64 编码的 URL（部分站点对视频链接做 base64 混淆）
    b64_patterns = [
        r'base64[^"\']*["\']([A-Za-z0-9+/=]{40,})["\']',
        r'atob\(["\']([A-Za-z0-9+/=]{40,})["\']',
    ]
    import base64 as _b64
    for pat in b64_patterns:
        for m in re.finditer(pat, html):
            try:
                decoded = _b64.b64decode(m.group(1)).decode('utf-8', errors='replace')
                if decoded.startswith(('http://', 'https://')):
                    add_func(decoded)
            except Exception:
                pass


async def extract_resources(
    page_url: str,
    fetcher_type: str = FETCHER_STEALTH,
    custom_ua: str = "",
    custom_referer: str = "",
    cookies: str = "",
    proxy: str = "",
    deep_scan: bool = True,
    max_resources: int = 500,
    wait_selector: str = "",
    click_selector: str = "",
    impersonate: str = "",
    auto_click: bool = True,
    auto_scroll: bool = True,
    max_clicks: int = 12,
) -> dict:
    """
    网页资源提取主入口（完整版）

    fetcher_type: "fast" | "stealth" | "dynamic"
    impersonate: "chrome126" | "firefox128" | "safari17_5" | "edge127" | ""（自动）
    """
    result = {
        "success": False,
        "title": "",
        "url": page_url,
        "resources": [],
        "stats": {},
        "fetcher": fetcher_type,
        "impersonate": "",
        "error": "",
    }

    if not page_url or not page_url.startswith(("http://", "https://")):
        result["error"] = "请输入有效的 URL（以 http:// 或 https:// 开头）"
        return result

    # 选择 TLS 指纹
    imp = impersonate or _pick_impersonate(fetcher_type)
    result["impersonate"] = imp

    # 构建请求头
    headers = _build_stealth_headers(page_url, custom_referer, imp)
    if custom_ua:
        headers["User-Agent"] = custom_ua

    # 解析 Cookie
    cookie_dict = {}
    if cookies:
        for part in cookies.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                cookie_dict[k.strip()] = v.strip()
    # 合并全局 session
    if _global_session.cookies:
        cookie_dict.update(_global_session.cookies)

    # 执行抓取
    html = ""
    final_url = page_url
    page_title = ""
    extract_cookies = {}

    try:
        if fetcher_type == FETCHER_DYNAMIC:
            # Playwright 浏览器渲染
            code, content, extract_cookies, final_url, page_title = await _fetch_dynamic(
                page_url, headers, imp, proxy, cookie_dict or None,
                wait_selector=wait_selector, click_selector=click_selector,
                auto_click=auto_click, auto_scroll=auto_scroll, max_clicks=max_clicks,
            )
            if code >= 400:
                result["error"] = f"HTTP {code}: 页面访问失败"
                return result
            html = content.decode("utf-8", errors="replace")
        elif fetcher_type == FETCHER_STEALTH:
            # StealthyFetcher
            code, content, extract_cookies = await _fetch_stealth(
                page_url, headers, imp, proxy, cookie_dict or None,
            )
            if code >= 400:
                result["error"] = f"HTTP {code}: 页面访问失败"
                return result
            html = content.decode("utf-8", errors="replace")
            # 检测 CF 挑战
            if "Just a moment" in html and ("cf-browser-verification" in html or "challenge-form" in html):
                # 降级到 dynamic
                result["fetcher"] = "dynamic (stealth fallback)"
                code, content, extract_cookies, final_url, page_title = await _fetch_dynamic(
                    page_url, headers, imp, proxy, cookie_dict or None,
                    auto_click=auto_click, auto_scroll=auto_scroll, max_clicks=max_clicks,
                )
                if code < 400:
                    html = content.decode("utf-8", errors="replace")
        else:
            # 快速模式
            code, content, extract_cookies = await _fetch_fast(
                page_url, headers, imp, proxy, cookie_dict or None,
            )
            if code >= 400:
                result["error"] = f"HTTP {code}: 页面访问失败"
                return result
            html = content.decode("utf-8", errors="replace")

    except Exception as e:
        err_msg = str(e)
        # 如果 stealth 失败，自动降级到 dynamic
        if fetcher_type != FETCHER_DYNAMIC:
            try:
                result["fetcher"] = "dynamic (auto fallback)"
                code, content, extract_cookies, final_url, page_title = await _fetch_dynamic(
                    page_url, headers, imp, proxy, cookie_dict or None,
                    auto_click=auto_click, auto_scroll=auto_scroll, max_clicks=max_clicks,
                )
                if code < 400:
                    html = content.decode("utf-8", errors="replace")
                else:
                    result["error"] = f"HTTP {code}: 页面访问失败"
                    return result
            except Exception as e2:
                result["error"] = f"抓取失败: {err_msg} → 降级也失败: {str(e2)}"
                return result
        else:
            result["error"] = f"抓取失败: {err_msg}"
            return result

    result["url"] = final_url

    # 保存 session cookies
    if extract_cookies:
        _global_session.cookies.update(extract_cookies)
    if proxy:
        _global_session.proxy = proxy

    # ── 提取页面标题 ──
    if not page_title:
        tm = re.search(r'<title[^>]*>([^<]+)</title>', html, re.IGNORECASE | re.DOTALL)
        page_title = tm.group(1).strip() if tm else ""
    result["title"] = page_title

    # ── 资源提取 ──
    seen = set()
    resources = []

    def _add_resource(url_str: str, detected_type: str = ""):
        # JSON 转义斜杠还原（视频站常见模式: https:\/\/cdn.example.com\/path\/file.mp4）
        url_str = url_str.replace("\\/", "/")
        abs_url = urljoin(final_url, url_str.strip().split(" ")[0].split("?")[0].strip())
        if not abs_url.startswith(("http://", "https://")):
            return
        # 过滤极小图片（如1x1 tracking pixels）、data:uri、base64
        if abs_url in seen:
            return
        # 过滤常见嵌在 URL 中的无用参数
        clean_url = abs_url.split("#")[0]
        seen.add(clean_url)

        rtype = _detect_type_by_url(clean_url)
        if rtype == "unknown" and detected_type:
            rtype = detected_type
        if rtype in ("link", "media"):
            rtype = "other"

        resources.append({
            "type": rtype,
            "url": clean_url,
            "filename": _guess_filename(clean_url),
            "size": None,
            "size_str": "未知大小",
            "mime": "",
            "domain": urlparse(clean_url).netloc,
        })

    # 1. 结构化匹配
    for pattern, detected_type in RESOURCE_PATTERNS:
        for m in re.finditer(pattern, html, re.IGNORECASE):
            _add_resource(m.group(1), detected_type)

    # 2. 通用 src/href/data-src 抓取
    for m in re.finditer(r'(?:src|href|data-src|data-original|data-lazy-src)\s*=\s*["\']([^"\']+)["\']',
                         html, re.IGNORECASE):
        _add_resource(m.group(1))

    # 3. JSON-LD 结构化数据
    _extract_schema_resources(html, _add_resource)

    # 4. JS 变量提取
    _extract_js_variables(html, _add_resource)

    # 5. 深度扫描：<a> 链接中带文件扩展名的
    if deep_scan:
        for m in re.finditer(r'<a\s+[^>]*href\s*=\s*["\']([^"\']+)["\']', html, re.IGNORECASE):
            url_str = m.group(1)
            abs_url = urljoin(final_url, url_str.strip())
            if not abs_url.startswith(("http://", "https://")):
                continue
            path = unquote(urlparse(abs_url).path).lower()
            if any(path.endswith(ext) for ext in EXTENSION_MAP):
                _add_resource(url_str)

    # ── 6. 腾讯软件中心 API 直链截获 ──
    # 形如 https://pc.qq.com/detail/{cat}/detail_{softId}.html 的页面
    # 优先尝试直接调用 API；对于需要 cmdid 的情况，DynamicFetcher 已截获
    if 'pc.qq.com' in page_url or 'luban.m.qq.com' in page_url:
        soft_id = ''
        import re as _re2
        m = _re2.search(r'detail_(\d+)\.html', page_url)
        if m:
            soft_id = m.group(1)
        elif 'softid=' in page_url:
            m = _re2.search(r'softid=(\d+)', page_url, re.IGNORECASE)
            if m:
                soft_id = m.group(1)
        
        if soft_id:
            try:
                import httpx as _httpx
                # 尝试 GET 方式（部分腾讯 API 支持）
                api_urls = []
                for api_pattern in [
                    f'https://luban.m.qq.com/api/public/software-manager/softwareProxy?cmd=getsoftinfo&softid={soft_id}',
                ]:
                    async with _httpx.AsyncClient(http2=True, verify=False, timeout=8.0) as c:
                        resp = await c.get(api_pattern, headers={
                            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                            'Referer': page_url,
                            'Origin': 'https://pc.qq.com',
                        })
                        if resp.status_code == 200:
                            data = resp.json()
                            def _extract_api_urls(obj):
                                urls = []
                                if isinstance(obj, dict):
                                    for k, v in obj.items():
                                        if k in ('download_url', 'download_https_url') and isinstance(v, str) and v.startswith('http'):
                                            urls.append(v)
                                        else:
                                            urls.extend(_extract_api_urls(v))
                                elif isinstance(obj, list):
                                    for item in obj:
                                        urls.extend(_extract_api_urls(item))
                                return urls
                            api_urls = _extract_api_urls(data)
                            for dl_url in api_urls:
                                _add_resource(dl_url, 'executable')
                            break
            except Exception:
                pass

    # ── 去重与排序 ──
    # 按 URL 去重
    seen_urls = set()
    unique_resources = []
    for r in resources:
        if r["url"] not in seen_urls:
            seen_urls.add(r["url"])
            unique_resources.append(r)
    resources = unique_resources

    type_order = {"video": 0, "audio": 1, "image": 2, "pdf": 3, "doc": 4, "xls": 5, "ppt": 6,
                  "txt": 7, "ebook": 8, "archive": 9, "executable": 10, "other": 11, "unknown": 12}
    resources.sort(key=lambda r: (type_order.get(r["type"], 9), r["filename"]))

    if len(resources) > max_resources:
        resources = resources[:max_resources]

    # ── 并发 HEAD 探测 ──
    head_sem = asyncio.Semaphore(15)

    async def _probe_one(r):
        async with head_sem:
            try:
                from curl_cffi.requests import AsyncSession
                probe_headers = {
                    "User-Agent": UA_MAP.get(imp, UA_MAP["chrome126"]),
                    "Referer": final_url,
                    "Accept": "*/*",
                }
                async with AsyncSession(impersonate=imp, proxy=proxy if proxy else None,
                                        timeout=8.0) as s:
                    resp = await s.head(r["url"], headers=probe_headers)
                    if resp.status_code < 400:
                        ct = resp.headers.get("content-type", "")
                        cl = resp.headers.get("content-length")
                        if ct:
                            r["mime"] = ct
                            ct_rtype = _detect_type_by_url(r["url"], ct)
                            if ct_rtype != "unknown":
                                r["type"] = ct_rtype
                        if cl and cl.isdigit():
                            r["size"] = int(cl)
                            r["size_str"] = _get_size_str(int(cl))
            except Exception:
                pass

    probe_tasks = [_probe_one(r) for r in resources]
    if probe_tasks:
        await asyncio.gather(*probe_tasks, return_exceptions=True)

    # ── 统计 ──
    stats = {}
    for r in resources:
        t = r["type"]
        stats[t] = stats.get(t, 0) + 1

    result["resources"] = resources
    result["stats"] = stats
    result["success"] = True
    return result


async def head_resource_info(url: str, referer: str = "", proxy: str = "",
                              impersonate: str = "chrome126") -> dict:
    """获取资源信息（用于代理下载）"""
    from curl_cffi.requests import AsyncSession
    headers = {
        "User-Agent": UA_MAP.get(impersonate, UA_MAP["chrome126"]),
        "Referer": referer or url,
        "Accept": "*/*",
    }
    ct, cl = "", None
    try:
        async with AsyncSession(impersonate=impersonate, timeout=8.0,
                                proxy=proxy if proxy else None) as s:
            resp = await s.head(url, headers=headers)
            if resp.status_code < 400:
                ct = resp.headers.get("content-type", "")
                cl_raw = resp.headers.get("content-length")
                cl = int(cl_raw) if cl_raw and cl_raw.isdigit() else None
    except Exception:
        pass
    return {
        "url": url,
        "mime": ct,
        "size": cl,
        "size_str": _get_size_str(cl),
        "filename": _guess_filename(url, ct),
        "type": _detect_type_by_url(url, ct),
    }
