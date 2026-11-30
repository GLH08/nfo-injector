#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""媒体文件名索引：STRM 库相对路径 → 同目录媒体文件名。持久化，手动刷新。"""
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Dict, Optional, List, Callable
import logging

from backend.file_browser import get_strm_files_in_path

logger = logging.getLogger("nfo-injector")
_INDEX_FILE = Path("/app/data/media_index.json")


def _norm(s: str) -> str:
    return re.sub(r'\W+', '', s).lower()


class MediaIndex:
    def __init__(self):
        self._data: Dict[str, Dict[str, str]] = {}  # lib_id -> {strm_rel: media_name}
        self._lock = threading.Lock()
        self._loaded = False

    def load(self):
        if self._loaded and self._data is not None:
            return
        with self._lock:
            if self._loaded and self._data is not None:
                return
            self._data = {}
            if _INDEX_FILE.exists():
                try:
                    raw = json.loads(_INDEX_FILE.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        self._data = {
                            k: v for k, v in raw.items()
                            if isinstance(k, str) and isinstance(v, dict)
                        }
                    else:
                        logger.warning(f"media_index format invalid (expected object): {type(raw).__name__}")
                        self._data = {}
                except Exception as e:
                    logger.warning(f"media_index load fail: {e}")
                    self._data = {}
            self._loaded = True

    def save(self):
        with self._lock:
            _INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self._data, ensure_ascii=False, indent=2)
            tmp_path: Optional[Path] = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=str(_INDEX_FILE.parent),
                    prefix=f".{_INDEX_FILE.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as f:
                    tmp_path = Path(f.name)
                    f.write(payload)
                    f.flush()
                os.replace(tmp_path, _INDEX_FILE)
            except Exception:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                raise

    def get(self, lib_id: str, strm_lib_relative: str) -> Optional[str]:
        self.load()
        with self._lock:
            return self._data.get(lib_id, {}).get(strm_lib_relative)

    def count(self, lib_id: str) -> int:
        self.load()
        with self._lock:
            return len(self._data.get(lib_id, {}))

    def refresh_index(self, lib_id: str, lib_strm_path: Path,
                      exclude_dirs: List[str], guess_extensions: List[str],
                      subdir_relative: str = "",
                      lib_media_path: Optional[str] = None,
                      on_progress: Optional[Callable[[Dict], None]] = None) -> Dict[str, int]:
        self.load()
        subdir_clean = (subdir_relative or "").strip("/")
        abs_base = Path(lib_strm_path)
        if subdir_clean:
            abs_base = abs_base / subdir_clean
        if not abs_base.exists():
            raise FileNotFoundError(f"STRM 路径不存在，拒绝覆盖索引: {abs_base}")
        media_root = Path(lib_media_path) if lib_media_path else None
        if media_root is not None and not media_root.exists():
            raise FileNotFoundError(f"媒体目录不存在（挂载可能已断开），拒绝清空索引: {media_root}")
        strm_files = get_strm_files_in_path(abs_base, exclude_dirs, recursive=True)
        total = len(strm_files)
        lib_strm = Path(lib_strm_path)
        indexed = {}
        scanned = 0
        missing = 0

        def _report():
            if on_progress:
                on_progress({"total": total, "scanned": scanned,
                             "indexed": len(indexed), "missing": missing})

        for sf in strm_files:
            scanned += 1
            rel = sf.relative_to(lib_strm).as_posix()
            # 媒体目录：若库配了 media_path，媒体在 media_root/rel所在目录；
            # 否则回退到 STRM 同目录
            if media_root is not None:
                rel_dir = sf.relative_to(lib_strm).parent.as_posix()
                media_dir = media_root / rel_dir if rel_dir and rel_dir != "." else media_root
            else:
                media_dir = sf.parent
            name = self._match_media(sf.stem, media_dir, guess_extensions)
            if name:
                indexed[rel] = name
            else:
                missing += 1
            _report()
        with self._lock:
            # 替换该 lib（或该子树/单文件）的条目
            if subdir_clean:
                prefix = subdir_clean + "/"
                old = {k: v for k, v in self._data.get(lib_id, {}).items()
                       if k != subdir_clean and not k.startswith(prefix)}
                old.update(indexed)
                self._data[lib_id] = old
            else:
                self._data[lib_id] = indexed
        self.save()
        return {"scanned": scanned, "indexed": len(indexed), "missing": missing}

    @staticmethod
    def _match_media(stem: str, media_dir: Path, guess_extensions: List[str]) -> Optional[str]:
        ext_lower = {e.lower() for e in guess_extensions}
        # 1. 按扩展名猜
        for ext in guess_extensions:
            p = media_dir / f"{stem}{ext}"
            try:
                if p.exists():
                    return p.name
            except OSError as e:
                logger.warning(f"media_index stat 失败 {p}: {e}")
        # 2. 列目录
        try:
            cands = [f for f in media_dir.iterdir()
                     if f.is_file() and f.suffix.lower() in ext_lower]
        except FileNotFoundError:
            return None
        except OSError as e:
            logger.warning(f"media_index 列目录失败 {media_dir}: {e}")
            return None
        if len(cands) == 1:
            return cands[0].name
        if len(cands) > 1:
            n_base = _norm(stem)
            for c in cands:
                if n_base and _norm(c.stem).startswith(n_base):
                    return c.name
        return None


media_index = MediaIndex()
