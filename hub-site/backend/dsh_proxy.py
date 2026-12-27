"""DSH（DeepSeek Harness）反向代理。

把本站的 ``/dsh/*`` 映射到本机 ``127.0.0.1:3080`` 的 dsh web 服务。

为什么需要这一层：
    dsh web 的 ``--host`` 只接受「本机某个具体网卡的 IP」，明确拒绝
    ``0.0.0.0`` 这类通配地址，因此它无法被外部直接访问。本站作为唯一对外
    端口，用 ASGI 中间件把 ``/dsh`` 前缀剥离后转发过去。

三个容易踩的坑：
    1. ``<base href="./">`` —— dsh 前端用相对路径加载资源，剥离前缀后
       浏览器解析出的地址仍带 ``/dsh/``，所以静态资源不会 404。
    2. **Host 必须统一改写为上游 authority**。dsh 按请求 Host 签发
       ``dsh-auth-*`` cookie，而 WebSocket 的 mux 通道只认「上游自身
       authority」签发的 cookie。实测：透传外部 Host 时 HTTP 能拿到 cookie，
       但 WS 握手恒定 401；把 Host 统一成 127.0.0.1:3080 后两者都正常。
    3. WebSocket 要单独做双向转发，不能走普通 HTTP 通道。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os

import httpx
import websockets

logger = logging.getLogger("dsh.proxy")

PREFIX = "/dsh"
# 上游 dsh web 地址可用环境变量覆盖（换服务器 / 端口冲突时改 DSH_UPSTREAM_HOST）
UPSTREAM_HOST = (os.environ.get("DSH_UPSTREAM_HOST") or "127.0.0.1:3080").strip() or "127.0.0.1:3080"
UPSTREAM_HTTP = f"http://{UPSTREAM_HOST}"
UPSTREAM_WS = f"ws://{UPSTREAM_HOST}"

# 逐跳首部，不能透传
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
})

# WebSocket 握手时需要带上的请求头
# ★ 刻意不转发 origin：dsh 的 WebSocket 通道会校验 Origin，而 --trusted-host
#   对 WS 握手不生效（实测带 Origin 必返 403，去掉就正常）。安全性由 Cookie
#   鉴权兜底——未持有 dsh-auth-* Cookie 的连接依然会被拒绝。
_WS_FORWARD_HEADERS = frozenset({
    "host", "cookie", "user-agent", "authorization", "accept-language",
})


def _strip_hop_by_hop(raw_headers):
    """raw_headers 为 [(bytes, bytes), ...]，返回同样格式的过滤结果。"""
    out = []
    for k, v in raw_headers:
        if k.decode("latin-1").lower() in _HOP_BY_HOP:
            continue
        out.append((k, v))
    return out


# ★ 注入到 dsh 首页 HTML 的辅助脚本（不改 dsh 源码）。
#   背景：dsh 的 DeepSeek 账号登录是「本机回环」设计 —— loginOrigin() 与
#   平台 auth_init 都只接受 http://127.0.0.1:<port>/oauth/callback，公网访问时
#   用户浏览器无法访问服务器的回环地址。之前的做法是让用户复制回调链接，
#   体验很差。
#   现在改为「服务器端浏览器代跑」：
#     1) 先把 dsh 前端打开授权弹窗的 window.open('about:blank') 换成一个假
#        对象，这样不会真的弹出一个用户打不开的标签页；
#     2) dsh 把 platform.deepseek.com/dsh/authorize?... 填进 location.replace
#        时，我们拿到授权链接，打开自己的弹层调用后端
#        /dsh-login/remote/start，由服务器上的 Chromium 去跑登录；
#     3) 弹层轮询 JPEG 画面并把点击/键盘输入转发给服务器浏览器；服务器浏览器
#        的 OAuth 回调会直接命中本机 127.0.0.1:3080 的 dsh，用户无需任何复制。
_SIGNIN_HINT = r"""
<script>(function(){
if(window.__rdmRemoteLoginInit)return;window.__rdmRemoteLoginInit=true;
var S={sid:null,overlay:null,canvas:null,statusEl:null,kb:null,timer:null,lastImage:'',sessionDone:false,q:Promise.resolve()};

function post(url,body){
  return fetch(url,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body||{})}).then(function(r){return r.json();});
}
function rpc(method,args){
  return fetch('/dsh/api/'+method,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({type:'client-request',rpcId:'rdm-'+Math.random().toString(36).slice(2),method:method,payload:{args:args||{}}})}).then(function(r){return r.text();});
}
function cancelAttempt(){
  return rpc('account/getState',{}).then(function(txt){
    try{
      var j=JSON.parse(txt);
      var v=j&&j.result&&(j.result.value!==undefined?j.result.value:j.result);
      var a=v&&v.attempt;
      if(a&&a.id){return rpc('account/cancelSignIn',{attemptId:a.id});}
    }catch(e){}
  }).catch(function(){});
}
function sendEv(body){
  S.q=S.q.then(function(){
    if(!S.sid) return;
    return post('/dsh-login/remote/'+S.sid+'/event',body);
  }).catch(function(){});
  return S.q;
}
function setStatus(text,color){
  if(S.statusEl){S.statusEl.textContent=text||'';S.statusEl.style.color=color||'#94a3b8';}
}
function hideOverlay(){
  if(S.timer){clearTimeout(S.timer);S.timer=null;}
  if(S.overlay){try{S.overlay.remove();}catch(e){}}
  S.overlay=null;S.canvas=null;S.statusEl=null;S.kb=null;
  S.sid=null;S.lastImage='';S.sessionDone=false;
}
function showOverlay(){
  if(S.overlay) return;
  var o=document.createElement('div');
  o.className='rdm-remote-login';
  o.style.cssText='position:fixed;left:0;top:0;right:0;bottom:0;z-index:2147483647;background:rgba(2,6,23,.78);display:flex;align-items:center;justify-content:center;padding:14px;box-sizing:border-box;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;';
  var card=document.createElement('div');
  card.style.cssText='width:min(1060px,97vw);max-height:96vh;background:#0f172a;color:#e2e8f0;border-radius:14px;box-shadow:0 24px 70px rgba(0,0,0,.55);display:flex;flex-direction:column;overflow:hidden;border:1px solid rgba(148,163,184,.25);';
  var head=document.createElement('div');
  head.style.cssText='padding:10px 14px;display:flex;align-items:center;gap:10px;border-bottom:1px solid rgba(148,163,184,.18);flex:0 0 auto;';
  var title=document.createElement('div');
  title.style.cssText='font-size:14px;font-weight:600;white-space:nowrap;';
  title.textContent='DeepSeek 账号登录';
  var hint=document.createElement('div');
  hint.style.cssText='font-size:12px;color:#94a3b8;flex:1;min-width:0;';
  hint.textContent='登录页在服务器端浏览器中运行，登录完成后自动返回，无需复制任何链接。可直接微信扫码。';
  var cancel=document.createElement('button');
  cancel.type='button';cancel.textContent='取消登录';
  cancel.style.cssText='flex:0 0 auto;padding:5px 12px;border-radius:8px;border:1px solid rgba(148,163,184,.35);background:transparent;color:#cbd5e1;font-size:12px;cursor:pointer;';
  cancel.onclick=function(){
    var sid=S.sid;
    hideOverlay();
    if(sid){post('/dsh-login/remote/'+sid+'/close',{}).catch(function(){});}
    cancelAttempt();
  };
  head.appendChild(title);head.appendChild(hint);head.appendChild(cancel);

  var bar=document.createElement('div');
  bar.style.cssText='padding:8px 14px;display:flex;align-items:center;gap:8px;border-bottom:1px solid rgba(148,163,184,.18);flex:0 0 auto;';
  var kblabel=document.createElement('div');
  kblabel.style.cssText='font-size:12px;color:#94a3b8;white-space:nowrap;';
  kblabel.textContent='键盘输入';
  S.kb=document.createElement('input');
  S.kb.type='text';S.kb.autocomplete='off';
  S.kb.placeholder='先点击画面中的输入框，再在这里打字（自动同步到画面）';
  S.kb.style.cssText='flex:1;min-width:0;padding:6px 10px;border-radius:8px;border:1px solid rgba(148,163,184,.3);background:#020617;color:#e2e8f0;font-size:12px;outline:none;';
  S.kb.addEventListener('keydown',function(e){
    if(e.isComposing||e.ctrlKey||e.metaKey||e.altKey) return;
    if(e.key.length===1){e.preventDefault();sendEv({type:'type',text:e.key});}
    else if(['Backspace','Enter','Tab','Escape','Delete','ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End'].indexOf(e.key)>=0){
      e.preventDefault();sendEv({type:'key',key:e.key});
    }
  });
  S.kb.addEventListener('paste',function(e){
    var t=(e.clipboardData||window.clipboardData).getData('text');
    if(t){e.preventDefault();sendEv({type:'type',text:t});}
  });
  bar.appendChild(kblabel);bar.appendChild(S.kb);

  var wrap=document.createElement('div');
  wrap.style.cssText='flex:1 1 auto;overflow:auto;background:#020617;display:flex;justify-content:center;align-items:flex-start;';
  S.canvas=document.createElement('canvas');
  S.canvas.style.cssText='width:100%;height:auto;display:block;cursor:crosshair;background:#020617;min-height:240px;';
  S.canvas.addEventListener('click',function(ev){
    if(!S.sid) return;
    var r=S.canvas.getBoundingClientRect();
    if(!r.width||!r.height) return;
    var fx=(ev.clientX-r.left)/r.width, fy=(ev.clientY-r.top)/r.height;
    if(fx<0||fx>1||fy<0||fy>1) return;
    sendEv({type:'click',x:fx,y:fy});
    if(S.kb) setTimeout(function(){try{S.kb.focus();}catch(e){}},0);
  });
  wrap.appendChild(S.canvas);

  S.statusEl=document.createElement('div');
  S.statusEl.style.cssText='padding:9px 14px;font-size:12px;color:#94a3b8;border-top:1px solid rgba(148,163,184,.18);flex:0 0 auto;';
  S.statusEl.textContent='正在启动…';

  card.appendChild(head);card.appendChild(bar);card.appendChild(wrap);card.appendChild(S.statusEl);
  o.appendChild(card);
  document.body.appendChild(o);
  S.overlay=o;
}
function showError(msg){
  if(S.timer){clearTimeout(S.timer);S.timer=null;}
  setStatus((msg||'登录失败')+'（点击右上角「取消登录」后可重新 Sign in）', '#f87171');
}
function finishSuccess(){
  if(S.sessionDone){return;}
  S.sessionDone=true;
  if(S.timer){clearTimeout(S.timer);S.timer=null;}
  var sid=S.sid;
  if(sid){post('/dsh-login/remote/'+sid+'/close',{}).catch(function(){});}
  setStatus('登录成功，正在返回…','#4ade80');
  setTimeout(function(){hideOverlay();},900);
}
function pollFrame(){
  var sid=S.sid;
  if(!sid||S.sessionDone) return;
  fetch('/dsh-login/remote/'+sid+'/frame',{cache:'no-store'}).then(function(r){return r.json();}).then(function(j){
    if(!S.sid||S.sid!==sid||S.sessionDone) return;
    if(!j||j.ok===false){
      showError((j&&j.message)||'登录会话已失效，请重新点击 Sign in');
      return;
    }
    if(j.status==='failed'||j.status==='expired'||j.status==='cancelled'){
      showError(j.message||'登录未完成');
      return;
    }
    if(j.status==='success'){
      finishSuccess();
      return;
    }
    if(j.status==='starting'){
      setStatus('正在打开 DeepSeek 登录页…');
    }else if(j.status==='ready'){
      setStatus('请在画面中完成登录（可直接用微信扫码；登录成功后会自动返回）。');
    }
    if(j.image&&j.image!==S.lastImage){
      S.lastImage=j.image;
      var img=new Image();
      img.onload=function(){
        if(!S.sid||!S.canvas) return;
        S.canvas.width=img.naturalWidth||img.width;
        S.canvas.height=img.naturalHeight||img.height;
        try{S.canvas.getContext('2d').drawImage(img,0,0);}catch(e){}
      };
      img.src=j.image;
    }
    S.timer=setTimeout(pollFrame,650);
  }).catch(function(){
    if(S.sid&&!S.sessionDone){S.timer=setTimeout(pollFrame,1200);}
  });
}
window.__rdmStartRemoteLogin=function(authorizeUrl){
  try{
    var u=new URL(String(authorizeUrl));
    if(u.protocol!=='https:'||u.hostname!=='platform.deepseek.com'||u.pathname!=='/dsh/authorize') return;
  }catch(e){return;}
  var old=S.sid;
  hideOverlay();
  if(old){post('/dsh-login/remote/'+old+'/close',{}).catch(function(){});}
  showOverlay();
  setStatus('正在启动服务器端登录窗口…');
  post('/dsh-login/remote/start',{authorize_url:String(authorizeUrl)}).then(function(j){
    if(!S.overlay) return;
    if(!j||!j.ok){showError((j&&j.message)||'启动失败');return;}
    S.sid=j.session_id;
    pollFrame();
  }).catch(function(e){showError('无法连接服务器：'+e);});
};
var _origOpen=window.open;
window.open=function(url,name,features){
  if((url==='about:blank'||url==='')&&(name===undefined||name===''||name==='_blank')){
    var nav=function(u){try{window.__rdmStartRemoteLogin(String(u));}catch(e){}};
    var fake={closed:false,opener:null,close:function(){fake.closed=true;},focus:function(){},blur:function(){}};
    fake.location={replace:nav,assign:nav};
    try{Object.defineProperty(fake.location,'href',{get:function(){return 'about:blank';},set:nav});}catch(e){}
    window.__rdmFakePopup=fake;
    return fake;
  }
  return _origOpen.apply(window,arguments);
};
})();</script>
""".encode("utf-8")


class DshProxy:
    """包在内层 ASGI 应用外面的中间件，只接管 /dsh 前缀。"""

    def __init__(self, app):
        self.app = app
        self._client = None
        self._client_lock = None

    # ── httpx 客户端（懒加载，复用连接池）────────────────────────
    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        if self._client_lock is None:
            self._client_lock = asyncio.Lock()
        async with self._client_lock:
            if self._client is None:
                self._client = httpx.AsyncClient(
                    timeout=httpx.Timeout(600.0, connect=10.0),
                    follow_redirects=False,
                    limits=httpx.Limits(max_connections=200,
                                        max_keepalive_connections=50),
                )
        return self._client

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path") or ""
            if path == PREFIX or path.startswith(PREFIX + "/"):
                sub_path = path[len(PREFIX):] or "/"
                scope = dict(scope)
                scope["path"] = sub_path
                scope["raw_path"] = sub_path.encode()
                scope["root_path"] = (scope.get("root_path") or "") + PREFIX
                if scope["type"] == "http":
                    await self._proxy_http(scope, receive, send)
                else:
                    await self._proxy_ws(scope, receive, send)
                return
        await self.app(scope, receive, send)

    # ── HTTP 转发 ────────────────────────────────────────────────
    async def _proxy_http(self, scope, receive, send):
        body = bytearray()
        while True:
            msg = await receive()
            if msg["type"] != "http.request":
                return
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break

        url = UPSTREAM_HTTP + scope["path"]
        query = scope.get("query_string") or b""
        if query:
            url += "?" + query.decode("latin-1")

        # ★ DeepSeek 账号登录：dsh 的 loginOrigin() 只接受回环 origin，
        #   平台侧的 auth_init 也只接受回环 redirect_uri。公网页面发来的
        #   callbackOrigin 是 https://<域名>，这里改写成 dsh 自身监听的
        #   http://127.0.0.1:3080：授权链接能正常生成。随后注入脚本会把授权
        #   链接交给服务器端 Playwright 浏览器去完成登录，回调正好命中
        #   127.0.0.1:3080/oauth/callback。
        if scope.get("path") == "/api/account/startSignIn" and body:
            with contextlib.suppress(Exception):
                _data = json.loads(bytes(body))
                _args = (_data.get("payload") or {}).get("args")
                if isinstance(_args, dict) and "callbackOrigin" in _args:
                    _args["callbackOrigin"] = UPSTREAM_HTTP
                    body = bytearray(json.dumps(_data).encode("utf-8"))

        headers = _strip_hop_by_hop(scope.get("headers") or [])
        # 上游是明文 HTTP，压缩会让我们多一层无关的处理，干脆关掉
        # content-length 一并去掉：body 可能被上面的 callbackOrigin 改写，
        # 长度变了必须重算，否则上游报 "Too much data for declared Content-Length"。
        headers = [(k, v) for k, v in headers
                   if k.decode("latin-1").lower() not in
                   ("accept-encoding", "host", "origin", "content-length")]
        # ★ Host 统一改写为上游 authority（见模块文档第 2 点）：
        #   dsh 按 Host 签发 dsh-auth-* cookie，且 WebSocket 的 mux 通道只认
        #   上游自身 authority 签发的 cookie。透传外部 Host 会让 HTTP 拿到
        #   cookie 但 WS 永远 401，所以这里统一成 127.0.0.1:3080。
        headers.append((b"host", UPSTREAM_HOST.encode()))
        headers.append((b"accept-encoding", b"identity"))
        if body or scope.get("method") in ("POST", "PUT", "PATCH"):
            headers.append((b"content-length", str(len(body)).encode()))

        client = await self._get_client()
        try:
            request = client.build_request(
                scope["method"], url, headers=headers, content=bytes(body))
            response = await client.send(request, stream=True)
        except Exception as exc:  # 上游没起 / 连接被拒
            logger.warning("DSH 上游不可达 (%s): %s", url, exc)
            payload = ("DSH 服务未启动或不可达。\n"
                       "请在服务器上运行：bash start-dsh.sh\n").encode()
            await send({
                "type": "http.response.start",
                "status": 502,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(payload)).encode())],
            })
            await send({"type": "http.response.body", "body": payload})
            return

        is_html_index = (
            response.status_code == 200
            and scope.get("path") in ("/", "")
            and (response.headers.get("content-type") or "").startswith("text/html")
        )
        try:
            if is_html_index:
                # ★ 首页 HTML：读完整、注入提示脚本、重算 content-length
                payload = await response.aread()
                if b"</body>" in payload:
                    payload = payload.replace(b"</body>", _SIGNIN_HINT + b"</body>", 1)
                else:
                    payload = payload + _SIGNIN_HINT
                hdrs = [(k, v) for k, v in _strip_hop_by_hop(response.headers.raw)
                        if k.decode("latin-1").lower() != "content-length"]
                hdrs.append((b"content-length", str(len(payload)).encode()))
                await send({"type": "http.response.start",
                            "status": response.status_code, "headers": hdrs})
                await send({"type": "http.response.body", "body": payload})
                return

            await send({
                "type": "http.response.start",
                "status": response.status_code,
                "headers": _strip_hop_by_hop(response.headers.raw),
            })
            async for chunk in response.aiter_raw():
                if chunk:
                    await send({"type": "http.response.body",
                                "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"",
                        "more_body": False})
        finally:
            with contextlib.suppress(Exception):
                await response.aclose()

    # ── WebSocket 转发 ───────────────────────────────────────────
    async def _proxy_ws(self, scope, receive, send):
        url = UPSTREAM_WS + scope["path"]
        query = scope.get("query_string") or b""
        if query:
            url += "?" + query.decode("latin-1")

        headers = []
        subprotocols = []
        for k, v in (scope.get("headers") or []):
            name = k.decode("latin-1")
            lower = name.lower()
            if lower == "sec-websocket-protocol":
                subprotocols = [s.strip() for s in
                                v.decode("latin-1").split(",") if s.strip()]
            elif lower in _WS_FORWARD_HEADERS:
                if lower == "host":
                    continue          # 单独处理，统一改写为上游 authority
                headers.append((name, v.decode("latin-1")))
        # ★ 与 HTTP 保持一致：Host 必须是上游 authority，否则 mux 通道 401
        headers.append(("Host", UPSTREAM_HOST))

        try:
            upstream = await websockets.connect(
                url,
                additional_headers=headers or None,
                subprotocols=subprotocols or None,
                max_size=None,
                open_timeout=15,
                close_timeout=5,
            )
        except Exception as exc:
            logger.warning("DSH WebSocket 连接失败 (%s): %s", url, exc)
            with contextlib.suppress(Exception):
                await send({"type": "websocket.close", "code": 1011})
            return

        with contextlib.suppress(Exception):
            await send({"type": "websocket.accept",
                        "subprotocol": upstream.subprotocol})

        async def client_to_upstream():
            try:
                while True:
                    msg = await receive()
                    if msg["type"] == "websocket.connect":
                        continue
                    if msg["type"] == "websocket.receive":
                        if msg.get("text") is not None:
                            await upstream.send(msg["text"])
                        elif msg.get("bytes") is not None:
                            await upstream.send(msg["bytes"])
                    elif msg["type"] == "websocket.disconnect":
                        break
            except Exception:
                pass

        async def upstream_to_client():
            try:
                async for data in upstream:
                    if isinstance(data, str):
                        await send({"type": "websocket.send", "text": data})
                    else:
                        await send({"type": "websocket.send", "bytes": data})
            except Exception:
                pass

        t1 = asyncio.create_task(client_to_upstream())
        t2 = asyncio.create_task(upstream_to_client())
        try:
            await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (t1, t2):
                task.cancel()
            with contextlib.suppress(Exception):
                await upstream.close()
            with contextlib.suppress(Exception):
                await send({"type": "websocket.close", "code": 1000})
