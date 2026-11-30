# -*- coding: utf-8 -*-
"""码率计算法（fix(bitrate)）单元测试：总码率=文件大小×8÷时长，视频=总−音轨和。"""
from backend.mediainfo_runner import _apply_computed_bitrates, _computed_total_bitrate


def _log_sink():
    msgs = []
    return msgs, msgs.append


def _data(video_br=None, audio_brs=(), fmt_br=None, duration="1000"):
    streams = []
    v = {"codec_type": "video", "codec_name": "hevc"}
    if video_br is not None:
        v["bit_rate"] = video_br
    streams.append(v)
    for br in audio_brs:
        a = {"codec_type": "audio", "codec_name": "aac"}
        if br is not None:
            a["bit_rate"] = br
        streams.append(a)
    fmt = {}
    if duration is not None:
        fmt["duration"] = duration
    if fmt_br is not None:
        fmt["bit_rate"] = fmt_br
    return {"streams": streams, "format": fmt}


def _video(data):
    return [s for s in data["streams"] if s["codec_type"] == "video"][0]


# 文件大小 7,500,000,000 B、时长 1000s → 总码率 60,000,000
SIZE = 7_500_000_000


def test_total_bitrate_formula():
    assert _computed_total_bitrate(SIZE, "1000") == 60_000_000
    assert _computed_total_bitrate(SIZE, "7262.030") == int(round(SIZE * 8 / 7262.030))
    assert _computed_total_bitrate(None, "1000") is None
    assert _computed_total_bitrate(0, "1000") is None
    assert _computed_total_bitrate(SIZE, None) is None
    assert _computed_total_bitrate(SIZE, "") is None
    assert _computed_total_bitrate(SIZE, "0") is None
    assert _computed_total_bitrate(SIZE, "abc") is None


def test_head_estimate_replaced_by_computed():
    # 头段样本估算 54,488（偏低两个数量级）应被计算值取代
    msgs, log = _log_sink()
    d = _data(video_br="54488", audio_brs=("192000",), fmt_br="246488")
    out = _apply_computed_bitrates(d, SIZE, "head", log)
    assert out["format"]["bit_rate"] == "60000000"
    assert _video(out)["bit_rate"] == str(60_000_000 - 192_000)
    assert any("码率修正" in m for m in msgs)


def test_audio_sum_multiple_tracks():
    msgs, log = _log_sink()
    d = _data(video_br="50000", audio_brs=("640000", "256000", None))
    out = _apply_computed_bitrates(d, SIZE, "head", log)
    # 缺失码率的音轨按 0 计
    assert _video(out)["bit_rate"] == str(60_000_000 - 640_000 - 256_000)


def test_missing_file_size_fallback():
    msgs, log = _log_sink()
    d = _data(video_br="54488", audio_brs=("192000",), fmt_br="246488")
    out = _apply_computed_bitrates(d, None, "head", log)
    assert _video(out)["bit_rate"] == "54488"
    assert out["format"]["bit_rate"] == "246488"


def test_missing_duration_fallback():
    msgs, log = _log_sink()
    d = _data(video_br="54488", audio_brs=("192000",), fmt_br="246488", duration=None)
    out = _apply_computed_bitrates(d, SIZE, "head", log)
    assert _video(out)["bit_rate"] == "54488"
    assert out["format"]["bit_rate"] == "246488"


def test_nonpositive_calc_head_drops_estimate():
    # 总码率 < 音轨和 → 计算值非正：头段不写视频码率（丢弃样本估算）
    msgs, log = _log_sink()
    d = _data(video_br="54488", audio_brs=("192000",), duration="1000")
    out = _apply_computed_bitrates(d, 20_000_000, "head", log)  # 总 160,000
    assert "bit_rate" not in _video(out)
    assert out["format"]["bit_rate"] == "160000"


def test_nonpositive_calc_stitch_keeps_measured():
    # stitch 的 moov 实测值可信：计算值非正时保留原值
    msgs, log = _log_sink()
    d = _data(video_br="3853173", audio_brs=("192000",), duration="1000")
    out = _apply_computed_bitrates(d, 20_000_000, "stitch", log)
    assert _video(out)["bit_rate"] == "3853173"


def test_stitch_computed_takes_precedence():
    # stitch 实测值与计算值差异大时以计算值为准并打日志
    msgs, log = _log_sink()
    d = _data(video_br="3000000", audio_brs=("192000",))
    out = _apply_computed_bitrates(d, SIZE, "stitch", log)
    assert _video(out)["bit_rate"] == str(60_000_000 - 192_000)
    assert any("码率修正" in m for m in msgs)


def test_no_video_stream_only_format_set():
    msgs, log = _log_sink()
    d = {"streams": [{"codec_type": "audio", "codec_name": "aac", "bit_rate": "192000"}],
         "format": {"duration": "1000"}}
    out = _apply_computed_bitrates(d, SIZE, "head", log)
    assert out["format"]["bit_rate"] == "60000000"
