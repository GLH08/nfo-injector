from fastapi.testclient import TestClient
import backend.config as config
from backend.config import AppConfig, Library
from backend.main import app
from backend import file_browser as fb


def _setup(tmp_path):
    root = tmp_path / "Emby"
    (root / "Movie" / "A").mkdir(parents=True)
    (root / "Movie" / "A" / "A.strm").write_text("http://x", encoding="utf-8")
    (root / "Movie" / "A" / "A.nfo").write_text("<movie></movie>", encoding="utf-8")
    config._config_cache = AppConfig(libraries=[
        Library(id="lib1", name="主库", strm_path=str(root), media_path=str(tmp_path / "media")),
    ])
    return root


def test_browse_root_lists_libraries(tmp_path):
    _setup(tmp_path)
    client = TestClient(app)
    r = client.get("/api/browse?path=")
    assert r.status_code == 200
    entries = r.json()["entries"]
    assert len(entries) == 1
    assert entries[0]["entry_type"] == "library"
    assert entries[0]["relative_path"] == "lib1"
    assert entries[0]["name"] == "主库"


def test_browse_within_library(tmp_path):
    _setup(tmp_path)
    client = TestClient(app)
    r = client.get("/api/browse?path=lib1/Movie/A")
    names = [e["name"] for e in r.json()["entries"]]
    assert "A.strm" in names


def test_scan_root_sums(tmp_path):
    _setup(tmp_path)
    fb.clear_scan_cache()
    client = TestClient(app)
    r = client.get("/api/scan?path=")
    assert r.status_code == 200
    counts = r.json()
    assert counts["total"] == 1
    assert counts["empty"] == 1


def test_browse_unknown_lib_404(tmp_path):
    _setup(tmp_path)
    client = TestClient(app)
    r = client.get("/api/browse?path=nope/x")
    assert r.status_code == 404


def test_browse_strm_shows_indexed_flag(tmp_path, monkeypatch):
    """browse 的 STRM 条目带 indexed 字段：在 media_index 里的为 true，否则 false。"""
    import backend.media_index as mi_mod
    from backend.media_index import media_index
    f = tmp_path / "media_index.json"
    monkeypatch.setattr(mi_mod, "_INDEX_FILE", f)
    strm_root = _setup_with_media(tmp_path)  # A.strm + A.mp4
    media_index._data = None
    media_index.load()
    # 只索引 A（另一个 B.strm 无媒体 → 不在索引里）
    media_index.refresh_index("lib1", strm_root, ["trailers"], [".mp4", ".mkv"],
                             subdir_relative="Movie/A")

    client = TestClient(app)
    r = client.get("/api/browse?path=lib1/Movie/A")
    strm = [e for e in r.json()["entries"] if e["entry_type"] == "strm"][0]
    assert strm["indexed"] is True



def test_scan_uses_cache_on_second_call(tmp_path, monkeypatch):
    root = _setup(tmp_path)
    fb.clear_scan_cache()
    client = TestClient(app)
    calls = {"n": 0}
    orig = fb.scan_and_cache
    def spy(*a, **kw):
        calls["n"] += 1
        return orig(*a, **kw)
    monkeypatch.setattr(fb, "scan_and_cache", spy)
    client.get("/api/scan?path=lib1")
    client.get("/api/scan?path=lib1/Movie")  # 应命中缓存
    assert calls["n"] == 1  # 只全库扫一次


def test_scan_cache_clear_endpoint(tmp_path):
    _setup(tmp_path)
    fb.clear_scan_cache()
    client = TestClient(app)
    client.get("/api/scan?path=lib1")
    assert len(fb._FILE_CACHE) > 0
    r = client.delete("/api/scan-cache")
    assert r.status_code == 200
    assert len(fb._FILE_CACHE) == 0
    assert len(fb._SCANNED_SUBTREES) == 0


def test_scan_subfolder_after_global_scan_hits_cache(tmp_path):
    _setup(tmp_path)
    fb.clear_scan_cache()
    client = TestClient(app)
    client.get("/api/scan?path=")  # 全库扫
    # 任意子文件夹走缓存
    r = client.get("/api/scan?path=lib1/Movie")
    assert r.status_code == 200
    assert r.json()["total"] == 1


def test_scan_force_bypasses_cache(tmp_path):
    """force=true 必须绕过缓存重扫，反映磁盘当前状态而非过期缓存。"""
    root = _setup(tmp_path)
    fb.clear_scan_cache()
    client = TestClient(app)
    # 首次扫描落缓存：empty=1
    r1 = client.get("/api/scan?path=lib1")
    assert r1.json()["empty"] == 1
    # 修改磁盘：删除 NFO → 状态由 EMPTY 变 MISSING
    (root / "Movie" / "A" / "A.nfo").unlink()
    # 不带 force：命中过期缓存，仍返回 empty=1
    r2 = client.get("/api/scan?path=lib1")
    assert r2.json()["empty"] == 1
    # 带 force=true：绕过缓存重扫，反映磁盘新状态 missing=1
    r3 = client.get("/api/scan?path=lib1&force=true")
    counts = r3.json()
    assert counts["missing"] == 1
    assert counts["empty"] == 0


def test_scan_returns_indexed_counts(tmp_path, monkeypatch):
    """/api/scan 响应含 indexed/unindexed 覆盖度统计。"""
    import backend.media_index as mi
    _setup(tmp_path)  # 1 个 STRM (A.strm)
    fb.clear_scan_cache()
    # mock media_index.get：A.strm 已索引
    monkeypatch.setattr(mi.media_index, "get", lambda lib_id, rel: "A.mp4" if rel.endswith("A.strm") else None)

    client = TestClient(app)
    r = client.get("/api/scan?path=lib1")
    counts = r.json()
    assert counts["total"] == 1
    assert counts["indexed"] == 1
    assert counts["unindexed"] == 0


def _setup_with_media(tmp_path):
    """STRM 与媒体同目录（media_path 指向 STRM 根的父，使同目录匹配）。"""
    root = tmp_path / "Emby"
    (root / "Movie" / "A").mkdir(parents=True)
    (root / "Movie" / "A" / "A.strm").write_text("http://x", encoding="utf-8")
    (root / "Movie" / "A" / "A.mp4").write_text("x", encoding="utf-8")  # 媒体
    config._config_cache = AppConfig(libraries=[
        Library(id="lib1", name="主库", strm_path=str(root), media_path=str(root)),
    ])
    return root


def test_ffprobe_endpoint_prefers_mediainfo(tmp_path, monkeypatch):
    """/api/ffprobe（仅探测）与注入引擎一致：库配 media_url_root → 优先走 mediainfo。"""
    import backend.media_index as mi_mod
    from backend.media_index import media_index
    from backend import mediainfo_runner
    from backend.ffprobe_runner import ProbeResult
    monkeypatch.setattr(mi_mod, "_INDEX_FILE", tmp_path / "media_index.json")
    root = _setup_with_media(tmp_path)  # A.strm + A.mp4，media_path=root（同目录匹配）
    config._config_cache.libraries[0].media_url_root = "https://openlist.novaw.de/d/115/Media"
    media_index._data = None
    media_index.load()
    media_index.refresh_index("lib1", root, ["trailers"], [".mp4", ".mkv"])

    called = {"mi": 0}
    def fake_probe(url, timeout, stop_event, log):
        called["mi"] += 1
        return ProbeResult(success=True, data={"streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
             "r_frame_rate": "30.000", "duration": "100"}], "format": {"duration": "100"}},
            tried_path=url, tried_extension=None, error=None, error_type=None, raw_stderr=None)
    monkeypatch.setattr(mediainfo_runner, "probe", fake_probe)

    client = TestClient(app)
    r = client.get("/api/ffprobe?path=lib1/Movie/A/A.strm")
    assert r.status_code == 200
    assert called["mi"] == 1, "仅探测应优先走 mediainfo（与注入一致），而非直接 ffprobe"
    assert r.json()["success"] is True


def test_media_index_refresh_runs_as_background_job(tmp_path, monkeypatch):
    """刷新端点立即返回 job_id，后台完成可查状态。"""
    import backend.media_index as mi_mod
    from backend.media_index import media_index
    f = tmp_path / "media_index.json"
    monkeypatch.setattr(mi_mod, "_INDEX_FILE", f)
    _setup_with_media(tmp_path)
    media_index._data = None
    media_index.load()

    with TestClient(app) as client:
        r = client.post("/api/media-index/refresh?path=lib1/Movie")
        assert r.status_code == 200
        job_id = r.json()["job_id"]
        assert job_id
        s = None
        for _ in range(100):
            s = client.get(f"/api/media-index/refresh/status?job_id={job_id}").json()
            if s["status"] in ("completed", "failed"):
                break
        assert s["status"] == "completed", s
        assert s["result"]["scanned"] == 1
        assert s["result"]["indexed"] == 1
