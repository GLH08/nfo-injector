"""mediainfo_runner 边界与异常处理回归测试：
- 头 50MB / moov-stitch 纯音频不误判成功
- _locate_moov 过滤 mdat 随机 'moov'、支持 64-bit largesize 与 size==0、跨 HEAD_BYTES 边界
- Range 返回 200（start>0 拒绝 / start==0 截断防 OOM）
- _content_length 忽略错误状态码并兜底 GET Range 0-0
- HTTP 403/404/Timeout/cancel 错误分类准确
- URL 凭据与敏感 query 脱敏
"""
import json
import re
import struct
import threading

import requests

import backend.mediainfo_runner as mr


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + btype + payload


def _build_mp4(mdat_body: bytes = b"\xAA" * 400, large_moov: bool = False, zero_moov: bool = False) -> bytes:
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2avc1mp4")
    mdat = _box(b"mdat", mdat_body)
    mvhd = _box(b"mvhd", b"\x00" * 100)
    trak = _box(b"trak", _box(b"tkhd", b"\x00" * 80))
    moov_payload = mvhd + trak
    if large_moov:
        moov = struct.pack(">I", 1) + b"moov" + struct.pack(">Q", 16 + len(moov_payload)) + moov_payload
    elif zero_moov:
        moov = struct.pack(">I", 0) + b"moov" + moov_payload
    else:
        moov = _box(b"moov", moov_payload)
    return ftyp + mdat + moov


class _FakeResp:
    def __init__(self, data, status_code=206, headers=None):
        self._data = data
        self.status_code = status_code
        self.closed = False
        self.headers = headers if headers is not None else {
            "Content-Length": str(len(data)) if data is not None else "0",
            "Content-Type": "application/octet-stream",
        }

    def iter_content(self, chunk_size=1024):
        if self._data is None:
            return
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i:i + chunk_size]

    def close(self):
        self.closed = True


def _make_mock(full_file: bytes):
    def _parse_range(h):
        m = re.search(r"bytes=(\d+)-(\d+)", (h or {}).get("Range", "") or "")
        return (int(m.group(1)), int(m.group(2))) if m else (None, None)

    def fake_get(url, headers=None, timeout=None, stream=False, allow_redirects=True, proxies=None):
        a, b = _parse_range(headers)
        if a is None:
            return _FakeResp(full_file, status_code=200)
        chunk = full_file[a:b + 1]
        return _FakeResp(chunk, status_code=206, headers={
            "Content-Length": str(len(chunk)),
            "Content-Range": f"bytes {a}-{a + len(chunk) - 1}/{len(full_file)}",
        })

    def fake_head(url, timeout=None, allow_redirects=True, proxies=None):
        return _FakeResp(b"", status_code=200, headers={"Content-Length": str(len(full_file))})

    return fake_get, fake_head


_AUDIO_ONLY = {"media": {"track": [
    {"@type": "General", "Duration": "100.0"},
    {"@type": "Audio", "Format": "AAC", "Channels": "2"},
]}}
_VIDEO_OK = {"media": {"track": [
    {"@type": "General", "Duration": "100.0"},
    {"@type": "Video", "Format": "AVC", "Width": "1920", "Height": "1080", "FrameRate": "24"},
]}}


def test_head_audio_only_falls_through_to_tail(monkeypatch):
    """头 50MB 只解析出 Audio track 时不得判成功，应继续走尾 50MB 拿到 Video track。"""
    full = _build_mp4()
    monkeypatch.setattr(mr, "HEAD_BYTES", len(full) - full.index(b"moov") + 4)
    fake_get, fake_head = _make_mock(full)
    monkeypatch.setattr(mr.requests, "get", fake_get)
    monkeypatch.setattr(mr.requests, "head", fake_head)

    calls = {"n": 0}
    def fake_run(path):
        calls["n"] += 1
        return json.loads(json.dumps(_AUDIO_ONLY if calls["n"] == 1 else _VIDEO_OK))

    monkeypatch.setattr(mr, "_run_mediainfo", fake_run)
    logs = []
    res = mr.probe("http://x/test.mp4", timeout=10, stop_event=None, log=logs.append)
    assert res.success is True
    assert any(s["codec_type"] == "video" for s in res.data["streams"])
    assert any("头50MB有track但无视频流" in l for l in logs)


def test_stitch_audio_only_returns_failure(monkeypatch):
    """moov-stitch 也只解析出纯 Audio track 时必须判失败，让上层回退 ffprobe。"""
    full = _build_mp4()
    monkeypatch.setattr(mr, "HEAD_BYTES", len(full) - full.index(b"moov") + 4)
    fake_get, fake_head = _make_mock(full)
    monkeypatch.setattr(mr.requests, "get", fake_get)
    monkeypatch.setattr(mr.requests, "head", fake_head)
    monkeypatch.setattr(mr, "_run_mediainfo", lambda path: json.loads(json.dumps(_AUDIO_ONLY)))

    logs = []
    res = mr.probe("http://x/test.mp4", timeout=10, stop_event=None, log=logs.append)
    assert res.success is False
    assert any("moov-stitch" in l for l in logs)


def test_locate_moov_ignores_fake_moov_in_mdat():
    """mdat 载荷中出现随机 'moov' 字节时，应跳过假匹配并定位到真正 moov box。"""
    # 假 moov：声明极大 size 或紧跟非法非 ASCII 子 box
    fake_mdat = (
        b"\xAA" * 50
        + struct.pack(">I", 0x12345678) + b"moov" + b"\x00\x00\x00\x10\xff\xfe\x01\x02"
        + b"\xBB" * 50
        + struct.pack(">I", 64) + b"moov" + struct.pack(">I", 12) + b"\x00\x01\x02\x03"
        + b"\xCC" * 50
    )
    full = _build_mp4(mdat_body=fake_mdat)
    real_moov_off = full.rfind(b"moov") - 4
    located = mr._locate_moov(full, 0, file_size=len(full))
    assert located is not None
    assert located[0] == real_moov_off
    assert located[0] + located[1] == len(full)


def test_locate_moov_64bit_largesize_and_zero_size():
    """支持 ISO BMFF 64-bit largesize (size==1) 与延伸至文件尾 (size==0)。"""
    full_large = _build_mp4(large_moov=True)
    real_off_l = full_large.rfind(b"moov") - 4
    loc_l = mr._locate_moov(full_large, 0, file_size=len(full_large))
    assert loc_l == (real_off_l, len(full_large) - real_off_l)

    full_zero = _build_mp4(zero_moov=True)
    real_off_z = full_zero.rfind(b"moov") - 4
    loc_z = mr._locate_moov(full_zero, 0, file_size=len(full_zero))
    assert loc_z == (real_off_z, len(full_zero) - real_off_z)


def test_moov_straddling_head_bytes_boundary(monkeypatch):
    """'moov' 恰好在 cl - HEAD_BYTES 处（前 4 字节 size 在边界之前）仍能成功定位并 stitch。"""
    full = _build_mp4()
    moov_type_idx = full.rfind(b"moov")
    # 令 cl - HEAD_BYTES == moov_type_idx（按旧实现 tail_start 恰好把前 4 字节 size 劈掉）
    monkeypatch.setattr(mr, "HEAD_BYTES", len(full) - moov_type_idx)
    fake_get, fake_head = _make_mock(full)
    monkeypatch.setattr(mr.requests, "get", fake_get)
    monkeypatch.setattr(mr.requests, "head", fake_head)

    def fake_run(path):
        data = open(path, "rb").read()
        if len(data) >= 8 and data[4:8] == b"ftyp":
            ftyp_size = struct.unpack(">I", data[:4])[0]
            if data[ftyp_size + 4:ftyp_size + 8] == b"moov":
                return json.loads(json.dumps(_VIDEO_OK))
        return None

    monkeypatch.setattr(mr, "_run_mediainfo", fake_run)
    logs = []
    res = mr.probe("http://x/test.mp4", timeout=10, stop_event=None, log=logs.append)
    assert res.success is True, f"跨边界 moov 应成功: {logs}"


def test_range_200_rejected_for_nonzero_start_and_capped_for_zero(monkeypatch, tmp_path):
    """服务器忽略 Range 返回 200 时：start>0 必须拒绝；start==0 必须按 max_bytes 截断防 OOM。"""
    huge_body = b"X" * 10000
    last_resp = {}

    def fake_get(url, headers=None, timeout=None, stream=False, allow_redirects=True, proxies=None):
        r = _FakeResp(huge_body, status_code=200)
        last_resp["r"] = r
        return r

    monkeypatch.setattr(mr.requests, "get", fake_get)

    # start > 0 返回 200 → 拒绝并关闭响应
    assert mr._get_range("http://x/a.mp4", 100, 199, timeout=5) is None
    assert last_resp["r"].closed is True
    assert mr._download_range("http://x/a.mp4", 100, 199, timeout=5, dest=tmp_path / "d1.mp4") is False
    assert last_resp["r"].closed is True

    # start == 0 返回 200 → 最多读 end-start+1 = 128 字节并关闭响应
    got = mr._get_range("http://x/a.mp4", 0, 127, timeout=5)
    assert got is not None and len(got) == 128
    assert last_resp["r"].closed is True

    dest = tmp_path / "d2.mp4"
    assert mr._download_range("http://x/a.mp4", 0, 255, timeout=5, dest=dest) is True
    assert dest.stat().st_size == 256
    assert last_resp["r"].closed is True


def test_content_length_ignores_error_head_and_falls_back_to_range(monkeypatch):
    """HEAD 返回 405 带错误页 Content-Length 时不误用，兜底 GET Range 0-0 取总长。"""
    def fake_head(url, timeout=None, allow_redirects=True, proxies=None):
        return _FakeResp(b"", status_code=405, headers={"Content-Length": "548"})

    def fake_get(url, headers=None, timeout=None, stream=False, allow_redirects=True, proxies=None):
        assert headers.get("Range") == "bytes=0-0"
        return _FakeResp(b"x", status_code=206, headers={
            "Content-Length": "1",
            "Content-Range": "bytes 0-0/9876543210",
        })

    monkeypatch.setattr(mr.requests, "head", fake_head)
    monkeypatch.setattr(mr.requests, "get", fake_get)

    assert mr._content_length("http://x/a.mp4") == 9876543210


def test_probe_error_classification_and_cancel(monkeypatch):
    """403→forbidden、404→not_found、Timeout→timeout、下载中取消→cancelled。"""
    # 403
    monkeypatch.setattr(mr.requests, "get", lambda *a, **kw: _FakeResp(b"", status_code=403))
    r403 = mr.probe("http://x/a.mp4", timeout=5, stop_event=None, log=lambda _: None)
    assert r403.success is False and r403.error_type == "forbidden"

    # 404
    monkeypatch.setattr(mr.requests, "get", lambda *a, **kw: _FakeResp(b"", status_code=404))
    r404 = mr.probe("http://x/a.mp4", timeout=5, stop_event=None, log=lambda _: None)
    assert r404.success is False and r404.error_type == "not_found"

    # Timeout
    def raise_timeout(*a, **kw):
        raise requests.Timeout("read timed out")
    monkeypatch.setattr(mr.requests, "get", raise_timeout)
    rt = mr.probe("http://x/a.mp4", timeout=5, stop_event=None, log=lambda _: None)
    assert rt.success is False and rt.error_type == "timeout"

    # 下载过程中触发 stop_event 立即中断
    stop = threading.Event()
    class _SlowResp(_FakeResp):
        def iter_content(self, chunk_size=1024):
            yield b"abc"
            stop.set()
            yield b"def"
    monkeypatch.setattr(mr.requests, "get", lambda *a, **kw: _SlowResp(b"abcdef", status_code=206))
    rc = mr.probe("http://x/a.mp4", timeout=5, stop_event=stop, log=lambda _: None)
    assert rc.success is False and rc.error_type == "cancelled"


def test_sanitize_url_and_error_masks_secrets():
    """URL 认证凭据、敏感 query 与异常文本中的代理凭据均应脱敏。"""
    raw = "https://alice:s3cr3t@openlist.example/d/115/a.mp4?sign=abcd1234&token=xyz&foo=bar"
    safe = mr._sanitize_url(raw)
    assert "alice" not in safe and "s3cr3t" not in safe
    assert "abcd1234" not in safe and "xyz" not in safe
    assert "foo=bar" in safe

    err = "SOCKSHTTPConnectionPool: failed via socks5h://user:my_pass@warp:1080"
    safe_err = mr._sanitize_error(err)
    assert "user" not in safe_err and "my_pass" not in safe_err
    assert "socks5h://***@warp:1080" in safe_err
