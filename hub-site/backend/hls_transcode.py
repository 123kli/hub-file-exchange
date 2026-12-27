#!/usr/bin/env python3
"""HLS 实时转码模块（伪 VOD 模式）

把浏览器不能原生播放的视频（MKV/AVI/WMV/蓝光 VC-1 等）实时转码为
H.264 + AAC 的 HLS 流，前端用 hls.js 边转边播。

设计要点（v2：绝对时间轴 + 任意拖动）：
- index.m3u8 是一份完整的 VOD playlist（#EXT-X-PLAYLIST-TYPE:VOD + #EXT-X-ENDLIST），
  按 6.006s/片列出整部影片的全部分片，因此浏览器的进度条/时长天然是「文件绝对时间」；
- 分片并不预先全部转出，而是按需生成：请求 seg_NNNNN.ts 时，若当前转码窗口覆盖不到
  该分片，就杀掉旧 ffmpeg、清空旧分片、用 -ss N*6.006 + -start_number N 重启转码；
- 分片请求会等待 ffmpeg 把分片写完（以 ffmpeg 自己的 playlist 已列出为准）再返回，
  避免 hls.js 读到半截文件；
- 每次请求 index.m3u8 都会把窗口重置到 0 → 每次播放都从头开始；
- 每个文件同一时间只保留一个 ffmpeg 转码进程；转码输出 1080p 原画 8Mbps；
- 分辨率超过 1080p 时自动降到 1080p（软编 4K 无法实时）。
"""

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import aiosqlite
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response

router = APIRouter()

BASE_DIR = Path(__file__).parent.parent
DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or BASE_DIR).expanduser()
UPLOAD_DIR = DATA_DIR / "uploads"
EXCHANGE_DIR = DATA_DIR / "exchange"
HLS_ROOT = DATA_DIR / "chunks" / "hls"
DB_PATH = DATA_DIR / "data.db"

# 浏览器无法原生播放、需要转码的常见视频扩展名
TRANSCODE_EXTS = {
    "mkv", "avi", "wmv", "rmvb", "rm", "asf", "vob",
    "m2ts", "mts", "divx", "xvid", "3gp", "f4v",
}

# 转码参数（1080p 原画）
VIDEO_CODEC = "libopenh264"
VIDEO_BITRATE = 8000          # kbps
VIDEO_MAXRATE = 8000          # kbps
VIDEO_BUFSIZE = 16000         # kbps
AUDIO_CODEC = "aac"
AUDIO_BITRATE = 192           # kbps
HLS_TIME = 6                  # 秒/分片（目标）
SEG_DURATION = 6.006          # 实测 23.976fps × 144 帧 = 6.006s，用于绝对时间轴换算
GOP = 144                     # 强制 6s 关键帧间隔
MAX_HEIGHT = 1080             # 超过此高度降采样

MAX_JOBS = 3                  # 同时转码任务上限（软编 32 核约 6~7 路，留余量）
MAX_WINDOW_AHEAD = 12         # 分片号超过窗口起点 +12 视为拖动跳跃，需重启窗口
SEG_WAIT_TIMEOUT = 25.0       # 等待分片生成的最长时间
SEG_KEEP_BACK = 60            # 分片缓存：保留当前分片之前 60 片（≈6 分钟）

_jobs: dict[str, dict] = {}
_jobs_lock = asyncio.Lock()    # 保护 _jobs 结构/淘汰
_switch_lock = asyncio.Lock()  # 串行化窗口切换（避免并发分片请求互相杀进程）


async def _get_db():
    db = await aiosqlite.connect(str(DB_PATH), timeout=30)
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    return db


async def _resolve_file(file_id: str) -> tuple[Path, str, int]:
    """根据 file_id 解析磁盘文件路径。返回 (path, 磁盘文件名, is_public)。"""
    db = await _get_db()
    try:
        cur = await db.execute(
            "SELECT filename, is_public FROM files WHERE id = ? AND status = 'complete'",
            (file_id,),
        )
        row = await cur.fetchone()
    finally:
        await db.close()
    if not row:
        raise HTTPException(status_code=404, detail="文件不存在或未就绪")
    disk_name, is_public = row
    target_dir = UPLOAD_DIR if is_public else EXCHANGE_DIR
    path = target_dir / disk_name
    if not path.exists():
        raise HTTPException(status_code=404, detail="文件磁盘实体不存在")
    return path, disk_name, int(is_public)


def _probe(path: Path) -> dict:
    """ffprobe 读取时长、视频分辨率、音轨列表。"""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries",
        "format=duration:stream=index,codec_type,codec_name,width,height",
        "-of", "json", str(path),
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        data = json.loads(out.stdout or "{}")
    except Exception as e:
        return {"duration": 0.0, "width": 0, "height": 0, "audio_tracks": [], "err": str(e)}

    fmt = data.get("format", {})
    try:
        duration = float(fmt.get("duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0.0

    width = height = 0
    audio_tracks = []
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and not width:
            width = int(s.get("width") or 0)
            height = int(s.get("height") or 0)
        elif s.get("codec_type") == "audio":
            audio_tracks.append({
                # ffmpeg 的 -map 0:a:N 用的是「音频流相对序号」，不是容器绝对 stream index
                "index": len(audio_tracks),
                "codec": (s.get("codec_name") or "").lower(),
            })

    return {"duration": duration, "width": width, "height": height, "audio_tracks": audio_tracks}


def _pick_audio(audio_tracks: list) -> int | None:
    """优先选 AC3/AAC 音轨，否则第一个；无音轨返回 None。"""
    if not audio_tracks:
        return None
    for t in audio_tracks:
        if t["codec"] in ("ac3", "aac"):
            return t["index"]
    return audio_tracks[0]["index"]


def _build_ffmpeg_args(path: Path, start: float, audio_idx: int | None,
                        height: int, out_dir: Path, start_number: int) -> list[str]:
    args = [
        "ffmpeg", "-v", "error",
        "-ss", f"{start:.3f}",
        "-i", str(path),
        "-map", "0:v:0",
    ]
    if audio_idx is not None:
        args += ["-map", f"0:a:{audio_idx}"]
    else:
        args += ["-an"]

    if height > MAX_HEIGHT:
        args += ["-vf", f"scale=-2:{MAX_HEIGHT}"]

    args += [
        "-c:v", VIDEO_CODEC, "-preset", "medium",
        "-b:v", f"{VIDEO_BITRATE}k", "-maxrate", f"{VIDEO_MAXRATE}k",
        "-bufsize", f"{VIDEO_BUFSIZE}k",
        "-pix_fmt", "yuv420p",
        "-g", str(GOP), "-sc_threshold", "0",
    ]
    if audio_idx is not None:
        args += ["-c:a", AUDIO_CODEC, "-b:a", f"{AUDIO_BITRATE}k", "-ac", "2"]

    args += [
        # ★ 输出时间戳必须带上绝对偏移：ffmpeg 用 -ss 从中间起编时默认把 PTS 重置为 0，
        #   hls.js 的 VOD 进度条按 playlist 的绝对时间轴定位，PTS 归零会让拖动后的分片
        #   无法对齐到目标时间点（表现为拖动后 readyState=1 卡住）。
        "-output_ts_offset", f"{start:.3f}",
        "-f", "hls", "-hls_time", str(HLS_TIME), "-hls_list_size", "0",
        # temp_file：先写 .tmp 再 rename，最终文件名出现即代表分片已完整，避免 hls.js 读到半截 TS
        "-hls_flags", "independent_segments+temp_file",
        "-start_number", str(start_number),
        "-hls_segment_filename", str(out_dir / "seg_%05d.ts"),
        str(out_dir / "ffmpeg_index.m3u8"),   # ffmpeg 自己的 playlist，仅用于判断分片写完
    ]
    return args


async def _kill_job(file_id: str):
    job = _jobs.pop(file_id, None)
    if not job:
        return
    proc = job.get("proc")
    if proc and proc.returncode is None:
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        except Exception:
            pass
    logf = job.get("logf")
    if logf:
        try:
            logf.close()
        except Exception:
            pass
    # 清空旧分片目录
    d = job.get("dir")
    if d and d.exists():
        shutil.rmtree(d, ignore_errors=True)


def _next_job_to_evict(now: float) -> str | None:
    """超过 MAX_JOBS 时，淘汰最久未访问的任务。"""
    if len(_jobs) < MAX_JOBS:
        return None
    oldest_id, oldest_ts = None, None
    for fid, job in _jobs.items():
        ts = job.get("last_access", 0)
        if oldest_ts is None or ts < oldest_ts:
            oldest_ts, oldest_id = ts, fid
    return oldest_id


async def _start_window(file_id: str, path: Path, n: int, info: dict,
                        audio_idx: int | None) -> dict:
    """重启转码窗口，从分片编号 n 开始输出。调用方需持有 _switch_lock。"""
    async with _jobs_lock:
        await _kill_job(file_id)
        evict = _next_job_to_evict(time.time())
        if evict:
            await _kill_job(evict)

        out_dir = HLS_ROOT / file_id
        out_dir.mkdir(parents=True, exist_ok=True)
        for f in out_dir.iterdir():
            try:
                if f.is_file():
                    f.unlink()
            except OSError:
                pass

        duration = info.get("duration", 0.0)
        start = n * SEG_DURATION
        if duration > 0:
            start = min(start, max(0.0, duration - 1.0))

        height = info.get("height", 0) or MAX_HEIGHT
        logf = open(out_dir / "ffmpeg.log", "w")
        args = _build_ffmpeg_args(path, start, audio_idx, height, out_dir, n)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=logf,
            )
        except FileNotFoundError:
            logf.close()
            raise HTTPException(status_code=500, detail="ffmpeg 不可用")
        except Exception as e:
            logf.close()
            raise HTTPException(status_code=500, detail=f"转码启动失败: {e}")

        _jobs[file_id] = {
            "proc": proc, "dir": out_dir, "window_start": n,
            "audio_idx": audio_idx, "last_access": time.time(), "logf": logf,
            "path": path, "info": info,
        }
        return _jobs[file_id]


def _seg_ready(job: dict, seg_name: str) -> bool:
    """分片写完的判定：文件存在且 ffmpeg 自己的 playlist 已列出它。"""
    p = job["dir"] / seg_name
    if not p.is_file():
        return False
    try:
        if p.stat().st_size <= 0:
            return False
        pl = job["dir"] / "ffmpeg_index.m3u8"
        if pl.exists() and seg_name in pl.read_text(encoding="utf-8", errors="ignore"):
            return True
    except OSError:
        pass
    return False


def _prune_segments(job: dict, n: int):
    """保留最近 SEG_KEEP_BACK 个分片，避免长时间播放把磁盘写满。"""
    d = job.get("dir")
    if not d or not d.exists():
        return
    floor = n - SEG_KEEP_BACK
    if floor <= 0:
        return
    job["prune_floor"] = floor   # 记录已清理边界：请求编号小于它的分片必须重启窗口重转
    for f in d.iterdir():
        m = re.fullmatch(r"seg_(\d{5})\.ts", f.name)
        if m and int(m.group(1)) < floor:
            try:
                f.unlink()
            except OSError:
                pass


async def _wait_segment(job: dict, seg_name: str, n: int | None = None) -> Path | None:
    deadline = time.time() + SEG_WAIT_TIMEOUT
    while time.time() < deadline:
        if _seg_ready(job, seg_name):
            return job["dir"] / seg_name
        # 分片已被分片缓存清理掉（用户拖回较早时间点）→ 立刻让调用方重启窗口，不要空等 25s
        if n is not None and n < job.get("prune_floor", 0):
            return None
        proc = job.get("proc")
        if proc is not None and proc.returncode is not None and proc.returncode != 0:
            return None
        await asyncio.sleep(0.12)
    return None


def _vod_playlist(duration: float) -> str:
    """生成完整 VOD playlist：整部影片的分片列表 → 进度条即绝对时间轴。"""
    count = max(1, int(math.ceil(duration / SEG_DURATION))) if duration > 0 else 1
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:6",
        "#EXT-X-TARGETDURATION:7",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
    ]
    for i in range(count):
        lines.append(f"#EXTINF:{SEG_DURATION:.3f},")
        lines.append(f"seg_{i:05d}.ts")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


@router.get("/api/stream/hls/{file_id}/index.m3u8")
async def hls_index(file_id: str, start: float = Query(0.0, ge=0.0)):
    """返回完整 VOD playlist，并把转码窗口重置到 0（每次播放都从头开始）。"""
    path, _disk, _pub = await _resolve_file(file_id)
    info = _probe(path)
    audio_idx = _pick_audio(info.get("audio_tracks", []))

    # 重开播放（含刷新/重新点预览）→ 一律从 0 开始，清掉上次拖动留下的窗口
    async with _switch_lock:
        await _start_window(file_id, path, 0, info, audio_idx)

    return Response(_vod_playlist(info.get("duration", 0.0)),
                    media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@router.get("/api/stream/hls/{file_id}/info")
async def hls_info(file_id: str):
    """返回转码元信息：时长、分辨率、音轨、是否需要转码。"""
    path, _disk, _pub = await _resolve_file(file_id)
    info = _probe(path)
    ext = path.suffix.lower().lstrip(".")
    return {
        "file_id": file_id,
        "duration": info.get("duration", 0.0),
        "width": info.get("width", 0),
        "height": info.get("height", 0),
        "audio_tracks": info.get("audio_tracks", []),
        "need_transcode": ext in TRANSCODE_EXTS,
        "ext": ext,
        "seg_duration": SEG_DURATION,
    }


@router.get("/api/stream/hls/{file_id}/{seg_name}")
async def hls_segment(file_id: str, seg_name: str):
    """返回 HLS 分片（按需转码：不在当前窗口则重启 ffmpeg 到该分片起点）。"""
    if not re.fullmatch(r"seg_\d{5}\.ts", seg_name):
        raise HTTPException(status_code=400, detail="非法分片名")
    n = int(seg_name[4:9])
    seg_name = f"seg_{n:05d}.ts"

    # 快速路径：分片已就绪
    job = _jobs.get(file_id)
    if job and job["window_start"] <= n and _seg_ready(job, seg_name):
        job["last_access"] = time.time()
        _prune_segments(job, n)
        return FileResponse(job["dir"] / seg_name, media_type="video/mp2t",
                            headers={"Cache-Control": "public, max-age=3600"})

    async with _switch_lock:
        job = _jobs.get(file_id)
        need_switch = (
            job is None
            or (job["proc"].returncode is not None and job["proc"].returncode != 0)
            or n < job["window_start"]
            or n > job["window_start"] + MAX_WINDOW_AHEAD
        )
        if need_switch:
            if job:
                path, info = job["path"], job["info"]
                audio_idx = job["audio_idx"]
            else:
                path, _disk, _pub = await _resolve_file(file_id)
                info = _probe(path)
                audio_idx = _pick_audio(info.get("audio_tracks", []))
            job = await _start_window(file_id, path, n, info, audio_idx)

        job["last_access"] = time.time()
        seg = await _wait_segment(job, seg_name, n)
        # 被清理掉的旧分片：重启转码窗口到该分片再等一次
        if not seg and n < job.get("prune_floor", 0):
            job = await _start_window(file_id, job["path"], n, job["info"], job["audio_idx"])
            seg = await _wait_segment(job, seg_name, n)

    if not seg:
        raise HTTPException(status_code=504, detail=f"分片 {seg_name} 转码超时，请重试")
    _prune_segments(job, n)
    return FileResponse(seg, media_type="video/mp2t",
                        headers={"Cache-Control": "public, max-age=3600"})


@router.post("/api/stream/hls/{file_id}/stop")
async def hls_stop(file_id: str):
    """停止转码并清理临时分片（前端关闭播放器时调用）。"""
    async with _switch_lock:
        async with _jobs_lock:
            await _kill_job(file_id)
    return {"ok": True}


async def cleanup_all():
    """进程退出时清理所有转码会话。"""
    async with _jobs_lock:
        for fid in list(_jobs.keys()):
            await _kill_job(fid)
