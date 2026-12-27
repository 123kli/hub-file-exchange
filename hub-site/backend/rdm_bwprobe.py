"""服务器入口带宽探测（用于判定是否值得启用众机加速）

思路：
  众机加速的数据最终都要由协助设备回传到本服务器（走服务器入口带宽）。
  若源站链接本身就能跑满服务器入口带宽 → 服务器是瓶颈，加速设备帮不上忙，纯属浪费；
  只有当 **服务器入口带宽 > 链接实际能跑到的最大带宽** 时，众机加速才有收益。

实现：
  - 用国内公共镜像站的大文件做一次 2s × 4 并发的 Range 下载，聚合吞吐即服务器入口带宽；
  - 结果写入 rdm_downloads/.server_bw.json，6 小时内复用（重启进程也不重复测）；
  - 可用环境变量 `RDM_SERVER_MAX_BPS` 直接覆盖（字节/秒，0/未设置=自动探测）；
  - 探测失败返回 0，上层按“未知”处理（保持旧行为：允许众机加速）。
"""
import asyncio
import json
import os
import time
from pathlib import Path

import aiohttp

_DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or Path(__file__).parent.parent).expanduser()
CACHE_FILE = _DATA_DIR / "rdm_downloads" / ".server_bw.json"
CACHE_TTL = 6 * 3600.0
PROBE_SECS = 2.0          # 每路探测时长
PROBE_CONNS = 4           # 并发连接数（单连接可能被限速，需多连接才测得出入口上限）
PROBE_RANGE = 16 * 1024 * 1024  # 单连接最多取 16MB（够测 2s）
SOURCES = [
    "https://mirrors.huaweicloud.com/ubuntu/ls-lR.gz",
    "https://mirrors.cloud.tencent.com/ubuntu/ls-lR.gz",
]
MIN_VALID_BPS = 1 * 1024 * 1024  # 低于 1MB/s 视为探测异常（不写缓存）

_lock = None
_result = None  # {"bps": float, "ts": float, "source": str}


def _env_bps():
    try:
        v = float(os.environ.get("RDM_SERVER_MAX_BPS", "0") or 0)
        return v if v > 0 else 0.0
    except Exception:
        return 0.0


def _load_disk():
    try:
        if CACHE_FILE.exists():
            d = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict) and float(d.get("bps", 0)) > 0 and time.time() - float(d.get("ts", 0)) < CACHE_TTL:
                return {"bps": float(d["bps"]), "ts": float(d["ts"]), "source": str(d.get("source", ""))}
    except Exception:
        pass
    return None


def _save_disk(res):
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def cached_bps():
    """同步读取缓存（不触发探测）；未知返回 0。"""
    global _result
    env = _env_bps()
    if env:
        return env
    now = time.time()
    if _result and now - _result.get("ts", 0) < CACHE_TTL:
        return _result.get("bps", 0.0)
    d = _load_disk()
    if d:
        _result = d
        return d["bps"]
    return 0.0


async def _stream_once(session, url, stats, dur):
    deadline = time.monotonic() + dur
    try:
        async with session.get(
            url,
            headers={"Range": f"bytes=0-{PROBE_RANGE - 1}"},
            timeout=aiohttp.ClientTimeout(total=dur + 5, connect=4, sock_read=4),
        ) as r:
            if r.status not in (200, 206):
                return
            async for chunk in r.content.iter_chunked(512 * 1024):
                stats.append(len(chunk))
                if time.monotonic() >= deadline:
                    break
    except Exception:
        pass


async def _measure_source(url):
    """4 并发拉取 dur 秒，返回聚合吞吐 bytes/s；失败返回 0。"""
    stats = []
    t0 = time.monotonic()
    try:
        async with aiohttp.ClientSession() as s:
            await asyncio.gather(*[_stream_once(s, url, stats, PROBE_SECS) for _ in range(PROBE_CONNS)])
    except Exception:
        pass
    dt = time.monotonic() - t0
    total = sum(stats)
    if dt <= 0 or total <= 0:
        return 0.0
    return total / dt


async def _measure():
    global _result
    best = 0.0
    best_src = ""
    for url in SOURCES:
        try:
            bps = await _measure_source(url)
        except Exception:
            bps = 0.0
        print(f"[RDM bwprobe] {url.split('/')[2]} → {bps / 1024 / 1024:.1f} MB/s", flush=True)
        if bps > best:
            best, best_src = bps, url
    if best >= MIN_VALID_BPS:
        _result = {"bps": best, "ts": time.time(), "source": best_src}
        _save_disk(_result)
        print(f"[RDM bwprobe] 服务器入口带宽 ≈ {best / 1024 / 1024:.1f} MB/s", flush=True)
        return best
    print("[RDM bwprobe] 探测失败/过慢，众机加速按默认（允许）处理", flush=True)
    return 0.0


async def get_server_max_bps(force=False):
    """返回服务器入口最大带宽（bytes/s）；0 = 未知（允许众机加速）。"""
    global _result, _lock
    env = _env_bps()
    if env:
        return env
    now = time.time()
    if not force:
        if _result and now - _result.get("ts", 0) < CACHE_TTL:
            return _result.get("bps", 0.0)
        d = _load_disk()
        if d:
            _result = d
            return d["bps"]
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        if not force:
            if _result and time.time() - _result.get("ts", 0) < CACHE_TTL:
                return _result.get("bps", 0.0)
            d = _load_disk()
            if d:
                _result = d
                return d["bps"]
        try:
            return await _measure()
        except Exception as e:
            print(f"[RDM bwprobe] err: {e}", flush=True)
            return 0.0


async def warmup():
    """启动后台预热：缓存过期才真正探测。"""
    try:
        if _env_bps() or cached_bps() > 0:
            return
        await get_server_max_bps()
    except Exception:
        pass


if __name__ == "__main__":
    async def _main():
        bps = await get_server_max_bps(force=True)
        print(f"server_max_bps={bps:.0f} ({bps / 1024 / 1024:.1f} MB/s)")
    asyncio.run(_main())
