"""安全边界、media_index 降级保护、task_manager 作用域/并发/取消记账回归测试。"""
import asyncio
import json
import threading
import time
import pytest
from fastapi.testclient import TestClient

import backend.config as config
from backend.config import AppConfig, Library, split_lib_path
from backend import file_browser as fb
from backend import media_index as mi_mod
from backend.media_index import media_index
from backend.main import app
from backend.nfo_handler import NfoStatus, analyze_nfo
from backend.ffprobe_runner import ProbeResult
import backend.task_manager as tm_mod
from backend.task_manager import task_manager, TaskStatus


def test_split_lib_path_blocks_absolute_and_null_injection():
    """双斜杠绝对路径注入（lib1//etc/passwd）与空字节必须被拦截。"""
    cfg = AppConfig(libraries=[
        Library(id="lib1", name="L1", strm_path="/apps/strm", media_path="/apps/media"),
    ])
    for bad in ["lib1//etc/passwd", "lib1/a/../../etc/passwd", "lib1/a\x00b"]:
        with pytest.raises(ValueError):
            split_lib_path(bad, cfg)


def test_media_index_refresh_refuses_wipe_when_roots_missing(tmp_path, monkeypatch):
    """STRM 或媒体根目录不存在（挂载断开）时，refresh_index 必须报错且保留旧索引不被清空。"""
    idx_file = tmp_path / "media_index.json"
    monkeypatch.setattr(mi_mod, "_INDEX_FILE", idx_file)
    media_index._data = None
    media_index._loaded = False

    strm_root = tmp_path / "strm"
    media_root = tmp_path / "media"
    (strm_root / "A").mkdir(parents=True)
    (media_root / "A").mkdir(parents=True)
    (strm_root / "A" / "A.strm").write_text("http://x", encoding="utf-8")
    (media_root / "A" / "A.mp4").write_text("x", encoding="utf-8")

    # 正常建立索引
    r = media_index.refresh_index("lib1", strm_root, [], [".mp4"], lib_media_path=str(media_root))
    assert r["indexed"] == 1
    assert media_index.get("lib1", "A/A.strm") == "A.mp4"

    # 模拟媒体目录断开（不存在）→ 抛 FileNotFoundError，旧索引必须完好保留
    with pytest.raises(FileNotFoundError):
        media_index.refresh_index("lib1", strm_root, [], [".mp4"],
                                  lib_media_path=str(tmp_path / "disconnected_media"))
    assert media_index.get("lib1", "A/A.strm") == "A.mp4"

    # 模拟 STRM 子路径不存在 → 抛 FileNotFoundError，旧索引完好保留
    with pytest.raises(FileNotFoundError):
        media_index.refresh_index("lib1", strm_root, [], [".mp4"], subdir_relative="NonExist")
    assert media_index.get("lib1", "A/A.strm") == "A.mp4"

    # 通过 API 触发刷新失败应显式标记 failed（非静默 completed）
    config._config_cache = AppConfig(libraries=[
        Library(id="lib1", name="L1", strm_path=str(strm_root),
                media_path=str(tmp_path / "disconnected_media")),
    ])
    with TestClient(app) as client:
        resp = client.post("/api/media-index/refresh?path=lib1")
        assert resp.status_code == 200
        jid = resp.json()["job_id"]
        status = None
        for _ in range(100):
            status = client.get(f"/api/media-index/refresh/status?job_id={jid}").json()
            if status["status"] in ("completed", "failed"):
                break
            time.sleep(0.01)
        assert status["status"] == "failed"
        assert status["error"]


def test_media_index_load_non_dict_json_and_subdir_slash_cleanup(tmp_path, monkeypatch):
    """media_index.json 损坏或非对象时安全回退空字典；带尾斜杠 subdir 刷新能清理旧条目。"""
    idx_file = tmp_path / "media_index.json"
    idx_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(mi_mod, "_INDEX_FILE", idx_file)
    media_index._data = None
    media_index._loaded = False
    media_index.load()
    assert media_index.count("lib1") == 0

    strm_root = tmp_path / "strm"
    (strm_root / "Sub").mkdir(parents=True)
    (strm_root / "Sub" / "A.strm").write_text("x", encoding="utf-8")
    (strm_root / "Sub" / "A.mp4").write_text("x", encoding="utf-8")
    media_index.refresh_index("lib1", strm_root, [], [".mp4"])
    assert media_index.get("lib1", "Sub/A.strm") == "A.mp4"

    # 删除媒体文件并用带尾斜杠的 subdir_relative 刷新 → 旧条目应被清理
    (strm_root / "Sub" / "A.mp4").unlink()
    media_index.refresh_index("lib1", strm_root, [], [".mp4"], subdir_relative="Sub/")
    assert media_index.get("lib1", "Sub/A.strm") is None


def test_task_directory_scope_with_cache_only_touches_direct_children(tmp_path):
    """scope='directory' 命中缓存时仅处理当前目录直接子文件，绝不越界注入子目录，且忽略已删文件。"""
    root = tmp_path / "Emby"
    (root / "Dir" / "Child").mkdir(parents=True)
    (root / "Dir" / "top.strm").write_text("http://x", encoding="utf-8")
    (root / "Dir" / "top.nfo").write_text("<movie></movie>", encoding="utf-8")
    (root / "Dir" / "deleted.strm").write_text("http://x", encoding="utf-8")
    (root / "Dir" / "deleted.nfo").write_text("<movie></movie>", encoding="utf-8")
    (root / "Dir" / "Child" / "deep.strm").write_text("http://x", encoding="utf-8")
    (root / "Dir" / "Child" / "deep.nfo").write_text("<movie></movie>", encoding="utf-8")

    config._config_cache = AppConfig(
        libraries=[Library(id="lib1", name="L1", strm_path=str(root), media_path=str(tmp_path / "m"))],
        scan_cache_ttl=600,
    )
    fb.clear_scan_cache()
    fb.scan_and_cache(root / "Dir", "lib1", root, [])

    # 缓存后删除 deleted.strm
    (root / "Dir" / "deleted.strm").unlink()

    task = task_manager.create_task(
        relative_path="lib1/Dir",
        scope="directory",
        force=False,
        filter_status=["EMPTY"],
        concurrency=2,
        timeout=5,
        use_mock=True,
    )
    asyncio.run(task_manager.run_task(task, config.get_config()))

    assert task.status == TaskStatus.COMPLETED
    assert task.progress.success == 1
    assert task.progress.failed == 0
    # 直接子文件 top.nfo 被注入，深层 Child/deep.nfo 未被触碰
    assert analyze_nfo(root / "Dir" / "top.nfo").status == NfoStatus.PARTIAL
    assert analyze_nfo(root / "Dir" / "Child" / "deep.nfo").status == NfoStatus.EMPTY


def test_task_concurrency_limit_and_cancel_stops_nfo_write(tmp_path, monkeypatch):
    """task.concurrency=1 生效；取消任务后不继续写 NFO，且取消计数一致、PENDING 取消发 done。"""
    root = tmp_path / "Emby"
    (root / "A").mkdir(parents=True)
    for name in ("1", "2", "3"):
        (root / "A" / f"{name}.strm").write_text("http://x", encoding="utf-8")
        (root / "A" / f"{name}.nfo").write_text("<movie></movie>", encoding="utf-8")

    cfg = AppConfig(
        libraries=[Library(id="lib1", name="L1", strm_path=str(root), media_path=str(tmp_path / "m"))],
        max_concurrency=4,
        scan_cache_ttl=0,
    )
    config._config_cache = cfg
    fb.clear_scan_cache()

    # 验证 PENDING 取消会广播 done 事件
    pending_task = task_manager.create_task("lib1", "recursive", False, ["EMPTY"], 1, 5, use_mock=False)
    q = task_manager.subscribe(pending_task.task_id)
    assert task_manager.cancel_task(pending_task.task_id) is True
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert any(e.get("type") == "done" and e.get("status") == TaskStatus.CANCELLED for e in events)
    task_manager.unsubscribe(pending_task.task_id, q)

    # 验证 task.concurrency=1（低于全局 4）生效，且第 1 个文件探测中触发取消后不写入 NFO
    active = {"cur": 0, "max": 0}
    lock = threading.Lock()
    task = task_manager.create_task("lib1", "recursive", False, ["EMPTY"], concurrency=1, timeout=5, use_mock=False)

    def fake_probe_strm(c, strm_path, timeout, stop_event, log_cb):
        with lock:
            active["cur"] += 1
            active["max"] = max(active["max"], active["cur"])
        time.sleep(0.05)
        # 在首个探测结束前取消任务，模拟竞态：探测即使返回 success，也不得继续写 NFO
        task._cancel_async.set()
        task._stop_thread.set()
        with lock:
            active["cur"] -= 1
        return ProbeResult(
            success=True,
            data={"streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920,
                               "height": 1080, "r_frame_rate": "24", "duration": "100"}],
                  "format": {"duration": "100"}},
            tried_path=str(strm_path), tried_extension=".mp4",
            error=None, error_type=None, raw_stderr=None,
        )

    monkeypatch.setattr(tm_mod, "probe_strm", fake_probe_strm)
    asyncio.run(task_manager.run_task(task, cfg))

    assert active["max"] == 1, f"task.concurrency=1 未生效，实际最大并发={active['max']}"
    assert task.status == TaskStatus.CANCELLED
    assert task.progress.success == 0
    assert task.progress.processed == 0
    assert task.progress.cancelled == 3
    # 全部 NFO 保持 EMPTY，没有被已取消的任务误写入
    for name in ("1", "2", "3"):
        assert analyze_nfo(root / "A" / f"{name}.nfo").status == NfoStatus.EMPTY
