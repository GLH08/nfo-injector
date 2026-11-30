#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FastAPI 主应用
- REST API
- WebSocket 实时日志
- 静态文件服务（前端）
"""

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import List, Optional, Dict

# ─── 日志配置 ──────────────────────────────────────────────────
# 确保 data 目录存在，设置文件日志
data_dir = Path("data")
data_dir.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(data_dir / "nfo-injector.log", encoding="utf-8"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("nfo-injector")


from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from backend.config import (
    AppConfig, Library, get_config, load_config, save_config,
    resolve_library, split_lib_path, mask_proxy_url,
)
from backend.nfo_handler import (
    NfoStatus, analyze_nfo, find_nfo_for_strm,
    STATUS_LABELS, STATUS_COLORS
)
from backend.file_browser import (
    browse_directory, EntryType, StatusCount,
)
from backend import file_browser
from backend.task_manager import task_manager, TaskStatus, probe_strm
from backend.media_index import media_index

# ─── 应用初始化 ────────────────────────────────────────────────
app = FastAPI(
    title="NFO MediaInfo 注入管理器",
    description="为 Emby STRM 库精确注入 MediaInfo 信息",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── 请求/响应模型 ─────────────────────────────────────────────

class InjectRequest(BaseModel):
    path: str = Field(description="<库id>/<库内相对路径>（文件或目录）")
    scope: str = Field(default="recursive", description="'file' | 'directory' | 'recursive'")
    force: bool = Field(default=False, description="是否强制覆盖已有 MediaInfo")
    filter_status: List[str] = Field(
        default=["EMPTY", "MISSING", "PARTIAL"],
        description="只处理这些状态的文件，空列表表示全部"
    )
    concurrency: Optional[int] = Field(default=None, description="并发数（覆盖全局配置）")
    timeout: Optional[int] = Field(default=None, description="FFprobe 超时（覆盖全局配置）")
    use_mock: bool = Field(default=False, description="是否使用虚拟数据填充（跳过FFprobe探测）")


class ConfigUpdate(BaseModel):
    libraries: Optional[List[Library]] = None
    ffprobe_timeout: Optional[int] = None
    max_concurrency: Optional[int] = None
    guess_extensions: Optional[List[str]] = None
    max_retries: Optional[int] = None
    retry_delay: Optional[float] = None
    forbidden_retry_delay: Optional[float] = None
    scan_cache_ttl: Optional[float] = None
    exclude_dirs: Optional[List[str]] = None
    cdn_proxy: Optional[str] = None


# ─── 配置 API ──────────────────────────────────────────────────

def _config_to_api_dict(cfg: AppConfig) -> dict:
    """序列化配置到 API 响应：仅在此边界对 cdn_proxy 脱敏。"""
    data = cfg.model_dump()
    data["cdn_proxy"] = mask_proxy_url(data.get("cdn_proxy", ""))
    return data


def _format_config_validation_error(e: ValidationError) -> str:
    """构造不含原始 input 值的校验错误信息，避免 cdn_proxy 凭据泄漏到异常/日志。"""
    parts = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err.get("loc", ()))
        msg = err.get("msg", "参数校验失败")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "配置参数校验失败"


@app.get("/api/config")
async def get_config_api():
    config = get_config()
    return _config_to_api_dict(config)


@app.put("/api/config")
async def update_config(update: ConfigUpdate):
    config = get_config()
    data = config.model_dump()
    masked_current_proxy = mask_proxy_url(config.cdn_proxy)

    for key, value in update.model_dump(exclude_none=True).items():
        if key == "cdn_proxy":
            if value.strip() == masked_current_proxy or "***" in value:
                continue
        data[key] = value

    try:
        new_config = AppConfig(**data)
    except ValidationError as e:
        raise HTTPException(422, detail=_format_config_validation_error(e))
    save_config(new_config)
    return _config_to_api_dict(new_config)


# ─── 文件浏览 API ──────────────────────────────────────────────

@app.get("/api/browse")
async def browse(path: str = ""):
    config = get_config()

    # 根：返回库列表
    if not path:
        result = []
        for lib in config.libraries:
            if not lib.enabled:
                continue
            result.append({
                "name": lib.name or lib.id,
                "relative_path": lib.id,
                "entry_type": EntryType.LIBRARY,
                "has_children": True,
            })
        return {"path": "", "entries": result}

    # 库内
    try:
        lib, abs_dir = split_lib_path(path, config)
    except ValueError as e:
        raise HTTPException(404, str(e))

    entries = await asyncio.get_event_loop().run_in_executor(
        None,
        browse_directory,
        abs_dir,
        lib.id,
        Path(lib.strm_path),
        config.exclude_dirs,
        config.scan_cache_ttl,
    )

    media_index.load()
    result = []
    for e in entries:
        # STRM relative_path 形如 "<lib_id>/<库内相对路径>"，去前缀后查 media_index
        lib_rel = e.relative_path.split("/", 1)[1] if "/" in e.relative_path else e.relative_path
        d = {
            "name": e.name,
            "relative_path": e.relative_path,
            "entry_type": e.entry_type,
            "has_children": e.has_children,
        }
        if e.entry_type == EntryType.STRM_FILE:
            d.update({
                "nfo_path": e.nfo_path,
                "nfo_status": e.nfo_status,
                "nfo_status_label": e.nfo_status_label,
                "nfo_status_color": e.nfo_status_color,
                "missing_fields": e.missing_fields,
                "indexed": media_index.get(lib.id, lib_rel) is not None,
            })
        result.append(d)

    return {"path": path, "entries": result}


@app.get("/api/scan")
async def scan(path: str = "", force: bool = False):
    """递归统计路径下各状态数量（用于目录徽章）；path 为空时对所有启用库求和。
    命中扫描缓存则直接返回，未命中/过期才递归扫描并填充缓存。
    force=True 时绕过缓存查询，强制重扫并刷新缓存（手动刷新用）。"""
    config = get_config()
    ttl = config.scan_cache_ttl
    loop = asyncio.get_event_loop()

    if not path:
        total = StatusCount()
        for lib in config.libraries:
            if not lib.enabled:
                continue
            cached = file_browser.counts_from_cache(lib.id, ttl, lib.id) if (ttl > 0 and not force) else None
            if cached is not None:
                total.merge(cached)
            else:
                c = await loop.run_in_executor(
                    None, file_browser.scan_and_cache,
                    Path(lib.strm_path), lib.id, Path(lib.strm_path), config.exclude_dirs,
                )
                total.merge(c)
        return {"path": "", **total.to_dict()}

    try:
        lib, abs_dir = split_lib_path(path, config)
    except ValueError as e:
        raise HTTPException(404, str(e))

    subtree_key = path  # path 已是 "<lib_id>" 或 "<lib_id>/..." 形式
    cached = file_browser.counts_from_cache(subtree_key, ttl, lib.id) if (ttl > 0 and not force) else None
    if cached is not None:
        return {"path": path, **cached.to_dict()}
    counts = await loop.run_in_executor(
        None, file_browser.scan_and_cache,
        abs_dir, lib.id, Path(lib.strm_path), config.exclude_dirs,
    )
    return {"path": path, **counts.to_dict()}


@app.delete("/api/scan-cache")
async def invalidate_scan_cache():
    """全局手动刷新：清空整个扫描缓存。"""
    file_browser.clear_scan_cache()
    return {"message": "扫描缓存已清空"}


# ─── 媒体索引 API ─────────────────────────────────────────────

# 媒体索引刷新后台任务：避免大目录同步阻塞 → nginx 502
_refresh_jobs: Dict[str, Dict] = {}
_refresh_lock = asyncio.Lock()


@app.post("/api/media-index/refresh")
async def refresh_media_index(path: str = ""):
    config = get_config()
    if not path:
        raise HTTPException(400, "需要 path")
    try:
        lib, abs_dir = split_lib_path(path, config)
    except ValueError as e:
        raise HTTPException(404, str(e))
    # subdir_relative = path 去掉 lib_id/ 前缀
    parts = path.split("/", 1)
    subdir = parts[1] if len(parts) > 1 else ""

    job_id = uuid.uuid4().hex[:12]
    job = {
        "job_id": job_id,
        "path": path,
        "status": "running",
        "progress": {"total": 0, "scanned": 0, "indexed": 0, "missing": 0},
        "result": None,
        "error": None,
    }
    async with _refresh_lock:
        if len(_refresh_jobs) >= 200:
            done_ids = [
                jid for jid, j in _refresh_jobs.items()
                if j.get("status") in ("completed", "failed")
            ]
            for jid in done_ids[: len(done_ids) - 100] if len(done_ids) > 100 else []:
                _refresh_jobs.pop(jid, None)
        _refresh_jobs[job_id] = job

    def _run():
        def _on_progress(p):
            job["progress"] = p
        try:
            res = media_index.refresh_index(
                lib.id, Path(lib.strm_path), config.exclude_dirs,
                config.guess_extensions, subdir,
                lib.media_path or None, on_progress=_on_progress,
            )
            job["result"] = res
            job["status"] = "completed"
        except Exception as e:
            logger.exception("media-index refresh fail")
            job["error"] = str(e)
            job["status"] = "failed"

    loop = asyncio.get_event_loop()
    loop.run_in_executor(None, _run)
    return {"job_id": job_id}


@app.get("/api/media-index/refresh/status")
async def refresh_media_index_status(job_id: str):
    job = _refresh_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "progress": job["progress"],
        "result": job["result"],
        "error": job["error"],
    }


@app.get("/api/media-index")
async def get_media_index(path: str = ""):
    config = get_config()
    media_index.load()
    if not path:
        return {lib.id: media_index.count(lib.id) for lib in config.libraries}
    parts = path.split("/", 1)
    lib_id = parts[0]
    return {"count": media_index.count(lib_id)}


@app.get("/api/issues")
async def find_issues(path: str = ""):
    """查找指定库内目录下所有问题文件（非 HEALTHY）"""
    config = get_config()
    try:
        lib, target_dir = split_lib_path(path, config)
    except ValueError as e:
        raise HTTPException(404, str(e))

    lib_strm_path = Path(lib.strm_path)
    lib_id = lib.id
    issues = []
    traversal_errors = []

    def _to_api_path(p: Path) -> str:
        try:
            rel = p.relative_to(lib_strm_path).as_posix()
            return lib_id if rel == "." else f"{lib_id}/{rel}"
        except Exception:
            return str(p)

    def _find_issues_recursive(current_path: Path):
        try:
            for item in current_path.iterdir():
                if item.is_dir():
                    if config.exclude_dirs and item.name.lower() in [d.lower() for d in config.exclude_dirs]:
                        continue
                    _find_issues_recursive(item)
                elif item.suffix.lower() == ".strm":
                    rel_path = f"{lib_id}/{item.relative_to(lib_strm_path).as_posix()}"
                    nfo_path = find_nfo_for_strm(item)
                    detail = analyze_nfo(nfo_path)
                    if detail.status != NfoStatus.HEALTHY:
                        issues.append({
                            "path": rel_path,
                            "status": detail.status,
                            "status_label": detail.status_label,
                            "status_color": detail.status_color,
                        })
        except Exception as e:
            logger.warning(f"遍历问题文件目录失败 {current_path}: {e}")
            traversal_errors.append({
                "path": _to_api_path(current_path),
                "error": str(e),
            })

    if target_dir.is_dir():
        await asyncio.get_event_loop().run_in_executor(
            None, _find_issues_recursive, target_dir
        )

    return {"path": path, "issues": issues, "traversal_errors": traversal_errors}


# ─── NFO 详情 API ─────────────────────────────────────────────

@app.get("/api/nfo")
async def get_nfo(path: str):
    """
    获取指定 STRM 文件对应 NFO 的详细信息
    path: "<库id>/<库内相对路径>"
    """
    config = get_config()
    try:
        lib, strm_path = split_lib_path(path, config)
    except ValueError as e:
        raise HTTPException(404, str(e))

    if not strm_path.exists():
        raise HTTPException(404, f"STRM 文件不存在: {path}")

    nfo_path = find_nfo_for_strm(strm_path)
    detail = analyze_nfo(nfo_path)

    # 序列化 stream_details
    sd_data = None
    if detail.stream_details:
        sd = detail.stream_details
        sd_data = {
            "video": [vars(v) for v in sd.video_streams],
            "audio": [vars(a) for a in sd.audio_streams],
            "subtitle": [vars(s) for s in sd.subtitle_streams],
        }

    return {
        "strm_path": path,
        "nfo_path": str(nfo_path) if nfo_path else None,
        "status": detail.status,
        "status_label": detail.status_label,
        "status_color": detail.status_color,
        "missing_fields": detail.missing_fields,
        "stream_details": sd_data,
        "raw_xml": detail.raw_xml,
        "parse_error": detail.parse_error,
    }


@app.get("/api/ffprobe")
async def probe_only(path: str):
    """
    仅探测媒体信息，不写入 NFO
    引擎与注入一致：库配 media_url_root → mediainfo(HTTP) 优先，失败自动回退 ffprobe
    path: "<库id>/<库内相对路径>"
    """
    config = get_config()
    try:
        lib, strm_path = split_lib_path(path, config)
    except ValueError as e:
        raise HTTPException(404, str(e))

    result = await asyncio.get_event_loop().run_in_executor(
        None,
        probe_strm,
        config,
        strm_path,
        config.ffprobe_timeout,
    )

    return {
        "success": result.success,
        "tried_path": result.tried_path,
        "tried_extension": result.tried_extension,
        "error": result.error,
        "error_type": result.error_type,
        "data": result.data,
    }


# ─── 注入任务 API ─────────────────────────────────────────────

@app.post("/api/inject")
async def create_inject_task(req: InjectRequest, background_tasks: BackgroundTasks):
    config = get_config()

    task, created = task_manager.get_or_create_task(
        relative_path=req.path,
        scope=req.scope,
        force=req.force,
        filter_status=req.filter_status,
        concurrency=req.concurrency or config.max_concurrency,
        timeout=req.timeout or config.ffprobe_timeout,
        use_mock=req.use_mock,
    )

    if created:
        background_tasks.add_task(task_manager.run_task, task, config)

    return {"task_id": task.task_id, "status": task.status, "deduplicated": not created}


@app.get("/api/tasks")
async def list_tasks():
    from datetime import datetime
    return {
        "tasks": task_manager.list_tasks(),
        "server_time": datetime.now().isoformat()
    }


@app.get("/api/task/{task_id}")
async def get_task(task_id: str):
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(404, f"Task not found: {task_id}")

    return {
        **task.to_dict(),
        "logs": [
            {"timestamp": l.timestamp, "level": l.level, "message": l.message}
            for l in task.logs[-200:]
        ],
    }


@app.delete("/api/task/{task_id}")
async def cancel_task(task_id: str):
    success = task_manager.cancel_task(task_id)
    if not success:
        raise HTTPException(400, "任务不存在或已结束，无法取消")
    return {"message": "取消信号已发送"}


@app.delete("/api/tasks/history")
async def clear_task_history():
    task_manager.clear_history()
    return {"message": "历史任务已清空"}


# ─── 单文件注入 API（快捷）────────────────────────────────────

@app.post("/api/inject-file")
async def inject_single_file(
    path: str,
    force: bool = False,
    background_tasks: BackgroundTasks = None,
):
    """快捷接口：对单个 STRM 文件注入"""
    config = get_config()
    try:
        lib, strm_path = split_lib_path(path, config)
    except ValueError as e:
        raise HTTPException(404, str(e))

    if not strm_path.exists():
        raise HTTPException(404, f"STRM 文件不存在: {path}")

    task, created = task_manager.get_or_create_task(
        relative_path=path,
        scope="file",
        force=force,
        filter_status=[],
        concurrency=1,
        timeout=config.ffprobe_timeout,
    )

    if created:
        background_tasks.add_task(task_manager.run_task, task, config)
    return {"task_id": task.task_id, "status": task.status, "deduplicated": not created}


# ─── WebSocket ────────────────────────────────────────────────

@app.websocket("/ws/logs/{task_id}")
async def websocket_logs(websocket: WebSocket, task_id: str):
    await websocket.accept()

    task = task_manager.get_task(task_id)
    if not task:
        await websocket.send_json({"type": "error", "message": f"Task {task_id} not found"})
        await websocket.close()
        return

    queue = task_manager.subscribe(task_id)

    # 先推送历史日志
    for log in task.logs:
        await websocket.send_json({
            "type": "log",
            "task_id": task_id,
            "timestamp": log.timestamp,
            "level": log.level,
            "message": log.message,
        })

    # 如果任务已结束，推送状态后关闭
    if task.status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.FAILED):
        await websocket.send_json({"type": "done", "task_id": task_id, "status": task.status})
        task_manager.unsubscribe(task_id, queue)
        await websocket.close()
        return

    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=30.0)
                await websocket.send_json(event)
                if event.get("type") == "done":
                    break
            except asyncio.TimeoutError:
                try:
                    await websocket.send_json({"type": "ping"})
                except Exception:
                    break
    except WebSocketDisconnect:
        pass
    finally:
        task_manager.unsubscribe(task_id, queue)


# ─── 状态标签 API ─────────────────────────────────────────────

@app.get("/api/status-labels")
async def get_status_labels():
    return {
        status.value: {
            "label": STATUS_LABELS[status],
            "color": STATUS_COLORS[status],
        }
        for status in NfoStatus
    }


# ─── 静态文件（前端）────────────────────────────────────────

FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")


# ─── 启动入口（直接运行时）──────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    load_config()
    uvicorn.run("backend.main:app", host="0.0.0.0", port=18880, reload=False)
