"""NFO 注入字段（bitrate / default / forced）、虚拟注入记账、并发原子写回归测试。"""
import asyncio
import json
import threading
import xml.etree.ElementTree as ET

import backend.config as config
from backend.config import AppConfig, Library
from backend import file_browser as fb
from backend.mediainfo_runner import _mi_to_ffprobe_dict
from backend.nfo_handler import (
    NfoStatus,
    analyze_nfo,
    inject_mediainfo,
    inject_mock_mediainfo_to_nfo,
)
from backend.task_manager import task_manager, TaskStatus


def test_inject_bitrate_from_mediainfo(tmp_path):
    """MediaInfo 的 Video/Audio BitRate 与 OverallBitRate 应正确传递并写入 NFO。"""
    mi_json = json.dumps({"media": {"track": [
        {"@type": "General", "Duration": "3600.0", "OverallBitRate": "5200000"},
        {"@type": "Video", "Format": "AVC", "Width": "1920", "Height": "1080",
         "FrameRate": "23.976", "BitRate": "4950000"},
        {"@type": "Audio", "Format": "AAC", "Channels": "2", "SamplingRate": "48000",
         "Language": "Japanese", "BitRate": "192000"},
    ]}})
    data = _mi_to_ffprobe_dict(mi_json)
    nfo = tmp_path / "A.nfo"
    nfo.write_text("<movie></movie>", encoding="utf-8")

    res = inject_mediainfo(nfo, data, force=True)
    assert res["success"] is True
    detail = analyze_nfo(nfo)
    assert detail.status == NfoStatus.HEALTHY
    assert detail.stream_details.video_streams[0].bitrate == "4950000"
    assert detail.stream_details.audio_streams[0].bitrate == "192000"


def test_inject_bitrate_fallback_tags_bps_and_format(tmp_path):
    """MKV 等场景无 stream.bit_rate 时：优先 tags.BPS*，视频可回退 format.bit_rate，音频不误用总码率。"""
    probe_data = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 3840,
                "height": 2160,
                "r_frame_rate": "24",
                "duration": "7200",
                "tags": {"language": "und"},
            },
            {
                "codec_type": "audio",
                "codec_name": "dts",
                "channels": 6,
                "sample_rate": "48000",
                "tags": {"language": "eng", "BPS-eng": "1536000"},
            },
            {
                "codec_type": "audio",
                "codec_name": "aac",
                "channels": 2,
                "sample_rate": "48000",
                "tags": {"language": "chi"},
            },
        ],
        "format": {"duration": "7200", "bit_rate": "12000000"},
    }
    nfo = tmp_path / "B.nfo"
    nfo.write_text("<movie></movie>", encoding="utf-8")
    res = inject_mediainfo(nfo, probe_data, force=True)
    assert res["success"] is True

    detail = analyze_nfo(nfo)
    assert detail.stream_details.video_streams[0].bitrate == "12000000"
    assert detail.stream_details.audio_streams[0].bitrate == "1536000"
    assert detail.stream_details.audio_streams[1].bitrate is None


def test_inject_multi_audio_only_one_default(tmp_path):
    """多音轨场景：至多且恰好一条音轨标 default=True，其余为 False。"""
    # 1. 无 disposition → 第一条 True，其余 False
    probe_no_disp = {
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
             "r_frame_rate": "24", "duration": "100"},
            {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "jpn"}},
            {"codec_type": "audio", "codec_name": "ac3", "channels": 6, "tags": {"language": "eng"}},
            {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "chi"}},
        ],
        "format": {"duration": "100"},
    }
    nfo1 = tmp_path / "m1.nfo"
    nfo1.write_text("<movie></movie>", encoding="utf-8")
    assert inject_mediainfo(nfo1, probe_no_disp, force=True)["success"] is True
    root1 = ET.parse(nfo1).getroot()
    audio_defaults_1 = [a.findtext("default") for a in root1.findall(".//streamdetails/audio")]
    assert audio_defaults_1 == ["True", "False", "False"]

    # 2. 第二条显式 default=1 → 仅第二条 True
    probe_second_disp = {
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
             "r_frame_rate": "24", "duration": "100"},
            {"codec_type": "audio", "codec_name": "aac", "channels": 2, "disposition": {"default": 0, "forced": 0}},
            {"codec_type": "audio", "codec_name": "ac3", "channels": 6, "disposition": {"default": 1, "forced": 0}},
        ],
        "format": {"duration": "100"},
    }
    nfo2 = tmp_path / "m2.nfo"
    nfo2.write_text("<movie></movie>", encoding="utf-8")
    assert inject_mediainfo(nfo2, probe_second_disp, force=True)["success"] is True
    root2 = ET.parse(nfo2).getroot()
    audio_defaults_2 = [a.findtext("default") for a in root2.findall(".//streamdetails/audio")]
    assert audio_defaults_2 == ["False", "True"]

    # 3. 源数据多条全标 default=1 → 去重仅第一条 True
    probe_all_one = {
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
             "r_frame_rate": "24", "duration": "100"},
            {"codec_type": "audio", "codec_name": "aac", "channels": 2, "disposition": {"default": 1}},
            {"codec_type": "audio", "codec_name": "ac3", "channels": 6, "disposition": {"default": 1}},
        ],
        "format": {"duration": "100"},
    }
    nfo3 = tmp_path / "m3.nfo"
    nfo3.write_text("<movie></movie>", encoding="utf-8")
    assert inject_mediainfo(nfo3, probe_all_one, force=True)["success"] is True
    root3 = ET.parse(nfo3).getroot()
    audio_defaults_3 = [a.findtext("default") for a in root3.findall(".//streamdetails/audio")]
    assert audio_defaults_3 == ["True", "False"]


def test_inject_multi_subtitle_default_and_mediainfo_text(tmp_path):
    """字幕轨：多条标 default 时至多一条 True；全显式标 No 时全 False；支持 MediaInfo Text 轨。"""
    mi_json = json.dumps({"media": {"track": [
        {"@type": "General", "Duration": "120.0"},
        {"@type": "Video", "Format": "AVC", "Width": "1920", "Height": "1080", "FrameRate": "24"},
        {"@type": "Audio", "Format": "AAC", "Channels": "2", "Default": "Yes"},
        {"@type": "Audio", "Format": "AC-3", "Channels": "6", "Default": "Yes"},
        {"@type": "Text", "Format": "ASS", "Language": "Chinese", "Default": "No", "Forced": "Yes"},
        {"@type": "Text", "Format": "UTF-8", "Language": "English", "Default": "Yes", "Forced": "No"},
        {"@type": "Text", "Format": "UTF-8", "Language": "Japanese", "Default": "Yes", "Forced": "No"},
    ]}})
    data = _mi_to_ffprobe_dict(mi_json)
    nfo = tmp_path / "sub.nfo"
    nfo.write_text("<movie></movie>", encoding="utf-8")
    assert inject_mediainfo(nfo, data, force=True)["success"] is True

    root = ET.parse(nfo).getroot()
    audios = root.findall(".//streamdetails/audio")
    subs = root.findall(".//streamdetails/subtitle")
    assert [a.findtext("default") for a in audios] == ["True", "False"]
    assert [s.findtext("default") for s in subs] == ["False", "True", "False"]
    assert [s.findtext("forced") for s in subs] == ["True", "False", "False"]

    # 全显式标 default=0 时字幕全 False
    probe_all_zero = {
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
             "r_frame_rate": "24", "duration": "100"},
            {"codec_type": "subtitle", "codec_name": "subrip", "disposition": {"default": 0}},
            {"codec_type": "subtitle", "codec_name": "ass", "disposition": {"default": 0}},
        ],
        "format": {"duration": "100"},
    }
    nfo2 = tmp_path / "sub2.nfo"
    nfo2.write_text("<movie></movie>", encoding="utf-8")
    assert inject_mediainfo(nfo2, probe_all_zero, force=True)["success"] is True
    root2 = ET.parse(nfo2).getroot()
    assert [s.findtext("default") for s in root2.findall(".//streamdetails/subtitle")] == ["False", "False"]


def test_inject_mock_skip_healthy_accounting(tmp_path):
    """虚拟注入跳过 HEALTHY 时应返回 success=False, skipped=True，任务记为 skipped 而非 success。"""
    root = tmp_path / "Emby"
    (root / "A").mkdir(parents=True)
    (root / "A" / "A.strm").write_text("http://x", encoding="utf-8")
    nfo = root / "A" / "A.nfo"
    nfo.write_text(
        "<movie><fileinfo><streamdetails>"
        "<video><codec>h264</codec><width>1920</width><height>1080</height>"
        "<framerate>24</framerate><duration>100</duration></video>"
        "</streamdetails></fileinfo></movie>",
        encoding="utf-8",
    )

    res = inject_mock_mediainfo_to_nfo(nfo, force=False)
    assert res["success"] is False
    assert res["skipped"] is True

    # 通过任务管理器走 mock + force=False + filter_status=[] 验证记账不误算成 success
    config._config_cache = AppConfig(
        libraries=[Library(id="lib1", name="主库", strm_path=str(root), media_path=str(tmp_path / "m"))],
        scan_cache_ttl=0,
    )
    fb.clear_scan_cache()
    task = task_manager.create_task("lib1", "recursive", force=False, filter_status=[],
                                    concurrency=1, timeout=5, use_mock=True)
    asyncio.run(task_manager.run_task(task, config.get_config()))
    assert task.status == TaskStatus.COMPLETED
    assert task.progress.success == 0
    assert task.progress.skipped == 1


def test_concurrent_inject_same_nfo_no_corruption(tmp_path):
    """多线程并发注入同一 NFO 文件时，per-path 锁 + 原子写保证 XML 始终合法完整。"""
    nfo = tmp_path / "shared.nfo"
    nfo.write_text("<movie><title>Test</title></movie>", encoding="utf-8")

    probe_data = {
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
             "r_frame_rate": "24", "duration": "100", "bit_rate": "5000000"},
            {"codec_type": "audio", "codec_name": "aac", "channels": 2, "bit_rate": "192000"},
        ],
        "format": {"duration": "100"},
    }
    errors = []

    def worker():
        for _ in range(10):
            r = inject_mediainfo(nfo, probe_data, force=True)
            if not r["success"]:
                errors.append(r["message"])

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发注入不应失败: {errors}"
    detail = analyze_nfo(nfo)
    assert detail.status == NfoStatus.HEALTHY
    assert detail.parse_error is None
    # 不残留临时文件
    tmps = list(tmp_path.glob("*.tmp"))
    assert tmps == []
