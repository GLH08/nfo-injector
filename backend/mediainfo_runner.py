#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mediainfo + HTTP Range 探测引擎：绕开 ffprobe 对 non-faststart mp4 的 FUSE 卡死。"""
import json
import logging
import re
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import requests

from backend.ffprobe_runner import ProbeResult

logger = logging.getLogger("nfo-injector")

HEAD_BYTES = 50 * 1024 * 1024  # 50MB

_SENSITIVE_QUERY_KEYS = {
    "sign", "sig", "token", "access_token", "auth", "key", "k",
    "password", "passwd", "secret", "apikey", "api_key",
}
_CREDENTIAL_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")


def _sanitize_url(url: str) -> str:
    """脱敏 URL 中的认证凭据与敏感查询参数，避免泄露到日志。"""
    if not url:
        return url
    try:
        parts = urlsplit(url)
        netloc = parts.netloc
        if "@" in netloc:
            _, host = netloc.rsplit("@", 1)
            netloc = f"***@{host}"
        query = parts.query
        if query:
            pairs = parse_qsl(query, keep_blank_values=True)
            masked = [
                (k, "***" if k.lower() in _SENSITIVE_QUERY_KEYS else v)
                for k, v in pairs
            ]
            query = urlencode(masked)
        return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    except Exception:
        return _CREDENTIAL_URL_RE.sub(r"\1***@", url)


def _sanitize_error(err: object) -> str:
    """脱敏异常文本中可能携带的带凭据代理/目标 URL。"""
    return _CREDENTIAL_URL_RE.sub(r"\1***@", str(err))


def _proxies() -> Optional[dict]:
    """115 CDN 在本机直连会卡住。配置了 cdn_proxy 时，HTTP Range 走该代理。"""
    try:
        from backend.config import get_config
        proxy = (get_config().cdn_proxy or "").strip()
    except Exception as e:
        logger.warning(f"读取 cdn_proxy 配置失败，回退直连: {_sanitize_error(e)}")
        return None
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}

_CODEC_MAP = {"AVC": "h264", "HEVC": "hevc", "MPEG-4 Visual": "divx", "AV1": "av1", "VP9": "vp9"}
_AUDIO_MAP = {"AAC": "aac", "AC-3": "ac3", "E-AC-3": "eac3", "DTS": "dts", "FLAC": "flac", "MPEG Audio": "mp3", "Opus": "opus"}
_SUB_MAP = {"UTF-8": "subrip", "ASS": "ass", "SSA": "ssa", "PGS": "hdmv_pgs_subtitle", "VobSub": "dvd_subtitle"}
_LANG_MAP = {"Japanese": "jpn", "Chinese": "chi", "English": "eng", "Mandarin": "chi", "Cantonese": "yue"}


def _parse_bitrate(val) -> Optional[str]:
    """将 MediaInfo 码率值规范化为正整数 bps 字符串；无效则返回 None。"""
    if val is None:
        return None
    try:
        num = int(float(str(val).strip()))
        return str(num) if num > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_disposition(track: dict) -> Optional[dict]:
    """从 MediaInfo track 提取 Default/Forced 为 ffprobe disposition 结构。"""
    disp = {}
    if "Default" in track:
        v = str(track.get("Default", "")).strip().lower()
        disp["default"] = 1 if v in ("yes", "true", "1") else 0
    if "Forced" in track:
        v = str(track.get("Forced", "")).strip().lower()
        disp["forced"] = 1 if v in ("yes", "true", "1") else 0
    return disp or None


def _mi_to_ffprobe_dict(mi_json: str) -> dict:
    try:
        d = json.loads(mi_json)
    except Exception as e:
        logger.warning(f"mediainfo JSON 解析失败: {e}")
        return {"streams": [], "format": {}}
    tracks = d.get("media", {}).get("track", [])
    streams = []
    duration = ""
    overall_bitrate = None
    for t in tracks:
        ttype = t.get("@type")
        if ttype == "General":
            duration = t.get("Duration", "") or ""
            overall_bitrate = _parse_bitrate(t.get("OverallBitRate"))
        elif ttype == "Video":
            codec = _CODEC_MAP.get(t.get("Format", ""), (t.get("Format", "") or "").lower())
            lang = _LANG_MAP.get(t.get("Language", ""), "und")
            br = _parse_bitrate(t.get("BitRate")) or _parse_bitrate(t.get("BitRate_Nominal"))
            entry = {
                "codec_type": "video",
                "codec_name": codec,
                "width": int(t["Width"]) if str(t.get("Width", "")).isdigit() else None,
                "height": int(t["Height"]) if str(t.get("Height", "")).isdigit() else None,
                "display_aspect_ratio": t.get("DisplayAspectRatio"),
                "r_frame_rate": t.get("FrameRate"),
                "duration": t.get("Duration") or duration,
                "tags": {"language": lang},
            }
            if br:
                entry["bit_rate"] = br
            disp = _parse_disposition(t)
            if disp:
                entry["disposition"] = disp
            streams.append(entry)
        elif ttype == "Audio":
            codec = _AUDIO_MAP.get(t.get("Format", ""), (t.get("Format", "") or "").lower())
            lang = _LANG_MAP.get(t.get("Language", ""), "und")
            ch = t.get("Channels", "")
            br = _parse_bitrate(t.get("BitRate")) or _parse_bitrate(t.get("BitRate_Nominal"))
            entry = {
                "codec_type": "audio",
                "codec_name": codec,
                "channels": int(ch) if str(ch).isdigit() else None,
                "sample_rate": t.get("SamplingRate"),
                "tags": {"language": lang},
            }
            if br:
                entry["bit_rate"] = br
            disp = _parse_disposition(t)
            if disp:
                entry["disposition"] = disp
            streams.append(entry)
        elif ttype == "Text":
            fmt_raw = t.get("Format", "") or ""
            codec = _SUB_MAP.get(fmt_raw, fmt_raw.lower())
            lang = _LANG_MAP.get(t.get("Language", ""), "und")
            entry = {
                "codec_type": "subtitle",
                "codec_name": codec,
                "tags": {"language": lang},
            }
            disp = _parse_disposition(t)
            if disp:
                entry["disposition"] = disp
            streams.append(entry)
    # 补 video duration
    for s in streams:
        if s["codec_type"] == "video" and not s.get("duration"):
            s["duration"] = duration
    fmt = {}
    if duration:
        fmt["duration"] = duration
    if overall_bitrate:
        fmt["bit_rate"] = overall_bitrate
    return {"streams": streams, "format": fmt}


def _computed_total_bitrate(file_size: Optional[int], duration) -> Optional[int]:
    """总码率 = 文件大小×8÷时长（与 ffprobe 的 format bit_rate 同算法）。

    文件大小或时长缺失/无效时返回 None（不虚构）。
    """
    if not file_size or file_size <= 0:
        return None
    try:
        dur = float(duration)
    except (TypeError, ValueError):
        return None
    if dur <= 0:
        return None
    total = int(round(file_size * 8 / dur))
    return total if total > 0 else None


def _apply_computed_bitrates(data: dict, file_size: Optional[int], source: str,
                             log: Callable[[str], None]) -> dict:
    """按计算码率修正转换结果的 format/视频流码率。

    mediainfo 对截断样本（头/尾 50MB）报的视频码率是「样本比特数÷片长」的估算，
    偏低 1–2 个数量级，不可采信；stitch 的 moov 实测值可信但仍以计算值为准。
    口径：总码率 = 文件大小×8÷时长；视频码率 = 总码率 − 音轨码率之和
    （音轨沿用 mediainfo 实测值，缺失的音轨按 0 计）。计算值须为正才写视频码率；
    非正时样本路径丢弃估算值、stitch 路径保留其实测值。
    文件大小或时长缺失时不修正，回退 mediainfo 原值。
    """
    fmt = data.get("format") or {}
    total = _computed_total_bitrate(file_size, fmt.get("duration"))
    if total is None:
        return data
    streams = data.get("streams") or []
    audio_sum = 0
    for s in streams:
        if s.get("codec_type") == "audio":
            br = _parse_bitrate(s.get("bit_rate"))
            if br:
                audio_sum += int(br)
    video_calc = total - audio_sum
    fmt["bit_rate"] = str(total)
    data["format"] = fmt
    for s in streams:
        if s.get("codec_type") != "video":
            continue
        old = _parse_bitrate(s.get("bit_rate"))
        if video_calc > 0:
            if old and not (0.8 * video_calc <= int(old) <= 1.25 * video_calc):
                log(f"   码率修正({source}): 视频 {old} → 计算值 {video_calc}"
                    f"（总 {total} − 音轨 {audio_sum}）")
            s["bit_rate"] = str(video_calc)
        elif source == "stitch":
            log(f"   码率计算值非正({video_calc})，保留 stitch 实测视频码率 {old}")
        elif old:
            log(f"   码率计算值非正({video_calc})，丢弃{source}样本估算视频码率 {old}")
            s.pop("bit_rate", None)
        break  # 只处理第一条视频流
    return data


def _classify_http_status(status_code: int) -> Tuple[str, str]:
    if status_code == 403:
        return "forbidden", f"HTTP {status_code} Forbidden"
    if status_code == 404:
        return "not_found", f"HTTP {status_code} Not Found"
    return "error", f"HTTP {status_code}"


def _download_range_ex(
    url: str,
    start: int,
    end: int,
    timeout: int,
    dest: Path,
    stop_event: Optional[threading.Event] = None,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """下载 [start, end] 到文件，返回 (ok, error_type, error_msg)。"""
    if stop_event and stop_event.is_set():
        return False, "cancelled", "cancelled"
    if end < start:
        return False, "error", f"无效范围 {start}-{end}"
    max_bytes = end - start + 1
    r = None
    try:
        headers = {"Range": f"bytes={start}-{end}"}
        r = requests.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=True, proxies=_proxies())
        if r.status_code == 200 and start > 0:
            # 服务器忽略 Range 返回从 0 开始的完整文件，偏移错位且可能爆盘
            logger.warning(f"range ignored (HTTP 200 for start={start}) {_sanitize_url(url)}")
            return False, "error", "服务器不支持 Range 请求（返回 HTTP 200）"
        if r.status_code not in (200, 206):
            err_type, err_msg = _classify_http_status(r.status_code)
            logger.warning(f"download fail {_sanitize_url(url)}: {err_msg}")
            return False, err_type, err_msg
        written = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if stop_event and stop_event.is_set():
                    return False, "cancelled", "cancelled"
                if not chunk:
                    continue
                remaining = max_bytes - written
                if remaining <= 0:
                    break
                if len(chunk) > remaining:
                    f.write(chunk[:remaining])
                    written += remaining
                    break
                f.write(chunk)
                written += len(chunk)
        if written == 0:
            return False, "error", "下载内容为空"
        return True, None, None
    except requests.Timeout as e:
        msg = _sanitize_error(e)
        logger.warning(f"download timeout {_sanitize_url(url)}: {msg}")
        return False, "timeout", f"下载超时: {msg}"
    except Exception as e:
        msg = _sanitize_error(e)
        logger.warning(f"download fail {_sanitize_url(url)}: {msg}")
        return False, "error", f"下载失败: {msg}"
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass


def _download_range(
    url: str,
    start: int,
    end: int,
    timeout: int,
    dest: Path,
    stop_event: Optional[threading.Event] = None,
) -> bool:
    ok, _, _ = _download_range_ex(url, start, end, timeout, dest, stop_event=stop_event)
    return ok


def _parse_content_range_total(cr: Optional[str]) -> Optional[int]:
    """从 Content-Range: bytes a-b/total 提取 total（正整数）。"""
    if not cr:
        return None
    m = re.search(r"/(\d+)\s*$", cr)
    if not m:
        return None
    val = int(m.group(1))
    return val if val > 0 else None


def _content_length(url: str, timeout: int = 20) -> Optional[int]:
    r = None
    try:
        r = requests.head(url, timeout=timeout, allow_redirects=True, proxies=_proxies())
        if 200 <= r.status_code < 300:
            cl = r.headers.get("Content-Length")
            if cl and str(cl).strip().isdigit():
                val = int(str(cl).strip())
                if val > 0:
                    return val
    except Exception as e:
        logger.warning(f"head content-length fail {_sanitize_url(url)}: {_sanitize_error(e)}")
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass

    # 兜底：部分 CDN/签名链接不支持 HEAD 或不返 Content-Length，用 1 字节 Range 探测总长
    r2 = None
    try:
        r2 = requests.get(
            url,
            headers={"Range": "bytes=0-0"},
            timeout=timeout,
            stream=True,
            allow_redirects=True,
            proxies=_proxies(),
        )
        if r2.status_code == 206:
            total = _parse_content_range_total(r2.headers.get("Content-Range"))
            if total:
                return total
        elif r2.status_code == 200:
            cl = r2.headers.get("Content-Length")
            if cl and str(cl).strip().isdigit():
                val = int(str(cl).strip())
                if val > 0:
                    return val
    except Exception as e:
        logger.warning(f"range content-length probe fail {_sanitize_url(url)}: {_sanitize_error(e)}")
    finally:
        if r2 is not None:
            try:
                r2.close()
            except Exception:
                pass
    return None


def _run_mediainfo(path: Path) -> Optional[dict]:
    try:
        r = subprocess.run(["mediainfo", "--Output=JSON", str(path)],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        return json.loads(r.stdout)
    except Exception as e:
        logger.warning(f"mediainfo fail: {e}")
        return None


def _has_tracks(mi: dict) -> bool:
    tracks = (mi or {}).get("media", {}).get("track", [])
    return any(t.get("@type") in ("Video", "Audio") for t in tracks)


def _has_video(mi: dict) -> bool:
    """结果里是否真有 Video track。裸数据可能只认出 Audio track（视频轨信息在 moov 里），那种假成功没有视频流、注入必被拒，不能据此判成功。"""
    tracks = (mi or {}).get("media", {}).get("track", [])
    return any(t.get("@type") == "Video" for t in tracks)


def _is_valid_box_type(b: bytes) -> bool:
    return len(b) == 4 and all(0x20 <= c <= 0x7E for c in b)


def _locate_moov(tail: bytes, tail_start: int, file_size: Optional[int] = None) -> Optional[tuple]:
    """在尾段里扫描 'moov' box type，返回 (moov_box_file_offset, moov_size)。

    支持标准 32-bit size、64-bit largesize (size==1) 及延伸到文件尾 (size==0)。
    结合 file_size 与首子 box 头部校验，过滤 mdat 载荷里的随机 b'moov' 碰撞。
    """
    for m in re.finditer(b"moov", tail):
        pos = m.start()
        if pos < 4:
            continue
        raw_size = struct.unpack(">I", tail[pos - 4:pos])[0]
        moov_off = tail_start + pos - 4
        hdr_len = 8
        if raw_size == 1:
            # 64-bit largesize 紧跟在 'moov' 后 8 字节
            if pos + 12 > len(tail):
                continue
            box_size = struct.unpack(">Q", tail[pos + 4:pos + 12])[0]
            if box_size < 16:
                continue
            hdr_len = 16
        elif raw_size == 0:
            # ISO BMFF: size==0 表示延伸到文件末尾
            if file_size is None or file_size <= moov_off + 8:
                continue
            box_size = file_size - moov_off
        elif raw_size >= 8:
            box_size = raw_size
        else:
            continue

        if file_size is not None and moov_off + box_size > file_size:
            continue

        # 校验 moov 内部首子 box 头（若尾段中足够读出），排除 mdat 随机字节误匹配
        payload_start = pos - 4 + hdr_len
        if payload_start + 8 <= len(tail) and box_size >= hdr_len + 8:
            sub_size = struct.unpack(">I", tail[payload_start:payload_start + 4])[0]
            sub_type = tail[payload_start + 4:payload_start + 8]
            if not _is_valid_box_type(sub_type):
                continue
            max_sub = box_size - hdr_len
            if sub_size == 1:
                if payload_start + 16 <= len(tail):
                    sub_large = struct.unpack(">Q", tail[payload_start + 8:payload_start + 16])[0]
                    if sub_large < 16 or sub_large > max_sub:
                        continue
            elif sub_size != 0:
                if sub_size < 8 or sub_size > max_sub:
                    continue

        return (moov_off, box_size)
    return None


def _get_range(
    url: str,
    start: int,
    end: int,
    timeout: int,
    stop_event: Optional[threading.Event] = None,
) -> Optional[bytes]:
    """下载 [start, end] 字节到内存，返回 bytes 或 None。"""
    if stop_event and stop_event.is_set():
        return None
    if end < start:
        return None
    max_bytes = end - start + 1
    r = None
    try:
        r = requests.get(url, headers={"Range": f"bytes={start}-{end}"},
                         timeout=timeout, stream=True, allow_redirects=True, proxies=_proxies())
        if r.status_code == 200 and start > 0:
            logger.warning(f"range ignored (HTTP 200 for start={start}) {_sanitize_url(url)}")
            return None
        if r.status_code not in (200, 206):
            logger.warning(f"range download fail {_sanitize_url(url)} {start}-{end}: HTTP {r.status_code}")
            return None
        buf = bytearray()
        for chunk in r.iter_content(chunk_size=1024 * 1024):
            if stop_event and stop_event.is_set():
                return None
            if not chunk:
                continue
            remaining = max_bytes - len(buf)
            if remaining <= 0:
                break
            if len(chunk) > remaining:
                buf.extend(chunk[:remaining])
                break
            buf.extend(chunk)
        return bytes(buf) if buf else None
    except Exception as e:
        logger.warning(f"range download fail {_sanitize_url(url)} {start}-{end}: {_sanitize_error(e)}")
        return None
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass


def _get_ftyp(url: str, timeout: int, stop_event: Optional[threading.Event] = None) -> bytes:
    """按 declared size 下载完整 ftyp box。读不到/截断/异常时返回空。"""
    head8 = _get_range(url, 0, 7, timeout, stop_event=stop_event)
    if not head8 or len(head8) < 8 or head8[4:8] != b"ftyp":
        return b""
    size = struct.unpack(">I", head8[:4])[0]
    if size < 8 or size > 1024 * 1024:  # ftyp 通常很小，超 1MB 视为异常
        return b""
    ftyp = _get_range(url, 0, size - 1, timeout, stop_event=stop_event)
    if not ftyp or len(ftyp) != size:
        return b""
    return ftyp


def _probe_moov_stitch(
    url: str,
    cl: int,
    timeout: int,
    log: Callable[[str], None],
    stop_event: Optional[threading.Event] = None,
) -> Optional[dict]:
    """non-faststart mp4 兜底：定位文件尾的 moov box，下载完整 moov + 拼 ftyp 喂 mediainfo。

    返回含 Video track 的 mi dict 或 None。
    """
    if not cl or cl < HEAD_BYTES:
        return None
    if stop_event and stop_event.is_set():
        return None
    # 多向前预取 4 字节，避免 'moov' 恰好落在 cl - HEAD_BYTES 边界导致前 4 字节 size 被劈断
    tail_start = max(0, cl - HEAD_BYTES - 4)
    tail = _get_range(url, tail_start, cl - 1, timeout, stop_event=stop_event)
    if not tail:
        return None
    located = _locate_moov(tail, tail_start, file_size=cl)
    if not located:
        return None
    moov_off, moov_size = located
    log(f"   头50MB无moov，定位moov box@{moov_off} size={moov_size}，精确下载…")
    moov_end = min(moov_off + moov_size - 1, cl - 1)
    expected_moov_len = moov_end - moov_off + 1
    moov_bytes = _get_range(url, moov_off, moov_end, timeout, stop_event=stop_event)
    if not moov_bytes or len(moov_bytes) < expected_moov_len:
        return None
    # 拼一个真 ftyp 头（按其 declared size 下载完整 box，不能固定字节数——
    # ftyp 长度因文件而异，多/少字节会让 moov 偏移错位 → mediainfo truncation）
    ftyp_bytes = _get_ftyp(url, timeout, stop_event=stop_event)
    if stop_event and stop_event.is_set():
        return None
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as stitched_tmp:
        stitched = Path(stitched_tmp.name)
    try:
        stitched.write_bytes(ftyp_bytes + moov_bytes)
        mi = _run_mediainfo(stitched)
        if mi and _has_video(mi):
            log("   ✓ mediainfo 解析成功(moov-stitch)")
            return mi
        if mi and _has_tracks(mi):
            log("   moov-stitch 有track但无视频流，判定失败")
        return None
    finally:
        try:
            stitched.unlink(missing_ok=True)
        except Exception:
            pass


def probe(url: str, timeout: int, stop_event: Optional[threading.Event],
          log: Callable[[str], None]) -> ProbeResult:
    safe_url = _sanitize_url(url)
    if stop_event and stop_event.is_set():
        return ProbeResult(success=False, data=None, tried_path=safe_url, tried_extension=None,
                            error="cancelled", error_type="cancelled", raw_stderr=None)
    log(f"  尝试探测(HTTP): {safe_url[:80]}...")
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        # 1. 头 50MB
        ok, err_type, err_msg = _download_range_ex(url, 0, HEAD_BYTES - 1, timeout, tmp_path, stop_event=stop_event)
        if not ok:
            return ProbeResult(success=False, data=None, tried_path=safe_url, tried_extension=None,
                               error=err_msg or "下载失败", error_type=err_type or "error", raw_stderr=None)
        if stop_event and stop_event.is_set():
            return ProbeResult(success=False, data=None, tried_path=safe_url, tried_extension=None,
                               error="cancelled", error_type="cancelled", raw_stderr=None)
        mi = _run_mediainfo(tmp_path)
        if mi and _has_video(mi):
            data = _mi_to_ffprobe_dict(json.dumps(mi))
            data = _apply_computed_bitrates(data, _content_length(url), "head", log)
            log("   ✓ mediainfo 解析成功(头50MB)")
            return ProbeResult(success=True, data=data, tried_path=safe_url, tried_extension=None,
                               error=None, error_type=None, raw_stderr=None)
        if mi and _has_tracks(mi):
            log("   头50MB有track但无视频流，继续尾50MB/moov-stitch兜底")

        if stop_event and stop_event.is_set():
            return ProbeResult(success=False, data=None, tried_path=safe_url, tried_extension=None,
                               error="cancelled", error_type="cancelled", raw_stderr=None)
        # 2. 尾 50MB 兜底（仍可能缺失 moov box 前 4 字节 size，故失败再走 moov-stitch）
        cl = _content_length(url)
        if cl and cl > HEAD_BYTES:
            log("   头50MB无moov，尝试尾50MB...")
            start = cl - HEAD_BYTES
            ok_tail, tail_err_type, _ = _download_range_ex(url, start, cl - 1, timeout, tmp_path, stop_event=stop_event)
            if tail_err_type == "cancelled":
                return ProbeResult(success=False, data=None, tried_path=safe_url, tried_extension=None,
                                   error="cancelled", error_type="cancelled", raw_stderr=None)
            if ok_tail:
                mi = _run_mediainfo(tmp_path)
                if mi and _has_tracks(mi) and not _has_video(mi):
                    log("   尾50MB有track但无视频流，继续moov-stitch兜底")
                    mi = None
                if mi and _has_video(mi):
                    data = _mi_to_ffprobe_dict(json.dumps(mi))
                    data = _apply_computed_bitrates(data, cl, "tail", log)
                    log("   ✓ mediainfo 解析成功(尾50MB)")
                    return ProbeResult(success=True, data=data, tried_path=safe_url, tried_extension=None,
                                       error=None, error_type=None, raw_stderr=None)
            if stop_event and stop_event.is_set():
                return ProbeResult(success=False, data=None, tried_path=safe_url, tried_extension=None,
                                   error="cancelled", error_type="cancelled", raw_stderr=None)
            # 3. moov-stitch 兜底：non-faststart mp4，moov 在文件尾且整框落在尾段内
            mi = _probe_moov_stitch(url, cl, timeout, log, stop_event=stop_event)
            if stop_event and stop_event.is_set():
                return ProbeResult(success=False, data=None, tried_path=safe_url, tried_extension=None,
                                   error="cancelled", error_type="cancelled", raw_stderr=None)
            if mi:
                data = _mi_to_ffprobe_dict(json.dumps(mi))
                data = _apply_computed_bitrates(data, cl, "stitch", log)
                return ProbeResult(success=True, data=data, tried_path=safe_url, tried_extension=None,
                                   error=None, error_type=None, raw_stderr=None)
        return ProbeResult(success=False, data=None, tried_path=safe_url, tried_extension=None,
                           error="头尾50MB均无有效track", error_type="error", raw_stderr=None)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
