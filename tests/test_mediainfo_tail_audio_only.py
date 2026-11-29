"""尾 50MB 假成功回归测试：尾段裸数据只认出 Audio track（无 Video）时，
不得判成功，必须继续走 moov-stitch 兜底。

缺陷背景：原判定 _has_tracks 只看 Video/Audio 任一存在，尾解析出纯音频
结果即短路返回 success，但数据无视频流、注入层必然拒绝，且 stitch
永不执行。修复后尾段无视频流应落到 moov-stitch 并成功。
（自含 mock，不依赖其他测试文件的内部实现。）
"""
import json
import re
import struct

import backend.mediainfo_runner as mr


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + btype + payload


def _build_nonfaststart_mp4() -> bytes:
    """ftyp + mdat(填充) + moov(含 mvhd/trak) 的最小 non-faststart mp4。"""
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2avc1mp4")
    mdat = _box(b"mdat", b"\xAA" * 400)
    mvhd = _box(b"mvhd", b"\x00" * 100)
    tkhd = _box(b"tkhd", b"\x00" * 80)
    mdhd = _box(b"mdhd", b"\x00" * 24)
    hdlr_v = _box(b"hdlr", b"\x00" * 24 + b"vide")
    dinf = _box(b"dinf", b"\x00" * 20)
    stbl_v = _box(b"stbl", dinf + _box(b"stbl", b"\x00" * 40))
    minf_v = _box(b"minf", stbl_v + _box(b"vmhd", b"\x00" * 12))
    mdia_v = _box(b"mdia", mdhd + hdlr_v + minf_v)
    trak_v = _box(b"trak", tkhd + mdia_v)
    moov = _box(b"moov", mvhd + trak_v)
    return ftyp + mdat + moov


class _FakeResp:
    def __init__(self, data):
        self._data = data
        self.headers = {"Content-Length": str(len(data)),
                        "Content-Type": "application/octet-stream"}
        if data is not None:
            self.headers["Content-Range"] = f"bytes 0-{len(data)-1}/{len(data)}"
        self.status_code = 206 if data is not None else 404

    def iter_content(self, chunk_size=1024):
        if self._data is None:
            return
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i:i + chunk_size]

    def close(self):
        pass


def _make_requests_mock(full_file: bytes):
    def _parse_range(h):
        m = re.search(r"bytes=(\d+)-(\d+)", h.get("Range", "") or "")
        if not m:
            return None, None
        return int(m.group(1)), int(m.group(2))

    def fake_get(url, headers=None, timeout=None, stream=False, allow_redirects=True, proxies=None):
        headers = headers or {}
        a, b = _parse_range(headers)
        if a is None:
            return _FakeResp(full_file)
        return _FakeResp(full_file[a:b + 1])

    def fake_head(url, timeout=None, allow_redirects=True, proxies=None):
        r = _FakeResp(b"")
        r.headers = {"Content-Length": str(len(full_file)),
                     "Content-Type": "application/octet-stream"}
        r.status_code = 200
        return r

    return fake_get, fake_head


_AUDIO_ONLY = {
    "media": {"track": [
        {"@type": "General", "Duration": "100.0"},
        {"@type": "Audio", "Format": "AAC", "Channels": "2", "SamplingRate": "48000"},
    ]}
}

_VIDEO_OK = {
    "media": {"track": [
        {"@type": "General", "Duration": "100.0"},
        {"@type": "Video", "Format": "AVC", "Width": "1920",
         "Height": "1080", "FrameRate": "29.970"},
        {"@type": "Audio", "Format": "AAC", "Channels": "2", "SamplingRate": "48000"},
    ]}
}


def _setup(monkeypatch):
    full = _build_nonfaststart_mp4()
    monkeypatch.setattr(mr, "HEAD_BYTES", len(full) - full.index(b"moov") + 4)
    assert b"moov" not in full[:mr.HEAD_BYTES]
    fake_get, fake_head = _make_requests_mock(full)
    monkeypatch.setattr(mr.requests, "get", fake_get)
    monkeypatch.setattr(mr.requests, "head", fake_head)
    return full


def _is_stitched(path) -> bool:
    data = open(path, "rb").read()
    if len(data) < 8 or data[4:8] != b"ftyp":
        return False
    ftyp_size = struct.unpack(">I", data[:4])[0]
    return data[ftyp_size + 4:ftyp_size + 8] == b"moov"


def test_tail_audio_only_falls_through_to_stitch(monkeypatch):
    """头无 track、尾只有音频轨 → 不许在尾段判成功，必须走 stitch 拿到视频流。"""
    _setup(monkeypatch)
    calls = {"n": 0}

    def fake_run(path):
        calls["n"] += 1
        if _is_stitched(path):
            return json.loads(json.dumps(_VIDEO_OK))
        if calls["n"] == 1:
            return None  # 头 50MB：无 moov，无 track
        return json.loads(json.dumps(_AUDIO_ONLY))  # 尾 50MB：只有音频轨

    monkeypatch.setattr(mr, "_run_mediainfo", fake_run)

    logs = []
    result = mr.probe("http://x/test.mp4", timeout=30, stop_event=None, log=logs.append)

    assert result.success is True, f"stitch 后应成功，logs={logs}"
    videos = [s for s in result.data["streams"] if s["codec_type"] == "video"]
    assert videos, f"结果必须含视频流，data={result.data}"
    assert any("无视频流" in s for s in logs), f"应记录尾段假成功日志，logs={logs}"
    assert not any("解析成功(尾50MB)" in s for s in logs), f"不应在尾段判成功，logs={logs}"


def test_tail_with_video_still_succeeds_at_tail(monkeypatch):
    """尾段本身就有完整视频轨时，仍应在尾段直接成功（修复不误伤正常路径）。"""
    _setup(monkeypatch)
    calls = {"n": 0}

    def fake_run(path):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return json.loads(json.dumps(_VIDEO_OK))

    monkeypatch.setattr(mr, "_run_mediainfo", fake_run)

    logs = []
    result = mr.probe("http://x/test.mp4", timeout=30, stop_event=None, log=logs.append)

    assert result.success is True, f"尾段有视频流应成功，logs={logs}"
    assert any("解析成功(尾50MB)" in s for s in logs), f"应在尾段判成功，logs={logs}"
