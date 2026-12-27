"""DSH 账号登录：服务器端浏览器代跑 DeepSeek OAuth。

为什么需要这一层：
    dsh 的账号登录固定要求授权回调落到 http://127.0.0.1:<port>/oauth/callback
    （dsh 的 loginOrigin 与 DeepSeek 平台的 auth_init 都只接受回环地址）。
    用户从公网访问本站时，自己的浏览器里并没有 127.0.0.1:3080，所以老的
    「在用户浏览器打开授权页」流程最后必然停在一个打不开的地址上。

    这里把「用户浏览器」换成「服务器上临时启动的 Chromium」：
      * 授权页由服务器浏览器打开，OAuth 回调自然命中本机的 dsh；
      * 画面通过 JPEG 帧轮询嵌入本站弹层，点击/滚动/键盘输入转发过去；
      * 登录成功后前端关闭弹层，dsh 页面本身订阅的账号状态流会自动更新。

    每个会话只允许访问 deepseek.com 与 127.0.0.1:3080 的主文档导航，最多
    同时 2 个会话，TTL 10 分钟（与 dsh 的登录尝试一致），结束即销毁上下文。
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlsplit

logger = logging.getLogger("dsh.remote_login")

VIEWPORT = {"width": 1280, "height": 820}
FRAME_WIDTH = 1024
FRAME_QUALITY = 55
SESSION_TTL = 600.0
FORGET_AFTER = 45.0
MAX_SESSIONS = 3

_ALLOWED_AUTH_HOST = "platform.deepseek.com"
_ALLOWED_AUTH_PATH = "/dsh/authorize"
_LOOPBACK = {"127.0.0.1", "localhost"}

_pw = None
_browser = None
_browser_lock: Optional[asyncio.Lock] = None
_sessions: dict[str, "_Session"] = {}
_sessions_lock: Optional[asyncio.Lock] = None


def _lock(which: str) -> asyncio.Lock:
    global _browser_lock, _sessions_lock
    if which == "browser":
        if _browser_lock is None:
            _browser_lock = asyncio.Lock()
        return _browser_lock
    if _sessions_lock is None:
        _sessions_lock = asyncio.Lock()
    return _sessions_lock


class _Session:
    def __init__(self, sid: str, context, page):
        self.id = sid
        self.context = context
        self.page = page
        self.created = time.time()
        self.status = "starting"      # starting / ready / success / failed / expired / cancelled
        self.message = ""
        self.cb_events: list[tuple[str, int]] = []
        self.frame: Optional[bytes] = None
        self.last_shot = 0.0
        self.last_seen = time.time()
        self.frame_lock: Optional[asyncio.Lock] = None
        self.closed = False
        self.task: Optional[asyncio.Task] = None
        self.data_url: Optional[str] = None


def _encode_jpeg(raw: bytes) -> bytes:
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        if w > FRAME_WIDTH:
            im = im.resize((FRAME_WIDTH, max(1, round(h * FRAME_WIDTH / w))), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=FRAME_QUALITY, optimize=True)
        return buf.getvalue()
    except Exception:
        return raw


async def _get_browser():
    global _pw, _browser
    async with _lock("browser"):
        try:
            if _browser is not None and _browser.is_connected():
                return _browser
        except Exception:
            pass
        if _pw is None:
            from playwright.async_api import async_playwright
            _pw = await async_playwright().start()
        try:
            _browser = await _pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                ],
            )
        except Exception:
            # 上一次 launch 可能留下了半死的 playwright 实例，重启一次
            try:
                await _pw.stop()
            except Exception:
                pass
            from playwright.async_api import async_playwright
            _pw = await async_playwright().start()
            _browser = await _pw.chromium.launch(headless=True, args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ])
        return _browser


def _valid_auth_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except Exception:
        return False
    return (parts.scheme == "https"
            and parts.netloc == _ALLOWED_AUTH_HOST
            and parts.path == _ALLOWED_AUTH_PATH
            and bool(parts.query))


async def _close_session(sess: _Session, status: Optional[str] = None):
    if status:
        sess.status = status
    if sess.closed:
        return
    sess.closed = True
    try:
        await sess.context.close()
    except Exception:
        pass
    # 保留状态记录一会儿，让前端轮询能拿到最终状态
    async def _forget():
        await asyncio.sleep(FORGET_AFTER)
        _sessions.pop(sess.id, None)
    try:
        asyncio.create_task(_forget())
    except Exception:
        pass


async def _watch(sess: _Session):
    try:
        while not sess.closed:
            await asyncio.sleep(0.7)
            if sess.status in ("success", "failed", "expired", "cancelled"):
                break
            while sess.cb_events:
                url, code = sess.cb_events.pop(0)
                if code == 302:
                    sess.status = "success"
                    sess.message = "登录成功"
                    break
                if code == 204:
                    sess.status = "failed"
                    sess.message = "DeepSeek 授权被拒绝或登录尝试已取消"
                    break
                if code >= 400:
                    sess.status = "failed"
                    sess.message = f"dsh 登录回调返回 HTTP {code}，请重试"
                    break
            if sess.status in ("success", "failed", "expired", "cancelled"):
                break
            if time.time() - sess.created > SESSION_TTL:
                sess.status = "expired"
                sess.message = "登录超时，请重新点击 Sign in"
                break
            try:
                cur = sess.page.url
            except Exception:
                cur = ""
            if "platform.deepseek.com/dsh/authorized" in cur:
                sess.status = "success"
                sess.message = "登录成功"
                break
            try:
                if sess.page.is_closed():
                    sess.status = "failed"
                    sess.message = "登录窗口已关闭，请重试"
                    break
            except Exception:
                pass
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("dsh remote login watch 异常: %s", exc)
        if not sess.closed:
            sess.status = "failed"
            sess.message = "登录会话异常"
    finally:
        if sess.status == "success":
            # 给浏览器一点时间跳到完成页
            await asyncio.sleep(1.5)
        await _close_session(sess)


async def _run(sess: _Session, authorize_url: str):
    page = sess.page
    try:
        await page.goto(authorize_url, wait_until="domcontentloaded", timeout=45000)
        if sess.closed:
            return
        sess.status = "ready"
        await _watch(sess)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("dsh remote login 打开授权页失败: %s", exc)
        if not sess.closed:
            sess.status = "failed"
            sess.message = "打开 DeepSeek 登录页失败，请检查服务器网络后重试"
        await _close_session(sess)


async def start_session(authorize_url: str, create_only: bool = True) -> dict[str, Any]:
    """create_only 参数保留给以后扩展；当前总是异步打开页面并立即返回。"""
    authorize_url = str(authorize_url or "").strip()
    if not _valid_auth_url(authorize_url):
        raise ValueError("无效的登录地址（仅接受 platform.deepseek.com/dsh/authorize）")

    # 清理过旧的会话
    now = time.time()
    for sid, old in list(_sessions.items()):
        if old.closed and now - old.created > SESSION_TTL:
            _sessions.pop(sid, None)

    # 限制并发：关掉最老的活跃会话
    active = [s for s in _sessions.values() if not s.closed]
    while len(active) >= MAX_SESSIONS:
        oldest = min(active, key=lambda s: s.created)
        await _close_session(oldest, "cancelled")
        active = [s for s in _sessions.values() if not s.closed]

    browser = await _get_browser()
    context = await browser.new_context(
        viewport=dict(VIEWPORT),
        device_scale_factor=1,
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        ignore_https_errors=False,
    )
    try:
        await context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh']});"
            "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
        )
    except Exception:
        pass

    page = await context.new_page()
    sess = _Session(uuid.uuid4().hex[:16], context, page)
    sess.frame_lock = asyncio.Lock()
    page.on("response", lambda resp: sess.cb_events.append((resp.url, resp.status))
            if resp.url.startswith(("http://127.0.0.1:3080/oauth/callback",
                                    "http://localhost:3080/oauth/callback")) else None)
    # 只拦截主文档导航，限制在 deepseek.com 与回环 dsh 回调。
    async def _guard(route, request):
        try:
            if (request.resource_type == "document"
                    and request.frame is not None
                    and request.frame.parent_frame is None):
                host = (urlsplit(request.url).hostname or "").lower()
                u = request.url
                ok = (host.endswith("deepseek.com")
                      or host.endswith("weixin.qq.com")
                      or host.endswith("wechat.com")
                      or host == "appleid.apple.com"
                      or u.startswith("http://127.0.0.1:3080/")
                      or u.startswith("http://localhost:3080/"))
                if not ok:
                    await route.abort()
                    return
            await route.continue_()
        except Exception:
            try:
                await route.continue_()
            except Exception:
                pass
    try:
        await context.route("**/*", _guard)
        # 禁止页面弹出新窗口（微信登录是 iframe，不需要新窗口）
        context.on("page", lambda p: asyncio.create_task(p.close()) if p is not page else None)
    except Exception:
        pass

    _sessions[sess.id] = sess
    sess.task = asyncio.create_task(_run(sess, authorize_url))
    return {"session_id": sess.id, "status": sess.status}


def get_session(sid: str) -> Optional[_Session]:
    return _sessions.get(sid)


async def frame(sid: str) -> dict[str, Any]:
    sess = _sessions.get(sid)
    if sess is None:
        return {"ok": False, "status": "expired", "message": "登录会话已结束，请重新点击 Sign in"}
    sess.last_seen = time.time()

    if sess.closed or sess.status in ("failed", "expired", "cancelled", "success"):
        return {
            "ok": True,
            "status": sess.status,
            "message": sess.message,
            "image": sess.data_url,
        }

    if sess.frame_lock is None:
        sess.frame_lock = asyncio.Lock()
    async with sess.frame_lock:
        now = time.time()
        if sess.data_url is None or now - sess.last_shot >= 0.35:
            try:
                raw = await sess.page.screenshot(type="jpeg", quality=72, timeout=8000)
                jpg = _encode_jpeg(raw)
                sess.frame = jpg
                sess.data_url = "data:image/jpeg;base64," + base64.b64encode(jpg).decode()
                sess.last_shot = now
            except Exception:
                if sess.data_url is None:
                    return {"ok": True, "status": sess.status,
                            "message": sess.message or "画面加载中…", "image": None}
        return {
            "ok": True,
            "status": sess.status,
            "message": sess.message,
            "image": sess.data_url,
        }


async def send_event(sid: str, payload: dict[str, Any]) -> dict[str, Any]:
    sess = _sessions.get(sid)
    if sess is None or sess.closed:
        return {"ok": False, "message": "登录会话已结束"}
    sess.last_seen = time.time()
    if sess.status != "ready":
        return {"ok": True, "status": sess.status}
    kind = payload.get("type")
    try:
        if kind == "click":
            fx = max(0.0, min(1.0, float(payload.get("x", 0))))
            fy = max(0.0, min(1.0, float(payload.get("y", 0))))
            await sess.page.mouse.click(fx * VIEWPORT["width"], fy * VIEWPORT["height"])
        elif kind == "wheel":
            dy = float(payload.get("dy", 0))
            await sess.page.mouse.wheel(0, max(-2000.0, min(2000.0, dy)))
        elif kind == "type":
            text = str(payload.get("text") or "")[:200]
            if text:
                await sess.page.keyboard.insert_text(text)
        elif kind == "key":
            key = str(payload.get("key") or "")
            allowed = {"Backspace", "Enter", "Tab", "Escape", "Delete",
                       "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"}
            if key in allowed:
                await sess.page.keyboard.press(key)
        else:
            return {"ok": False, "message": "未知事件"}
    except Exception as exc:
        logger.warning("dsh remote login 输入转发失败: %s", exc)
        return {"ok": False, "message": f"转发失败：{exc}"}
    sess.last_shot = 0.0
    return {"ok": True, "status": sess.status}


async def cancel_session(sid: str) -> dict[str, Any]:
    sess = _sessions.get(sid)
    if sess is None:
        return {"ok": True}
    was_success = sess.status == "success"
    if not sess.closed:
        await _close_session(sess, None if was_success else "cancelled")
    if (not was_success) and sess.task is not None and not sess.task.done():
        sess.task.cancel()
    return {"ok": True}
