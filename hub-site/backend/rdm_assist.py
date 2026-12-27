"""RDM 众机加速（Assist）— 多个在线设备分担 Range 分段后回传服务器

模型：
  1. `_execute_download_multi` 完成分段后调用 `init_segments()` 建立租约表；
  2. 任意在线 pushed.html 页面（可多个用户/多台设备）调 `/api/rdm/assist/tasks`
     看到进行中的任务 → `claim` 领取分段 → 直连源站拉 `Range: bytes=start-end`
     → 分块 PUT 回 `/segment/{idx}?offset=N` 写进服务器同一 `.part{i}` 文件；
  3. 服务器自己也会下载分段（`probe()` 返回 `take` 即服务器接管）：
     无客户端在线 / 有客户端但 4s 无人认领 / 租约 15s 未续 / 进度停滞 8s
     → 服务器立刻补位，保证任务永远能完成；
  4. 所有段完成后由原引擎合并、校验、入库，与普通任务一致。

★ 异构网络调度（2026-12-24 重构）：
  不同用户设备网络质量差异巨大（3G/家宽/公司带宽），且服务器网络稳定，所以不再
  “先到先得、一段给一个人从头拉到尾”，而是：
    - **设备质量画像** `_PROFILES`：按真实 PUT 字节/间隔（+客户端上报）EWMA 估算
      每台设备的有效吞吐 bps（跨任务复用，1h 过期）；
    - **动态配额**：claim 时服务端按 `bps * PIPELINE_SECS` 计算在途预算，快设备一次
      可领 1~4 段并行，慢设备/新设备只领 1 段，且已有在途段未消化时不再加码
      （避免慢设备囤租约把别人饿死）；
    - **慢设备定时交回**：客户端持有单段最长 15s，到期把已读部分 PUT 落盘后主动
      release，再由别人/服务器接着拉（客户端实现）；服务端认为租约持有超过
      `LEASE_HOLD_MAX`、或 8s 内 have 无增长（停滞）也直接接管；
    - **部分进度不丢弃**：`have` 是磁盘上真实存在的连续前缀，租约回收/转交/接管
      都保留；新设备 claim 拿到 `offset=have` 从断点续拉，服务器接管用
      `_download_segment(..., skip=have)` 从断点续写（不再整段重下）；
    - **服务器等待不占并发槽**：`probe()` 是非阻塞判定，等待协助端时服务器协程
      不持有 `DynamicLimiter` 许可，稳定带宽用于推进其它可下载段；接管瞬间在
      limiter 内二次确认，避免与刚被认领的段冲突；
    - 任务按 `seg_open` 多者优先由客户端协助，多任务不再只看前两个。

安全边界：站点无登录态，assist 端点对任何访问站点的人开放（与 pushed_resources
列表一致）；只允许写当前任务的 `.part{i}`，偏移越界 / 计划过期 / 非租约持有者一律 409。
"""
import asyncio
import math
import os
import time
import uuid

from fastapi import APIRouter, HTTPException, Query, Request

router = APIRouter(prefix="/api/rdm/assist", tags=["rdm-assist"])

CLIENT_TTL = 12.0        # 客户端心跳有效窗口（秒）
LEASE_TTL = 15.0         # 分段租约 TTL（客户端每 2s 续租）
CLAIM_GRACE = 4.0        # 有设备在线但 open 段无人认领时，服务器等待时长
STALL_TIMEOUT = 60.0     # 租约有效但 have 长时间不增长 → 判定停滞，服务器接管（60s：手机 64KB 分块慢速时 ~4~8s 一次 PUT，留足抖动余量）
                         # （必须 > 客户端空闲交回 30s：让设备先主动交回，避免 8s 就抢走正在慢启动的段）
LEASE_HOLD_MAX = 1800.0  # 单次租约持有上限（兜底；正常由客户端“空闲超时”主动交回，持续有进展不打断）
                         # 30 分钟：夸克 CDN 单连接 8~17KB/s，8.3MB 段要 8~17 分钟才能做完，
                         # 600s 会在 70~85% 处被抢走 → 手机永远做不完一段、每 10 分钟一次“断”
PIPELINE_SECS = 10.0     # 设备在途字节预算 = 有效吞吐 * 该窗口
MIN_INFLIGHT_SEGS = 12   # ★ 新设备/无吞吐数据时的首轮探测段数（之后按 limit 与预算放行）
MAX_INFLIGHT_SEGS = 32   # ★ 单机同时在途分段上限（= MAX_CLAIM_LIMIT）：安卓端可并发 24 段
BLOCK_TTL = 600.0        # 协助端直连源站失败（403/CORS 等）后，不算作可用协助者（仍计入“在线”）
RATE_WINDOW = 6.0        # 当前带宽展示：最近 6s 实际 PUT 新增字节的滑动窗口（用于“各机总带宽”）
MAX_UPLOAD_BYTES = 16 * 1024 * 1024  # 单次 PUT 上限
MAX_CLAIM_LIMIT = 32     # 单次 claim 最多分配的分段数（安卓端并发上限 24，需 ≥ 24）

# ─── 带宽门控（2026-12-25）─────────────────────────────
# 众机加速只对“源站链接跑不满服务器入口带宽”的任务有意义：
#   服务器入口带宽 > 链接实际运行最大带宽 → 链接是瓶颈，设备分头直连可提升；
#   链接已能跑满（≥ 服务器带宽 × LINK_SATURATION_RATIO）→ 服务器是瓶颈，加速无收益。
# 门控状态 assist_gate: "pending"(测速中，暂不允许领取) / "on"(启用) / "off"(不启用)
# 链接峰值达到服务器带宽的 95% 即视为已跑满（留 5% 给测速误差，避免把跑满误判成没跑满）
LINK_SATURATION_RATIO = 0.95

# ─── 设备质量画像（模块级，跨任务复用） ───────────────────
_PROFILES = {}
PROFILE_TTL = 3600.0
PROFILE_MAX = 512


def _profile(client_id, now=None):
    now = now or time.time()
    p = _PROFILES.get(client_id)
    if p is None:
        p = {"reported": 0.0, "obs": 0.0, "last_put": 0.0, "last_seen": now}
        _PROFILES[client_id] = p
        if len(_PROFILES) > PROFILE_MAX:
            # 淘汰最久未见的设备
            old = sorted(_PROFILES.items(), key=lambda kv: kv[1].get("last_seen", 0))
            for cid, _ in old[:max(1, len(old) - PROFILE_MAX)]:
                _PROFILES.pop(cid, None)
    p["last_seen"] = now
    return p


def _eff_bps(p, now=None):
    """有效吞吐（bytes/s）：优先客户端自测的端到端贡献吞吐（含拉取+回传），
    未上报时用服务端 PUT 观测值兜底。"""
    r = p.get("reported", 0.0) or 0.0
    if r > 0:
        return r
    return p.get("obs", 0.0) or 0.0


def _note_client_bps(client_id, bps, now=None):
    """客户端上报自身贡献吞吐（claim/heartbeat 携带，旧版不带则忽略）。"""
    if not client_id or bps is None:
        return
    try:
        bps = float(bps)
    except Exception:
        return
    if not (bps > 0):
        return
    now = now or time.time()
    p = _profile(client_id, now)
    prev = p.get("reported", 0.0) or 0.0
    # 防夸大：单次上报相对旧值最多 ×8（或从 0 起步）
    cap = prev * 8.0 if prev > 0 else 64 * 1024 * 1024
    bps = min(bps, cap)
    p["reported"] = bps if prev <= 0 else (0.5 * prev + 0.5 * bps)


# ─── 当前带宽观测（展示用，区别于调度画像的 1h EWMA） ───────
# 每台设备最近 RATE_WINDOW 秒内实际 PUT 落盘的新增字节；用来算“各机总带宽”及各机占比。
_RATES = {}   # client_id -> [(t, new_bytes), ...]


def _recent_bps(client_id, now=None):
    """该设备最近 RATE_WINDOW 秒的实际回传吞吐（bytes/s），空闲自动归零。"""
    now = now or time.time()
    arr = _RATES.get(client_id)
    if not arr:
        return 0.0
    cutoff = now - RATE_WINDOW
    arr = [(t, b) for t, b in arr if t > cutoff]
    if arr:
        _RATES[client_id] = arr
    else:
        _RATES.pop(client_id, None)
        return 0.0
    total = sum(b for _, b in arr)
    elapsed = now - arr[0][0]
    # 按实际采样跨度折算（首个样本用 1s 下限，避免瞬时抖动被放大）
    span = max(1.0, min(RATE_WINDOW, elapsed))
    return total / span


def _note_put_bytes(client_id, nbytes, now=None):
    """服务端观测：按两次 PUT 的新增字节与时间间隔估算真实吞吐。"""
    if not client_id or nbytes <= 0:
        return
    now = now or time.time()
    arr = _RATES.get(client_id)
    if arr is None:
        arr = []
        _RATES[client_id] = arr
    arr.append((now, int(nbytes)))
    cutoff = now - RATE_WINDOW
    if len(arr) > 64 or (arr and arr[0][0] <= cutoff):
        arr[:] = [(t, b) for t, b in arr if t > cutoff][-64:]
    if len(_RATES) > 512:
        for cid in list(_RATES.keys()):
            a = _RATES.get(cid)
            if not a or now - a[-1][0] > RATE_WINDOW * 5:
                _RATES.pop(cid, None)
    p = _profile(client_id, now)
    prev = p.get("last_put", 0.0) or 0.0
    p["last_put"] = now
    if prev <= 0:
        return
    dt = now - prev
    # 间隔过长说明设备在空闲（换任务/没领到段），不是传输速率，忽略以免污染画像
    if dt < 0.02 or dt > 4.0:
        return
    inst = nbytes / dt
    o = p.get("obs", 0.0) or 0.0
    p["obs"] = inst if o <= 0 else (0.6 * o + 0.4 * inst)


def _prune_profiles(now=None):
    now = now or time.time()
    dead = [cid for cid, p in _PROFILES.items() if now - p.get("last_seen", 0) > PROFILE_TTL]
    for cid in dead:
        _PROFILES.pop(cid, None)


# ─── 状态辅助（同步，单事件循环内无 await 即原子） ─────────

def _ensure_lock(task):
    if getattr(task, "assist_lock", None) is None:
        task.assist_lock = asyncio.Lock()
    return task.assist_lock


def _is_blocked(task, cid, now=None):
    now = now or time.time()
    blocked = getattr(task, "assist_blocked", None) or {}
    ts = blocked.get(cid, 0) or 0
    return bool(ts) and (now - ts) < BLOCK_TTL


def _clients_online(task, now=None):
    """最近有心跳的全部协助端（含直连源站受限的设备，用于展示“在线 N 台”）。"""
    now = now or time.time()
    return [cid for cid, ts in (getattr(task, "assist_clients", None) or {}).items()
            if now - ts < CLIENT_TTL]


def _clients_active(task, now=None):
    """在线且“可用”的协助端（最近心跳 + 未因直连失败被临时屏蔽）——仅供调度判定使用。"""
    now = now or time.time()
    return [cid for cid in _clients_online(task, now) if not _is_blocked(task, cid, now)]


def _reset_seg(seg):
    """归还租约（保留 have —— 磁盘上的连续前缀仍有效，下个领用者从 have 续拉）。"""
    seg["state"] = "open"
    seg["client"] = ""
    seg["lease_until"] = 0.0
    seg["leased_at"] = 0.0
    seg["last_progress"] = 0.0
    seg["wait_since"] = 0.0
    seg["server_run"] = False


def _file_prefix(path):
    try:
        return os.path.getsize(path) if path and os.path.exists(path) else 0
    except Exception:
        return 0


def _safe_skip(seg):
    """服务器接管时可安全跳过的字节数 = min(已记录 have, 磁盘实际大小)。"""
    have = max(0, int(seg.get("have", 0) or 0))
    disk = _file_prefix(seg.get("file"))
    return max(0, min(have, disk, seg.get("size", 0)))


def init_segments(task, segments, seg_files):
    """分段确定后初始化租约表。segments: [(idx, start, end)]，end 为独占边界。"""
    now = time.time()
    _prune_profiles(now)
    task.assist_plan = uuid.uuid4().hex[:10]
    task.assist_segments = []
    for i, (idx, start, end) in enumerate(segments):
        task.assist_segments.append({
            "idx": idx, "start": start, "end": end, "size": end - start,
            "state": "open", "client": "", "lease_until": 0.0, "have": 0,
            "by": "", "file": str(seg_files[i]),
            # ★ 异构网络调度字段
            "leased_at": 0.0, "last_progress": 0.0, "wait_since": 0.0,
            # 服务器是否已真正开始下载该段（false 时仍可被协助端“接管”，避免设备空闲）
            "server_run": False,
        })
    # 保留刚注册的在线客户端（发起者进入"已在线"窗口），让服务器给协助端留出认领时间
    task.assist_clients = {cid: ts for cid, ts in (getattr(task, "assist_clients", None) or {}).items()
                           if now - ts < CLIENT_TTL}
    # 设备贡献统计（每次运行重新计数，但暂停/续传不丢）
    if not isinstance(getattr(task, "assist_bytes", None), dict):
        task.assist_bytes = {}
    if not isinstance(getattr(task, "assist_client_names", None), dict):
        task.assist_client_names = {}
    if not isinstance(getattr(task, "assist_blocked", None), dict):
        task.assist_blocked = {}


def mark_done(task, idx, by="server"):
    """某段完成后标记（用于统计/阻止再被领取）。by = assist | server"""
    try:
        segs = getattr(task, "assist_segments", None) or []
        if 0 <= idx < len(segs):
            segs[idx]["state"] = "done"
            segs[idx]["by"] = by
            segs[idx]["server_run"] = False
    except Exception:
        pass


def mark_failed(task, idx):
    try:
        segs = getattr(task, "assist_segments", None) or []
        if 0 <= idx < len(segs) and segs[idx]["state"] != "done":
            segs[idx]["state"] = "failed"
            segs[idx]["server_run"] = False
    except Exception:
        pass


def revive_failed(task):
    """抢救轮：把 failed 段放回可领池（保留 have 前缀，服务器已落盘的部分不重下）。

    旧逻辑里失败段只由服务器按「每批 2 段、间隔 2s」串行重试，这期间协助设备
    claim 不到任何段 → 整机闲置几分钟。放回 open 后在线设备可继续从 have 续拉，
    服务器仍做小批量兜底，两边共同推进抢救。
    """
    segs = getattr(task, "assist_segments", None) or []
    n = 0
    for s in segs:
        if s.get("state") == "failed":
            s["state"] = "open"
            s["client"] = ""
            s["lease_until"] = 0.0
            s["leased_at"] = 0.0
            s["last_progress"] = 0.0
            s["wait_since"] = 0.0
            s["server_run"] = False
            n += 1
    return n


def seg_is_leased(task, idx, now=None):
    """该段当前是否正被协助端持有（未过期租约）→ 服务器抢救轮不应碰它。"""
    now = now or time.time()
    segs = getattr(task, "assist_segments", None) or []
    if 0 <= idx < len(segs):
        s = segs[idx]
        return s.get("state") == "leased" and s.get("lease_until", 0.0) > now
    return False


def safe_skip(task, idx):
    """协助端已落盘的可跳过前缀（服务器接管/抢救时从断点续拉）。"""
    segs = getattr(task, "assist_segments", None) or []
    if 0 <= idx < len(segs):
        return _safe_skip(segs[idx])
    return 0


def has_active_clients(task, now=None):
    """是否有可用协助设备在线（排除直连受限被屏蔽的）。"""
    return bool(_clients_active(task, now))


# ─── 协助端直连源站所需的请求头提示 ────────────────────

def _source_host(task):
    try:
        from urllib.parse import urlparse
        return (urlparse(getattr(task, "url", "") or "").hostname or "").lower()
    except Exception:
        return ""


def source_referer(task):
    """协助端浏览器 fetch 直连源站时必须携带的 Referer（空串 = 保持 no-referrer）。

    ★ 阿里云盘 OSS 直链带 `x-oss-additional-headers=referer`，签名把 Referer 计入，
      必须精确发送 `https://www.aliyundrive.com/`（带尾斜杠），否则 OSS 返回
      400 Bad Request（SignatureDoesNotMatch）→ 协助端永远拉不到数据。
      浏览器不能用 fetch headers 设置 Referer（禁止头），只能通过
      fetch(url, {referrer, referrerPolicy}) 发送。
    ★ 夸克网盘 CDN（*.quark.cn）用任务里保存的页面 Referer，缺省 `https://pan.quark.cn/`。
    ★ 其它站点保持原来的 no-referrer 行为，避免触发 CDN 防盗链。
    """
    host = _source_host(task)
    if "aliyundrive" in host or "alipan" in host:
        return "https://www.aliyundrive.com/"
    if host == "quark.cn" or host.endswith(".quark.cn"):
        return (getattr(task, "referer", "") or "").strip() or "https://pan.quark.cn/"
    return ""


def source_cookie(task):
    """协助端直连源站必须额外携带的 Cookie（空串 = 不需要）。

    ★ 夸克网盘直链（dl-*.pds.quark.cn / *.drive.quark.cn）由 CDN 回调鉴权：
      请求缺会话 Cookie 时稳定返回 403 RequestDeniedByCallback（服务器能下是因为
      任务里保存了推送时的 Cookie；协助端/浏览器页面默认不带 → 永远 403）。
      实测只需 `__puus`（约 255 字节）即可通过，`__pus` 一并带上更稳；
      只对 quark.cn 下发最小集合，其它站点不泄露 Cookie。
    """
    host = _source_host(task)
    if not (host == "quark.cn" or host.endswith(".quark.cn")):
        return ""
    raw = getattr(task, "cookies", "") or ""
    if not raw:
        return ""
    items = [p.strip() for p in raw.split(";") if p.strip()]
    keep = [p for p in items if p.split("=", 1)[0].strip() in ("__puus", "__pus")]
    return "; ".join(keep) if keep else raw


def source_user_agent(task):
    """协助端直连源站建议使用的 User-Agent（空串 = 由协助端自行决定）。"""
    host = _source_host(task)
    if host == "quark.cn" or host.endswith(".quark.cn"):
        return (getattr(task, "user_agent", "") or "").strip()
    return ""


# ─── 带宽门控 ────────────────────────────────────────

def gate_state(task):
    """当前带宽门控状态：pending / on / off（旧任务没有该字段时按 on 兼容）。"""
    return getattr(task, "assist_gate", "on") or "on"


def begin_gate(task):
    """任务开始 → 门控进入测速期：服务器先独立下载测链接带宽，暂不允许设备领取。"""
    task.assist_gate = "pending"
    task.assist_gate_reason = "measuring"
    task.assist_link_bps = 0
    task.assist_server_max_bps = 0


def decide_gate(task, link_bps, server_max_bps):
    """根据「链接实测最大带宽」与「服务器入口最大带宽」决定是否启用众机加速。

    返回 "on" / "off"。server_max_bps 未知(0) 时保持旧行为（on）。
    """
    link_bps = max(0, int(link_bps or 0))
    server_max_bps = max(0, int(server_max_bps or 0))
    task.assist_link_bps = link_bps
    task.assist_server_max_bps = server_max_bps
    if server_max_bps <= 0:
        task.assist_gate = "on"
        task.assist_gate_reason = "server_bw_unknown"
    elif link_bps >= server_max_bps * LINK_SATURATION_RATIO:
        task.assist_gate = "off"
        task.assist_gate_reason = "link_saturates_server"
    else:
        task.assist_gate = "on"
        task.assist_gate_reason = "link_below_server"
    return task.assist_gate


def mark_server_running(task, idx):
    """服务器协程拿到并发许可、开始真正下载该段时调用。

    在此之前的 `server` 状态只是“服务器排队占位”（可能还在等 DynamicLimiter），
    协助端 claim 可以从这类段里“抢回”工作，保证设备不会因服务器把 open 段全部
    占走而空闲；一旦 server_run=True 则有服务器协程在写该段，不再允许领取。
    """
    try:
        segs = getattr(task, "assist_segments", None) or []
        if 0 <= idx < len(segs):
            segs[idx]["state"] = "server"
            segs[idx]["server_run"] = True
    except Exception:
        pass


def summary(task):
    """给 to_dict() 用的轻量统计（不加锁，只读）。"""
    if not getattr(task, "assist_enabled", False):
        return None
    now = time.time()
    segs = getattr(task, "assist_segments", None) or []
    gate = gate_state(task)
    # ★ 带宽门控未放行时（测速中/不启用）不计在线设备、不展示设备列表：
    #   发起者客户端在任务启动时会登记为“在线”，但并未真正参与加速，避免误显示“众机加速中”
    active_cids = _clients_active(task, now) if gate == "on" else []
    online_cids = _clients_online(task, now) if gate == "on" else []
    # ★ 各机总带宽：服务器 + 在线可用协助设备的“当前实际吞吐”
    #   task.speed 为整个任务已落盘字节的速率（服务器 + 所有协助端合计）；
    #   assist_bps 取各在线可用设备最近 6s 的 PUT 新增字节速率，server_bps 为差值。
    total_bps = int(getattr(task, "speed", 0) or 0)
    assist_bps = int(sum(_recent_bps(cid, now) for cid in active_cids))
    if assist_bps > total_bps:
        total_bps = assist_bps
    server_bps = max(0, total_bps - assist_bps)
    assist_pct = int(round(assist_bps * 100.0 / total_bps)) if total_bps > 0 else 0
    # ★ 协助设备带来的带宽提升比例（相对服务器单机带宽）：assist / server
    boost_pct = int(round(assist_bps * 100.0 / server_bps)) if (server_bps > 0 and assist_bps > 0) else 0
    return {
        "plan": getattr(task, "assist_plan", "") or "",
        # ★ 带宽门控：是否启用众机加速由「服务器入口带宽 vs 链接运行最大带宽」决定
        "gate": gate,
        "gate_reason": getattr(task, "assist_gate_reason", "") or "",
        "link_bps": int(getattr(task, "assist_link_bps", 0) or 0),
        "server_max_bps": int(getattr(task, "assist_server_max_bps", 0) or 0),
        # ★ 源站是否需要 Referer（阿里云盘 OSS 签名把 Referer 计入）：浏览器页面无法自定义
        #   Referer，只有桌面扩展（DNR/webRequest）或安卓 App（HttpURLConnection）能注入，
        #   页面据此提示“需扩展/App 协助”，避免把这类设备标成“受限”误导用户。
        "referer_required": bool(source_referer(task)),
        "cookie_required": bool(source_cookie(task)),
        "total_bps": total_bps,
        "assist_bps": assist_bps,
        "server_bps": server_bps,
        "assist_pct": max(0, min(100, assist_pct)),
        "boost_pct": min(boost_pct, 9999),
        "segments": len(segs),
        "done": sum(1 for s in segs if s["state"] == "done"),
        "leased": sum(1 for s in segs if s["state"] == "leased" and s["lease_until"] > now),
        "open": sum(1 for s in segs if s["state"] == "open"),
        "server": sum(1 for s in segs if s["state"] == "server"),
        "assist_done": sum(1 for s in segs if s["state"] == "done" and s.get("by") == "assist"),
        "server_done": sum(1 for s in segs if s["state"] == "done" and s.get("by") != "assist"),
        "failed": sum(1 for s in segs if s["state"] == "failed"),
        "clients": len(online_cids),
        "clients_usable": len(active_cids),
        "devices": _devices(task, now) if gate == "on" else [],
    }


def _devices(task, now=None):
    """协助设备明细（按贡献字节降序，含在线状态与有效吞吐，最多 8 台）。"""
    now = now or time.time()
    names = getattr(task, "assist_client_names", None) or {}
    bytes_map = getattr(task, "assist_bytes", None) or {}
    active = set(_clients_active(task, now))     # 在线且可用
    online_set = set(_clients_online(task, now))  # 在线（含受限）
    out = []
    for cid in set(list(bytes_map.keys()) + list(online_set)):
        p = _PROFILES.get(cid) or {}
        out.append({
            "id": (cid or "")[:8],
            "name": (names.get(cid) or (cid or "")[:8])[:40],
            "bytes": int(bytes_map.get(cid, 0)),
            "online": cid in online_set,
            "restricted": (cid in online_set) and (cid not in active),
            "bps": int(_eff_bps(p, now)),
            # 当前实际带宽（最近 6s 回传速率）；离线/空闲为 0
            "rate": int(_recent_bps(cid, now)) if cid in online_set else 0,
        })
    out.sort(key=lambda d: (-d["bytes"], d["name"]))
    return out[:8]


# ─── 服务器调度判定（非阻塞） ─────────────────────────────

def probe(task, idx, now=None):
    """服务器协程对某段的非阻塞调度判定，返回 (decision, skip)。

      decision = 'done'  该段已完成（协助端或服务器），本协程直接退出
               = 'wait'  有设备在线/正在拉，服务器先等（不占并发槽）
               = 'take'  服务器接管该段：从头（skip=0）或从磁盘已有前缀（skip=have）续下
    """
    now = now or time.time()
    segs = getattr(task, "assist_segments", None) or []
    if idx < 0 or idx >= len(segs):
        return "take", 0
    seg = segs[idx]
    state = seg.get("state")

    if state == "done":
        return "done", 0
    # ★ 带宽门控未放行（测速中/不启用）：服务器直接自己下，不等待设备
    if gate_state(task) != "on" and state != "leased":
        if state == "open":
            seg["state"] = "server"
        return "take", _safe_skip(seg)
    if state in ("server", "failed"):
        return "take", _safe_skip(seg)

    # 租约过期（客户端心跳丢了）→ 归还，保留 have
    if state == "leased" and seg.get("lease_until", 0.0) <= now:
        _reset_seg(seg)
        state = "open"

    active = _clients_active(task, now)

    if state == "open":
        if not active:
            seg["state"] = "server"
            return "take", _safe_skip(seg)
        if not seg.get("wait_since"):
            seg["wait_since"] = now
        if now - seg["wait_since"] >= CLAIM_GRACE:
            seg["state"] = "server"
            return "take", _safe_skip(seg)
        return "wait", 0

    if state == "leased":
        remain = seg.get("size", 0) - seg.get("have", 0)
        if remain <= 0:
            seg["state"] = "done"
            seg["by"] = "assist"
            return "done", 0
        # 进度停滞（心跳在续但 have 不涨）或单次持有过久 → 服务器接力，已落盘部分不重下
        if seg.get("last_progress", 0.0) <= 0:
            seg["last_progress"] = now
        if seg.get("leased_at", 0.0) <= 0:
            seg["leased_at"] = now
        stalled = (now - seg["last_progress"]) >= STALL_TIMEOUT
        too_long = (now - seg["leased_at"]) >= LEASE_HOLD_MAX
        if stalled or too_long:
            seg["state"] = "server"
            try:
                print(f"[RDM assist] seg{seg.get('idx')} {'停滞' if stalled else '持有超时'} → 服务器接力 "
                      f"skip={seg.get('have', 0)}/{seg.get('size', 0)} client={str(seg.get('client') or '')[:8]}", flush=True)
            except Exception:
                pass
            return "take", _safe_skip(seg)
        return "wait", 0

    # 未知状态 → 服务器接管
    seg["state"] = "server"
    return "take", _safe_skip(seg)


# ─── HTTP 端点（给 pushed.html 的协助客户端） ────────────

def _get_task(task_id):
    from backend import rdm_api as _rdm
    t = _rdm.tasks.get(task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    return t


def _avg_seg_bytes(segs):
    open_segs = [s for s in segs if s["state"] in ("open", "leased")] or segs
    if not open_segs:
        return 0
    return int(sum(s["size"] for s in open_segs) / len(open_segs))


def _quota_for(task, client_id, limit_req, now):
    """按设备有效吞吐与在途字节，决定本次最多再给几段。"""
    if limit_req <= 0:
        return 0
    segs = getattr(task, "assist_segments", None) or []
    if not segs:
        return 0
    inflight = 0
    for s in segs:
        if s["state"] == "leased" and s["client"] == client_id and s.get("lease_until", 0) > now:
            inflight += max(0, s["size"] - s.get("have", 0))
    avg = _avg_seg_bytes(segs) or 1
    p = _PROFILES.get(client_id) or {}
    bps = _eff_bps(p, now)
    if bps <= 0:
        # 新设备/未测出速度：直接给 MIN_INFLIGHT_SEGS 段并行探测（源站单连接限速时
        # 只给 1 段会让设备一直卡在慢速单连接上，永远测不出真实吞吐）
        return max(0, min(limit_req, MIN_INFLIGHT_SEGS)) if inflight <= 0 else 0
    # ★ 预算下限 = MAX_INFLIGHT_SEGS 段：设备测得慢（单连接被源站限速）时也允许多段并行，
    #   靠并发拉高聚合吞吐（旧值 MIN_INFLIGHT_SEGS=12 把单机并发钉死在 12 段，安卓端升到 24 也领不到）；
    #   上不封顶部分仍按 bps * PIPELINE_SECS 估算。
    budget = max(bps * PIPELINE_SECS, avg * MAX_INFLIGHT_SEGS)
    room = budget - inflight
    if room < avg * 0.4:
        return 0
    q = int(room // avg)
    return max(1, min(limit_req, q))


@router.get("/tasks")
async def assist_tasks():
    """可协助的任务列表（仅 assist 开启且正在下载的任务）"""
    from backend import rdm_api as _rdm
    now = time.time()
    out = []
    for t in _rdm.tasks.values():
        if not getattr(t, "assist_enabled", False):
            continue
        # ★ 带宽门控：测速中/链接已跑满服务器带宽 → 不派发给协助设备
        if gate_state(t) != "on":
            continue
        if t.status not in ("starting", "downloading"):
            continue
        segs = getattr(t, "assist_segments", None) or []
        out.append({
            "task_id": t.task_id,
            "filename": t.filename,
            "status": t.status,
            "total_size": t.total_size,
            "downloaded": t.downloaded,
            "progress": round(t.progress, 2),
            "speed": round(t.speed, 1),
            "plan": getattr(t, "assist_plan", "") or "",
            "referer_required": bool(source_referer(t)),
            "cookie_required": bool(source_cookie(t)),
            "seg_total": len(segs),
            "seg_size_est": (segs[0]["size"] if segs else 0),
            "seg_done": sum(1 for s in segs if s["state"] == "done"),
            "seg_leased": sum(1 for s in segs if s["state"] == "leased" and s["lease_until"] > now),
            "seg_open": sum(1 for s in segs if s["state"] == "open"),
            "clients": len(_clients_online(t, now)),
            "usable": len(_clients_active(t, now)),
        })
    return {"ok": True, "tasks": out}


@router.post("/{task_id}/claim")
async def assist_claim(task_id: str, req: dict):
    """领取分段（limit=0 仅注册心跳）。返回分段元数据 + 源直链 URL + 断点 offset。"""
    t = _get_task(task_id)
    client_id = str(req.get("client_id") or "")[:64]
    if not client_id:
        raise HTTPException(400, "缺少 client_id")
    try:
        limit = max(0, min(int(req.get("limit") or 0), MAX_CLAIM_LIMIT))
    except Exception:
        limit = 0
    plan = str(req.get("plan") or "")
    device = str(req.get("device") or "")[:40]
    now = time.time()
    _note_client_bps(client_id, req.get("bps"), now)
    lock = _ensure_lock(t)
    out = []
    async with lock:
        if t.status not in ("starting", "downloading"):
            # 任务已结束（completed/error）或暂停中
            return {"ok": False, "error": f"任务状态 {t.status}", "status": t.status, "segments": []}
        gate = gate_state(t)
        if gate != "on":
            # ★ 带宽门控未放行：不分配分段（也不计入在线设备）
            return {"ok": True, "gate": gate, "segments": [], "plan": getattr(t, "assist_plan", "") or "",
                    "status": t.status, "quota": 0}
        t.assist_clients[client_id] = now
        if device:
            if not isinstance(getattr(t, "assist_client_names", None), dict):
                t.assist_client_names = {}
            t.assist_client_names[client_id] = device
        if plan and plan != (getattr(t, "assist_plan", "") or ""):
            return {"ok": False, "error": "plan_changed", "plan": getattr(t, "assist_plan", ""), "segments": []}
        segs = getattr(t, "assist_segments", None) or []
        quota = _quota_for(t, client_id, limit, now)
        _src_ref = source_referer(t)   # ★ 阿里云盘直链需 Referer，否则协助端 400
        _src_ck = source_cookie(t)     # ★ 夸克网盘直链需会话 Cookie（__puus），否则协助端 403
        _src_ua = source_user_agent(t)
        for s in segs:
            if len(out) >= quota:
                break
            if s["state"] == "leased" and s.get("lease_until", 0.0) <= now:
                _reset_seg(s)
            # ★ 动态接管：服务器只是“排队占位”但还没真正开始下载的段（server_run=False），
            #   协助端完成后可继续领取，不会因为 open 段被服务器一次性占完而整机空闲；
            #   已由服务器协程实际在写的段（server_run=True）不可领，避免双写冲突。
            # ★ failed 段（服务器重试耗尽/被快速失败标记）同样允许设备领取从前缀续拉，
            #   避免设备在“等待服务器抢救/等健康段收尾”期间整机闲置。
            stealable = (s["state"] == "server" and not s.get("server_run"))
            if s["state"] in ("open", "failed") or stealable:
                s["state"] = "leased"
                s["client"] = client_id
                s["lease_until"] = now + LEASE_TTL
                s["leased_at"] = now
                s["last_progress"] = now
                s["wait_since"] = 0.0
                s["server_run"] = False
                out.append({
                    "idx": s["idx"], "start": s["start"], "end": s["end"],
                    "size": s["size"], "url": t.url,
                    # ★ 从磁盘已存在的连续前缀续拉（释放/接管/换设备都不浪费）
                    "offset": _safe_skip(s),
                    # ★ 源站要求的 Referer（阿里云盘 OSS 签名把 Referer 计入，缺了直接 400）
                    "referer": _src_ref,
                    # ★ 夸克网盘 CDN 会话 Cookie（缺了 403 RequestDeniedByCallback）；
                    #   其余源站为空串
                    "cookies": _src_ck,
                    # ★ 夸克直链对应 UA（空串由协助端用默认 UA）
                    "userAgent": _src_ua,
                })
    return {
        "ok": True, "segments": out, "plan": getattr(t, "assist_plan", "") or "",
        "status": t.status,
        "quota": quota,
    }


@router.post("/{task_id}/heartbeat")
async def assist_heartbeat(task_id: str, req: dict):
    """续租 + 告诉服务器客户端仍在线 + 上报实测吞吐。"""
    t = _get_task(task_id)
    client_id = str(req.get("client_id") or "")[:64]
    if not client_id:
        raise HTTPException(400, "缺少 client_id")
    device = str(req.get("device") or "")[:40]
    now = time.time()
    _note_client_bps(client_id, req.get("bps"), now)
    lock = _ensure_lock(t)
    async with lock:
        t.assist_clients[client_id] = now
        if device:
            if not isinstance(getattr(t, "assist_client_names", None), dict):
                t.assist_client_names = {}
            t.assist_client_names[client_id] = device
        segs = getattr(t, "assist_segments", None) or []
        for idx in (req.get("segments") or []):
            try:
                idx = int(idx)
            except Exception:
                continue
            if 0 <= idx < len(segs):
                s = segs[idx]
                if s["state"] == "leased" and s["client"] == client_id:
                    s["lease_until"] = now + LEASE_TTL
    return {
        "ok": True, "status": t.status,
        "plan": getattr(t, "assist_plan", "") or "",
        "stop": bool(t._cancel_flag or t._pause_flag or t.status not in ("starting", "downloading")),
    }


@router.put("/{task_id}/segment/{idx}")
async def assist_upload(task_id: str, idx: int, request: Request,
                        client_id: str = Query(...), offset: int = Query(0),
                        plan: str = Query(default="")):
    """按偏移写入分段数据（客户端每 4MB 或每 ~1s 顺序 PUT 一次）。"""
    t = _get_task(task_id)
    if not getattr(t, "assist_enabled", False):
        raise HTTPException(409, "该任务未开启加速")
    if t._cancel_flag or t._pause_flag or t.status not in ("starting", "downloading"):
        raise HTTPException(409, "任务未在运行")
    data = await request.body()
    if len(data) == 0:
        return {"ok": False, "error": "空数据"}
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "单次上传过大")

    now = time.time()
    lock = _ensure_lock(t)
    async with lock:
        segs = getattr(t, "assist_segments", None) or []
        if idx < 0 or idx >= len(segs):
            raise HTTPException(404, "分段不存在")
        if plan and plan != (getattr(t, "assist_plan", "") or ""):
            raise HTTPException(409, "分段计划已变更")
        s = segs[idx]
        if s["state"] == "done":
            return {"ok": True, "have": s["have"], "done": True, "size": s["size"]}
        if s["state"] != "leased" or s["client"] != client_id:
            raise HTTPException(409, "该分段未被当前设备租用")
        if s["lease_until"] <= now:
            _reset_seg(s)
            raise HTTPException(409, "租约已过期")
        if offset < 0 or offset + len(data) > s["size"]:
            raise HTTPException(400, "偏移越界")
        if offset > s["have"]:
            raise HTTPException(409, f"存在空洞 have={s['have']} offset={offset}")

        # ★ 有数据成功落盘 → 这台设备必然在线：同时刷新在线时间（之前只在 claim/heartbeat 刷新，
        #   手机读源站阻塞超过 CLIENT_TTL=12s 就会显示灰色「在线」消失，但 bytes 还在涨）
        if isinstance(getattr(t, "assist_clients", None), dict):
            t.assist_clients[client_id] = now

        prev_have = s["have"]
        path = s["file"]
        def _w():
            mode = "r+b" if os.path.exists(path) else "wb"
            with open(path, mode) as f:
                f.seek(offset)
                f.write(data)
        await asyncio.get_event_loop().run_in_executor(None, _w)

        s["have"] = max(s["have"], offset + len(data))
        s["lease_until"] = now + LEASE_TTL
        s["last_progress"] = now
        # 设备贡献字节（只累计新增区间，重传不重复计）+ 质量画像
        new_bytes = max(0, offset + len(data) - prev_have)
        if new_bytes > 0:
            if not isinstance(getattr(t, "assist_bytes", None), dict):
                t.assist_bytes = {}
            t.assist_bytes[client_id] = int(t.assist_bytes.get(client_id, 0)) + new_bytes
            # 该设备恢复直连成功 → 解除“受限”标记（更新扩展/刷新页面后立即恢复参与调度）
            if isinstance(getattr(t, "assist_blocked", None), dict) and client_id in t.assist_blocked:
                t.assist_blocked.pop(client_id, None)
            _note_put_bytes(client_id, new_bytes, now)
        task_progress = getattr(t, "_segment_progress", None)
        if task_progress is not None and idx < len(task_progress):
            task_progress[idx] = min(s["have"], s["size"])
        done = s["have"] >= s["size"]
        if done:
            s["state"] = "done"
            s["by"] = "assist"
            if task_progress is not None and idx < len(task_progress):
                task_progress[idx] = s["size"]
    return {"ok": True, "have": s["have"], "done": done, "size": s["size"]}


@router.post("/{task_id}/release")
async def assist_release(task_id: str, req: dict):
    """客户端放弃分段（超时交回/失败/中止），归还给其他设备或服务器，保留已落盘进度。

    blocked=true 表示该设备直连源站受限（403/CORS/非 Range 等），服务器会暂时把它
    从可用协助者里剔除，直接自己下载，避免每段都白等 CLAIM_GRACE。
    """
    t = _get_task(task_id)
    client_id = str(req.get("client_id") or "")[:64]
    now = time.time()
    lock = _ensure_lock(t)
    async with lock:
        segs = getattr(t, "assist_segments", None) or []
        for idx in (req.get("segments") or []):
            try:
                idx = int(idx)
            except Exception:
                continue
            if 0 <= idx < len(segs):
                s = segs[idx]
                if s["state"] == "leased" and s["client"] == client_id:
                    if req.get("handoff"):
                        # ★ 客户端空闲超时主动交回：直接交给服务器接手（保留 have 断点续拉），
                        #   不再放回 open 等 CLAIM_GRACE，避免刚交回又被同一设备抢走形成抖动
                        s["state"] = "server"
                        s["client"] = ""
                        s["lease_until"] = 0.0
                        s["leased_at"] = 0.0
                        s["last_progress"] = 0.0
                        s["wait_since"] = 0.0
                        s["server_run"] = False
                    else:
                        _reset_seg(s)
        if client_id:
            _note_client_bps(client_id, req.get("bps"), now)
        if req.get("blocked") and client_id:
            if not isinstance(getattr(t, "assist_blocked", None), dict):
                t.assist_blocked = {}
            t.assist_blocked[client_id] = now
    return {"ok": True}
