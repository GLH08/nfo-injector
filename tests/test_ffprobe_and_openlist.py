"""ffprobe_runner 与 openlist_resolver 正确性回归测试。"""
import backend.ffprobe_runner as fr
from backend.openlist_resolver import resolve


def test_ffprobe_uses_v_error_and_detects_403(tmp_path, monkeypatch):
    """ffprobe 应使用 -v error，从而能捕获 stderr 里的 403 Forbidden 并正确分类。"""
    f = tmp_path / "A.mp4"
    f.write_bytes(b"x")
    captured_cmd = {}

    class _FakeProc:
        def __init__(self, cmd, **kw):
            captured_cmd["cmd"] = cmd
            self.returncode = 1
            self.stdout = None
            self.stderr = None
        def communicate(self, timeout=None):
            return "", "HTTP error 403 Forbidden"
        def poll(self):
            return 1

    monkeypatch.setattr(fr.subprocess, "Popen", _FakeProc)
    res = fr._run_ffprobe_one(f, timeout=5, stop_event=None, log=lambda _: None)
    assert "-v" in captured_cmd["cmd"]
    idx = captured_cmd["cmd"].index("-v")
    assert captured_cmd["cmd"][idx + 1] == "error"
    assert res.success is False
    assert res.error_type == "forbidden"
    assert "403" in res.error


def test_ffprobe_filename_with_dots_and_uppercase_ext(tmp_path, monkeypatch):
    """文件名含多点号（如 Movie.2024.1080p.WEB-DL.mp4）与大写扩展名配置应正确命中。"""
    media = tmp_path / "Movie.2024.1080p.WEB-DL.mp4"
    media.write_bytes(b"x")
    base = tmp_path / "Movie.2024.1080p.WEB-DL"

    probed = {}
    def fake_one(target_path, timeout, stop_event, log):
        probed["path"] = target_path
        return fr.ProbeResult(success=True, data={"streams": [{"codec_type": "video"}]},
                              tried_path=str(target_path), tried_extension=target_path.suffix,
                              error=None, error_type=None, raw_stderr=None)

    monkeypatch.setattr(fr, "_run_ffprobe_one", fake_one)
    res = fr.run_ffprobe_sync(base, [".mp4", ".mkv"], timeout=5)
    assert res.success is True
    assert probed["path"] == media

    # 仅扩展名大小写差异时也能通过目录匹配命中
    probed.clear()
    other = tmp_path / "OnlyOne.mkv"
    other.write_bytes(b"x")
    (tmp_path / "sub").mkdir()
    sub_media = tmp_path / "sub" / "OnlyOne.mkv"
    sub_media.write_bytes(b"x")
    res2 = fr.run_ffprobe_sync(tmp_path / "sub" / "DiffName", [".MKV"], timeout=5)
    assert res2.success is True
    assert probed["path"] == sub_media


def test_ffprobe_io_error_retries_instead_of_not_found(tmp_path, monkeypatch):
    """FUSE 挂载 I/O 异常不得误报为 not_found，应归类 error 并在 probe_with_retry 中重试。"""
    base = tmp_path / "A"
    orig_exists = type(base).exists

    def flaky_exists(self):
        if self.parent == tmp_path and self.name.startswith("A."):
            raise OSError(107, "Transport endpoint is not connected")
        return orig_exists(self)

    monkeypatch.setattr(type(base), "exists", flaky_exists)
    monkeypatch.setattr(type(base), "iterdir", lambda self: (_ for _ in ()).throw(OSError(107, "Transport endpoint is not connected")))

    calls = {"n": 0}
    orig_sync = fr.run_ffprobe_sync
    def spy_sync(*a, **kw):
        calls["n"] += 1
        return orig_sync(*a, **kw)
    monkeypatch.setattr(fr, "run_ffprobe_sync", spy_sync)

    res = fr.probe_with_retry(
        base_path=base,
        extensions=[".mp4"],
        timeout=5,
        max_retries=2,
        retry_delay=0.01,
        forbidden_retry_delay=0.01,
    )
    assert res.success is False
    assert res.error_type == "error"
    assert calls["n"] == 2, "I/O 异常不应被误判为 not_found 而跳过重试"


def test_openlist_resolver_special_chars_and_invalid_root():
    """文件名含 ? & = % # 空格时应正确编码，避免破坏 URL 路径。"""
    url = resolve(
        "https://openlist.novaw.de/d/115/Media",
        "Dir/100% Real?/What & Why #1=2.strm",
        "What & Why #1=2?.mp4",
    )
    assert url == (
        "https://openlist.novaw.de/d/115/Media/"
        "Dir/100%25%20Real%3F/What%20%26%20Why%20%231%3D2%3F.mp4"
    )
    assert resolve("not-a-url", "a/b.strm", "b.mp4") == ""
