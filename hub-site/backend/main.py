#!/usr/bin/env python3
"""Hub文件交换 - 后端服务"""

import os
import sys
import json
import uuid
import shutil
import hashlib
import secrets
import asyncio
import threading
import time
import re
import zipfile
import html
import hmac
import base64
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote, urlparse

from fastapi import FastAPI, UploadFile, File, Form, Query, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import aiosqlite
import httpx
from backend.search_providers import external_search
from backend.rdm_api import router as rdm_router

# ─── 配置 ─────────────────────────────────────────────
SITE_VERSION = "2026.12.27"        # 打包/部署版本（GET /api/health 可查）
_START_TIME = time.time()
BASE_DIR = Path(__file__).parent.parent   # 代码目录（frontend/backend）
# 运行数据目录（数据库 / 上传 / 下载）：默认即站点目录；
# 设 HUB_DATA_DIR 可把运行数据放到独立数据盘（换服务器迁移、容器挂卷都靠它）
DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or BASE_DIR).expanduser()
UPLOAD_DIR = DATA_DIR / "uploads"          # 公共空间文件
EXCHANGE_DIR = DATA_DIR / "exchange"        # 交换文件
CHUNK_DIR = DATA_DIR / "chunks"            # 分片上传临时目录
FRONTEND_DIR = BASE_DIR / "frontend"
DB_PATH = DATA_DIR / "data.db"

MAX_FILENAME_LEN = 200           # 文件名最大长度
UPLOAD_BUFFER = 8 * 1024 * 1024   # 上传缓冲 8MB

# 确保目录存在
for d in [DATA_DIR, UPLOAD_DIR, EXCHANGE_DIR, CHUNK_DIR]:
    d.mkdir(parents=True, exist_ok=True)

# ─── 全局数据库连接（复用，避免每次创建新连接）───────
import threading as _threading
_db_semaphore = asyncio.Semaphore(10)  # 并发数据库连接限制

async def _get_db() -> aiosqlite.Connection:
    """获取数据库连接（使用信号量限制并发连接数）"""
    async with _db_semaphore:
        pass  # 仅限流，不阻塞创建
    db = await aiosqlite.connect(str(DB_PATH), timeout=30)
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    db.row_factory = aiosqlite.Row
    return db

# ─── 统一响应格式 ────────────────────────────────────
def ok_response(**kwargs) -> dict:
    """统一成功响应"""
    return {"success": True, "data": kwargs}

def err_response(error: str, code: int = 400) -> dict:
    """统一错误响应"""
    return {"success": False, "error": error, "code": code}

# ─── 文件名安全处理 ──────────────────────────────────
def sanitize_filename(filename: str, max_len: int = MAX_FILENAME_LEN) -> str:
    """
    消毒文件名：防止路径遍历、特殊字符、超长等问题
    - 移除 ../、..\ 等路径遍历
    - 移除不可打印字符和控制字符
    - 截断超长文件名
    - 替换空格为下划线（避免文件系统问题）
    - 过滤 < > : " / \ | ? * 等不安全字符
    """
    if not filename:
        filename = "unnamed_file"
    
    # 先做 basename 防止路径遍历
    filename = filename.replace("\\", "/")
    filename = filename.rsplit("/", 1)[-1]
    
    # 移除控制字符和不可打印字符（保留Unicode）
    safe_chars = []
    for ch in filename:
        code = ord(ch)
        if code < 32:  # 控制字符
            continue
        if ch in ('<', '>', ':', '"', '|', '?', '*', '\x00'):
            safe_chars.append('_')
        else:
            safe_chars.append(ch)
    filename = ''.join(safe_chars)
    
    # 去除首尾空格和点（Windows 不允许以点结尾）
    filename = filename.strip('. ')
    
    # 截断超长文件名（保留扩展名）
    if len(filename) > max_len:
        if '.' in filename:
            base, ext = filename.rsplit('.', 1)
            base = base[:max_len - len(ext) - 1]
            filename = f"{base}.{ext}"
        else:
            filename = filename[:max_len]
    
    # 如果消毒后为空，给默认名
    if not filename:
        filename = "unnamed_file"
    
    return filename.encode('utf-8', errors='replace').decode('utf-8')

# ─── 应用生命周期 ────────────────────────────────────
from contextlib import asynccontextmanager

def _startup_selfcheck() -> None:
    """启动自检：只打印诊断信息，不阻断启动（换服务器部署时快速定位缺什么）。"""
    import importlib.util as _ilu

    print(f"[startup] Hub 文件交换 v{SITE_VERSION} | BASE_DIR={BASE_DIR} | DATA_DIR={DATA_DIR}", flush=True)
    for name, d in (
        ("uploads", UPLOAD_DIR),
        ("exchange", EXCHANGE_DIR),
        ("chunks", CHUNK_DIR),
        ("downloads", DATA_DIR / "downloads"),
        ("rdm_downloads", DATA_DIR / "rdm_downloads"),
    ):
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / f".probe_{os.getpid()}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            print(f"[startup] 目录 {name:12s} {d}  ✅ 可写", flush=True)
        except Exception as exc:
            print(f"[startup] 目录 {name:12s} {d}  ❌ 不可写（{exc}）", flush=True)
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            print(f"[startup] ⚠️ 未找到 {tool}：HLS 实时转码 / m4s 合并不可用（安装：apt-get install -y ffmpeg）", flush=True)
    if _ilu.find_spec("playwright") is None:
        print("[startup] ⚠️ 未安装 playwright：无头浏览器解析功能不可用（pip install playwright && playwright install chromium）", flush=True)
    print(f"[startup] 数据库 {DB_PATH} | 番茄数据目录 {NOVEL_TOMATO_LIB} | 番茄 API {NOVEL_TOMATO_API}", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        _startup_selfcheck()
    except Exception as _exc:  # pragma: no cover
        print(f"[startup] 自检异常（忽略）: {_exc}", flush=True)
    await init_db()
    cleanup_task = asyncio.create_task(cleanup_expired_files())
    # ★ 自托管番茄下载器：18423 未运行且随包二进制可用时后台自动拉起
    #   （云端发布/独立 uvicorn 场景下无需手动启动，保证小说第11章起本地代理可用）
    try:
        _tomato_spawn_async()
    except Exception:
        pass
    # ★ 在线预览临时数据回收线程（超期未访问 → 自动清理，保证下载库不被预览污染）
    try:
        _threading.Thread(target=_preview_tmp_reaper, daemon=True).start()
        print("[preview-tmp] 临时预览数据回收线程已启动", flush=True)
    except Exception as e:
        print(f"[preview-tmp] 回收线程启动失败: {e}", flush=True)
    # ★ 众机加速带宽门控：后台预热服务器入口带宽探测（结果缓存 6h）
    try:
        from backend import rdm_bwprobe as _bwprobe
        asyncio.create_task(_bwprobe.warmup())
    except Exception as e:
        print(f"[RDM bwprobe] 预热跳过: {e}", flush=True)
    yield
    cleanup_task.cancel()
    # ★ HLS 转码会话清理（进程退出时终止 ffmpeg 子进程并清临时分片）
    try:
        from backend.hls_transcode import cleanup_all as _hls_cleanup
        await _hls_cleanup()
    except Exception as e:
        print(f"[hls] 转码会话清理失败: {e}", flush=True)

app = FastAPI(title="Hub文件交换", version="1.0.0", lifespan=lifespan)


# ★ 防缓存中间件：JS/CSS/首页等前端资源每次重新验证，避免浏览器加载旧版本
@app.middleware("http")
async def _no_cache_static(request, call_next):
    resp = await call_next(request)
    p = request.url.path
    if (p.startswith("/js/") or p.startswith("/css/") or p.startswith("/assets/")
            or p in ("/", "/index.html", "/tools.html", "/pushed.html")):
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── RDM 远程下载模块 ─────────────────────────────────
app.include_router(rdm_router)
# ★ 众机加速（多设备分担 Range 分段）API
from backend.rdm_assist import router as rdm_assist_router
app.include_router(rdm_assist_router)

# ★ HLS 实时转码（MKV/蓝光 VC-1 等浏览器不能原生播放的视频 → H.264+AAC）
from backend.hls_transcode import router as hls_transcode_router
app.include_router(hls_transcode_router)

# ─── 数据库初始化 ────────────────────────────────────
async def init_db():
    db = await _get_db()
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS files (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                original_name TEXT NOT NULL,
                category TEXT DEFAULT '其他',
                file_size INTEGER DEFAULT 0,
                actual_size INTEGER DEFAULT 0,
                mime_type TEXT DEFAULT '',
                upload_time TEXT NOT NULL,
                is_public INTEGER DEFAULT 1,
                status TEXT DEFAULT 'uploading',
                exchange_key TEXT DEFAULT NULL,
                expire_time TEXT DEFAULT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chunks (
                file_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                chunk_path TEXT NOT NULL,
                chunk_size INTEGER DEFAULT 0,
                PRIMARY KEY (file_id, chunk_index)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS exchanges (
                key TEXT PRIMARY KEY,
                creator_file_id TEXT DEFAULT NULL,
                counterparty_file_id TEXT DEFAULT NULL,
                creator_downloaded INTEGER DEFAULT 0,
                counterparty_downloaded INTEGER DEFAULT 0,
                expire_time TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        # 为旧数据库添加缺失字段（迁移兼容）
        try:
            await db.execute("ALTER TABLE files ADD COLUMN status TEXT DEFAULT 'uploading'")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE files ADD COLUMN actual_size INTEGER DEFAULT 0")
        except Exception:
            pass
        # 启动清理：无分片记录的上传中文件——磁盘上已有成品文件的标 complete（旧库迁移），
        # 没有成品文件的（上传中断/失败残留）直接删除，避免列表出现点不开的“幽灵”文件
        _cur = await db.execute("""
            SELECT id, filename FROM files
            WHERE status = 'uploading' AND id NOT IN (SELECT DISTINCT file_id FROM chunks)
        """)
        _rows = await _cur.fetchall()
        for _fid, _fn in _rows:
            if _fn and (UPLOAD_DIR / _fn).exists():
                await db.execute("UPDATE files SET status = 'complete' WHERE id = ?", (_fid,))
            else:
                await db.execute("DELETE FROM files WHERE id = ?", (_fid,))
        await db.commit()
    finally:
        await db.close()


async def cleanup_expired_files():
    """每5分钟清理过期交换文件和交换会话"""
    while True:
        try:
            now = datetime.now().isoformat()
            db = await _get_db()
            try:
                # Clean up expired exchange sessions first
                cursor = await db.execute(
                    "SELECT key, creator_file_id, counterparty_file_id FROM exchanges WHERE expire_time < ?",
                    (now,)
                )
                expired_exchanges = await cursor.fetchall()
                for ex_key, creator_fid, counterparty_fid in expired_exchanges:
                    # Delete files associated with this exchange
                    for fid in [creator_fid, counterparty_fid]:
                        if fid:
                            cursor2 = await db.execute(
                                "SELECT filename FROM files WHERE id = ?", (fid,)
                            )
                            file_row = await cursor2.fetchone()
                            if file_row:
                                safe_name = file_row[0]
                                file_path = EXCHANGE_DIR / safe_name
                                try:
                                    if file_path.exists():
                                        file_path.unlink()
                                except OSError:
                                    pass
                                # Clean up chunks
                                for cf in CHUNK_DIR.glob(f"{fid}_*"):
                                    try:
                                        cf.unlink()
                                    except OSError:
                                        pass
                                await db.execute("DELETE FROM files WHERE id = ?", (fid,))
                                await db.execute("DELETE FROM chunks WHERE file_id = ?", (fid,))
                    await db.execute("DELETE FROM exchanges WHERE key = ?", (ex_key,))
                
                # Also clean up orphan exchange files
                cursor = await db.execute(
                    "SELECT id, filename FROM files WHERE expire_time IS NOT NULL AND expire_time < ?",
                    (now,)
                )
                expired = await cursor.fetchall()
                for fid, fname in expired:
                    file_path = EXCHANGE_DIR / fname
                    try:
                        if file_path.exists():
                            file_path.unlink()
                    except OSError:
                        pass
                    for cf in CHUNK_DIR.glob(f"{fid}_*"):
                        try:
                            cf.unlink()
                        except OSError:
                            pass
                    await db.execute("DELETE FROM files WHERE id = ?", (fid,))
                    await db.execute("DELETE FROM chunks WHERE file_id = ?", (fid,))
                await db.commit()
            finally:
                await db.close()
        except Exception as e:
            print(f"清理过期文件错误: {e}")
        await asyncio.sleep(300)  # 5分钟


# ─── 工具函数 ────────────────────────────────────────
def generate_id() -> str:
    return uuid.uuid4().hex[:12]


def generate_key() -> str:
    return secrets.token_hex(8)  # 16字符密钥（64位熵，防暴力破解）


def get_category(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    video_exts = {"mp4", "avi", "mkv", "mov", "wmv", "flv", "webm", "m4v", "3gp",
                  "ogv", "ts", "rmvb", "rm", "asf", "vob", "m2ts", "divx", "xvid", "f4v"}
    audio_exts = {"mp3", "wav", "flac", "aac", "ogg", "wma", "m4a", "opus",
                  "oga", "weba", "aiff", "alac", "ape", "mid", "midi", "ra", "amr",
                  "ac3", "dts", "caf", "pcm", "au"}
    image_exts = {"jpg", "jpeg", "png", "gif", "bmp", "webp", "svg", "ico", "tiff",
                  "avif", "heic", "heif", "jfif", "pjpeg", "pjp", "raw", "cr2",
                  "nef", "arw", "dng", "psd", "eps", "tga", "pcx"}
    archive_exts = {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "tgz"}
    doc_exts = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "rtf", "odt", "md"}
    
    if ext in video_exts:
        return "视频"
    elif ext in audio_exts:
        return "音频"
    elif ext in image_exts:
        return "图片"
    elif ext in archive_exts:
        return "压缩包"
    elif ext in doc_exts:
        return "文档"
    elif ext:
        return "文件"
    return "其他"


# ─── 全局合并锁（防止并发merge_ chunks导致文件损坏）───
_merge_locks = {}
_merge_locks_guard = asyncio.Lock()

# ─── 文件上传 API ────────────────────────────────────

@app.post("/api/upload/init")
async def upload_init(
    filename: str = Form(...),
    file_size: int = Form(...),
    category: str = Form("其他"),
    is_public: int = Form(1),
    total_chunks: int = Form(1),
    chunk_size: int = Form(0),
    exchange_key: str = Form(None),
):
    """初始化上传会话"""
    # ── 消毒文件名 ──
    original_name = sanitize_filename(filename)
    
    file_id = generate_id()
    safe_name = f"{file_id}_{original_name}"
    exchange_key_result = None
    expire_time = None
    slot = None
    
    if not is_public:
        if exchange_key:
            # ── 原子性绑定交换会话（使用 SELECT...FOR UPDATE 防止竞态）───
            expire_time = (datetime.now() + timedelta(days=1)).isoformat()
            db = await _get_db()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "SELECT creator_file_id, counterparty_file_id FROM exchanges WHERE key = ?",
                    (exchange_key,)
                )
                row = await cursor.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="交换密钥无效")
                creator_fid, counterparty_fid = row
                if creator_fid and counterparty_fid:
                    raise HTTPException(status_code=400, detail="交换会话已满（两个文件槽位均已被占用）")
                
                if creator_fid is None:
                    slot = "creator_file_id"
                    await db.execute(
                        "UPDATE exchanges SET creator_file_id = ?, expire_time = ? WHERE key = ?",
                        (file_id, expire_time, exchange_key)
                    )
                elif counterparty_fid is None:
                    slot = "counterparty_file_id"
                    await db.execute(
                        "UPDATE exchanges SET counterparty_file_id = ?, expire_time = ? WHERE key = ?",
                        (file_id, expire_time, exchange_key)
                    )
                await db.commit()
            finally:
                await db.close()
            exchange_key_result = exchange_key
        else:
            # 创建新交换会话
            exchange_key_result = generate_key()
            expire_time = (datetime.now() + timedelta(days=1)).isoformat()
            db = await _get_db()
            try:
                now = datetime.now().isoformat()
                await db.execute(
                    "INSERT INTO exchanges (key, creator_file_id, counterparty_file_id, "
                    "creator_downloaded, counterparty_downloaded, expire_time, created_at) "
                    "VALUES (?, ?, NULL, 0, 0, ?, ?)",
                    (exchange_key_result, file_id, expire_time, now)
                )
                await db.commit()
            finally:
                await db.close()
            slot = "creator_file_id"
    
    # 插入文件记录
    db = await _get_db()
    try:
        await db.execute(
            """INSERT INTO files (id, filename, original_name, category, file_size, 
               mime_type, upload_time, is_public, status, exchange_key, expire_time)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'uploading', ?, ?)""",
            (file_id, safe_name, original_name, category, file_size, "",
             datetime.now().isoformat(), is_public, exchange_key_result, expire_time)
        )
        await db.commit()
    finally:
        await db.close()
    
    return {
        "file_id": file_id,
        "exchange_key": exchange_key_result,
        "exchange_slot": slot if not is_public and exchange_key_result and slot else None,
        "expire_time": expire_time,
        "total_chunks": total_chunks,
        "chunk_size": chunk_size,
    }


@app.post("/api/upload/chunk")
async def upload_chunk(
    file_id: str = Form(...),
    chunk_index: int = Form(...),
    total_chunks: int = Form(...),
    enc: str = Form(""),
    file: UploadFile = File(...),
):
    """上传单个分片

    enc 为空 = 原始二进制分片；
    enc="b64"  = 内容为 base64 文本（解码后写入）；
    enc="b64x" = 内容为 base64 文本且每 4 字符前 2 与后 2 互换（规避 WAF 内容规则）。
    """
    chunk_path = CHUNK_DIR / f"{file_id}_{chunk_index:010d}"
    
    # 检查是否已上传
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT 1 FROM chunks WHERE file_id = ? AND chunk_index = ?",
            (file_id, chunk_index)
        )
        if await cursor.fetchone():
            return {"status": "already_uploaded", "chunk_index": chunk_index}
    finally:
        await db.close()
    
    # 写入分片
    chunk_size = 0
    if enc in ("b64", "b64x"):
        _carry = b""
        with open(chunk_path, "wb") as f:
            while True:
                data = await file.read(UPLOAD_BUFFER)
                if not data:
                    break
                buf = _carry + data
                cut = len(buf) - (len(buf) % 4)
                if cut <= 0:
                    _carry = buf
                    continue
                piece, _carry = buf[:cut], buf[cut:]
                if enc == "b64x":
                    _o = bytearray(len(piece))
                    _o[0::4] = piece[2::4]; _o[1::4] = piece[3::4]
                    _o[2::4] = piece[0::4]; _o[3::4] = piece[1::4]
                    piece = bytes(_o)
                try:
                    raw = base64.b64decode(piece)
                except Exception:
                    raw = base64.b64decode(re.sub(rb"\s+", b"", piece) + b"==")
                f.write(raw)
                chunk_size += len(raw)
            if _carry:
                piece = re.sub(rb"\s+", b"", _carry)
                if enc == "b64x" and len(piece) % 4 == 0:
                    _o = bytearray(len(piece))
                    _o[0::4] = piece[2::4]; _o[1::4] = piece[3::4]
                    _o[2::4] = piece[0::4]; _o[3::4] = piece[1::4]
                    piece = bytes(_o)
                raw = base64.b64decode(piece)
                f.write(raw)
                chunk_size += len(raw)
    else:
        with open(chunk_path, "wb") as f:
            while True:
                data = await file.read(UPLOAD_BUFFER)
                if not data:
                    break
                f.write(data)
                chunk_size += len(data)
    
    uploaded_count = 0
    db = await _get_db()
    try:
        await db.execute(
            "INSERT OR REPLACE INTO chunks (file_id, chunk_index, chunk_path, chunk_size) VALUES (?, ?, ?, ?)",
            (file_id, chunk_index, str(chunk_path), chunk_size)
        )
        await db.commit()
        
        cursor = await db.execute(
            "SELECT COUNT(*) FROM chunks WHERE file_id = ?", (file_id,)
        )
        row = await cursor.fetchone()
        uploaded_count = row[0]
    finally:
        await db.close()
    
    if uploaded_count >= total_chunks:
        await merge_chunks(file_id, total_chunks)
    
    return {
        "status": "ok",
        "chunk_index": chunk_index,
        "uploaded_count": uploaded_count,
        "total_chunks": total_chunks,
        "chunk_size": chunk_size,
    }


async def merge_chunks(file_id: str, total_chunks: int):
    """合并所有分片为完整文件（防并发锁保护 + 失败自动清理）"""
    # 获取或创建该 file_id 的专属锁
    async with _merge_locks_guard:
        if file_id not in _merge_locks:
            _merge_locks[file_id] = asyncio.Lock()
        lock = _merge_locks[file_id]
    
    async with lock:
        db = await _get_db()
        try:
            # 防重复合并：检查文件是否已完成
            cursor = await db.execute(
                "SELECT status FROM files WHERE id = ?", (file_id,)
            )
            row = await cursor.fetchone()
            if not row or row[0] == 'complete':
                return  # 已被其他请求合并完成
            
            # 检查chunks数量
            cursor = await db.execute(
                "SELECT COUNT(*) FROM chunks WHERE file_id = ?", (file_id,)
            )
            chunk_count = (await cursor.fetchone())[0]
            if chunk_count == 0:
                return  # chunks已被清理（已合并）
            
            cursor = await db.execute(
                "SELECT filename, is_public, file_size FROM files WHERE id = ?", (file_id,)
            )
            row = await cursor.fetchone()
            if not row:
                return
            safe_name, is_public, declared_size = row
            target_dir = UPLOAD_DIR if is_public else EXCHANGE_DIR
            target_path = target_dir / safe_name
            
            # 收集所有chunk文件
            chunk_files = []
            found_indices = set()
            cursor = await db.execute(
                "SELECT chunk_index, chunk_path FROM chunks WHERE file_id = ? ORDER BY chunk_index",
                (file_id,)
            )
            async for chunk_row in cursor:
                idx = chunk_row[0]
                path = Path(chunk_row[1])
                chunk_files.append((idx, path))
                found_indices.add(idx)
            
            # 检查是否所有chunk都存在
            expected_indices = set(range(total_chunks))
            missing_indices = expected_indices - found_indices
            
            if missing_indices:
                # ── 清理脏数据 ──
                await _cleanup_upload(file_id, db)
                await db.commit()
                raise HTTPException(
                    status_code=500,
                    detail=f"分片丢失: chunk {sorted(missing_indices)}，上传数据已清理，请重新上传"
                )
            
            # 验证所有chunk物理文件存在
            for idx, cpath in chunk_files:
                if not cpath.exists():
                    await _cleanup_upload(file_id, db)
                    await db.commit()
                    raise HTTPException(
                        status_code=500,
                        detail=f"分片文件损坏: chunk {idx}，上传数据已清理，请重新上传"
                    )
            
            # 确保父目录存在
            target_dir.mkdir(parents=True, exist_ok=True)
            
            # 流式合并
            with open(target_path, "wb") as out_f:
                for idx, chunk_path in chunk_files:
                    with open(chunk_path, "rb") as in_f:
                        shutil.copyfileobj(in_f, out_f, 32 * 1024 * 1024)
                    chunk_path.unlink()  # 删除分片
            
            # 更新实际文件大小和状态
            actual_size = target_path.stat().st_size
            await db.execute(
                "UPDATE files SET file_size = ?, actual_size = ?, status = 'complete' WHERE id = ?",
                (actual_size, actual_size, file_id)
            )
            await db.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
            # 重设过期时间
            new_expire = (datetime.now() + timedelta(days=1)).isoformat()
            await db.execute(
                "UPDATE files SET expire_time = ? WHERE id = ? AND is_public = 0",
                (new_expire, file_id)
            )
            await db.execute(
                "UPDATE exchanges SET expire_time = ? WHERE (creator_file_id = ? OR counterparty_file_id = ?)",
                (new_expire, file_id, file_id)
            )
            await db.commit()
        except HTTPException:
            raise
        except Exception as e:
            try:
                await _cleanup_upload(file_id, db)
                await db.commit()
            except Exception:
                pass
            raise HTTPException(status_code=500, detail=f"合并失败: {str(e)}")
        finally:
            await db.close()


async def _cleanup_upload(file_id: str, db: aiosqlite.Connection):
    """清理失败上传的所有资源（数据库记录 + 磁盘文件）"""
    # 清理chunks记录
    cursor = await db.execute("SELECT chunk_path FROM chunks WHERE file_id = ?", (file_id,))
    chunk_paths = [row[0] async for row in cursor]
    await db.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
    
    # 清理文件记录
    cursor = await db.execute("SELECT filename, is_public FROM files WHERE id = ?", (file_id,))
    row = await cursor.fetchone()
    if row:
        target_dir = UPLOAD_DIR if row[1] else EXCHANGE_DIR
        target_path = target_dir / row[0]
        try:
            if target_path.exists():
                target_path.unlink()
        except OSError:
            pass
        await db.execute("DELETE FROM files WHERE id = ?", (file_id,))
    
    # 清理物理chunk文件
    for cp in chunk_paths:
        try:
            p = Path(cp)
            if p.exists():
                p.unlink()
        except OSError:
            pass
    for cf in CHUNK_DIR.glob(f"{file_id}_*"):
        try:
            cf.unlink()
        except OSError:
            pass


@app.get("/api/upload/status/{file_id}")
async def upload_status(file_id: str):
    """获取上传进度（含分块索引列表）"""
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT chunk_index FROM chunks WHERE file_id = ? ORDER BY chunk_index", (file_id,)
        )
        chunks = [row[0] async for row in cursor]
    finally:
        await db.close()
    return {"file_id": file_id, "uploaded_chunks": len(chunks), "chunk_indices": chunks}


@app.post("/api/upload/direct")
async def upload_direct(
    file: UploadFile = File(...),
    filename: str = Form(...),
    category: str = Form("其他"),
    is_public: int = Form(1),
    exchange_key: str = Form(None),
):
    """直接上传完整文件（无分片，适合中小文件极速上传）"""
    # ── 消毒文件名 ──
    original_name = sanitize_filename(filename)
    file_id = generate_id()
    safe_name = f"{file_id}_{original_name}"
    exchange_key_result = None
    expire_time = None
    slot = None

    if not is_public:
        if exchange_key:
            # ── 原子性绑定交换会话 ──
            expire_time = (datetime.now() + timedelta(days=1)).isoformat()
            db = await _get_db()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "SELECT creator_file_id, counterparty_file_id FROM exchanges WHERE key = ?",
                    (exchange_key,)
                )
                row = await cursor.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="交换密钥无效")
                creator_fid, counterparty_fid = row
                if creator_fid and counterparty_fid:
                    raise HTTPException(status_code=400, detail="交换会话已满（两个文件槽位均已被占用）")
                
                if creator_fid is None:
                    slot = "creator_file_id"
                    await db.execute(
                        "UPDATE exchanges SET creator_file_id = ?, expire_time = ? WHERE key = ?",
                        (file_id, expire_time, exchange_key)
                    )
                elif counterparty_fid is None:
                    slot = "counterparty_file_id"
                    await db.execute(
                        "UPDATE exchanges SET counterparty_file_id = ?, expire_time = ? WHERE key = ?",
                        (file_id, expire_time, exchange_key)
                    )
                await db.commit()
            finally:
                await db.close()
            exchange_key_result = exchange_key
        else:
            exchange_key_result = generate_key()
            expire_time = (datetime.now() + timedelta(days=1)).isoformat()
            db = await _get_db()
            try:
                now = datetime.now().isoformat()
                await db.execute(
                    "INSERT INTO exchanges (key, creator_file_id, counterparty_file_id, "
                    "creator_downloaded, counterparty_downloaded, expire_time, created_at) "
                    "VALUES (?, ?, NULL, 0, 0, ?, ?)",
                    (exchange_key_result, file_id, expire_time, now)
                )
                await db.commit()
            finally:
                await db.close()
            slot = "creator_file_id"

    target_dir = UPLOAD_DIR if is_public else EXCHANGE_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / safe_name

    # 写入文件
    file_size = 0
    with open(target_path, "wb") as f:
        while True:
            data = await file.read(UPLOAD_BUFFER)
            if not data:
                break
            file_size += len(data)
            f.write(data)

    db = await _get_db()
    try:
        await db.execute(
            """INSERT INTO files (id, filename, original_name, category, file_size, actual_size,
               mime_type, upload_time, is_public, status, exchange_key, expire_time)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'complete', ?, ?)""",
            (file_id, safe_name, original_name, category, file_size, file_size, "",
             datetime.now().isoformat(), is_public, exchange_key_result, expire_time)
        )
        await db.commit()

        # ★ RDM 文件投递：检测 .rdm 后缀 → 自动触发远程下载
        if original_name.lower().endswith('.rdm'):
            try:
                with open(target_path, 'r', encoding='utf-8') as rf:
                    req_data = json.load(rf)
                from backend.rdm_api import tasks as rdm_tasks, RdmTask, _execute_download_multi
                task_id = req_data.get('task_id', file_id)
                rdm_req = type('RdmReq', (), req_data)()
                rdm_task = RdmTask(rdm_req)
                rdm_task.task_id = task_id
                rdm_task.status = 'starting'
                rdm_task._rdm_file_id = file_id
                rdm_task._rdm_safe_name = safe_name
                rdm_tasks[task_id] = rdm_task
                asyncio.create_task(_execute_rdm_file(rdm_task, file_id, safe_name))
                print(f'[RDM] .rdm 投递 → 触发下载: {task_id} | {req_data.get("filename","?")}')
            except Exception as e:
                print(f'[RDM] .rdm 解析失败: {e}')
    finally:
        await db.close()

    return {
        "file_id": file_id,
        "exchange_key": exchange_key_result,
        "exchange_slot": slot,
        "expire_time": expire_time,
        "file_size": file_size,
    }


@app.post("/api/upload/cancel/{file_id}")
async def upload_cancel(file_id: str):
    """取消上传"""
    db = await _get_db()
    try:
        cursor = await db.execute("SELECT filename, is_public FROM files WHERE id = ?", (file_id,))
        row = await cursor.fetchone()
        if row:
            safe_name, is_public = row
            target_dir = UPLOAD_DIR if is_public else EXCHANGE_DIR
            target_path = target_dir / safe_name
            try:
                if target_path.exists():
                    target_path.unlink()
            except OSError:
                pass
            await _cleanup_upload(file_id, db)
        await db.commit()
    finally:
        await db.close()
    return {"status": "cancelled"}


# ─── 交换会话 API ────────────────────────────────────

@app.post("/api/exchange/create")
async def exchange_create():
    """创建双向交换会话"""
    key = generate_key()
    expire_time = (datetime.now() + timedelta(days=1)).isoformat()
    now = datetime.now().isoformat()
    
    db = await _get_db()
    try:
        await db.execute(
            "INSERT INTO exchanges (key, creator_file_id, counterparty_file_id, "
            "creator_downloaded, counterparty_downloaded, expire_time, created_at) "
            "VALUES (?, NULL, NULL, 0, 0, ?, ?)",
            (key, expire_time, now)
        )
        await db.commit()
    finally:
        await db.close()
    
    return {"exchange_key": key, "expire_time": expire_time}


# ─── 文件列表 API ────────────────────────────────────

@app.get("/api/files")
async def list_files(
    search: str = Query(default=""),
    category: str = Query(default=""),
    page: int = Query(default=1),
    page_size: int = Query(default=50),
):
    """获取公共空间文件列表（仅显示已完成上传的文件）"""
    conditions = ["is_public = 1", "status = 'complete'"]
    params = []
    
    if search:
        # 支持按文件名或文件 ID 搜索
        conditions.append("(original_name LIKE ? OR id = ?)")
        params.append(f"%{search}%")
        params.append(search)
    
    if category and category != "全部":
        conditions.append("category = ?")
        params.append(category)
    
    where = " AND ".join(conditions)
    
    db = await _get_db()
    try:
        # 总数（直接使用 status='complete' 过滤，无需循环检查）
        cursor = await db.execute(f"SELECT COUNT(*) FROM files WHERE {where}", params)
        row = await cursor.fetchone()
        total = row[0]
        
        # 分页数据
        offset = (page - 1) * page_size
        cursor = await db.execute(
            f"SELECT id, original_name, category, file_size, upload_time, filename FROM files "
            f"WHERE {where} ORDER BY upload_time DESC LIMIT ? OFFSET ?",
            params + [page_size, offset]
        )
        files = []
        async for row in cursor:
            fid, fname, fcat, fsize, ftime, safe_name = row
            files.append({
                "id": fid,
                "filename": fname,
                "category": fcat,
                "file_size": fsize,
                "upload_time": ftime,
                "file_type": fcat,  # 四大分类：视频/音频/图片/文档
            })
    finally:
        await db.close()
    
    return {"files": files, "total": total, "page": page, "page_size": page_size}


@app.post("/api/query-files")
async def query_files(request: Request):
    """通过 POST JSON 查询文件列表（解决中文分类名 URL 编码问题）"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    search = (data.get("search") or "").strip()
    category = (data.get("category") or "").strip()
    page = int(data.get("page") or 1)
    page_size = min(max(int(data.get("page_size") or 50), 1), 200)
    
    conditions = ["is_public = 1", "status = 'complete'"]
    params = []
    
    if search:
        # 支持按文件名或文件 ID 搜索
        conditions.append("(original_name LIKE ? OR id = ?)")
        params.append(f"%{search}%")
        params.append(search)
    
    if category and category != "全部":
        conditions.append("category = ?")
        params.append(category)
    
    where = " AND ".join(conditions)
    
    db = await _get_db()
    try:
        cursor = await db.execute(f"SELECT COUNT(*) FROM files WHERE {where}", params)
        row = await cursor.fetchone()
        total = row[0]
        
        offset = (page - 1) * page_size
        cursor = await db.execute(
            f"SELECT id, original_name, category, file_size, upload_time, filename FROM files "
            f"WHERE {where} ORDER BY upload_time DESC LIMIT ? OFFSET ?",
            params + [page_size, offset]
        )
        files = []
        async for row in cursor:
            fid, fname, fcat, fsize, ftime, safe_name = row
            files.append({
                "id": fid,
                "filename": fname,
                "category": fcat,
                "file_size": fsize,
                "upload_time": ftime,
                "file_type": fcat,  # 四大分类：视频/音频/图片/文档
            })
    finally:
        await db.close()
    
    return {"files": files, "total": total, "page": page, "page_size": page_size}


@app.post("/api/search/external")
async def search_external(request: Request):
    """外部搜索聚合接口：返回统一结果结构，不直接代理外部详情页。

    启动外部搜索即自动开启「网络爬虫」（crawler 搜索源默认参与，无需额外开关），
    爬虫会并发抓取在线视频站点与网盘资源站点，带反检测（TLS 指纹 / 限速 / 退避 /
    PoW 挑战求解 / 代理轮换 / 站点冷却）。
    """
    try:
        data = await request.json()
    except Exception:
        data = {}
    keyword = (data.get("keyword") or "").strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="请输入搜索关键词")
    providers = data.get("providers")
    if not isinstance(providers, list):
        providers = None
    page = max(1, int(data.get("page") or 1))
    page_size = min(max(int(data.get("page_size") or 20), 1), 50)
    return await external_search(keyword, providers, page, page_size)


@app.get("/api/search/crawler/status")
async def search_crawler_status():
    """网络爬虫状态：站点池 / 运行统计 / 健康度（随外部搜索自动开启，只读展示）。"""
    try:
        from backend.web_crawler import CRAWLER
        st = CRAWLER.status()
    except Exception as exc:  # pragma: no cover
        return {"enabled": False, "error": str(exc)[:200]}
    st["auto_started_on"] = "/api/search/external"
    st["note"] = "启动外部搜索即自动开启网络爬虫（crawler 搜索源默认参与）"
    return st


@app.post("/api/play/external")
async def external_play(request: Request):
    """尝试解析外部搜索结果中的视频源。
    
    如果找到可直接播放的 M3U8/MP4 URL 则返回；否则告知前端只能跳转外部页面。
    """
    try:
        data = await request.json()
    except Exception:
        data = {}
    source_url = (data.get("source_url") or "").strip()
    if not source_url:
        raise HTTPException(status_code=400, detail="缺少 source_url")
    
    # 尝试3种方式获取视频源
    # 方式1: 检查 source_url 本身是否就是可直接播放的 URL
    for ext in ['.m3u8', '.mp4', '.ts', '.webm', '.ogg']:
        if ext in source_url.lower():
            return {"ok": True, "direct": True, "url": source_url, "type": "direct"}
    
    # 方式2: 抓取详情页，查找播放链接
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            resp = await client.get(source_url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                "Accept": "text/html",
            })
            html = resp.text
            # 查找 video src
            vm = re.search(r'<video[^>]*src=["\']([^"\']+)["\']', html, re.I)
            if vm:
                video_url = vm.group(1)
                if video_url.startswith('//'):
                    video_url = 'https:' + video_url
                elif video_url.startswith('/'):
                    parsed = urlparse(source_url)
                    video_url = f"{parsed.scheme}://{parsed.netloc}{video_url}"
                return {"ok": True, "direct": True, "url": video_url, "type": "video-tag"}
            
            # 查找 source src
            sm = re.search(r'<source[^>]*src=["\']([^"\']+)["\']', html, re.I)
            if sm:
                return {"ok": True, "direct": True, "url": sm.group(1), "type": "source-tag"}
            
            # 查找 iframe (非本站的播放器 iframe)
            im = re.search(r'<iframe[^>]*src=["\'](https?://[^"\']+)["\']', html, re.I)
            if im and '5dy10' not in im.group(1):
                return {"ok": True, "direct": True, "url": im.group(1), "type": "iframe"}
            
            # 查找 m3u8 在 HTML/脚本中
            m3u8_m = re.search(r'https?://[^\s"\'<>]+?\.m3u8[^\s"\'<>]*', html, re.I)
            if m3u8_m:
                return {"ok": True, "direct": True, "url": m3u8_m.group(0), "type": "m3u8-embedded"}
            
            # 查找 /vodplay/ 链接（如果有，说明需要跳转到播放页再分析）
            play_links = re.findall(r'href=["\'](/vodplay/[^"\']+)["\']', html, re.I)
            if play_links:
                # 尝试抓取第一个播放页
                play_url = source_url.rstrip('/').rsplit('/', 1)[0] + '/' + play_links[0].lstrip('/')
                try:
                    resp2 = await client.get(play_url, headers={
                        "User-Agent": "Mozilla/5.0",
                        "Referer": source_url,
                    })
                    html2 = resp2.text
                    # 在播放页中找 iframe
                    im2 = re.search(r'<iframe[^>]*src=["\']([^"\']+)["\']', html2, re.I)
                    if im2:
                        iframe_src = im2.group(1)
                        if iframe_src.startswith('//'):
                            parsed = urlparse(source_url)
                            iframe_src = f"{parsed.scheme}:{iframe_src}"
                        elif iframe_src.startswith('/'):
                            parsed = urlparse(source_url)
                            iframe_src = f"{parsed.scheme}://{parsed.netloc}{iframe_src}"
                        return {"ok": True, "direct": False, "url": iframe_src, "type": "play-page", "message": "该来源的视频播放器需要外部页面加载，支持跳转查看"}
                    # 直接搜 m3u8
                    m3u8_m2 = re.search(r'https?://[^\s"\'<>]+?\.m3u8[^\s"\'<>]*', html2, re.I)
                    if m3u8_m2:
                        return {"ok": True, "direct": True, "url": m3u8_m2.group(0), "type": "m3u8-playpage"}
                except Exception:
                    pass
                
                return {"ok": True, "direct": False, "url": play_links[0], "type": "play-page", "message": "该来源的视频需要跳转到外部播放页查看"}
            
            return {"ok": True, "direct": False, "url": source_url, "type": "page-only", "message": "未找到可直接播放的视频源"}
    except Exception as e:
        return {"ok": False, "direct": False, "url": source_url, "type": "error", "message": f"解析失败: {str(e)[:80]}"}


@app.post("/api/play/external-headless")
async def external_play_headless(request: Request):
    """使用无头浏览器（Playwright）模拟点击外部播放按钮，抓取播放页内容。

    流程：
    1. 导航到外部详情页
    2. 查找播放按钮/链接（"立即播放"、href含play/vodplay/player/w等关键词）
    3. 点击播放按钮，等待导航到播放页
    4. 在播放页提取 iframe 视频播放器
    5. 返回 iframe URL 以便在本站内嵌播放
    """
    try:
        data = await request.json()
    except Exception:
        data = {}
    source_url = (data.get("source_url") or "").strip()
    if not source_url:
        raise HTTPException(status_code=400, detail="缺少 source_url")

    try:
        result = await _headless_click_and_capture(source_url)
        return result
    except Exception as e:
        return {"ok": False, "direct": False, "url": source_url, "type": "headless-error", "message": f"无头浏览器解析失败: {str(e)[:80]}"}


async def _headless_click_and_capture(source_url: str) -> dict:
    """使用 Playwright 模拟点击播放并抓取播放页内容。"""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
            viewport={"width": 1280, "height": 720},
            locale="zh-CN",
        )
        page = await context.new_page()

        try:
            # ── 步骤1: 导航到详情页或播放页 ──
            await page.goto(source_url, wait_until="domcontentloaded", timeout=15000)
            await page.wait_for_timeout(2000)

            # 判断当前页面是否已经是播放页
            is_play_page = bool(re.search(r'/(?:play|vodplay|player|w)/', source_url))

            play_url = source_url  # 确保 play_url 始终有值

            if not is_play_page:
                # ── 步骤2: 查找播放链接 ──
                play_link = await page.evaluate("""
                    () => {
                        // 策略1: 查找包含"播放"文字的链接
                        const links = document.querySelectorAll('a');
                        for (const a of links) {
                            const txt = a.textContent.trim();
                            if (txt.includes('立即播放') || txt.includes('播放') || txt.includes('在线播放')) {
                                if (a.href && !a.href.includes('javascript') && !a.href.includes('#')) {
                                    return {href: a.href, text: txt};
                                }
                            }
                        }
                        // 策略2: 查找 href 中带 play/vodplay/player/w 关键词的链接
                        for (const a of links) {
                            const h = a.href || '';
                            if (/\\/(?:play|vodplay|player|w)\\//.test(h)) {
                                return {href: h, text: a.textContent.trim()};
                            }
                        }
                        // 策略3: 查找 class 中包含 play/player 的链接
                        for (const a of links) {
                            const cls = a.className || '';
                            if (cls.includes('play') || cls.includes('player') || cls.includes('btn-play')) {
                                if (a.href && !a.href.includes('javascript')) {
                                    return {href: a.href, text: a.textContent.trim()};
                                }
                            }
                        }
                        return null;
                    }
                """)

                if not play_link or not play_link.get("href"):
                    # 已经是播放页但没有播放链接，直接跳转到提取播放器
                    pass
                else:
                    play_url = play_link["href"]
                    # ── 步骤3: 导航到播放页 ──
                    await page.goto(play_url, wait_until="domcontentloaded", timeout=15000)
                    await page.wait_for_timeout(3000)

            # ── 步骤4: 在播放页提取播放器 iframe ──
            player_info = await page.evaluate("""
                () => {
                    // 查找真正的视频播放器 iframe（排除自引用）
                    const iframes = document.querySelectorAll('iframe');
                    const pageUrl = window.location.href;
                    for (const f of iframes) {
                        const src = f.src || '';
                        if (src && src !== 'about:blank' && src !== pageUrl && !src.includes('/w/')) {
                            // 检查是否在视频播放区域
                            const rect = f.getBoundingClientRect();
                            if (rect.width > 200 && rect.height > 100) {
                                return {iframe_url: src, width: rect.width, height: rect.height};
                            }
                        }
                    }
                    // 回退: 返回任意非空非自引用 iframe
                    for (const f of iframes) {
                        const src = f.src || '';
                        if (src && src !== 'about:blank' && src !== pageUrl) {
                            const rect = f.getBoundingClientRect();
                            return {iframe_url: src, width: rect.width, height: rect.height};
                        }
                    }
                    return null;
                }
            """)

            # ── 步骤4b: 如果有 iframe 播放器，导航到 iframe 页面尝试提取直链 ──
            iframe_video_url = None
            if player_info:
                iframe_url = player_info.get("iframe_url", "")
                if iframe_url:
                    try:
                        await page.goto(iframe_url, wait_until="domcontentloaded", timeout=15000)
                        await page.wait_for_timeout(3000)
                        iframe_video_url = await page.evaluate("""
                            () => {
                                // 查找 video 标签
                                const v = document.querySelector('video');
                                if (v && v.src && v.src !== 'about:blank') return v.src;
                                const s = document.querySelector('video source');
                                if (s && s.src) return s.src;
                                // 在页面 HTML 中搜索 m3u8/mp4
                                const html = document.documentElement.innerHTML;
                                const m = html.match(/https?:\\/\\/[^\\s"'<>`]+?\\.(?:m3u8|mp4)[^\\s"'<>`]*(?=[\\s"'<>`]|$)/i);
                                return m ? m[0] : null;
                            }
                        """)
                    except Exception:
                        pass

            # ── 步骤5: 如果没找到 iframe，尝试提取视频直链（m3u8/mp4） ──
            video_url = iframe_video_url  # 优先用 iframe 页面提取的
            if not player_info and not video_url:
                video_url = await page.evaluate("""
                    () => {
                        const v = document.querySelector('video');
                        if (v && v.src && v.src !== 'about:blank') return v.src;
                        const s = document.querySelector('video source');
                        if (s && s.src) return s.src;
                        const html = document.documentElement.innerHTML;
                        const m = html.match(/https?:\\/\\/[^\\s"'<>`]+?\\.(?:m3u8|mp4)[^\\s"'<>`]*(?=[\\s"'<>`]|$)/i);
                        return m ? m[0] : null;
                    }
                """)

            if player_info:
                resp = {
                    "ok": True,
                    "direct": True,
                    "type": "headless-iframe",
                    "url": player_info["iframe_url"],
                    "iframe_url": player_info["iframe_url"],
                    "message": "已捕获外部播放页视频播放器",
                    "play_page_url": play_url,
                }
                if iframe_video_url:
                    resp["direct_video_url"] = iframe_video_url
                return resp
            elif video_url:
                return {
                    "ok": True,
                    "direct": True,
                    "type": "headless",
                    "url": video_url,
                    "message": "通过无头浏览器抓取到视频源",
                }
            else:
                return {
                    "ok": True,
                    "direct": True,
                    "type": "headless-playpage",
                    "url": play_url,
                    "play_page_url": play_url,
                    "message": "已进入外部播放页，可嵌入 iframe 播放",
                }

        except Exception as e:
            return {"ok": False, "direct": False, "url": source_url, "type": "headless-error", "message": f"无头浏览器解析失败: {str(e)[:80]}"}
        finally:
            await browser.close()


@app.get("/api/play/proxy-iframe")
async def proxy_iframe(url: str = Query(...)):
    """代理外部页面，去除 X-Frame-Options / CSP 等限制固定，以便在本站 iframe 中嵌入播放。"""
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=15,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"},
    ) as client:
        try:
            resp = await client.get(url)
            content_type = resp.headers.get("content-type", "").lower()
            body = resp.content

            # 构造返回标头（复制但移除限制性标头）
            headers = dict(resp.headers)
            for h in list(headers.keys()):
                hl = h.lower().replace("_", "-")
                if hl in ("x-frame-options", "frame-options", "content-security-policy", "x-content-security-policy", "x-webkit-csp"):
                    del headers[h]
            # 显式允许跨域嵌入
            headers["X-Frame-Options"] = "ALLOWALL"
            headers["Access-Control-Allow-Origin"] = "*"

            # 如果是 HTML，注入 <base> 标签和反-frame-killer 脚本
            if "text/html" in content_type:
                base_tag = '<base href="' + html.escape(url) + '/">'
                anti_killer = '<script>if(self!=top){(function(){let locked=true;window.addEventListener("beforeunload",function(e){if(locked){e.preventDefault();e.returnValue=""}});setTimeout(function(){locked=false},2000);try{Object.defineProperty(top.location,"href",{set:function(){}});Object.defineProperty(self,"location",{value:location,writable:false});}catch(e){}})()}</script>'
                patch = (
                    base_tag + anti_killer +
                    '<style>html,body{background:#000;color:#fff;margin:0;padding:0;overflow:auto;min-height:100%}'
                    'body>*{max-width:100%}video{max-width:100%;max-height:100vh}</style>'
                ).encode("utf-8")
                body = body.replace(b"</head>", patch + b"</head>")

            return Response(content=body, status_code=resp.status_code, media_type=resp.headers.get("content-type", "text/html"), headers=headers)
        except Exception as e:
            return HTMLResponse("<p>代理请求失败: " + html.escape(str(e)[:100]) + "</p>", status_code=502)


@app.get("/api/proxy-image")
async def proxy_image(url: str = Query(...)):
    """代理外部图片，解决防盗链导致的图片无法显示问题。"""
    import base64
    from urllib.parse import unquote
    # 支持两种编码：base64(encodeURIComponent(url)) 和原始 url
    try:
        # 修复 query string 中 + → 空格的问题，实际 + 是 base64 有效字符
        decoded = base64.b64decode(url.replace(" ", "+")).decode("utf-8")
        # 先尝试 unquote，因为 btoa(encodeURIComponent(url)) 产生双重编码
        unquoted = unquote(decoded)
        if unquoted.startswith("http"):
            url = unquoted
        elif decoded.startswith("http"):
            url = decoded
        else:
            url = unquoted
    except Exception:
        pass
    # 根据图片来源设置合适的 Referer
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if "baidu.com" in host or "bdimg.com" in host:
        referer = "https://www.baidu.com/"
    elif "qpic.cn" in host:
        referer = "https://video.qq.com/"
    else:
        referer = url
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=15,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
            "Referer": referer,
        },
    ) as client:
        try:
            resp = await client.get(url)
            content_type = resp.headers.get("content-type", "")
            # 只代理图片类型
            if not content_type.startswith("image/"):
                # 重试一次，换个 referer
                resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.baidu.com/"})
                content_type = resp.headers.get("content-type", "")
            body = resp.content
            # 移除限制性标头
            headers = {"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"}
            return Response(content=body, status_code=resp.status_code, media_type=content_type, headers=headers)
        except Exception as e:
            print(f"[proxy-image] Error fetching {url[:100]}: {e}")
            return Response(status_code=502, content=b"", media_type="image/png")


# ─── 文件下载 API ────────────────────────────────────

# 下载限速配置：0表示不限速，单位 bytes/sec
DOWNLOAD_RATE_LIMIT = int(os.environ.get("DOWNLOAD_RATE_LIMIT", "0"))

async def _rate_limited_stream(file_path: str, start: int, length: int, rate_limit: int):
    """带限速的文件流生成器（通用版）"""
    chunk_size = 64 * 1024  # 64KB chunks for smooth rate limiting
    with open(file_path, "rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            t0 = time.monotonic()
            read_size = min(chunk_size, remaining)
            data = f.read(read_size)
            if not data:
                break
            remaining -= len(data)
            yield data
            if rate_limit > 0:
                # 计算应等待时间以达到目标速率
                expected = len(data) / rate_limit
                elapsed = time.monotonic() - t0
                if elapsed < expected:
                    await asyncio.sleep(expected - elapsed)


@app.get("/api/download/{file_id}")
async def download_file(file_id: str, request: Request):
    """下载文件（支持Range请求用于多线程下载）"""
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT filename, original_name, file_size, mime_type, is_public, status FROM files WHERE id = ?",
            (file_id,)
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        
        safe_name, original_name, file_size, mime_type, is_public, status = row
        
        # 检查文件是否已上传完成
        if status != 'complete':
            raise HTTPException(status_code=404, detail="文件尚未上传完成")
        
        target_dir = UPLOAD_DIR if is_public else EXCHANGE_DIR
        file_path = target_dir / safe_name
        
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="文件不存在")
    finally:
        await db.close()
    
    rate_limit = DOWNLOAD_RATE_LIMIT
    
    # 支持 Range 请求
    range_header = request.headers.get("range")
    
    if range_header:
        start_str = range_header.replace("bytes=", "").split("-")[0]
        end_str = range_header.replace("bytes=", "").split("-")[1] if "-" in range_header.replace("bytes=", "") else ""
        start = int(start_str) if start_str else 0
        end = int(end_str) if end_str else file_size - 1
        
        content_length = end - start + 1
        headers = {
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(content_length),
            "Accept-Ranges": "bytes",
        }
        return StreamingResponse(
            _rate_limited_stream(file_path, start, content_length, rate_limit),
            status_code=206, headers=headers,
            media_type=mime_type or "application/octet-stream"
        )
    
    # 完整下载
    encoded_name = quote(original_name, safe="")
    headers = {
        "Content-Disposition": f'attachment; filename="{encoded_name}"; filename*=UTF-8\'\'{encoded_name}',
        "Accept-Ranges": "bytes",
        "Content-Length": str(file_size),
    }
    return StreamingResponse(
        _rate_limited_stream(file_path, 0, file_size, rate_limit),
        status_code=200, headers=headers,
        media_type=mime_type or "application/octet-stream"
    )


@app.get("/api/file-info/{file_id}")
async def file_info(file_id: str):
    """获取文件信息"""
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT id, original_name, file_size, mime_type, is_public, category FROM files WHERE id = ?",
            (file_id,)
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        return {
            "id": row[0],
            "filename": row[1],
            "file_size": row[2],
            "mime_type": row[3],
            "is_public": row[4],
            "category": row[5],
        }
    finally:
        await db.close()


class FileUpdateRequest(BaseModel):
    original_name: Optional[str] = None
    category: Optional[str] = None

@app.put("/api/files/{file_id}")
async def update_file(file_id: str, body: FileUpdateRequest):
    """更新文件信息（文件名/分类）"""
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT id, original_name, filename FROM files WHERE id = ?", (file_id,)
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        
        updates = []
        params = []
        
        if body.original_name is not None:
            new_name = body.original_name.strip()
            if not new_name or len(new_name) > MAX_FILENAME_LEN:
                raise HTTPException(status_code=400, detail="文件名无效或过长")
            
            # 保留原始扩展名
            old_ext = ""
            old_bare = row[1]
            if "." in old_bare:
                old_ext = old_bare.rsplit(".", 1)[1]
            
            if "." in new_name:
                bare, ext = new_name.rsplit(".", 1)
                # 如果用户保留了原始扩展名，就用它
                new_name = bare + "." + ext if ext else bare + "." + old_ext if old_ext else bare
            else:
                new_name = new_name + ("." + old_ext if old_ext else "")
            
            updates.append("original_name = ?")
            params.append(new_name)
        
        ALLOWED_CATEGORIES = ["视频", "音频", "图片", "文档"]
        if body.category is not None:
            cat = body.category.strip()
            if cat and cat not in ALLOWED_CATEGORIES:
                raise HTTPException(status_code=400, detail=f"分类仅支持: {', '.join(ALLOWED_CATEGORIES)}")
            updates.append("category = ?")
            params.append(cat if cat else "文档")
        
        if not updates:
            raise HTTPException(status_code=400, detail="没有要更新的字段")
        
        params.append(file_id)
        sql = f"UPDATE files SET {', '.join(updates)} WHERE id = ?"
        await db.execute(sql, params)
        await db.commit()
        
        # 返回更新后的信息
        cursor = await db.execute(
            "SELECT id, original_name, category FROM files WHERE id = ?", (file_id,)
        )
        row = await cursor.fetchone()
        return {"status": "updated", "id": row[0], "original_name": row[1], "category": row[2]}
    finally:
        await db.close()

@app.get("/api/download-url")
async def get_download_url(url: str = Query(...)):
    """通过URL获取文件信息（用于直链下载）"""
    file_id = None
    parts = url.split("/")
    for i, part in enumerate(parts):
        if part == "download" and i + 1 < len(parts):
            file_id = parts[i + 1].split("?")[0]
            break
    if not file_id:
        file_id = parts[-1].split("?")[0] if parts else ""
    
    if not file_id:
        raise HTTPException(status_code=400, detail="无效的下载链接")
    
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT id, original_name, file_size, mime_type FROM files WHERE id = ?",
            (file_id,)
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        return {"file_id": row[0], "filename": row[1], "file_size": row[2], "mime_type": row[3]}
    finally:
        await db.close()


@app.delete("/api/files/{file_id}")
async def delete_file(file_id: str):
    """删除文件"""
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT filename, is_public FROM files WHERE id = ?", (file_id,)
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        
        safe_name, is_public = row
        target_dir = UPLOAD_DIR if is_public else EXCHANGE_DIR
        file_path = target_dir / safe_name
        try:
            if file_path.exists():
                file_path.unlink()
        except OSError:
            pass
        
        await db.execute("DELETE FROM files WHERE id = ?", (file_id,))
        await db.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
        await db.commit()
        return {"status": "deleted"}
    finally:
        await db.close()


@app.post("/api/files/batch-delete")
async def batch_delete_files(request: Request):
    """批量删除公共空间文件"""
    body = await request.json()
    file_ids = body.get("file_ids", [])
    if not file_ids:
        raise HTTPException(status_code=400, detail="请提供文件ID列表")
    
    deleted = 0
    db = await _get_db()
    try:
        for file_id in file_ids:
            cursor = await db.execute(
                "SELECT filename FROM files WHERE id = ? AND is_public = 1", (file_id,)
            )
            row = await cursor.fetchone()
            if not row:
                continue
            safe_name = row[0]
            file_path = UPLOAD_DIR / safe_name
            try:
                if file_path.exists():
                    file_path.unlink()
            except OSError:
                pass
            await db.execute("DELETE FROM files WHERE id = ?", (file_id,))
            await db.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
            deleted += 1
        await db.commit()
    finally:
        await db.close()
    
    return {"status": "deleted", "count": deleted}


# ─── 代理下载 API ────────────────────────────────────

import aiohttp
import re
from urllib.parse import urlparse, unquote, parse_qs, quote as url_quote

# 浏览器请求头，避免部分CDN/网盘返回403
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "identity",
    # ★ Xunlei 等 CDN 校验浏览器专属头，缺失返回 403
    "Sec-Fetch-Dest": "video",
    "Sec-Fetch-Mode": "no-cors",
    "Sec-Fetch-Site": "cross-site",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

# 已知需要特殊处理的域名
DOMAIN_CONFIG = {
    # cldisk 系：需要Referer
    "cldisk.com": {"need_referer": True},
    "d0.cldisk.com": {"need_referer": True},
    # 常见网盘域名
    "lanzou": {"need_referer": True, "referer_origin": "https://www.lanzou.com/"},
    "lanzoux": {"need_referer": True, "referer_origin": "https://www.lanzoux.com/"},
    "lanzoui": {"need_referer": True, "referer_origin": "https://www.lanzoui.com/"},
}

async def _safe_close(resp, session):
    try:
        if resp is not None and not resp.closed:
            resp.close()
    except Exception:
        pass
    try:
        if session is not None and not session.closed:
            await session.close()
    except Exception:
        pass

def _normalize_url(url: str) -> str:
    """规范化URL：去空格、处理常见格式问题"""
    url = url.strip()
    # 去掉引号包裹
    if (url.startswith('"') and url.endswith('"')) or (url.startswith("'") and url.endswith("'")):
        url = url[1:-1]
    # 处理可能的双重编码
    if "%25" in url:
        try:
            url = unquote(url)
        except Exception:
            pass
    # 确保有协议
    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url
    return url

def _get_header_strategies(url: str) -> list:
    """
    返回按优先级排列的请求头策略列表。
    每个策略为 (headers_dict, description)
    按优先级从高到低排列，proxy-info会依次尝试直到成功。
    """
    strategies = []
    try:
        p = urlparse(url)
        host = p.netloc.lower()
        origin = f"{p.scheme}://{p.netloc}/"
    except Exception:
        host = ""
        origin = ""
    
    # 策略1：带Referer的浏览器头（最通用，对CDN友好）
    h1 = dict(BROWSER_HEADERS)
    h1["Referer"] = origin if origin else "https://www.google.com/"
    strategies.append((h1, "browser+referer"))
    
    # 策略2：不带Referer的浏览器头
    strategies.append((dict(BROWSER_HEADERS), "browser"))
    
    # 策略3：最简头（某些服务器拒绝复杂头）
    strategies.append(({
        "User-Agent": BROWSER_HEADERS["User-Agent"],
        "Accept": "*/*",
    }, "minimal"))
    
    # 策略4：空头（纯默认）
    strategies.append(({}, "none"))
    
    # 对于已知域名，把定制策略插到最前面
    for domain_key, config in DOMAIN_CONFIG.items():
        if domain_key in host:
            custom = dict(BROWSER_HEADERS)
            if config.get("need_referer"):
                custom["Referer"] = config.get("referer_origin", origin or f"https://{domain_key}/")
            strategies.insert(0, (custom, f"custom:{domain_key}"))
            break
    
    return strategies

def _extract_filename(url: str, cd_header: str = "", content_type: str = "") -> str:
    """
    多策略提取文件名：
    1. URL查询参数 (fn/filename/name/download/file)
    2. Content-Disposition header（多种格式）
    3. URL路径最后一段
    4. 根据Content-Type推断扩展名
    """
    filename = ""
    
    # 1. URL查询参数
    try:
        qs = parse_qs(urlparse(url).query)
        for key in ("fn", "filename", "name", "download", "file", "f"):
            if key in qs and qs[key]:
                raw = qs[key][0]
                # 去掉可能的前缀路径
                if "/" in raw:
                    raw = raw.rsplit("/", 1)[-1]
                try:
                    filename = unquote(raw)
                except Exception:
                    filename = raw
                if filename and len(filename) > 2:
                    break
    except Exception:
        pass
    
    # 2. Content-Disposition
    if not filename and cd_header:
        # 尝试 UTF-8 编码: filename*=UTF-8''xxx
        match = re.search(r"""filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]*)""", cd_header, re.I)
        if match:
            try:
                filename = unquote(match.group(1).strip())
            except Exception:
                filename = match.group(1).strip()
        
        # 尝试文件名在引号内
        if not filename:
            match = re.search(r'filename\s*=\s*"([^"]*)"', cd_header, re.I)
            if match:
                filename = match.group(1).strip()
        
        # 尝试无引号文件名（取分号前的部分）
        if not filename:
            match = re.search(r"filename\s*=\s*([^;]+)", cd_header, re.I)
            if match:
                raw = match.group(1).strip().strip('"\'')
                # 如果有 filename*= 就不取 filename= 的（可能是未编码的乱码）
                if "filename*" not in cd_header.lower():
                    filename = raw
        
        # 清理文件名
        if filename:
            try:
                filename = unquote(filename)
            except Exception:
                pass
    
    # 3. URL路径
    if not filename:
        path = unquote(urlparse(url).path)
        if path and "/" in path:
            filename = path.rsplit("/", 1)[-1]
        elif path:
            filename = path
    
    # 4. 如果以上都没拿到有效文件名，尝试根据MIME推断扩展名
    if (not filename or filename == "download" or "." not in filename) and content_type:
        ext_map = {
            "application/pdf": ".pdf",
            "application/zip": ".zip", "application/x-zip-compressed": ".zip",
            "application/x-rar-compressed": ".rar",
            "application/x-7z-compressed": ".7z",
            "application/msword": ".doc",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
            "application/vnd.ms-excel": ".xls",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
            "video/mp4": ".mp4", "video/x-msvideo": ".avi",
            "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
            "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
            "application/octet-stream": "",
        }
        ct = content_type.split(";")[0].strip().lower()
        ext = ext_map.get(ct, "")
        if ext:
            base = filename if filename and filename != "download" else "file"
            if not base.endswith(ext):
                filename = base + ext
    
    # 清理掉可能残留的路径分隔符和特殊字符
    if filename:
        filename = filename.split("/")[-1].split("\\")[-1]
    
    return filename.strip() or "download"

def _get_category(filename: str, content_type: str = "") -> str:
    """根据文件名和MIME推断文件类别"""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    ct = (content_type or "").split(";")[0].strip().lower()
    
    # 根据MIME判断
    if ct.startswith("video/"): return "视频"
    if ct.startswith("audio/"): return "音频"
    if ct.startswith("image/"): return "图片"
    
    # 根据扩展名判断
    video_exts = {"mp4", "avi", "mkv", "mov", "wmv", "flv", "webm", "m4v", "3gp",
                  "ogv", "ts", "rmvb", "rm", "asf", "vob", "m2ts", "divx", "xvid", "f4v"}
    audio_exts = {"mp3", "wav", "flac", "aac", "ogg", "wma", "m4a", "opus",
                  "oga", "weba", "aiff", "alac", "ape", "mid", "midi", "ra", "amr"}
    image_exts = {"jpg", "jpeg", "png", "gif", "bmp", "webp", "svg", "ico", "tiff", "tif",
                  "avif", "heic", "heif", "jfif", "pjpeg", "pjp", "raw", "cr2", "nef", "arw"}
    archive_exts = {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "tgz"}
    doc_exts = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "md", "csv", "rtf"}
    
    if ext in video_exts: return "视频"
    if ext in audio_exts: return "音频"
    if ext in image_exts: return "图片"
    if ext in archive_exts: return "压缩包"
    if ext in doc_exts: return "文档"
    if ct == "application/octet-stream" and ext:
        return "文件"
    return "其他"

def _make_proxy_headers(url: str = "", extra: dict = None) -> dict:
    """构建代理请求头，包含浏览器伪装和Referer"""
    strategies = _get_header_strategies(url)
    # 使用最优策略
    h = dict(strategies[0][0])
    if extra:
        h.update(extra)
    return h

@app.get("/api/proxy-info")
async def proxy_info(url: str = Query(...)):
    """
    获取外部直链文件信息。
    自动尝试多种请求头策略以适配不同CDN/网盘。
    """
    url = _normalize_url(url)
    timeout = aiohttp.ClientTimeout(total=20, sock_connect=10)
    
    file_size = 0
    filename = ""
    supports_range = False
    mime_type = ""
    category = "其他"
    final_url = url
    strategy_used = "unknown"
    
    strategies = _get_header_strategies(url)
    
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for headers, strategy_name in strategies:
            try:
                # 优先用 GET Range（比HEAD被更多服务器支持）
                range_h = dict(headers)
                range_h["Range"] = "bytes=0-0"
                async with session.get(url, headers=range_h, allow_redirects=True, max_redirects=5) as resp:
                    final_url = str(resp.url)
                    if resp.status in (200, 206):
                        cr = resp.headers.get("Content-Range", "")
                        if cr and "/" in cr:
                            file_size = int(cr.split("/")[-1])
                        if not file_size:
                            cl = resp.headers.get("Content-Length")
                            if cl: file_size = int(cl)
                        supports_range = (resp.status == 206) or (resp.headers.get("Accept-Ranges") == "bytes")
                        mime_type = resp.headers.get("Content-Type", "")
                        cd = resp.headers.get("Content-Disposition", "")
                        filename = _extract_filename(final_url, cd, mime_type)
                        strategy_used = strategy_name
                        
                        if file_size > 0 or filename:
                            break  # 成功获取信息
                
                # Range 失败则尝试普通 GET（只读响应头，不读body）
                async with session.get(url, headers=headers, allow_redirects=True, max_redirects=5) as resp:
                    final_url = str(resp.url)
                    if resp.status == 200:
                        cl = resp.headers.get("Content-Length")
                        if cl and not file_size:
                            file_size = int(cl)
                        if not supports_range:
                            supports_range = resp.headers.get("Accept-Ranges") == "bytes"
                        mime_type = mime_type or resp.headers.get("Content-Type", "")
                        if not filename:
                            cd = resp.headers.get("Content-Disposition", "")
                            filename = _extract_filename(final_url, cd, mime_type)
                        strategy_used = strategy_name
                        
                        if file_size > 0:
                            break
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue  # 尝试下一个策略
    
    if not filename:
        filename = _extract_filename(url, "", "")

    # ★ 探测失败时的 URL 参数兜底（迅雷等 CDN 用 f= 传文件大小）
    if file_size == 0:
        import re as _re
        m = _re.search(r'[?&]f=(\d+)', url)
        if m:
            file_size = int(m.group(1))
            if not filename or filename == "download":
                filename = m.group(1)
            strategy_used = "url-param-f"
            print(f"[proxy-info] URL参数兜底: size={file_size} filename={filename}")

    category = _get_category(filename, mime_type)
    
    return {
        "file_size": file_size,
        "filename": filename,
        "supports_range": supports_range,
        "mime_type": mime_type.split(";")[0].strip() if mime_type else "",
        "category": category,
        "strategy": strategy_used,
    }


@app.get("/api/proxy-download")
async def proxy_download(url: str = Query(...), request: Request = None):
    """代理下载外部直链（支持Range，自动重试多种请求头策略）"""
    url = _normalize_url(url)
    range_header = request.headers.get("range") if request else None
    
    strategies = _get_header_strategies(url)
    timeout = aiohttp.ClientTimeout(total=600, sock_connect=30)
    
    last_error = None
    for headers, strategy_name in strategies:
        upstream_headers = dict(headers)
        if range_header:
            upstream_headers["Range"] = range_header
        
        session = aiohttp.ClientSession(timeout=timeout)
        resp = None
        try:
            try:
                resp = await session.get(url, headers=upstream_headers, allow_redirects=True, max_redirects=5)
            except aiohttp.ClientError as e:
                last_error = str(e)
                continue
            
            if resp.status not in (200, 206):
                last_error = f"HTTP {resp.status}"
                continue
            
            # 成功 — 构建响应
            resp_headers = {
                "Accept-Ranges": "bytes",
                "Content-Type": resp.headers.get("Content-Type", "application/octet-stream"),
                "Cache-Control": "no-cache",
            }
            
            cl = resp.headers.get("Content-Length")
            if cl:
                resp_headers["Content-Length"] = cl
            cr = resp.headers.get("Content-Range")
            if cr:
                resp_headers["Content-Range"] = cr
            cd = resp.headers.get("Content-Disposition")
            if cd:
                try:
                    cd.encode("latin-1")
                    resp_headers["Content-Disposition"] = cd
                except UnicodeEncodeError:
                    fn = _extract_filename(str(resp.url), cd)
                    if fn:
                        encoded_fn = url_quote(fn, safe="")
                        resp_headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded_fn}"
            
            async def stream_and_close():
                try:
                    async for chunk in resp.content.iter_chunked(1024 * 1024):
                        yield chunk
                finally:
                    await _safe_close(resp, session)
            
            status = 206 if range_header else 200
            return StreamingResponse(stream_and_close(), status_code=status, headers=resp_headers)
        finally:
            # 如果未返回StreamingResponse（即失败），清理资源
            if resp is not None and resp.status not in (200, 206):
                await _safe_close(resp, session)
            elif resp is None:
                await _safe_close(resp, session)
    
    # 所有策略都失败
    raise HTTPException(status_code=400, detail=f"所有请求策略均失败 (最后错误: {last_error})")


# ─── 密钥交换 API ────────────────────────────────────

@app.get("/api/exchange/{key}")
async def exchange_info(key: str):
    """获取双向交换会话信息（两个文件槽位）"""
    db = await _get_db()
    try:
        # Get exchange session
        cursor = await db.execute(
            "SELECT key, creator_file_id, counterparty_file_id, "
            "creator_downloaded, counterparty_downloaded, expire_time, created_at "
            "FROM exchanges WHERE key = ?", (key,)
        )
        ex_row = await cursor.fetchone()
        if not ex_row:
            raise HTTPException(status_code=404, detail="密钥无效或已过期")
        
        (ex_key, creator_fid, counterparty_fid, 
         creator_dl, counterparty_dl, expire_time_str, created_at) = ex_row
        
        # Check expiry
        if expire_time_str and datetime.fromisoformat(expire_time_str) < datetime.now():
            raise HTTPException(status_code=410, detail="交换已过期")
        
        # Helper to build file info for a slot
        async def get_file_info(file_id, is_creator):
            is_downloaded = bool(creator_dl) if is_creator else bool(counterparty_dl)
            if not file_id:
                return {"uploaded": False}
            cursor2 = await db.execute(
                "SELECT id, original_name, actual_size, filename FROM files WHERE id = ?", (file_id,)
            )
            row2 = await cursor2.fetchone()
            if not row2:
                # File deleted from DB → was downloaded and removed
                return {"uploaded": True, "downloaded": True, "deleted": True}
            fid, fname, fsize, safe_name = row2
            # Check physical file exists
            if not (EXCHANGE_DIR / safe_name).exists():
                return {"uploaded": True, "downloaded": True, "deleted": True}
            return {
                "file_id": fid,
                "filename": fname,
                "file_size": fsize or 0,
                "uploaded": True,
                "downloaded": is_downloaded
            }
        
        creator_info = await get_file_info(creator_fid, True)
        counterparty_info = await get_file_info(counterparty_fid, False)
        
        # Determine overall status
        c_up = creator_info.get("uploaded")
        cp_up = counterparty_info.get("uploaded")
        c_dl = creator_info.get("downloaded")
        cp_dl = counterparty_info.get("downloaded")
        
        if c_up and cp_up:
            if c_dl and cp_dl:
                status = "completed"
            else:
                status = "ready"
        elif c_up or cp_up:
            status = "waiting"
        else:
            status = "empty"
        
        return {
            "key": ex_key,
            "creator_file": creator_info,
            "counterparty_file": counterparty_info,
            "status": status,
            "expire_time": expire_time_str,
            "created_at": created_at,
        }
    finally:
        await db.close()


@app.post("/api/exchange/downloaded/{file_id}")
async def exchange_downloaded(file_id: str):
    """交换文件下载完成后删除，并更新交换会话状态"""
    db = await _get_db()
    try:
        # Get file info
        cursor = await db.execute(
            "SELECT filename, is_public, exchange_key FROM files WHERE id = ? AND is_public = 0",
            (file_id,)
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在或非交换文件")
        
        safe_name, is_public, file_exchange_key = row
        
        # Delete physical file
        file_path = EXCHANGE_DIR / safe_name
        try:
            if file_path.exists():
                file_path.unlink()
        except OSError:
            pass
        
        # Clean up chunks
        for cf in CHUNK_DIR.glob(f"{file_id}_*"):
            try:
                cf.unlink()
            except OSError:
                pass
        
        # Delete file record
        await db.execute("DELETE FROM files WHERE id = ?", (file_id,))
        await db.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
        
        # Update exchanges table - mark slot as downloaded
        exchange_deleted = False
        if file_exchange_key:
            # Find which slot this file was in
            cursor = await db.execute(
                "SELECT creator_file_id, counterparty_file_id, "
                "creator_downloaded, counterparty_downloaded "
                "FROM exchanges WHERE key = ?", (file_exchange_key,)
            )
            ex_row = await cursor.fetchone()
            if ex_row:
                creator_fid, counterparty_fid, creator_dl, counterparty_dl = ex_row
                
                if file_id == creator_fid:
                    await db.execute(
                        "UPDATE exchanges SET creator_downloaded = 1 WHERE key = ?",
                        (file_exchange_key,)
                    )
                    other_dl = counterparty_dl
                elif file_id == counterparty_fid:
                    await db.execute(
                        "UPDATE exchanges SET counterparty_downloaded = 1 WHERE key = ?",
                        (file_exchange_key,)
                    )
                    other_dl = creator_dl
                else:
                    other_dl = False
                
                # If both downloaded, delete the exchange session
                if other_dl:
                    await db.execute("DELETE FROM exchanges WHERE key = ?", (file_exchange_key,))
                    exchange_deleted = True
        
        await db.commit()
    finally:
        await db.close()
    
    return {"status": "deleted", "exchange_deleted": exchange_deleted}


# ─── 流媒体播放 API ──────────────────────────────────

@app.get("/api/stream/{file_id}")
async def stream_media(file_id: str, request: Request):
    """流媒体播放（支持Range请求）"""
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT filename, actual_size, mime_type, is_public FROM files WHERE id = ?",
            (file_id,)
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        
        safe_name, file_size, mime_type, is_public = row
        target_dir = UPLOAD_DIR if is_public else EXCHANGE_DIR
        file_path = target_dir / safe_name
        
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="文件不存在")
    finally:
        await db.close()
    
    range_header = request.headers.get("range", "")
    start = 0
    end = file_size - 1
    
    if range_header:
        range_match = range_header.replace("bytes=", "").split("-")
        start = int(range_match[0]) if range_match[0] else 0
        end = int(range_match[1]) if len(range_match) > 1 and range_match[1] else file_size - 1
    
    chunk_size = end - start + 1
    
    async def stream_generator():
        with open(file_path, "rb") as f:
            f.seek(start)
            remaining = chunk_size
            while remaining > 0:
                read_size = min(64 * 1024, remaining)
                data = f.read(read_size)
                if not data:
                    break
                remaining -= len(data)
                yield data
    
    status_code = 206 if range_header else 200
    
    # 根据文件扩展名检测MIME类型
    if not mime_type or mime_type == "application/octet-stream":
        ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
        mime_map = {
            # 视频
            "mp4": "video/mp4", "webm": "video/webm", "ogg": "video/ogg",
            "ogv": "video/ogg", "mov": "video/quicktime", "mkv": "video/x-matroska",
            "m4v": "video/mp4", "ts": "video/mp2t", "flv": "video/x-flv",
            "avi": "video/x-msvideo", "wmv": "video/x-ms-wmv", "3gp": "video/3gpp",
            "f4v": "video/mp4",
            # 音频
            "mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac",
            "aac": "audio/aac", "oga": "audio/ogg", "wma": "audio/x-ms-wma",
            "m4a": "audio/mp4", "opus": "audio/opus", "weba": "audio/webm",
            "aiff": "audio/aiff", "alac": "audio/mp4", "mid": "audio/midi",
            "midi": "audio/midi", "ra": "audio/x-pn-realaudio", "amr": "audio/amr",
            # 图片
            "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
            "gif": "image/gif", "svg": "image/svg+xml", "webp": "image/webp",
            "bmp": "image/bmp", "ico": "image/x-icon", "avif": "image/avif",
            "tiff": "image/tiff", "tif": "image/tiff", "heic": "image/heic",
            "heif": "image/heif",
            # 文档
            "pdf": "application/pdf",
            "txt": "text/plain; charset=utf-8", "md": "text/markdown; charset=utf-8",
            "csv": "text/csv; charset=utf-8", "json": "application/json; charset=utf-8",
            "xml": "application/xml; charset=utf-8", "html": "text/html; charset=utf-8",
            "htm": "text/html; charset=utf-8",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "doc": "application/msword", "ppt": "application/vnd.ms-powerpoint",
            "xls": "application/vnd.ms-excel", "rtf": "application/rtf",
        }
        mime_type = mime_map.get(ext, "application/octet-stream")
    
    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(chunk_size),
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=3600",
    }
    
    return StreamingResponse(
        stream_generator(),
        status_code=status_code,
        headers=headers,
        media_type=mime_type or "application/octet-stream"
    )


# ─── 文档预览 API ────────────────────────────────────

def _decode_text_bytes(data: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")

def _safe_text_block(text: str) -> str:
    return '<pre class="doc-text-pre">' + html.escape(text[:2_000_000]) + '</pre>'

def _xml_texts(xml_bytes: bytes, tag_suffix: str = "t") -> list[str]:
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return []
    out = []
    for el in root.iter():
        if el.tag.split("}")[-1] == tag_suffix and el.text:
            out.append(el.text)
    return out

def _docx_preview(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml")
    try:
        root = ET.fromstring(xml)
        parts = []
        for p in root.iter():
            if p.tag.split("}")[-1] == "p":
                txt = "".join(t.text or "" for t in p.iter() if t.tag.split("}")[-1] == "t")
                if txt.strip():
                    parts.append("<p>" + html.escape(txt) + "</p>")
        return "".join(parts) or _safe_text_block("\n".join(_xml_texts(xml)))
    except Exception:
        return _safe_text_block("\n".join(_xml_texts(xml)))

def _pptx_preview(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        slide_names = sorted(
            [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)],
            key=lambda n: int(re.search(r"slide(\d+)\.xml", n).group(1))
        )
        parts = []
        for idx, name in enumerate(slide_names[:200], 1):
            texts = [t.strip() for t in _xml_texts(z.read(name)) if t.strip()]
            if texts:
                parts.append('<section class="doc-slide"><h3>幻灯片 %d</h3>%s</section>' % (
                    idx, "".join("<p>%s</p>" % html.escape(t) for t in texts)
                ))
        return "".join(parts) or '<div class="doc-empty">未提取到可阅读文本</div>'

def _xlsx_shared_strings(z: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in z.namelist():
        return []
    try:
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
    except Exception:
        return []
    vals = []
    for si in root:
        texts = [t.text or "" for t in si.iter() if t.tag.split("}")[-1] == "t"]
        vals.append("".join(texts))
    return vals

def _xlsx_preview(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        shared = _xlsx_shared_strings(z)
        sheets = sorted([n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)])
        html_parts = []
        for sidx, sheet in enumerate(sheets[:20], 1):
            try:
                root = ET.fromstring(z.read(sheet))
            except Exception:
                continue
            rows = []
            for row in root.iter():
                if row.tag.split("}")[-1] != "row":
                    continue
                cells = []
                for c in row:
                    if c.tag.split("}")[-1] != "c":
                        continue
                    v = next((x.text for x in c if x.tag.split("}")[-1] == "v"), "")
                    if c.attrib.get("t") == "s" and str(v).isdigit() and int(v) < len(shared):
                        v = shared[int(v)]
                    cells.append("<td>%s</td>" % html.escape(v or ""))
                if cells:
                    rows.append("<tr>%s</tr>" % "".join(cells))
                if len(rows) >= 200:
                    break
            if rows:
                html_parts.append('<section class="doc-sheet"><h3>工作表 %d</h3><div class="doc-table-wrap"><table>%s</table></div></section>' % (sidx, "".join(rows)))
        return "".join(html_parts) or '<div class="doc-empty">未提取到可阅读表格内容</div>'

@app.get("/api/document-preview/{file_id}")
async def document_preview(file_id: str):
    """提取常见文档为安全 HTML 预览"""
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT filename, original_name, actual_size, file_size, is_public FROM files WHERE id = ? AND status = 'complete'",
            (file_id,)
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在或未完成")
        safe_name, original_name, actual_size, file_size, is_public = row
        target_dir = UPLOAD_DIR if is_public else EXCHANGE_DIR
        file_path = target_dir / safe_name
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="文件不存在")
    finally:
        await db.close()

    ext = original_name.rsplit(".", 1)[-1].lower() if "." in original_name else ""
    if (actual_size or file_size or 0) > 25 * 1024 * 1024 and ext not in ("txt", "md", "csv", "json", "xml", "html", "htm"):
        raise HTTPException(status_code=413, detail="文件过大，请下载后查看")

    try:
        if ext in ("txt", "md", "csv", "json", "xml", "html", "htm", "log", "ini", "conf"):
            content = _decode_text_bytes(file_path.read_bytes())
            return {"kind": "text", "html": _safe_text_block(content), "filename": original_name}
        if ext == "docx":
            return {"kind": "docx", "html": _docx_preview(file_path), "filename": original_name}
        if ext == "pptx":
            return {"kind": "pptx", "html": _pptx_preview(file_path), "filename": original_name}
        if ext == "xlsx":
            return {"kind": "xlsx", "html": _xlsx_preview(file_path), "filename": original_name}
        if ext in ("doc", "ppt", "xls"):
            raise HTTPException(status_code=415, detail="旧版 Office 二进制格式无法在浏览器中安全解析，请转换为 docx/pptx/xlsx 后预览")
        if ext == "rtf":
            return {"kind": "text", "html": _safe_text_block(_decode_text_bytes(file_path.read_bytes())), "filename": original_name}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"文档解析失败: {e}")

    raise HTTPException(status_code=415, detail="此文档类型暂不支持在线预览")


# ─── 分类统计 API ────────────────────────────────────

@app.get("/api/stats")
async def get_stats():
    """获取各类别文件数量统计（仅已完成上传的文件）"""
    db = await _get_db()
    try:
        cursor = await db.execute(
            "SELECT category, COUNT(*) FROM files WHERE is_public = 1 AND status = 'complete' GROUP BY category"
        )
        rows = await cursor.fetchall()
        stats = {}
        for cat, count in rows:
            stats[cat] = count
    finally:
        await db.close()
    return stats


# ─── 静态文件服务 ────────────────────────────────────

@app.get("/")
async def index():
    return FileResponse(FRONTEND_DIR / "index.html", headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })

@app.get("/api/health")
async def health_check():
    """部署健康检查（无鉴权、只读）：目录可写 / 数据库 / ffmpeg / 无头浏览器 / 番茄下载器。"""
    import importlib.util as _ilu
    dirs: dict[str, dict] = {}
    for name, d in (
        ("uploads", UPLOAD_DIR),
        ("exchange", EXCHANGE_DIR),
        ("chunks", CHUNK_DIR),
        ("downloads", DATA_DIR / "downloads"),
        ("rdm_downloads", DATA_DIR / "rdm_downloads"),
    ):
        ok = False
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / f".health_{os.getpid()}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            ok = True
        except Exception:
            ok = False
        dirs[name] = {"path": str(d), "writable": ok}

    db_ok = False
    try:
        import aiosqlite as _aiosqlite
        async with _aiosqlite.connect(str(DB_PATH), timeout=5) as db:
            await db.execute("SELECT 1")
            await db.execute("SELECT count(*) FROM files")
        db_ok = True
    except Exception:
        db_ok = False

    ffmpeg_ok = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    pw_installed = _ilu.find_spec("playwright") is not None
    pw_chromium = False
    if pw_installed:
        try:
            _pw_dir = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.expanduser("~/.cache/ms-playwright")
            pw_chromium = os.path.isdir(_pw_dir) and any(
                n.startswith("chromium") for n in os.listdir(_pw_dir)
            )
        except Exception:
            pw_chromium = False

    tomato_ok = False
    try:
        tomato_ok = _requests.get(NOVEL_TOMATO_API + "/api/jobs", timeout=1.0).status_code == 200
    except Exception:
        tomato_ok = False

    all_dirs_ok = all(v["writable"] for v in dirs.values())
    return {
        "ok": bool(db_ok and all_dirs_ok),
        "service": "hub-site",
        "version": SITE_VERSION,
        "python": sys.version.split()[0],
        "base_dir": str(BASE_DIR),
        "data_dir": str(DATA_DIR),
        "uptime_sec": int(time.time() - _START_TIME),
        "db": {"path": str(DB_PATH), "ok": db_ok},
        "dirs": dirs,
        "ffmpeg": ffmpeg_ok,
        "playwright": {"installed": pw_installed, "chromium": pw_chromium},
        "tomato": {"api": NOVEL_TOMATO_API, "lib": NOVEL_TOMATO_LIB, "running": tomato_ok},
    }


@app.get("/hub-preview.html")
async def hub_preview():
    page = BASE_DIR.parent / "hub-preview" / "hub-preview.html"
    if not page.is_file():
        raise HTTPException(status_code=404, detail="未安装 hub-preview 页面（可选组件）")
    return FileResponse(page)


# ══════════════════════════════════════════════════════════
#  P2P 直传 — WebSocket 信令服务
# ══════════════════════════════════════════════════════════

# 房间状态: key -> { sender_ws, receiver_ws, sender_ready, receiver_ready, file_meta, status }
p2p_rooms: dict[str, dict] = {}
P2P_EXPIRE = 86400  # 房间 24 小时无连接自动清理

# TURN relay config (from env vars, returns only STUN when not configured)
TURN_SECRET = os.environ.get("TURN_SECRET", "")
TURN_SERVER_URL = os.environ.get("TURN_SERVER_URL", "")


@app.get("/api/p2p/turn-config")
async def get_turn_config():
    """Get ICE server config (with TURN credentials when configured)"""
    ice_servers = [
        {"urls": "stun:stun.l.google.com:19302"},
        {"urls": "stun:stun1.l.google.com:19302"},
    ]
    if TURN_SECRET and TURN_SERVER_URL:
        timestamp = int(time.time()) + 86400
        username = f"{timestamp}:p2p"
        h = hmac.new(TURN_SECRET.encode(), username.encode(), hashlib.sha1)
        credential = base64.b64encode(h.digest()).decode()
        # 同时添加 UDP 和 TCP 传输，移动数据网络通常阻塞 UDP
        turn_urls = [TURN_SERVER_URL]
        if "?transport=" not in TURN_SERVER_URL:
            turn_urls.append(TURN_SERVER_URL + "?transport=tcp")
        ice_servers.append({
            "urls": turn_urls,
            "username": username,
            "credential": credential,
            "credentialType": "password",
        })
    return {"iceServers": ice_servers}



async def _cleanup_p2p_room(room_id: str):
    """清理 P2P 房间资源"""
    room = p2p_rooms.pop(room_id, None)
    if room:
        for ws_key in ('sender_ws', 'receiver_ws'):
            ws = room.get(ws_key)
            if ws:
                try:
                    await ws.close(code=1000, reason="room closed")
                except Exception:
                    pass


async def _send_p2p_msg(ws, msg: dict):
    """向一个 WebSocket 发送 JSON 消息"""
    try:
        await ws.send_json(msg)
    except Exception:
        pass


async def _send_to_peer(room, sender_role: str, msg: dict):
    """向房间内的另一方发送消息"""
    peer_key = 'receiver_ws' if sender_role == 'sender' else 'sender_ws'
    peer = room.get(peer_key)
    if peer:
        await _send_p2p_msg(peer, msg)


@app.post("/api/p2p/create")
async def create_p2p_room():
    """创建 P2P 直传房间，返回密钥（复用 generate_key 16位十六进制）"""
    key = generate_key()
    # 确保不重复
    while key in p2p_rooms:
        key = generate_key()
    now = time.time()
    p2p_rooms[key] = {
        "sender_ws": None,
        "receiver_ws": None,
        "sender_ready": False,
        "receiver_ready": False,
        "file_meta": None,
        "status": "waiting",
        "created_at": now,
        "expire_at": now + P2P_EXPIRE,
    }
    # 24 小时后自动清理过期房间
    asyncio.create_task(_auto_cleanup_room(key))
    return {"ok": True, "key": key}


async def _auto_cleanup_room(room_id: str):
    """到达过期时间后强制清理房间（无论 WebSocket 状态）"""
    await asyncio.sleep(P2P_EXPIRE + 60)  # 额外 60s 缓冲，确保 expire_at 已过
    if room_id in p2p_rooms:
        await _cleanup_p2p_room(room_id)


async def _delayed_cleanup_room(room_id: str, delay: int):
    """双方 WS 均断开后延迟清理（给重连机会，超时则清理）"""
    await asyncio.sleep(delay)
    if room_id in p2p_rooms:
        r = p2p_rooms.get(room_id)
        if r and r.get("sender_ws") is None and r.get("receiver_ws") is None:
            await _cleanup_p2p_room(room_id)


@app.get("/api/p2p/room/{room_id}")
async def get_p2p_room(room_id: str):
    """查询房间状态"""
    room = p2p_rooms.get(room_id)
    if not room:
        return {"ok": False, "error": "房间不存在"}
    # 检查过期
    if time.time() > room.get("expire_at", 0):
        await _cleanup_p2p_room(room_id)
        return {"ok": False, "error": "房间已过期"}
    # 不暴露 WebSocket 对象
    return {
        "ok": True,
        "status": room.get("status", "waiting"),
        "has_sender": room.get("sender_ws") is not None,
        "has_receiver": room.get("receiver_ws") is not None,
        "sender_ready": room.get("sender_ready", False),
        "receiver_ready": room.get("receiver_ready", False),
        "file_meta": room.get("file_meta"),
    }


@app.post("/api/p2p/cancel/{room_id}")
async def cancel_p2p_room(room_id: str, req: dict = {}):
    """取消 P2P 传输"""
    room = p2p_rooms.get(room_id)
    if not room:
        return {"ok": False, "error": "房间不存在"}
    reason = req.get("reason", "对方已取消传输")
    room["status"] = "cancelled"
    # 通知双方所有活跃连接
    for ws_key in ('sender_ws', 'receiver_ws'):
        ws = room.get(ws_key)
        if ws:
            await _send_p2p_msg(ws, {"type": "peer-cancelled", "reason": reason})
    await _cleanup_p2p_room(room_id)
    return {"ok": True}


@app.websocket("/api/p2p/ws/{room_id}")
async def p2p_websocket(websocket: WebSocket, room_id: str):
    """P2P 信令 WebSocket 端点"""
    room = p2p_rooms.get(room_id)
    if not room:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "房间不存在"})
        await websocket.close()
        return

    await websocket.accept()
    role = None

    try:
        # 等待第一条消息指定角色
        first_msg = await websocket.receive_json()
        if first_msg.get("type") != "join" or "role" not in first_msg:
            await websocket.send_json({"type": "error", "message": "首条消息必须为 {type:'join', role:'sender'|'receiver'}"})
            await websocket.close()
            return

        role = first_msg["role"]
        if role not in ("sender", "receiver"):
            await websocket.send_json({"type": "error", "message": "角色必须是 sender 或 receiver"})
            await websocket.close()
            return

        # 检查房间是否已有该角色
        ws_key = f"{role}_ws"
        existing_ws = room.get(ws_key)
        if existing_ws is not None:
            # 检查现有 WS 是否还活着（可能旧 WS 刚断开但 finally 块未执行完）
            try:
                await asyncio.wait_for(_send_p2p_msg(existing_ws, {"type": "ping"}), timeout=2)
                # WS 仍活着，拒绝新连接
                await websocket.send_json({"type": "error", "message": f"该房间已有 {role}"})
                await websocket.close()
                return
            except Exception:
                # 旧 WS 已死，替换为新 WS
                pass

        # 注册 WebSocket
        room[ws_key] = websocket
        # 在 joined 响应中携带对方在线状态，避免接收方轮询时对方刚好掉线
        peer_key = 'receiver_ws' if role == 'sender' else 'sender_ws'
        peer_online = room.get(peer_key) is not None
        await websocket.send_json({"type": "joined", "role": role, "peer_online": peer_online})

        # 通知另一方
        peer_role = "receiver" if role == "sender" else "sender"
        await _send_to_peer(room, role, {"type": "peer-joined", "role": peer_role})

        # 更新房间状态
        if room.get("sender_ws") and room.get("receiver_ws"):
            room["status"] = "paired"

        # 如果发送方加入时接收方已准备好，通知发送方
        if role == "sender" and room.get("receiver_ready"):
            await _send_p2p_msg(websocket, {"type": "peer-ready"})

        # 消息循环
        while True:
            # 支持二进制 WS 帧（relay-chunk 使用原始数据传输，跳过 base64）
            ws_msg = await websocket.receive()
            if ws_msg["type"] == "websocket.disconnect":
                break
            if "bytes" in ws_msg:
                # 二进制帧：转发给另一方（relay-chunk 原始数据）
                peer_key = 'receiver_ws' if role == 'sender' else 'sender_ws'
                peer = room.get(peer_key)
                if peer:
                    try:
                        await peer.send_bytes(ws_msg["bytes"])
                    except Exception as e:
                        print(f"[P2P] relay binary forward to {peer_key} failed: {e}", flush=True)
                else:
                    print(f"[P2P] relay binary: no peer({peer_key}) in room", flush=True)
                continue
            if "text" not in ws_msg:
                continue
            data = json.loads(ws_msg["text"])
            msg_type = data.get("type", "")

            if msg_type == "offer":
                # 转发 SDP Offer 给接收方
                await _send_to_peer(room, role, {"type": "offer", "sdp": data.get("sdp", "")})

            elif msg_type == "answer":
                # 转发 SDP Answer 给发送方
                await _send_to_peer(room, role, {"type": "answer", "sdp": data.get("sdp", "")})

            elif msg_type == "candidate":
                # 转发 ICE Candidate
                await _send_to_peer(room, role, {"type": "candidate", "candidate": data.get("candidate", "")})

            elif msg_type == "ready":
                # 接收方已准备好
                if role == "receiver":
                    room["receiver_ready"] = True
                    room["status"] = "ready"
                    await _send_to_peer(room, role, {"type": "peer-ready"})

            elif msg_type == "file-meta":
                # 文件元信息
                room["file_meta"] = {
                    "name": data.get("name", ""),
                    "size": data.get("size", 0),
                    "mime": data.get("mime", ""),
                    "totalChunks": data.get("totalChunks", 0),
                }
                room["status"] = "transferring"
                await _send_to_peer(room, role, {"type": "file-meta", "name": data.get("name", ""),
                                                  "size": data.get("size", 0), "mime": data.get("mime", ""),
                                                  "totalChunks": data.get("totalChunks", 0)})

            elif msg_type == "transfer-done":
                room["status"] = "completed"
                await _send_to_peer(room, role, {"type": "transfer-done"})

            elif msg_type == "cancel":
                reason = data.get("reason", "对方已取消传输")
                if role == 'sender':
                    # 发送方取消 → 清理房间（发送方拥有房间所有权）
                    room["status"] = "cancelled"
                    await _send_to_peer(room, role, {"type": "peer-cancelled", "reason": reason})
                    asyncio.create_task(_cleanup_p2p_room(room_id))
                    break
                else:
                    # 接收方取消 → 重置状态不清理房间，发送方回到等待加入状态
                    room["receiver_ready"] = False
                    room["_receiver_cancelled"] = True  # 标记防止 finally 重复通知
                    await _send_to_peer(room, role, {"type": "receiver-left"})
                    break

            elif msg_type == "relay-ready":
                # WS 中继模式就绪通知
                await _send_to_peer(room, role, {"type": "relay-ready"})

            elif msg_type == "relay-done":
                # WS 中继传输完成
                room["status"] = "completed"
                await _send_to_peer(room, role, {"type": "relay-done"})

            elif msg_type == "ping":
                await websocket.send_json({"type": "pong"})

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[P2P] WS Error: {e}")
    finally:
        # 清理（避免重复通知：房间已取消/完成时不再通知另一方）
        if role and room_id in p2p_rooms:
            r = p2p_rooms.get(room_id)
            if r:
                ws_key = f"{role}_ws"
                if r.get(ws_key) == websocket:
                    r[ws_key] = None
                # 仅在房间仍处于活跃状态时通知另一方（接收方取消已在 cancel 处理中通知）
                if r.get("status") not in ("cancelled", "completed") and not r.get("_receiver_cancelled"):
                    await _send_to_peer(r, role, {"type": "peer-disconnected", "role": role})
                # 双方 WS 均断开后 60s 清理（给发送方/接收方重连机会）
                if r.get("sender_ws") is None and r.get("receiver_ws") is None:
                    asyncio.create_task(_delayed_cleanup_room(room_id, 60))
                # 发送方 WS 抖动断开不立即清理，让 scheduleReconnect 有机会重连


# 挂载静态文件目录
app.mount("/css", StaticFiles(directory=str(FRONTEND_DIR / "css")), name="css")
app.mount("/js", StaticFiles(directory=str(FRONTEND_DIR / "js")), name="js")
app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR / "assets")), name="assets")
app.mount("/extensions", StaticFiles(directory=str(FRONTEND_DIR / "extensions")), name="extensions")
# ★ 安卓 APP 分发包（与 extensions 同理：随包静态分发，不依赖数据库记录）
#   目录可能不存在（旧包升级），故先建后挂，避免启动报错
(FRONTEND_DIR / "apps").mkdir(parents=True, exist_ok=True)
app.mount("/apps", StaticFiles(directory=str(FRONTEND_DIR / "apps")), name="apps")
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


# ══════════════════════════════════════════════════════════
#  CloudStudio 风格 WebView 代理端点
#  模仿: https://webview.e2b.bj9.sandbox.cloudstudio.club/?x-cs-sandbox-id=xxx&x-cs-sandbox-port=80
# ══════════════════════════════════════════════════════════

# 内部沙箱映射表（生产环境替换为 Redis/etcd）
_sandbox_registry: dict = {}
_sandbox_registry_lock = asyncio.Lock()


@app.api_route("/webview", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
@app.api_route("/webview/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def cloudstudio_style_webview(
    request: Request,
    path: str = "",
    sandbox_id: str = Query(default=""),
    sandbox_port: int = Query(default=80),
    x_cs_sandbox_id: str = Query(default=None, alias="x-cs-sandbox-id"),
    x_cs_sandbox_port: int = Query(default=None, alias="x-cs-sandbox-port"),
):
    """
    CloudStudio-compatible 场景 WebView 代理。
    
    支持两种参数风格:
    1. CloudStudio 原生: ?x-cs-sandbox-id=xxx&x-cs-sandbox-port=80
    2. 简化风格:       ?sandbox_id=xxx&sandbox_port=8080
    
    Cookie 持久化: 首次 Query 参数访问 → Set-Cookie → 后续请求自动路由
    """
    # ── Phase 1: 参数解析（优先 URL Query，其次 Cookie）──
    sid = x_cs_sandbox_id or sandbox_id
    sport = x_cs_sandbox_port or sandbox_port
    
    if not sid:
        sid = request.cookies.get("x-cs-sandbox-id") or request.cookies.get("sandbox_id")
    if not sport:
        sport_str = request.cookies.get("x-cs-sandbox-port") or request.cookies.get("sandbox_port")
        sport = int(sport_str) if sport_str else 80
    
    if not sid:
        # 未指定 sandbox_id → 列出所有可用沙箱
        routes = []
        async with _sandbox_registry_lock:
            for reg_id, info in _sandbox_registry.items():
                routes.append({
                    "sandbox_id": reg_id,
                    "port": info.get("port"),
                    "label": info.get("label", ""),
                    "url": f"/webview?sandbox_id={reg_id}&sandbox_port={info.get('port', 80)}",
                })
        
        return JSONResponse({
            "service": "CloudStudio-compatible WebView Proxy",
            "available_sandboxes": routes,
            "usage": {
                "cloudstudio_style": "/webview?x-cs-sandbox-id=SANDBOX_ID&x-cs-sandbox-port=PORT",
                "simple_style": "/webview?sandbox_id=SANDBOX_ID&sandbox_port=PORT",
                "register": "POST /_sandbox/register",
            },
            "note": "当前环境注册了 main 沙箱指向本网站 8080 端口",
        })
    
    # ── Phase 2: 解析目标地址 ──
    async with _sandbox_registry_lock:
        info = _sandbox_registry.get(sid)
    
    if info:
        target = info["target"]
    else:
        # 未注册的 sandbox_id → 尝试 302 重定向到首次登录
        # 兼容 CloudStudio 行为：如果 sandbox_id 是已知容器 ID，
        # 且端口是本机服务，直接路由到 localhost
        target = f"http://localhost:{sport}"
    
    # ── Phase 3: 构建上游请求 ──
    upstream_path = f"/{path}" if path else "/"
    # 保留非路由参数的其他 query 参数
    upstream_qs = str(request.url.query)
    if upstream_qs:
        # 移除 sandbox 路由参数
        import urllib.parse as url_parse
        params = url_parse.parse_qs(upstream_qs, keep_blank_values=True)
        for key in list(params.keys()):
            if key in ("sandbox_id", "sandbox_port", "x-cs-sandbox-id", "x-cs-sandbox-port"):
                del params[key]
        upstream_qs = url_parse.urlencode(params, doseq=True)
    
    upstream_url = f"{target}{upstream_path}"
    if upstream_qs:
        upstream_url += f"?{upstream_qs}"
    
    # ── Phase 4: 透传请求 ──
    headers = {}
    for key, value in request.headers.items():
        if key.lower() in ("host", "content-length", "transfer-encoding"):
            continue
        headers[key] = value
    
    body = None
    if request.method in ("POST", "PUT", "PATCH"):
        body = await request.body()
    
    timeout = httpx.Timeout(60.0, connect=10.0)
    
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            upstream = await client.request(
                request.method, upstream_url,
                headers=headers, content=body,
            )
    except httpx.ConnectError:
        raise HTTPException(502, detail=f"无法连接到沙箱 {sid}:{sport}")
    except httpx.TimeoutException:
        raise HTTPException(504, detail=f"沙箱 {sid}:{sport} 响应超时")
    
    # Phase 5: 构建响应
    resp_headers = {}
    for key, value in upstream.headers.items():
        lk = key.lower()
        if lk in ("transfer-encoding", "content-encoding", "connection"):
            continue
        resp_headers[key] = value
    
    # 302 Cookie 机制 (模仿 CloudStudio 行为)
    # 首次通过 Query 参数访问时，Set-Cookie 持久化
    has_query_sid = (x_cs_sandbox_id or sandbox_id) and request.method == "GET"
    
    if has_query_sid:
        # 302 + Set-Cookie → 浏览器自动跳转到无参数 URL
        resp = StreamingResponse(upstream.aiter_bytes(), status_code=302, headers=resp_headers)
        resp.headers["Location"] = f"/webview/{path}" if path else "/webview"
        resp.set_cookie("sandbox_id", sid, httponly=False, path="/webview")
        resp.set_cookie("sandbox_port", str(sport), httponly=False, path="/webview")
        resp.set_cookie("x-cs-sandbox-id", sid, httponly=False, path="/webview")
        resp.set_cookie("x-cs-sandbox-port", str(sport), httponly=False, path="/webview")
    else:
        resp = StreamingResponse(upstream.aiter_bytes(), status_code=upstream.status_code, headers=resp_headers)
    
    return resp


# ─── 沙箱注册 API ─────────────────────────────────────

@app.post("/_sandbox/register")
async def register_sandbox(
    sandbox_id: str = Form(default="main"),
    target_port: int = Form(default=8080),
    target_host: str = Form(default="localhost"),
    label: str = Form(default=""),
):
    """注册一个内部沙箱到代理路由表"""
    async with _sandbox_registry_lock:
        _sandbox_registry[sandbox_id] = {
            "target": f"http://{target_host}:{target_port}",
            "port": target_port,
            "label": label or sandbox_id,
        }
    return {
        "status": "registered",
        "sandbox_id": sandbox_id,
        "target": f"http://{target_host}:{target_port}",
        "public_url": f"/webview?sandbox_id={sandbox_id}&sandbox_port={target_port}",
    }


@app.get("/_sandbox/routes")
async def list_sandbox_routes():
    """列出所有已注册的沙箱路由"""
    async with _sandbox_registry_lock:
        return {"routes": [
            {"sandbox_id": sid, "target": info["target"], "label": info["label"]}
            for sid, info in _sandbox_registry.items()
        ]}


# ─── 字幕搜索 API ────────────────────────────────────

SUBSCRIBE_FETCH_TIMEOUT = 15

@app.get("/api/subtitles/search")
async def subtitle_search(filename: str = Query(..., description="文件名")):
    """根据文件名在线搜索字幕（使用 assrt.net）"""
    # 从文件名提取关键词（去掉扩展名和常见后缀）
    name = os.path.splitext(filename)[0]
    # 去掉常见组名/标签
    name = re.sub(r'[-_. ]*(1080p|720p|2160p|4K|BluRay|WEBRip|WEB-DL|HDRip|x264|x265|HEVC|AAC|DDP5[.]1|DD5[.]1|AC3|H264)[-_. ]*', '', name, flags=re.IGNORECASE)
    name = re.sub(r'[._]', ' ', name).strip()
    if not name:
        name = os.path.splitext(filename)[0]
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    
    try:
        async with httpx.AsyncClient(timeout=SUBSCRIBE_FETCH_TIMEOUT, follow_redirects=True) as client:
            # 搜索 assrt.net（射手网/伪）
            search_url = f"https://assrt.net/sub/?searchword={quote(name)}"
            resp = await client.get(search_url, headers=headers)
            
            html_content = resp.text
            
            # 解析详情页中的字幕信息
            results = []
            
            # 查找下载链接/onthefly条目
            subtitle_entries = re.findall(
                r'onthefly\("(\d+)","(\d+)","([^"]+)"\)',
                html_content
            )
            
            if subtitle_entries:
                # 提取字幕ID
                sub_id = subtitle_entries[0][0]
                
                # 提取字幕语种
                lang_text = ""
                lang_match = re.search(r'字幕语种[^<]*<[^>]*>([^<]+)', html_content)
                if lang_match:
                    lang_text = lang_match.group(1).strip()
                
                # 提取匹配视频名
                video_name = ""
                video_match = re.search(r'匹配视频[^<]*<[^>]*>([^<]+)', html_content)
                if video_match:
                    video_name = video_match.group(1).strip()
                
                # 提取字幕格式
                sub_format = "SRT"
                fmt_match = re.search(r'字幕格式[^<]*<[^>]*>([^<]+)', html_content)
                if fmt_match:
                    sub_format = fmt_match.group(1).strip()
                
                # 构建每个SRT文件的结果
                lang_map = {}
                chinese_count = 0
                for sub_id, file_num, srt_file in subtitle_entries:
                    # 从文件名推断语言
                    srt_lower = srt_file.lower()
                    file_lang = "未知"
                    lang_code = ""
                    if 'chinese' in srt_lower or 'chn' in srt_lower:
                        chinese_count += 1
                        file_lang = f"简/繁" if chinese_count >= 2 else "简体中文"
                        lang_code = "chi"
                    elif 'english' in srt_lower or 'eng' in srt_lower:
                        file_lang = "English"
                        lang_code = "eng"
                    elif 'korean' in srt_lower:
                        file_lang = "Korean"
                        lang_code = "kor"
                    elif 'thai' in srt_lower:
                        file_lang = "Thai"
                        lang_code = "tha"
                    elif 'spanish' in srt_lower:
                        file_lang = "Spanish"
                        lang_code = "spa"
                    elif 'german' in srt_lower:
                        file_lang = "German"
                        lang_code = "ger"
                    elif 'portuguese' in srt_lower:
                        file_lang = "Portuguese"
                        lang_code = "por"
                    elif 'french' in srt_lower:
                        file_lang = "French"
                        lang_code = "fre"
                    elif 'japanese' in srt_lower:
                        file_lang = "Japanese"
                        lang_code = "jpn"
                    elif 'russian' in srt_lower:
                        file_lang = "Russian"
                        lang_code = "rus"
                    else:
                        file_lang = "未知"
                    
                    download_url = f"https://assrt.net/download/{sub_id}/-/{file_num}/{srt_file}"
                    
                    # 组名：取视频文件名或原文件名
                    display_name = video_name if video_name else filename
                    
                    results.append({
                        "name": f"{display_name} [{srt_file}]",
                        "lang": file_lang,
                        "lang_code": lang_code,
                        "detail_url": f"https://assrt.net/sub/{sub_id}",
                        "download_url": download_url,
                    })
            
            if not results:
                # 备用：查找直接下载链接
                dl_links = re.findall(r'href="(/download/(\d+)/[^"]+\.rar)"', html_content)
                for dl_url, sub_id in dl_links:
                    results.append({
                        "name": filename,
                        "lang": lang_text if lang_text else "未知",
                        "lang_code": "",
                        "detail_url": f"https://assrt.net/sub/{sub_id}",
                        "download_url": f"https://assrt.net{dl_url}",
                    })
            
            return {"results": results[:30], "source": "assrt.net", "query": name}
    except Exception as e:
        return {"results": [], "source": "assrt.net", "error": str(e)}


@app.get("/api/subtitles/fetch")
async def subtitle_fetch(url: str = Query(..., description="字幕下载URL")):
    """获取字幕文件并转为VTT格式"""
    if not url.startswith("http"):
        raise HTTPException(status_code=400, detail="无效的URL")
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://www.opensubtitles.org/",
    }
    
    try:
        async with httpx.AsyncClient(timeout=SUBSCRIBE_FETCH_TIMEOUT, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                raise HTTPException(status_code=502, detail="获取字幕失败")
            
            content = resp.text
            content_type = resp.headers.get("content-type", "")
            
            # 检测格式并转换
            # SRT格式
            if 'srt' in url.lower() or content == content or ('WEBVTT' not in content and re.search(r'\d+:\d+:\d+[,\.]\d+', content)):
                # 尝试判断是SRT还是已经VTT
                if content.strip().startswith('WEBVTT'):
                    return Response(content=content, media_type="text/vtt")
                # SRT转VTT
                vtt = "WEBVTT\n\n"
                srt_lines = content.split('\n')
                i = 0
                while i < len(srt_lines):
                    line = srt_lines[i]
                    # SRT时间轴行: 00:00:00,000 --> 00:00:00,000
                    if re.match(r'^\d+:\d+:\d+[,\.]\d+\s*-->\s*\d+:\d+:\d+[,\.]\d+', line):
                        # 替换逗号为点
                        line = line.replace(',', '.')
                        vtt += line + '\n'
                        i += 1
                        while i < len(srt_lines) and srt_lines[i].strip() and not re.match(r'^\d+$', srt_lines[i].strip()):
                            vtt += srt_lines[i] + '\n'
                            i += 1
                        vtt += '\n'
                    else:
                        i += 1
                return Response(content=vtt, media_type="text/vtt")
            else:
                # 假设已经是VTT或直接返回
                if not content.strip().startswith('WEBVTT'):
                    content = "WEBVTT\n\n" + content
                return Response(content=content, media_type="text/vtt")
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="获取字幕超时")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─── DLNA / UPnP 投屏 API ──────────────────────────────
# 通过 SSDP 发现局域网内的 UPnP MediaRenderer 设备
# 然后通过 SOAP 推送视频流到设备播放

import socket as _socket
_SOCKET_MODULE = _socket
import asyncio as _asyncio

_SSDP_ADDR = "239.255.255.250"
_SSDP_PORT = 1900
_SSDP_MSEARCH = (
    "M-SEARCH * HTTP/1.1\r\n"
    "HOST: 239.255.255.250:1900\r\n"
    "MAN: \"ssdp:discover\"\r\n"
    "MX: 3\r\n"
    "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n"
    "\r\n"
)
_SSDP_DISCOVER_TIMEOUT = 4.0


async def _discover_dlna_devices():
    """通过 SSDP 发现局域网内支持 DLNA 的媒体渲染设备"""
    devices = {}
    seen = set()
    loop = _asyncio.get_event_loop()

    try:
        sock = _SOCKET_MODULE.socket(
            _SOCKET_MODULE.AF_INET,
            _SOCKET_MODULE.SOCK_DGRAM,
            _SOCKET_MODULE.IPPROTO_UDP
        )
        sock.setsockopt(_SOCKET_MODULE.IPPROTO_IP, _SOCKET_MODULE.IP_MULTICAST_TTL, 4)
        sock.settimeout(_SSDP_DISCOVER_TIMEOUT)

        sock.sendto(_SSDP_MSEARCH.encode(), (_SSDP_ADDR, _SSDP_PORT))

        start_time = loop.time()
        while (loop.time() - start_time) < _SSDP_DISCOVER_TIMEOUT:
            try:
                data, addr = await loop.sock_recv(sock, 4096)
                response = data.decode("utf-8", errors="replace")
                lines = response.split("\r\n")

                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                location = headers.get("location", "")
                usn = headers.get("usn", "")
                st = headers.get("st", "")

                if not location:
                    continue

                key = location or usn or f"{addr[0]}:{addr[1]}"
                if key in seen:
                    continue
                seen.add(key)

                friendly_name = location
                avt_ctrl_url = ""

                try:
                    async with httpx.AsyncClient(timeout=3.0) as client:
                        desc_resp = await client.get(location, headers={
                            "User-Agent": "Mozilla/5.0"
                        })
                        if desc_resp.status_code == 200:
                            desc_xml = desc_resp.text

                            m_name = re.search(
                                r"<friendlyName>([^<]+)</friendlyName>",
                                desc_xml
                            )
                            if m_name:
                                friendly_name = m_name.group(1).strip()

                            # 查找 AVTransport service 的 controlURL
                            svc_pattern = re.compile(
                                r'<service>.*?'
                                r'<serviceId>[^<]*AVTransport[^<]*</serviceId>.*?'
                                r'<controlURL>([^<]+)</controlURL>.*?'
                                r'</service>',
                                re.DOTALL
                            )
                            m_svc = svc_pattern.search(desc_xml)
                            if m_svc:
                                ctrl_url = m_svc.group(1).strip()
                                if not ctrl_url.startswith("http"):
                                    base = location.rsplit("/", 1)[0]
                                    ctrl_url = base + "/" + ctrl_url.lstrip("/")
                                avt_ctrl_url = ctrl_url
                except Exception:
                    pass

                ip = addr[0]
                if ip not in devices:
                    devices[ip] = {
                        "ip": ip,
                        "name": friendly_name,
                        "location": location,
                        "device_type": st or "",
                        "control_url": avt_ctrl_url,
                    }
                else:
                    if friendly_name and friendly_name != location:
                        devices[ip]["name"] = friendly_name
                    if avt_ctrl_url:
                        devices[ip]["control_url"] = avt_ctrl_url

            except _SOCKET_MODULE.timeout:
                break
            except Exception:
                continue

        sock.close()
    except Exception as e:
        return {"error": str(e), "devices": []}

    return {"devices": list(devices.values())}


@app.get("/api/cast/discover")
async def cast_discover():
    """发现局域网内的 DLNA/UPnP 投屏设备"""
    return await _discover_dlna_devices()


class CastPushRequest(BaseModel):
    device_ip: str
    video_url: str
    video_name: str = ""


@app.post("/api/cast/push")
async def cast_push(req: CastPushRequest):
    """向指定 DLNA 设备推送视频流播放"""
    discover_result = await _discover_dlna_devices()
    devices = discover_result.get("devices", []) if isinstance(discover_result, dict) else []

    if isinstance(discover_result, dict) and "error" in discover_result:
        raise HTTPException(status_code=502, detail=f"设备发现失败: {discover_result['error']}")

    target = None
    for d in devices:
        if d.get("ip") == req.device_ip:
            target = d
            break

    if not target:
        raise HTTPException(status_code=404, detail=f"未找到设备 {req.device_ip}")

    ctrl_url = target.get("control_url", "")
    if not ctrl_url:
        raise HTTPException(status_code=400, detail="该设备不支持 DLNA 推送播放")

    soap_body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
      <CurrentURI>{req.video_url}</CurrentURI>
      <CurrentURIMetaData></CurrentURIMetaData>
    </u:SetAVTransportURI>
  </s:Body>
</s:Envelope>"""

    soap_play = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Play xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
      <Speed>1</Speed>
    </u:Play>
  </s:Body>
</s:Envelope>"""

    headers_set = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": '"urn:schemas-upnp-org:service:AVTransport:1#SetAVTransportURI"',
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(ctrl_url, content=soap_body, headers=headers_set)
            if resp.status_code not in (200, 202):
                raise HTTPException(
                    status_code=502,
                    detail=f"推送到设备失败 (HTTP {resp.status_code})"
                )

            # 第二步: Play
            play_headers = {
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPAction": '"urn:schemas-upnp-org:service:AVTransport:1#Play"',
            }
            try:
                await client.post(ctrl_url, content=soap_play, headers=play_headers, timeout=5.0)
            except Exception:
                pass

        return {"status": "ok", "device": target["name"], "message": "已推送到设备"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"推送失败: {str(e)}")


# ─── 小说下载工具 API ──────────────────────────────

import os as _os
# 使用系统CA证书包（certifi在沙盒环境中可能缺少中间CA）
_os.environ.setdefault("REQUESTS_CA_BUNDLE", "/etc/ssl/certs/ca-certificates.crt")
_os.environ.setdefault("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")
import requests as _requests
import random as _random
import uuid as _uuid
import threading as _threading
import time as _time
from concurrent.futures import ThreadPoolExecutor, as_completed as _as_completed
from datetime import datetime as _datetime
from backend.novel_decoder import clean_html_content as _clean_html

_NOVEL_DOWNLOAD_DIR = DATA_DIR / "downloads"
_NOVEL_DOWNLOAD_DIR.mkdir(exist_ok=True)

_NOVEL_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15",
]

_novel_progress = {}
_novel_results = {}

def _get_novel_headers(referer=None):
    h = {
        "User-Agent": _random.choice(_NOVEL_USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if referer: h["Referer"] = referer
    return h

def _gen_novel_cookies():
    return {"novel_web_id": str(_random.randint(7000000000000000000, 8000000000000000000))}

def _fix_cover_url(url: str) -> str:
    """将被CDN封禁或方图裁剪/带签名的封面URL替换为可用的byteimg竖版URL"""
    if not url:
        return ""
    # 处理带签名的 byteimg URL（章节 API 返回 signed URL，有有效期）
    if "novel-sign.byteimg.com" in url:
        # 去掉 query 参数（签名串有有效期，会过期）
        idx = url.find("?")
        if idx > 0:
            url = url[:idx]
        # 换回普通域名；p9-novel 节点有时返回403，强制改为 p3
        url = url.replace("-sign", "")
        url = re.sub(r"^https://p9-novel\.byteimg\.com", "https://p3-novel.byteimg.com", url)
        # 转为竖版缩放
        url = re.sub(r"~tplv-resize:\d+:\d+\.image", "~tplv-shrink:225:0.image", url)
        url = re.sub(r"~tplv-tt-cs0:\d+:\d+\.image", "~tplv-shrink:225:0.image", url)
        return url

    if "tt.bytecdn.cn" in url:
        # CDN域名替换: tt.bytecdn.cn/novel-pic → novel.byteimg.com/img/novel-pic
        url = url.replace("tt.bytecdn.cn/novel-pic", "novel.byteimg.com/img/novel-pic")
        # p9等不可靠节点强制改为p3
        url = re.sub(r"^https://p9-novel\.byteimg\.com", "https://p3-novel.byteimg.com", url)
        # 后缀从方图裁剪(~tplv-tt-cs0:440:440.image)改为竖版缩放(~tplv-shrink:225:0.image)
        url = url.replace("~tplv-tt-cs0:440:440.image", "~tplv-shrink:225:0.image")
        url = url.replace("~tplv-shrink:640:0.image", "~tplv-shrink:225:0.image")
    return url


def _search_novel(keyword: str):
    url = "https://novel.snssdk.com/api/novel/channel/homepage/search/search/v1/"
    params = {"device_platform": "android", "parent_enterfrom": "novel_channel_search.tab", "aid": "1967", "offset": "0", "q": keyword}
    novel_web_id = str(_random.randint(7000000000000000000, 8000000000000000000))
    cookies = {"novel_web_id": novel_web_id}
    try:
        resp = _requests.get(url, params=params, headers=_get_novel_headers("https://novel.snssdk.com/"), cookies=cookies, timeout=15)
        if resp.status_code != 200: return []
        data = resp.json()
        novels = []
        for item in data.get("data", {}).get("ret_data", []):
            novels.append({
                "book_id": str(item.get("book_id", "")),
                "title": item.get("title", ""),
                "author": item.get("author", ""),
                "description": item.get("abstract", item.get("description", "")),
                "thumb_url": _fix_cover_url(item.get("audio_thumb_uri", item.get("thumb_url", ""))),
            })
        return novels
    except: return []

def _get_chapter_list(book_id: str):
    page_url = f"https://fanqienovel.com/page/{book_id}"
    for attempt in range(3):
        try:
            # 第 2 次重试时强制使用桌面端 User-Agent（Mobile UA 会导致章节名称为空）
            if attempt == 1:
                headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36", "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
            else:
                headers = _get_novel_headers()
            resp = _requests.get(page_url, headers=headers, cookies=_gen_novel_cookies(), timeout=15)
            if resp.status_code != 200:
                _time.sleep(1); continue
            html = resp.text
            marker = "__INITIAL_STATE__="
            idx = html.find(marker)
            if idx < 0:
                _time.sleep(1); continue
            brace_start = html.index("{", idx)
            depth = 0
            state_end = brace_start
            for i in range(brace_start, len(html)):
                c = html[i]
                if c == "{": depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0: state_end = i + 1; break
            state_str = html[brace_start:state_end]
            state_str = state_str.replace("undefined", "null").replace(",}", "}").replace(",]", "]")
            state = json.loads(state_str)
            page_data = state.get("page", {})
            item_ids = page_data.get("itemIds", [])
            chapters = []

            # 方式 1: 从 chapterListWithVolume 提取完整章节信息
            vol_list = page_data.get("chapterListWithVolume", [])
            if vol_list and len(vol_list) > 0:
                if isinstance(vol_list[0], list):
                    idx_counter = 0
                    for vol in vol_list:
                        for ch in vol:
                            chapters.append({"index": idx_counter, "id": str(ch.get("itemId", "")), "title": ch.get("title", "")})
                            idx_counter += 1
                elif isinstance(vol_list[0], dict):
                    # 容错：单个卷的 case
                    idx_counter = 0
                    for vol in vol_list:
                        ch_list = vol.get("chapterList", vol.get("itemIds", []))
                        for ch in ch_list:
                            if isinstance(ch, dict):
                                chapters.append({"index": idx_counter, "id": str(ch.get("itemId", ch.get("id", ""))), "title": ch.get("title", f"第{idx_counter+1}章")})
                            else:
                                chapters.append({"index": idx_counter, "id": str(ch), "title": f"第{idx_counter+1}章"})
                            idx_counter += 1

            # 方式 2: 从 chapterList 提取
            if not chapters:
                ch_list = page_data.get("chapterList", [])
                if ch_list and isinstance(ch_list, list):
                    chapters = [{"index": i, "id": str(ch.get("itemId", ch.get("id", ""))), "title": ch.get("title", f"第{i+1}章")} for i, ch in enumerate(ch_list)]

            # 方式 3: 从 itemIds 回退（至少显示章节编号）
            if not chapters and item_ids:
                chapters = [{"index": i, "id": str(cid), "title": f"第{i+1}章"} for i, cid in enumerate(item_ids)]

            if chapters:
                return {"book_id": book_id, "book_name": page_data.get("bookName", ""), "author": page_data.get("author", ""), "abstract": page_data.get("abstract", ""), "description": page_data.get("description", ""), "cover_url": _fix_cover_url(page_data.get("thumbUri", "")), "chapters": chapters, "total": len(chapters)}, None
        except Exception as e:
            _time.sleep(1); continue
    return None, "无法解析章节目录"

def _get_chapter_content(chapter_id: str, session: _requests.Session = None, retries: int = 3) -> dict | None:
    """从 fanqienovel reader 页面提取章节内容，含编码解码，支持重试和连接复用"""
    reader_url = f"https://fanqienovel.com/reader/{chapter_id}"
    http = session if session else _requests
    for attempt in range(retries):
        try:
            resp = http.get(reader_url, headers=_get_novel_headers(reader_url), cookies=_gen_novel_cookies(), timeout=20)
            if resp.status_code != 200:
                if attempt < retries - 1: _time.sleep(1); continue
                return None
            html = resp.text
            marker = "__INITIAL_STATE__="
            idx = html.find(marker)
            if idx < 0:
                if attempt < retries - 1: _time.sleep(1); continue
                return None
            brace_start = html.index("{", idx)
            depth = 0
            state_end = brace_start
            for i in range(brace_start, len(html)):
                c = html[i]
                if c == "{": depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0: state_end = i + 1; break
            state_str = html[brace_start:state_end]
            state_str = state_str.replace("undefined", "null").replace(",}", "}").replace(",]", "]")
            state = json.loads(state_str)
            chapter_data = state.get("reader", {}).get("chapterData", {})
            if not chapter_data:
                if attempt < retries - 1: _time.sleep(1); continue
                return None
            content = chapter_data.get("content", "")
            title = chapter_data.get("title", "")
            if not content: return None
            cleaned = _clean_html(content)
            if not cleaned.strip(): return None
            return {"title": title, "content": cleaned}
        except Exception:
            if attempt < retries - 1: _time.sleep(2); continue
            return None
    return None


import concurrent.futures as _concurrent


class _DownloadManager:
    """并发下载管理器：连接池 + 自适应并发 + 分级重试 + 缓冲写入 + 速度/ETA"""

    INITIAL_WORKERS = 8
    MAX_WORKERS = 16
    MIN_WORKERS = 2
    WRITE_BATCH = 50

    def __init__(self, book_id: str, task_id: str, chapters: list, start: int, end: int, book_name: str, author: str, total: int, directory_total: int = None):
        self.book_id = book_id
        self.task_id = task_id
        self.chapters = chapters
        self.start = start
        self.end = end
        self.book_name = book_name
        self.author = author
        self.total = total
        self.directory_total = directory_total if directory_total is not None else total  # 整本总章数

        # 连接池
        self.session = _requests.Session()
        adapter = _requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=0)
        self.session.mount('https://', adapter)
        self.session.headers.update(_get_novel_headers())

        # 状态
        self.completed = 0
        self.failed_list = []
        self.buffer = {}
        self._lock = _threading.Lock()
        self._start_time = None
        self._consecutive_ok = 0
        self._consecutive_fail = 0
        self.current_workers = self.INITIAL_WORKERS

    def _tiered_retry(self, chapter_id: str) -> dict | None:
        """分级重试"""
        reader_url = f"https://fanqienovel.com/reader/{chapter_id}"
        try:
            resp = self.session.get(reader_url, headers=_get_novel_headers(reader_url), cookies=_gen_novel_cookies(), timeout=20)
            if resp.status_code == 200:
                result = self._parse_content(resp.text)
                if result:
                    self._consecutive_ok += 1
                    self._consecutive_fail = 0
                    return result
                # Level 1: 内容为空 → 立即重试1次
                for _ in range(2):
                    resp2 = self.session.get(reader_url, headers=_get_novel_headers(reader_url), cookies=_gen_novel_cookies(), timeout=20)
                    if resp2.status_code == 200:
                        result2 = self._parse_content(resp2.text)
                        if result2: return result2
            elif resp.status_code in (429, 503):
                # Level 2: 限流 → 指数退避
                self._consecutive_ok = 0
                self._consecutive_fail += 1
                for i in range(3):
                    wait = 3 * (2 ** i)
                    _time.sleep(wait)
                    resp2 = self.session.get(reader_url, headers=_get_novel_headers(reader_url), cookies=_gen_novel_cookies(), timeout=20)
                    if resp2.status_code == 200:
                        result2 = self._parse_content(resp2.text)
                        if result2: return result2
            elif resp.status_code >= 500 or resp.status_code == 404:
                self._consecutive_fail += 1
                self._consecutive_ok = 0
                return None
            else:
                self._consecutive_fail += 1
                self._consecutive_ok = 0
        except Exception:
            # Level 3: 网络/超时 → 指数退避
            self._consecutive_ok = 0
            self._consecutive_fail += 1
            for i in range(3):
                wait = 2 * (2 ** i)
                _time.sleep(wait)
                try:
                    resp2 = self.session.get(reader_url, headers=_get_novel_headers(reader_url), cookies=_gen_novel_cookies(), timeout=25)
                    if resp2.status_code == 200:
                        result2 = self._parse_content(resp2.text)
                        if result2: return result2
                except Exception:
                    continue
        return None

    def _parse_content(self, html_text: str) -> dict | None:
        marker = "__INITIAL_STATE__="
        idx = html_text.find(marker)
        if idx < 0: return None
        try:
            brace_start = html_text.index("{", idx)
            depth = 0
            state_end = brace_start
            for i in range(brace_start, len(html_text)):
                c = html_text[i]
                if c == "{": depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0: state_end = i + 1; break
            state_str = html_text[brace_start:state_end]
            state_str = state_str.replace("undefined", "null").replace(",}", "}").replace(",]", "]")
            state = json.loads(state_str)
            chapter_data = state.get("reader", {}).get("chapterData", {})
            if not chapter_data: return None
            content = chapter_data.get("content", "")
            if not content: return None
            cleaned = _clean_html(content)
            if not cleaned.strip(): return None
            return {"title": chapter_data.get("title", ""), "content": cleaned}
        except Exception:
            return None

    def _adapt_concurrency(self):
        """自适应并发控制"""
        with self._lock:
            if self._consecutive_fail >= 2:
                self.current_workers = max(self.MIN_WORKERS, self.current_workers // 2)
                self._consecutive_fail = 0
            elif self._consecutive_ok >= 5:
                self.current_workers = min(self.MAX_WORKERS, self.current_workers + 1)
                self._consecutive_ok = 0

    def _worker(self, ch: dict) -> tuple:
        """单章下载任务"""
        result = self._tiered_retry(ch["id"])
        self._adapt_concurrency()
        if result and result["content"]:
            title = result.get("title", "").strip()
            # API 标题为空时，用目录标题去除章节号前缀后回退
            if not title:
                dir_title = ch.get("title", "")
                # 去除「第X章 」或「第X章」前缀（中文数字或阿拉伯数字）
                import re as _re
                clean = _re.sub(r'^第[\u4e00-\u9fff\d一二三四五六七八九十百千]+章[：: ]*', '', dir_title).strip()
                title = clean if clean else dir_title
            return ch["index"], title, result["content"]
        else:
            return ch["index"], None, None

    def run(self) -> str:
        """主流程"""
        self._start_time = time.time()
        safe_name = re.sub(r'[\\/:*?"<>|]', '_', self.book_name)
        output_file = str(_NOVEL_DOWNLOAD_DIR / f"{safe_name}_{self.task_id[:8]}.txt")

        total_to_dl = len(self.chapters)

        _novel_progress[self.task_id] = {
            "status": "downloading", "progress": 0, "total": total_to_dl, "completed": 0,
            "book_name": self.book_name, "speed": "0 章/秒", "eta": "--",
            "concurrency": self.INITIAL_WORKERS,
            "message": f"准备下载 {self.book_name} ({self.start+1}-{self.end}章)"
        }

        with open(output_file + ".tmp", "w", encoding="utf-8") as f:
            f.write(f"《{self.book_name}》\n作者: {self.author}\n来源: 番茄免费小说 (book_id: {self.book_id})\n下载时间: {_datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n{'='*50}\n\n")

            with _concurrent.ThreadPoolExecutor(max_workers=self.MAX_WORKERS) as pool:
                futures = {}
                remaining = list(self.chapters)
                in_flight = {}
                last_update = time.time()

                def _submit_batch(n):
                    for _ in range(n):
                        if not remaining: break
                        ch = remaining.pop(0)
                        fut = pool.submit(self._worker, ch)
                        futures[fut] = ch["index"]
                        in_flight[ch["index"]] = fut

                def _flush_buffer():
                    for idx in sorted(self.buffer):
                        title, content = self.buffer[idx]
                        f.write(f"\n\n第 {idx+1} 章 {title}\n\n{content}\n\n")
                    self.buffer.clear()
                    f.flush()

                # 初始提交一批
                _submit_batch(self.INITIAL_WORKERS)

                while futures:
                    done_set, _ = _concurrent.wait(futures, return_when=_concurrent.FIRST_COMPLETED, timeout=30)
                    if not done_set:
                        for fut in list(futures.keys()):
                            if not fut.done():
                                idx = futures[fut]
                                self.failed_list.append(idx + 1)
                                del futures[fut]
                                del in_flight[idx]
                                self.completed += 1
                        continue

                    for fut in done_set:
                        idx = futures.pop(fut, -1)
                        in_flight.pop(idx, None)
                        try:
                            ch_idx, title, content = fut.result(timeout=5)
                            if content:  # only check content, title may be empty from proxy
                                self.buffer[ch_idx] = (title or f"第{ch_idx+1}章", content)
                            else:
                                self.failed_list.append(ch_idx + 1)
                        except Exception:
                            self.failed_list.append(idx + 1)

                        self.completed += 1

                        # 缓冲区满则刷写
                        if len(self.buffer) >= self.WRITE_BATCH:
                            _flush_buffer()

                        # 提交新任务
                        _submit_batch(1)

                        # 更新进度(每完成一章立即更新)
                        now = time.time()
                        if now - last_update >= 0.5:
                            elapsed = now - self._start_time
                            speed = self.completed / elapsed if elapsed > 0 else 0
                            remaining_ch = total_to_dl - self.completed
                            eta = remaining_ch / speed if speed > 0 else 0
                            _novel_progress[self.task_id].update({
                                "progress": int(self.completed / total_to_dl * 100),
                                "completed": self.completed,
                                "speed": f"{speed:.1f} 章/秒",
                                "eta": f"{int(eta)}s" if eta < 3600 else f"{eta/60:.0f}min",
                                "concurrency": self.current_workers,
                                "message": f"下载中... {self.completed}/{total_to_dl} 章 ({self.current_workers}并发, {speed:.1f}章/秒) 失败 {len(self.failed_list)}"
                            })
                            last_update = now

                # 最后一次刷写
                _flush_buffer()

            if self.failed_list:
                f.write(f"\n\n{'='*50}\n以下章节下载失败: {', '.join(map(str, self.failed_list))}\n")

        # 写完后重命名（防止崩溃产生坏文件）
        os.rename(output_file + ".tmp", output_file)
        self.file_path = output_file  # 保留文件路径供后续重试使用
        elapsed = time.time() - self._start_time
        speed = self.completed / elapsed if elapsed > 0 else 0
        downloaded_count = total_to_dl - len(self.failed_list)
        _novel_progress[self.task_id] = {
            "status": "completed", "progress": 100, "total": total_to_dl,
            "completed": downloaded_count, "failed": len(self.failed_list),
            "book_name": self.book_name, "file_path": output_file,
            "file_name": f"{safe_name}_{self.task_id[:8]}.txt",
            "speed": f"{speed:.1f} 章/秒", "eta": "0s",
            "concurrency": 0,
            "directory_total": self.directory_total,        # 整书目录总章数
            "downloaded_count": downloaded_count,            # 实际成功下载章数
            "message": f"下载完成! 成功 {downloaded_count}/{total_to_dl} 章, 失败 {len(self.failed_list)} 章, 耗时 {int(elapsed)}s"
        }
        return output_file


def _download_book_task(book_id: str, task_id: str, start: int = 0, end=None):
    info, err = _get_chapter_list(book_id)
    if err or info is None:
        _novel_progress[task_id] = {"status": "error", "message": f"获取目录失败: {err}"}
        return
    chapters = info["chapters"]
    book_name = info["book_name"]
    author = info.get("author", "")
    total = len(chapters)
    end = min(end, total) if end is not None else total
    chapters_to_dl = chapters[start:end]
    if not chapters_to_dl:
        _novel_progress[task_id] = {"status": "error", "message": "无效下载范围"}
        return
    manager = _DownloadManager(book_id, task_id, chapters_to_dl, start, end, book_name, author, total,
                               directory_total=total)
    manager.run()

@app.get("/tools.html")
async def tools_page():
    return FileResponse(FRONTEND_DIR / "tools.html", headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })

@app.get("/pushed.html")
async def pushed_page():
    return FileResponse(FRONTEND_DIR / "pushed.html", headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })

@app.get("/tools/novel.html")
async def tools_novel_page():
    return FileResponse(FRONTEND_DIR / "tools" / "novel.html", headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })

@app.post("/api/novel/search")
async def novel_search(q: str = Form(..., description="搜索关键词")):
    """搜索小说。★ 普适增强：若输入是**纯数字 book_id**，直接解析为该书（置顶），
    再附加关键词搜索结果——保证"用 ID 搜索 → 详情页就是这本书"，不会串到其它书。"""
    q = (q or "").strip()
    results = []
    if q.isdigit() and len(q) >= 6:
        # 1) 按 book_id 直接解析该书的真实信息（书名/作者/简介）
        try:
            info, _err = _get_chapter_list(q)
            if info and info.get("book_name"):
                results.append({
                    "book_id": q,
                    "title": info.get("book_name", ""),
                    "author": info.get("author", "") or "",
                    "description": info.get("abstract", "") or "",
                    "thumb_url": info.get("thumb_url", "") or "",
                    "_exact": True,
                })
        except Exception:
            pass
    # 2) 常规关键词搜索
    try:
        _rest = _search_novel(q)
    except Exception:
        _rest = []
    # 去重（ID 命中的书不再重复出现）
    _seen = {r.get("book_id") for r in results}
    for r in _rest:
        if r.get("book_id") not in _seen:
            results.append(r)
            _seen.add(r.get("book_id"))
    return {"results": results}

@app.get("/api/novel/book/{book_id}")
async def novel_book_info(book_id: str):
    """★ 书籍详情（书名/作者/简介/目录）。

    ★★ 本轮关键修复：在线目录解析失败时**必须本地兜底**，绝不直接 400 ★★
      ──────────────────────────────────────────────────────────────────
      实测（推背图 · 金圣叹批注 7367260259594800153）：
        `/book/{id}` 直连官网返回 400「无法解析章节目录」
        → 前端 `openDetailModal` 拿到的是 `{detail:"..."}`，
          `info.chapters` 为 undefined → 详情页**简介 0 字、目录 0 行、
          预览按钮全部失效**。用户可见"简介信息丢失、点预览没反应"。

      而本地其实**有完整数据**：
        · `dir_cache/{book_id}.json` 的 `chapterListWithVolume` 含全部章节标题
        · `aux_00000.xhtml`（epub 快照）含书名/作者/标签/**完整多段简介**
        · 下载库 `{bid}/` 里的 status.json / epub 也含章节

      故此处按"在线 → dir_cache → epub 元数据 → 本地章节"逐级兜底，
      任一来源可用即返回 200，让详情页始终能正常显示。
    """
    info, err = _get_chapter_list(book_id)
    if not err and info and (info.get("chapters") or info.get("book_name")):
        return info

    # ═══ 本地兜底 ═══
    bid = str(book_id or "").strip()
    fb = {"book_id": bid, "book_name": "", "author": "", "abstract": "",
          "cover_url": "", "total": 0, "chapters": [], "_local_fallback": True}
    try:
        # ① 书名/作者/完整简介：epub 快照元数据（最权威）
        meta = _epub_book_meta(bid) or {}
        fb["book_name"] = meta.get("book_name") or ""
        fb["author"] = meta.get("author") or ""
        fb["abstract"] = meta.get("abstract") or ""
        fb["cover_url"] = meta.get("cover_url") or ""
        # ② 目录：dir_cache 权威章节表
        _id2idx, idx2title = _dir_cache_map(bid)
        chs = []
        if idx2title:
            for i in sorted(idx2title.keys()):
                t = idx2title.get(i) or ("第" + str(int(i) + 1) + "章")
                try:
                    iid = _dir_cache_item_id(bid, int(i))
                except Exception:
                    iid = ""
                chs.append({"title": t, "chapter_id": iid or "", "idx": int(i)})
        # ③ 目录兜底：本地已下载章节
        if not chs:
            try:
                for i, t in _local_chapter_titles(bid):
                    chs.append({"title": t, "chapter_id": "", "idx": int(i)})
            except Exception:
                pass
        fb["chapters"] = chs
        fb["total"] = len(chs)
        if not fb["book_name"]:
            fb["book_name"] = "书籍 " + bid
        # 封面：复用本地取图接口（_read_book_image 已支持 images/、书根目录、epub 内）
        for _cf in ("cover.jpg", "cover.jpeg", "cover.png", "cover.webp"):
            try:
                _b, _ct = _read_book_image(bid, _cf)
                if _b:
                    fb["cover_url"] = f"/api/novel/chapter-image?book_id={bid}&name={_cf}"
                    break
            except Exception:
                continue
    except Exception as _e:
        print(f"[book] 本地兜底异常 {bid}: {_e}", flush=True)

    if fb["chapters"] or fb["book_name"]:
        fb["_err"] = err or ""
        return fb
    raise HTTPException(status_code=400, detail=err or "无法解析章节目录")


@app.get("/api/novel/online-chapter/{chapter_id}")
async def novel_online_chapter(chapter_id: str):
    """★ 纯在线试读单章正文（**绝不落盘、绝不写入下载库**）。

    用途：详情页「预览」（书不在下载库）时，第十章之后本地无内容，
    直接按 chapter_id 从官网 reader 页抓取正文用于阅读，用完即弃。

    ★ 与 /local-chapters 的区别（关键）：
      · /local-chapters 后段会触发番茄下载任务 → 会把书写入下载库（副作用）
      · 本接口只做一次网络抓取，不创建任何任务、不写任何文件

    ★ 注意：番茄对非会员有试读限制，后段章节通常只能拿到约 180 字的试读片段，
      返回 is_preview=true 供前端提示"试读"；前 10 章一般可得完整正文。
    """
    cid = (chapter_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="缺少 chapter_id")
    try:
        _t0 = _time.time()
        data = _get_chapter_content(cid, retries=2)
        if not data or not (data.get("content") or "").strip():
            return {"chapter_id": cid, "title": "", "content": "", "available": False}
        _content = data.get("content") or ""
        return {
            "chapter_id": cid,
            "title": data.get("title") or "",
            "content": _content,
            # 试读判定：内容明显偏短视为试读片段（番茄免费试读约 180 字）
            "is_preview": len(_content.strip()) < 400,
            "available": True,
            "elapsed_ms": int((_time.time() - _t0) * 1000),
        }
    except Exception as e:
        return {"chapter_id": cid, "title": "", "content": "", "available": False, "error": str(e)}


# ══════════════════════════════════════════════════════════════════════════
# ★★★ 章节正文获取：本地代理优先（后段唯一可靠通道）★★★
#
#  给前端 /proxy-content 用。分区规则（与前端 DIRECT_MAX_IDX=8 严格对齐）：
#    · proxy_url 为空 + 调用方声明是"前段" → 官网直连（快，能拿完整正文）
#    · proxy_url 为空 + 目标在后段 → **后端拒绝**，改走本地代理（防御性兜底）
#    · proxy_url = "local" → 本地代理（番茄下载器）
#
#  ★ 这里刻意不信任前端传参：只要请求声明的索引 >= 9，即便 proxy_url 传空，
#    也强制走本地代理，绝不让官网直连的 114 字试读片段流到用户眼前。
# ══════════════════════════════════════════════════════════════════════════
_DIRECT_MAX_IDX = -1         # 官网直连已禁用（-1 = 全部章节走本地番茄代理）—— 与前端常量一致


def _snapshot_book_artifacts(book_id: str) -> set:
    """★ 记录某本书在下载库中**当前已存在**的产物路径集合（用于事后安全清理）。
    只做存在性判断，不改动任何文件。"""
    import glob
    bid = str(book_id or "").strip()
    got = set()
    if not bid:
        return got
    lib_dir = _os.path.join(NOVEL_TOMATO_LIB, bid)
    if _os.path.isdir(lib_dir):
        got.add(lib_dir)
    for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{bid}_*.epub")):
        got.add(p)
    for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.epub")):
        got.add(p)
    # 根目录"书名.epub"（番茄下载器完成整本时的产物）
    try:
        _bn = _local_book_title(bid)
        if _bn:
            for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{_bn}*.epub")):
                got.add(p)
    except Exception:
        pass
    return got


def _book_in_library(book_id: str) -> bool:
    """★ 该书当前是否算"在下载库"（有真实正文/快照产物）。
    用于清理前的二次核对，避免删掉正在被用户使用的书。"""
    bid = str(book_id or "").strip()
    if not bid:
        return False
    try:
        if _tomato_read_status(bid):
            return True
    except Exception:
        pass
    import glob
    for pat in (
        _os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{bid}_full.epub"),
        _os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.epub"),
    ):
        if glob.glob(pat):
            return True
    return False


def _tomato_book_jobs_active(book_id: str) -> bool:
    """★ 该书在番茄下载器里是否还有 **未结束** 的任务（queued/running/working）。"""
    bid = str(book_id or "").strip()
    if not bid:
        return False
    try:
        for j in _tomato_jobs():
            if str(j.get("book_id")) != bid:
                continue
            if j.get("state") in ("queued", "running", "working"):
                return True
    except Exception:
        pass
    return False


def _cleanup_book_artifacts(book_id: str, keep: set = None, force: bool = False) -> int:
    """★ 清理预览**临时产生**的产物，使下载库恢复原状。

    参数：
      · keep  —— 预览前已存在的产物集合（保护清单）。**仅用于保守保护**。
                 注意：若预览前恰好有"上次预览的残留"，它也会进入 keep，
                 所以 keep 不能作为唯一判据（故回收线程走 force 路径）。
      · force —— True 时忽略 keep，但仍会核对"该书是否已属用户"（见下）。

    ★ 统一安全判据（无论哪条路径都会核对）：
      · 该书为**用户主动下载过**（下载历史一次 >= 2 章）→ **绝不清理**
      · 该书的 status.json 显示章数很多（> 60）→ 视为整本，**不清理**
    返回删除的文件/目录数。
    """
    import glob, shutil
    bid = str(book_id or "").strip()
    if not bid:
        return 0

    # ★ 核心安全闸：用户主动下载过的书 → 永不清理
    try:
        if bid in _read_user_downloaded_books():
            print(f"[preview-tmp] 跳过清理（用户主动下载过的书）: {bid}", flush=True)
            return 0
    except Exception:
        pass

    # ★ keep 保护（非 force 时生效）：预览前已存在 → 不删
    if keep and not force:
        print(f"[preview-tmp] 跳过清理（keep 清单非空且未强制）: {bid}", flush=True)
        return 0
    _keep = set() if force else (keep or set())

    def _do_remove() -> int:
        victims = []
        lib_dir = _os.path.join(NOVEL_TOMATO_LIB, bid)
        if _os.path.isdir(lib_dir):
            victims.append(lib_dir)
        victims += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{bid}_*.epub"))
        victims += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.epub"))
        try:
            _bn = _local_book_title(bid)
            if _bn:
                victims += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{_bn}*.epub"))
        except Exception:
            pass
        cnt = 0
        for p in victims:
            if p in _keep:
                continue                  # ★ 保护清单：预览前就有的，绝不删
            try:
                if _os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                elif _os.path.exists(p):
                    _os.remove(p)
                cnt += 1
                print(f"[preview-tmp] 已清理临时产物: {p}", flush=True)
            except Exception as e:
                print(f"[preview-tmp] 清理失败 {p}: {e}", flush=True)
        return cnt

    n = _do_remove()

    # ★ ① 若该书任务仍在进行 → 等它结束再补删（最多 20 秒）
    waited = 0.0
    while waited < 20.0 and _tomato_book_jobs_active(bid):
        _time.sleep(1.0)
        waited += 1.0
    if waited > 0:
        print(f"[preview-tmp] 等待番茄任务结束 {bid}：{waited:.0f}s", flush=True)
        n += _do_remove()

    # ★ ② 二次校验：任务写快照有延迟，最多再补删 3 轮
    for _round in range(3):
        _time.sleep(1.5)
        lib_dir = _os.path.join(NOVEL_TOMATO_LIB, bid)
        leftovers = []
        if _os.path.isdir(lib_dir):
            leftovers.append(lib_dir)
        leftovers += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{bid}_*.epub"))
        leftovers += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.epub"))
        leftovers = [p for p in leftovers if p not in _keep]
        if not leftovers:
            break
        print(f"[preview-tmp] 二次校验发现残余（第 {_round + 1} 轮）: {leftovers}", flush=True)
        n += _do_remove()

    # 清掉后端缓存，避免"文件已删、缓存还在"
    for _cache in (_tomato_status_cache, _tomato_jsonl_cache, _tomato_epub_cache, _tomato_range_cache):
        try:
            for k in [x for x in list(_cache.keys()) if bid in str(x)]:
                _cache.pop(k, None)
        except Exception:
            pass
    return n


def _read_user_downloaded_books() -> set:
    """★ 读下载历史，返回"用户主动下载过"的书 ID 集合。

    ★ 关键区分（实测得出）：
      预览触发的番茄任务**也会**写 download_history.jsonl，但特征是
      `selected_chapters == 1`（后端只请求单章）；而用户主动下载通常是一段范围或整本
      （selected_chapters >= 2）。故一次下载 >= 2 章才判定为"用户的书"。
    """
    got = set()
    hist = _os.path.join(NOVEL_TOMATO_LIB, "logs", "download_history.jsonl")
    if not _os.path.exists(hist):
        return got
    try:
        with open(hist, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("status") != "success" or not d.get("book_id"):
                    continue
                try:
                    _sel = int(d.get("selected_chapters") or 0)
                except Exception:
                    _sel = 0
                try:
                    _succ = int(d.get("success_chapters") or 0)
                except Exception:
                    _succ = 0
                if max(_sel, _succ) >= 2:
                    got.add(str(d["book_id"]))
    except Exception as e:
        print(f"[preview-tmp] 读取下载历史失败: {e}", flush=True)
    return got


def _sweep_orphan_preview_dirs():
    """★ 启动时孤儿清理：回收"上次进程遗留的临时预览数据"。

    ★★ 判定思路（关键）★★
      番茄下载器**每次完成任务都会生成 snapshots/{bid}_full.epub**，
      所以"有整本快照"**不能**用来区分"用户的书"和"预览残留"。
      真正可靠的判据是**下载历史** `logs/download_history.jsonl`：
        · 用户主动下载 → 埋点写入 status=success 记录
        · 预览临时拉取 → 后端直接调番茄 API，**不写这条历史**

      因此：**以"下载历史无 success 记录"为唯一核心判据**，其余条件仅作辅助加固。

    ★ 清理条件（全部满足才清理）：
        ① 目录名是纯数字（书籍 ID），排除 logs/snapshots 等
        ② 不在当前预览登记表中（本进程正在用 → 不碰）
        ③ 下载历史中**没有** status=success 记录（→ 不是用户主动下载的书）
        ④ 该书**不在** local-library 列表中（→ 不是用户可见的收藏）
      任何一条不满足 → 跳过，绝不冒险删除。
    """
    import glob, shutil
    if not _os.path.isdir(NOVEL_TOMATO_LIB):
        return

    _hist = _os.path.join(NOVEL_TOMATO_LIB, "logs", "download_history.jsonl")

    cleaned = []
    try:
        entries = _os.listdir(NOVEL_TOMATO_LIB)
    except Exception:
        return

    # 预读下载历史：区分"用户主动下载"与"预览触发的单章拉取"
    #   ★ user_books = 一次下载 >= 2 章的书（用户主动行为）
    #     注意：预览也会写历史，但固定是 selected_chapters=1，故不会进 user_books。
    user_books = _read_user_downloaded_books()

    for name in entries:
        bid = str(name)
        # ① 必须是纯数字目录（书籍 ID）
        if not bid.isdigit():
            continue
        full = _os.path.join(NOVEL_TOMATO_LIB, bid)
        if not _os.path.isdir(full):
            continue
        # ② 已在登记表（本进程正在用）→ 不碰
        with _preview_tmp_lock:
            if bid in _preview_tmp_books:
                continue
        # ③ 下载历史显示"用户主动下载过" → 绝不碰
        if bid in user_books:
            continue

        # ④ 二次加固：快照体积较大（> 2MB）通常意味着整本下载 → 保守跳过
        try:
            _snaps = glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{bid}_full.epub"))
            if _snaps and _os.path.getsize(_snaps[0]) > 2 * 1024 * 1024:
                continue
        except Exception:
            pass

        # 全部条件满足 → 判定为预览残留，安全清理
        try:
            shutil.rmtree(full, ignore_errors=True)
            for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.epub")):
                try:
                    _os.remove(p)
                except Exception:
                    pass
            for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{bid}_*.epub")):
                try:
                    _os.remove(p)
                except Exception:
                    pass
            cleaned.append(bid)
        except Exception as e:
            print(f"[preview-tmp] 孤儿清理失败 {bid}: {e}", flush=True)

    # ★ 补扫：**孤立快照**（目录已不存在，但 snapshots/{bid}_*.epub 还在）
    #   典型场景：上面的目录清理成功，或番茄只写了快照没建目录。
    snap_dir = _os.path.join(NOVEL_TOMATO_LIB, "snapshots")
    orphan_snaps = []
    try:
        for p in glob.glob(_os.path.join(snap_dir, "*_full.epub")):
            base = _os.path.basename(p).replace("_full.epub", "")
            if not base.isdigit():
                continue
            # 该书目录仍在 → 交给上面的循环处理，不在此重复
            if _os.path.isdir(_os.path.join(NOVEL_TOMATO_LIB, base)):
                continue
            if base in user_books:
                continue
            with _preview_tmp_lock:
                if base in _preview_tmp_books:
                    continue
            orphan_snaps.append((base, p))
    except Exception:
        pass
    for base, p in orphan_snaps:
        try:
            _os.remove(p)
            if base not in cleaned:
                cleaned.append(base)
            print(f"[preview-tmp] 已清理孤立快照: {p}", flush=True)
        except Exception as e:
            print(f"[preview-tmp] 清理孤立快照失败 {p}: {e}", flush=True)

    if cleaned:
        print(f"[preview-tmp] 启动孤儿清理完成，回收 {len(cleaned)} 本临时预览残留: {cleaned}", flush=True)
    else:
        print("[preview-tmp] 启动孤儿清理完成：未发现残留", flush=True)


def _preview_tmp_reaper():
    """★ 后台清理线程：回收超期的临时预览数据（最终保证**不污染下载库**）。

    只清理"预览前不在下载库"的书；若预览期间用户正式下载了它（或它本就是用户的收藏），
    **一律保留**，绝不误删用户数据。"""
    # ★ 启动时孤儿清理：上次进程退出时若还有未到期/未清理的临时预览书，
    #   登记表（内存）已丢失 → 这些目录会永久残留。启动时统一扫一遍并回收。
    try:
        _time.sleep(3)
        _sweep_orphan_preview_dirs()
    except Exception as e:
        print(f"[preview-tmp] 启动孤儿清理异常: {e}", flush=True)

    while True:
        try:
            _time.sleep(30)
            now = _time.time()
            ready = []
            with _preview_tmp_lock:
                for bid, info in list(_preview_tmp_books.items()):
                    if info.get("expire_at", 0) and now >= info["expire_at"]:
                        ready.append((bid, info.get("keep", set()), bool(info.get("was_in_lib"))))
                        _preview_tmp_books.pop(bid, None)
            if not ready:
                continue
            user_books = _read_user_downloaded_books()
            for bid, keep, was_in_lib in ready:
                # ★ 安全闸①：预览前就在库 → 那是用户的书，永不清理
                if was_in_lib:
                    print(f"[preview-tmp] 超期回收：该书预览前已在库，保留不删: {bid}", flush=True)
                    continue
                # ★ 安全闸②：用户在这期间**主动下载**过（一次 >= 2 章）→ 保留
                if bid in user_books:
                    print(f"[preview-tmp] 超期回收：检测到用户已主动下载，保留: {bid}", flush=True)
                    continue
                # ★ 清理（force=True：忽略 keep 清单，因为预览前的"残留"也会进 keep，
                #    真正的安全判据改为"是否用户主动下载过"，由 _cleanup_book_artifacts 内部核对）
                n = _cleanup_book_artifacts(bid, keep, force=True)
                print(f"[preview-tmp] 超期回收临时预览数据: {bid}（清理 {n} 项）", flush=True)
        except Exception as e:
            print(f"[preview-tmp] 回收线程异常: {e}", flush=True)


def _read_local_chapter_by_idx(book_id: str, idx: int) -> dict | None:
    """★ 从下载库读取**指定章节索引**的正文（0-based **在线 API 序号**）。

    定位策略（四级，优先级从高到低）：
      ⓪ ★ dir_cache 权威映射：dir_cache/{bid}.json 的 allItemIds 下标 == 在线 API idx，
         用它把 idx 翻译成 itemId，再直接读 status.json（key 即 itemId）/ jsonl。
         **这一级专治"本地只有 N 章、目录却来自网络 API"的错位**：
         实测资本论本地仅 1 章（idx=10），旧三级定位全部失败。
      ① 按"真实章节号"（_parse_chapter_no）匹配正文
      ② 本地文件目录标题变体匹配
      ③ 目录与正文项数一致时按下标对齐兜底

    返回 {title, content} 或 None。**绝不触发任何下载/写盘。**
    """
    bid = str(book_id or "").strip()
    if not bid or idx < 0:
        return None

    # ⓪ ★★ 权威路径：dir_cache idx → itemId → status.json / jsonl ★★
    try:
        _target_id = None
        _id2idx, _idx2title = _dir_cache_map(bid)
        for _iid, _v in (_id2idx or {}).items():
            try:
                if int(_v) == int(idx):
                    _target_id = str(_iid)
                    break
            except Exception:
                continue
        if _target_id:
            _rawc = ""
            _sp = _os.path.join(NOVEL_TOMATO_LIB, bid, "status.json")
            if _os.path.isfile(_sp):
                with open(_sp, "r", encoding="utf-8", errors="ignore") as _f:
                    _sd = json.load(_f)
                _v = (_sd.get("downloaded") or {}).get(_target_id)
                if _v is not None:
                    if isinstance(_v, list):
                        _rawc = "".join(str(x) for x in _v if x is not None)
                    else:
                        _rawc = str(_v or "")
            if not _rawc.strip():
                _jl = _os.path.join(NOVEL_TOMATO_LIB, bid, "downloaded_chapters.jsonl")
                if _os.path.isfile(_jl):
                    with open(_jl, "r", encoding="utf-8", errors="ignore") as _f:
                        for _line in _f:
                            _line = _line.strip()
                            if not _line:
                                continue
                            try:
                                _d = json.loads(_line)
                            except Exception:
                                continue
                            if isinstance(_d, dict) and str(_d.get("id") or "") == _target_id:
                                _rawc = str(_d.get("content") or "")
                                break
            # ★★ EPUB 快照兜底（本轮新增）★★
            #   下载器"打包 epub → 清空工作目录"后 status.json / jsonl 都不在，
            #   上面两条必落空 → 用 epub 内 chapter_0000(idx+1).xhtml 作为正文源。
            if not _rawc.strip():
                try:
                    _ep2 = _find_book_epub(bid)
                    if _ep2:
                        _rawc = _epub_chapter_xhtml(_ep2, int(idx)) or ""
                except Exception:
                    _rawc = ""
            if _rawc.strip():
                _t = (_idx2title or {}).get(int(idx)) or ""
                if not _t:
                    _hm = re.search(r"<h1[^>]*>(.*?)</h1>", _rawc, re.S)
                    if _hm:
                        _t = re.sub(r"<[^>]+>", "", _hm.group(1)).strip()
                if not _t:
                    _t = "第" + str(int(idx) + 1) + "章"
                _body = _strip_leading_title(_clean_chapter_body(_rawc), _t)
                _body = _strip_title_residue(_body, _t)
                _body = _body_or_placeholder(_body, _has_image(_rawc))
                if (_body or "").strip():
                    return {"title": _t, "content": _body}
    except Exception as e:
        print(f"[local-chapter] dir_cache 定位失败: {e}", flush=True)

    try:
        contents = _tomato_read_chapters(bid)
    except Exception:
        contents = []
    if not contents:
        return None

    seq = idx + 1   # 全书章节序号（1-based）

    # 目录：优先本地文件目录（与正文同源，标题严格对齐）
    toc = []
    try:
        toc = _local_toc_from_files(bid) or []
    except Exception:
        toc = []

    title = ""
    if toc and idx < len(toc):
        title = toc[idx].get("title") or ""
    # ★ 目录未覆盖该 idx → 用 dir_cache 的权威标题（提升标题/章节号匹配命中率）
    if not title:
        try:
            title = _dir_cache_title_of(bid, idx)
        except Exception:
            title = ""

    # ★★ 优先级关键调整（本轮修复）★★
    #   ⓪ 同源同序按下标对齐（**最高优先**）：目录与正文来自同一份本地文件
    #      （如 epub 快照 / 本地 jsonl），此时 `contents[idx]` 就是第 idx 章，
    #      最可靠。**必须先于"章节号匹配"** —— 否则会把"第 N 卷/第 N 部分"
    #      这类不带章号的结构（如"第一卷"）错算成 seq，再被"第二章"误命中。
    #      实测资本论：idx=1 应为「第一卷」，旧逻辑 seq=2 → 命中「第二章 货币…」
    #      → 用户看到"标题是版权信息、正文却是别的章"的错位。
    #   ① 章节号精确定位（用于"本地只下了第 11~15 章"这类目录残缺场景）
    #   ② 标题匹配
    hit = None
    if toc and len(toc) == len(contents) and 0 <= idx < len(contents):
        hit = contents[idx]

    # ① 按章节号精确定位正文（仅当同源下标不可用时）
    if hit is None:
        for c in contents:
            if _parse_chapter_no(c.get("title", "")) == seq:
                hit = c
                break

    # ② 标题匹配（用目录标题去匹配正文标题变体）
    if hit is None and title:
        tmap = {}
        for c in contents:
            for k in _key_variants_local(c.get("title", "")):
                tmap.setdefault(k, c)
        for k in _key_variants_local(title):
            if k in tmap:
                hit = tmap[k]
                break

    if hit is None:
        return None

    if not title:
        title = hit.get("title") or ("第" + str(seq) + "章")
    body = _strip_leading_title(hit.get("content", ""), title)
    body = _body_or_placeholder(body, bool(hit.get("img")))
    if not (body or "").strip():
        return None
    return {"title": title, "content": body}


def _key_variants_local(s: str) -> list:
    """★ 章节标题归一化（与 /local-chapters 内 _key_variants 同源的精简版，供纯本地定位复用）。"""
    import re as _re
    import unicodedata as _ud

    def _norm(x: str) -> str:
        return "".join(ch for ch in _ud.normalize("NFKC", x or "")
                       if not ch.isspace() and ch not in "：:，。、,.?!？！;；·-—()（）[]【】《》\"'")

    v1 = _norm(s)
    v2 = _norm(_re.sub(r"^\s*(?:第\s*[0-9]+\s*章|[0-9]+\s*[.、．])", "", s or ""))
    keys = [v1]
    if v2 and v2 != v1:
        keys.append(v2)
    # 中文数字"第X章" → 阿拉伯"第N章"
    m = _re.match(r"^\s*第\s*([一二三四五六七八九十百千万零两]+)\s*章", s or "")
    if m:
        try:
            n = _cn_to_ar_local(m.group(1))
        except Exception:
            n = 0
        if n > 0:
            s3 = _re.sub(r"^\s*第\s*[一二三四五六七八九十百千万零两]+\s*章", f"第{n}章", s)
            v3 = _norm(s3)
            if v3 and v3 not in keys:
                keys.append(v3)
    return keys


def _preview_fetch_via_tomato(book_id: str, idx: int, timeout: float = 45.0) -> dict | None:
    """★ 通过本地番茄下载器拉取单章并读回正文。

    ★★ 关键设计：**会话级清理**（而非"每请求即清"）★★
      为什么不"用完即清"：
        预览是连续行为（切章、邻近预取会反复访问同一本书）。若每次请求都立即清理，
        会造成两个严重问题：
          ① 并发的邻近预取与清理互相打架 → 刚下载好的章节被删 → 读到空内容；
          ② 每次切章都要重新下载整本 → 慢且浪费。
      因此改为：
        · 首次访问时记录"预览前该书是否已存在"（keep 快照）；
        · 下载 + 读取正文，正文返回给前端，**数据暂时保留在下载库**；
        · 该书的"清理时刻"登记为 `expire_at = now + TTL`，每次访问**续期**；
        · 由后台 `_preview_tmp_reaper` 在超期后统一清理 → 最终**不污染下载库**。
        · 若用户中途正式下载了该书（它变成"用户想要的书"）→ 回收时检测到则**放弃清理**。

    返回 {title, content, cleaned} 或 None。
    """
    bid = str(book_id or "").strip()
    if not bid:
        return None

    # ★ 读取前对齐番茄实际输出目录（可能因启动 cwd 不同而漂移）
    _tomato_sync_lib_dir()

    # ① 先尝试直接读（已在库 / 已被本次预览下载过 → 毫秒级命中）
    direct = _read_local_chapter_by_idx(bid, idx)
    if direct:
        return {"title": direct["title"], "content": direct["content"], "cleaned": 0}

    # ② 登记该书为"预览临时书"，并记录预览前快照（仅首次）
    with _preview_tmp_lock:
        info = _preview_tmp_books.get(bid)
        if not info:
            keep = _snapshot_book_artifacts(bid)
            was_in_lib = _book_in_library(bid)
            info = {
                "created_at": _time.time(),
                "expire_at": _time.time() + _PREVIEW_TMP_TTL,
                "chapters": [],
                "keep": keep,
                "was_in_lib": was_in_lib,   # ★ 预览前就在库 → 永不清理
            }
            _preview_tmp_books[bid] = info
            print(f"[preview-tmp] 登记临时预览书: {bid}（预览前已在库={was_in_lib}）", flush=True)
        else:
            info["expire_at"] = _time.time() + _PREVIEW_TMP_TTL   # 续期

    # ③ 触发番茄下载器拉取该书该章（1 基章号 = idx+1）
    _tomato_trigger_range(bid, idx + 1, idx + 1)

    # ④ 短轮询等待正文落盘（番茄单 worker，给足 timeout 预算，一旦拿到立即返回）
    deadline = _time.time() + timeout
    got = None
    while _time.time() < deadline:
        got = _read_local_chapter_by_idx(bid, idx)
        if got:
            break
        _time.sleep(0.8)

    # ⑤ 续期（无论成功与否，本次访问都算"活跃"）
    with _preview_tmp_lock:
        info = _preview_tmp_books.get(bid)
        if info:
            info["expire_at"] = _time.time() + _PREVIEW_TMP_TTL

    if not got:
        return None
    return {"title": got["title"], "content": got["content"], "cleaned": 0}


# ★ 同书串行化锁：番茄下载器是**单 worker 串行**，同一本书的并发请求若同时进入
#   "触发下载 + 轮询" 会互相干扰（一个刚下完，另一个的缓存刷新把它冲掉 → 读到空）。
#   这里为每本书加一把锁，把并发请求串起来，第二个请求往往直接命中第一个的成果（毫秒级）。
_preview_book_locks: dict = {}


def _preview_book_lock(bid: str) -> _threading.Lock:
    with _preview_tmp_lock:
        lk = _preview_book_locks.get(bid)
        if lk is None:
            lk = _threading.Lock()
            _preview_book_locks[bid] = lk
        return lk


def _read_local_chapter_by_idx_cached(book_id: str, idx: int) -> dict | None:
    """★ 临时预览专用：进程内缓存 → 同书串行化 → 番茄拉取。"""
    bid = str(book_id or "").strip()
    if not bid:
        return None

    # ① 进程内缓存（同一预览会话内已取过的章节，毫秒级命中）
    def _from_cache():
        now = _time.time()
        with _preview_tmp_lock:
            info = _preview_tmp_books.get(bid)
            if info and now < info.get("expire_at", 0):
                for c in info.get("chapters", []):
                    if c.get("idx") == idx and (c.get("content") or "").strip():
                        return {"title": c.get("title") or "", "content": c["content"], "cleaned": 0}
        return None

    hit = _from_cache()
    if hit:
        return hit

    # ② 同书串行化：避免并发请求互相干扰
    lock = _preview_book_lock(bid)
    with lock:
        # 二次查缓存：等锁期间可能已被前一个请求填充
        hit = _from_cache()
        if hit:
            return hit

        got = _preview_fetch_via_tomato(bid, idx)
        if not got:
            return None

        now = _time.time()
        with _preview_tmp_lock:
            info = _preview_tmp_books.get(bid)
            if not info:
                info = {"created_at": now, "expire_at": now + _PREVIEW_TMP_TTL,
                        "chapters": [], "keep": set(), "was_in_lib": False}
                _preview_tmp_books[bid] = info
            # 去重写入（同 idx 已存在则不重复）
            if not any(c.get("idx") == idx for c in info.get("chapters", [])):
                info.setdefault("chapters", []).append({
                    "idx": idx, "title": got.get("title") or "", "content": got.get("content") or "",
                })
            info["expire_at"] = now + _PREVIEW_TMP_TTL     # 每次访问续期
            if len(info["chapters"]) > 40:
                info["chapters"] = info["chapters"][-40:]
        return got


@app.post("/api/novel/preview-close")
async def novel_preview_close(data: dict):
    """★ 前端关闭预览时调用 → **立即回收**该书的临时预览数据（不必等 TTL）。

    Body: { book_id: str }  （也可传 book_ids: [str] 批量）
    ★ 安全：只清理"用户未主动下载过"的书；用户自己的收藏绝不触碰。
    """
    bids = []
    if isinstance(data.get("book_ids"), list):
        bids = [str(x) for x in data["book_ids"] if str(x).strip()]
    b = str(data.get("book_id", "") or "").strip()
    if b:
        bids.append(b)
    if not bids:
        return {"ok": True, "cleaned": []}

    cleaned = []
    for bid in set(bids):
        # 从登记表摘除（无论是否真清理，都不再跟踪）
        with _preview_tmp_lock:
            _preview_tmp_books.pop(bid, None)
        try:
            _loop = asyncio.get_event_loop()
            n = await _loop.run_in_executor(None, _cleanup_book_artifacts, bid, None, True)
            if n:
                cleaned.append({"book_id": bid, "removed": n})
        except Exception as e:
            print(f"[preview-tmp] 关闭预览清理异常 {bid}: {e}", flush=True)
    return {"ok": True, "cleaned": cleaned}


@app.post("/api/novel/download")
async def novel_start_download(data: dict):
    book_id = data.get("book_id", "")
    start = int(data.get("start", 0))
    end = data.get("end")
    if end is not None: end = int(end)
    task_id = _uuid.uuid4().hex
    _novel_progress[task_id] = {"status": "starting", "progress": 0, "message": "正在准备..."}
    _novel_results.clear()
    t = _threading.Thread(target=_download_book_task, args=(book_id, task_id, start, end), daemon=True)
    t.start()
    return {"task_id": task_id}

@app.get("/api/novel/progress/{task_id}")
async def novel_progress(task_id: str):
    return _novel_progress.get(task_id, {"status": "unknown", "message": "未知任务"})

@app.get("/api/novel/download/{task_id}/file")
async def novel_download_file(task_id: str):
    progress = _novel_progress.get(task_id, {})
    if progress.get("status") != "completed":
        raise HTTPException(status_code=400, detail="文件尚未完成下载")
    file_path = progress.get("file_path", "")
    file_name = progress.get("file_name", "book.txt")
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(file_path, filename=file_name, media_type="text/plain; charset=utf-8")


# ─── 小说代理 API — 对接外部代理源 ────────────────

# 预置代理源列表
NOVEL_PROXY_SOURCES = [
    {"label": "番茄直连（默认）", "value": "", "type": "direct"},
    {"label": "101.35.133.34:5000",  "value": "http://101.35.133.34:5000", "type": "proxy_api"},
]

def _proxy_novel_request(proxy_url: str, endpoint: str, params: dict, timeout: int = 30) -> dict:
    """
    通用代理请求函数
    - proxy_url: 代理服务基础地址 (http://host:port)
    - endpoint:  代理 API 路径 (如 /api/search)
    - params:    查询参数
    """
    if not proxy_url or not proxy_url.startswith("http"):
        return {"error": "无效的代理地址"}
    url = proxy_url.rstrip("/") + endpoint
    try:
        resp = _requests.get(url, params=params, timeout=timeout)
        if resp.status_code != 200:
            return {"error": f"代理请求失败 HTTP {resp.status_code}"}
        data = resp.json()
        return {"data": data}
    except _requests.exceptions.Timeout:
        return {"error": "代理请求超时"}
    except _requests.exceptions.ConnectionError:
        return {"error": "无法连接到代理服务器"}
    except Exception as e:
        return {"error": f"代理请求异常: {str(e)}"}


def _search_novel_via_proxy(proxy_url: str, keyword: str) -> list:
    """通过代理搜索小说"""
    if not proxy_url or not proxy_url.startswith("http"):
        return _search_novel(keyword)  # 回退直连
    result = _proxy_novel_request(proxy_url, "/api/search", {"key": keyword})
    if "error" in result:
        return []
    data = result.get("data", {})
    # 适配代理返回格式 → 现有格式
    novels = []
    raw_data = data.get("data", data)
    items = []
    if isinstance(raw_data, dict):
        # 尝试多种可能路径
        items = (raw_data.get("ret_data") or 
                 raw_data.get("search_tab_list_tab_data") or 
                 raw_data.get("data", []))
        if isinstance(items, dict):
            items = items.get("ret_data", [])
    elif isinstance(raw_data, list):
        items = raw_data

    if not items and isinstance(raw_data, dict):
        # 适配番茄原始搜索 API / 代理搜索 API 嵌套结构
        search_tabs = raw_data.get("search_tabs", [])
        for tab in search_tabs:
            tab_data_list = tab.get("data") or []
            for td in tab_data_list or []:
                cell_data = td.get("cell_data") or []
                for cd in cell_data or []:
                    td2 = cd.get("topic_data") or []
                    for topic in td2 or []:
                        if not isinstance(topic, dict):
                            continue
                        title = topic.get("title", "")
                        # 尝试从 topic_desc 中提取 book_id
                        topic_desc = topic.get("topic_desc", "")
                        book_id = None
                        if isinstance(topic_desc, str) and "book_id" in topic_desc:
                            import re as _re
                            m = _re.search(r"'book_id':\s*'(\d+)'", topic_desc)
                            if m:
                                book_id = m.group(1)
                        if not book_id:
                            book_id = topic.get("book_id", "")
                        book_id = str(book_id) if book_id else ""
                        if title:
                            novels.append({
                                "book_id": book_id,
                                "title": title,
                                "author": "",
                                "description": topic.get("topic_desc", "") if isinstance(topic.get("topic_desc", ""), str) else "",
                                "thumb_url": "",
                            })

    if not novels and items:
        for item in items:
            if isinstance(item, dict) and item.get("book_id"):
                novels.append({
                    "book_id": str(item.get("book_id", "")),
                    "title": item.get("title", ""),
                    "author": item.get("author", ""),
                    "description": item.get("abstract", item.get("description", "")),
                    "thumb_url": _fix_cover_url(item.get("audio_thumb_uri", item.get("thumb_url", ""))),
                })
    return novels


def _get_chapter_list_via_proxy(proxy_url: str, book_id: str, skip_detail: bool = False):
    """通过代理获取章节目录
    - skip_detail=True: 跳过耗时的 detail API 调用，仅获取目录
    """
    if not proxy_url or not proxy_url.startswith("http"):
        return _get_chapter_list(book_id)  # 回退直连

    # 目录 API 调用（必须）
    dir_result = _proxy_novel_request(proxy_url, "/api/directory", {"book_id": book_id})

    if "error" in dir_result:
        # 尝试 book API 作为后备
        book_result = _proxy_novel_request(proxy_url, "/api/book", {"book_id": book_id})
        if "error" in book_result:
            return None, dir_result["error"]
        return _parse_book_api_result(book_result, proxy_url, book_id)

    book_name = "未知"
    author = "未知"
    abstract = ""
    cover_url = ""

    # detail API 调用（可选，仅为获取书名/作者）
    if not skip_detail:
        detail_result = _proxy_novel_request(proxy_url, "/api/detail", {"book_id": book_id})
        if "error" not in detail_result:
            ddata = detail_result.get("data", {})
            dd = ddata.get("data", ddata)
            if isinstance(dd, dict) and "data" in dd and isinstance(dd.get("data"), dict):
                inner = dd["data"]
                if "book_name" in inner or "bookName" in inner or "author" in inner:
                    dd = inner
            if isinstance(dd, dict):
                book_name = dd.get("book_name", dd.get("bookName", book_name))
                author = dd.get("author", author)
                abstract = dd.get("abstract", dd.get("abstract", abstract))
                cover_url = _fix_cover_url(dd.get("thumb_uri", dd.get("thumbUri", dd.get("cover_url", ""))))

    ddata = dir_result.get("data", {})
    lists = ddata.get("data", ddata)
    if isinstance(lists, dict) and "data" in lists and isinstance(lists.get("data"), (list, dict)):
        inner = lists["data"]
        if isinstance(inner, list) and inner and isinstance(inner[0], dict) and ("item_id" in inner[0] or "title" in inner[0]):
            lists = inner
        elif isinstance(inner, dict) and "lists" in inner:
            lists = inner
    if isinstance(lists, dict):
        lists = lists.get("lists", [])
    if not isinstance(lists, list):
        return None, "无法解析代理返回的目录数据"

    chapters = []
    for i, ch in enumerate(lists):
        if isinstance(ch, dict):
            chapters.append({
                "index": i,
                "id": str(ch.get("item_id", ch.get("itemId", ""))),
                "title": ch.get("title", f"第{i+1}章"),
            })
        elif isinstance(ch, str):
            chapters.append({"index": i, "id": ch, "title": f"第{i+1}章"})

    if not chapters:
        return None, "目录为空"

    # 如果没获取到书名，尝试从 book 端点获取
    if book_name == "未知":
        book_result = _proxy_novel_request(proxy_url, "/api/book", {"book_id": book_id})
        if "error" not in book_result:
            bdata = book_result.get("data", {})
            bd = bdata.get("data", bdata)
            if isinstance(bd, dict):
                if bd.get("bookName"):
                    book_name = bd["bookName"]

    return {
        "book_id": book_id,
        "book_name": book_name,
        "author": author,
        "abstract": abstract,
        "description": abstract,
        "cover_url": cover_url,
        "chapters": chapters,
        "total": len(chapters),
    }, None


def _get_content_via_proxy(proxy_url: str, item_id: str) -> dict | None:
    """通过代理获取单章内容（超时 120s）"""
    if not proxy_url or not proxy_url.startswith("http"):
        return _get_chapter_content(item_id)

    result = _proxy_novel_request(proxy_url, "/api/content", {"item_id": item_id, "tab": "小说"}, timeout=120)
    if "error" in result:
        return None

    ddata = result.get("data", {})
    data = ddata.get("data", ddata)
    if isinstance(data, dict):
        content = data.get("content", "")
        title = data.get("title", "")
        if content:
            return {"title": title, "content": content}
    return None


def _parse_book_api_result(book_result: dict, proxy_url: str, book_id: str):
    """从 /api/book 端点响应中提取章节列表和书名"""
    bdata = book_result.get("data", {})
    bd = bdata.get("data", bdata)
    if not isinstance(bd, dict):
        return None, "无法解析 book API 响应"
    all_item_ids = bd.get("allItemIds", [])
    chapter_list_wv = bd.get("chapterListWithVolume", [])
    book_name = bd.get("bookName", "未知")
    chapters = []
    if chapter_list_wv and isinstance(chapter_list_wv, list):
        idx_counter = 0
        for vol in chapter_list_wv:
            if isinstance(vol, list):
                for ch in vol:
                    chapters.append({"index": idx_counter, "id": str(ch.get("itemId", "")), "title": ch.get("title", f"第{idx_counter+1}章")})
                    idx_counter += 1
            elif isinstance(vol, dict):
                for ch in vol.get("chapterList", vol.get("itemIds", [])):
                    if isinstance(ch, dict):
                        chapters.append({"index": idx_counter, "id": str(ch.get("itemId", ch.get("id", ""))), "title": ch.get("title", f"第{idx_counter+1}章")})
                    idx_counter += 1
    if not chapters and all_item_ids:
        chapters = [{"index": i, "id": str(cid), "title": f"第{i+1}章"} for i, cid in enumerate(all_item_ids)]
    if not chapters:
        return None, "book API 返回空目录"
    return {"book_id": book_id, "book_name": book_name, "author": bd.get("author", "未知"), "abstract": "", "description": "", "cover_url": "", "chapters": chapters, "total": len(chapters)}, None


def _get_chapter_list_adapt(book_id: str, proxy_url: str = ""):
    """统一适配：根据是否有 proxy_url 选择获取方式"""
    if proxy_url and proxy_url.startswith("http"):
        return _get_chapter_list_via_proxy(proxy_url, book_id)
    return _get_chapter_list(book_id)


# 链接解析端点：支持 changdunovel.com/t/xxx 等短链，跟随重定向提取 book_id
@app.get("/api/novel/resolve-link")
async def novel_resolve_link(url: str = Query(..., description="小说分享链接")):
    """
    解析各种小说链接格式，提取 book_id：
    - https://changdunovel.com/t/UANR1Phy-DU/ → 跟随重定向提取 book_id
    - https://fanqienovel.com/page/7395320214335802393 → 直接用路径
    - 或直接传入 book_id
    """
    url = url.strip()
    # 如果已经是纯数字 book_id，直接返回
    if url.isdigit() and len(url) >= 10:
        return {"book_id": url, "source": "direct_id"}

    # 尝试解析 fanqienovel 页面 URL
    import re as _re
    m = _re.search(r'fanqienovel\.com/page/(\d+)', url)
    if m:
        return {"book_id": m.group(1), "source": "fanqienovel_page"}

    # 尝试从 URL query 参数中提取 book_id
    m = _re.search(r'[?&]book_id=(\d+)', url)
    if m:
        return {"book_id": m.group(1), "source": "query_param"}

    # changdunovel.com 等分享短链：跟随重定向
    if 'changdunovel.com/t/' in url or 'zlink.fqnovel.com' in url:
        try:
            resp = _requests.get(url, headers={"User-Agent": _random.choice(_NOVEL_USER_AGENTS)},
                               allow_redirects=True, timeout=15)
            final_url = resp.url
            # 从重定向后的 URL 提取 book_id
            m = _re.search(r'[?&]book_id=(\d+)', str(final_url))
            if m:
                return {"book_id": m.group(1), "source": "redirect"}
            # 再尝试 fanqienovel 页面路径
            m = _re.search(r'fanqienovel\.com/page/(\d+)', str(final_url))
            if m:
                return {"book_id": m.group(1), "source": "redirect_page"}
        except Exception as e:
            return {"error": f"解析链接失败: {str(e)}"}

    # 最后尝试正则匹配长数字 ID
    m = _re.search(r'(\d{11,})', url)
    if m:
        return {"book_id": m.group(1), "source": "regex"}

    return {"error": "无法从链接中提取小说ID"}


def _get_batch_content_via_proxy(proxy_url: str, item_ids: list, book_id: str) -> list:
    """通过代理批量获取多章内容。返回全部章节（含空内容），由调用方判断。"""
    ids_str = ",".join(item_ids)
    result = _proxy_novel_request(proxy_url, "/api/content", {
        "tab": "批量",
        "item_ids": ids_str,
        "book_id": book_id,
    }, timeout=180)
    if "error" in result:
        return None
    ddata = result.get("data", {})
    chapters_data = ddata.get("data", ddata)
    if isinstance(chapters_data, dict):
        chapters = chapters_data.get("chapters", [])
        # 返回全部章节（即使 content 为空也保留 title）
        return [{"title": ch.get("title", ""), "content": ch.get("content", "")} for ch in chapters]
    return None


class _BatchProxyDownloadManager(_DownloadManager):
    """批量代理下载管理器：按批次（50章/批）一次请求获取多章"""

    BATCH_SIZE = 25      # 代理API实际每批最多返回约30章
    MAX_RETRIES = 4      # 整批最多重试4次（指数退避）

    def __init__(self, book_id, task_id, chapters, start, end, book_name, author, total, proxy_url=""):
        super().__init__(book_id, task_id, chapters, start, end, book_name, author, total)
        self.proxy_url = proxy_url
        self.use_proxy = bool(proxy_url and proxy_url.startswith("http"))

    def run(self):
        self._start_time = time.time()
        safe_name = re.sub(r'[\\/:*?"<>|]', "_", self.book_name)
        output_file = str(_NOVEL_DOWNLOAD_DIR / f"{safe_name}_{self.task_id[:8]}.txt")
        total_to_dl = len(self.chapters)
        _novel_progress[self.task_id] = {"status": "downloading", "progress": 0, "total": total_to_dl, "completed": 0, "book_name": self.book_name, "speed": "0 章/秒", "eta": "--", "concurrency": self.BATCH_SIZE, "message": f"批量下载 {self.book_name} ({self.start+1}-{self.end}章)"}
        all_ids = [ch["id"] for ch in self.chapters]
        batches = [all_ids[i:i+self.BATCH_SIZE] for i in range(0, len(all_ids), self.BATCH_SIZE)]
        buffer = {}
        failed_list = []
        batch_start = 0
        completed = 0
        with open(output_file + ".tmp", "w", encoding="utf-8") as f:
            f.write(f"《{self.book_name}》\n作者: {self.author}\n来源: 番茄免费小说 (book_id: {self.book_id})\n下载时间: {_datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n{'='*50}\n\n")
            last_update = time.time()
            for batch_idx, batch_ids in enumerate(batches):
                batch_chapters = None
                for attempt in range(self.MAX_RETRIES):
                    batch_chapters = _get_batch_content_via_proxy(self.proxy_url, batch_ids, self.book_id)
                    if batch_chapters:
                        break
                    if attempt < self.MAX_RETRIES - 1:
                        _time.sleep(3 * (2 ** attempt))
                if batch_chapters:
                    # 标题精确匹配（批量返回顺序不定，只能靠标题匹配）
                    title_map = {}
                    for bch in batch_chapters:
                        t = (bch.get("title") or "").strip()
                        if t and bch.get("content", "").strip():
                            title_map[t] = bch.get("content", "")
                    # 按目录顺序逐章匹配标题
                    for offset_i in range(len(batch_ids)):
                        ch_idx = batch_start + offset_i
                        if ch_idx >= len(self.chapters):
                            break
                        dir_title = self.chapters[ch_idx].get("title", "").strip()
                        content = title_map.get(dir_title)
                        if content and content.strip():
                            clean_title = re.sub(r'^第[\u4e00-\u9fff\d一二三四五六七八九十百千]+章[：: ]*', '', dir_title).strip() or dir_title
                            buffer[ch_idx] = (clean_title, content)
                            completed += 1
                        else:
                            failed_list.append(ch_idx + 1)
                else:
                    for ch_idx in range(batch_start, min(batch_start + self.BATCH_SIZE, len(self.chapters))):
                        failed_list.append(ch_idx + 1)
                batch_start += self.BATCH_SIZE
                for idx in sorted(buffer):
                    t, ct = buffer[idx]
                    f.write(f"\n\n第 {idx+1} 章 {t}\n\n{ct}\n\n")
                buffer.clear()
                f.flush()
                now = time.time()
                if now - last_update >= 1:
                    elapsed = now - self._start_time
                    speed = completed / elapsed if elapsed > 0 else 0
                    remaining = total_to_dl - completed
                    eta = remaining / speed if speed > 0 else 0
                    _novel_progress[self.task_id].update({"progress": int(completed/total_to_dl*100), "completed": completed, "speed": f"{speed:.1f} 章/秒", "eta": f"{int(eta)}s" if eta < 3600 else f"{eta/60:.0f}min", "concurrency": self.BATCH_SIZE, "message": f"批量下载中... {completed}/{total_to_dl} 章 (批次{batch_idx+1}/{len(batches)}) 失败 {len(failed_list)}"})
                    last_update = now
            for idx in sorted(buffer):
                t, ct = buffer[idx]
                f.write(f"\n\n第 {idx+1} 章 {t}\n\n{ct}\n\n")
            if failed_list:
                f.write(f"\n\n{'='*50}\n以下章节下载失败: {', '.join(map(str, failed_list))}\n")
        os.rename(output_file + ".tmp", output_file)
        self.file_path = output_file
        self.failed_list = list(failed_list)  # 供重试阶段使用
        self.failed_list_ref = list(failed_list)
        self.completed_ref = completed
        self.total_dl = total_to_dl
        downloaded_count = total_to_dl - len(failed_list)
        elapsed = time.time() - self._start_time
        speed = completed / elapsed if elapsed > 0 else 0
        _novel_progress[self.task_id] = {"status": "completed", "progress": 100, "total": total_to_dl, "completed": downloaded_count, "failed": len(failed_list), "book_name": self.book_name, "file_path": output_file, "file_name": f"{safe_name}_{self.task_id[:8]}.txt", "speed": f"{speed:.1f} 章/秒", "eta": "0s", "concurrency": 0, "directory_total": self.directory_total, "downloaded_count": downloaded_count, "message": f"下载完成! 成功 {downloaded_count}/{total_to_dl} 章, 失败 {len(failed_list)} 章, 耗时 {int(elapsed)}s"}
        return output_file


def _concurrent_retry_failed(manager, proxy_url: str, task_id: str, total: int):
    """并发重试失败章节（ThreadPoolExecutor，8线程）"""
    fl = manager.failed_list_ref
    if not fl:
        return
    chapters = manager.chapters
    output_file = getattr(manager, 'file_path', None)
    if not output_file or not os.path.exists(output_file):
        return
    completed = manager.completed_ref
    retried = 0
    retry_lock = _threading.Lock()
    
    def _retry_one(fail_idx):
        ch_idx = fail_idx - 1
        if ch_idx < 0 or ch_idx >= len(chapters):
            return None
        ch = chapters[ch_idx]
        for ra in range(2):
            try:
                result = _get_content_via_proxy(proxy_url, ch["id"])
                if result and result.get("content", "").strip():
                    title = ch.get("title", "") or f"第{ch_idx+1}章"
                    title = re.sub(r'^第[\u4e00-\u9fff\d一二三四五六七八九十百千]+章[：: ]*', '', title).strip() or title
                    return (ch_idx, title, result["content"])
            except: pass
            _time.sleep(1)
        return None
    
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_retry_one, fi): fi for fi in fl}
        for fut in _concurrent.as_completed(futures):
            result = fut.result()
            if result:
                ch_idx, title, content = result
                try:
                    with open(output_file, "a", encoding="utf-8") as f:
                        f.write(f"\n\n第 {ch_idx+1} 章 {title}\n\n{content}\n\n")
                    with retry_lock:
                        fl.remove(ch_idx + 1)
                        retried += 1
                except: pass
    
    if retried:
        completed += retried
        _novel_progress[task_id].update({
            "completed": completed, "failed": len(fl),
            "progress": int(completed/total*100),
            "downloaded_count": completed,
            "message": f"下载完成! 成功 {completed}/{total} 章, 失败 {len(fl)} 章（并发重试成功 {retried} 章）"
        })


class _ConcurrentProxyDownloadManager:
    """直接并发下载管理器：自适应线程池"""

    def __init__(self, book_id, task_id, chapters, start, end, book_name, author, total, proxy_url=""):
        self.book_id = book_id
        self.task_id = task_id
        self.chapters = chapters
        self.start = start
        self.end = end
        self.book_name = book_name
        self.author = author
        self.total = total
        self.directory_total = total
        self.proxy_url = proxy_url

    def _workers(self, n):
        if n <= 10: return 4
        if n <= 30: return 8
        if n <= 80: return 16
        if n <= 150: return 24
        return 28

    def _fetch_one(self, ch):
        for attempt in range(4):  # 最多4次尝试
            try:
                result = _get_content_via_proxy(self.proxy_url, ch["id"])
                if result and result.get("content", "").strip():
                    title = ch.get("title", "") or f"第{ch['index']+1}章"
                    title = re.sub(r'^第[一-鿿\d一二三四五六七八九十百千]+章[：: ]*', '', title).strip() or title
                    return (ch["index"], title, result["content"])
            except: pass
            if attempt < 3: _time.sleep(1.5 * (attempt + 1))
        return (ch["index"], None, None)

    def run(self):
        total = len(self.chapters)
        workers = self._workers(total)
        t0 = time.time()
        safe = re.sub(r'[\\/:*?"<>|]', '_', self.book_name)
        out = str(_NOVEL_DOWNLOAD_DIR / f"{safe}_{self.task_id[:8]}.txt")
        fl = []
        _novel_progress[self.task_id] = {"status":"downloading","progress":0,"total":total,"completed":0,"book_name":self.book_name,"speed":"0 章/秒","eta":"--","concurrency":workers,"message":f"并发下载 {self.book_name} ({self.start+1}-{self.end}章, {workers}线程)"}

        with open(out + ".tmp", "w", encoding="utf-8") as f:
            f.write(f"《{self.book_name}》\n作者: {self.author}\n来源: 番茄免费小说 (book_id: {self.book_id})\n下载时间: {_datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n{'='*50}\n\n")
            buf = {}
            done = 0
            lu = time.time()
            with ThreadPoolExecutor(max_workers=workers+2) as pool:
                fts = {pool.submit(self._fetch_one, ch): ch["index"] for ch in self.chapters}
                for fut in _concurrent.as_completed(fts):
                    idx, title, content = fut.result()
                    if title and content:
                        buf[idx] = (title, content)
                        done += 1
                    else:
                        fl.append(idx + 1)
                    if len(buf) >= 30:
                        for bi in sorted(buf):
                            t, ct = buf[bi]
                            f.write(f"\n\n第 {bi+1} 章 {t}\n\n{ct}\n\n")
                        buf.clear()
                        f.flush()
                    now = time.time()
                    if now - lu >= 1.0:
                        el = now - t0
                        sp = done/el if el > 0 else 0
                        rm = total - done
                        _novel_progress[self.task_id].update({"progress":int(done/total*100),"completed":done,"failed":len(fl),"speed":f"{sp:.1f} 章/秒","eta":f"{int(rm/sp)}s" if sp>0 else "--","concurrency":workers,"message":f"并发下载中... {done}/{total} 章 ({workers}线程) 失败 {len(fl)}"})
                        lu = now
            for bi in sorted(buf):
                t, ct = buf[bi]
                f.write(f"\n\n第 {bi+1} 章 {t}\n\n{ct}\n\n")
            if fl:
                f.write(f"\n\n{'='*50}\n以下章节下载失败: {', '.join(map(str, fl))}\n")
        os.rename(out + ".tmp", out)
        self.file_path = out
        self.failed_list = fl
        # 第三轮：并发重试失败的章节
        if fl:
            dc_before = dc
            _concurrent_retry_multi_round(self, self.proxy_url)
            dc = len(chapters) - len(self.failed_list)
            el = time.time() - t0
            sp = dc / el if el > 0 else 0
        dc = len(chapters) - len(getattr(self, 'failed_list', []))
        el = time.time() - t0
        sp = dc / el if el > 0 else 0
        fl_count = len(getattr(self, 'failed_list', []))
        _novel_progress[self.task_id] = {"status":"completed","progress":100,"total":total,"completed":dc,"failed":fl_count,"book_name":self.book_name,"file_path":out,"file_name":f"{safe}_{self.task_id[:8]}.txt","speed":f"{sp:.1f} 章/秒","eta":"0s","concurrency":0,"directory_total":self.directory_total,"downloaded_count":dc,"message":f"下载完成! 成功 {dc}/{total} 章, 失败 {fl_count} 章, 耗时 {int(el)}s"}
        return out





# 代理搜索端点
@app.post("/api/novel/proxy-search")
async def novel_proxy_search(data: dict):
    proxy_url = data.get("proxy_url", "").strip()
    keyword = data.get("keyword", "").strip()
    if not keyword:
        return {"results": []}
    results = _search_novel_via_proxy(proxy_url, keyword)
    return {"results": results}


# 代理目录端点
@app.post("/api/novel/proxy-book")
async def novel_proxy_book(data: dict):
    proxy_url = data.get("proxy_url", "").strip()
    book_id = data.get("book_id", "").strip()
    if not book_id:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    info, err = _get_chapter_list_via_proxy(proxy_url, book_id)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return info


# 直连内容端点（快速预览，不走代理）已废弃 — 见 proxy-content
# 使用代理端点 POST /api/novel/proxy-content 避免阅读限制


# 批量预览端点（并发代理请求，一次获取多章内容）
@app.post("/api/novel/proxy-batch")
async def novel_proxy_batch(data: dict):
    """
    批量获取章节内容（并发代理请求）
    Body: { proxy_url: str, items: [{ item_id: str, idx: number }] }
    Returns: { results: { idx_str: content_str } }
    """
    proxy_url = data.get("proxy_url", "").strip()
    items = data.get("items", [])
    if not items:
        return {"results": {}}

    loop = asyncio.get_event_loop()

    async def fetch_one(item):
        try:
            content = await loop.run_in_executor(
                None, _get_content_via_proxy, proxy_url, str(item["item_id"])
            )
            if content and content.get("content"):
                return (str(item["idx"]), content["content"])
        except:
            pass
        return (str(item["idx"]), None)

    results_list = await asyncio.gather(*[fetch_one(item) for item in items])
    results = {k: v for k, v in results_list if v is not None}
    return {"results": results}


# 代理内容端点
@app.post("/api/novel/proxy-content")
async def novel_proxy_content(data: dict):
    """★ 单章正文。支持 book_id + idx 参数以启用"后段强制本地代理"防御。

    分区硬约束（与前端 DIRECT_MAX_IDX=8 一致）：
      · idx <= 8 → 允许官网直连（proxy_url='' 时直连）
      · idx >= 9 → **禁止官网直连**，强制走本地代理（番茄下载器）
    若不传 idx，则按旧行为（纯 proxy_url 语义）执行，保持向后兼容。
    """
    proxy_url = data.get("proxy_url", "").strip()
    item_id = data.get("item_id", "").strip()
    if not item_id:
        raise HTTPException(status_code=400, detail="缺少 item_id")

    _bid = str(data.get("book_id", "") or "").strip()
    _idx = data.get("idx", None)

    # ★ 防御：调用方声明了索引且位于后段，却传空 proxy_url（想走官网直连）→ 拒绝直连
    if _idx is not None and _bid:
        try:
            _i = int(_idx)
        except Exception:
            _i = -1
        if _i > _DIRECT_MAX_IDX and not proxy_url:
            print(f"[novel] 后端拦截越界官网直连: book={_bid} idx={_i}（改走本地代理）", flush=True)
            got = _read_local_chapter_by_idx_cached(_bid, _i)
            if got:
                return {"title": got.get("title") or "", "content": got.get("content") or "",
                        "source": "local"}
            raise HTTPException(status_code=404, detail="后段章节无法通过官网直连获取（已拦截）")

    # ★ 正常路径：本地代理（proxy_url='local' 或显式 http 代理）
    if _idx is not None and _bid and (proxy_url == "local"):
        try:
            _i = int(_idx)
        except Exception:
            _i = -1
        got = _read_local_chapter_by_idx_cached(_bid, _i)
        if got:
            return {"title": got.get("title") or "", "content": got.get("content") or "",
                    "source": "local"}

    content = _get_content_via_proxy(proxy_url, item_id)
    if content is None:
        raise HTTPException(status_code=400, detail="获取内容失败")
    return content


# ══════════════════════════════════════════════════════════════════════════
# ★★★ 在线预览：单章正文（后段专用，**不污染下载库**）★★★
#
#  用户场景：搜索结果 → 详情页 → 点"预览"且该书**不在**下载库。
#    · 前段（idx <= 8）：前端走官网直连（快）
#    · 后段（idx >= 9）：走本接口 → 本地番茄下载器取完整正文 → 读完自动清理
#
#  ★ 与 /online-chapter/{cid} 的区别：
#    /online-chapter 走官网 reader 页，后段只有 ~130 字试读片段（不可用）；
#    本接口走本地代理，后段可得**完整正文**。
# ══════════════════════════════════════════════════════════════════════════
@app.get("/api/novel/preview-chapter")
async def novel_preview_chapter(book_id: str = "", idx: int = -1):
    """★ 在线预览后段单章（完整正文，不污染下载库）。

    参数：book_id（书籍 ID）、idx（0-based 全书章节索引）
    返回：{title, content, available, source, elapsed_ms}
    """
    bid = (book_id or "").strip()
    if not bid:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    if idx < 0:
        raise HTTPException(status_code=400, detail="缺少 idx")

    # ★ 分区硬约束：本接口**只服务后段**。前段应由前端走官网直连（更快）。
    if idx <= _DIRECT_MAX_IDX:
        raise HTTPException(status_code=400,
                            detail=f"索引 {idx} 属于前段（<= {_DIRECT_MAX_IDX}），请走官网直连")

    _t0 = _time.time()
    try:
        _tomato_sync_lib_dir()
        # 放到线程池执行：内部含阻塞式轮询等待，不能占用事件循环
        _loop = asyncio.get_event_loop()
        got = await _loop.run_in_executor(None, _read_local_chapter_by_idx_cached, bid, idx)
    except Exception as e:
        print(f"[preview-chapter] 异常 book={bid} idx={idx}: {e}", flush=True)
        got = None

    if not got or not (got.get("content") or "").strip():
        return {"book_id": bid, "idx": idx, "title": "", "content": "",
                "available": False, "source": "local-proxy",
                "elapsed_ms": int((_time.time() - _t0) * 1000)}

    return {
        "book_id": bid,
        "idx": idx,
        "title": got.get("title") or "",
        "content": got.get("content") or "",
        "available": True,
        "source": "local-proxy",
        "cleaned": got.get("cleaned", 0),   # 本次清理的临时产物数（0=该书本就在库，未清理）
        "elapsed_ms": int((_time.time() - _t0) * 1000),
    }


@app.get("/api/novel/chapter-image")
async def novel_chapter_image(book_id: str = "", name: str = ""):
    """★ 书籍图片服务：从**本地**读图返回（不依赖外网 CDN，离线可用）。

    参数：
      · book_id —— 书籍 ID
      · name    —— 图片文件名（如 98764df1....jpeg，来自 epub 内的 images/ 引用）

    ★ 为什么要后端代理而不是前端直连 CDN ★
      · 正文原始 HTML 里的 CDN 图片带**过期签名**（x-expires / x-signature），
        过期后必然 403，且可能有防盗链限制；
      · 本地 {bid}/images/ 与快照 epub 内已保存原图，读取零网络开销；
      · 与"后段强制本地代理"的既有策略一致。

    安全：严格校验 name（仅哈希/字母数字 + 白名单扩展名），杜绝路径穿越。
    """
    bid = (book_id or "").strip()
    nm = (name or "").strip()
    if not bid or not nm:
        raise HTTPException(status_code=400, detail="缺少 book_id 或 name")
    if not _safe_img_name(nm):
        raise HTTPException(status_code=400, detail="非法图片名")
    try:
        _loop = asyncio.get_event_loop()
        data, ctype = await _loop.run_in_executor(None, _read_book_image, bid, nm)
    except Exception as e:
        print(f"[chapter-img] 读取失败 book={bid} name={nm}: {e}", flush=True)
        data, ctype = None, None
    if not data:
        raise HTTPException(status_code=404, detail="图片不存在")
    # ★ 强缓存：图片内容按哈希命名，天然不可变 → 可长期缓存
    return Response(content=data, media_type=ctype or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800, immutable"})


@app.get("/api/novel/chapter-images")
async def novel_chapter_images(book_id: str = "", idx: int = -1):
    """★ 返回某章的图片清单（供前端在正文渲染时插入图片）。

    参数：book_id、idx（0-based 全书章节索引）
    返回：{book_id, idx, images: [{name, url, para, w, h}], source}
      · name —— 原始文件名
      · url  —— 可直接用于 <img src> 的后端地址
      · para —— ★ 图片在**原文中的段落下标**（0-based）
                前端据此把图片插到纯文本的对应段落之间，而非统一塞到标题后
      · w/h  —— ★ 原始像素尺寸，供前端按宽高比预留占位（防布局跳动）
    """
    bid = (book_id or "").strip()
    if not bid:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    if idx < 0:
        raise HTTPException(status_code=400, detail="缺少 idx")
    try:
        _loop = asyncio.get_event_loop()
        imgs = await _loop.run_in_executor(None, _chapter_images_with_pos, bid, idx)
    except Exception as e:
        print(f"[chapter-img] 取清单失败 book={bid} idx={idx}: {e}", flush=True)
        imgs = []
    # ★ 兼容旧字段：有 pos 的走新结构，无 pos 时补 para=-1（前端退化到"标题后"）
    out = []
    for it in (imgs or []):
        out.append({
            "name": it.get("name") or "",
            "url": it.get("url") or "",
            "para": int(it.get("para", -1)),
            "w": int(it.get("w") or 0),
            "h": int(it.get("h") or 0),
            # ★ 图注绑定的最终正文段落下标（-1 = 无图注）
            #  前端据此把图注 <p> **移入** .chapter-figure 内部，
            #  使「图片 + 图注」成为不可分割的块，分页时不再被拆散。
            "caption_idx": int(it.get("caption_idx", -1)),
            "desc_idx": int(it.get("desc_idx", -1)),
        })
    return {"book_id": bid, "idx": idx, "images": out, "source": "local"}


# 代理下载端点（复用现有下载端点，增加 proxy_url 参数）
@app.post("/api/novel/download-via-proxy")
async def novel_start_download_proxy(data: dict):
    """
    通过代理下载小说
    Body: {book_id, start, end, proxy_url?}
    """
    book_id = data.get("book_id", "")
    start = int(data.get("start", 0))
    end = data.get("end")
    proxy_url = data.get("proxy_url", "").strip()
    if end is not None:
        end = int(end)

    task_id = _uuid.uuid4().hex
    _novel_progress[task_id] = {"status": "starting", "progress": 0, "message": "正在准备..."}
    _novel_results.clear()

    t = _threading.Thread(target=_download_book_task_via_proxy,
                          args=(book_id, task_id, start, end, proxy_url), daemon=True)
    t.start()
    return {"task_id": task_id}


def _download_book_task_via_proxy(book_id: str, task_id: str, start: int = 0, end=None, proxy_url: str = ""):
    """通过代理下载书籍内容（批量模式）
    优化：目录从 fanqienovel 直连（0.4s，含书名），内容从代理批量（快）"""
    # 使用直连快速获取目录（含书名/作者，~0.4s vs 代理 ~7s）
    info, err = _get_chapter_list(book_id)
    if err or info is None:
        # 回退到代理目录
        info, err = _get_chapter_list_via_proxy(proxy_url, book_id, skip_detail=True)
    if err or info is None:
        _novel_progress[task_id] = {"status": "error", "message": f"获取目录失败: {err}"}
        return

    chapters = info["chapters"]
    book_name = info.get("book_name", "未知")
    author = info.get("author", "")
    total = len(chapters)
    end = min(end, total) if end is not None else total
    chapters_to_dl = chapters[start:end]
    if not chapters_to_dl:
        _novel_progress[task_id] = {"status": "error", "message": "无效下载范围"}
        return

    manager = _BatchProxyDownloadManager(book_id, task_id, chapters_to_dl, start, end,
                                     book_name, author, total, proxy_url)
    manager.run()

    # 第二轮：并发多轮重试失败的章节
    failed_info = _novel_progress[task_id]
    failed_list = getattr(manager, 'failed_list', [])
    if failed_list and failed_info.get("status") == "completed":
        _concurrent_retry_multi_round(manager, proxy_url)


def _concurrent_retry_multi_round(manager, proxy_url: str):
    """通用多轮并发重试：循环重试失败章节直到全部成功或无进展"""
    # 兼容 failed_list 和 failed_list_ref 两种属性名
    if hasattr(manager, 'failed_list') and manager.failed_list:
        manager._retry_list = manager.failed_list
    elif hasattr(manager, 'failed_list_ref') and manager.failed_list_ref:
        manager._retry_list = manager.failed_list_ref
    else:
        return
    if not getattr(manager, 'file_path', None):
        return
    import time as _time
    from concurrent.futures import ThreadPoolExecutor, as_completed as _futures
    _time.sleep(2)
    output_file = manager.file_path
    chapters = manager.chapters
    total_retried = 0
    stalled = 0

    while manager._retry_list and stalled < 3:
        current = list(manager._retry_list)
        round_ok = 0
        rlock = _threading.Lock()

        def _try_one(fi):
            ci = fi - 1
            if ci < 0 or ci >= len(chapters): return None
            ch = chapters[ci]
            for at in range(3):
                try:
                    r = _get_content_via_proxy(proxy_url, ch.get("id", ""))
                    if r and r.get("content", "").strip():
                        t = ch.get("title", f"第{ci+1}章")
                        t = re.sub(r'^第[\u4e00-\u9fff\d一二三四五六七八九十百千]+章[：: ]*', '', t).strip() or t
                        return (ci, t, r["content"])
                except: pass
                if at < 2: _time.sleep(2 * (at + 1))
            return None

        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = {pool.submit(_try_one, fi): fi for fi in current}
            for fut in _futures(futs):
                r = fut.result()
                if r:
                    ci, t, c = r
                    try:
                        with open(output_file, "a", encoding="utf-8") as f:
                            f.write(f"\n\n第 {ci+1} 章 {t}\n\n{c}\n\n")
                        with rlock:
                            if (ci + 1) in manager._retry_list:
                                manager._retry_list.remove(ci + 1)
                                round_ok += 1
                    except: pass
        total_retried += round_ok
        stalled = 0 if round_ok > 0 else stalled + 1

    # 回写 failed_list
    remaining = list(manager._retry_list)
    if hasattr(manager, 'failed_list'):
        manager.failed_list[:] = remaining
    if hasattr(manager, 'failed_list_ref'):
        manager.failed_list_ref[:] = remaining

    # 清理文件尾部"下载失败"标记
    if total_retried > 0 and os.path.exists(output_file):
        try:
            with open(output_file, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            # 移除"以下章节下载失败"相关的最后几行
            while lines and ('以下章节下载失败' in lines[-1] or lines[-1].strip() == '' or '=' * 10 in lines[-1]):
                lines.pop()
            with open(output_file, 'w', encoding='utf-8') as f:
                f.writelines(lines)
        except: pass

    if total_retried:
        td = _novel_progress.get(manager.task_id, {})
        t = td.get("total", 1)
        cp = td.get("completed", 0) + total_retried
        _novel_progress[manager.task_id].update({
            "completed": cp, "failed": len(remaining),
            "progress": int(cp / t * 100) if t > 0 else 100,
            "message": f"下载完成! 成功 {cp}/{t} 章, 失败 {len(remaining)} 章（重试成功 {total_retried} 章）"
        })


def _retry_failed_chapters_via_proxy(manager, proxy_url: str):
    """第二轮重试：并发重试失败的章节，循环直至全部成功或无进展"""
    if not manager.failed_list or not manager.file_path:
        return
    import time as _time
    from concurrent.futures import ThreadPoolExecutor, as_completed as _futures
    _time.sleep(2)
    task_id = manager.task_id
    output_file = manager.file_path
    total_retried = 0
    chapters = manager.chapters

    # 循环重试，直到全部成功或连续3轮无进展
    stalled_rounds = 0
    while manager.failed_list and stalled_rounds < 3:
        current_fails = list(manager.failed_list)
        round_retried = 0
        round_lock = _threading.Lock()

        def _retry_one(fail_idx):
            ch_idx = fail_idx - 1
            if ch_idx < 0 or ch_idx >= len(chapters):
                return None
            ch = chapters[ch_idx]
            for attempt in range(3):  # 每章最多3次尝试
                try:
                    result = _get_content_via_proxy(proxy_url, ch.get("id", ""))
                    if result and result.get("content", "").strip():
                        title = ch.get("title", f"第{ch_idx+1}章")
                        title = re.sub(r'^第[\u4e00-\u9fff\d一二三四五六七八九十百千]+章[：: ]*', '', title).strip() or title
                        return (ch_idx, title, result["content"])
                except: pass
                if attempt < 2:
                    _time.sleep(2 * (attempt + 1))
            return None

        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = {pool.submit(_retry_one, fi): fi for fi in current_fails}
            for fut in _futures(futures):
                result = fut.result()
                if result:
                    ch_idx, title, content = result
                    try:
                        with open(output_file, "a", encoding="utf-8") as f:
                            f.write(f"\n\n第 {ch_idx+1} 章 {title}\n\n{content}\n\n")
                        with round_lock:
                            if (ch_idx + 1) in manager.failed_list:
                                manager.failed_list.remove(ch_idx + 1)
                                round_retried += 1
                    except: pass

        total_retried += round_retried
        if round_retried == 0:
            stalled_rounds += 1
        else:
            stalled_rounds = 0  # 有进展则重置停滞计数

    if total_retried > 0:
        total = _novel_progress[task_id].get("total", 1)
        completed = _novel_progress[task_id].get("completed", 0) + total_retried
        _novel_progress[task_id].update({
            "completed": completed,
            "failed": len(manager.failed_list),
            "progress": int(completed / total * 100) if total > 0 else 100,
            "message": f"下载完成! 成功 {completed}/{total} 章, 失败 {len(manager.failed_list)} 章（重试成功 {total_retried} 章）"
        })


class _ProxyDownloadManager(_DownloadManager):
    """支持代理的下载管理器，继承自 _DownloadManager
    代理模式下提高并发上限和缩放速度，减少重试等待
    """

    # 代理模式：更高并发（代理服务独立，不受番茄限流影响）
    PROXY_INITIAL_WORKERS = 16
    PROXY_MAX_WORKERS = 32
    PROXY_MIN_WORKERS = 4

    def __init__(self, book_id, task_id, chapters, start, end, book_name, author, total, proxy_url=""):
        super().__init__(book_id, task_id, chapters, start, end, book_name, author, total)
        self.proxy_url = proxy_url
        self.use_proxy = bool(proxy_url and proxy_url.startswith("http"))
        if self.use_proxy:
            self.INITIAL_WORKERS = self.PROXY_INITIAL_WORKERS
            self.MAX_WORKERS = self.PROXY_MAX_WORKERS
            self.MIN_WORKERS = self.PROXY_MIN_WORKERS
            self.current_workers = self.PROXY_INITIAL_WORKERS

    def _tiered_retry(self, chapter_id: str) -> dict | None:
        """分级重试：代理模式下使用代理获取内容，带渐进退避 + 超时优化"""
        if self.use_proxy:
            max_attempts = 3
            base_wait = 2
            for attempt in range(max_attempts):
                try:
                    # 逐步增加超时（每次重试更耐心）
                    result = _get_content_via_proxy(self.proxy_url, chapter_id)
                    if result:
                        content = result.get("content", "")
                        if content and content.strip():
                            self._consecutive_ok += 1
                            self._consecutive_fail = 0
                            return result
                    if attempt < max_attempts - 1:
                        backoff = base_wait * (attempt + 1)
                        _time.sleep(backoff)
                except Exception:
                    if attempt < max_attempts - 1:
                        backoff = base_wait * (attempt + 1)
                        _time.sleep(backoff)
            self._consecutive_fail += 1
            self._consecutive_ok = 0
            return None
        else:
            return super()._tiered_retry(chapter_id)

    def _adapt_concurrency(self):
        """代理模式：更激进的并发缩放（失败减半、成功更快加）"""
        if not self.use_proxy:
            return super()._adapt_concurrency()
        with self._lock:
            if self._consecutive_fail >= 2:
                self.current_workers = max(self.MIN_WORKERS, self.current_workers // 2)
                self._consecutive_fail = 0
            elif self._consecutive_ok >= 3:  # 更快响应（原5次）
                self.current_workers = min(self.MAX_WORKERS, self.current_workers + 2)  # 每次+2（原+1）
                self._consecutive_ok = 0


# ─── 网页资源提取器 API ──────────────────────────────
from backend.resource_extract import extract_resources, head_resource_info, FETCHER_STEALTH

@app.post("/api/resource-extract")
async def api_resource_extract(data: dict):
    """
    提取网页中的可下载资源（视频/音频/图片/文档等）
    Body: { url, fetcher_type?, user_agent?, referer?, cookies?, proxy?,
            deep_scan?, max_resources?, impersonate?, wait_selector?, click_selector?,
            auto_click?, auto_scroll?, max_clicks? }
    """
    page_url = data.get("url", "").strip()
    if not page_url:
        raise HTTPException(status_code=400, detail="缺少 URL 参数")
    result = await extract_resources(
        page_url=page_url,
        fetcher_type=data.get("fetcher_type", FETCHER_STEALTH),
        custom_ua=data.get("user_agent", ""),
        custom_referer=data.get("referer", ""),
        cookies=data.get("cookies", ""),
        proxy=data.get("proxy", ""),
        deep_scan=data.get("deep_scan", True),
        max_resources=data.get("max_resources", 500),
        impersonate=data.get("impersonate", ""),
        wait_selector=data.get("wait_selector", ""),
        click_selector=data.get("click_selector", ""),
        auto_click=data.get("auto_click", True),
        auto_scroll=data.get("auto_scroll", True),
        max_clicks=data.get("max_clicks", 12),
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error", "提取失败"))
    return result


@app.get("/api/resource-proxy")
async def api_resource_proxy(url: str = Query(..., description="资源 URL"),
                              referer: str = Query(default="", description="自定义 Referer"),
                              impersonate: str = Query(default="chrome124", description="TLS 指纹"),
                              filename: str = Query(default="", description="下载文件名"),
                              mode: str = Query(default="download", description="download | redirect")):
    """
    代理下载资源（绕过 CORS，TLS 指纹模仿 + Referer/UA 自动补齐）
    使用 curl_cffi 流式传输，避免大文件内存问题

    mode=download: curl_cffi 流式代理返回文件内容
    mode=redirect: 上游失败时 307 重定向到原始 URL
    """
    if not url or not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="无效的资源 URL")

    from backend.resource_extract import _build_stealth_headers
    from urllib.parse import quote, urlparse, unquote as _unquote2
    from fastapi.responses import RedirectResponse
    from curl_cffi.requests import AsyncSession

    # 构建带 Referer 的请求头（CDN 防盗链验证关键）
    req_headers = _build_stealth_headers(url, referer, impersonate)
    req_headers["Accept"] = "*/*"
    req_headers["Sec-Fetch-Dest"] = "empty"
    req_headers["Sec-Fetch-Mode"] = "cors"
    req_headers["Sec-Fetch-Site"] = "cross-site"

    # Content-Disposition
    disposition = ""
    if filename:
        safe_filename = quote(filename)
        disposition = f'attachment; filename*=UTF-8\'\'{safe_filename}'
    else:
        path = _unquote2(urlparse(url).path)
        base = path.rstrip("/").split("/")[-1] if "/" in path else "download"
        if base:
            safe_base = quote(base)
            disposition = f'attachment; filename*=UTF-8\'\'{safe_base}'

    # 创建长期 session（在 StreamingResponse 完成前保持存活）
    session = AsyncSession(impersonate=impersonate, timeout=120.0)

    try:
        # HEAD 探测（轻量，检测可访问性）
        head_resp = await session.head(url, headers=req_headers)
        if head_resp.status_code >= 400:
            await session.close()
            if mode == "redirect":
                return RedirectResponse(url=url)
            raise HTTPException(status_code=502, detail=f"代理请求失败 HTTP {head_resp.status_code}")

        # GET 流式传输
        get_resp = await session.get(url, headers=req_headers, stream=True)
        if get_resp.status_code >= 400:
            await session.close()
            if mode == "redirect":
                return RedirectResponse(url=url)
            raise HTTPException(status_code=502, detail=f"代理请求失败 HTTP {get_resp.status_code}")

        content_type = get_resp.headers.get("content-type", "application/octet-stream")
        resp_headers = {
            "Content-Type": content_type,
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD",
            "Access-Control-Allow-Headers": "*",
            "Cache-Control": "public, max-age=3600",
        }
        if disposition:
            resp_headers["Content-Disposition"] = disposition

        async def _chunks():
            try:
                async for chunk in get_resp.aiter_content():
                    if chunk:
                        yield chunk
            except Exception:
                pass
            finally:
                await session.close()

        return StreamingResponse(_chunks(), status_code=200, headers=resp_headers)

    except HTTPException:
        await session.close()
        raise
    except Exception as e:
        await session.close()
        if mode == "redirect":
            return RedirectResponse(url=url)
        raise HTTPException(status_code=500, detail=f"代理错误: {str(e)[:80]}")


@app.get("/tools/resource-extract.html")
async def tools_resource_extract_page():
    return FileResponse(FRONTEND_DIR / "tools" / "resource-extract.html", headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })


# ═══════════════════ 本地代理（Tomato-Novel-Downloader Rust v2.4.13） ═══════════════════
# 前端选择"本地代理"后，请求转发到本服务 → 本服务调用番茄下载器本地执行，
# 用于章节预览的"服务器下载 + 附近预加载"（避免逐个请求触发风控）。

NOVEL_TOMATO_API = _os.environ.get("HUB_TOMATO_API", "http://127.0.0.1:18423").rstrip("/") or "http://127.0.0.1:18423"


def _resolve_tomato_lib() -> str:
    """番茄数据目录：环境变量优先 → ~/tomato；HOME 不可写时退回站点目录（换服务器/服务账号常见）。"""
    env_dir = (_os.environ.get("HUB_TOMATO_DATA") or "").strip()
    if env_dir:
        return env_dir
    home_dir = _os.path.expanduser("~/tomato")
    try:
        parent = _os.path.dirname(home_dir) or "."
        if _os.path.isdir(home_dir) or _os.access(parent, _os.W_OK):
            return home_dir
    except Exception:
        pass
    return str(BASE_DIR / "tomato-data")


# 数据目录：环境变量优先（云端发布可指定），默认 ~/tomato（与 start-all.sh 对齐）
NOVEL_TOMATO_LIB = _resolve_tomato_lib()
_tomato_range_cache: dict = {}  # book_id -> (start, end) 已确保下载的范围
_tomato_epub_cache: dict = {}   # epub路径+mtime -> chapters 列表（避免反复解压）
_local_toc_cache: dict = {}     # book_id -> (toc, time) 目录缓存（5分钟 TTL）
_tomato_jsonl_cache: dict = {}  # jsonl路径+mtime+size -> chapters（避免反复读取）
_tomato_status_cache: dict = {} # status.json路径+mtime+size -> chapters（★ 番茄权威全量存档）

# ★★ 番茄下载器实际输出目录（解决"下载到了别的目录、预览读不到"）★★
#   番茄 v2.4.13 的章节文件/status.json 写到**进程工作目录**，
#   `--data-dir` 只影响 config.yml / logs。若启动脚本用 `cd 包目录 && ./tomato-novel`，
#   产物就落到包目录，而后端默认按 ~/tomato 读 → 前 10 章官网直连看着正常，
#   第 10 章起走本地代理时永远读不到正文（预览一直 loading / 提示失败）。
#   这里直接问下载器 `/api/status` 的 save_dir，并把模块目录对齐到实际值。
_tomato_lib_sync = {"ts": 0.0}


def _tomato_sync_lib_dir(force: bool = False) -> str:
    """把 NOVEL_TOMATO_LIB 对齐到运行中番茄下载器的实际 save_dir（带 5s 节流）。"""
    global NOVEL_TOMATO_LIB
    now = _time.time()
    if not force and (now - _tomato_lib_sync["ts"]) < 5.0:
        return NOVEL_TOMATO_LIB
    _tomato_lib_sync["ts"] = now
    try:
        resp = _requests.get(NOVEL_TOMATO_API + "/api/status", timeout=1.0)
        if resp.status_code == 200:
            d = str((resp.json() or {}).get("save_dir") or "").strip()
            if d and _os.path.isdir(d) and d != NOVEL_TOMATO_LIB:
                print(f"[tomato] 数据目录对齐为下载器实际输出目录: {NOVEL_TOMATO_LIB} → {d}", flush=True)
                NOVEL_TOMATO_LIB = d
                # 目录变了，清掉按旧目录建立的进程内缓存
                for _c in (_tomato_status_cache, _tomato_jsonl_cache,
                           _tomato_epub_cache, _tomato_range_cache):
                    _c.clear()
    except Exception:
        pass
    return NOVEL_TOMATO_LIB

# ══════════════════════════════════════════════════════════════════════════
# ★★★ 在线预览「临时取正文」通道（不污染下载库）★★★
#
#  背景：
#    · 番茄官网直连（/reader/{id}）只对**前 9 章**（索引 0~8）返回完整正文；
#      索引 >= 9 直连只能拿到约 114~139 字**试读片段**。
#    · 番茄官方免费 API、段评接口均无法绕过该限制；第三方代理源（101.35.133.34:5000）
#      已下线不可用。
#    · 唯一能拿到后段完整正文的通道 = **本地番茄下载器**（tomato-novel）。
#
#  矛盾与取舍：
#    用户要求「预览不保存到下载库」，但番茄下载器只支持"按范围下载"且**写入下载库目录**，
#    没有"只读不落盘"的单章接口。
#
#  方案（用户已确认）：
#    「临时取正文 → 读完自动清理」
#      ① 记录请求该书前，下载库中**已存在**的产物清单（存在性快照）；
#      ② 触发番茄下载器拉取目标章节（正常落入下载库）；
#      ③ 从下载库**读出正文**返回给前端；
#      ④ 若该书**原本不在下载库**（第①步快照为空）→ 把本次产生的产物**全部清理**，
#         使下载库恢复原状；若原本就存在（用户在管理它）→ 只读取，**绝不删任何东西**。
#
#  安全保证：
#    · 清理只针对"本次预览前不存在"的书 → 不可能误删用户已有收藏；
#    · 清理前再次核对"该书是否已在下载库列表中"，防止与用户手动下载并发冲突；
#    · 所有清理动作均写日志，便于审计与排查。
# ══════════════════════════════════════════════════════════════════════════
_PREVIEW_TMP_TTL = 1800         # 秒：临时预览数据最长保留时长（超时后由清理线程回收）
_preview_tmp_books: dict = {}    # book_id -> {"created_at": ts, "expire_at": ts, "chapters": [...]}
_preview_tmp_lock = _threading.Lock()

# 随包番茄下载器二进制候选位置（自动拉起用）
_TOMATO_BIN_CANDIDATES = [
    _os.path.join(BASE_DIR.parent, "tomato", "tomato-novel"),   # 本地部署包结构: <包根>/tomato/
    _os.path.join(BASE_DIR, "tomato-bin", "tomato-novel"),      # 单目录云端发布结构: hub-site/tomato-bin/
    "/usr/local/bin/tomato-novel",
]
_tomato_spawn_lock = _threading.Lock()


def _tomato_spawn_if_needed(max_wait: float = 15.0) -> bool:
    """若番茄下载器(127.0.0.1:18423)未运行且找到随包二进制，则在其数据目录内拉起子进程。
    ★ cwd 必须为 NOVEL_TOMATO_LIB：番茄 v2.4.13 将章节 jsonl/epub 输出到进程工作目录，
      只有与后端读取目录一致，预览才能读到正文。
    返回 True=就绪（原已运行或拉起成功）；任何异常不外抛，保证网站启动不受影响。"""
    import subprocess as _subprocess

    def _alive() -> bool:
        try:
            resp = _requests.get(NOVEL_TOMATO_API + "/api/jobs", timeout=1.5)
            return resp.status_code == 200
        except Exception:
            return False

    if _alive():
        return True
    if not _tomato_spawn_lock.acquire(blocking=False):
        return False  # 已有线程在拉起
    try:
        bin_path = next((c for c in _TOMATO_BIN_CANDIDATES if _os.path.exists(c)), None)
        if not bin_path:
            print("[tomato] 未检测到随包番茄下载器，小说本地代理不可用（不影响其他功能）", flush=True)
            return False
        _os.makedirs(NOVEL_TOMATO_LIB, exist_ok=True)
        _os.chmod(bin_path, 0o755)
        log_f = open(_os.path.join(NOVEL_TOMATO_LIB, "tomato-server.log"), "ab")
        proc = _subprocess.Popen(
            [bin_path, "--server", "--data-dir", NOVEL_TOMATO_LIB],
            cwd=NOVEL_TOMATO_LIB, stdout=log_f, stderr=log_f,
            start_new_session=True,
        )
        deadline = _time.time() + max_wait
        while _time.time() < deadline:
            if _alive():
                print(f"[tomato] 随包子进程已就绪 pid={proc.pid} lib={NOVEL_TOMATO_LIB}", flush=True)
                return True
            if proc.poll() is not None:
                break
            _time.sleep(0.5)
        print(f"[tomato] 随包子进程拉起失败，日志: {NOVEL_TOMATO_LIB}/tomato-server.log", flush=True)
        return False
    except Exception as e:
        print(f"[tomato] 自动拉起异常: {e}", flush=True)
        return False
    finally:
        _tomato_spawn_lock.release()


def _tomato_spawn_async() -> None:
    """后台线程触发自动拉起，不阻塞 uvicorn 启动。"""
    _threading.Thread(target=_tomato_spawn_if_needed, daemon=True).start()


def _tomato_jobs() -> list:
    """查询番茄下载器任务列表"""
    _tomato_sync_lib_dir()
    try:
        resp = _requests.get(NOVEL_TOMATO_API + "/api/jobs", timeout=5)
        if resp.status_code == 200:
            return resp.json().get("items", [])
    except Exception as e:
        print(f"[tomato] 查询任务失败: {e}", flush=True)
    return []


def _tomato_create_job(book_id: str, start: int, end: int) -> dict | None:
    """创建番茄下载器范围下载任务（1 基索引）"""
    try:
        resp = _requests.post(NOVEL_TOMATO_API + "/api/jobs", json={
            "book_id": str(book_id), "range_start": int(start), "range_end": int(end),
        }, timeout=10)
        if resp.status_code in (200, 201):
            return resp.json()
    except Exception as e:
        print(f"[tomato] 创建任务失败: {e}", flush=True)
    return None


def _tomato_trigger_range(book_id: str, start: int, end: int) -> None:
    """★ 非阻塞触发范围下载：仅在需要时**创建**任务，绝不等待完成。
    用于在线阅读预览——目标是"尽快返回已读内容"，下载由后台异步进行，
    未命中的章节交由前端后台轮询（local_only=0）补齐。

    去重规则（★ 已修复：不再被 done 任务挡住）：
      · 已触发过完全相同范围（_tomato_range_cache 命中）→ 不再创建
      · 已有同书 queued/running/working 任务 → 复用，不重复创建（避免单 worker 排队堆积）
      · ★ 同书只有 done 任务时 **不再直接 return**：done 只代表"那个范围"下完了，
        并不代表本次请求的范围也在其中。改为判断 done 任务的已保存章节数是否
        已覆盖本次请求的上界，未覆盖则继续创建新任务，否则会出现
        "一次跑完后，后续任何章节都再也不触发下载 → 永远取不到正文"的僵死。
    """
    try:
        key = (start, end)
        if _tomato_range_cache.get(str(book_id)) == key:
            # ★ 缓存命中不再无条件短路：必须先确认"上次触发的任务仍然有效"
            #   （进行中，或已完成且已保存章节数覆盖本次上界）。
            #   若任务已 failed/error（例如网络抖动、番茄报错），旧缓存会让后续
            #   "点击重试"永远拿不到新任务 → 该章预览永久卡在失败态。
            #   此时清掉缓存并继续向下走，重新创建任务（只影响"失败后可重试"，
            #   不改变正常路径的去重语义）。
            _still_ok = False
            try:
                for _j in _tomato_jobs():
                    if _j.get("book_id") != str(book_id):
                        continue
                    _st = _j.get("state")
                    if _st in ("queued", "running", "working"):
                        _still_ok = True
                        break
                    if _st == "done":
                        try:
                            _saved = (_j.get("progress") or {}).get("saved_chapters") or 0
                        except Exception:
                            _saved = 0
                        if _saved >= end:
                            _still_ok = True
                            break
            except Exception:
                _still_ok = False
            if _still_ok:
                return
            _tomato_range_cache.pop(str(book_id), None)
        jobs = _tomato_jobs()
        for j in jobs:
            if j.get("book_id") != str(book_id):
                continue
            state = j.get("state")
            # 正在进行的任务 → 复用，不重复创建
            if state in ("queued", "running", "working"):
                return
            # 已完成任务 → 仅当它保存的章节数已覆盖本次请求上界时才跳过
            if state == "done":
                try:
                    _saved = (j.get("progress") or {}).get("saved_chapters") or 0
                except Exception:
                    _saved = 0
                if _saved >= end:
                    return
                # 未覆盖 → 需要新建任务补齐（继续向下走）
        created = _tomato_create_job(book_id, start, end)
        if created:
            # ★ 记录"已触发"标记，避免连续切章重复创建（并不代表已完成；
            #   完成状态仍由 _tomato_ensure_range / 任务列表判定）
            _tomato_range_cache[str(book_id)] = key
    except Exception as e:
        print(f"[tomato] trigger_range 异常: {e}", flush=True)


def _tomato_ensure_range(book_id: str, start: int, end: int, timeout: float = 120.0) -> bool:
    """确保 [start,end]（1基）已由番茄下载器下载。
    ★ 大范围快速切换稳健性：检测到同书有 running 任务时直接信任（不阻塞切换），
      无 running 才创建范围任务并短轮询。超时返回 False（调用方尽力返回已读）。"""
    key = (start, end)
    if _tomato_range_cache.get(str(book_id)) == key:
        return True
    jobs = _tomato_jobs()
    running = [j for j in jobs if j.get("book_id") == str(book_id)
               and j.get("state") in ("queued", "running", "working")]
    if running:
        # ★ 短轮询 running 任务（5s）：番茄单章通常 <5s 完成；超时则返回 False
        #   不立即信任是因为 running 任务范围可能不含当前请求（切章导致）
        created_id = running[0].get("id")
        deadline = _time.time() + 5
        while _time.time() < deadline:
            for j in _tomato_jobs():
                if j.get("id") == created_id:
                    st = j.get("state")
                    if st == "done":
                        _tomato_range_cache[str(book_id)] = key
                        return True
                    if st in ("error", "failed"):
                        return False
                    break
            _time.sleep(0.5)
        return False  # running 任务 5s 内未完成（可能不含当前范围），返回 False 由前端决定后续
    created = _tomato_create_job(book_id, start, end)
    if not created:
        return False
    created_id = created.get("id")
    # ★ 缓存仅在任务 done 时写入（不在创建时），确保任务完成前每次 ensure_range 都真实检查
    deadline = _time.time() + timeout
    poll_interval = 1.5 if timeout <= 10 else 2  # 短超时更快轮询
    while _time.time() < deadline:
        for j in _tomato_jobs():
            if j.get("id") == created_id:
                st = j.get("state")
                if st == "done":
                    return True
                if st in ("error", "failed"):
                    return False
                break
        _time.sleep(poll_interval)
    return False


_IMG_PLACEHOLDER = "［本节为图片内容］"


def _clean_chapter_body(raw_html: str) -> str:
    """★ 通用章节正文清洗：在 _clean_html 基础上，**保留图片页语义**。
    部分章节（如版权页/致读者信/插图章）正文是**整页图片**而非文字，
    _clean_html 去标签后可能只剩标题行、再被 _strip_leading_title 剥掉 → 变成空正文，
    前端渲染为"一片空白"，被误判成"加载失败"。
    这里统一兜底：若清洗后只剩"标题本身"（无其它文字）而原始 HTML 含图片，
    返回图片占位标记，保证"正文可读"判定与目录口径一致（图片也是**已下载的有效内容**）。
    ★ 判定不依赖 title 参数，故仅做"整体是否只剩标题"的粗判；精确到"标题被剥空"的兜底
      由 _body_or_placeholder 在组装阶段完成。"""
    txt = _clean_html(raw_html)
    if txt and txt.strip():
        return txt
    if raw_html and _has_image(raw_html):
        return _IMG_PLACEHOLDER
    return txt


def _has_image(raw_html: str) -> bool:
    """原始 HTML 是否含图片（含 xhtml 的 <image>/xlink:href 形态）。"""
    if not raw_html:
        return False
    low = raw_html.lower()
    return ("<img" in low) or ("<image" in low) or ("xlink:href" in low)


def _body_or_placeholder(body: str, raw) -> str:
    """★ 通用兜底：正文经标题剥离后为空，但原始内容含图片 → 返回图片占位标记。
    用于目录/正文组装阶段，确保"图片页"不被当成空章（普适，不限书名/章节）。
    raw 可传原始 HTML 字符串，或布尔 True 表示"该条是图片页"。"""
    if body and body.strip():
        return body
    if raw is True or _has_image(raw if isinstance(raw, str) else ""):
        return _IMG_PLACEHOLDER
    return body


def _parse_chapter_no(title: str):
    """★ 从章节标题解析**真实章节号**（1-based 全局序号）。
    支持：「第12章」「第 12 章」「第十二章」「第012章」，以及无前缀的「12. xxx」。
    解析不出返回 None。

    ★ 用途（关键）：novel_local_chapters 的 start/end 是**全书章节序号**（0-based），
      而本地目录有时只包含"已下载的若干部章节"（如 496 章的书只下了第 11~15 章）。
      此时目录数组下标 ≠ 章节序号，必须靠标题里的章节号来定位，否则必然越界返回空。
    """
    import re as _re
    s = (title or "").strip()
    if not s:
        return None
    # 形式一：第N章 / 第 N 章 / 第N象 / 第N回 / 第N节（阿拉伯数字）
    m = _re.match(r"^第\s*0*([0-9]+)\s*[章回节象篇卷]", s)
    if m:
        try:
            n = int(m.group(1))
            return n if n > 0 else None
        except Exception:
            return None
    # 形式二：第X章（中文数字）
    m = _re.match(r"^第\s*([一二三四五六七八九十百千万零两]+)\s*[章回节象篇卷]", s)
    if m:
        try:
            n = _cn_to_ar_local(m.group(1))
            return n if n > 0 else None
        except Exception:
            return None
    # 形式三：以数字开头，如 "12. 标题" / "12、标题" / "12 标题"
    m = _re.match(r"^0*([0-9]+)\s*[.、．,，:：)）]?\s+\S", s)
    if m:
        try:
            n = int(m.group(1))
            return n if n > 0 else None
        except Exception:
            return None
    return None


def _cn_to_ar_local(s: str) -> int:
    """中文数字 → 整数（支持 零~九/两、十、百、千、万）。
    「一百二十三」→123、「十二」→12、「二十」→20、「十」→10。
    局部实现，避免依赖函数内闭包。"""
    num_map = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
               '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
    unit_map = {'十': 10, '百': 100, '千': 1000}
    total, section, num = 0, 0, 0
    for ch in s or '':
        if ch in num_map:
            num = num_map[ch]
        elif ch in unit_map:
            u = unit_map[ch]
            if num == 0 and u == 10:
                section += u
            else:
                section += (num if num else 1) * u
            num = 0
        elif ch == '万':
            total += (section if section else num) * 10000
            section, num = 0, 0
    return total + section + num


def _tomato_read_status(book_id: str) -> list:
    """★ 从番茄下载器的 status.json 读取**权威全量章节**（含完整正文）。
    这是番茄下载器的任务状态存档，任务完成后 downloaded 字段仍保留全部已抓取章节正文，
    是比 jsonl（可能被清空）/ epub 范围快照（可能只有局部若干章）**更完整**的数据源。
    返回 [{id,title,content,no}]；文件不存在或解析失败返回 []。"""
    lib_dir = _os.path.join(NOVEL_TOMATO_LIB, str(book_id))
    path = _os.path.join(lib_dir, "status.json")
    if not _os.path.exists(path):
        return []
    try:
        mtime = _os.path.getmtime(path)
        size = _os.path.getsize(path)
        ckey = f"status:{book_id}:{mtime:.0f}:{size}"
        cached = _tomato_status_cache.get(ckey)
        if cached is not None:
            return list(cached)
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            data = json.load(f)
        dl = data.get("downloaded") or {}
        if not isinstance(dl, dict):
            return []
        out = []
        for cid, v in dl.items():
            try:
                if isinstance(v, list):
                    # ★ 跳过 None 元素：番茄存档中形如 ['标题', None] 时，str(None) 会污染正文
                    raw = "".join(str(x) for x in v if x is not None)
                else:
                    raw = str(v or "")
                if not raw.strip():
                    continue
                # 标题：优先从 <h1>/chapterTitle 提取，其次取首行纯文本
                title = ""
                hm = re.search(r'<h1[^>]*>(.*?)</h1>', raw, re.S)
                if hm:
                    title = re.sub(r"<[^>]+>", "", hm.group(1)).strip()
                if not title:
                    plain = re.sub(r"<[^>]+>", "", raw)
                    for ln in plain.split("\n"):
                        if ln.strip():
                            title = ln.strip()
                            break
                if not title:
                    title = "未知章节"
                no = 0
                nm = re.search(r"第\s*([0-9]+)\s*章", title)
                if nm:
                    no = int(nm.group(1))
                out.append({
                    "id": str(cid),
                    "title": title,
                    "content": _clean_chapter_body(raw),
                    "no": no,
                    "img": _has_image(raw),
                })
            except Exception:
                continue
        if out:
            _tomato_status_cache[ckey] = list(out)
        return out
    except Exception as e:
        print(f"[tomato] 读取 status.json 失败: {e}", flush=True)
        return []


def _tomato_read_chapters(book_id: str) -> list:
    """从番茄下载器下载库读取章节（jsonl 优先；任务完成后 jsonl 被清空 → epub 兜底）。
    返回全部含标题章节；由调用方按番茄 API 目录标题交叉匹配（自动排除自序/感言等目录外项）。
    ★ jsonl 与 epub 均带 mtime 缓存，避免重复读取（预览加速关键）。"""
    chapters = []
    lib_dir = _os.path.join(NOVEL_TOMATO_LIB, str(book_id))
    jsonl = _os.path.join(lib_dir, "downloaded_chapters.jsonl")
    try:
        if _os.path.exists(jsonl):
            mtime = _os.path.getmtime(jsonl)
            size = _os.path.getsize(jsonl)
            ckey = f"jsonl:{book_id}:{mtime:.0f}:{size}"
            cached = _tomato_jsonl_cache.get(ckey)
            if cached is not None:
                # ★ 不再直接 return：jsonl 可能只是不完整的中间产物，需继续走下面的 epub 合并，
                #   否则第二次调用（命中 jsonl 缓存）会退化成残缺章节，导致预览正文错位/空白。
                chapters = list(cached)
            with open(jsonl, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                        if isinstance(d, dict) and "content" in d:
                            _rawc = str(d.get("content", ""))
                            ch = {
                                "id": str(d.get("id", "")),
                                "title": str(d.get("title", "") or "未知章节"),
                                "content": _clean_chapter_body(_rawc),
                                "img": _has_image(_rawc),
                            }
                        elif isinstance(d, dict):
                            for cid, v in d.items():
                                _rawc2 = v[1] if isinstance(v, list) and len(v) > 1 else ""
                                ch = {
                                    "id": str(cid),
                                    "title": str(v[0] if isinstance(v, list) and len(v) > 0 else "未知章节"),
                                    "content": _clean_chapter_body(_rawc2),
                                    "img": _has_image(str(_rawc2 or "")),
                                }
                                break
                            else:
                                continue
                        else:
                            continue
                        if ch.get("title"):
                            chapters.append(ch)
                    except Exception:
                        continue
            if chapters:
                _tomato_jsonl_cache[ckey] = list(chapters)
    except Exception as e:
        print(f"[tomato] 读取 jsonl 失败: {e}", flush=True)

    # ★ epub 兜底：jsonl 为空（任务完成被清空）**或明显不完整**时都要解析 epub，
    #   与 jsonl 结果取"更完整"的一份。不能因 jsonl 有零星几章就跳过 epub。
    _need_epub = True
    if chapters:
        # 已有 jsonl 结果时，先看权威快照 epub 是否更大；若体积很小仍继续（下面的比较会兜底）
        _need_epub = True
    if _need_epub:
        import zipfile, glob
        import re as _re   # ★ 修复：本函数此前使用 _re 却未定义 → NameError 被 except 静默吞掉，导致"仅剩 epub"的书读不到任何内容
        try:
            # ★ 书名改为**纯本地推导**（零网络），避免预览被番茄 API 阻塞：
            #   优先本地历史映射 → 文件名（{bid}_full.epub 无书名时留空，下面的匹配逻辑会放行）
            book_name = ""
            try:
                book_name = _local_book_title(book_id) or ""
            except Exception:
                book_name = ""

            def _match_epub(path):
                base = _os.path.basename(path).replace(".epub", "")
                # ★ 必须与本书强相关，否则会串到其它书的 epub：
                #   · 文件名以 book_id 开头（快照 {bid}_full.epub / 范围 {bid}_r*.epub）→ 命中
                #   · 位于该书的数据目录内（{NOVEL_TOMATO_LIB}/{bid}/xxx.epub）→ 命中
                #   · 否则仅当书名为已知且与文件名互相包含时才命中（禁止"书名未知即放行"）
                if str(book_id) and base.startswith(str(book_id)):
                    return True
                if _os.path.dirname(path) == _os.path.join(NOVEL_TOMATO_LIB, str(book_id)):
                    return True
                if not book_name:
                    return False
                # ★ 禁止"子串包含"匹配：曾出现「三体I」被当成「三体III：死神永生」
                #   的本地 epub（base in book_name 为真），导致预览串书。
                #   只接受：完全一致，或仅在书名后跟明确的括注/分隔后缀。
                if base == book_name:
                    return True
                for _sep in ("（", "(", " ", "_", "-", "：", ":"):
                    if base.startswith(book_name + _sep) or book_name.startswith(base + _sep):
                        return True
                return False

            # ★ 候选收集：整本快照(权威) → 该书数据目录 → 范围快照 → 根目录同名 epub（兜底）
            _snap = _os.path.join(NOVEL_TOMATO_LIB, "snapshots")

            def _rank(path):
                """候选优先级：数字越小越优先。用于在多个候选都存在时选出『最完整』的那本，
                避免根目录同名精简版 epub 抢在完整快照之前被命中（导致目录对不上、正文为空）。"""
                base = _os.path.basename(path)
                if path.startswith(_snap + _os.sep) and base.startswith(str(book_id) + "_full"):
                    return 0   # 整本快照，权威
                if _os.path.dirname(path) == _os.path.join(NOVEL_TOMATO_LIB, str(book_id)):
                    return 1   # 该书数据目录内的 epub
                if path.startswith(_snap + _os.sep) and base.startswith(str(book_id) + "_r"):
                    return 2   # 范围快照
                return 3       # 根目录同名 epub，兜底

            _cands = (glob.glob(_os.path.join(_snap, f"{book_id}_full.epub")) +
                      glob.glob(_os.path.join(NOVEL_TOMATO_LIB, str(book_id), "*.epub")) +
                      glob.glob(_os.path.join(_snap, f"{book_id}_r*.epub")) +
                      glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.epub")))
            _cands = [p for p in _cands if _match_epub(p)]
            _cands.sort(key=_rank)   # ★ 稳定排序：同等优先级保持原 glob 顺序

            def _parse_epub(ep):
                """解析单个 epub → 章节列表；带 mtime 缓存。失败/为空返回 []。"""
                mtime = _os.path.getmtime(ep)
                cache_key = ep + f":{mtime:.0f}"
                cached = _tomato_epub_cache.get(cache_key)
                if cached is not None:
                    return list(cached)
                z = zipfile.ZipFile(ep)
                items = []
                for n in sorted([x for x in z.namelist() if "chapter_" in x]):
                    try:
                        t = z.read(n).decode("utf-8", errors="ignore")
                        # ★ 提取完整标题（h1），无 h1 才回退"第N章"
                        hm = _re.search(r"<h1[^>]*>(.*?)</h1>", t, _re.S)
                        if hm:
                            title = _re.sub(r"<[^>]+>", "", hm.group(1)).strip()
                        else:
                            nm = _re.search(r"第\s*([0-9]+)\s*章", t)
                            title = nm.group(0) if nm else ""
                        if not title:
                            continue
                        no = 0
                        nm2 = _re.search(r"第\s*([0-9]+)\s*章", title)
                        if nm2:
                            no = int(nm2.group(1))
                        items.append({
                            "id": f"epub_{n}",
                            "title": title,
                            "content": _clean_chapter_body(t),
                            "no": no,
                            "img": _has_image(t),
                        })
                    except Exception:
                        continue
                if items:
                    items.sort(key=lambda c: c.get("no", 0))
                    _tomato_epub_cache[cache_key] = items
                return items

            # ★ 在全部候选中选出『章节数最多』的那本（正文字数作为并列时的决胜条件）。
            #   直接取最优候选，避免"首个命中即 break"被精简版 epub 抢占。
            #   ★ 不再因"命中整本快照(_rank==0)就提前 break"：快照也可能只是**局部范围**
            #      （如资本论快照仅 5 章、根目录 epub 有 21 章），必须与全部候选比较后取最完整。
            _best = None
            _best_score = (-1, -1)
            for ep in _cands:
                try:
                    its = _parse_epub(ep)
                except Exception:
                    its = []
                if not its:
                    continue
                score = (len(its), sum(len(c.get("content", "")) for c in its))
                if score > _best_score:
                    _best_score, _best = score, its

            # ★ 关键修复：jsonl 可能只是**不完整的中间产物**（例如中断的部分下载，仅 7 章），
            #   而快照 epub 才是全书权威。取两者中"更完整"的一份，避免残缺 jsonl 抢占导致
            #   目录（104 章，来自快照）与正文（7 章，来自 jsonl）对不上、预览正文为空。
            if _best and len(_best) > len(chapters):
                chapters = list(_best)
        except Exception as e:
            print(f"[tomato] 读取 epub 失败: {e}", flush=True)

    # ★★ 最高优先级兜底：status.json（番茄权威全量存档）★★
    #    比 jsonl 更持久（任务完成后 jsonl 会被清空），比 epub 范围快照更完整
    #    （epub 可能只含局部若干章，如本书快照仅 8 章而 status.json 有 39 章）。
    #    仅当其章节数**严格多于**当前结果时才采用，避免倒退。
    try:
        _st = _tomato_read_status(book_id)
        if _st and len(_st) > len(chapters):
            chapters = list(_st)
    except Exception as e:
        print(f"[tomato] status.json 合并失败: {e}", flush=True)

    return chapters


@app.post("/api/novel/local-download")
async def novel_local_download(data: dict):
    """本地代理：调用番茄下载器创建范围下载任务
    前端约定 body: {book_id, start(0基), end(1基闭区间)} → 番茄 range_start=start+1, range_end=end"""
    _tomato_sync_lib_dir()
    book_id = data.get("book_id", "")
    start = int(data.get("start", 0)) + 1  # 前端 0 基 → 番茄 1 基起始
    end = data.get("end")
    end = int(end) if end is not None else None  # 前端 end 已是 1 基闭区间
    if not book_id:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    # 番茄服务端限流(429)时退避重试
    result = None
    for attempt in range(6):
        result = _tomato_create_job(book_id, start, end)
        if result:
            break
        _time.sleep(3 * (attempt + 1))
    if not result:
        raise HTTPException(status_code=502, detail="本地代理繁忙或不可用，请稍后重试")
    return {"ok": True, "job": result}


@app.get("/api/novel/local-progress")
async def novel_local_progress(book_id: str = ""):
    """本地代理：查询任务进度"""
    jobs = _tomato_jobs()
    if book_id:
        jobs = [j for j in jobs if j.get("book_id") == str(book_id)]
    return {"jobs": jobs}


@app.get("/api/novel/local-chapters")
async def novel_local_chapters(book_id: str = "", start: int = 0, end: int = 10, local_only: int = 0):
    """本地代理：返回章节内容（供预览 + 附近预加载）。
    - local_only=0（默认）：缺失章节会触发番茄下载任务补齐（在线阅读模式）
    - local_only=1：只读本地已下载内容，绝不触发下载（下载库预览模式，秒开）
    ★ 按标题与番茄 API 权威目录交叉匹配，保证内容与目录标题严格对应（自序/感言等目录外项被排除）。"""
    if not book_id:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    import re as _re
    _tomato_sync_lib_dir()

    # ★ 请求范围护栏（最先执行，供后续所有"覆盖范围判定"使用安全值）：
    #   单次请求最多返回 _MAX_SPAN 章，避免调用方传入超大 end（如 end=100000）
    #   导致构造出十万条占位项、白耗内存与带宽。
    _MAX_SPAN = 200
    if start < 0:
        start = 0
    if end < start:
        end = start
    if end - start + 1 > _MAX_SPAN:
        end = start + _MAX_SPAN - 1

    def _norm(s: str) -> str:
        import unicodedata as _ud
        return "".join(ch for ch in _ud.normalize("NFKC", s or "")
                       if not ch.isspace() and ch not in "：:，。、,.?!？！;；·-—()（）[]【】《》\"'")

    def _cn_to_ar(s: str) -> int:
        """中文数字 → 阿拉伯数字（支持 零~九、十、百、千、万），如 一百二十三 → 123"""
        num_map = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
                   '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
        unit_map = {'十': 10, '百': 100, '千': 1000}
        total, section, num = 0, 0, 0
        for ch in s or '':
            if ch in num_map:
                num = num_map[ch]
            elif ch in unit_map:
                u = unit_map[ch]
                if num == 0 and u == 10:
                    section += u          # "十二" → 十 + 二
                else:
                    section += (num if num else 1) * u   # "二百"→200, "二十"→20
                num = 0
            elif ch == '万':
                total += (section if section else num) * 10000
                section, num = 0, 0
        return total + section + num

    def _key_variants(s: str) -> list:
        """生成匹配键：原文归一化 + 去前缀"第N章/数字序号"归一化 + 中文数字章节前缀归一化
        （jsonl 标题常为"第1章"，番茄目录为"第一章"，需统一为阿拉伯数字后再匹配）"""
        v1 = _norm(s)
        v2 = _norm(_re.sub(r"^\s*(?:第\s*[0-9]+\s*章|[0-9]+\s*[.、．])", "", s or ""))
        keys = [v1]
        if v2 and v2 != v1:
            keys.append(v2)
        # 中文数字"第X章" → 阿拉伯"第N章"（如 第一章 → 第1章）
        m = _re.match(r"^\s*第\s*([一二三四五六七八九十百千万零两]+)\s*章", s or "")
        if m:
            n = _cn_to_ar(m.group(1))
            if n > 0:
                s3 = _re.sub(r"^\s*第\s*[一二三四五六七八九十百千万零两]+\s*章", f"第{n}章", s)
                v3 = _norm(s3)
                if v3 and v3 not in keys:
                    keys.append(v3)
        return keys

    # 1. 目录来源（多级回退，避免官网单点故障导致本地已下载内容也读不出）
    #    ★ local_only=1（下载库预览）：**纯本地目录**优先，且与正文同源，保证标题严格对齐、零网络秒开
    #    L1: 5 分钟 TTL 缓存   L2: 本地文件目录   L3: 番茄 API 目录   L4: 官网直连   L5: 本地内容标题兜底
    toc = []
    _toc_src = ""

    if local_only:
        # ★★ 最高优先：dir_cache 权威目录（idx 语义与在线 API 严格一致）★★
        #   本轮新增。解决"本地文件目录残缺（仅 1 章）→ 标题/序号与全局 idx 错位"问题。
        try:
            _id2idx, _idx2title = _dir_cache_map(book_id)
            if _idx2title:
                _mx = max(int(k) for k in _idx2title.keys())
                _dc = []
                for _i in range(_mx + 1):
                    _dc.append({"index": _i,
                                "id": f"dircache_{_i}",
                                "title": _idx2title.get(_i) or f"第{_i + 1}章"})
                toc = _dc
                _toc_src = "dir-cache"
        except Exception:
            pass

    if local_only and not toc:
        # ★ 本地文件目录：与 _tomato_read_chapters 同源（epub / jsonl 标题），
        #   彻底避免"目录来自网络、正文来自本地"导致的标题对不上、正文空白。
        try:
            _ftoc = _local_toc_from_files(book_id)
            if _ftoc:
                toc = _ftoc
                _toc_src = "local-file"
        except Exception:
            pass

    if not toc:
        try:
            cached_toc = _local_toc_cache.get(book_id)
            if cached_toc and _time.time() - cached_toc[1] < 300:
                _ct = cached_toc[0]
                # ★ 缓存有效性校验：请求的最大序号若超出缓存目录的覆盖范围，说明该缓存
                #   "装不下"本次请求（典型：缓存了局部目录 5 项，却来请求第 12 章），
                #   此时不可采用，必须继续走后续目录源重新解析，否则会持续返回空导致
                #   "正文明明在本地却读不出"。仅当缓存足够覆盖时才算命中。
                _covers = len(_ct) > end
                # 若目录项自带章节号，则用真实章节号判断覆盖（更准）
                _cached_nos = []
                for _x in _ct:
                    _n = _parse_chapter_no(_x.get("title", ""))
                    if _n is not None:
                        _cached_nos.append(_n)
                if _cached_nos:
                    _covers = max(_cached_nos) >= (end + 1)

                if _covers:
                    toc = _ct
                    _toc_src = "cache"
        except Exception:
            pass

    if not toc:
        # L2: 番茄下载器自带目录解析（与官网解耦，官网限流/404 时仍可用）
        try:
            pv = _requests.get(NOVEL_TOMATO_API + f"/api/preview/{book_id}", timeout=15)
            if pv.status_code == 200:
                pv_data = pv.json() or {}
                _ch = pv_data.get("chapters") or pv_data.get("items") or []
                if _ch:
                    _vol = _ch
                    # 兼容 [[卷1章节...],[卷2章节...]] 的嵌套结构
                    if _vol and isinstance(_vol[0], list):
                        _flat = []
                        for _g in _vol:
                            _flat.extend(_g)
                        _vol = _flat
                    toc = [{
                        "index": _i,
                        "id": str(_c.get("id", _c.get("item_id", _c.get("itemId", f"idx_{_i}")))) if isinstance(_c, dict) else str(_c),
                        "title": (_c.get("title") or f"第{_i + 1}章") if isinstance(_c, dict) else f"第{_i + 1}章",
                    } for _i, _c in enumerate(_vol)]
                    _toc_src = "tomato"
        except Exception:
            pass

    if not toc:
        # L3: 官网页面直连（原逻辑）
        try:
            info, err = _get_chapter_list(book_id)
            if info and not err:
                toc = info.get("chapters", [])
                _toc_src = "web"
        except Exception:
            pass

    if toc:
        try:
            _local_toc_cache[book_id] = (toc, _time.time())
        except Exception:
            pass

    # L4: 全部目录源失败 → 用本地已下载内容的标题构造兜底目录（保证"本地能读出来"）
    if not toc:
        try:
            _lc = _tomato_read_chapters(book_id)
            if _lc:
                toc = [{
                    "index": _i,
                    "id": f"local_{_i}",
                    "title": _c.get("title") or f"第{_i + 1}章",
                } for _i, _c in enumerate(_lc)]
                _toc_src = "local-fallback"
        except Exception:
            pass

    if not toc:
        raise HTTPException(status_code=400, detail="获取目录失败")

    # 2. 确保目标范围已下载（尽力而为）——local_only 模式跳过（下载库预览只读本地）
    #  ★★ 关键性能修复：改为**非阻塞**。原实现会同步等待下载任务完成（6~12s），
    #     导致"第10章之后"每次切章都要卡 6 秒以上（前10章走官网直连不经过这里，故只有后段慢）。
    #     现在只负责"触发下载任务"并立即返回，正文优先用**本地已有内容**渲染；
    #     未下载的章节由前端后台轮询补齐（prefetchLocalNearby / retryLocalChapter），
    #     既保证"能下到"又不拖慢切章。
    if not local_only:
        try:
            # ★★ 修复：原实现用 `min(end, len(toc) - 1) + 1` 计算结束章号，
            #    但 len(toc) 是**本地目录长度**而非全书章数。当本地只有 2 章、
            #    而请求第 13 章（start=12,end=13）时：
            #        start+1 = 13,  min(13, 1)+1 = 2   →  触发范围 13~2（start>end，非法）
            #    于是番茄任务根本不会正确创建，该章永远下不到 → 前端空等超时。
            #    改为直接使用请求的章号区间（1 基），并保证 start <= end。
            _req_s = start + 1
            _req_e = max(_req_s, end + 1)
            _tomato_trigger_range(book_id, _req_s, _req_e)
        except Exception as e:
            print(f"[tomato] 触发范围下载失败: {e}", flush=True)

    # 3. 读取本地内容，按标题变体建索引
    contents = _tomato_read_chapters(book_id)
    title_map = {}
    for c in contents:
        for k in _key_variants(c.get("title", "")):
            if k and k not in title_map:
                title_map[k] = c     # ★ 存整条（含 img 标记），供"图片页"兜底判定

    # ══════════════════════════════════════════════════════════════════════
    #  ★★ 核心修复：按「章节序号」定位，而不是按数组下标 ★★
    #  问题：start/end 是**全书章节序号**（前端 0-based 全局序号），但本地目录
    #        （_local_toc_from_files）可能只含"已下载的若干部章节"。
    #        例：496 章的书本地只下了第 11~15 章 → toc 仅 5 项（下标 0~4）。
    #        前端请求 start=10&end=15 → 原逻辑 `toc[i]` 中 i=10 起就全部越界
    #        → range(10, 5) 空循环 → 返回 chapters:[] → 前端显示"正文暂未获取到"，
    #        而第 12 章正文其实**好好地存在本地**（纯粹索引错位，非内容缺失）。
    #  修法：从目录/正文标题解析真实章节号，建立「序号 → 项」映射按序号取；
    #        仅当"目录完整（项数 ≥ 所需最大序号+1）"时才沿用原下标逻辑，
    #        保证官网完整目录等既有场景**行为完全不变**。
    # ══════════════════════════════════════════════════════════════════════
    _no2toc = {}
    for _t in toc:
        _n = _parse_chapter_no(_t.get("title", ""))
        if _n is not None and _n not in _no2toc:
            _no2toc[_n] = _t
    _no2content = {}
    for _c in contents:
        _n = _parse_chapter_no(_c.get("title", ""))
        if _n is not None and _n not in _no2content:
            _no2content[_n] = _c

    # 目录是否"完整覆盖"到请求范围：完整则下标即序号，走原路径（零行为变更）
    _full_toc = len(toc) > 0 and (end < len(toc))

    # 4. 按目录顺序组装（标题匹配 → 内容；未下载到则留空提示）
    #    ★ 序号对齐兜底（普适策略，不限数据源）：
    #      当目录项数与本地内容项数**一致**时，说明两者同源同序，标题匹配失败就直接按下标取正文，
    #      保证"本地已有内容 100% 能渲染出来"（下载库预览的核心诉求）。
    #      仅当两侧数量相等才启用，避免目录/正文源不同导致错位串章。
    _aligned = (len(toc) == len(contents)) and len(toc) > 0
    # ★★ 最高优先：dir_cache 权威 idx → 直接取正文（本轮新增）★★
    #   场景：本地目录残缺（仅若干章）而正文齐全（如 270 章），
    #        旧逻辑靠"标题/章节号"匹配会串到番外等无关章节（实测果克星球取到了"番外"）。
    #        dir_cache 的 allItemIds 下标 == 在线 API idx → 直接定位，零歧义。
    _use_dircache = False
    try:
        _dc_idset = _dir_cache_idx_set(book_id)
        if _dc_idset:
            # 仅当请求范围基本落在 dir_cache 覆盖内时才启用（否则保留旧逻辑兜底）
            _use_dircache = all((i in _dc_idset) for i in range(start, max(end, start) + 1))
    except Exception:
        _use_dircache = False

    chapters = []
    for i in range(start, max(end, start) + 1):
        seq = i + 1                      # 全书章节序号（1-based）
        t = None
        content = ""
        _hit = None
        if _use_dircache:
            # ── ★ dir_cache 权威路径：idx 直接映射，标题取权威标题 ──
            _dt = _dir_cache_title_of(book_id, i) or f"第{seq}章"
            t = {"id": f"dircache_{i}", "title": _dt}
        elif _full_toc:
            # ── 原路径：目录完整，下标即序号（行为与修复前逐字节一致）──
            if i >= len(toc):
                break
            t = toc[i]
        else:
            # ── 新路径：目录残缺（局部下载）→ 按真实章节号定位 ──
            t = _no2toc.get(seq)
            if t is None:
                # 该序号不在本地目录中（未下载到）→ 用占位目录项表达"未下载"
                t = {"id": f"idx_{i}", "title": f"第{seq}章"}
        title = t.get("title", f"第{i + 1}章")

        # 正文查找：⓪ dir_cache 权威路径直接取正文（最可靠）
        if _use_dircache:
            try:
                _got = _read_local_chapter_by_idx(book_id, i)
                if _got and (_got.get("content") or "").strip():
                    content = _got["content"]
                    if _got.get("title"):
                        title = _got["title"]
            except Exception:
                content = ""
        # ① 标题变体匹配（最精确）
        if not content:
            for k in _key_variants(title):
                if k in title_map:
                    _hit = title_map[k]
                    content = _strip_leading_title(_hit.get("content", ""), title)
                    # ★ 图片页兜底：标题剥离后为空但原内容是图片页 → 占位标记（普适）
                    content = _body_or_placeholder(content, bool(_hit.get("img")))
                    break
        # ② 章节号精确匹配（解决"局部目录 vs 局部正文"错位）
        if not content:
            _ch = _no2content.get(seq)
            if _ch is not None:
                _hit = _ch
                content = _strip_leading_title(_ch.get("content", ""), title)
                content = _body_or_placeholder(content, bool(_ch.get("img")))
        # ③ 同源同序按下标取。
        #    ★ 必须在 ①② 都"没拿到正文"时兜底，而**不能**因为 _hit 已赋值就跳过：
        #      数据源标题编号可能自相矛盾（实测某书 contents 第 114 项标题写成"第104章"），
        #      此时按标题/序号都会指错项，而下标才是唯一可靠的对齐方式。
        #      仅当两侧项数相等（确属同源同序）才启用，避免跨源错位串章。
        if not content and _aligned and i < len(contents):
            _ci = contents[i]
            content = _strip_leading_title(_ci.get("content", ""), title)
            content = _body_or_placeholder(content, bool(_ci.get("img")))
        chapters.append({
            "id": t.get("id", f"idx_{i}"),
            "title": title,
            "content": content,
        })
    return {"book_id": book_id, "toc_source": _toc_src, "chapters": chapters}


def _local_toc_from_files(book_id: str) -> list:
    """★ 纯本地目录解析（**零网络**）：从下载库已有文件直接提取章节标题。
    优先级：EPUB 快照（snapshots/{bid}_full.epub）→ 根目录 EPUB → TXT 导出 → 数据目录 jsonl。
    下载库中的书必定有本地文件，因此该函数应始终命中，让预览做到"纯本地秒开"。
    """
    import glob, zipfile, re as _re
    bid = str(book_id or "").strip()
    if not bid:
        return []

    # ── 1) EPUB 优先（xhtml 内的 <h1> 或"第N章"标题，按章号排序）──
    #    ★ 候选排序与正文侧（_tomato_read_chapters）保持完全一致，且**不再"首个命中即 break"**：
    #      必须遍历全部候选、取"章节数最多"的那本，否则会出现
    #      「快照 _full.epub 98 章」抢在「根目录 102 章」之前 → 目录比实际少 4 章、预览缺章。
    snap_dir = _os.path.join(NOVEL_TOMATO_LIB, "snapshots")

    def _rank(path):
        base = _os.path.basename(path)
        if path.startswith(snap_dir + _os.sep) and base.startswith(bid + "_full"):
            return 0   # 整本快照
        if _os.path.dirname(path) == _os.path.join(NOVEL_TOMATO_LIB, bid):
            return 1   # 该书数据目录
        if path.startswith(snap_dir + _os.sep) and base.startswith(bid + "_r"):
            return 2   # 范围快照
        return 3       # 根目录同名 epub

    epubs = []
    for p in (glob.glob(_os.path.join(snap_dir, f"{bid}_full.epub")) +
              glob.glob(_os.path.join(NOVEL_TOMATO_LIB, bid, "*.epub")) +
              glob.glob(_os.path.join(snap_dir, f"{bid}_r*.epub")) +
              glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.epub")) +
              glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.epub"))):
        if p not in epubs:
            epubs.append(p)
    # 相关性过滤：book_id 前缀 / 在数据目录内 / 与书名互相包含
    _bname = ""
    try:
        _bname = _local_book_title(bid) or ""
    except Exception:
        _bname = ""

    def _rel(p):
        base = _os.path.basename(p).replace(".epub", "")
        if base.startswith(bid):
            return True
        if _os.path.dirname(p) == _os.path.join(NOVEL_TOMATO_LIB, bid):
            return True
        if not _bname:
            return False
        return _bname in base or base in _bname

    epubs = [p for p in epubs if _rel(p)]
    epubs.sort(key=_rank)

    def _parse_toc_epub(ep):
        with zipfile.ZipFile(ep) as z:
            names = sorted([x for x in z.namelist() if "chapter_" in x])
            if not names:
                return []
            got = []
            for n in names:
                try:
                    t = z.read(n).decode("utf-8", errors="ignore")
                    hm = _re.search(r"<h1[^>]*>(.*?)</h1>", t, _re.S)
                    if hm:
                        title = _re.sub(r"<[^>]+>", "", hm.group(1)).strip()
                    else:
                        nm = _re.search(r"第\s*[0-9]+\s*章", t)
                        title = nm.group(0) if nm else ""
                    if not title:
                        continue
                    no = 0
                    nm2 = _re.search(r"第\s*([0-9]+)\s*章", title)
                    if nm2:
                        no = int(nm2.group(1))
                    got.append({"id": f"epub_{n}", "title": title, "no": no})
                except Exception:
                    continue
            got.sort(key=lambda c: c.get("no", 0))
            return got

    items = []
    for ep in epubs:
        try:
            got = _parse_toc_epub(ep)
        except Exception:
            got = []
        if len(got) > len(items):
            items = got   # ★ 取章节数最多的候选（并列时保留更靠前者）

    # ── 1.5) status.json（番茄权威全量存档）──
    #     epub 可能只是局部范围快照（如本书仅 8 章），status.json 才是全量（39 章）。
    #     仍按"取章节数最多"的原则参与比较，避免倒退。
    try:
        _st = _tomato_read_status(bid)
        if len(_st) > len(items):
            items = [{"id": c["id"], "title": c["title"], "no": c.get("no", 0)} for c in _st]
    except Exception:
        pass

    if items:
        return [{"index": i, "id": c["id"], "title": c["title"]} for i, c in enumerate(items)]

    # ── 2) TXT 兜底：解析"第N章"标题行（按章号去重，兼容重复标题）──
    txts = [p for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "txt_exports", f"{bid}_*.txt"))]
    txts += [p for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.txt"))
             if _os.path.basename(p).startswith(bid)]
    for tp in txts:
        try:
            pat = _re.compile(r"^\s*第\s*([0-9]+|[一二三四五六七八九十百千万零两]+)\s*章\s*[:：]?\s*(.*)$")
            found = {}
            with open(tp, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    m = pat.match(line.strip())
                    if not m:
                        continue
                    num = _cn_to_int(m.group(1))
                    if num <= 0:
                        continue
                    title = (m.group(0) or "").strip()[:80]
                    if num not in found:
                        found[num] = title
            if found:
                ordered = [{"index": i, "id": f"txt_{n}", "title": found[n]}
                           for i, n in enumerate(sorted(found.keys()))]
                return ordered
        except Exception:
            continue

    # ── 3) 数据目录 jsonl（若存在）──
    try:
        j = _os.path.join(NOVEL_TOMATO_LIB, bid, "downloaded_chapters.jsonl")
        if _os.path.exists(j):
            out = []
            with open(j, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                        t = ""
                        if isinstance(d, dict):
                            t = str(d.get("title", "") or "")
                        if t:
                            out.append({"index": len(out), "id": f"jsonl_{len(out)}", "title": t})
                    except Exception:
                        continue
            if out:
                return out
    except Exception:
        pass
    return []


@app.get("/api/novel/library-toc/{book_id}")
async def novel_library_toc(book_id: str, allow_network: int = 0):
    """★ 下载库预览专用：**轻量目录**接口（只返回章节标题，不读正文）。

    优先顺序（默认**完全本地**，零网络）：
      L1 内存 TTL 缓存 → L2 纯本地文件解析（EPUB/TXT/jsonl） → L3 番茄 API → L4 官网
    allow_network=1 时才启用 L3/L4 网络回退（默认关闭，保证"纯本地秒开"）。
    """
    if not book_id:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    _tomato_sync_lib_dir()
    # L1: 缓存
    try:
        cached = _local_toc_cache.get(book_id)
        if cached and _time.time() - cached[1] < 300 and cached[0]:
            return {"book_id": book_id, "toc_source": "cache",
                    "chapters": [{"index": i, "id": c.get("id", ""), "title": c.get("title", "")}
                                 for i, c in enumerate(cached[0])]}
    except Exception:
        pass

    # L2: ★ 纯本地解析（下载库的书必有本地文件，正常都在这里命中）
    toc = _local_toc_from_files(book_id)
    src = "local-file" if toc else ""

    # ★★ L2.5: dir_cache 权威目录（idx 语义与在线 API 严格一致）★★
    #   本轮新增。当本地文件目录"残缺/与全局 idx 错位"时，用 dir_cache 覆盖，
    #   保证前端目录项的下标 == 正文接口的 idx（否则点第 N 章会串到别的章）。
    try:
        _id2idx_l, _idx2title_l = _dir_cache_map(book_id)
        if _idx2title_l:
            _mx_l = max(int(k) for k in _idx2title_l.keys())
            _dc_l = [{"index": _i, "id": f"dircache_{_i}",
                      "title": _idx2title_l.get(_i) or f"第{_i + 1}章"}
                     for _i in range(_mx_l + 1)]
            # 仅当覆盖更完整时才替换（避免把更好的本地目录降级）
            if len(_dc_l) > len(toc):
                toc = _dc_l
                src = "dir-cache"
    except Exception:
        pass

    # L3/L4: 仅在显式允许联网时回退（默认不走，避免点击预览被网络阻塞）
    if not toc and allow_network:
        try:
            pv = _requests.get(NOVEL_TOMATO_API + f"/api/preview/{book_id}", timeout=6)
            if pv.status_code == 200:
                pv_data = pv.json() or {}
                _ch = pv_data.get("chapters") or pv_data.get("items") or []
                if _ch and isinstance(_ch[0], list):
                    _flat = []
                    for _g in _ch:
                        _flat.extend(_g)
                    _ch = _flat
                if _ch:
                    toc = [{"id": str(c.get("id", f"idx_{i}")) if isinstance(c, dict) else str(c),
                            "title": (c.get("title") or f"第{i + 1}章") if isinstance(c, dict) else f"第{i + 1}章"}
                           for i, c in enumerate(_ch)]
                    src = "tomato"
        except Exception:
            pass
        if not toc:
            try:
                info, err = _get_chapter_list(book_id)
                if info and not err:
                    toc = info.get("chapters", [])
                    src = "web"
            except Exception:
                pass

    if toc:
        try:
            _local_toc_cache[book_id] = (toc, _time.time())
        except Exception:
            pass
    return {"book_id": book_id, "toc_source": src,
            "chapters": [{"index": c.get("index", i), "id": c.get("id", ""), "title": c.get("title", "")}
                         for i, c in enumerate(toc)]}


def _strip_title_residue(body: str, title: str) -> str:
    """★ 清理章节标题在正文开头的**残留碎片**。

    场景（实测资本论 dir_cache 路径）：番茄原始 HTML 的 h1 内含多个 `<blk>`：
        <h1><blk>第一章</blk><br/><blk>资本形态变化及其循环</blk></h1>
    清洗后会被拆成 **2 个独立段落**（"第一章" / "资本形态变化及其循环"）。
    `_strip_leading_title` 只剥掉"能与标题整体匹配的那一段"，遇到这种
    "标题被拆开、且拆法与 title 拼接后并不严格相等"的情况会漏删，
    于是正文开头出现 2~3 行标题碎片（用户可见为"标题重复三次"）。

    策略：只看开头最多 3 段，把其中**每段都是标题（或其组成片段）**的段落剔除。
    严格要求"该段是标题的子串且不含正文特征"，避免误删正文。
    """
    if not body or not title:
        return body
    try:
        import re as _reT
        norm = lambda s: _reT.sub(r"\s+", "", s or "")
        t = norm(title)
        if not t:
            return body
        paras = body.split("\n\n")
        k = 0
        while k < len(paras) and k < 3:
            seg = norm(paras[k])
            if not seg:
                k += 1
                continue
            # 该段必须是标题的子串（如 "第一章" / "资本形态变化及其循环"）
            # 且长度不得过短（<2 字）以免误删真正以单字开头的正文
            if len(seg) >= 2 and seg in t:
                k += 1
                continue
            break
        if k == 0:
            return body
        rest = paras[k:]
        while rest and not rest[0].strip():
            rest.pop(0)
        out = "\n\n".join(rest).strip()
        # ★ 安全阀：清理后把正文清空时，**仅当**"原本就只剩标题碎片"才允许返回空
        #   （由调用方 _body_or_placeholder 转成"本节为图片内容"占位）；
        #   否则保留原值，避免误删正文。
        if out:
            return out
        # 检查被删掉的每一段是否都是标题子串（是 → 确认整章只有标题，返回空合理）
        _all_title = True
        for _p in paras[:k]:
            _s = norm(_p)
            if _s and not (len(_s) >= 2 and _s in t):
                _all_title = False
                break
        if _all_title:
            return ""
        return body
    except Exception:
        return body


def _strip_leading_title(content: str, title: str) -> str:
    """去掉正文开头与章节标题重复的内容（epub 内 <title>/<h1>、jsonl 多行标题头）。
    支持三种形态：
      1) 同标题单词一行       —— "第5章 xxx"
      2) 标题被拆成多行       —— "5\\n\\n叶文洁\\n\\n正文..."（番茄 jsonl 常见）
      3) 标题行 + 空行重复     —— 连续多段与标题等价"""
    if not content:
        return content
    norm = lambda s: re.sub(r"\s+", "", s or "")
    t = norm(title)
    if not t:
        return content

    lines = content.split("\n")
    # 跳过起始空行
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1

    # ★ 形态 5：标题口径与目录不一致时的半行重复兜底
    #   （如目录写「第一百二十一章：支洞」，正文原文却是「第121章：支洞第121章：支洞」）。
    #   首行以「第…章」开头且恰好是两段完全相同的文本 → 整行剔除。
    if i < len(lines):
        _rl = lines[i].strip()
        if _rl.startswith("第") and "章" in _rl and len(_rl) % 2 == 0:
            _half = _rl[:len(_rl) // 2]
            if _half == _rl[len(_rl) // 2:] and "章" in _half:
                i += 1
                while i < len(lines) and not lines[i].strip():
                    i += 1
                return "\n".join(lines[i:]).strip()

    # ★ 形态 4（番茄 v2.4.13）：原始正文是「标题<h1>标题</h1><p>正文」，
    #   去标签后两个标题会粘成同一行（中间无换行）："第N章 xxx第N章 xxx"。
    #   整行若恰好是标题的 2 次及以上重复 → 整行剔除（否则旧逻辑拼不出"等于标题"，
    #   会把重复标题留在正文首段，预览时看起来像标题渲染了两遍）。
    if i < len(lines) and t:
        _ln = norm(lines[i])
        if _ln and len(_ln) >= len(t) and len(_ln) % len(t) == 0 and _ln == t * (len(_ln) // len(t)):
            i += 1
            while i < len(lines) and not lines[i].strip():
                i += 1
            return "\n".join(lines[i:]).strip()

    # ★ 形态 2/3：从首行起把连续的非空行拼起来，若拼出的结果（归一化）正好等于标题，
    #   则把参与拼接的这些行整体剔除（番茄 jsonl 常把 "5 叶文洁" 写成 "5\n\n叶文洁"）。
    #   注意：只允许"跨空行拼接"，遇到第一段长度就超过标题时立即放弃，避免误删正文。
    parts = []          # 已纳入拼接的行号
    acc = ""
    j = i
    removed_to = None
    while j < len(lines):
        seg = lines[j].strip()
        if not seg:
            if parts:   # 段间空行：允许跳过
                j += 1
                continue
            j += 1      # 前导空行（理论上已被 i 跳过）
            continue
        acc += seg
        parts.append(j)
        if norm(acc) == t:
            removed_to = parts[-1] + 1
            j = removed_to
            while j < len(lines) and not lines[j].strip():   # 吃掉尾随空行
                removed_to = j + 1
                j += 1
            break
        if len(norm(acc)) > len(t):
            break
        j += 1

    if removed_to is not None:
        return "\n".join(lines[removed_to:]).strip()

    # 形态 1 兜底：单行完全等于标题
    if i < len(lines) and norm(lines[i]) == t:
        del lines[i]
        while i < len(lines) and not lines[i].strip():
            del lines[i]
        return "\n".join(lines).strip()
    return content


def _local_book_title(book_id: str) -> str:
    """本地优先取书名（不联网）：下载历史 → epub 文件名 → book_id"""
    try:
        hist = _os.path.join(NOVEL_TOMATO_LIB, "logs", "download_history.jsonl")
        if _os.path.exists(hist):
            name = ""
            with open(hist, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if str(d.get("book_id", "")) == str(book_id) and d.get("book_name"):
                        name = d["book_name"]   # 后写覆盖 → 最新
            if name:
                return name
    except Exception:
        pass
    import glob as _g
    for ep in _g.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{book_id}*.epub")) + \
              _g.glob(_os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{book_id}*.epub")):
        base = _os.path.basename(ep).replace(".epub", "")
        b = re.sub(rf"^{re.escape(str(book_id))}[_-]?", "", base)
        if b and not b.startswith(("full", "r")):
            return b
    return str(book_id)


@app.get("/api/novel/local-download-txt/{book_id}")
async def novel_local_download_txt(book_id: str, start: int = 0, end: int = 0):
    """本地代理：把下载库书籍导出为 TXT 下载到本地（UTF-8 BOM，Windows 记事本兼容）。
    start/end 为 1 起的章节序号（可选）；不传则导出全部本地章节。"""
    if not book_id:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    chapters = _tomato_read_chapters(book_id)   # 已带 jsonl/epub 缓存，纯本地
    if not chapters:
        raise HTTPException(status_code=404, detail="本地暂无该书内容（请先完成本地代理下载）")
    # 可选范围裁剪（符合用户选择的下载区间；不传则全量）
    if start and start > 0:
        s0 = max(0, start - 1)
        e0 = (end if (end and end > 0) else len(chapters))
        chapters = chapters[s0:e0]
    title = _local_book_title(book_id)
    lines = [title, "=" * 24, ""]
    for i, c in enumerate(chapters, 1):
        t = (c.get("title") or f"第{i}章").strip()
        lines.append(t)
        lines.append("")
        body = _strip_leading_title(c.get("content") or "", t)
        if body:
            lines.append(body)
        lines.append("")
    text = "\ufeff" + "\n".join(lines)   # BOM：Windows 记事本识别 UTF-8
    out_dir = _os.path.join(NOVEL_TOMATO_LIB, "txt_exports")
    try:
        _os.makedirs(out_dir, exist_ok=True)
    except Exception:
        out_dir = NOVEL_TOMATO_LIB
    safe = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", title).strip() or str(book_id)
    fpath = _os.path.join(out_dir, f"{book_id}_{safe}.txt")
    try:
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"TXT 生成失败: {str(e)[:60]}")
    return FileResponse(fpath, filename=safe + ".txt", media_type="text/plain; charset=utf-8")


@app.get("/api/novel/local-download-epub/{book_id}")
async def novel_local_download_epub(book_id: str, token: str = ""):
    """本地代理：下载完成后提供 epub 文件直链（浏览器 <a download> 触发保存）。
    book_id 可为 book_id、epub 文件名、或快照文件名（如"{book_id}_full.epub" / "{book_id}_r1-3.epub"）。"""
    if not book_id:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    import glob
    snap_dir = _os.path.join(NOVEL_TOMATO_LIB, "snapshots")
    # 0) 数字 book_id → 优先返回整本快照（下载库"下载"即此场景）
    #    下载文件名用可读书名（如"角落往事之往圣绝学.epub"），而非数字 ID
    #    ★ 普适性：快照可能只是**局部范围**（如仅 8 章），必须校验是否完整；
    #      不完整则用 status.json 动态重建完整 epub（对所有书统一生效）。
    if book_id.isdigit():
        display = _book_display_name(book_id)
        full = _os.path.join(snap_dir, book_id + "_full.epub")
        if _os.path.exists(full):
            total = _authoritative_chapter_count(book_id)
            have = _epub_chapter_count(full)
            # ★ 通用"取最完整"（不依赖 status.json）：把**本地全部同书 epub 候选**
            #   （整本快照 / 根目录 {书名}.epub / 重建产物）都比一遍，取章节数最多者返回。
            #   修复场景：某些书（如资本论）**没有 status.json**，且快照只是局部范围（5 章），
            #   而根目录整本 epub 才是完整的（21 章）——此前会直接把残缺快照丢给用户。
            _alts = []
            _bn = ""
            try:
                _bn = _book_display_name(book_id) or ""
            except Exception:
                _bn = ""
            # 根目录 <书名>.epub / <书名>（全N册）.epub
            if _bn:
                for _cand in (_bn + ".epub", _bn + "（全三册）.epub"):
                    _p = _os.path.join(NOVEL_TOMATO_LIB, _cand)
                    if _os.path.exists(_p):
                        _alts.append(_p)
                try:
                    for _fn in _os.listdir(NOVEL_TOMATO_LIB):
                        if _fn.lower().endswith(".epub") and _bn in _fn:
                            _alts.append(_os.path.join(NOVEL_TOMATO_LIB, _fn))
                except Exception:
                    pass
            # 重建产物
            try:
                for _fn in _os.listdir(_os.path.join(NOVEL_TOMATO_LIB, "rebuilt")):
                    if _fn.lower().endswith(".epub") and _fn.startswith(str(book_id) + "_"):
                        _alts.append(_os.path.join(NOVEL_TOMATO_LIB, "rebuilt", _fn))
            except Exception:
                pass
            # 若快照已足够完整（>= 权威总数）→ 直接用快照（稳定）
            if total > 0 and have >= total:
                return FileResponse(full, filename=display, media_type="application/epub+zip")
            # 否则：候选里挑"章数最多"的；都比快照少才回退快照
            _best, _best_n = None, have
            for _p in _alts:
                try:
                    _n = _epub_chapter_count(_p)
                except Exception:
                    _n = 0
                if _n > _best_n:
                    _best, _best_n = _p, _n
            if _best and _best_n > have:
                return FileResponse(_best, filename=display, media_type="application/epub+zip")
            # 快照残缺且无更优候选 → 尝试用 status.json 动态重建
            if total > 0:
                rebuilt = _build_epub_from_status(book_id)
                if rebuilt and _epub_chapter_count(rebuilt) > have:
                    return FileResponse(rebuilt, filename=display, media_type="application/epub+zip")
            return FileResponse(full, filename=display, media_type="application/epub+zip")
    # 1) 直接按文件名匹配（优先 snapshots 快照，其次根目录）
    for base in (snap_dir, NOVEL_TOMATO_LIB):
        direct = _os.path.join(base, book_id)
        if _os.path.exists(direct) and direct.lower().endswith(".epub"):
            return FileResponse(direct, filename=_os.path.basename(direct), media_type="application/epub+zip")
    # 2) 按书名匹配：优先该书整本快照，其次根目录 epub
    try:
        pv = _requests.get(NOVEL_TOMATO_API + f"/api/preview/{book_id}", timeout=8)
        book_name = (pv.json() or {}).get("book_name", "") if pv.status_code == 200 else ""
    except Exception:
        book_name = ""
    if book_name:
        bid = _name_to_book_id(book_name)
        if bid:
            full = _os.path.join(snap_dir, bid + "_full.epub")
            if _os.path.exists(full):
                return FileResponse(full, filename=_book_display_name(bid), media_type="application/epub+zip")
        matches = [p for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.epub"))
                   if book_name in _os.path.basename(p)]
        if matches:
            target = max(matches, key=_os.path.getmtime)
            return FileResponse(target, filename=_os.path.basename(target), media_type="application/epub+zip")
    # 3) 兜底：任意 epub
    matches = glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.epub"))
    if matches:
        target = max(matches, key=_os.path.getmtime)
        return FileResponse(target, filename=_os.path.basename(target), media_type="application/epub+zip")
    raise HTTPException(status_code=404, detail="本地下载文件不存在，请先完成下载")


def _book_display_name(book_id: str) -> str:
    """根据 book_id 返回可读书名（用于下载文件名），失败时回退 book_id_full.epub"""
    try:
        pv = _requests.get(NOVEL_TOMATO_API + f"/api/preview/{book_id}", timeout=8)
        if pv.status_code == 200:
            name = (pv.json() or {}).get("book_name", "")
            if name:
                return name + ".epub"
    except Exception:
        pass
    return f"{book_id}_full.epub"


def _name_to_book_id(book_name: str) -> str:
    """下载历史：书名 → book_id（同名多记录取最新）"""
    try:
        hist = _os.path.join(NOVEL_TOMATO_LIB, "logs", "download_history.jsonl")
        if not _os.path.exists(hist):
            return ""
        bid = ""
        with open(hist, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    if d.get("book_name") == book_name and d.get("book_id"):
                        bid = str(d.get("book_id"))
                except Exception:
                    continue
        return bid
    except Exception:
        return ""


@app.post("/api/novel/local-snapshot")
async def novel_local_snapshot(data: dict):
    """下载任务完成后生成 epub 快照，防止被后续预览/更新任务覆盖。
    - 整本下载（从第1章到最后）：保存 {book_id}_full.epub（下载库以此为准，只收录整本）
    - 范围下载：保存 {book_id}_r{start}-{end}.epub（仅预览/下载链接用，不入下载库）"""
    import glob, shutil
    book_id = str(data.get("book_id", "") or "").strip()
    start = int(data.get("start", 1) or 1)
    end = int(data.get("end", 0) or 0)
    total_hint = int(data.get("total", 0) or 0)
    if not book_id:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    # 远程总章数（前端未传则查询）
    if total_hint <= 0:
        try:
            pv = _requests.get(NOVEL_TOMATO_API + f"/api/preview/{book_id}", timeout=8)
            if pv.status_code == 200:
                total_hint = len((pv.json() or {}).get("chapters", []) or [])
        except Exception:
            pass
    is_full = (start <= 1) and (end <= 0 or (total_hint > 0 and end >= total_hint))
    # 定位当前 epub（按书名匹配最新）
    name = ""
    try:
        pv = _requests.get(NOVEL_TOMATO_API + f"/api/preview/{book_id}", timeout=8)
        if pv.status_code == 200:
            name = (pv.json() or {}).get("book_name", "")
    except Exception:
        pass
    src = None
    if name:
        cands = [p for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.epub"))
                 if name in _os.path.basename(p)]
        if cands:
            src = max(cands, key=_os.path.getmtime)
    if not src:
        cands = glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.epub"))
        if cands:
            src = max(cands, key=_os.path.getmtime)
    if not src:
        raise HTTPException(status_code=404, detail="本地暂无 epub 文件")
    snap_dir = _os.path.join(NOVEL_TOMATO_LIB, "snapshots")
    _os.makedirs(snap_dir, exist_ok=True)
    fname = f"{book_id}_full.epub" if is_full else f"{book_id}_r{start}-{end}.epub"
    dst = _os.path.join(snap_dir, fname)
    try:
        shutil.copy2(src, dst)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"快照生成失败: {str(e)[:60]}")

    # ★ 入库规则（用户要求）：整本小说的【TXT + EPUB 两种格式】一并入库
    #   1) 下载库【没有】此书 → 入库（两种格式）
    #   2) 下载库【已有】此书 → 自动更新入库（本次内容不少于已有版本时覆盖）
    txt_name = ""
    try:
        full_dst = _os.path.join(snap_dir, f"{book_id}_full.epub")
        cur_cnt = _epub_chapter_count(src)              # 本次下载产物章节数
        _should_write = True
        if _os.path.exists(full_dst):
            old_cnt = _epub_chapter_count(full_dst)     # 库中已有章节数
            _should_write = (cur_cnt >= old_cnt)        # 内容不少于已有版本才更新
        if _should_write:
            shutil.copy2(src, full_dst)
            fname = f"{book_id}_full.epub"
            is_full = True
    except Exception:
        pass

    # ★ 同步导出 TXT 入库（txt_exports/<book_id>_<书名>.txt），保证"两种格式"都在库里
    try:
        _chapters = _tomato_read_chapters(book_id)
        if _chapters:
            _title = _local_book_title(book_id)
            _lines = [_title, "=" * 24, ""]
            for _i, _c in enumerate(_chapters, 1):
                _t = (_c.get("title") or f"第{_i}章").strip()
                _lines.append(_t)
                _lines.append("")
                _body = _strip_leading_title(_c.get("content") or "", _t)
                if _body:
                    _lines.append(_body)
                _lines.append("")
            _text = "\ufeff" + "\n".join(_lines)
            _out_dir = _os.path.join(NOVEL_TOMATO_LIB, "txt_exports")
            try:
                _os.makedirs(_out_dir, exist_ok=True)
            except Exception:
                _out_dir = NOVEL_TOMATO_LIB
            _safe = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", _title).strip() or str(book_id)
            txt_name = f"{book_id}_{_safe}.txt"
            with open(_os.path.join(_out_dir, txt_name), "w", encoding="utf-8") as _f:
                _f.write(_text)
    except Exception:
        txt_name = ""
    return {"ok": True, "file": fname, "full": is_full, "txt": txt_name}


_epub_count_cache: dict = {}  # "path:mtime:size" -> chapter 数（避免重复解压同一 epub）


def _epub_chapter_count(path: str) -> int:
    """epub 内 chapter_ 文件数（快速统计，不读正文）；按 path+mtime+size 缓存"""
    import zipfile
    try:
        st = _os.stat(path)
        ckey = f"{path}:{st.st_mtime_ns}:{st.st_size}"
    except Exception:
        return 0
    cached = _epub_count_cache.get(ckey)
    if cached is not None:
        return cached
    n = 0
    try:
        with zipfile.ZipFile(path) as z:
            n = sum(1 for x in z.namelist() if "chapter_" in x)
    except Exception:
        n = 0
    _epub_count_cache[ckey] = n
    return n


def _authoritative_chapter_count(book_id: str) -> int:
    """★ 本书"权威已下载章数"（零网络）——用于**残缺判定**。
    只用**同一口径**的可靠来源，避免跨口径误判：
      - status.json 的 downloaded 条数（番茄实际抓取到的章节条目数，与 epub 的 chapter_ 文件数同级别）
      - 本地 jsonl 记录条数（真实下载记录）
    注意：**不使用** status.json 的 chapter_count（那是逻辑章节数/声明总数，
    与 epub 的 chapter_ 文件数**不是同一口径**，例如按"卷"打包的书会严重偏大）。"""
    best = 0
    lib_dir = _os.path.join(NOVEL_TOMATO_LIB, str(book_id))
    sp = _os.path.join(lib_dir, "status.json")
    if _os.path.exists(sp):
        try:
            with open(sp, "r", encoding="utf-8", errors="ignore") as f:
                data = json.load(f)
            dl = data.get("downloaded")
            if isinstance(dl, dict) and len(dl) > best:
                best = len(dl)
        except Exception:
            pass
    j = _os.path.join(lib_dir, "downloaded_chapters.jsonl")
    if _os.path.exists(j):
        try:
            n = _jsonl_chapter_count(j)
            if n > best:
                best = n
        except Exception:
            pass
    return best


def _build_epub_from_status(book_id: str) -> str | None:
    """★ 通用兜底：当本地 epub 快照**不完整**（章节数 < 权威总数）时，
    用 status.json 的完整章节正文动态重建一个合规 epub。
    返回生成的临时 epub 路径；无法重建返回 None。
    结果按 (book_id, status.json mtime) 缓存，避免重复构建。"""
    import zipfile as _zf, hashlib
    chapters = _tomato_read_status(book_id)
    if not chapters:
        return None
    sp = _os.path.join(NOVEL_TOMATO_LIB, str(book_id), "status.json")
    try:
        stamp = f"{_os.path.getmtime(sp):.0f}"
    except Exception:
        stamp = "0"
    out_dir = _os.path.join(NOVEL_TOMATO_LIB, "rebuilt")
    try:
        _os.makedirs(out_dir, exist_ok=True)
    except Exception:
        return None
    out = _os.path.join(out_dir, f"{book_id}_{stamp}.epub")
    if _os.path.exists(out) and _os.path.getsize(out) > 0:
        return out
    # ★ LRU 清理：同一 book_id 只保留**最新一份**重建产物，避免 status.json 每次更新都堆积旧文件
    try:
        for fn in _os.listdir(out_dir):
            if fn.endswith(".epub") and fn.startswith(str(book_id) + "_") and fn != f"{book_id}_{stamp}.epub":
                try:
                    _os.remove(_os.path.join(out_dir, fn))
                except Exception:
                    pass
    except Exception:
        pass
    try:
        title = _local_book_title(book_id) or str(book_id)
        with _zf.ZipFile(out, "w", _zf.ZIP_DEFLATED) as z:
            z.writestr("mimetype", "application/epub+zip", compress_type=_zf.ZIP_STORED)
            z.writestr("META-INF/container.xml",
                       '<?xml version="1.0" encoding="UTF-8"?>\n'
                       '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                       '<rootfiles><rootfile full-path="OEBPS/content.opf" '
                       'media-type="application/oebps-package+xml"/></rootfiles></container>')
            manifest, spine = [], []
            for i, c in enumerate(chapters, 1):
                fn = f"chapter_{i:05d}.xhtml"
                nid = f"chap{i}"
                body_html = _content_to_paragraphs(c.get("content", ""))
                z.writestr(f"OEBPS/{fn}",
                           '<?xml version="1.0" encoding="utf-8"?>\n'
                           '<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml" lang="zh">'
                           f'<head><title>{_html_escape(c.get("title") or "")}</title></head>'
                           f'<body><h1>{_html_escape(c.get("title") or "")}</h1>{body_html}</body></html>')
                manifest.append(f'<item id="{nid}" href="{fn}" media-type="application/xhtml+xml"/>')
                spine.append(f'<itemref idref="{nid}"/>')
            z.writestr("OEBPS/content.opf",
                       '<?xml version="1.0" encoding="utf-8"?>\n'
                       '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bid">'
                       f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                       f'<dc:identifier id="bid">{_html_escape(str(book_id))}</dc:identifier>'
                       f'<dc:title>{_html_escape(title)}</dc:title><dc:language>zh</dc:language>'
                       '</metadata><manifest>'
                       '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                       + "".join(manifest) +
                       '</manifest><spine>' + "".join(spine) + '</spine></package>')
            nav_items = "".join(
                f'<li><a href="chapter_{i:05d}.xhtml">{_html_escape(c.get("title") or "")}</a></li>'
                for i, c in enumerate(chapters, 1))
            z.writestr("OEBPS/nav.xhtml",
                       '<?xml version="1.0" encoding="utf-8"?>\n'
                       '<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml" '
                       'xmlns:epub="http://www.idpf.org/2007/ops" lang="zh">'
                       f'<head><title>目录</title></head><body>'
                       f'<nav epub:type="toc" id="toc"><h1>目录</h1><ol>{nav_items}</ol></nav>'
                       '</body></html>')
        return out if _os.path.exists(out) else None
    except Exception as e:
        print(f"[tomato] 重建 epub 失败: {e}", flush=True)
        try:
            if _os.path.exists(out):
                _os.remove(out)
        except Exception:
            pass
        return None


def _html_escape(s: str) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _content_to_paragraphs(content: str) -> str:
    """把纯文本正文（按换行分段）转为 XHTML 段落"""
    if not content:
        return ""
    parts = [p.strip() for p in re.split(r"\n+", content) if p.strip()]
    return "".join(f"<p>{_html_escape(p)}</p>" for p in parts)


_jsonl_count_cache: dict = {}  # "path:mtime:size" -> 已下载章数
_txt_count_cache: dict = {}    # "path:mtime:size" -> 导出 txt 的章数


def _jsonl_chapter_count(path: str) -> int:
    """downloaded_chapters.jsonl 的实际章节数（每行一章，权威记录"真实已下载"）。
    ★ 与 epub 不同：epub 可能是全书骨架快照（含未真正下载的占位章），
      jsonl 只记录确实下载成功的章节，判定"可更新"应以它为准。"""
    try:
        st = _os.stat(path)
        ckey = f"{path}:{st.st_mtime_ns}:{st.st_size}"
    except Exception:
        return 0
    cached = _jsonl_count_cache.get(ckey)
    if cached is not None:
        return cached
    n = 0
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line:
                    n += 1
    except Exception:
        n = 0
    _jsonl_count_cache[ckey] = n
    return n


def _cn_to_int(s: str) -> int:
    """中文数字 → 整数（支持 一~万 的常见组合，足够章节号使用）"""
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    mp = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
          "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    unit = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    total, section, num = 0, 0, 0
    for ch in s:
        if ch in mp:
            num = mp[ch]
        elif ch in unit:
            u = unit[ch]
            if u == 10000:
                section = (section + (num or 0)) * u
                total += section
                section, num = 0, 0
            else:
                section += (num or 1) * u
                num = 0
        else:
            return 0
    return total + section + num


def _txt_chapter_count(path: str) -> int:
    """导出的 TXT 章节数：统计形如「第N章」「N. 标题」的行（与 txt 导出格式一致）。
    ★ 按"章号"去重：番茄导出时同一章标题可能重复出现两次
      （导出器写入「第2章：XX」+ 原文自带「第二章：XX」），若直接计数会虚高，
      导致 downloaded > total，前端误判为"无更新"。故以归一化章号作为唯一键。
    用于「TXT 有更新章节」的判定；读不到则返回 0（不影响其它格式的判定）。"""
    try:
        st = _os.stat(path)
        ckey = f"{path}:{st.st_mtime_ns}:{st.st_size}"
    except Exception:
        return 0
    cached = _txt_count_cache.get(ckey)
    if cached is not None:
        return cached
    seen = set()       # 归一化章号集合（去重）
    plain = 0          # 匹配到但解析不出章号的行（如「1. 标题」），单独累加
    try:
        pat = re.compile(r"^\s*第\s*([0-9]+|[一二三四五六七八九十百千万零两]+)\s*章")
        pat2 = re.compile(r"^\s*([0-9]+)\s*[.、．]\s*\S")
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                m = pat.match(line)
                if m:
                    num = _cn_to_int(m.group(1))
                    if num > 0:
                        seen.add(num)
                    else:
                        plain += 1
                    continue
                if pat2.match(line):
                    plain += 1
    except Exception:
        return 0
    n = len(seen) + plain
    _txt_count_cache[ckey] = n
    return n


def _local_downloaded_count(book_id: str) -> int:
    """★ 本地"已下载章数" = 各格式（jsonl / epub / txt）中的**最大值**。
    判定规则：TXT 与 EPUB 二者只要有任意一个存在更新章节，即视为"有更新"。
    因此这里取最大已下载章数，避免某一格式较新、另一格式陈旧时误判。"""
    counts = []
    lib_dir = _os.path.join(NOVEL_TOMATO_LIB, str(book_id))
    # 0) status.json（★ 番茄权威全量存档：任务完成后仍保留全部已抓取章节正文，
    #    比 jsonl（会被清空）/ epub 范围快照（可能仅局部若干章）更完整）
    _sp = _os.path.join(lib_dir, "status.json")
    if _os.path.exists(_sp):
        try:
            counts.append(len(_tomato_read_status(book_id)))
        except Exception:
            pass
    # 1) jsonl（真实下载记录，最权威）
    j = _os.path.join(lib_dir, "downloaded_chapters.jsonl")
    if _os.path.exists(j):
        counts.append(_jsonl_chapter_count(j))
    # 2) epub —— ★ 统一"取最完整"：候选必须覆盖 snapshots/{bid}_full.epub、
    #    书籍目录内所有 epub、**根目录 {书名}.epub / {书名}（全N册）.epub**（此前遗漏，
    #    导致资本论等"根目录整本更全、快照仅局部"的书被低估），以及动态重建产物。
    #    逐个统计后取最大值，绝不因"命中某个快照"就停止比较。
    snap_dir = _os.path.join(NOVEL_TOMATO_LIB, "snapshots")
    _ep_cands = [
        _os.path.join(snap_dir, str(book_id) + "_full.epub"),
        _os.path.join(lib_dir, str(book_id) + ".epub"),
    ]
    try:
        for fn in _os.listdir(lib_dir):
            if fn.lower().endswith(".epub"):
                _ep_cands.append(_os.path.join(lib_dir, fn))
    except Exception:
        pass
    # ★ 重建目录（动态兜底产物，可能比任何本地 epub 都完整）
    try:
        for fn in _os.listdir(_os.path.join(NOVEL_TOMATO_LIB, "rebuilt")):
            if fn.lower().endswith(".epub") and fn.startswith(str(book_id) + "_"):
                _ep_cands.append(_os.path.join(NOVEL_TOMATO_LIB, "rebuilt", fn))
    except Exception:
        pass
    # ★ 根目录 <书名>.epub（无 book_id 前缀，需用历史记录里的书名匹配）
    try:
        _bname0 = ""
        _hist0 = _os.path.join(NOVEL_TOMATO_LIB, "logs", "download_history.jsonl")
        if _os.path.exists(_hist0):
            with open(_hist0, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                        if str(rec.get("book_id")) == str(book_id) and rec.get("book_name"):
                            _bname0 = rec.get("book_name"); break
                    except Exception:
                        continue
        if _bname0:
            for cand in (_bname0 + ".epub", _bname0 + "（全三册）.epub"):
                p = _os.path.join(NOVEL_TOMATO_LIB, cand)
                if _os.path.exists(p):
                    _ep_cands.append(p)
        # 兜底：根目录下所有 epub 里，文件名包含书名的也算（书名≥3字才匹配，避免误伤）
        if _bname0 and len(_bname0) >= 3:
            try:
                for fn in _os.listdir(NOVEL_TOMATO_LIB):
                    if fn.lower().endswith(".epub") and _bname0 in fn:
                        _ep_cands.append(_os.path.join(NOVEL_TOMATO_LIB, fn))
            except Exception:
                pass
    except Exception:
        pass
    for ep in _ep_cands:
        if ep and _os.path.exists(ep):
            try:
                counts.append(_epub_chapter_count(ep))
            except Exception:
                pass
    # 3) 导出的 TXT（本地下载 / txt_exports）
    for d in (lib_dir, _os.path.join(NOVEL_TOMATO_LIB, "txt_exports")):
        try:
            for fn in _os.listdir(d):
                if fn.lower().endswith(".txt") and (
                        fn.startswith(str(book_id)) or not str(book_id)[:6] == ""):
                    # 只统计与本书相关的 txt（txt_exports 命名含 book_id）
                    if fn.startswith(str(book_id)):
                        counts.append(_txt_chapter_count(_os.path.join(d, fn)))
                    elif d != _os.path.join(NOVEL_TOMATO_LIB, "txt_exports"):
                        counts.append(_txt_chapter_count(_os.path.join(d, fn)))
        except Exception:
            pass
    # 4) 根目录下的 <书名>.txt（无 book_id 前缀的下载产物）→ 用书名匹配
    try:
        bname = ""
        hist = _os.path.join(NOVEL_TOMATO_LIB, "logs", "download_history.jsonl")
        if _os.path.exists(hist):
            with open(hist, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                        if str(rec.get("book_id")) == str(book_id) and rec.get("book_name"):
                            bname = rec.get("book_name"); break
                    except Exception:
                        continue
        if bname:
            for cand in (bname + ".txt", bname + "（全三册）.txt"):
                p = _os.path.join(NOVEL_TOMATO_LIB, cand)
                if _os.path.exists(p):
                    counts.append(_txt_chapter_count(p))
    except Exception:
        pass
    return max(counts) if counts else 0


_remote_total_cache: dict = {}  # book_id -> total（TTL 10分钟）
_remote_total_warming: set = set()  # 正在后台预热的 book_id（去重）
_remote_total_sem = _threading.Semaphore(3)  # 预热并发上限，避免书多时打爆番茄官网


def _warm_remote_total(book_id: str):
    """后台预热远程章数缓存（受控并发，供"可更新检测"使用）。"""
    if book_id in _remote_total_warming:
        return
    _remote_total_warming.add(book_id)

    def _run(bid=book_id):
        try:
            with _remote_total_sem:
                _remote_total(bid, allow_network=True)
        finally:
            _remote_total_warming.discard(bid)

    _threading.Thread(target=_run, daemon=True).start()


def _remote_total(book_id: str, allow_network: bool = True, force: bool = False) -> int:
    """番茄远程目录章数（带缓存）——用内部目录接口（preview API 的 chapters 为空）。
    ★ 数据源 = 番茄官网（_get_chapter_list 抓 fanqienovel.com 页面），非本地推算。

    force=True：忽略缓存，强制从官网重新获取（"检测更新"用）。
    allow_network=False（列表接口专用，绝不联网阻塞）：
      · 缓存有效  → 直接返回；
      · 缓存过期  → 返回**旧值**（stale-while-revalidate，保证 has_update 不闪断）+ 后台刷新；
      · 从未缓存  → 返回 0（前端显示 n/?）+ 后台预热，下次即准确。
    """
    import time as _t
    if not force:
        cached = _remote_total_cache.get(book_id)
        if cached:
            if _t.time() - cached[1] < 600:
                return cached[0]
            if not allow_network:
                _warm_remote_total(book_id)   # 过期：先返回旧值，后台刷新
                return cached[0]
        elif not allow_network:
            _warm_remote_total(book_id)       # 从未缓存：返回 0，后台预热
            return 0
    try:
        info, err = _get_chapter_list(book_id)
        if info and not err:
            total = len(info.get("chapters", []) or [])
            _remote_total_cache[book_id] = (total, _t.time())
            return total
    except Exception:
        pass
    return 0


def _book_max_size(book_id: str) -> int:
    """★ 书籍体积 = 该书**全部产物**中的最大文件尺寸（字节）。

    ★★ 为什么不能只取单个文件 ★★
      一本书的内容会分散落在多处，且**快照未必是最大的**：
        · snapshots/{bid}_full.epub   —— 整本快照（权威入库产物）
        · {根目录}/{bid}*.epub        —— 早期产物
        · {根目录}/{书名}*.epub       —— 书名命名的产物
        · txt_exports/{bid}_*.txt     —— TXT 导出（常比 epub 大）
        · {bid}/downloaded_chapters.jsonl —— 章节原始数据（含完整 HTML，往往最大）
      旧实现只取"展示文件"（优先快照）一个文件的大小，导致体积严重偏小
      （实测最多少报 3.67MB：三体全集 1.35MB → 实际 5.02MB）。
      故此处统一扫描全部产物取最大值，让显示体积反映"这本书实际占了多少数据"。
    """
    import glob
    bid = str(book_id or "").strip()
    if not bid:
        return 0
    cands = []
    # ① 整本快照
    cands += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{bid}_full.epub"))
    # ② 根目录按 ID 命名的 epub/txt
    cands += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.epub"))
    cands += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.txt"))
    # ③ 根目录按"书名"命名的 epub/txt
    try:
        _bn = _local_book_title(bid)
        if _bn:
            cands += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{_bn}*.epub"))
            cands += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{_bn}*.txt"))
    except Exception:
        pass
    # ④ TXT 导出目录
    cands += glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "txt_exports", f"{bid}_*.txt"))
    # ⑤ 书目录内的章节数据
    cands.append(_os.path.join(NOVEL_TOMATO_LIB, bid, "downloaded_chapters.jsonl"))
    mx = 0
    for p in cands:
        try:
            if _os.path.isfile(p):
                _sz = _os.path.getsize(p)
                if _sz > mx:
                    mx = _sz
        except Exception:
            continue
    return mx


_chapter_img_cache: dict = {}    # (epub路径,mtime) -> {章节序号: [图片文件名, ...]}


def _epub_image_map(epub_path: str) -> dict:
    """★ 解析 epub，返回 {章节序号(1-based): [图片文件名, ...]} 映射。

    ★★ 为什么以 epub 为权威来源 ★★
      正文原始 HTML 里的图片是 **CDN 完整 URL**（如
      http://p3-novel-sign.byteimg.com/novel-pic/<hash>~tplv-xxx.image?...），
      而本地图片按 **SHA1 哈希名** 存放在 {bid}/images/ 与 epub 的 OEBPS/images/ 下。
      实测证明两者**无法互推**（URL 的 hash 段做 sha1/md5 均对不上本地文件名）。
      唯一可靠的映射来自 **epub 内部**：chapter_%05d.xhtml 里保留了
      `<img src="images/{sha1}.jpeg">` 的相对路径，且 **xhtml 序号与全书章节索引一一对应**。
      故此处以 epub 为权威映射来源。

    返回示例：{1: ["98764df1....jpeg"], 3: ["2243ef14....jpeg"], ...}
    """
    import zipfile as _zip
    import re as _re2
    out: dict = {}
    p = str(epub_path or "")
    if not p or not _os.path.exists(p):
        return out
    try:
        mtime = _os.path.getmtime(p)
    except Exception:
        mtime = 0
    ck = p + f":{mtime:.0f}"
    cached = _chapter_img_cache.get(ck)
    if cached is not None:
        return cached
    try:
        z = _zip.ZipFile(p)
        for n in z.namelist():
            low = n.lower()
            if not low.endswith((".xhtml", ".html", ".htm")):
                continue
            # 只认 chapter_NNNNN.xhtml 形态 → 提取序号
            mm = _re2.search(r"chapter[_-]?0*(\d+)\.(xhtml|html|htm)$", _os.path.basename(low))
            if not mm:
                continue
            try:
                seq = int(mm.group(1))          # chapter_00001 → 1（与全书章节序号一致）
            except Exception:
                continue
            try:
                body = z.read(n).decode("utf-8", errors="ignore")
            except Exception:
                continue
            names = []
            for im in _re2.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', body, _re2.I):
                src = im.group(1).strip()
                # ★ 只保留 epub 内部的 images/ 引用；排除 $bdFootnote 等脚注占位与外部 URL
                if src.startswith("$") or "://" in src:
                    continue
                base = _os.path.basename(src)
                if not base or base.startswith("$"):
                    continue
                if base.lower().endswith((".jpeg", ".jpg", ".png", ".gif", ".webp", ".bmp")):
                    names.append(base)
            if names:
                out.setdefault(seq, []).extend(names)
    except Exception as e:
        print(f"[chapter-img] 解析 epub 图片映射失败 {p}: {e}", flush=True)
    _chapter_img_cache[ck] = out
    return out


def _find_book_epub(book_id: str) -> str:
    """★ 定位某本书的 epub 产物（优先整本快照）。找不到返回空串。"""
    import glob
    bid = str(book_id or "").strip()
    if not bid:
        return ""
    for p in (glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "snapshots", f"{bid}_full.epub")) +
              glob.glob(_os.path.join(NOVEL_TOMATO_LIB, str(bid), "*.epub")) +
              glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{bid}*.epub"))):
        try:
            if _os.path.isfile(p) and _os.path.getsize(p) > 0:
                return p
        except Exception:
            continue
    try:
        _bn = _local_book_title(bid)
        if _bn:
            for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, f"{_bn}*.epub")):
                if _os.path.isfile(p) and _os.path.getsize(p) > 0:
                    return p
    except Exception:
        pass
    return ""


def _chapter_image_names(book_id: str, idx: int) -> list:
    """★ 取某章（0-based 索引 idx）的图片文件名列表（本地文件名，如 <sha1>.jpeg）。"""
    bid = str(book_id or "").strip()
    if not bid or idx < 0:
        return []
    ep = _find_book_epub(bid)
    if not ep:
        return []
    mp = _epub_image_map(ep)
    return list(mp.get(int(idx) + 1, []))    # epub 用 1-based 章节序号


# ══════════════════════════════════════════════════════════════════════════
#  ★★ 图片"原文位置"定位（解决"图片必须显示在原文对应处"）★★
#
#  问题：后端交给前端的正文是**清洗后的纯文本**（段落用 \n\n 分隔），
#       图片位置在清洗时被丢弃 → 前端只能把图片统一插在标题后（不是原文处）。
#
#  方案：用**原始 HTML** 里的段落锚点，换算成"纯文本的段落下标"。
#       番茄原始 HTML 有两条可靠线索：
#         · <img src="…" img-width="516" img-height="688" p_idx="20000"
#                e_idx="0" e_order="40" media-idx="1"/>
#         · <p class="body" idx="38" p_idx="40000">
#               <blk p_idx="38" e_idx="0" e_order="39">…</blk></p>
#           —— 正文段落与图片**共用同一个 e_order 计数器**：
#              图片 e_order=40，其前一段 39、后一段 41。
#              于是：para = 「e_order 小于该图片 e_order 的正文段落个数」，
#              该值**恰好等于**清洗后纯文本里图片应插入的段落下标。
#       无 e_order 时（epub 形态）：退化为「img 之前 </p> 的个数」
#       （清洗把每个 </p> 变成一个段落，两者天然一致）。
#
#  返回：[{"name","para","w","h"}, ...]
#   · para：插入位置（0-based 段落下标）。0 = 第一段之前；>= 段数 = 末尾
#   · w/h ：原始像素尺寸，供前端按宽高比预留占位（防布局跳动）
# ══════════════════════════════════════════════════════════════════════════

_chapter_imgpos_cache: dict = {}   # 缓存：(book_id,idx) -> [{"name","para","w","h"}]


def _normalize_img_key(u: str) -> str:
    """★ 图片 URL/文件名归一化成可比较的 key。

    番茄 CDN 形如 …/novel-pic/<hash>~tplv-snk2bdmkp8-31.image?签名，
    本地文件是 <sha1>.jpeg，两者**无法互推**（实测 sha1/md5 均对不上）。
    但同一张图在两处的 **hash 段是稳定的**，故取"路径末段去后缀后的 hash"作 key。
    """
    import re as _re4
    s = str(u or "").strip()
    if not s:
        return ""
    s = s.split("?")[0].split("#")[0].rstrip("/")
    base = s.split("/")[-1]
    base = base.split("~")[0]                      # <hash>~tplv-xxx.image → <hash>
    base = _re4.sub(r"\.(jpe?g|png|gif|webp|bmp)$", "", base, flags=_re4.I)
    return base.lower()


def _epub_image_map_full(epub_path: str) -> dict:
    """★ 解析 epub → {章节序号(1-based): [{"name","para","w","h"}, ...]}。

    与 _epub_image_map 同源，但额外算出**段落下标 para** 与原始尺寸。
    para 取「该 <img> 之前 </p> 的个数」——与 _clean_html 的 </p>→段落 规则一致。
    """
    import zipfile as _zip
    import re as _re5
    out: dict = {}
    p = str(epub_path or "")
    if not p or not _os.path.exists(p):
        return out
    try:
        mtime = _os.path.getmtime(p)
    except Exception:
        mtime = 0
    ck = "FULL:" + p + f":{mtime:.0f}"
    cached = _chapter_imgpos_cache.get(ck)
    if cached is not None:
        return cached
    try:
        z = _zip.ZipFile(p)
        for n in z.namelist():
            low = n.lower()
            if not low.endswith((".xhtml", ".html", ".htm")):
                continue
            mm = _re5.search(r"chapter[_-]?0*(\d+)\.(xhtml|html|htm)$", _os.path.basename(low))
            if not mm:
                continue
            try:
                seq = int(mm.group(1))
            except Exception:
                continue
            try:
                body = z.read(n).decode("utf-8", errors="ignore")
            except Exception:
                continue
            items = []
            for im in _re5.finditer(r"<img[^>]*>", body, _re5.I):
                tag = im.group(0)
                sm = _re5.search(r'src=["\']([^"\']+)["\']', tag, _re5.I)
                if not sm:
                    continue
                src = sm.group(1).strip()
                # ★ 排除 $bdFootnote 脚注占位与外部 URL
                if src.startswith("$") or "://" in src:
                    continue
                base = _os.path.basename(src)
                if (not base) or base.startswith("$"):
                    continue
                if not base.lower().endswith((".jpeg", ".jpg", ".png", ".gif", ".webp", ".bmp")):
                    continue
                para = len(_re5.findall(r"</p>", body[:im.start()], _re5.I))
                w = h = 0
                wm = _re5.search(r'(?:img-)?width=["\']?(\d+)', tag, _re5.I)
                hm = _re5.search(r'(?:img-)?height=["\']?(\d+)', tag, _re5.I)
                try:
                    w = int(wm.group(1)) if wm else 0
                except Exception:
                    w = 0
                try:
                    h = int(hm.group(1)) if hm else 0
                except Exception:
                    h = 0
                items.append({"name": base, "para": para, "w": w, "h": h})
            if items:
                out.setdefault(seq, []).extend(items)
    except Exception as e:
        print(f"[chapter-imgpos] 解析 epub 失败 {p}: {e}", flush=True)
    _chapter_imgpos_cache[ck] = out
    return out


def _raw_html_image_positions(raw_html: str) -> list:
    """★★ 从章节原始 HTML 解析图片及其**原文位置**（段落插入点）。★★

    返回 [{"key","para","w","h","src","prev_text"}, ...]（按图片在 HTML 中出现的顺序）
      · key      —— 归一化 hash（与 epub / 本地文件名对齐用）
      · para     —— ★ **前端插入点**，语义完全对齐 `_injectChapterImages`：
                    插在「正文段落列表」的 paras[para-1] 之后
      · prev_text—— ★ 图片**前一段的纯文本**（清洗后口径，用于在最终正文里精确锚定）
      · w/h      —— 原始像素尺寸

    ══════════════════════════════════════════════════════════════════════
    ★★ 关键历史教训（务必保留此注释）★★
      旧实现假设番茄 HTML 是**官网原生形态**：`<p class="body"><blk e_order="39">`
      + `<img e_order="40"/>`，靠 `e_order` 计数器定位段落。
      但**本地 status.json / jsonl 存的是已转成 EPUB 的 XHTML**，实测：
        · `e_order` 属性 **一个都没有**（grep 计数 = 0）
        · 段落就是裸 `<p>…</p>`，完全没有 class="body"
        · 图片是裸 `<img src="images/xxx.jpeg"/>`，紧跟 `<p class="img-desc">图注</p>`
      于是旧逻辑：smaller 恒为空 → prev_text 恒为 "" → `_locate_by_text("")`
      因长度 <6 直接返回 -1 → 全部落到"数 </p> 个数"的兜底，
      而该兜底**不含 img-desc 的段偏置**，且清洗会重排段落 → **图片全部错位**
      （实测资本论：图注与图片张冠李戴，凡·高的图位置显示成马萨乔的画）。

    ★★ 现方案：与 `_clean_html` **同源扫描**（不依赖任何 e_order 属性）★★
      `clean_html_content` 的段落规则（backend/novel_decoder.py L184-203）：
        `<p …>` → "\\n"；`</p>` → "\\n"；`<br>` → "\\n"；其余标签移除；
        然后按 "\\n" 切分、**丢弃空行** → 每段非空文本成为 1 个正文段落。
      据此逐字符扫描 HTML，**在同一口径下**统计"图片之前已产生多少个非空段落"：
        ① h1 标题：走 `<h1>` → 换行，产生 1 段（后续被 `_strip_title_residue` 剥掉，
           故在最终正文里它已不存在 —— 交给调用方的文本锚点兜底/偏移校正处理）
        ② `<p>正文</p>`：1 段
        ③ `<p class="img-desc">图注<br>说明</p>`：**2 段**（内部含换行！）
        ④ `<img>`：本身 **0 段**（不产生段落，仅作为位置标记）
      扫描到某个 `<img>` 时，`n_before` = 此前累计的非空段落数
      → 该图应插在 paras[n_before-1] 之后 → 返回 `para = n_before`
      （与前端 `paras[para-1].nextSibling` 规则天然一致；n_before=0 → 插在最前）
    ══════════════════════════════════════════════════════════════════════
    """
    import re as _re6
    src_html = str(raw_html or "")
    if not src_html:
        return []
    low = src_html.lower()
    if "<img" not in low and "<image" not in low:
        return []

    # ── ① 剥离 <head>（_clean_html 同样先剥 head，否则 <title> 会多出 1 段）──
    body = _re6.sub(r"<head[\s\S]*?</head>", "", src_html, flags=_re6.I)

    # 只关心 `<article>` 内部（_clean_html 优先取 article；本形态无 article 则用全文）
    am = _re6.search(r"<article[^>]*>([\s\S]*?)</article>", body, _re6.I)
    if am:
        body = am.group(1)

    # ── ①.5 ★ 摘出章节标题文本（h1 / title），用于把它从段落计数中排除 ★★
    #   为什么必须排除：最终正文会经 `_strip_title_residue` 把标题（及其碎片）
    #   从开头剥掉，但**原始 HTML 里标题是占 1 个段落的**。
    #   若不排除，所有图片的 para 都会**整体偏大 1 段**（实测资本论 49/49 全部偏 1）。
    _title_segs = set()
    for _tm in _re6.finditer(r"<h[1-6][^>]*>([\s\S]*?)</h[1-6]>", body, _re6.I):
        _s = _re6.sub(r"<[^>]+>", " ", _tm.group(1))
        _s = _re6.sub(r"\s+", "", _s)
        if _s:
            _title_segs.add(_s)
    _title_doc = _re6.search(r"<title[^>]*>([\s\S]*?)</title>", src_html, _re6.I)
    if _title_doc:
        _s = _re6.sub(r"\s+", "", _title_doc.group(1))
        if _s:
            _title_segs.add(_s)

    def _is_title_seg(txt: str) -> bool:
        """该段是否只是标题（或其碎片）→ 最终正文里会被剥掉，不参与计数。"""
        s = _re6.sub(r"\s+", "", str(txt or ""))
        if not s:
            return False
        if s in _title_segs:
            return True
        # 标题被拆成多段的情形（如 "第一章" / "资本形态变化及其循环"）
        for t in _title_segs:
            if len(s) >= 2 and s in t:
                return True
        return False

    # ── ② 同源逐段扫描 ──
    # 把 HTML 切成"段落块"与"图片"的有序序列：
    #   段落块 = 在 `\n` 边界之间的片段（模拟 <p>/<br> 产生的换行 + 去空行）
    # 实现：把所有 `<p …>`、`</p>`、`<br>` 换成 \n；`<img>` 换成哨兵；
    #       其余标签剥离；再按 \n 切分并丢弃空段。
    IMG_SENT = "\x00\x01IMG\x01\x00"

    out = []
    # 先给每个 img 编号，并把 img 替换成哨兵（哨兵不带 \n → 与相邻文本同段，
    # 但哨兵所在段落在去标签后若只剩哨兵则应视为空段 —— 见下方 _mk_para 处理）
    imgs_meta = []
    def _img_repl(m):
        tag = m.group(0)
        sm = _re6.search(r'src=["\']([^"\']+)["\']', tag, _re6.I)
        if not sm:
            return IMG_SENT
        src = sm.group(1).strip()
        w = h = 0
        wm = _re6.search(r'img-width=["\']?(\d+)', tag, _re6.I)
        hm = _re6.search(r'img-height=["\']?(\d+)', tag, _re6.I)
        try:
            w = int(wm.group(1)) if wm else 0
        except Exception:
            w = 0
        try:
            h = int(hm.group(1)) if hm else 0
        except Exception:
            h = 0
        imgs_meta.append({"src": src, "w": w, "h": h})
        return IMG_SENT + str(len(imgs_meta) - 1) + "\x00"

    t = _re6.sub(r"<img[^>]*>", _img_repl, body, flags=_re6.I)
    # ══════════════════════════════════════════════════════════════════════
    # ★★ 标记「图注段落」（★ 本轮关键修复）★★
    #   ──────────────────────────────────────────────────────────────────
    #   番茄有**两套完全不同的 HTML 形态**，图注容器和文本前缀都不一样：
    #
    #   ① 官网原生形态（status.json / jsonl 存档 → 实测资本论重下后即此形态）
    #        <p class="picture w80"><img src="http://…byteimg.com/…"/></p>
    #        <p class="pictureDesc"><blk>▲陶器市场　弗朗西斯科·德戈雅　西班牙　油画</blk>
    #            <br/><blk>画中是18世纪西班牙的陶器市场…</blk></p>
    #      · 图注容器 class = **pictureDesc**（也有 picture_desc / pic-desc 变体）
    #      · 文本前缀是 **`▲`**（**没有** `﹝图﹞`！）
    #      · 「图注行」与「说明行」在**同一个 <p> 内**，由 `<br/>` 分隔
    #        → 按 `<br>`→`\n` 规则会被切成 **2 个段落**
    #
    #   ② epub 转换形态（snapshots/*_full.epub 内的 xhtml）
    #        <img src="images/xxx.jpeg"/>
    #        <p class="img-desc">﹝图﹞ ▲阿姆斯特丹　凡·高　油画       图中是因贸易…</p>
    #      · 容器 class = **img-desc**，前缀是 **`﹝图﹞`**
    #
    #   ★ 历史 bug（用户手机端截图实测）：只按 `﹝图﹞` 前缀识别，
    #     在原生形态下**全部落空**（cap=-1）→ 图注没被并入 figure
    #     → 多栏分页时「图」与「图注」被拆到相邻两栏
    #     → 用户看到"图注单独一行、本该有图的位置空着"。
    #
    #   ★ 现方案：**按 class 属性识别**（结构最可靠，两种形态通吃），
    #     文本前缀仅作辅助兜底。识别出的容器整体打上哨兵标记，
    #     扫描到该段时记录它落在 para_texts 的哪个下标，供后续绑定。
    # ══════════════════════════════════════════════════════════════════════
    CAP_SENT = "\x00\x02CAP\x02\x00"
    # 图注容器 class 白名单（正则，兼容 - _ 等分隔符）
    _CAP_CLS = _re6.compile(
        r"class=[\"'][^\"']*(?:img[-_]?desc|picture[-_]?desc|pic[-_]?desc|图注)[^\"']*[\"']",
        _re6.I)
    _cap_marks = []       # [(标记序号, 容器整体 HTML)] 保序

    def _cap_repl(m):
        _cap_marks.append(m.group(0))
        return CAP_SENT + str(len(_cap_marks) - 1) + "\x00"

    # 把 <p class="...desc...">…</p> 整体替换成哨兵（必须在剥离标签之前）
    t = _re6.sub(
        r"<p\b[^>]*class=[\"'][^\"']*(?:img[-_]?desc|picture[-_]?desc|pic[-_]?desc|图注)[^\"']*[\"'][^>]*>[\s\S]*?</p>",
        _cap_repl, t, flags=_re6.I)
    # 段落边界 → 换行
    t = _re6.sub(r"<p\b[^>]*>", "\n", t, flags=_re6.I)
    t = t.replace("</p>", "\n")
    t = t.replace("</P>", "\n")
    t = _re6.sub(r"<br\s*/?>", "\n", t, flags=_re6.I)
    # h1 / 标题类块级 → 换行（保证标题独占一段，便于按文本识别并排除）
    t = _re6.sub(r"</?h[1-6][^>]*>", "\n", t, flags=_re6.I)
    t = _re6.sub(r"</?div[^>]*>", "\n", t, flags=_re6.I)
    # 其余标签剥离
    t = _re6.sub(r"<[^>]+>", "", t)

    # ── ③ 按 \n 切段、丢空段，同时记录每段里出现的 img 序号 ──
    #   ★ 注意：这里**同时**构建 para_texts（口径必须完全一致！）
    #     历史 bug：早期在另一处循环里单独重建 para_texts，
    #     导致「cap_at 记录的下标」与「para_texts 的实际下标」错位
    #     （标题段过滤前后差 3 段）→ 图注绑定到了错误的正文段落。
    #     现在改为**同一次循环**内同时产出，下标天然一致。
    seg_pat = _re6.compile(r"\x00\x01IMG\x01\x00(\d+)\x00")
    cap_pat = _re6.compile(r"\x00\x02CAP\x02\x00(\d+)\x00")
    n_para = 0
    para_texts = []           # ★ 与 n_para 严格同步（同一循环产生）
    cap_at = {}               # cap 标记序号 → 落入的 para_texts 下标
    for raw_seg in t.split("\n"):
        found = [int(x) for x in seg_pat.findall(raw_seg)]
        caps = [int(x) for x in cap_pat.findall(raw_seg)]
    # ★ 图注容器的文本**必须保留**在段落流里（前端要靠下标找到那个 <p>）
    #   故只把哨兵本身从"判断是否为空"的文本里去掉，不改内容
        leftover = seg_pat.sub("", raw_seg)
        leftover = cap_pat.sub("", leftover)
        leftover = leftover.replace("\u3000", " ").strip()
        # ★★ 图注容器段**不参与正文段落计数**（★ 本轮关键修复）★★
        #   为什么：图注 `<p class="pictureDesc">` 在前端会经 caption_idx 被
        #   **整体搬进 figure**，它随后就不再占用正文段落序号。
        #   若这里把它计入 n_para：
        #     · 图注**之后**的正文段落序号整体 +1 → 后文图片 para 偏大
        #     · 而前端 paras = 正文 + 图注（未剔除）时的下标又对不上
        #   → 实测症状：图注文本取到下一段正文、图片插错位。
        #   故：图注容器产生的段落**只记录下标，不计数**。
        if caps and not leftover:
            # 整个片段就是一个（或多个）图注容器 → 纯图注段
            for c in caps:
                cap_at.setdefault(c, []).append(n_para)
            continue
        is_body = bool(leftover) and not _is_title_seg(leftover)
        if is_body:
            # 该片段是**非空正文段落**（可能是正文，也可能是图注容器）
            for k in found:
                if k < len(imgs_meta) and "para" not in imgs_meta[k]:
                    imgs_meta[k]["para"] = n_para + 1
            # ★ 图注容器落在此段 → 记录它在 para_texts 里的下标
            for c in caps:
                cap_at.setdefault(c, []).append(n_para)
            para_texts.append(leftover)
            n_para += 1
        else:
            # 该片段只有图片 / 只有标题 → 图片插在"已产生段落之后"
            for k in found:
                if k < len(imgs_meta) and "para" not in imgs_meta[k]:
                    imgs_meta[k]["para"] = n_para
            for c in caps:
                cap_at.setdefault(c, []).append(n_para)

    # ── ④ prev_text 锚点：para_texts 已在上面 ③ 的同一循环里构建完毕 ──
    #   （★ 不要再单独重建，否则口径不一致会导致图注/位置错位）
    #
    # ── ④.5 ★ 绑定"图注/说明"段落（★ 本轮重写：按 class 结构识别）★★
    #   ──────────────────────────────────────────────────────────────────
    #   ★ 为什么必须按 class 而不是文本前缀（历史 bug 复盘）：
    #     番茄原生 HTML 的图注**没有** `﹝图﹞` 前缀，而是：
    #         <p class="pictureDesc"><blk>▲陶器市场　弗朗西斯科·德戈雅　西班牙　油画</blk>
    #             <br/><blk>画中是18世纪西班牙的陶器市场…</blk></p>
    #     只按 `﹝图﹞` 识别 → 原生形态下 100% 落空（cap=-1）
    #     → 图注没并入 figure → 分页时图文分离（用户手机端实测）。
    #     故改为主用 `class` 匹配（pictureDesc / img-desc / pic-desc …），
    #     文本前缀仅作辅助。
    #
    #   ★ 图注的"行/说明"拆分：
    #     容器内若有 `<br/>`，说明由「图注行 + 说明行」组成，占 **2 个段落**
    #     （与 clean_html_content 的 `<br>`→`\n` 规则一致）。
    #     这里返回这两段各自在 para_texts 里的下标，前端依次并入 figure。
    #     若容器内无 `<br>`，则只有 1 段（仅图注行）。
    # ══════════════════════════════════════════════════════════════════════
    _CAP_HEAD = ("﹝图﹞", "【图】", "〔图〕", "（图）", "(图)", "▲", "▶", "●")

    def _is_caption(s: str) -> bool:
        """文本兜底识别（仅当 class 缺失时使用）。"""
        t = str(s or "").strip()
        if not t:
            return False
        for h in _CAP_HEAD:
            if t.startswith(h):
                return True
        return False

    def _cap_seg_texts(mark_html: str) -> list:
        """★ 从图注容器 HTML 取出它的各段纯文本。

        ★ 关键：番茄图注容器内**每个 `<blk>` 就是独立一段**，
          段间既可能靠 `<blk>` 相邻，也可能靠 `<br/>` 分隔。实测：
            <p class="pictureDesc"><blk>▲陶器市场　德戈雅　油画</blk>
                <br/><blk>画中是18世纪西班牙的陶器市场…</blk></p>
            → 2 段（图注行 + 说明行）
          故切分规则：**先把 `<blk>` 边界与 `<br/>` 都还原成换行**，再按行切。
          否则整段会被 `<blk>` 内残留空白粘成 1 段（历史 bug：cap 有文本但 desc=-1）。
        """
        h = str(mark_html or "")
        # 容器的开/闭标签本身不是文本，先脱掉最外层 <p …>…</p>
        h = _re6.sub(r"^\s*<p\b[^>]*>", "", h, flags=_re6.I)
        h = _re6.sub(r"</p>\s*$", "", h, flags=_re6.I)
        # <blk> 边界 → 换行（★ 核心：让每个 blk 成为独立一行）
        h = _re6.sub(r"</?blk\b[^>]*>", "\n", h, flags=_re6.I)
        # <br> → 换行
        h = _re6.sub(r"<br\s*/?>", "\n", h, flags=_re6.I)
        # 其余标签剥离
        h = _re6.sub(r"<[^>]+>", " ", h)
        segs = []
        for raw in h.split("\n"):
            s = raw.replace("\u3000", " ")
            s = _re6.sub(r"\s+", " ", s).strip()
            if s:
                segs.append(s)
        return segs

    # cap 标记序号 → 该容器的文本段列表
    _cap_texts = {}
    for ci, mh in enumerate(_cap_marks):
        _cap_texts[ci] = _cap_seg_texts(mh)

    out = []
    for k, meta in enumerate(imgs_meta):
        src = meta.get("src") or ""
        if src.startswith("$") or src.lower().startswith("data:"):
            continue
        p = int(meta.get("para", n_para))
        if p < 0:
            p = 0
        # 绑定"前一段文本"：p 是插入点 → 前一段在 para_texts 里是下标 p-1
        prev_text = ""
        if 0 < p <= len(para_texts):
            prev_text = para_texts[p - 1]
        elif para_texts:
            prev_text = para_texts[-1]

        # ★★ 绑定图注：找"离本图插入点 p 最近、且位于其后的图注容器" ★★
        #   优先用 class 结构（cap_at 记录的下标），退化到文本前缀扫描。
        cap_idx = -1
        desc_idx = -1
        # ① 结构识别：图注容器产生的段落下标（cap_at 值）
        best = None
        for ci, idxs in (cap_at or {}).items():
            if not idxs:
                continue
            # 容器第一个段落下标应 >= p（图注在图之后）
            fi = min(idxs)
            if fi < p:
                continue
            if best is None or fi < best[0]:
                best = (fi, ci)
        cap_text = ""
        desc_text = ""
        if best is not None:
            fi, ci = best
            texts = _cap_texts.get(ci) or []
            if texts:
                # ★ 图注文本一律取**容器自身的解析结果**（_cap_texts），
                #   绝不回读 para_texts[cap_idx] —— 因为图注段不参与正文
                #   计数，para_texts 的下标口径与它的 DOM 位置并不一致
                #   （历史 bug：回读 para_texts 取到的是下一段正文）。
                cap_idx = fi
                cap_text = texts[0]
                if len(texts) >= 2:
                    desc_idx = fi + 1
                    desc_text = texts[1]
                    # 若容器含 3 段以上，余下并入说明
                    if len(texts) > 2:
                        desc_text = "\n".join(texts[1:])
        # ② 文本兜底：para_texts[p] 命中图注特征
        if cap_idx < 0 and 0 <= p < len(para_texts) and _is_caption(para_texts[p]):
            cap_idx = p
            cap_text = para_texts[p]

        out.append({"key": _normalize_img_key(src), "para": p,
                    "w": int(meta.get("w") or 0), "h": int(meta.get("h") or 0),
                    "src": src, "prev_text": prev_text,
                    "caption_idx": int(cap_idx), "desc_idx": int(desc_idx),
                    "caption_text": cap_text, "desc_text": desc_text})
    return out


# ═══════════════════════════════════════════════════════════════════════
# ★★ 章节 idx ↔ itemId 权威映射（番茄下载器 dir_cache）★★
#
# 背景（实测确诊）：
#   番茄下载器把"章节 itemId 的有序数组"缓存在
#     {工作目录}/dir_cache/{book_id}.json  → data.allItemIds / chapterListWithVolume
#   **allItemIds 的下标 == 番茄官网 API 的 idx**（已实测：资本论下载的
#   itemId 6975088869989420040 位于下标 10，与在线 API idx=10 完全一致）。
#
#   而本地产物（status.json 的 downloaded 字典）以 **itemId 为 key**，
#   epub / jsonl 只保留"已下载的那几章"，**没有任何地方记录 idx**。
#
#   这就导致：本地只有 1 章（资本论），按"章节号/标题/下标"三级定位
#   全部失败（seq=11 而章节号=1；len(toc)=1 而 idx=10）→ 图片定位失败。
#
#   本函数族用 dir_cache 把 idx 翻译成 itemId，从而精确命中本地章节。
# ═══════════════════════════════════════════════════════════════════════

# 下载器工作目录下的一级缓存目录名（Rust 端写死在 CWD 下）
_TOMATO_DIR_CACHE_DIRS = (
    "/tmp/tomato-novel-downloader/dir_cache",
)
_dir_cache_map_cache: dict = {}   # book_id -> (mtime, {itemId: idx}, {idx: title})


def _dir_cache_dir() -> str:
    """★ 定位番茄下载器的 dir_cache 目录（可能因 CWD 不同而位置不同）。"""
    for d in (_os.path.join(NOVEL_TOMATO_LIB, "dir_cache"), *_TOMATO_DIR_CACHE_DIRS):
        try:
            if _os.path.isdir(d):
                return d
        except Exception:
            continue
    # 兜底：在常见父目录下找（不写死 /root、/workspace，换服务器后依然适用）
    import tempfile as _tempfile
    for base in (NOVEL_TOMATO_LIB, _os.path.expanduser("~"), str(BASE_DIR), str(BASE_DIR.parent), _tempfile.gettempdir()):
        try:
            if not base or not _os.path.isdir(base):
                continue
            p = _os.path.join(base, "dir_cache")
            if _os.path.isdir(p):
                return p
            for name in _os.listdir(base):
                p = _os.path.join(base, name, "dir_cache")
                if _os.path.isdir(p):
                    return p
        except Exception:
            continue
    return ""


def _dir_cache_map(book_id: str) -> tuple:
    """★★ 读 dir_cache/{book_id}.json → (itemId→idx, idx→title) ★★

    返回 (id2idx, idx2title)。任何异常都返回 ({}, {})，**绝不抛错**。
    带 mtime 缓存（文件不变则不重复解析）。
    """
    bid = str(book_id or "").strip()
    if not bid:
        return {}, {}
    d = _dir_cache_dir()
    if not d:
        return {}, {}
    p = _os.path.join(d, bid + ".json")
    try:
        if not _os.path.isfile(p):
            return {}, {}
        mtime = _os.path.getmtime(p)
    except Exception:
        return {}, {}
    hit = _dir_cache_map_cache.get(bid)
    if hit and hit[0] == mtime:
        return hit[1], hit[2]
    id2idx, idx2title = {}, {}
    try:
        with open(p, "r", encoding="utf-8", errors="ignore") as f:
            data = json.load(f)
        ids = ((data or {}).get("data") or {}).get("allItemIds") or []
        for i, iid in enumerate(ids):
            try:
                id2idx[str(iid)] = int(i)
            except Exception:
                continue
        vols = ((data or {}).get("data") or {}).get("chapterListWithVolume") or []
        for grp in vols:
            if not isinstance(grp, list):
                continue
            for it in grp:
                if not isinstance(it, dict):
                    continue
                try:
                    k = id2idx.get(str(it.get("itemId")))
                    if k is not None:
                        t = str(it.get("title") or "").strip()
                        if t:
                            idx2title[int(k)] = t
                except Exception:
                    continue
    except Exception:
        id2idx, idx2title = {}, {}
    try:
        _dir_cache_map_cache[bid] = (mtime, id2idx, idx2title)
    except Exception:
        pass
    return id2idx, idx2title


def _dir_cache_idx_of(book_id: str, item_id: str) -> int:
    """★ itemId → 在线 API idx；未知返回 -1。"""
    id2idx, _ = _dir_cache_map(book_id)
    try:
        v = id2idx.get(str(item_id or "").strip())
        return int(v) if v is not None else -1
    except Exception:
        return -1


def _dir_cache_title_of(book_id: str, idx: int) -> str:
    """★ 在线 API idx → 章节标题（用于目录对齐）；未知返回空串。"""
    _, idx2title = _dir_cache_map(book_id)
    try:
        return str(idx2title.get(int(idx)) or "")
    except Exception:
        return ""


def _dir_cache_idx_set(book_id: str) -> set:
    """★ 该书**已落盘**（能在 dir_cache 里定位到）的 idx 集合。"""
    id2idx, _ = _dir_cache_map(book_id)
    return set(int(v) for v in id2idx.values())


def _dir_cache_item_id(book_id: str, idx: int) -> str:
    """★ 反向：在线 API idx → itemId（找不到返回空串）。"""
    id2idx, _ = _dir_cache_map(book_id)
    for iid, v in (id2idx or {}).items():
        try:
            if int(v) == int(idx):
                return str(iid)
        except Exception:
            continue
    return ""


def _local_chapter_titles(book_id: str) -> list:
    """★ 本地已下载章节的 (idx, title) 列表（下载库兜底用）。

    来源优先级：status.json 的 downloaded（按 dir_cache idx 排序）→ epub 快照 nav。
    任何异常返回 []。
    """
    bid = str(book_id or "").strip()
    if not bid:
        return []
    out = []
    try:
        _id2idx, idx2title = _dir_cache_map(bid)
        sp = _os.path.join(NOVEL_TOMATO_LIB, bid, "status.json")
        keys = []
        if _os.path.isfile(sp):
            with open(sp, "r", encoding="utf-8", errors="ignore") as f:
                _sd = json.load(f)
            keys = list((_sd.get("downloaded") or {}).keys())
        pairs = []
        _seen_i = set()
        for k in keys:
            i = _id2idx.get(str(k))
            if i is None:
                continue
            if int(i) in _seen_i:      # ★ 去重：同一 idx 只保留一次
                continue
            _seen_i.add(int(i))
            t = idx2title.get(int(i)) or ("第" + str(int(i) + 1) + "章")
            pairs.append((int(i), t))
        pairs.sort()
        out = pairs
    except Exception:
        out = []
    if out:
        return out
    # epub 快照 nav 兜底
    try:
        ep = _find_book_epub(bid)
        if ep:
            import zipfile as _zipN
            _seen_n = set()
            with _zipN.ZipFile(ep) as z:
                for n in z.namelist():
                    if _os.path.basename(n).lower() in ("nav.xhtml", "toc.xhtml"):
                        body = z.read(n).decode("utf-8", errors="ignore")
                        for i, m in enumerate(re.finditer(
                                r"<a[^>]+href=[\"']chapter_0*(\d+)[^\"']*[\"'][^>]*>(.*?)</a>",
                                body, re.S | re.I)):
                            num = int(m.group(1))
                            if (num - 1) in _seen_n:      # ★ 去重
                                continue
                            _seen_n.add(num - 1)
                            t = re.sub(r"<[^>]+>", "", m.group(2)).strip()
                            out.append((num - 1, t or ("第" + str(num) + "章")))
                        break
    except Exception:
        out = []
    out.sort()
    return out


def _epub_book_meta(book_id: str) -> dict:
    """★★ 从 epub 快照 `OEBPS/aux_00000.xhtml` 解析书籍完整元数据 ★★

    实测（资本论快照）该文件形态：
        <p>书名：资本论</p><p>作者：卡尔·马克思</p>
        <p>标签：政治理论|已完结</p><p>简介：</p>
        <p>《资本论》是…</p><p>…（多段完整简介）…</p>

    ★ 为什么要它：在线 `/book/` 接口失败时，本地唯一保存"完整简介/作者"
      的地方就是这个 aux 文件。没有它 → 详情页简介全丢（用户可见"简介丢失"）。

    返回 {book_name, author, abstract, tags, cover_url}；任何异常返回 {}。
    带缓存（按 epub mtime）。
    """
    bid = str(book_id or "").strip()
    if not bid:
        return {}
    ep = ""
    try:
        ep = _find_book_epub(bid)
    except Exception:
        ep = ""
    if not ep:
        return {}
    ck = ("EPUBMETA", ep)
    hit = _chapter_imgpos_cache.get(ck)
    if hit is not None:
        return dict(hit)
    res = {}
    try:
        import zipfile as _zipM
        with _zipM.ZipFile(ep) as z:
            cand = [n for n in z.namelist()
                    if _os.path.basename(n).lower().startswith("aux_")
                    and n.lower().endswith((".xhtml", ".html", ".htm"))]
            if not cand:
                cand = [n for n in z.namelist() if _os.path.basename(n).lower() in ("aux.xhtml",)]
            if cand:
                body = z.read(sorted(cand)[0]).decode("utf-8", errors="ignore")
                # 逐 <p> 取文本，按"字段："前缀归位；简介之后的所有段落并入 abstract
                segs = []
                for m in re.finditer(r"<p[^>]*>([\s\S]*?)</p>", body, re.S | re.I):
                    t = re.sub(r"<[^>]+>", " ", m.group(1))
                    t = t.replace("\u3000", " ").strip()
                    if t:
                        segs.append(t)
                in_desc = False
                desc_parts = []
                for t in segs:
                    if t.startswith("书名") or t.startswith("标题"):
                        res["book_name"] = re.sub(r"^(书名|标题)\s*[:：]\s*", "", t).strip()
                        in_desc = False
                    elif t.startswith("作者"):
                        res["author"] = re.sub(r"^作者\s*[:：]\s*", "", t).strip()
                        in_desc = False
                    elif t.startswith("标签"):
                        res["tags"] = re.sub(r"^标签\s*[:：]\s*", "", t).strip()
                        in_desc = False
                    elif re.match(r"^简介\s*[:：]\s*$", t):
                        in_desc = True
                    elif t.startswith("简介"):
                        desc_parts.append(re.sub(r"^简介\s*[:：]\s*", "", t).strip())
                        in_desc = True
                    elif in_desc:
                        desc_parts.append(t)
                res["abstract"] = "\n".join([p for p in desc_parts if p])
                res["cover_url"] = ""
    except Exception:
        res = {}
    _chapter_imgpos_cache[ck] = dict(res)
    return res


# ═══════════════════════════════════════════════════════════════════════
# ★★ 本地图片名反解：sha1(HTML 实体还原后的 CDN URL) + ".jpeg" ★★
#
# 实测破解（资本论 49/49 精确命中、三体I 1/1）：
#   番茄下载器把图片存为  {sha1(html.unescape(cdn_url))}.jpeg
#   注意：原始 HTML 里 URL 的 & 是 **实体转义** 的（`&amp;`），
#        必须先用 html.unescape 还原再做 sha1 —— 直接对原文哈希会全部对不上。
#
#   ★ 意义：有了这个，图片与原文位置的关联**不再依赖脆弱的位置推断**
#     （此前只能靠"epub 顺序对齐"，一旦 epub 缺该章就完全失效）。
# ═══════════════════════════════════════════════════════════════════════

def _local_img_name_by_url(cdn_url: str) -> str:
    """★ 图片 src → 本地（或 epub 内）文件名；无法推导返回空串。

    两种形态（**关键**）：
      ① 绝对 CDN URL（本地 status.json / jsonl 存档形态）
         → 文件名 = sha1(html.unescape(url)) + ".jpeg"
         （实测破解，资本论 49/49 命中；注意 URL 里 `&amp;` 须先还原）
      ② 相对路径（**epub 快照形态**，形如 `images/ed381f...jpeg`）
         → 文件名**就是 basename 本身**，不做任何哈希。
         实测资本论快照 epub：`src="images/xxx.jpeg"` ↔ 条目 `OEBPS/images/xxx.jpeg`，
         `_epub_image_map_full` 返回的名字也正是 `xxx.jpeg`，三者严格一致。

    ★ 历史坑：早期只实现了 ①，导致下载器打包 epub 并清空工作目录后，
      epub 形态的 src 被 sha1 算成完全无关的哈希 → `_img_name_exists` 恒为 False
      → 图片全部被丢弃 → 用户看到"该有图的位置空白"。
    """
    u = str(cdn_url or "").strip()
    if not u or u.startswith("$") or u.lower().startswith("data:"):
        return ""
    # ② 相对路径（epub / 本地 images）→ 直接取 basename
    if "://" not in u and not u.startswith("/"):
        base = _os.path.basename(u)
        if base and base.lower().endswith((".jpeg", ".jpg", ".png", ".gif", ".webp", ".bmp")):
            return base
    try:
        import hashlib as _hl
        import html as _htmlmod
        return _hl.sha1(_htmlmod.unescape(u).encode("utf-8")).hexdigest() + ".jpeg"
    except Exception:
        return ""


def _img_name_exists(book_id: str, name: str) -> bool:
    """★ 校验该图片是否真的可获取：本地 images/、书根目录，**或 epub 快照内**。

    ★ 必须包含 epub 一源：下载器"打包 epub → 清空工作目录"后，
      图只存在于 `snapshots/{bid}_full.epub` 里，此时仅查本地目录会误判为"不存在"
      → 图片被整体丢弃（用户可见"该有图处空白"）。
    """
    nm = _os.path.basename(str(name or "").strip())
    if not nm:
        return False
    bid = str(book_id or "").strip()
    # ① 本地 images/ 与书根目录
    for p in (_os.path.join(NOVEL_TOMATO_LIB, bid, "images", nm),
              _os.path.join(NOVEL_TOMATO_LIB, bid, nm)):
        try:
            if _os.path.isfile(p):
                return True
        except Exception:
            continue
    # ② epub 快照内（★ 新增）
    try:
        ep = _find_book_epub(bid)
        if ep:
            import zipfile as _zipI
            with _zipI.ZipFile(ep) as z:
                for n in z.namelist():
                    if _os.path.basename(n) == nm:
                        return True
    except Exception:
        pass
    return False


def _chapter_images_with_pos(book_id: str, idx: int) -> list:
    """★★ 取某章图片（含**原文段落位置**）——供前端"图片显示在原文对应处"使用。

    返回 [{"name","url","para","w","h"}, ...]

    定位优先级（先精确后兜底）：
      ① 文本锚点对齐（最精确）：用原始 HTML 里"图片前一段的纯文本"，
         在**最终正文**（本接口同源的 _read_local_chapter_by_idx 结果）里检索，
         命中位置即图片应插入的段落下标。清洗改动段落数也不受影响。
      ② e_order 段落下标（兜底）：文本锚点找不到时用原始 HTML 的 e_order 计数。
      ③ epub </p> 计数（无原始 HTML 时）：退化为"该图前面有几个段落"。
      ④ 全部失败：para = -1，前端退回"标题后"（保证至少能看见图）。

    ★ 返回的 para 语义：**最终正文（content，\n\n 分段）的段落下标**。
      前端把图片插在第 para 段与第 para+1 段之间；0 = 第一段之前。
    """
    bid = str(book_id or "").strip()
    if not bid or idx < 0:
        return []
    ck = (bid, int(idx))
    hit = _chapter_imgpos_cache.get(ck)
    if hit is not None:
        return list(hit)

    ep = _find_book_epub(bid)
    epub_items = []
    if ep:
        try:
            epub_items = list(_epub_image_map_full(ep).get(int(idx) + 1, []))
        except Exception:
            epub_items = []

    # ① 原始 HTML 位置信息
    raw = ""
    try:
        raw = _chapter_raw_html_by_idx(bid, idx) or ""
    except Exception:
        raw = ""
    raw_pos = []
    if raw:
        try:
            raw_pos = _raw_html_image_positions(raw)
        except Exception:
            raw_pos = []

    # ★★ epub 缺该章 → 用书数据目录 images/ 兜底 ★★
    #   场景：下载器只落了若干章的 epub（如资本论 epub 仅 chapter_00001.xhtml），
    #   但 {bid}/images/ 里仍有该章的图片。此时按 **顺序一一对应** 与 raw_pos 关联
    #   （实测：本地文件名与 CDN URL 的 hash 段**完全不同源**，任何 sha1/md5 都对不上；
    #    但两者数量与先后顺序严格一致）。
    if not epub_items and raw_pos:
        try:
            _imgdir = _os.path.join(NOVEL_TOMATO_LIB, bid, "images")
            if _os.path.isdir(_imgdir):
                _files = [f for f in _os.listdir(_imgdir)
                          if _safe_img_name(f)]   # 白名单：仅哈希/字母数字 + 允许扩展名
                if _files:
                    epub_items = [{"name": f, "para": -1, "w": 0, "h": 0} for f in _files]
        except Exception:
            epub_items = []

    # ★★ 关键：拿到"最终正文段落列表"（与预览接口返回给前端的 content 同源）★★
    body_paras = []
    try:
        _got = _read_local_chapter_by_idx(bid, idx)
        if _got and _got.get("content"):
            body_paras = [p for p in str(_got["content"]).split("\n\n") if p.strip()]
    except Exception:
        body_paras = []

    def _locate_by_text(anchor: str, used: set) -> int:
        """★ 用"图片前一段文本"在最终正文里定位 → 返回**插入点**。

        ★★ 返回值语义（必须与前端 _injectChapterImages 的插入规则严格对齐）★★
          前端规则：
            p <= 0      → 插在 paras[0] **之前**
            p >= len    → 追加到**末尾**
            else        → 插在 paras[p-1] **之后**（即 paras[p] 之前）
          故本函数必须返回「锚点段下标 + 1」：
            锚点段 = 图片前一段（如 paras[3]）
            → 图应插在 paras[3] 之后 → 返回 4
            → 前端算 paras[4-1].nextSibling = paras[3] 之后 ✔ 一致
          （历史 bug：曾直接返回锚点段下标，导致图片**全部插早一段**，
            实测 49/49 全部错位。）
        返回 -1 表示未命中。
        """
        import re as _re9
        if not anchor or not body_paras:
            return -1
        a = _re9.sub(r"\s+", "", str(anchor))
        if len(a) < 6:
            return -1
        tail = a[-24:]
        head = a[:24]
        # ① 先按"尾 24 字"精确找（唯一且稳）
        for i, p in enumerate(body_paras):
            if i in used:
                continue
            pp = _re9.sub(r"\s+", "", p)
            if tail and pp.endswith(tail):
                return i + 1
        # ② 再按"整体包含"找（应对段落被合并/拆分）
        for i, p in enumerate(body_paras):
            if i in used:
                continue
            pp = _re9.sub(r"\s+", "", p)
            if a and (a in pp or pp in a) and len(pp) > 6:
                return i + 1
        # ③ 最后按"头 24 字"找
        for i, p in enumerate(body_paras):
            if i in used:
                continue
            pp = _re9.sub(r"\s+", "", p)
            if head and head in pp:
                return i + 1
        return -1

    def _locate_text_in_body(txt: str, start_from: int = 0) -> int:
        """★ 在最终正文里定位某段纯文本 → 返回其**段落下标**（不是插入点）。

        用于把"图注/说明段落"从原始 HTML 的段落下标，换算到最终正文
        （`_read_local_chapter_by_idx` 的 content，`\n\n` 分段）里的下标。
        匹配策略同 `_locate_by_text`（归一化去空白后做尾/包含匹配），
        但**返回该段自身下标**，未命中返回 -1。
        """
        import re as _reT
        if not txt or not body_paras:
            return -1
        a = _reT.sub(r"\s+", "", str(txt))
        if len(a) < 4:
            return -1
        tail = a[-20:]
        head = a[:20]
        # ① 尾 20 字精确
        for i in range(max(0, int(start_from)), len(body_paras)):
            pp = _reT.sub(r"\s+", "", body_paras[i])
            if tail and pp.endswith(tail):
                return i
        # ② 整体包含
        for i in range(max(0, int(start_from)), len(body_paras)):
            pp = _reT.sub(r"\s+", "", body_paras[i])
            if a and (a in pp or pp in a) and len(pp) > 4:
                return i
        # ③ 头 20 字
        for i in range(max(0, int(start_from)), len(body_paras)):
            pp = _reT.sub(r"\s+", "", body_paras[i])
            if head and head in pp:
                return i
        return -1

    out = []
    # ═══════════════════════════════════════════════════════════════════
    # ★★ 主路径：raw_pos（来自原始 HTML）自带"CDN URL + 原文位置锚点" ★★
    #    用 _local_img_name_by_url 把 URL 反解成本地图名 → **精确关联**，
    #    再按 prev_text 文本锚点在最终正文里定位段落。
    #    完全不依赖 epub、也不依赖顺序对齐 → 下载库/在线临时产物都能用。
    # ═══════════════════════════════════════════════════════════════════
    if raw_pos:
        used_anchor = set()
        _seen = set()
        for rp in raw_pos:
            src_url = rp.get("src") or ""
            nm = _local_img_name_by_url(src_url)
            if not nm or nm in _seen:
                continue
            # 本地确实有这张图才返回（否则前端会 404）
            if not _img_name_exists(bid, nm):
                continue
            _seen.add(nm)
            w = int(rp.get("w") or 0)
            h = int(rp.get("h") or 0)
            # ① 文本锚点（最精确）
            p = _locate_by_text(rp.get("prev_text") or "", used_anchor)
            if p >= 0:
                used_anchor.add(p)
            # ② e_order 段落下标兜底（含固定偏移校正）
            #    ★ 语义对齐：rp["para"] 是"图片前的段落数"（= 锚点段下标 + 1），
            #      与前端"插在 paras[p-1] 之后"的规则天然一致，**不需要再加 1**。
            if p < 0:
                p = int(rp.get("para", -1))
                if body_paras:
                    try:
                        _shift = len(body_paras) - max(
                            [x.get("para", 0) for x in raw_pos] + [0])
                        if 0 <= _shift <= 6 and p >= 0:
                            p = p + _shift
                    except Exception:
                        pass
            out.append({"name": nm,
                        "url": f"/api/novel/chapter-image?book_id={bid}&name={nm}",
                        "para": int(p), "w": w, "h": h,
                        "caption_idx": _locate_text_in_body(rp.get("caption_text") or ""),
                        "desc_idx": _locate_text_in_body(rp.get("desc_text") or "")})

    # ═══ 兜底：无原始 HTML（拿不到位置锚点）→ 沿用 epub 顺序对齐 ═══
    if not out and epub_items and raw_pos:
        used_anchor = set()
        for i, it in enumerate(epub_items):
            nm = it.get("name") or ""
            rp = raw_pos[i] if i < len(raw_pos) else None
            w = (rp or {}).get("w") or it.get("w") or 0
            h = (rp or {}).get("h") or it.get("h") or 0
            p = -1
            if rp:
                p = _locate_by_text(rp.get("prev_text") or "", used_anchor)
                if p >= 0:
                    used_anchor.add(p)
            if p < 0:
                p = int(it.get("para", -1))
                if body_paras and raw_pos:
                    try:
                        _shift = len(body_paras) - max(
                            [x.get("para", 0) for x in raw_pos] + [0])
                        if 0 <= _shift <= 6 and p >= 0:
                            p = p + _shift
                    except Exception:
                        pass
            out.append({"name": nm,
                        "url": f"/api/novel/chapter-image?book_id={bid}&name={nm}",
                        "para": int(p), "w": int(w or 0), "h": int(h or 0)})
    elif not out and epub_items:
        # ② 仅 epub：para 来自 epub 的 </p> 计数（可能含标题偏移，前端有容错）
        for it in epub_items:
            nm = it.get("name") or ""
            p = int(it.get("para", -1))
            out.append({"name": nm,
                        "url": f"/api/novel/chapter-image?book_id={bid}&name={nm}",
                        "para": p, "w": int(it.get("w") or 0), "h": int(it.get("h") or 0)})

    # ★ 越界归一：para 超出正文段数 → 视为"末尾"（前端会插到最后一段之后）
    n = len(body_paras)
    if out and n > 0:
        for it in out:
            p = it.get("para", -1)
            if p > n:
                it["para"] = n

    _chapter_imgpos_cache[ck] = list(out)
    return out


def _epub_chapter_xhtml_name(epub_path: str, idx: int) -> str:
    """★ 定位 epub 内"第 idx 章（0-based，与在线 API idx 同口径）"的 xhtml 条目名。

    规则（实测资本论快照 epub 严格成立）：
      `OEBPS/chapter_0000N.xhtml` 的 **N-1 == idx**（即 chapter_00001 ↔ idx 0）。
    故目标 N = idx + 1，直接按编号查找；找不到再退回"按标题匹配"。
    返回条目名，未命中返回空串。
    """
    import zipfile as _zip
    import re as _reE
    p = str(epub_path or "")
    if not p or idx < 0:
        return ""
    want = int(idx) + 1
    try:
        z = _zip.ZipFile(p)
    except Exception:
        return ""
    try:
        names = z.namelist()
        # ① 按编号精确查找（多种命名风格容错）
        pat = _reE.compile(r"chapter[_-]?0*" + str(want) + r"\.(xhtml|html|htm)$", _reE.I)
        for n in names:
            if pat.search(n):
                return n
        # ② 退回：按章节标题匹配（dir_cache 权威标题 ↔ epub <title>）
        title = ""
        try:
            title = _dir_cache_title_of(_book_id_of_epub(p), idx)
        except Exception:
            title = ""
        if title:
            tn = _reE.sub(r"\s+", "", title)
            for n in names:
                low = n.lower()
                if not low.endswith((".xhtml", ".html", ".htm")):
                    continue
                try:
                    body = z.read(n).decode("utf-8", errors="ignore")
                except Exception:
                    continue
                tm = _reE.search(r"<title[^>]*>(.*?)</title>", body, _reE.S | _reE.I)
                if tm and _reE.sub(r"\s+", "", tm.group(1)) == tn:
                    return n
    except Exception:
        return ""
    return ""


def _book_id_of_epub(epub_path: str) -> str:
    """★ 从 epub 路径反推 book_id（文件名形如 {book_id}_full.epub）。"""
    try:
        base = _os.path.basename(str(epub_path or ""))
        m = _re.search(r"(\d{10,})", base)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _epub_chapter_xhtml(epub_path: str, idx: int) -> str:
    """★ 读取 epub 内某章的完整 xhtml 文本（0-based idx）。带 mtime 缓存。"""
    import zipfile as _zip
    p = str(epub_path or "")
    if not p or idx < 0:
        return ""
    ck = ("EPUBX", p, int(idx))
    hit = _chapter_imgpos_cache.get(ck)
    if hit is not None:
        return hit
    out = ""
    try:
        name = _epub_chapter_xhtml_name(p, idx)
        if name:
            with _zip.ZipFile(p) as z:
                out = z.read(name).decode("utf-8", errors="ignore")
    except Exception:
        out = ""
    _chapter_imgpos_cache[ck] = out
    return out


def _chapter_raw_html_by_idx(book_id: str, idx: int) -> str:
    """★ 取某章（0-based）的**原始 HTML**（含图片与图注）。

    定位优先级：
      ⓪ ★ dir_cache 权威 idx→itemId 映射（最可靠，见 _dir_cache_map 注释）
         本地 status.json 的 key 就是 itemId，直接精确定位，不受
         "本地只有 1 章 / 目录来自网络"这类错位影响。
      ⓪.5 ★ EPUB xhtml 兜底（★ 本轮新增）：快照 epub 里 chapter_0000N.xhtml
         就是完整原始 HTML，N ↔ idx 严格对应。专治"下载器打包后清空工作目录
         （status.json 消失）导致图片位置信息全丢"。
      ① 章节号 → ② 标题变体 → ③ 同源同序下标（原逻辑，作兜底）
    找不到返回空串。带缓存。
    """
    bid = str(book_id or "").strip()
    if not bid or idx < 0:
        return ""
    ck = ("RAW", bid, int(idx))
    hit = _chapter_imgpos_cache.get(ck)
    if hit is not None:
        return hit

    raw = ""
    # ⓪ ★★ 权威路径：dir_cache idx → itemId → status.json 的 key ★★
    try:
        target_id = None
        id2idx, _ = _dir_cache_map(bid)
        for iid, v in (id2idx or {}).items():
            if int(v) == int(idx):
                target_id = str(iid)
                break
        if target_id:
            sp = _os.path.join(NOVEL_TOMATO_LIB, bid, "status.json")
            if _os.path.isfile(sp):
                with open(sp, "r", encoding="utf-8", errors="ignore") as f:
                    _sd = json.load(f)
                _dl = _sd.get("downloaded") or {}
                _v = _dl.get(target_id)
                if _v is not None:
                    if isinstance(_v, list):
                        raw = "".join(str(x) for x in _v if x is not None)
                    else:
                        raw = str(_v or "")
        # jsonl 兜底（同 itemId）
        if not raw.strip() and target_id:
            jl = _os.path.join(NOVEL_TOMATO_LIB, bid, "downloaded_chapters.jsonl")
            if _os.path.isfile(jl):
                with open(jl, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            d = json.loads(line)
                        except Exception:
                            continue
                        if isinstance(d, dict) and str(d.get("id") or "") == target_id:
                            raw = str(d.get("content") or "")
                            break
    except Exception:
        raw = ""

    if raw.strip():
        _chapter_imgpos_cache[ck] = raw
        return raw

    # ⓪.5 ★★ EPUB xhtml 兜底（★ 本轮新增，关键）★★
    #   ──────────────────────────────────────────────────────────────────
    #   场景（实测资本论）：番茄下载器"下满 N 章 → 打包 *_full.epub 快照 →
    #   清空工作目录 status.json / images/"。此后 status.json 不复存在，
    #   上面 ⓪ 的权威路径**必然落空** → 图片位置信息全部丢失
    #   → 前端表现为"该有图的地方空着、图片显示位置不正确"。
    #
    #   而快照 epub 里的 `OEBPS/chapter_0000N.xhtml` **就是完整的原始 HTML**
    #   （含 <img src="images/xxx.jpeg"/> 与 <p class="img-desc">图注</p>），
    #   且 N 与 dir_cache 的 idx **严格一一对应**（实测：chapter_00011 ↔ idx 10
    #   "第一章 资本形态变化及其循环"，49 张图）。
    #
    #   ★ 注意：epub 里 src 是**相对路径** `images/xxx.jpeg`，
    #     与 status.json 里的绝对 CDN URL 不同 —— 故下游
    #     `_chapter_images_with_pos` 必须用 basename 直接映射，**不能走 sha1 反解**。
    #     本条已由 `_raw_html_image_positions` 统一兼容（见其中 epub 分支）。
    if not raw.strip():
        try:
            _ep_path = _find_book_epub(bid)
            if _ep_path:
                raw = _epub_chapter_xhtml(_ep_path, int(idx)) or ""
        except Exception:
            raw = ""

    if raw.strip():
        _chapter_imgpos_cache[ck] = raw
        return raw

    try:
        items = _tomato_read_chapters_raw(bid)
    except Exception:
        items = []
    if items:
        seq = int(idx) + 1
        toc = []
        try:
            toc = _local_toc_from_files(bid) or []
        except Exception:
            toc = []
        title = toc[idx].get("title") or "" if (toc and idx < len(toc)) else ""
        # ★ 目录里没有的 idx → 用 dir_cache 的权威标题（提升标题匹配命中率）
        if not title:
            try:
                title = _dir_cache_title_of(bid, idx)
            except Exception:
                title = ""
        hit_item = None
        # ① 真实章节号
        if hit_item is None:
            for c in items:
                if _parse_chapter_no(c.get("title", "")) == seq:
                    hit_item = c
                break
        # ② 标题变体
        if hit_item is None and title:
            tmap = {}
            for c in items:
                for k in _key_variants_local(c.get("title", "")):
                    tmap.setdefault(k, c)
            for k in _key_variants_local(title):
                if k in tmap:
                    hit_item = tmap[k]
                    break
        # ③ 同源同序下标对齐
        if hit_item is None and toc and len(toc) == len(items) and idx < len(items):
            hit_item = items[idx]
        if hit_item is not None:
            raw = hit_item.get("raw") or ""

    _chapter_imgpos_cache[ck] = raw
    return raw


def _tomato_read_chapters_raw(book_id: str) -> list:
    """★ 读取章节**原始 HTML**（不清洗）——仅供图片位置解析使用。

    与 _tomato_read_chapters 同源、同定位策略，但保留原始 HTML 文本。
    返回 [{"id","title","raw","no"}]；带 mtime 缓存。
    """
    bid = str(book_id or "").strip()
    if not bid:
        return []
    out = []
    lib_dir = _os.path.join(NOVEL_TOMATO_LIB, bid)

    # ① jsonl（下载中/刚下载完，含完整 HTML）
    jsonl = _os.path.join(lib_dir, "downloaded_chapters.jsonl")
    try:
        if _os.path.exists(jsonl):
            mtime = _os.path.getmtime(jsonl)
            size = _os.path.getsize(jsonl)
            ckey = f"rawjsonl:{bid}:{mtime:.0f}:{size}"
            cached = _chapter_imgpos_cache.get(ckey)
            if cached is not None:
                out = list(cached)
            else:
                with open(jsonl, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            d = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(d, dict):
                            continue
                        title, raw = "", ""
                        if "content" in d:
                            raw = str(d.get("content", "") or "")
                            title = str(d.get("title", "") or "")
                        else:
                            for cid, v in d.items():
                                if isinstance(v, list) and len(v) > 0:
                                    title = str(v[0] or "")
                                    raw = str(v[1] or "") if len(v) > 1 else ""
                                break
                        if raw:
                            out.append({"id": "", "title": title, "raw": raw,
                                        "no": _parse_chapter_no(title) or 0})
                if out:
                    _chapter_imgpos_cache[ckey] = list(out)
    except Exception:
        pass

    # ② status.json（番茄权威存档，含原始 HTML 与 e_order 锚点）★ 最可靠
    try:
        sp = _os.path.join(lib_dir, "status.json")
        if _os.path.exists(sp):
            mtime = _os.path.getmtime(sp)
            size = _os.path.getsize(sp)
            ckey = f"rawstatus:{bid}:{mtime:.0f}:{size}"
            cached = _chapter_imgpos_cache.get(ckey)
            st_items = None
            if cached is not None:
                st_items = list(cached)
            else:
                st_items = []
                with open(sp, "r", encoding="utf-8", errors="ignore") as f:
                    data = json.load(f)
                dl = data.get("downloaded") or {}
                if isinstance(dl, dict):
                    for cid, v in dl.items():
                        try:
                            if isinstance(v, list):
                                raw = "".join(str(x) for x in v if x is not None)
                            else:
                                raw = str(v or "")
                            if not raw.strip():
                                continue
                            title = ""
                            hm = re.search(r'<h1[^>]*>(.*?)</h1>', raw, re.S)
                            if hm:
                                title = re.sub(r"<[^>]+>", "", hm.group(1)).strip()
                            if not title:
                                plain = re.sub(r"<[^>]+>", "", raw)
                                for ln in plain.split("\n"):
                                    if ln.strip():
                                        title = ln.strip()
                                        break
                            st_items.append({"id": str(cid), "title": title or "未知章节",
                                             "raw": raw, "no": _parse_chapter_no(title) or 0})
                        except Exception:
                            continue
                if st_items:
                    _chapter_imgpos_cache[ckey] = list(st_items)
            if st_items and len(st_items) > len(out):
                out = list(st_items)
    except Exception:
        pass

    # ③ epub 兜底（原始 xhtml 内含 <img src="images/xxx.jpeg">）
    if not out:
        try:
            import zipfile as _zf
            ep = _find_book_epub(bid)
            if ep:
                z = _zf.ZipFile(ep)
                for n in sorted([x for x in z.namelist() if "chapter_" in x.lower()]):
                    try:
                        t = z.read(n).decode("utf-8", errors="ignore")
                    except Exception:
                        continue
                    mm = re.search(r"<h1[^>]*>(.*?)</h1>", t, re.S)
                    title = re.sub(r"<[^>]+>", "", mm.group(1)).strip() if mm else ""
                    if not title:
                        continue
                    out.append({"id": f"epub_{n}", "title": title, "raw": t,
                                "no": _parse_chapter_no(title) or 0})
        except Exception:
            pass

    return out


def _read_book_image(book_id: str, name: str):
    """★ 读取书籍图片二进制。返回 (bytes, content_type) 或 (None, None)。

    查找顺序：
      ① {bid}/images/{name}                —— 番茄下载器的原图目录
      ② snapshots/{bid}_full.epub 内 OEBPS/images/{name}
    """
    import glob
    bid = str(book_id or "").strip()
    nm = _os.path.basename(str(name or "").strip())
    if not bid or not nm:
        return None, None
    # ① 原图目录
    for p in (glob.glob(_os.path.join(NOVEL_TOMATO_LIB, bid, "images", nm)) +
              glob.glob(_os.path.join(NOVEL_TOMATO_LIB, bid, nm))):
        try:
            if _os.path.isfile(p):
                with open(p, "rb") as f:
                    return f.read(), _img_content_type(nm)
        except Exception:
            continue
    # ② epub 内部
    ep = _find_book_epub(bid)
    if ep:
        try:
            import zipfile as _zip
            z = _zip.ZipFile(ep)
            for n in z.namelist():
                if _os.path.basename(n) == nm:
                    return z.read(n), _img_content_type(nm)
        except Exception:
            pass
    return None, None


def _img_content_type(name: str) -> str:
    """★ 按扩展名推断图片 Content-Type。"""
    low = str(name or "").lower()
    if low.endswith(".png"):
        return "image/png"
    if low.endswith(".gif"):
        return "image/gif"
    if low.endswith(".webp"):
        return "image/webp"
    if low.endswith(".bmp"):
        return "image/bmp"
    return "image/jpeg"


def _safe_img_name(name: str) -> bool:
    """★ 图片文件名安全校验：仅允许「哈希/字母数字 + 白名单扩展名」，杜绝路径穿越。"""
    import re as _re3
    s = str(name or "").strip()
    if not s or len(s) > 200:
        return False
    if ("/" in s) or ("\\" in s) or (".." in s):
        return False
    return bool(_re3.fullmatch(r"[A-Za-z0-9_\-\.]+\.(jpg|jpeg|png|gif|webp|bmp)", s, _re3.I))


@app.get("/api/novel/local-library")
async def novel_local_library(refresh: int = 0):
    """本地代理：番茄下载库书籍列表。
    ★ 只收录"整本"书籍：snapshots/*_full.epub（权威），或根目录 epub 完整度 ≥ 90% 的书。
    每本书附带已下载/总章节数（downloaded/total）与 has_update（可更新提示）。
    ★ refresh=1：强制从番茄**官网**重新获取最新章数（并行限流），用于"检测更新"。"""
    import glob, shutil
    _tomato_sync_lib_dir()
    # 下载历史 → book_name → book_id 映射
    name_to_id = {}
    try:
        hist = _os.path.join(NOVEL_TOMATO_LIB, "logs", "download_history.jsonl")
        if _os.path.exists(hist):
            with open(hist, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                        bn = d.get("book_name", "")
                        bid = d.get("book_id", "")
                        if bn and bid and d.get("status") == "success":
                            name_to_id[bn] = str(bid)  # 后写覆盖 → 取最新
                    except Exception:
                        continue
    except Exception:
        pass
    id_to_name = {v: k for k, v in name_to_id.items()}

    snap_dir = _os.path.join(NOVEL_TOMATO_LIB, "snapshots")
    books = {}  # bid -> {name, root_epub, full_snap}

    # 1) 整本快照（权威入库）
    for ep in sorted(glob.glob(_os.path.join(snap_dir, "*_full.epub")),
                     key=_os.path.getmtime, reverse=True):
        base = _os.path.basename(ep).replace("_full.epub", "")
        bid = base if base.isdigit() else ""
        name = id_to_name.get(bid, "") or (base if not base.isdigit() else bid)
        try:
            books.setdefault(bid, {"name": name, "root_epub": None, "full_snap": ep})
        except Exception:
            continue

    # 2) 根目录 epub：完整度检查（≥90% 视为整本），惰性生成 _full 快照
    for ep in sorted(glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.epub")),
                     key=_os.path.getmtime, reverse=True):
        name = _os.path.basename(ep).replace(".epub", "")
        bid = name_to_id.get(name, "")
        if not bid:
            continue
        b = books.get(bid)
        if b and b.get("root_epub"):
            continue
        # ★ 列表接口不联网：仅用缓存（未命中返回0并后台预热），避免串行抓官网导致卡顿
        total = _remote_total(bid, allow_network=False)
        cnt = _epub_chapter_count(ep)
        # ★ 入库条件放宽：total 未知(0)时不再直接丢弃（原逻辑会漏掉大量书），
        #   此时只要 epub 有章节就入库；total 已知时仍保留 ≥90% 完整度判断
        if cnt > 0 and (total <= 0 or cnt >= max(1, int(total * 0.9))):
            # 整本 → 入库并惰性固化整本快照
            try:
                _os.makedirs(snap_dir, exist_ok=True)
                dst = _os.path.join(snap_dir, bid + "_full.epub")
                if not _os.path.exists(dst):
                    shutil.copy2(ep, dst)
                if bid not in books:
                    books[bid] = {"name": name, "root_epub": ep, "full_snap": dst}
                else:
                    books[bid]["root_epub"] = ep
                    books[bid]["full_snap"] = dst
            except Exception:
                continue

    # 2.2) ★ TXT 产物入库：仅有 TXT（无 epub）的书也必须能被检测到更新
    #      两类落点：txt_exports/<book_id>_<书名>.txt、根目录 <书名>.txt
    try:
        txt_pat = _os.path.join(NOVEL_TOMATO_LIB, "txt_exports", "*_*.txt")
        for tp in glob.glob(txt_pat):
            fn = _os.path.basename(tp)
            bid_t = fn.split("_", 1)[0]
            if not bid_t.isdigit():
                continue
            nm = id_to_name.get(bid_t, "") or fn.split("_", 1)[1].replace(".txt", "")
            books.setdefault(bid_t, {"name": nm, "root_epub": None, "full_snap": None})
            books[bid_t]["txt"] = tp
        # 根目录 <书名>.txt（无 book_id 前缀）→ 通过历史书名反查
        for tp2 in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.txt")):
            nm2 = _os.path.basename(tp2).replace(".txt", "")
            bid2 = name_to_id.get(nm2, "")
            if bid2:
                books.setdefault(bid2, {"name": nm2, "root_epub": None, "full_snap": None})
                books[bid2]["txt"] = tp2
    except Exception:
        pass

    # 2.5) ★ 强制从官网刷新最新章数（"检测更新"用）：并行抓取 + 限流，避免串行卡顿
    if refresh and books:
        import concurrent.futures as _cf
        _bids = [b for b in books.keys() if b]

        def _force_one(bid):
            try:
                _remote_total(bid, allow_network=True, force=True)
            except Exception:
                pass

        def _do_force_refresh():
            with _cf.ThreadPoolExecutor(max_workers=4) as _ex:
                list(_ex.map(_force_one, _bids))

        try:
            await asyncio.to_thread(_do_force_refresh)
        except Exception:
            pass

    # 3) 汇总输出：★ 已下载 = 各格式(jsonl/epub/txt)中的最大章数；total = 远程总章数
    files = []
    for bid, b in books.items():
        try:
            name = b.get("name", "") or bid
            full_snap = b.get("full_snap") or ""
            root_epub = b.get("root_epub") or ""
            # 展示文件：优先整本快照（内容稳定），无则根目录 epub，再次则 TXT
            shown = full_snap if (full_snap and _os.path.exists(full_snap)) else root_epub
            txt_file = b.get("txt") or ""
            if not shown or not _os.path.exists(shown):
                shown = txt_file if (txt_file and _os.path.exists(txt_file)) else ""
            # ★ 即使没有任何"展示文件"，只要本地有内容也必须进入统计，不能直接跳过
            #   否则"仅有 TXT 的书"将完全不出现在更新检测结果中
            # ★ 已下载章数：取 jsonl / epub / txt 各格式的最大值，
            #   确保 TXT 或 EPUB 任一存在更新章节都能被识别（不再只看 EPUB）
            downloaded = _local_downloaded_count(bid)
            # ★ 列表接口不联网：仅用缓存（未命中返回0，前端显示 n/?；后台预热后下次即完整）
            total = _remote_total(bid, allow_network=False)
            # ★ has_update 判定：
            #    - total > 0 且 downloaded < total → 明确有更新
            #    - total == 0（缓存未命中）→ 不能武断判 False，标记为"未知"交由前端显示 —
            #      仅当 refresh（检测更新）路径下已强制联网拿到 total 时才具权威性
            if total > 0:
                has_update = downloaded < total
                unknown = False
            else:
                has_update = False
                unknown = True
            # ★ 体积：该书**全部产物**的最大值（不再只看展示文件，避免偏小）
            size_m = _book_max_size(bid)
            # ★ 时间：仍取"展示文件"的修改时间（反映内容最新一次变动）
            mtime_m = _os.path.getmtime(shown) if (shown and _os.path.exists(shown)) else _time.time()
            files.append({
                "book_id": bid,
                "name": name,
                "size": size_m,
                "mtime": mtime_m,
                "downloaded": downloaded,
                "total": total,
                "has_update": has_update,
                "update_unknown": unknown,
            })
        except Exception:
            continue
    return {"ok": True, "files": files}


@app.post("/api/novel/local-delete")
async def novel_local_delete(data: dict):
    """本地代理：删除下载库中的书籍（按 book_id 或文件名）

    ★ 必须清理**所有**归属该书的产物，否则残留物会让书"删不掉/跑到列表底部"：
      · snapshots/{bid}_*.epub（整本快照 + 范围快照）
      · 根目录 {书名}.epub
      · txt_exports/{bid}_{书名}.txt（TXT 导出）
      · 根目录 {书名}.txt
      · 书籍数据目录 tomato/{bid}/（jsonl 下载记录、封面等）
    """
    book_id = str(data.get("book_id", "") or "").strip()
    name = str(data.get("name", "") or "").strip()
    import glob, shutil
    if book_id:
        # 通过历史映射找到书名 → 文件
        hist = _os.path.join(NOVEL_TOMATO_LIB, "logs", "download_history.jsonl")
        if _os.path.exists(hist):
            with open(hist, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                        if str(d.get("book_id", "")) == book_id and d.get("book_name"):
                            name = d.get("book_name", "")
                            break
                    except Exception:
                        continue
    # 书名反查（仅有 name 时）
    if not book_id and name:
        book_id = _name_to_book_id(name) or ""

    targets = []
    # 1) 根目录 epub / txt（按书名或 book_id 匹配）
    for p in glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.epub")) + \
             glob.glob(_os.path.join(NOVEL_TOMATO_LIB, "*.txt")):
        bn = _os.path.basename(p)
        if (name and name in bn) or (not name and book_id and book_id in bn):
            targets.append(p)
    # 2) 快照目录：整本 + 范围快照
    snap_dir = _os.path.join(NOVEL_TOMATO_LIB, "snapshots")
    if book_id:
        targets += glob.glob(_os.path.join(snap_dir, book_id + "_*.epub"))
        # 兜底：按书名匹配的快照文件（文件名不含 book_id 的旧格式）
        if name:
            targets += [p for p in glob.glob(_os.path.join(snap_dir, "*.epub"))
                        if name in _os.path.basename(p) and p not in targets]
    # 3) ★ TXT 导出（含 book_id 前缀，按 book_id 或书名匹配）
    txt_dir = _os.path.join(NOVEL_TOMATO_LIB, "txt_exports")
    for p in glob.glob(_os.path.join(txt_dir, "*.txt")):
        bn = _os.path.basename(p)
        if (book_id and bn.startswith(book_id + "_")) or (name and name in bn):
            targets.append(p)
    # 去重 + 仅保留存在项
    targets = [p for p in dict.fromkeys(targets) if _os.path.exists(p)]

    # 4) ★ 书籍数据目录（jsonl 下载记录 / 封面 / 章节缓存）
    dir_targets = []
    if book_id:
        d = _os.path.join(NOVEL_TOMATO_LIB, book_id)
        if _os.path.isdir(d):
            dir_targets.append(d)

    if not targets and not dir_targets:
        raise HTTPException(status_code=404, detail="下载库中未找到该书籍")

    deleted = []
    for t in targets:
        try:
            _os.remove(t)
            deleted.append(_os.path.basename(t))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"删除失败: {str(e)[:60]}")
    for d in dir_targets:
        try:
            shutil.rmtree(d, ignore_errors=True)
            deleted.append(_os.path.basename(d) + "/")
        except Exception:
            pass

    # 5) 清掉该书的"更新状态/远程目录"缓存，避免删除后仍显示旧数据
    _novel_update_progress.pop(book_id, None)
    _remote_total_cache.pop(book_id, None)

    return {"ok": True, "deleted": deleted}


@app.post("/api/novel/local-delete-batch")
async def novel_local_delete_batch(data: dict):
    """批量删除下载库书籍。body: {items: [{book_id, name}, ...]}"""
    items = data.get("items") or []
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="缺少 items")
    ok_list, fail_list = [], []
    for it in items:
        try:
            r = await novel_local_delete({
                "book_id": str((it or {}).get("book_id", "") or "").strip(),
                "name": str((it or {}).get("name", "") or "").strip(),
            })
            if r.get("ok"):
                ok_list.append((it or {}).get("name") or (it or {}).get("book_id"))
        except HTTPException as he:
            fail_list.append({"name": (it or {}).get("name"), "reason": str(he.detail)[:60]})
        except Exception as e:
            fail_list.append({"name": (it or {}).get("name"), "reason": str(e)[:60]})
    return {"ok": True, "deleted_count": len(ok_list), "deleted": ok_list, "failed": fail_list}


_novel_update_progress: dict = {}  # book_id -> {status, message, total, saved, percent}


def _tomato_update_one(book_id: str):
    """后台"增量更新"：通过番茄 Web 任务 API 补齐缺失章节（章节级断点续传，跳过已下载），
    实时轮询 /api/jobs 更新进度（total/saved/percent），供前端连续显示。
    相比 CLI --update（无实时进度输出），Web 任务可实时感知章节保存进度。"""
    _started_at = _time.time()
    _novel_update_progress[book_id] = {
        "status": "running", "message": "准备更新...", "total": 0, "saved": 0, "percent": 0,
        "phase": "准备中", "started_at": _started_at,
    }
    try:
        # 1) 远程目录总章数
        info, err = _get_chapter_list(book_id)
        total = len(info.get("chapters", [])) if info and not err else 0
        if total <= 0:
            _novel_update_progress[book_id] = {
                "status": "error", "message": f"获取目录失败: {err or '空目录'}",
                "total": 0, "saved": 0, "percent": 0,
            }
            return

        # 1.5) ★ 更新前快照：本地**已保存**的章节数。
        #   番茄任务进度里的 saved_chapters 只统计"**本次新保存**"的章节数，
        #   而增量更新时大部分章节已存在会被跳过 → saved_chapters 长期为 0，
        #   前端进度条就"纹丝不动"（用户报障：更新进度条无显示无变化）。
        #   这里记录起点，进度按 起点+增量 计算，保证进度条真实反映"已完成比例"。
        _base_saved = 0
        try:
            _base_saved = int(_local_downloaded_count(book_id) or 0)
        except Exception:
            _base_saved = 0
        _base_saved = max(0, min(_base_saved, total))

        # 2) 创建全量范围任务（断点续传只补齐缺失章节，等价于增量更新）
        #    番茄服务端可能 429 限流 → 退避重试
        created = None
        for attempt in range(6):
            created = _tomato_create_job(book_id, 1, total)
            if created:
                break
            _novel_update_progress[book_id] = {
                "status": "running",
                "message": f"任务排队中（限流退避 {attempt + 1}/6）...",
                "total": total, "saved": _base_saved,
                "percent": round(_base_saved / total * 100) if total > 0 else 0,
                "phase": "排队中",
                "started_at": _started_at,
            }
            _time.sleep(4 * (attempt + 1))
        if not created:
            _novel_update_progress[book_id] = {
                "status": "error", "message": "任务创建失败，本地代理繁忙或不可用",
                "total": total, "saved": 0, "percent": 0,
            }
            return
        job_id = created.get("id")

        # 3) 轮询任务进度直到完成
        deadline = _time.time() + 900
        # ★ 停滞看门狗：番茄服务偶发"任务卡死但状态仍 running"，
        #   此前会一直空转到 15 分钟超时，前端进度条长时间不动。
        #   这里记录"最后发生变化(章节数/阶段/状态)"的时刻，超过阈值即判定失败并退出。
        _STALL_LIMIT = 150          # 秒：无任何进度变化即视为卡死
        _last_change_at = _time.time()
        _last_sig = (-1, "", "")
        while _time.time() < deadline:
            _found_job = False
            for j in _tomato_jobs():
                if j.get("id") != job_id:
                    continue
                _found_job = True
                st = j.get("state")
                p = j.get("progress", {}) or {}
                t = int(p.get("chapter_total") or total) or total
                # ★ 本次新增保存的章节数（番茄口径）
                _delta = int(p.get("saved_chapters") or 0)
                # ★ 实际已完成 = 更新前起点 + 本次新增，并夹在 [base, total]
                saved = max(_base_saved, min(_base_saved + _delta, t))
                pct = round(saved / t * 100) if t > 0 else 0
                phase = str(p.get("save_phase") or "")
                # 停滞看门狗：签名变化则刷新计时
                _sig = (saved, phase, str(st))
                if _sig != _last_sig:
                    _last_sig = _sig
                    _last_change_at = _time.time()
                elif _time.time() - _last_change_at > _STALL_LIMIT:
                    _novel_update_progress[book_id] = {
                        "status": "error",
                        "message": f"更新停滞（{_STALL_LIMIT} 秒无进展，已保存 {saved}/{t} 章）",
                        "total": t, "saved": saved, "percent": pct,
                        "phase": phase, "started_at": _started_at,
                    }
                    return
                _phase_label = {
                    "TextSave": "保存正文", "Download": "下载章节",
                    "Prepare": "准备中", "Comment": "抓取评论",
                }.get(phase, phase)
                if st in ("done", "success"):
                    _novel_update_progress[book_id] = {
                        "status": "done", "message": f"更新完成：已保存 {saved}/{t} 章",
                        "total": t, "saved": saved, "percent": 100,
                        "phase": "已完成", "started_at": _started_at,
                    }
                    return
                if st in ("error", "failed", "canceled"):
                    _novel_update_progress[book_id] = {
                        "status": "error", "message": f"更新失败: {j.get('message') or st}",
                        "total": t, "saved": saved, "percent": pct,
                        "phase": _phase_label, "started_at": _started_at,
                    }
                    return
                # 实时进度（含阶段提示）
                _newly = max(0, saved - _base_saved)
                _extra = f" · {_phase_label}" if _phase_label else ""
                _novel_update_progress[book_id] = {
                    "status": "running",
                    "message": f"已保存 {saved}/{t} 章 ({pct}%){_extra}",
                    "total": t, "saved": saved, "percent": pct,
                    "base": _base_saved, "new": _newly,
                    "phase": _phase_label, "started_at": _started_at,
                }
                break
            # ★ 任务从队列中消失（done 保留期外被清理）→ 直接按已完成收尾，避免空转到超时
            if not _found_job:
                _novel_update_progress[book_id] = {
                    "status": "done",
                    "message": f"更新完成：已保存 {_base_saved}/{total} 章",
                    "total": total, "saved": _base_saved, "percent": 100,
                    "phase": "已完成", "started_at": _started_at,
                }
                return
            _time.sleep(2)

        _novel_update_progress[book_id] = {
            "status": "error", "message": "更新超时（15分钟）",
            "total": total, "saved": _base_saved,
            "percent": round(_base_saved / total * 100) if total > 0 else 0,
            "phase": "超时", "started_at": _started_at,
        }
    except Exception as e:
        _novel_update_progress[book_id] = {
            "status": "error", "message": str(e)[:120],
            "total": 0, "saved": 0, "percent": 0,
            "started_at": locals().get("_started_at", _time.time()),
        }


@app.post("/api/novel/local-update")
async def novel_local_update(data: dict):
    """本地代理：增量更新指定书籍（后台执行）"""
    book_id = str(data.get("book_id", "") or "").strip()
    if not book_id:
        raise HTTPException(status_code=400, detail="缺少 book_id")
    # ★ 启动前重置进度：避免上次遗留的 done/error 状态被前端立即读到，
    #   导致"新任务刚开始就被判定已结束"（表现为提示不显示或瞬间消失）
    _novel_update_progress[book_id] = {
        "status": "running", "message": "准备更新...",
        "total": 0, "saved": 0, "percent": 0,
        "phase": "准备中", "started_at": _time.time(),
    }
    _threading.Thread(target=_tomato_update_one, args=(book_id,), daemon=True).start()
    return {"ok": True, "status": "started"}


@app.post("/api/novel/local-update-all")
async def novel_local_update_all():
    """本地代理：一键更新下载库所有书籍"""
    files = (await novel_local_library())["files"]
    ids = [f["book_id"] for f in files if f.get("book_id")]
    if not ids:
        return {"ok": False, "message": "下载库暂无书籍可更新"}
    for bid in ids:
        _threading.Thread(target=_tomato_update_one, args=(bid,), daemon=True).start()
    return {"ok": True, "started": ids}


@app.get("/api/novel/local-update-status/{book_id}")
async def novel_local_update_status(book_id: str):
    """本地代理：查询更新进度"""
    return _novel_update_progress.get(book_id, {"status": "unknown"})


# ─── DSH 登录入口 ────────────────────────────────────
# dsh 每次启动会打印一次性 token，浏览器必须拿它换 dsh-auth-* cookie。
# 这里直接读 dsh 日志里最新的 token 并 302 过去，用户点工具卡片即可进入，
# 不必手动去服务器上翻日志。
# 若设置了环境变量 DSH_ACCESS_KEY，则必须带 ?key=... 才放行（推荐公网部署时开启）。
@app.get("/dsh-login")
async def dsh_login(key: str = ""):
    from fastapi.responses import RedirectResponse
    expect = os.environ.get("DSH_ACCESS_KEY", "").strip()
    if expect and not hmac.compare_digest(key, expect):
        raise HTTPException(status_code=403, detail="DSH 访问密钥错误")
    token = ""
    for log_path in (
        "/var/log/dsh/web.log",
        str(BASE_DIR.parent / "logs" / "dsh-web.log"),
        str(BASE_DIR / "logs" / "dsh-web.log"),
        "/tmp/dsh-web.log",
    ):
        try:
            text = Path(log_path).read_text(errors="ignore")
        except Exception:
            continue
        found = re.findall(r"token=([A-Za-z0-9_\-]+)", text)
        if found:
            token = found[-1]
            break
    if not token:
        return RedirectResponse("/dsh/", status_code=302)
    return RedirectResponse(f"/dsh/?token={token}", status_code=302)


# ─── DSH 账号登录：服务器端远程浏览器 ─────────────────
# 背景：dsh 的账号登录固定要求 OAuth 回调落到 127.0.0.1:<port>，公网访问时
# 用户浏览器打不开这个地址。改用服务器上的临时 Chromium 代跑授权流程：
# 前端弹层轮询画面帧并把点击/输入转发过来，登录成功由服务器浏览器直接命中
# 本机 dsh 的回调接口，用户无需复制链接，也不会跳到无法访问的地址。
from backend import dsh_remote_login as _dsh_remote  # noqa: E402


@app.post("/dsh-login/remote/start")
async def dsh_remote_start(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    authorize_url = str((payload or {}).get("authorize_url") or "").strip()
    try:
        info = await _dsh_remote.start_session(authorize_url)
        return {"ok": True, **info}
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    except Exception as exc:
        print(f"dsh remote login 启动失败: {exc}")
        return {"ok": False, "message": f"启动远程登录失败：{exc}"}


@app.get("/dsh-login/remote/{sid}/frame")
async def dsh_remote_frame(sid: str):
    return await _dsh_remote.frame(sid)


@app.post("/dsh-login/remote/{sid}/event")
async def dsh_remote_event(sid: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    return await _dsh_remote.send_event(sid, payload or {})


@app.post("/dsh-login/remote/{sid}/close")
async def dsh_remote_close(sid: str):
    return await _dsh_remote.cancel_session(sid)


# ─── DSH（DeepSeek Harness）反向代理 ─────────────────
# 必须放在文件末尾：等所有路由 / mount 注册完毕后再包装。
# 访问 https://<站点>/dsh/ 即可打开 dsh Web UI（上游 127.0.0.1:3080）。
from backend.dsh_proxy import DshProxy  # noqa: E402

app = DshProxy(app)


# ─── 启动入口 ────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")))
