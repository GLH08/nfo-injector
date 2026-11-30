"""设计项 D01–D05 专项测试：去重、任务持久化、配置脱敏、issues 遍历错误、mock duration。"""
import json
from pathlib import Path
from fastapi.testclient import TestClient

import backend.config as config
from backend.config import AppConfig, Library, mask_proxy_url
from backend.main import app
from backend.nfo_handler import NfoStatus, analyze_nfo, inject_mock_mediainfo_to_nfo
from backend.task_manager import TaskLog, TaskManager, TaskStatus, task_manager


# ─── D01｜重复提交去重 ─────────────────────────────────────────

def test_d01_inject_deduplicates_active_task_and_creates_after_completion(tmp_path, monkeypatch):
    """同 relative_path + scope 已有 RUNNING 任务时返回同一 task_id 且 deduplicated=true；完成后再提交应新建。"""
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    config._config_cache = AppConfig(
        libraries=[Library(id="lib1", name="L1", strm_path=str(tmp_path / "strm"), media_path=str(tmp_path / "media"))],
    )
    monkeypatch.setattr(task_manager, "_tasks", {})

    run_calls = []

    async def fake_run_task(task, cfg):
        run_calls.append(task.task_id)

    monkeypatch.setattr(task_manager, "run_task", fake_run_task)

    # 构造一个 RUNNING 状态的既有任务
    existing = task_manager.create_task(
        relative_path="lib1/Movies",
        scope="recursive",
        force=False,
        filter_status=["EMPTY"],
        concurrency=2,
        timeout=60,
        use_mock=False,
    )
    existing.status = TaskStatus.RUNNING

    client = TestClient(app)

    # 1. 同 path + scope 再次提交 → 命中去重，不新建任务、不触发 run_task
    resp1 = client.post("/api/inject", json={"path": "lib1/Movies", "scope": "recursive"})
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["task_id"] == existing.task_id
    assert body1["status"] == TaskStatus.RUNNING
    assert body1["deduplicated"] is True
    assert len(task_manager._tasks) == 1
    assert run_calls == []

    # 2. 不同 scope 不应去重
    resp_diff = client.post("/api/inject", json={"path": "lib1/Movies", "scope": "directory"})
    assert resp_diff.status_code == 200
    body_diff = resp_diff.json()
    assert body_diff["task_id"] != existing.task_id
    assert body_diff["deduplicated"] is False
    assert len(task_manager._tasks) == 2
    assert len(run_calls) == 1

    # 3. 既有任务结束（置 COMPLETED）后再提交同 path + scope → 应新建任务
    existing.status = TaskStatus.COMPLETED
    resp2 = client.post("/api/inject", json={"path": "lib1/Movies", "scope": "recursive"})
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["task_id"] != existing.task_id
    assert body2["deduplicated"] is False
    assert len(task_manager._tasks) == 3
    assert len(run_calls) == 2


def test_d01_inject_file_deduplicates_and_create_task_unchanged(tmp_path, monkeypatch):
    """POST /api/inject-file 同样支持去重，且 TaskManager.create_task 原有语义不变（每次都新建）。"""
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    strm_root = tmp_path / "strm"
    (strm_root / "Movie").mkdir(parents=True)
    (strm_root / "Movie" / "A.strm").write_text("http://x", encoding="utf-8")
    config._config_cache = AppConfig(
        libraries=[Library(id="lib1", name="L1", strm_path=str(strm_root), media_path=str(tmp_path / "media"))],
    )
    monkeypatch.setattr(task_manager, "_tasks", {})

    run_calls = []

    async def fake_run_task(task, cfg):
        run_calls.append(task.task_id)

    monkeypatch.setattr(task_manager, "run_task", fake_run_task)

    # create_task 仍每次新建
    t1 = task_manager.create_task("lib1/Movie/A.strm", "file", False, [], 1, 60)
    t2 = task_manager.create_task("lib1/Movie/A.strm", "file", False, [], 1, 60)
    assert t1.task_id != t2.task_id

    # 清空后测试 /api/inject-file 去重
    task_manager._tasks.clear()
    existing = task_manager.create_task("lib1/Movie/A.strm", "file", False, [], 1, 60)
    existing.status = TaskStatus.RUNNING

    client = TestClient(app)
    r = client.post("/api/inject-file", params={"path": "lib1/Movie/A.strm"})
    assert r.status_code == 200
    assert r.json()["task_id"] == existing.task_id
    assert r.json()["deduplicated"] is True
    assert run_calls == []


# ─── D02｜任务状态持久化 ───────────────────────────────────────

def test_d02_task_persistence_recovery_and_clear_history(tmp_path, monkeypatch):
    """任务状态持久化到 CONFIG_FILE.parent/tasks.json，重启恢复语义与 clear_history 同步落盘正确。"""
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    tasks_file = tmp_path / "tasks.json"

    tm1 = TaskManager()

    # 造一个 COMPLETED 任务与一个 RUNNING 任务、一个 PENDING 任务
    done_task = tm1.create_task("lib1/Done", "recursive", False, ["EMPTY"], 2, 60, use_mock=True)
    done_task.status = TaskStatus.COMPLETED
    done_task.progress.total = 3
    done_task.progress.processed = 3
    done_task.progress.success = 2
    done_task.progress.failed = 1
    done_task.progress.err_timeout = 1
    done_task.started_at = "2026-01-01T00:00:01"
    done_task.finished_at = "2026-01-01T00:00:05"
    # 写入超过 500 条日志验证截断上限
    done_task.logs = [
        TaskLog(timestamp=f"2026-01-01T00:00:{i % 60:02d}", level="info", message=f"log-{i}")
        for i in range(520)
    ]

    running_task = tm1.create_task("lib1/Running", "directory", True, [], 1, 30, use_mock=False)
    running_task.status = TaskStatus.RUNNING
    running_task.started_at = "2026-01-01T00:01:00"

    pending_task = tm1.create_task("lib1/Pending", "file", False, [], 1, 30, use_mock=False)
    # 触发落盘
    tm1._save_tasks()

    # 断言落盘文件是合法 JSON
    assert tasks_file.exists()
    raw = json.loads(tasks_file.read_text(encoding="utf-8"))
    assert isinstance(raw, list)
    assert len(raw) == 3

    # 模拟进程重启：新建 TaskManager 实例从磁盘恢复
    tm2 = TaskManager()

    r_done = tm2.get_task(done_task.task_id)
    assert r_done is not None
    assert r_done.status == TaskStatus.COMPLETED
    assert r_done.relative_path == "lib1/Done"
    assert r_done.use_mock is True
    assert r_done.progress.total == 3
    assert r_done.progress.success == 2
    assert r_done.progress.err_timeout == 1
    assert r_done.finished_at == "2026-01-01T00:00:05"
    assert len(r_done.logs) == 500
    assert r_done.logs[0].message == "log-20"
    assert r_done.logs[-1].message == "log-519"

    for interrupted_id in (running_task.task_id, pending_task.task_id):
        r_int = tm2.get_task(interrupted_id)
        assert r_int is not None
        assert r_int.status == TaskStatus.FAILED
        assert r_int.finished_at is not None
        assert any(
            l.level == "error" and "进程重启，任务中断（未续跑）" in l.message
            for l in r_int.logs
        )

    # clear_history 同步清空持久化文件
    tm2.clear_history()
    assert tm2.list_tasks() == []
    after_clear = json.loads(tasks_file.read_text(encoding="utf-8"))
    assert after_clear == []


def test_d02_persistence_error_does_not_break_task_creation(tmp_path, monkeypatch):
    """持久化落盘异常时仅记 warning 日志，不向主流程抛异常。"""
    # 将 CONFIG_FILE.parent 指向一个已存在的普通文件，导致 mkdir/写盘必然报错
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", blocker / "config.json")

    tm = TaskManager()
    task = tm.create_task("lib1/A", "recursive", False, ["EMPTY"], 1, 30)
    assert tm.get_task(task.task_id) is task


# ─── D03｜配置凭据脱敏 ─────────────────────────────────────────

def test_d03_mask_proxy_url_variants():
    """mask_proxy_url 对各类代理 URL 形态正确打码。"""
    assert mask_proxy_url("socks5h://user:pass@warp:1080") == "socks5h://***:***@warp:1080"
    assert mask_proxy_url("http://user@proxy:8080") == "http://***@proxy:8080"
    assert mask_proxy_url("socks5h://warp:1080") == "socks5h://warp:1080"
    assert mask_proxy_url("") == ""
    assert mask_proxy_url("   ") == ""
    assert mask_proxy_url("http://user:p@ss@proxy:8080") == "http://***:***@proxy:8080"
    assert mask_proxy_url("socks5h://***:***@warp:1080") == "socks5h://***:***@warp:1080"


def test_d03_api_config_masks_credentials_and_preserves_on_masked_put(tmp_path, monkeypatch):
    """GET/PUT /api/config 仅在边界脱敏；回传脱敏串不覆盖真实值；提交新值正常更新；422 不泄漏密码。"""
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_FILE", cfg_file)
    config._config_cache = AppConfig()
    client = TestClient(app)

    secret_proxy_1 = "socks5h://alice:s3cr3tPass!@warp:1080"
    masked_proxy_1 = "socks5h://***:***@warp:1080"

    # 1. PUT 带凭据的 cdn_proxy
    r_put1 = client.put("/api/config", json={"cdn_proxy": secret_proxy_1})
    assert r_put1.status_code == 200
    assert r_put1.json()["cdn_proxy"] == masked_proxy_1
    assert "s3cr3tPass!" not in r_put1.text
    assert "alice" not in r_put1.text

    # 内部缓存和落盘文件仍是真实值
    assert config.get_config().cdn_proxy == secret_proxy_1
    saved_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved_disk["cdn_proxy"] == secret_proxy_1

    # 2. GET /api/config 返回脱敏值，全文不含密码
    r_get = client.get("/api/config")
    assert r_get.status_code == 200
    assert r_get.json()["cdn_proxy"] == masked_proxy_1
    assert "s3cr3tPass!" not in r_get.text
    assert "alice" not in r_get.text

    # 3. 把 GET 到的脱敏值原样 PUT 回去（同时修改其他配置），真实值不变
    r_put_masked = client.put("/api/config", json={
        "cdn_proxy": r_get.json()["cdn_proxy"],
        "ffprobe_timeout": 90,
    })
    assert r_put_masked.status_code == 200
    assert r_put_masked.json()["cdn_proxy"] == masked_proxy_1
    assert r_put_masked.json()["ffprobe_timeout"] == 90
    assert config.get_config().cdn_proxy == secret_proxy_1
    assert json.loads(cfg_file.read_text(encoding="utf-8"))["cdn_proxy"] == secret_proxy_1

    # 4. 提交任意含 *** 脱敏标记的值也视为未修改，保留真实值
    r_put_stars = client.put("/api/config", json={"cdn_proxy": "http://***:***@other:9999"})
    assert r_put_stars.status_code == 200
    assert config.get_config().cdn_proxy == secret_proxy_1

    # 5. 提交完整新值 → 真实值更新，GET 仍返回脱敏值
    secret_proxy_2 = "http://bob:newP@ssword@proxy2:8080"
    r_put2 = client.put("/api/config", json={"cdn_proxy": secret_proxy_2})
    assert r_put2.status_code == 200
    assert r_put2.json()["cdn_proxy"] == "http://***:***@proxy2:8080"
    assert "newP@ssword" not in r_put2.text
    assert config.get_config().cdn_proxy == secret_proxy_2
    assert json.loads(cfg_file.read_text(encoding="utf-8"))["cdn_proxy"] == secret_proxy_2

    r_get2 = client.get("/api/config")
    assert r_get2.status_code == 200
    assert r_get2.json()["cdn_proxy"] == "http://***:***@proxy2:8080"
    assert "newP@ssword" not in r_get2.text

    # 6. 提交非法带密码的值 → 422 且响应不含明文密码
    r_bad = client.put("/api/config", json={"cdn_proxy": "ftp://baduser:leakedPass99@proxy:21"})
    assert r_bad.status_code == 422
    assert "leakedPass99" not in r_bad.text
    assert "baduser" not in r_bad.text


# ─── D04｜/api/issues 遍历错误明细 ─────────────────────────────

def test_d04_api_issues_collects_traversal_errors(tmp_path, monkeypatch):
    """/api/issues 遇到子目录遍历异常时收集 traversal_errors，且 issues 照常返回。"""
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    strm_root = tmp_path / "strm"
    good_dir = strm_root / "Good"
    bad_dir = strm_root / "Broken"
    good_dir.mkdir(parents=True)
    bad_dir.mkdir(parents=True)
    (good_dir / "A.strm").write_text("http://x", encoding="utf-8")
    (good_dir / "A.nfo").write_text("<movie></movie>", encoding="utf-8")

    config._config_cache = AppConfig(
        libraries=[Library(id="lib1", name="L1", strm_path=str(strm_root), media_path=str(tmp_path / "media"))],
    )

    orig_iterdir = Path.iterdir

    def flaky_iterdir(self):
        if self == bad_dir:
            raise PermissionError("模拟目录无权限")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", flaky_iterdir)

    client = TestClient(app)
    resp = client.get("/api/issues", params={"path": "lib1"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["path"] == "lib1"
    assert len(data["issues"]) == 1
    assert data["issues"][0]["path"] == "lib1/Good/A.strm"
    assert len(data["traversal_errors"]) == 1
    assert data["traversal_errors"][0]["path"] == "lib1/Broken"
    assert "模拟目录无权限" in data["traversal_errors"][0]["error"]


def test_d04_api_issues_no_errors_returns_empty_traversal_errors(tmp_path, monkeypatch):
    """正常遍历无异常时 traversal_errors 为空数组。"""
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True)
    config._config_cache = AppConfig(
        libraries=[Library(id="lib1", name="L1", strm_path=str(strm_root), media_path=str(tmp_path / "media"))],
    )

    client = TestClient(app)
    resp = client.get("/api/issues", params={"path": "lib1"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["issues"] == []
    assert data["traversal_errors"] == []


# ─── D05｜mock 注入补 duration ─────────────────────────────────

def test_d05_inject_mock_mediainfo_reaches_healthy(tmp_path):
    """对 EMPTY NFO 执行 inject_mock_mediainfo_to_nfo 后应为 HEALTHY 且包含 duration=3600。"""
    nfo = tmp_path / "movie.nfo"
    nfo.write_text("<movie><title>Test</title></movie>", encoding="utf-8")
    assert analyze_nfo(nfo).status == NfoStatus.EMPTY

    res = inject_mock_mediainfo_to_nfo(nfo)
    assert res["success"] is True
    assert res["status_after"] == NfoStatus.HEALTHY

    detail = analyze_nfo(nfo)
    assert detail.status == NfoStatus.HEALTHY
    assert detail.missing_fields == []
    assert detail.stream_details is not None
    assert len(detail.stream_details.video_streams) == 1
    assert detail.stream_details.video_streams[0].duration == 3600
    assert detail.stream_details.video_streams[0].duration_seconds == 3600
