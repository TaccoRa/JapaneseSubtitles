"""Subtitle file decoding and parser dispatch helpers."""

from __future__ import annotations

import codecs
import os
from typing import Callable, List

import chardet
import srt


def read_subtitle_text(local_path: str, *, raw=None) -> tuple[str, str]:
    if raw is None:
        with open(local_path, "rb") as f:
            raw = f.read()
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        text = raw.decode("utf-32", errors="replace")
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = raw.decode("utf-16", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            detected = chardet.detect(raw)
            text = raw.decode(detected.get("encoding") or "utf-8", errors="replace")
    return os.path.splitext(local_path)[1].lower(), text


def parse_subtitle_file(local_path: str, ass_parser: Callable[[str], List[srt.Subtitle]], *, raw=None) -> List[srt.Subtitle]:
    ext, text = read_subtitle_text(local_path, raw=raw)
    if ext in (".ass", ".ssa"):
        return ass_parser(text)
    return list(srt.parse(text))
