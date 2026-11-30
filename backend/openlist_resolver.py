#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STRM 库相对路径 + 媒体文件名 → OpenList HTTP URL。"""
from urllib.parse import quote, urlsplit, urlunsplit


def resolve(media_url_root: str, strm_lib_relative: str, media_filename: str) -> str:
    if not media_url_root or not strm_lib_relative or not media_filename:
        return ""
    # 去 .strm 后缀（不区分大小写），取目录部分（媒体文件与 STRM 同目录）
    rel = strm_lib_relative[:-5] if strm_lib_relative.lower().endswith(".strm") else strm_lib_relative
    dir_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""

    parts = urlsplit(media_url_root.strip())
    if not parts.scheme or not parts.netloc:
        return ""
    base_path = parts.path.rstrip("/")
    extra_segments = [seg for seg in dir_rel.split("/") if seg] + [media_filename]
    encoded_extra = "/".join(quote(seg, safe="") for seg in extra_segments)
    full_path = f"{base_path}/{encoded_extra}" if base_path else f"/{encoded_extra}"
    return urlunsplit((parts.scheme, parts.netloc, full_path, parts.query, parts.fragment))
