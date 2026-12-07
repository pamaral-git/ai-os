#!/usr/bin/env python3
"""Alexandria(Books) — page images (or a PDF) in, one EPUB out.

    python3 alexandria.py \\
        --images "./Google Drive/My Drive/Book-OCR" \\
        --out ~/Books \\
        --review-provider cloudflare

    python3 alexandria.py \\
        --images ~/scans/livro/*.HEIC \\
        --out ~/Books/livro.epub \\
        --sort date --no-review

Pipeline: page images go to a dedicated cloud OCR engine (NVIDIA NIM free
tier, Nemotron-OCR — no vision LLM), then each page's OCR draft is confirmed
by a text-only outside LLM (Cloudflare Workers AI free tier, NVIDIA NIM
Nemotron, or a local Apple Foundation Model server) before the EPUB is
written. Pass every flag and it runs without asking; leave one out on a
terminal and it asks only for that. Multiple images (or a folder of images)
are always combined into one book, sorted by metadata date taken by default
(EXIF sub-second + filename timestamp tie-break; or ``--sort name|mtime|input``).
A folder of folders is one book each (``--out`` is then a directory).
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import glob
import html
import io
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unicodedata
import urllib.error
import urllib.request
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape
import xml.etree.ElementTree as ET

IMAGE_EXT = {
    # Standard / web
    ".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".jfi", ".jif",
    ".webp", ".tif", ".tiff", ".bmp", ".dib", ".gif",
    # Apple / iPhone / modern still photo formats
    ".heic", ".heif", ".hif", ".heics", ".heifs",
    ".avif", ".avifs",
    ".dng",        # Apple ProRAW
    ".jxl",        # JPEG XL (iPhone Pro)
    ".jp2", ".j2k", ".jpf", ".jpx", ".jpm",
    # Camera RAWs (decoded via ImageIO / sips on macOS)
    ".raw", ".arw", ".cr2", ".cr3", ".nef", ".nrw", ".orf", ".rw2", ".raf", ".pef", ".srw",
    # Other raster formats
    ".icns", ".ico", ".tga", ".psd",
}
TEXT_EXT = {".txt", ".md"}
# Extensions never sniffed as raw images (sidecars, videos, docs, archives, scripts).
NON_IMAGE_EXT = {
    ".pdf", ".epub", ".txt", ".md", ".rtf", ".doc", ".docx",
    ".aae", ".xmp", ".xml", ".json", ".yaml", ".yml", ".csv", ".tsv",
    ".html", ".xhtml", ".htm", ".css", ".js", ".ts", ".py", ".sh",
    ".mov", ".mp4", ".m4v", ".avi", ".mkv", ".webm", ".3gp",
    ".mp3", ".m4a", ".wav", ".aac", ".flac",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".log", ".db", ".sqlite", ".ini", ".thm",
}
SIDECAR_EXT = {".aae", ".xmp", ".thm", ".mov", ".mp4", ".m4v", ".ini", ".db"}
SORT_CHOICES = ("date", "name", "mtime", "input")
_SORT_ALIASES = {
    "date": "date",
    "taken": "date",
    "exif": "date",
    "metadata": "date",
    "name": "name",
    "filename": "name",
    "natural": "name",
    "mtime": "mtime",
    "modified": "mtime",
    "input": "input",
    "given": "input",
    "sequence": "input",
    "user": "input",
    "none": "input",
}
# Cloud OCR (image -> text, dedicated OCR model, no vision LLM) and text-only
# confirmation LLM providers. All defaults are free-tier / no-billing:
#   ocr:      NVIDIA NIM free API tier, Nemotron-OCR  (NVIDIA_API_KEY)
#   confirm:  cloudflare = Workers AI free tier text model (CF_ACCOUNT_ID + CF_API_TOKEN)
#             nvidia     = NIM free tier Nemotron text LLM  (NVIDIA_API_KEY)
#             apple      = local Apple Foundation Model server, OpenAI-compatible (no key)
DEFAULT_OCR_PROVIDER = "nvidia"
DEFAULT_OCR_MODEL = "nvidia/nemotron-ocr-v1"
DEFAULT_OCR_ENDPOINT = "https://integrate.api.nvidia.com/v1"
DEFAULT_REVIEW_PROVIDER = "cloudflare"
DEFAULT_CF_MODEL = "@cf/meta/llama-3.1-8b-instruct"
DEFAULT_NVIDIA_TEXT_MODEL = "nvidia/llama-3.1-nemotron-nano-8b-v1"
DEFAULT_APPLE_ENDPOINT = "http://127.0.0.1:8080/v1"
DEFAULT_APPLE_MODEL = "apple-foundation-model"
OCR_PROVIDERS = ("nvidia",)
REVIEW_PROVIDERS = ("cloudflare", "nvidia", "apple")

PROMPT = (
    "You are an archival transcriber. Transcribe ONLY the main printed page in this photo.\n"
    "Ignore mirrored ink bleed-through from the back of the paper and ignore any cut-off text from the facing page at the left or right edges.\n"
    "Keep EVERY printed line break, stanza break (one blank line), and leading indentation verbatim — never merge verse lines into prose.\n"
    "Mark the main poem, chapter, or section title with a leading '# ' (use '### ' for numbered sub-parts like I., II., III. inside a single poem).\n"
    "Skip running headers, footers, and page numbers.\n"
    "Do not correct original spelling. Unreadable words are [illegible].\n"
    "Output only the transcription. No commentary, no code fences."
)

# Text-only confirmation pass: the OCR engine already saw the page; this stage
# only receives the OCR draft as plain text (no image, no vision model) and
# confirms/corrects it so bad OCR output is caught before the EPUB is written.
CONFIRM_PROMPT = (
    "You are a meticulous archival proofreader confirming an OCR draft of a scanned book page.\n"
    "You receive ONLY the OCR text (no image). Output ONLY the confirmed transcription.\n"
    "Rules:\n"
    "- Remove OCR garbage: stray special tokens, mojibake, mirrored/reversed fragments, and bleed-through artifacts from the back of the paper.\n"
    "- Remove page numbers and running headers/footers.\n"
    "- Preserve EVERY printed line break, stanza break (one blank line), and leading indentation verbatim. NEVER merge separate verse lines into prose paragraphs.\n"
    "- Keep true full-width prose paragraphs unwrapped as prose paragraphs.\n"
    "- Mark the main page/poem/section heading with a leading '# ' (use '### ' for numbered sub-parts like I., II., III. inside a single poem).\n"
    "- Preserve exact original spelling (do not modernize archaic or pre-reform spelling). Unreadable words stay [illegible].\n"
    "- Do not invent text that is not plausibly in the draft. If the draft is already clean, output it unchanged.\n"
    "- Output ONLY the confirmed transcription. No commentary, no markdown code fences."
)

CHAPTER_RE = re.compile(
    r"^(?:Chapter|CHAPTER|Cap(?:i|í)tulo|CAP(?:I|Í)TULO|Part|PART|Parte|PARTE|"
    r"Prologue|PROLOGUE|Pr(?:o|ó)logo|PR(?:O|Ó)LOGO|Epilogue|EPILOGUE|Ep(?:i|í)logo|EP(?:I|Í)LOGO|"
    r"Book|BOOK|Livro|LIVRO|Act|ACT|Acto|ACTO|Ato|ATO)"
    r"(?:\s+(?:\d+|[IVXLCDM]+(?:[.\-:\s].*)?|[:\-–—]\s*\S.*))?$"
)
HEADING_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*#*\s*$")
SUBHEADING_RE = re.compile(r"^#{3,6}\s+(.+?)\s*#*\s*$")

_PT = {
    "que", "como", "para", "com", "não", "mais", "uma", "dos", "das",
    "pela", "pelo", "quando", "onde", "também", "está", "porque", "seu", "sua",
}
_EN = {
    "the", "that", "with", "from", "this", "when", "where", "which",
    "their", "there", "about", "after", "before", "because",
}

CSS = """\
body{font-family:Georgia,"Iowan Old Style",Palatino,serif;font-size:1.05em;
line-height:1.6;margin:0 6%;color:#1c1915;background:#fffdf8}
h1{font-size:1.45em;line-height:1.25;margin:0 0 .8em;font-weight:600}
h2{font-size:1.1em;line-height:1.3;margin:1.2em 0 .5em;font-weight:600}
p{margin:0 0 .85em;orphans:2;widows:2}
.poem{margin:0 0 1em;line-height:1.55;hyphens:none;-webkit-hyphens:none}
.part{margin:28% 8%;text-align:center}
.part h1{font-size:1.6em;font-weight:600}
.cover{margin:12% 8%;text-align:left}
.cover h1{font-size:2em;margin:0 0 .4em}
.cover p{font-size:1.05em;font-style:italic}
"""


# ---------------------------------------------------------------------------
# talk
# ---------------------------------------------------------------------------

_LOG_LOCK = threading.Lock()


def say(msg: str) -> None:
    with _LOG_LOCK:
        print(msg, file=sys.stderr, flush=True)


def die(msg: str, code: int = 1) -> None:
    say("alexandria: " + msg)
    raise SystemExit(code)


def shell_quote(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:~@%+=,-]+", value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


# ---------------------------------------------------------------------------
# inputs & image metadata
# ---------------------------------------------------------------------------

_PILLOW_PLUGINS_REGISTERED = False
_ISOBMFF_IMAGE_BRANDS = {
    b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs",
    b"mif1", b"msf1", b"avif", b"avis",
}
_ISOBMFF_VIDEO_BRANDS = {b"qt  ", b"mp41", b"mp42", b"M4V ", b"M4A ", b"M4P "}


class Book:
    def __init__(self, source: Path, kind: str, pages: Optional[List[Path]] = None):
        self.source = source
        self.kind = kind  # images | pdf | epub | text
        self.pages = pages or []

    @property
    def stem(self) -> str:
        return self.source.stem if self.source.is_file() else self.source.name


def _natural(value: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value)]


def _parse_sort(value: str) -> str:
    norm = _SORT_ALIASES.get(value.strip().lower())
    if not norm:
        raise argparse.ArgumentTypeError(
            f"invalid sort '{value}' (choose from {', '.join(SORT_CHOICES)})"
        )
    return norm


def _register_pillow_plugins() -> None:
    global _PILLOW_PLUGINS_REGISTERED
    if _PILLOW_PLUGINS_REGISTERED:
        return
    _PILLOW_PLUGINS_REGISTERED = True
    for mod_name, fn_name in (
        ("pillow_heif", "register_heif_opener"),
        ("pillow_avif", "register_avif_opener"),
    ):
        try:
            mod = __import__(mod_name)
            fn = getattr(mod, fn_name, None)
            if fn:
                fn()
        except Exception:
            pass


def _sniff_image_bytes(head: bytes) -> Optional[str]:
    if len(head) < 4:
        return None
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if head.startswith(b"\x00\x00\x00\x0cjP  \r\n\x87\n") or head.startswith(b"\xff\x4f\xff\x51"):
        return "image/jp2"
    if head.startswith(b"\x00\x00\x00\x0cJXL \r\n\x87\n"):
        return "image/jxl"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        major = head[8:12]
        if major in _ISOBMFF_IMAGE_BRANDS:
            return "image/avif" if major in (b"avif", b"avis") else "image/heic"
        if major not in _ISOBMFF_VIDEO_BRANDS:
            box_end = min(len(head), int.from_bytes(head[:4], "big"))
            for pos in range(16, box_end - 3, 4):
                brand = head[pos:pos + 4]
                if brand in _ISOBMFF_IMAGE_BRANDS:
                    return "image/avif" if brand in (b"avif", b"avis") else "image/heic"
    return None


def _is_image_file(path: Path) -> bool:
    if not path.is_file() or path.name.startswith("."):
        return False
    ext = path.suffix.lower()
    if ext in IMAGE_EXT:
        return True
    if ext in NON_IMAGE_EXT:
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return False
    return _sniff_image_bytes(head) is not None


def _is_pdf_file(path: Path) -> bool:
    if not path.is_file() or path.name.startswith("."):
        return False
    ext = path.suffix.lower()
    if ext == ".pdf":
        return True
    if ext in IMAGE_EXT or ext in NON_IMAGE_EXT or ext == ".epub":
        return False
    try:
        with path.open("rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def _iter_boxes(buf: bytes, start: int = 0, end: Optional[int] = None):
    limit = len(buf) if end is None else end
    pos = start
    while pos + 8 <= limit:
        size, btype = struct.unpack(">I4s", buf[pos:pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > limit:
                break
            size = struct.unpack(">Q", buf[pos + 8:pos + 16])[0]
            hdr = 16
        elif size == 0:
            size = limit - pos
        if size < hdr or pos + size > limit:
            break
        yield btype, pos + hdr, pos + size
        pos += size


def _extract_isobmff_exif(path: Path) -> Optional[bytes]:
    """Read the Exif TIFF payload from a HEIC/HEIF/AVIF file without full decode."""
    try:
        with path.open("rb") as fh:
            pos = 0
            meta_buf = None
            while True:
                head = fh.read(16)
                if len(head) < 8:
                    break
                size, btype = struct.unpack(">I4s", head[:8])
                hdr = 8
                if size == 1:
                    if len(head) < 16:
                        break
                    size = struct.unpack(">Q", head[8:16])[0]
                    hdr = 16
                if btype == b"meta":
                    if size == 0:
                        fh.seek(pos + hdr)
                        meta_buf = fh.read(16 * 1024 * 1024)
                    elif size > hdr and size <= 16 * 1024 * 1024:
                        fh.seek(pos + hdr)
                        meta_buf = fh.read(size - hdr)
                    break
                if size == 0 or size < hdr:
                    break
                pos += size
                fh.seek(pos)

            if not meta_buf or len(meta_buf) < 4:
                return None

            exif_ids = set()
            iloc_data = None
            idat_data = b""
            for btype, start, end in _iter_boxes(meta_buf, 4):
                if btype == b"iinf" and end - start >= 6:
                    ver = meta_buf[start]
                    cnt_sz = 2 if ver == 0 else 4
                    for itype, istart, iend in _iter_boxes(meta_buf, start + 4 + cnt_sz, end):
                        if itype != b"infe" or iend <= istart:
                            continue
                        iver = meta_buf[istart]
                        if iver == 2 and istart + 12 <= iend:
                            iid = struct.unpack(">H", meta_buf[istart + 4:istart + 6])[0]
                            if meta_buf[istart + 8:istart + 12] == b"Exif":
                                exif_ids.add(iid)
                        elif iver == 3 and istart + 14 <= iend:
                            iid = struct.unpack(">I", meta_buf[istart + 4:istart + 8])[0]
                            if meta_buf[istart + 10:istart + 14] == b"Exif":
                                exif_ids.add(iid)
                elif btype == b"iloc":
                    iloc_data = meta_buf[start:end]
                elif btype == b"idat":
                    idat_data = meta_buf[start:end]

            if not exif_ids or not iloc_data or len(iloc_data) < 8:
                return None

            ver = iloc_data[0]
            off_sz = iloc_data[4] >> 4
            len_sz = iloc_data[4] & 0xF
            base_sz = iloc_data[5] >> 4
            idx_sz = (iloc_data[5] & 0xF) if ver in (1, 2) else 0
            cursor = 6
            cnt_sz = 2 if ver < 2 else 4
            if cursor + cnt_sz > len(iloc_data):
                return None
            cnt = int.from_bytes(iloc_data[cursor:cursor + cnt_sz], "big")
            cursor += cnt_sz

            def _u(n: int) -> int:
                nonlocal cursor
                if n == 0:
                    return 0
                val = int.from_bytes(iloc_data[cursor:cursor + n], "big")
                cursor += n
                return val

            for _ in range(cnt):
                iid = _u(2 if ver < 2 else 4)
                cm = _u(2) if ver in (1, 2) else 0
                _u(2)  # data_reference_index
                base_off = _u(base_sz)
                ext_cnt = _u(2)
                parts: List[bytes] = []
                for _ in range(ext_cnt):
                    if idx_sz:
                        _u(idx_sz)
                    ext_off = _u(off_sz)
                    ext_len = _u(len_sz)
                    if iid in exif_ids and ext_len > 0:
                        if cm == 0:
                            fh.seek(base_off + ext_off)
                            parts.append(fh.read(ext_len))
                        elif cm == 1 and idat_data:
                            parts.append(idat_data[base_off + ext_off:base_off + ext_off + ext_len])
                if iid in exif_ids and parts:
                    raw = b"".join(parts)
                    if len(raw) > 4:
                        tiff_off = struct.unpack(">I", raw[:4])[0]
                        payload = raw[4 + tiff_off:]
                        if payload[:4] in (b"II*\x00", b"MM\x00*"):
                            return payload
                        for sig in (b"II*\x00", b"MM\x00*"):
                            idx = raw.find(sig, 4, 32)
                            if idx != -1:
                                return raw[idx:]
    except OSError:
        return None
    return None


def _parse_exif_datetime(
    dt_str: object,
    subsec: object = None,
    offset: object = None,
) -> Optional[float]:
    if isinstance(dt_str, bytes):
        dt_str = dt_str.decode("ascii", "replace")
    if not isinstance(dt_str, str):
        return None
    text = dt_str.strip("\x00 ").strip()
    if not text or text.startswith("0000:00:00"):
        return None

    if "T" in text:
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt.timestamp()
        except ValueError:
            pass

    match = re.match(
        r"^(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(.*)$",
        text,
    )
    if not match:
        return None
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    frac = match.group(7) or ""
    trailing_tz = (match.group(8) or "").strip()

    if subsec is not None and not frac:
        if isinstance(subsec, bytes):
            subsec = subsec.decode("ascii", "replace")
        frac = re.sub(r"\D", "", str(subsec).strip("\x00 "))
    micro = int(frac[:6].ljust(6, "0")) if frac else 0

    tz = None
    tz_raw = trailing_tz
    if not tz_raw and offset is not None:
        if isinstance(offset, bytes):
            offset = offset.decode("ascii", "replace")
        tz_raw = str(offset).strip("\x00 ")
    if tz_raw:
        if tz_raw == "Z":
            tz = timezone.utc
        else:
            om = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", tz_raw)
            if om:
                sign = 1 if om.group(1) == "+" else -1
                delta = timedelta(hours=int(om.group(2)), minutes=int(om.group(3)))
                tz = timezone(sign * delta)
    try:
        dt = datetime(year, month, day, hour, minute, second, micro, tzinfo=tz)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp()
    except ValueError:
        return None


def _exif_date_from_tiff_bytes(tiff: bytes) -> Optional[float]:
    """Minimal pure-Python TIFF EXIF date extractor (fallback when Pillow is absent)."""
    if len(tiff) < 8:
        return None
    if tiff[:4] == b"II*\x00":
        endian = "<"
    elif tiff[:4] == b"MM\x00*":
        endian = ">"
    else:
        return None

    def _read_ifd(offset: int) -> Dict[int, object]:
        tags: Dict[int, object] = {}
        if offset <= 0 or offset + 2 > len(tiff):
            return tags
        count = struct.unpack(endian + "H", tiff[offset:offset + 2])[0]
        for i in range(count):
            pos = offset + 2 + i * 12
            if pos + 12 > len(tiff):
                break
            tag, typ, cnt = struct.unpack(endian + "HHI", tiff[pos:pos + 8])
            val_raw = tiff[pos + 8:pos + 12]
            if typ == 2 and cnt > 0:  # ASCII
                if cnt <= 4:
                    data = val_raw[:cnt]
                else:
                    ptr = struct.unpack(endian + "I", val_raw)[0]
                    if ptr + cnt > len(tiff):
                        continue
                    data = tiff[ptr:ptr + cnt]
                tags[tag] = data.split(b"\x00", 1)[0].decode("ascii", "replace")
            elif typ == 4 and cnt == 1:  # LONG pointer (e.g. ExifIFD)
                tags[tag] = struct.unpack(endian + "I", val_raw)[0]
        return tags

    ifd0_off = struct.unpack(endian + "I", tiff[4:8])[0]
    ifd0 = _read_ifd(ifd0_off)
    exif_off = ifd0.get(0x8769)
    eifd = _read_ifd(exif_off) if isinstance(exif_off, int) else {}
    for dt_val, sub_val, off_val in (
        (eifd.get(36867), eifd.get(37521), eifd.get(36881) or eifd.get(36880)),
        (eifd.get(36868), eifd.get(37522), eifd.get(36882) or eifd.get(36880)),
        (ifd0.get(306), eifd.get(37520) or ifd0.get(37520), eifd.get(36880)),
    ):
        ts = _parse_exif_datetime(dt_val, sub_val, off_val)
        if ts is not None:
            return ts
    return None


def _exif_date_from_pil_exif(exif) -> Optional[float]:
    if not exif:
        return None
    try:
        eifd = exif.get_ifd(0x8769)
    except Exception:
        eifd = {}
    for dt_val, sub_val, off_val in (
        (eifd.get(36867), eifd.get(37521), eifd.get(36881) or eifd.get(36880)),
        (eifd.get(36868), eifd.get(37522), eifd.get(36882) or eifd.get(36880)),
        (exif.get(306), eifd.get(37520) or exif.get(37520), eifd.get(36880)),
    ):
        ts = _parse_exif_datetime(dt_val, sub_val, off_val)
        if ts is not None:
            return ts
    return None


def _extract_xmp_date(path: Path) -> Optional[float]:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(131072)
    except OSError:
        return None
    for pat in (
        rb"<exif:DateTimeOriginal>([^<]+)</exif:DateTimeOriginal>",
        rb'exif:DateTimeOriginal="([^"]+)"',
        rb"<xmp:CreateDate>([^<]+)</xmp:CreateDate>",
        rb'xmp:CreateDate="([^"]+)"',
        rb"<photoshop:DateCreated>([^<]+)</photoshop:DateCreated>",
        rb'photoshop:DateCreated="([^"]+)"',
        rb"<tiff:DateTime>([^<]+)</tiff:DateTime>",
    ):
        m = re.search(pat, chunk)
        if m:
            ts = _parse_exif_datetime(m.group(1).decode("utf-8", "replace"))
            if ts is not None:
                return ts
    return None


def _read_embedded_date(path: Path) -> Optional[float]:
    _register_pillow_plugins()
    try:
        from PIL import Image
        try:
            with Image.open(path) as img:
                ts = _exif_date_from_pil_exif(img.getexif())
                if ts is not None:
                    return ts
        except Exception:
            pass
    except ImportError:
        Image = None  # type: ignore[assignment]

    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return None

    if len(head) >= 8 and head[4:8] == b"ftyp":
        tiff = _extract_isobmff_exif(path)
        if tiff:
            if Image is not None:
                ex = Image.Exif()
                ex.load(tiff)
                ts = _exif_date_from_pil_exif(ex)
                if ts is not None:
                    return ts
            ts = _exif_date_from_tiff_bytes(tiff)
            if ts is not None:
                return ts
    elif head[:4] in (b"II*\x00", b"MM\x00*"):
        try:
            ts = _exif_date_from_tiff_bytes(path.read_bytes()[:262144])
            if ts is not None:
                return ts
        except OSError:
            pass

    return _extract_xmp_date(path)


def _sips_creation_dates(paths: Sequence[Path]) -> Dict[Path, float]:
    sips = shutil.which("sips")
    if not sips or not paths:
        return {}
    result: Dict[Path, float] = {}
    batch_size = 100
    for i in range(0, len(paths), batch_size):
        batch = paths[i:i + batch_size]
        try:
            proc = subprocess.run(
                [sips, "-g", "creation", *(str(p) for p in batch)],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        current: Optional[Path] = None
        by_str = {str(p): p for p in batch}
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if stripped in by_str:
                current = by_str[stripped]
            elif current is not None and stripped.startswith("creation:"):
                val = stripped.split(":", 1)[1].strip()
                ts = _parse_exif_datetime(val)
                if ts is not None:
                    result[current] = ts
    return result


def _fs_timestamp(path: Path) -> float:
    st = path.stat()
    birth = getattr(st, "st_birthtime", 0.0)
    return birth if birth and birth > 0 else st.st_mtime


# ISO-8601 timestamps embedded in filenames, e.g. "File – 2026-11-27T16:10:41.596Z"
# or "IMG_20261127_160151.jpg". Used as a tie-breaker/fallback alongside EXIF dates.
_FILENAME_TS_RE = re.compile(
    r"(\d{4})[-.]?(\d{2})[-.]?(\d{2})[T _-]?(\d{2})(?:[:.]?(\d{2}))?(?:[:.]?(\d{2}))?(?:[.,](\d{1,6}))?\s*(Z|[+-]\d{2}:?\d{2})?"
)


def _filename_timestamp(path: Path) -> Optional[float]:
    m = _FILENAME_TS_RE.search(path.name)
    if not m:
        return None
    year, month, day, hour = (int(m.group(i)) for i in range(1, 5))
    minute = int(m.group(5) or 0)
    second = int(m.group(6) or 0)
    frac = (m.group(7) or "")[:6].ljust(6, "0")
    micro = int(frac) if frac else 0
    tz_raw = (m.group(8) or "").strip()
    tz = None
    if tz_raw == "Z":
        tz = timezone.utc
    elif tz_raw:
        om = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", tz_raw)
        if om and int(om.group(2)) < 24 and int(om.group(3)) < 60:
            sign = 1 if om.group(1) == "+" else -1
            tz = timezone(sign * timedelta(hours=int(om.group(2)), minutes=int(om.group(3))))
    try:
        dt = datetime(year, month, day, hour, minute, second, micro, tzinfo=tz)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp()
    except ValueError:
        return None


def _file_sha1(path: Path) -> str:
    import hashlib
    h = hashlib.sha1()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _page_sort_key(p: Path, dates: Dict[Path, float], fname: Dict[Path, float]) -> Tuple:
    """Truthful page order: EXIF date taken (with sub-second) first, then any
    timestamp encoded in the filename, then natural filename as final tie-break."""
    embedded = dates.get(p)
    named = fname.get(p)
    primary = embedded if embedded is not None else (named if named is not None else _fs_timestamp(p))
    return (primary, named if named is not None else 0.0, _natural(p.name), str(p))


def sort_pages(pages: Sequence[Path], *, sort: str = "date", reverse: bool = False) -> List[Path]:
    items = list(pages)
    if len(items) <= 1:
        return items
    if sort == "input":
        return list(reversed(items)) if reverse else items
    if sort == "name":
        ordered = sorted(items, key=lambda p: (_natural(p.name), str(p)))
        return list(reversed(ordered)) if reverse else ordered
    if sort == "mtime":
        ordered = sorted(items, key=lambda p: (p.stat().st_mtime, _natural(p.name), str(p)))
        return list(reversed(ordered)) if reverse else ordered

    # Default ("date"): embedded metadata date taken -> sips creation -> filename ts -> fs time
    dates: Dict[Path, float] = {}
    missing: List[Path] = []
    for p in items:
        ts = _read_embedded_date(p)
        if ts is not None:
            dates[p] = ts
        else:
            missing.append(p)
    if missing:
        dates.update(_sips_creation_dates(missing))
    fname = {p: ts for p in items if (ts := _filename_timestamp(p)) is not None}
    ordered = sorted(items, key=lambda p: _page_sort_key(p, dates, fname))
    return list(reversed(ordered)) if reverse else ordered


def _images_in(directory: Path, *, sort: str = "date", reverse: bool = False) -> List[Path]:
    files = [p for p in directory.iterdir() if _is_image_file(p)]
    return sort_pages(files, sort=sort, reverse=reverse)


def _collect_tree_images(directory: Path) -> List[Path]:
    """All images under directory (recursive), deduplicated so the same photo
    exported twice (e.g. loose full-res 'File – <ts>' copies plus downscaled
    'Fotos/*.jpeg' copies) is kept once. Dedup key: EXIF date-taken with
    sub-second precision when present, else content hash. When duplicates are
    found, the larger (higher-resolution) file wins."""
    found: List[Path] = []
    for p in sorted(directory.rglob("*"), key=lambda p: _natural(str(p.relative_to(directory)))):
        if p.is_file() and not p.name.startswith(".") and _is_image_file(p):
            found.append(p)
    seen: Dict[Tuple, Path] = {}
    for p in found:
        ts = _read_embedded_date(p)
        if ts is not None:
            key = ("ts", round(ts, 3))
        else:
            key = ("sha1", _file_sha1(p))
        if key in seen:
            if p.stat().st_size > seen[key].stat().st_size:
                seen[key] = p
            continue
        seen[key] = p
    return sorted(seen.values(), key=lambda p: _natural(str(p.relative_to(directory))))


def _discover_directory(path: Path, *, sort: str = "date", reverse: bool = False) -> List[Book]:
    loose = _images_in(path, sort=sort, reverse=reverse)
    if loose:
        # One book per folder: merge loose images with images in subfolders
        # (dedup by content), so a scan exported to both places is not doubled.
        tree = _collect_tree_images(path)
        pages = sort_pages(tree, sort=sort, reverse=reverse)
        if len(pages) != len(loose):
            say(f"  note: {path.name}: merged {len(loose)} top-level with subfolder scans "
                f"-> {len(pages)} unique pages")
        return [Book(path, "images", pages)]
    # No loose images: a folder of folders is one book per child folder.
    books: List[Book] = []
    children = sorted(path.iterdir(), key=lambda p: _natural(p.name))
    for child in children:
        if child.name.startswith("."):
            continue
        if child.is_dir():
            tree = _collect_tree_images(child)
            if tree:
                books.append(Book(child, "images", sort_pages(tree, sort=sort, reverse=reverse)))
        elif child.is_file():
            ext = child.suffix.lower()
            if _is_pdf_file(child) or ext == ".epub" or ext in TEXT_EXT:
                books.append(_book_file(child, sort=sort, reverse=reverse))
    if not books:
        die(f"no images, pdf, epub, or text in {path}")
    return books


def discover(path: Path, *, sort: str = "date", reverse: bool = False) -> List[Book]:
    return discover_inputs([str(path)], sort=sort, reverse=reverse)


def discover_inputs(raw_inputs: Sequence[str], *, sort: str = "date", reverse: bool = False) -> List[Book]:
    expanded_paths: List[Tuple[Path, bool]] = []
    for raw in raw_inputs:
        expanded = os.path.expanduser(raw)
        candidate = Path(expanded)
        if candidate.exists():
            expanded_paths.append((candidate.resolve(), False))
        elif glob.has_magic(expanded):
            matches = glob.glob(expanded, recursive="**" in expanded)
            if not matches:
                die(f"not found: {raw}")
            for match in sorted(matches, key=lambda m: _natural(Path(m).name)):
                expanded_paths.append((Path(match).resolve(), True))
        else:
            die(f"not found: {candidate.resolve()}")

    deduped: List[Tuple[Path, bool]] = []
    seen_paths = set()
    for path, from_glob in expanded_paths:
        if path in seen_paths:
            continue
        seen_paths.add(path)
        deduped.append((path, from_glob))

    books: List[Book] = []
    loose_images: List[Path] = []
    for path, from_glob in deduped:
        if path.is_dir():
            books.extend(_discover_directory(path, sort=sort, reverse=reverse))
        elif _is_image_file(path):
            loose_images.append(path)
        elif path.suffix.lower() in SIDECAR_EXT or (
            from_glob and not _is_pdf_file(path) and path.suffix.lower() not in TEXT_EXT
            and path.suffix.lower() != ".epub"
        ):
            continue
        else:
            books.append(_book_file(path, sort=sort, reverse=reverse))

    if loose_images:
        ordered = sort_pages(loose_images, sort=sort, reverse=reverse)
        parents = {p.parent for p in ordered}
        if len(parents) == 1:
            source = ordered[0].parent
        else:
            common = Path(os.path.commonpath([str(p.parent) for p in ordered]))
            source = common if common not in (Path("/"), Path.home()) else ordered[0].parent
        books.append(Book(source, "images", ordered))

    if not books:
        die("no images, pdf, epub, or text found")
    return books


def _book_file(path: Path, *, sort: str = "date", reverse: bool = False) -> Book:
    if _is_image_file(path):
        return Book(path.parent, "images", sort_pages([path], sort=sort, reverse=reverse))
    if _is_pdf_file(path):
        return Book(path, "pdf")
    ext = path.suffix.lower()
    if ext == ".epub":
        return Book(path, "epub")
    if ext in TEXT_EXT:
        return Book(path, "text")
    die(f"unsupported file: {path.name}")
    raise AssertionError


def needs_model(books: Sequence[Book], ocr: str) -> bool:
    """Images always need a model. PDFs decide after the text layer is read."""
    if ocr == "vision":
        return True
    return any(b.kind == "images" for b in books)


# ---------------------------------------------------------------------------
# model
# ---------------------------------------------------------------------------

def _encode_pil_jpeg(image, max_side: int) -> Tuple[str, str]:
    from PIL import Image, ImageOps
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.split()[-1])
        image = canvas
    elif image.mode != "RGB":
        image = image.convert("RGB")
    w, h = image.size
    long_side = max(w, h)
    if long_side > max_side:
        scale = max_side / float(long_side)
        image = image.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


def _convert_via_cli(raw: Optional[bytes], max_side: int, source_path: Optional[Path]) -> Optional[bytes]:
    sips = shutil.which("sips")
    magick = shutil.which("magick") or shutil.which("convert")
    ffmpeg = shutil.which("ffmpeg")
    if not (sips or magick or ffmpeg):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        if source_path is not None and source_path.exists():
            in_path = source_path
        elif raw is not None:
            in_path = tmp_dir / "input.img"
            in_path.write_bytes(raw)
        else:
            return None
        out_path = tmp_dir / "out.jpg"
        cmds: List[List[str]] = []
        if sips:
            cmds.append([sips, "-s", "format", "jpeg", "-s", "formatOptions", "90",
                         str(in_path), "--out", str(out_path)])
        if magick:
            cmds.append([magick, str(in_path), "-auto-orient", "-resize", f"{max_side}x{max_side}>",
                         "-quality", "90", str(out_path)])
        if ffmpeg:
            cmds.append([ffmpeg, "-y", "-i", str(in_path), "-frames:v", "1", str(out_path)])
        for cmd in cmds:
            try:
                res = subprocess.run(cmd, capture_output=True, timeout=60)
                if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                    return out_path.read_bytes()
            except (OSError, subprocess.SubprocessError):
                continue
    return None


def _jpeg_b64(raw: Optional[bytes], max_side: int, source_path: Optional[Path] = None) -> Tuple[str, str]:
    """Return (base64, mime), applying EXIF rotation and converting HEIC/RAW/etc. to JPEG."""
    _register_pillow_plugins()
    try:
        from PIL import Image
    except ImportError:
        Image = None  # type: ignore[assignment]

    if Image is not None:
        try:
            opened = Image.open(source_path) if (raw is None and source_path is not None) else Image.open(io.BytesIO(raw))
            with opened as image:
                return _encode_pil_jpeg(image, max_side)
        except Exception:
            converted = _convert_via_cli(raw, max_side, source_path)
            if converted:
                with Image.open(io.BytesIO(converted)) as image:
                    return _encode_pil_jpeg(image, max_side)
            label = source_path.name if source_path else "image"
            die(f"cannot decode {label}; install pillow-heif or run on macOS with sips")

    converted = _convert_via_cli(raw, max_side, source_path)
    if converted:
        return base64.b64encode(converted).decode("ascii"), "image/jpeg"

    if raw is None and source_path is not None:
        raw = source_path.read_bytes()
    assert raw is not None
    mime = _sniff_image_bytes(raw[:64])
    if mime in ("image/jpeg", "image/png", "image/webp", "image/gif"):
        return base64.b64encode(raw).decode("ascii"), mime
    label = source_path.name if source_path else (mime or "image")
    die(f"cannot decode {label} without Pillow or sips/magick")
    raise AssertionError


def _http_json(url: str, payload: dict, key: str, timeout: float) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, json.dumps(payload).encode(), headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8"))


def _choice_text(data: dict) -> str:
    choices = data.get("choices") or []
    if not choices:
        raise ValueError("no choices in response")
    content = choices[0].get("message", {}).get("content", "")
    if isinstance(content, list):
        content = "\n".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    if not isinstance(content, str):
        raise ValueError("non-text response")
    return content


def _chat_text(
    *,
    model: str,
    endpoint: str,
    key: str,
    timeout: float,
    system_prompt: str,
    user_text: str,
) -> str:
    """Plain text-only chat completion (OpenAI-compatible /v1). No image is ever sent."""
    url = endpoint.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 8192,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
    }
    return _choice_text(_http_json(url, payload, key, timeout))


def _ocr_nvidia(
    b64: str,
    mime: str,
    *,
    model: str,
    endpoint: str,
    key: str,
    timeout: float,
) -> str:
    """Dedicated cloud OCR on the NVIDIA NIM free API tier (Nemotron-OCR).
    This is an OCR model, not a general vision LLM."""
    url = endpoint.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 8192,
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": "Transcribe this page."},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]},
        ],
    }
    return _choice_text(_http_json(url, payload, key, timeout))


_OCR_PROVIDERS = {
    "nvidia": _ocr_nvidia,
}


def transcribe(image: Optional[bytes], *, ocr_provider: str, model: str, endpoint: str, key: str,
               timeout: float, max_side: int, fallback: str,
               source_path: Optional[Path] = None,
               encoded: Optional[Tuple[str, str]] = None) -> str:
    b64, mime = encoded if encoded is not None else _jpeg_b64(image, max_side, source_path=source_path)
    fn = _OCR_PROVIDERS.get(ocr_provider)
    if fn is None:
        die(f"unknown OCR provider '{ocr_provider}' (choose from {', '.join(OCR_PROVIDERS)})")
    last = ""
    models = [model] + ([fallback] if fallback and fallback != model else [])
    for name in models:
        try:
            text = fn(b64, mime, model=name, endpoint=endpoint, key=key, timeout=timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            die(f"OCR endpoint unreachable ({reason})")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            if exc.code in (401, 403):
                die(f"OCR endpoint rejected the key (HTTP {exc.code})")
            last = f"HTTP {exc.code} {body}"
            say(f"    {name} failed: {last}")
            continue
        except ValueError as exc:
            last = str(exc)
            say(f"    {name} failed: {last}")
            continue
        cleaned = _clean_model_text(text)
        if cleaned:
            if name != model:
                say(f"    used fallback {name}")
            return cleaned
        last = "empty transcription"
        say(f"    {name} returned nothing")
    say(f"    giving up on this page ({last or 'empty'})")
    return ""


def _review_endpoint_for(provider: str, endpoint: str) -> str:
    if provider == "cloudflare":
        account = _env("CF_ACCOUNT_ID") or _env("CLOUDFLARE_ACCOUNT_ID") or ""
        if not endpoint:
            if not account:
                die("cloudflare review provider needs CF_ACCOUNT_ID (and CF_API_TOKEN)", 2)
            endpoint = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1"
        return endpoint
    return endpoint


def confirm_page(
    draft: str,
    *,
    provider: str,
    model: str,
    endpoint: str,
    key: str,
    timeout: float,
) -> str:
    """Final text-only confirmation of an OCR draft by an outside LLM.
    No image is sent; the confirmer sees only the OCR text."""
    if not draft.strip():
        return draft
    endpoint = _review_endpoint_for(provider, endpoint)
    user_text = f"Confirm and correct this OCR draft of a book page:\n\n{draft}"
    try:
        text = _chat_text(
            model=model, endpoint=endpoint, key=key, timeout=timeout,
            system_prompt=CONFIRM_PROMPT, user_text=user_text,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        say(f"    confirm endpoint unreachable ({reason}); keeping OCR draft")
        return draft
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        say(f"    confirm {model} failed: HTTP {exc.code} {body}; keeping OCR draft")
        return draft
    except ValueError as exc:
        say(f"    confirm {model} failed: {exc}; keeping OCR draft")
        return draft
    cleaned = _clean_model_text(text)
    if not cleaned:
        return draft
    if cleaned != draft:
        say(f"    confirm ({provider}/{model}) corrected the draft")
    return cleaned


_SURYA_SKIP_BLOCKS = {"page-header", "page-footer"}
_SURYA_HEADING_BLOCKS = {"section-header", "title", "document-title"}
_SURYA_BLOCK_NAMES = (
    "Text", "Text-Inline-Math", "Section-Header", "Title", "Document-Title",
    "Page-Header", "Page-Footer", "List-Group", "List-Item", "Table",
    "Caption", "Footnote", "Equation", "Formula", "Picture", "Figure",
    "Form", "Handwriting", "Code-Block", "Complex-Block", "Table-of-Contents",
)
_SURYA_BLOCK_RE = re.compile(
    r"<\|(" + "|".join(_SURYA_BLOCK_NAMES) + r")\|>",
    re.IGNORECASE,
)
_SPECIAL_TOKEN_RE = re.compile(r"<\|[^|>\n]{1,40}[|!]>")
_HTML_BLOCK_RE = re.compile(r"<(?:p|h[1-6]|br|div|ol|ul|li|table|tr|td|th)\b", re.IGNORECASE)


class _HTMLToText(HTMLParser):
    """Convert OCR HTML snippets (e.g. Surya/Chandra) to clean markdown-like text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.in_heading = 0
        self.in_table = 0
        self.row_cells = 0
        self.italic = 0
        self.bold = 0

    def _emit_inline_close(self) -> None:
        if self.italic:
            self.parts.append("*")
        if self.bold:
            self.parts.append("**")

    def _emit_inline_open(self) -> None:
        if self.bold:
            self.parts.append("**")
        if self.italic:
            self.parts.append("*")

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in ("h1", "h2", "h3", "h4"):
            self.in_heading = 1 if tag == "h1" else 2
            self.parts.append("\n\n" + ("# " if tag == "h1" else "## "))
        elif tag in ("p", "div", "section"):
            self.parts.append("\n\n")
        elif tag == "br":
            if self.in_heading or self.in_table:
                self.parts.append(" ")
            else:
                self._emit_inline_close()
                self.parts.append("\n")
                self._emit_inline_open()
        elif tag in ("li", "tr"):
            self.parts.append("\n")
            if tag == "tr":
                self.row_cells = 0
        elif tag == "table":
            self.in_table += 1
            self.parts.append("\n\n")
        elif tag in ("td", "th"):
            if self.row_cells > 0:
                self.parts.append("  —  ")
            self.row_cells += 1
        elif tag in ("i", "em") and not self.in_heading:
            self.italic += 1
            if self.italic == 1:
                self.parts.append("*")
        elif tag in ("b", "strong") and not self.in_heading:
            self.bold += 1
            if self.bold == 1:
                self.parts.append("**")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("h1", "h2", "h3", "h4"):
            self.in_heading = 0
            self.parts.append("\n\n")
        elif tag in ("p", "div", "section"):
            self.parts.append("\n\n")
        elif tag == "table":
            self.in_table = max(0, self.in_table - 1)
            self.parts.append("\n\n")
        elif tag in ("i", "em") and not self.in_heading:
            if self.italic == 1:
                self.parts.append("*")
            self.italic = max(0, self.italic - 1)
        elif tag in ("b", "strong") and not self.in_heading:
            if self.bold == 1:
                self.parts.append("**")
            self.bold = max(0, self.bold - 1)

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_to_text(snippet: str) -> str:
    parser_obj = _HTMLToText()
    parser_obj.feed(snippet)
    parser_obj.close()
    raw = "".join(parser_obj.parts)
    lines = []
    for line in raw.splitlines():
        cleaned = re.sub(r"(?:\s+—\s+)+$", "", line)
        cleaned = re.sub(r"^(?:\s*—\s+)+", "", cleaned)
        cleaned = re.sub(r"\*{2,}\s*\*{2,}", "", cleaned)
        cleaned = re.sub(r"(?<!\*)\*\s*\*(?!\*)", "", cleaned)
        lines.append(cleaned.rstrip())
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_SURYA_BBOX_RE = re.compile(r"^\s*<\|(\d+)\|><\|(\d+)\|><\|(\d+)\|><\|(\d+)\|>")
_ROMAN_SUBPART_RE = re.compile(r"^[IVXLCDM]+\.?$")


def _parse_surya_layout(text: str) -> str:
    matches = list(_SURYA_BLOCK_RE.finditer(text))
    if not matches:
        return text
    entries: List[Tuple[str, Optional[Tuple[int, int, int, int]], str]] = []
    has_main_heading = False
    for idx, m in enumerate(matches):
        block_type = m.group(1).lower()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        if block_type in _SURYA_SKIP_BLOCKS:
            continue
        raw_seg = text[start:end]
        bbox: Optional[Tuple[int, int, int, int]] = None
        bm = _SURYA_BBOX_RE.match(raw_seg)
        if bm:
            bbox = tuple(int(bm.group(i)) for i in range(1, 5))  # type: ignore[assignment]
            # Skip clipped facing-page text pinned to the extreme left/right margin.
            x1, _, x2, _ = bbox
            if (x1 >= 880 and x2 >= 990) or (x2 <= 120 and x1 <= 10):
                continue
        body = _SPECIAL_TOKEN_RE.sub("", raw_seg).strip()
        if not body:
            continue
        if block_type in _SURYA_HEADING_BLOCKS:
            heading_text = _html_to_text(body)
            heading_text = re.sub(r"^#{1,3}\s+", "", heading_text)
            heading_text = re.sub(r"\s+", " ", heading_text).strip()
            if not heading_text:
                continue
            if has_main_heading and _ROMAN_SUBPART_RE.fullmatch(heading_text):
                prefix = "### "
            else:
                prefix = "# " if re.search(r"<h1\b", body, re.IGNORECASE) else "## "
                has_main_heading = True
            entries.append(("heading", bbox, prefix + heading_text))
        else:
            converted = _html_to_text(body)
            if converted:
                entries.append(("text", bbox, converted))

    out: List[str] = []
    prev_kind = ""
    prev_bbox: Optional[Tuple[int, int, int, int]] = None
    for kind, bbox, content in entries:
        # Join adjacent single-line text boxes with a single newline instead of a stanza gap.
        if (
            out
            and kind == "text"
            and prev_kind == "text"
            and "\n" not in content
            and bbox is not None
            and prev_bbox is not None
            and abs(bbox[0] - prev_bbox[0]) <= 25
            and -12 <= (bbox[1] - prev_bbox[3]) <= 12
        ):
            out[-1] = out[-1] + "\n" + content
        else:
            out.append(content)
        prev_kind = kind
        prev_bbox = bbox
    return "\n\n".join(out).strip()


def _clean_model_text(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```[a-zA-Z0-9]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    text = text.strip()
    if _SURYA_BLOCK_RE.search(text):
        return _parse_surya_layout(text)
    text = _SPECIAL_TOKEN_RE.sub("", text).strip()
    if _HTML_BLOCK_RE.search(text):
        return _html_to_text(text)
    return text


# ---------------------------------------------------------------------------
# read a book into plain text
# ---------------------------------------------------------------------------

def read_book(book: Book, *, ocr: str, ocr_provider: str, model: str, endpoint: str, key: str,
              timeout: float, dpi: int, max_side: int, fallback: str,
              workers: int = 4, review_provider: str = "", review_model: str = "",
              review_endpoint: str = "", review_key: str = "") -> str:
    if book.kind == "text":
        return _read_text_file(book.source)
    if book.kind == "epub":
        return _read_epub(book.source)
    if book.kind == "images":
        return _read_images(book.pages, workers=workers, review_provider=review_provider,
                            review_model=review_model, review_endpoint=review_endpoint,
                            review_key=review_key, ocr_provider=ocr_provider, model=model,
                            endpoint=endpoint, key=key, timeout=timeout, max_side=max_side,
                            fallback=fallback)
    if book.kind == "pdf":
        return _read_pdf(book.source, ocr=ocr, dpi=dpi, workers=workers,
                         review_provider=review_provider, review_model=review_model,
                         review_endpoint=review_endpoint, review_key=review_key,
                         ocr_provider=ocr_provider, model=model, endpoint=endpoint,
                         key=key, timeout=timeout, max_side=max_side, fallback=fallback)
    die(f"unknown input kind {book.kind}")
    return ""


def _read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _run_parallel(
    total: int,
    max_workers: int,
    labels: Sequence[str],
    fn,
) -> List[str]:
    results: List[str] = [""] * total
    if max_workers == 1:
        for idx in range(total):
            say(f"  {idx + 1}/{total}  {labels[idx]}")
            results[idx] = fn(idx)
        return results
    done = 0
    executor = ThreadPoolExecutor(max_workers=max_workers)
    try:
        future_map = {executor.submit(fn, idx): idx for idx in range(total)}
        for fut in as_completed(future_map):
            idx = future_map[fut]
            results[idx] = fut.result()
            done += 1
            say(f"  {done}/{total}  [{idx + 1}] {labels[idx]}")
    except BaseException:
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
    return results


def _transcribe_items(
    items: Sequence[Tuple[str, Optional[bytes], Optional[Path]]],
    *,
    workers: int = 4,
    review_provider: str = "",
    review_model: str = "",
    review_endpoint: str = "",
    review_key: str = "",
    **ocr,
) -> str:
    total = len(items)
    if total == 0:
        die("OCR returned no pages")
    _register_pillow_plugins()
    max_workers = max(1, min(workers, total))
    labels = [label for label, _, _ in items]

    def _ocr_one(idx: int) -> str:
        _, raw, path = items[idx]
        return transcribe(raw, source_path=path, **ocr)

    if max_workers > 1:
        say(f"  OCR ({ocr.get('ocr_provider', '')}/{ocr.get('model', '')})  {max_workers} workers  {total} pages")
    chunks = _run_parallel(total, max_workers, labels, _ocr_one)

    if review_provider:
        say(f"  confirm ({review_provider}/{review_model})  {max_workers} workers  {total} pages")

        def _confirm_one(idx: int) -> str:
            return confirm_page(
                chunks[idx],
                provider=review_provider,
                model=review_model,
                endpoint=review_endpoint,
                key=review_key,
                timeout=ocr.get("timeout", 180),
            )

        chunks = _run_parallel(total, max_workers, labels, _confirm_one)

    for idx, chunk in enumerate(chunks):
        if not chunk.strip():
            say(f"  warning: page {idx + 1}/{total} ({labels[idx]}) produced no text")

    text = "\n\n".join(c for c in chunks if c.strip())
    if not text.strip():
        die("OCR returned no text")
    return text


def _read_images(pages: Sequence[Path], *, workers: int = 4,
                 review_provider: str = "", review_model: str = "",
                 review_endpoint: str = "", review_key: str = "", **ocr) -> str:
    items = [(page.name, None, page) for page in pages]
    return _transcribe_items(items, workers=workers, review_provider=review_provider,
                             review_model=review_model, review_endpoint=review_endpoint,
                             review_key=review_key, **ocr)


def _read_pdf(path: Path, *, ocr: str, dpi: int, workers: int = 4,
              review_provider: str = "", review_model: str = "",
              review_endpoint: str = "", review_key: str = "", **vision) -> str:
    try:
        import fitz
    except ImportError:
        die("PDF needs PyMuPDF: pip install pymupdf")
    doc = fitz.open(str(path))
    try:
        layers = [(page.get_text("text") or "") for page in doc]
        chars = sum(len(t.strip()) for t in layers)
        rich = sum(1 for t in layers if len(t.strip()) > 40)
        use_text = ocr == "text" or (
            ocr == "auto" and layers and rich >= max(1, len(layers) // 2) and chars / len(layers) > 40
        )
        if use_text:
            say(f"  text layer  {len(layers)} pages")
            text = "\n\n".join(t.strip() for t in layers if t.strip())
            if text.strip():
                return text
            if ocr == "text":
                die("PDF text layer is empty (drop --ocr text to use the model)")
        if not vision.get("model") or not vision.get("endpoint"):
            die("this PDF has no text layer; pass --ocr-model and --ocr-endpoint")
        # Render PDF pages sequentially (PyMuPDF doc is not thread-safe), then OCR in parallel.
        rendered: List[Tuple[str, Optional[bytes], Optional[Path]]] = []
        for index, page in enumerate(doc, start=1):
            raw = page.get_pixmap(dpi=dpi).tobytes("png")
            rendered.append((f"page {index}", raw, None))
        return _transcribe_items(rendered, workers=workers,
                                 review_provider=vision.get("review_provider", ""),
                                 review_model=vision.get("review_model", ""),
                                 review_endpoint=vision.get("review_endpoint", ""),
                                 review_key=vision.get("review_key", ""),
                                 **{k: v for k, v in vision.items()
                                    if k not in ("review_provider", "review_model",
                                                 "review_endpoint", "review_key")})
    finally:
        doc.close()


class _XHTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style", "head", "title"):
            self.skip += 1
        elif tag in ("h1", "h2", "h3", "p", "div", "section", "br", "li"):
            self.parts.append("\n" if tag in ("br", "li") else "\n\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "head", "title"):
            self.skip = max(0, self.skip - 1)
        elif tag in ("h1", "h2", "h3", "p"):
            self.parts.append("\n\n")

    def handle_data(self, data):
        if self.skip == 0:
            self.parts.append(data)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _read_epub(path: Path) -> str:
    texts: List[str] = []
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        opf = None
        if "META-INF/container.xml" in names:
            root = ET.fromstring(zf.read("META-INF/container.xml"))
            for el in root.iter():
                if _local(el.tag) == "rootfile":
                    opf = el.get("full-path")
                    break
        hrefs: List[str] = []
        if opf and opf in names:
            base = str(Path(opf).parent)
            tree = ET.fromstring(zf.read(opf))
            manifest: Dict[str, str] = {}
            spine: List[str] = []
            skip = set()
            for el in tree.iter():
                name = _local(el.tag)
                if name == "item":
                    item_id, href = el.get("id") or "", el.get("href") or ""
                    props = (el.get("properties") or "").lower()
                    if href:
                        manifest[item_id] = href
                    if any(token in (item_id + " " + props).lower() for token in ("nav", "cover", "toc")):
                        skip.add(item_id)
                elif name == "itemref" and el.get("idref"):
                    spine.append(el.get("idref") or "")
            for ref in spine:
                if ref in skip or ref not in manifest:
                    continue
                href = manifest[ref]
                full = href if base in ("", ".") else str(Path(base) / href)
                if full not in names:
                    match = [n for n in names if n.endswith(href)]
                    full = match[0] if match else full
                if full in names:
                    hrefs.append(full)
        if not hrefs:
            hrefs = sorted(n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")))
        for name in hrefs:
            parser = _XHTMLText()
            parser.feed(zf.read(name).decode("utf-8", "replace"))
            text = re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()
            if text:
                texts.append(text)
    joined = "\n\n".join(texts).strip()
    if not joined:
        die(f"no text in {path.name}")
    return joined


# ---------------------------------------------------------------------------
# shape the text
# ---------------------------------------------------------------------------

def detect_poetry(text: str) -> bool:
    lines = [line for line in text.splitlines() if line.strip() and not SUBHEADING_RE.match(line.strip())]
    if len(lines) < 2:
        return False
    sample = lines[:400]
    avg = sum(len(line) for line in sample) / len(sample)
    short = sum(1 for line in sample if len(line.strip()) < 65) / len(sample)
    blocks = [b for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    multiline_verse = 0
    for block in blocks:
        blines = [ln for ln in block.splitlines() if ln.strip() and not SUBHEADING_RE.match(ln.strip())]
        if len(blines) >= 2 and sum(len(ln.strip()) for ln in blines) / len(blines) < 62:
            multiline_verse += 1
    if multiline_verse >= 1 and avg < 68:
        return True
    indented = sum(1 for line in sample if line[:1] in (" ", "\t"))
    if indented >= 1 and avg < 68:
        return True
    return len(lines) >= 6 and avg < 62 and short > 0.6


def detect_language(text: str) -> str:
    words = re.findall(r"[A-Za-zÀ-ÿ]+", text[:20000].lower())
    if not words:
        return "en"
    pt = sum(1 for w in words if w in _PT)
    en = sum(1 for w in words if w in _EN)
    return "pt" if pt > en else "en"


def _heading(line: str) -> Optional[str]:
    stripped = line.strip()
    if not stripped or len(stripped) > 140:
        return None
    match = HEADING_RE.match(stripped)
    if match:
        return match.group(2).strip() or None
    if CHAPTER_RE.match(stripped):
        return stripped
    return None


def split_chapters(text: str) -> List[Tuple[str, str]]:
    chapters: List[Tuple[str, List[str]]] = []
    title = ""
    buf: List[str] = []

    def flush():
        nonlocal title, buf
        body = "\n".join(buf).strip("\n")
        if title or body.strip():
            chapters.append((title, buf))
        title, buf = "", []

    for line in text.splitlines():
        found = _heading(line)
        if found:
            flush()
            title = found
        else:
            buf.append(line)
    flush()
    if not chapters:
        return [("", text.strip())]
    return [("" if not t else t, "\n".join(lines).strip("\n")) for t, lines in chapters]


def _dehyphenate(text: str) -> str:
    text = text.replace("\u00ad", "")
    return re.sub(r"(\w)-[ \t]*\r?\n[ \t]*(\w)", r"\1\2", text)


def _inline(escaped: str) -> str:
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    return re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<em>\1</em>", escaped)


def poetry_html(text: str) -> str:
    if not text.strip():
        return ""
    blocks = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = []
        for raw in block.splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            sub = SUBHEADING_RE.match(stripped)
            if sub:
                if lines:
                    blocks.append('<p class="poem">' + "<br/>\n".join(lines) + "</p>")
                    lines = []
                blocks.append(f"<h2>{_inline(html.escape(sub.group(1).strip()))}</h2>")
                continue
            indent = len(raw) - len(raw.lstrip(" \t"))
            lines.append("&nbsp;" * min(indent, 24) + _inline(html.escape(stripped)))
        if lines:
            blocks.append('<p class="poem">' + "<br/>\n".join(lines) + "</p>")
    return "\n".join(blocks)


def prose_html(text: str) -> str:
    if not text.strip():
        return ""
    blocks = []
    for block in re.split(r"\n\s*\n", _dehyphenate(text)):
        stripped = block.strip()
        if not stripped:
            continue
        sub = SUBHEADING_RE.match(stripped)
        if sub:
            blocks.append(f"<h2>{_inline(html.escape(sub.group(1).strip()))}</h2>")
            continue
        collapsed = re.sub(r"[ \t]*\n[ \t]*", " ", block)
        collapsed = re.sub(r"[ \t]+", " ", collapsed).strip()
        if collapsed:
            blocks.append("<p>" + _inline(html.escape(collapsed)) + "</p>")
    return "\n".join(blocks)


def to_chapters(text: str, mode: str, book_title: str) -> Tuple[List[Dict[str, object]], str]:
    raw = split_chapters(text)
    chapters: List[Dict[str, object]] = []
    poetry_count = 0
    prose_count = 0
    for index, (title, body) in enumerate(raw):
        untitled = not title
        if untitled:
            title = book_title if len(raw) == 1 else (
                "Front Matter" if index == 0 else f"Chapter {index + 1}"
            )
        if not body.strip():
            html_body = ""
            is_part = True
        else:
            is_part = False
            ch_mode = ("poetry" if detect_poetry(body) else "prose") if mode == "auto" else mode
            if ch_mode == "poetry":
                poetry_count += 1
                html_body = poetry_html(body)
            else:
                prose_count += 1
                html_body = prose_html(body)
        chapters.append({
            "title": title,
            "html_body": html_body,
            "is_part": is_part,
            "show_heading": not (untitled and len(raw) > 1 and index == 0),
        })
    if mode != "auto":
        effective = mode
    elif poetry_count and prose_count:
        effective = "mixed"
    elif poetry_count:
        effective = "poetry"
    else:
        effective = "prose"
    return chapters, effective


def title_author(stem: str) -> Tuple[str, str]:
    text = unicodedata.normalize("NFC", stem)
    text = re.sub(r"\s+", " ", text.replace("_", " ")).strip()
    # Strip scan-export markers like "(IMG): " prefix and " (IMG)" suffix
    text = re.sub(r"^\(IMG\)\s*[:\-]?\s*", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"\s*\(IMG\)\s*$", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^\d{1,4}[.)\s\-]+", "", text).strip()
    if " - " in text:
        author, title = text.split(" - ", 1)
        if author.strip() and title.strip():
            return title.strip(), author.strip()
    return text or "Untitled", ""


# ---------------------------------------------------------------------------
# epub
# ---------------------------------------------------------------------------

def _xhtml(lang: str, title: str, body: str) -> str:
    lang = xml_escape(lang or "en")
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" '
        f'xml:lang="{lang}" lang="{lang}">\n<head>\n<meta charset="utf-8"/>\n'
        f"<title>{xml_escape(title)}</title>\n"
        '<link rel="stylesheet" type="text/css" href="stylesheet.css"/>\n'
        f"</head>\n<body>\n{body}\n</body>\n</html>\n"
    )


def build_epub(path: Path, *, title: str, author: str, language: str,
               chapters: Sequence[Dict[str, object]]) -> Path:
    if not chapters:
        die("nothing to write")
    path.parent.mkdir(parents=True, exist_ok=True)
    book_id = str(uuid.uuid4())
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = []
    for index, chapter in enumerate(chapters, start=1):
        chapter_title = str(chapter.get("title") or "").strip() or f"Chapter {index}"
        filename = f"chapter-{index:03d}.xhtml"
        html_body = str(chapter.get("html_body") or "")
        is_part = bool(chapter.get("is_part")) or not html_body.strip()
        show_heading = chapter.get("show_heading", True)
        if is_part:
            body = (
                '<section epub:type="part" class="part">\n'
                f"<h1>{xml_escape(chapter_title)}</h1>\n</section>"
            )
        else:
            heading_html = f"<h1>{xml_escape(chapter_title)}</h1>\n" if show_heading else ""
            body = (
                '<section epub:type="chapter">\n'
                f"{heading_html}{html_body}\n</section>"
            )
        items.append((f"c{index:03d}", filename, chapter_title, _xhtml(language, chapter_title, body)))
    cover = _xhtml(language, title, (
        '<section epub:type="cover" class="cover">\n'
        f"<h1>{xml_escape(title)}</h1>\n"
        + (f"<p>{xml_escape(author)}</p>\n" if author else "")
        + "</section>"
    ))
    nav_items = "\n".join(
        f'<li><a href="{fn}">{xml_escape(ct)}</a></li>' for _, fn, ct, _ in items
    )
    nav = _xhtml(language, title, f'<nav epub:type="toc" id="toc"><ol>\n{nav_items}\n</ol></nav>')
    ncx_points = "\n".join(
        f'<navPoint id="n{i}" playOrder="{i}"><navLabel><text>{xml_escape(ct)}</text></navLabel>'
        f'<content src="{fn}"/></navPoint>'
        for i, (_, fn, ct, _) in enumerate(items, start=1)
    )
    ncx = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="{xml_escape(language)}">\n'
        f'<head><meta name="dtb:uid" content="urn:uuid:{book_id}"/></head>\n'
        f"<docTitle><text>{xml_escape(title)}</text></docTitle>\n<navMap>\n{ncx_points}\n</navMap></ncx>\n"
    )
    manifest = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="stylesheet.css" media-type="text/css"/>',
        '<item id="cover" href="cover.xhtml" media-type="application/xhtml+xml"/>',
    ]
    manifest += [
        f'<item id="{cid}" href="{fn}" media-type="application/xhtml+xml"/>' for cid, fn, _, _ in items
    ]
    spine = '<itemref idref="cover"/>\n' + "\n".join(f'<itemref idref="{cid}"/>' for cid, _, _, _ in items)
    creator = f"<dc:creator>{xml_escape(author)}</dc:creator>\n" if author else ""
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="book-id" version="3.0">\n'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f"<dc:identifier id=\"book-id\">urn:uuid:{book_id}</dc:identifier>\n"
        f"<dc:title>{xml_escape(title)}</dc:title>\n{creator}"
        f"<dc:language>{xml_escape(language)}</dc:language>\n"
        f'<meta property="dcterms:modified">{modified}</meta>\n'
        "</metadata>\n<manifest>\n" + "\n".join(manifest) + "\n</manifest>\n"
        f"<spine toc=\"ncx\">\n{spine}\n</spine>\n</package>\n"
    )
    container = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>\n'
    )
    with zipfile.ZipFile(path, "w") as zf:
        info = zipfile.ZipInfo("mimetype", (2026, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_STORED
        zf.writestr(info, "application/epub+zip")
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/toc.ncx", ncx)
        zf.writestr("OEBPS/nav.xhtml", nav)
        zf.writestr("OEBPS/cover.xhtml", cover)
        zf.writestr("OEBPS/stylesheet.css", CSS)
        for _, fn, _, doc in items:
            zf.writestr(f"OEBPS/{fn}", doc)
    return path


def output_path(out: Path, title: str) -> Path:
    out = out.expanduser()
    if out.suffix.lower() == ".epub":
        return out
    normalized = unicodedata.normalize("NFC", title)
    slug = re.sub(r"[^\w.\-]+", "_", normalized, flags=re.UNICODE).strip("._") or "book"
    return out / f"{slug[:120]}.epub"


# ---------------------------------------------------------------------------
# cli
# ---------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="alexandria",
        description="Alexandria(Books) — images in, EPUB out. Cloud OCR + text-only confirmation LLM; no vision LLM.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  alexandria --images './Google Drive/My Drive/Book-OCR' --out ~/Books \\\n"
            "      --review-provider cloudflare\n"
            "  alexandria -i '~/scans/livro/*.HEIC' -o ~/Books/livro.epub --sort date \\\n"
            "      --review-provider apple --review-endpoint http://127.0.0.1:8080/v1\n"
            "env: NVIDIA_API_KEY (OCR + nvidia confirm), CF_ACCOUNT_ID + CF_API_TOKEN\n"
            "     (cloudflare confirm), ALEXANDRIA_APPLE_ENDPOINT (apple local FM server),\n"
            "     ALEXANDRIA_OCR_MODEL / _REVIEW_MODEL / _REVIEW_PROVIDER overrides\n"
        ),
    )
    p.add_argument("inputs", nargs="*", metavar="INPUT",
                   help="optional input paths (same as --images)")
    p.add_argument("--images", "-i", nargs="+", action="extend", default=None,
                   help="book folder(s), multiple images, glob, pdf, epub, or text file")
    p.add_argument("--out", "-o", default=None, help="EPUB file, or a directory when there are several books")
    p.add_argument("--ocr-provider", default=None, choices=OCR_PROVIDERS,
                   help=f"cloud OCR provider, dedicated OCR model (default {DEFAULT_OCR_PROVIDER})")
    p.add_argument("--ocr-model", "-m", default=None,
                   help=f"cloud OCR model id (default {DEFAULT_OCR_MODEL})")
    p.add_argument("--ocr-endpoint", "-e", default=None,
                   help=f"OCR /v1 base (default {DEFAULT_OCR_ENDPOINT})")
    p.add_argument("--ocr-key", default=None,
                   help="OCR bearer token (defaults to NVIDIA_API_KEY / ALEXANDRIA_OCR_KEY)")
    p.add_argument("--fallback", "-f", default="", help="second OCR model if the first returns nothing")
    p.add_argument("--review-provider", "--reviewer", dest="review_provider", default=None,
                   choices=list(REVIEW_PROVIDERS) + ["none"],
                   help=f"text-only confirmation LLM provider (default {DEFAULT_REVIEW_PROVIDER}; 'none' skips)")
    p.add_argument("--review-model", dest="review_model", default=None,
                   help="confirmation model id (provider default)")
    p.add_argument("--review-endpoint", dest="review_endpoint", default=None,
                   help="confirmation /v1 base (defaults per provider; apple = local FM server)")
    p.add_argument("--review-key", dest="review_key", default=None,
                   help="confirmation bearer token (provider default)")
    p.add_argument("--no-review", action="store_true", help="skip the confirmation pass")
    p.add_argument("--sort", "--order", type=_parse_sort, default="date",
                   metavar="{" + ",".join(SORT_CHOICES) + "}",
                   help="image page order: date (metadata taken, default), name, mtime, or input")
    p.add_argument("--reverse", action="store_true", help="reverse the page order")
    p.add_argument("--mode", choices=("auto", "poetry", "prose"), default="auto")
    p.add_argument("--ocr", choices=("auto", "text", "vision"), default="auto",
                   help="auto uses a PDF text layer when it is real")
    p.add_argument("--lang", default="auto", help="language code, or auto")
    p.add_argument("--title", default=None)
    p.add_argument("--author", default=None)
    p.add_argument("--dpi", type=int, default=300)
    p.add_argument("--timeout", type=float, default=180)
    p.add_argument("--max-side", type=int, default=2048, dest="max_side")
    p.add_argument("--workers", "-j", "--concurrency", type=int, default=None, dest="workers",
                   help="concurrent OCR requests (default 4; use 1 for sequential)")
    p.add_argument("--dry-run", action="store_true", help="print the resolved job as JSON and exit")
    p.add_argument("--self-test", action="store_true", help="build a sample EPUB and check it")
    return p


def _env(name: str) -> Optional[str]:
    value = os.environ.get(name)
    return value if value else None


def _split_paths_input(raw: str) -> List[str]:
    if Path(raw).expanduser().exists():
        return [raw]
    try:
        parts = shlex.split(raw)
        return parts or [raw]
    except ValueError:
        return [raw]


def _ask(label: str, default: Optional[str] = None) -> str:
    hint = f" [{default}]" if default else ""
    try:
        answer = input(f"{label}{hint}: ").strip()
    except EOFError:
        answer = ""
    if answer:
        return answer
    if default:
        return default
    die(f"missing {label}", 2)
    return ""


def resolve(args: argparse.Namespace) -> argparse.Namespace:
    combined = list(args.images or []) + list(getattr(args, "inputs", None) or [])
    if not combined:
        env_images = _env("ALEXANDRIA_IMAGES")
        combined = _split_paths_input(env_images) if env_images else []

    args.out = args.out or _env("ALEXANDRIA_OUT")
    args.ocr_provider = args.ocr_provider or _env("ALEXANDRIA_OCR_PROVIDER") or DEFAULT_OCR_PROVIDER
    args.model = args.ocr_model or _env("ALEXANDRIA_OCR_MODEL") or DEFAULT_OCR_MODEL
    args.endpoint = args.ocr_endpoint or _env("ALEXANDRIA_OCR_ENDPOINT") or DEFAULT_OCR_ENDPOINT
    args.key = args.ocr_key if args.ocr_key is not None else (
        _env("ALEXANDRIA_OCR_KEY") or _env("NVIDIA_API_KEY") or "")
    if args.review_provider is None:
        args.review_provider = _env("ALEXANDRIA_REVIEW_PROVIDER") or DEFAULT_REVIEW_PROVIDER
    if args.no_review:
        args.review_provider = "none"
    if args.review_provider != "none":
        prov = args.review_provider
        if prov not in REVIEW_PROVIDERS:
            die(f"unknown review provider '{prov}' (choose from {', '.join(REVIEW_PROVIDERS + ('none',))})", 2)
        default_model = {
            "cloudflare": _env("ALEXANDRIA_CF_MODEL") or DEFAULT_CF_MODEL,
            "nvidia": _env("ALEXANDRIA_NVIDIA_TEXT_MODEL") or DEFAULT_NVIDIA_TEXT_MODEL,
            "apple": _env("ALEXANDRIA_APPLE_MODEL") or DEFAULT_APPLE_MODEL,
        }[prov]
        default_endpoint = {
            "cloudflare": "",  # built from CF_ACCOUNT_ID in _review_endpoint_for
            "nvidia": _env("ALEXANDRIA_NVIDIA_ENDPOINT") or "https://integrate.api.nvidia.com/v1",
            "apple": _env("ALEXANDRIA_APPLE_ENDPOINT") or DEFAULT_APPLE_ENDPOINT,
        }[prov]
        default_key = {
            "cloudflare": _env("CF_API_TOKEN") or _env("CLOUDFLARE_API_TOKEN") or "",
            "nvidia": _env("NVIDIA_API_KEY") or "",
            "apple": "",
        }[prov]
        args.review_model = args.review_model or _env("ALEXANDRIA_REVIEW_MODEL") or default_model
        args.review_endpoint = args.review_endpoint or _env("ALEXANDRIA_REVIEW_ENDPOINT") or default_endpoint
        args.review_key = args.review_key if args.review_key is not None else (
            _env("ALEXANDRIA_REVIEW_KEY") or default_key)
    else:
        args.review_model = args.review_model or ""
        args.review_endpoint = args.review_endpoint or ""
        args.review_key = args.review_key or ""
    if args.workers is None:
        env_workers = _env("ALEXANDRIA_WORKERS")
        try:
            args.workers = int(env_workers) if env_workers else 4
        except ValueError:
            die(f"invalid ALEXANDRIA_WORKERS: {env_workers}", 2)
    args.workers = max(1, args.workers)

    interactive = sys.stdin.isatty() and not args.dry_run
    if not combined:
        if not interactive:
            die("pass --images", 2)
        combined = _split_paths_input(_ask("images"))
    args.images = combined

    if not args.out:
        if not interactive:
            die("pass --out", 2)
        args.out = _ask("out")

    args.books = discover_inputs(args.images, sort=args.sort, reverse=args.reverse)

    need_ocr = needs_model(args.books, args.ocr)
    if need_ocr and args.ocr != "text":
        if not args.model:
            args.model = _ask("OCR model", DEFAULT_OCR_MODEL) if interactive else None
        if not args.endpoint:
            args.endpoint = _ask("OCR endpoint", DEFAULT_OCR_ENDPOINT) if interactive else None
        if not args.model or not args.endpoint:
            die("pass --ocr-model and --ocr-endpoint (the pages need cloud OCR)", 2)
        if args.review_provider == "cloudflare" and not (
            args.review_endpoint or _env("CF_ACCOUNT_ID") or _env("CLOUDFLARE_ACCOUNT_ID")
        ):
            die("review provider 'cloudflare' needs CF_ACCOUNT_ID (or --review-endpoint)", 2)
    else:
        args.model = args.model or ""
        args.endpoint = args.endpoint or ""
    return args


def run(args: argparse.Namespace) -> int:
    books: List[Book] = args.books
    many = len(books) > 1
    out_raw = Path(args.out).expanduser()
    if many and out_raw.suffix.lower() == ".epub":
        die("--out is one file but there are several books; pass a directory")
    plan = []
    seen = set()
    for book in books:
        guessed_title, guessed_author = title_author(book.stem)
        title = args.title or guessed_title
        author = guessed_author if args.author is None else args.author
        if not many and out_raw.suffix.lower() == ".epub":
            out = out_raw
        else:
            out = output_path(out_raw, title)
            n = 2
            while out in seen:
                out = output_path(out_raw, f"{title} {n}")
                n += 1
        seen.add(out)
        plan.append((book, title, author, out))

    if args.dry_run:
        book_entries = []
        for b, t, _, o in plan:
            entry: Dict[str, object] = {
                "input": str(b.source),
                "kind": b.kind,
                "pages": len(b.pages),
                "title": t,
                "out": str(o),
            }
            if b.kind == "images":
                entry["files"] = [p.name for p in b.pages]
            book_entries.append(entry)
        print(json.dumps({
            "ocr_provider": args.ocr_provider,
            "ocr_model": args.model,
            "ocr_endpoint": args.endpoint,
            "fallback": args.fallback,
            "review_provider": args.review_provider,
            "review_model": args.review_model,
            "review_endpoint": args.review_endpoint,
            "mode": args.mode,
            "ocr": args.ocr,
            "sort": args.sort,
            "reverse": args.reverse,
            "workers": args.workers,
            "books": book_entries,
        }, indent=2))
        return 0

    banner = f"Alexandria(Books)  OCR {args.ocr_provider}/{args.model or 'text'}"
    if args.review_provider != "none":
        banner += f" -> confirm {args.review_provider}/{args.review_model}"
    if args.endpoint:
        banner += f"  {args.endpoint}"
    say(banner.rstrip())
    for book, title, author, out in plan:
        say(f"{book.source}")
        if book.kind == "images" and len(book.pages) == 1:
            say("  warning: only 1 image for this book")
        text = read_book(
            book, ocr=args.ocr, ocr_provider=args.ocr_provider, model=args.model,
            endpoint=args.endpoint, key=args.key or "",
            timeout=args.timeout, dpi=args.dpi, max_side=args.max_side, fallback=args.fallback or "",
            workers=args.workers, review_provider=args.review_provider if args.review_provider != "none" else "",
            review_model=args.review_model, review_endpoint=args.review_endpoint or "",
            review_key=args.review_key or "",
        )
        chapters, mode = to_chapters(text, args.mode, title)
        lang = detect_language(text) if args.lang == "auto" else args.lang
        build_epub(out, title=title, author=author, language=lang, chapters=chapters)
        say(f"  {mode}  {lang}  {len(chapters)} ch")
        print(out)
    return 0


def self_test() -> int:
    poem = (
        "Chapter 1\n\n"
        "Morning light on empty shelves,\n"
        "a book that waits to be read.\n\n"
        "Two lines of verse, then silence,\n"
        "a breath between the words.\n"
    )
    prose = (
        "Chapter 2\n\n"
        "This is the prose chapter. It is written in ordinary sentences, with\n"
        "ordinary paragraphs, so the line wrapping can be joined back.\n\n"
        "A second paragraph stands alone.\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        poem_src = root / "Sample Author - Tiny Book.txt"
        poem_src.write_text(poem, encoding="utf-8")
        poem_out = root / "poem.epub"
        prose_src = root / "notes.md"
        prose_src.write_text(prose, encoding="utf-8")
        prose_out = root / "prose.epub"
        for argv in (
            ["--images", str(poem_src), "--out", str(poem_out), "--ocr", "text", "--mode", "poetry"],
            ["--images", str(prose_src), "--out", str(prose_out), "--ocr", "text", "--mode", "prose"],
        ):
            ns = parser().parse_args(argv)
            resolve(ns)
            if run(ns) != 0:
                return 1
        with zipfile.ZipFile(poem_out) as zf:
            names = zf.namelist()
            assert names[0] == "mimetype", names
            assert zf.read("mimetype") == b"application/epub+zip"
            assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
            opf = zf.read("OEBPS/content.opf").decode()
            assert "Tiny Book" in opf and "Sample Author" in opf
            assert "dcterms:modified" in opf
            assert "Chapter 1" in zf.read("OEBPS/nav.xhtml").decode()
            assert "<br/>" in zf.read("OEBPS/chapter-001.xhtml").decode()
            for name in names:
                if name.endswith((".xhtml", ".opf", ".ncx", ".xml")):
                    ET.fromstring(zf.read(name))
        prose_body = zipfile.ZipFile(prose_out).read("OEBPS/chapter-001.xhtml").decode()
        assert "ordinary sentences, with ordinary paragraphs" in prose_body
        # a parent folder of image-less book folders is not exercised here;
        # a directory of one text file must resolve to that one book.
        folder = root / "inbox"
        folder.mkdir()
        (folder / "loose.txt").write_text(prose, encoding="utf-8")
        listed = discover(folder)
        assert len(listed) == 1 and listed[0].kind == "text"

        # Multi-image discovery, extensionless sniffing, EXIF date sort, and orientation
        try:
            from PIL import Image
        except ImportError:
            Image = None  # type: ignore[assignment]
        if Image is not None:
            img_dir = root / "Li\u0301quida"
            img_dir.mkdir()
            p_first = img_dir / "z_last_name.jpg"
            p_second = img_dir / "a_first_name.jpg"
            p_third = img_dir / "File – 2026-11-27T16:10:41.220Z"  # extensionless JPEG

            def _make_jpg(dest: Path, dto: str, subsec: str, orient: int) -> None:
                im = Image.new("RGB", (120, 80), "white")
                ex = im.getexif()
                ex[274] = orient
                ex_ifd = ex.get_ifd(0x8769)
                ex_ifd[36867] = dto
                ex_ifd[37521] = subsec
                ex_ifd[36881] = "+00:00"
                buf = io.BytesIO()
                im.save(buf, format="JPEG", exif=ex.tobytes())
                dest.write_bytes(buf.getvalue())

            _make_jpg(p_first, "2026:11:27 16:01:20", "100", 6)
            _make_jpg(p_second, "2026:11:27 16:01:20", "900", 1)
            _make_jpg(p_third, "2026:11:27 16:01:25", "050", 3)
            (img_dir / "IMG_0001.AAE").write_text("<plist/>", encoding="utf-8")

            # Directory, quoted glob, and multi-arg --images all collapse into ONE book sorted by date taken
            by_dir = discover_inputs([str(img_dir)], sort="date")
            by_glob = discover_inputs([str(img_dir / "*")], sort="date")
            by_args = discover_inputs([str(p_third), str(p_first), str(p_second)], sort="date")
            expected = [p_first.resolve(), p_second.resolve(), p_third.resolve()]
            for group in (by_dir, by_glob, by_args):
                assert len(group) == 1 and group[0].kind == "images"
                assert group[0].pages == expected, group[0].pages

            # Filename and explicit input-sequence orders
            by_name = discover_inputs([str(img_dir)], sort="name")
            assert by_name[0].pages == [p_second.resolve(), p_third.resolve(), p_first.resolve()], by_name[0].pages
            by_input = discover_inputs([str(p_third), str(p_first), str(p_second)], sort="input")
            assert by_input[0].pages == [p_third.resolve(), p_first.resolve(), p_second.resolve()]
            by_rev = discover_inputs([str(img_dir)], sort="date", reverse=True)
            assert by_rev[0].pages == list(reversed(expected))

            # NFC normalization on NFD directory name
            assert output_path(root, by_dir[0].stem).name == "Líquida.epub"

            # EXIF Orientation=6 transposition (120x80 -> 80x120)
            b64, mime = _jpeg_b64(None, 2048, source_path=p_first)
            assert mime == "image/jpeg"
            with Image.open(io.BytesIO(base64.b64decode(b64))) as out_im:
                assert out_im.size == (80, 120), out_im.size

            # Real HEIC conversion test when sips is available
            if shutil.which("sips"):
                heic_path = root / "sample.HEIC"
                subprocess.run(
                    ["sips", "-s", "format", "heic", str(p_second), "--out", str(heic_path)],
                    check=True, capture_output=True,
                )
                assert _is_image_file(heic_path)
                hb64, hmime = _jpeg_b64(None, 2048, source_path=heic_path)
                assert hmime == "image/jpeg"
                with Image.open(io.BytesIO(base64.b64decode(hb64))) as him:
                    assert him.size == (120, 80), him.size

        # Surya/Chandra layout-tagged HTML OCR cleaning + margin-bleed filtering + subparts
        surya_raw = (
            "<|Page-Header|><|814|><|118|><|833|><|131|>13"
            "<|Section-Header|><|158|><|128|><|406|><|157|><h2>O PRINCÍPIO DO AMOR</h2>"
            "<|Section-Header|><|158|><|170|><|180|><|188|><h2>I.</h2>"
            "<|Text|><|158|><|195|><|454|><|266|><p><i>Linha um<br/>Linha dois</i></p>"
            "<|Section-Header|><|910|><|37|><|1000|><|121|><h3>CLIPPED NEXT PAGE</h3>"
            "<|Text|><|915|><|130|><|1000|><|400|><p>half cut text</p>"
            "<|Page-Footer|><|50|><|436|><|64|><|487|><p>DERIVA</p><|im_end!>"
        )
        surya_clean = _clean_model_text(surya_raw)
        assert "<|" not in surya_clean and "DERIVA" not in surya_clean and "13" not in surya_clean, surya_clean
        assert "CLIPPED" not in surya_clean and "half cut" not in surya_clean, surya_clean
        assert "## O PRINCÍPIO DO AMOR" in surya_clean and "### I." in surya_clean, surya_clean
        assert "*Linha um*\n*Linha dois*" in surya_clean, surya_clean
        assert "<em>Linha um</em><br/>\n<em>Linha dois</em>" in poetry_html("*Linha um*\n*Linha dois*")
        chs, eff_mode = to_chapters(surya_clean, "auto", "Test")
        assert len(chs) == 1 and "<h2>I.</h2>" in str(chs[0]["html_body"]), chs
        assert eff_mode == "poetry", eff_mode

        # Parallel OCR + two-stage text-only confirmation preserves page order and batches phases
        import time
        orig_transcribe = globals()["transcribe"]
        orig_confirm = globals()["confirm_page"]
        phase_log: List[str] = []

        def _fake_transcribe(image, *, source_path=None, **kw):
            idx = int(image.decode("ascii"))
            time.sleep(0.02 * (5 - idx))
            phase_log.append(f"ocr:{idx}")
            return f"Draft {idx}"

        def _fake_confirm(draft, **kw):
            phase_log.append(f"confirm:{draft}")
            return draft.replace("Draft", "Confirmed")

        globals()["transcribe"] = _fake_transcribe
        globals()["confirm_page"] = _fake_confirm
        try:
            joined = _transcribe_items(
                [(f"p{i}", str(i).encode("ascii"), None) for i in range(1, 5)],
                workers=4, review_provider="nvidia", review_model="nemotron",
                ocr_provider="nvidia", model="nemotron-ocr", endpoint="http://127.0.0.1:8080/v1",
            )
            assert joined == "Confirmed 1\n\nConfirmed 2\n\nConfirmed 3\n\nConfirmed 4", joined
            assert all(e.startswith("ocr:") for e in phase_log[:4]), phase_log
            assert all(e.startswith("confirm:") for e in phase_log[4:]), phase_log
        finally:
            globals()["transcribe"] = orig_transcribe
            globals()["confirm_page"] = orig_confirm

        # Filename timestamps act as ordering tie-breaker / fallback
        assert _filename_timestamp(Path("File – 2026-11-27T16:10:41.596Z")) is not None
        ts_a = _filename_timestamp(Path("File – 2026-11-27T16:10:41.220Z"))
        ts_b = _filename_timestamp(Path("File – 2026-11-27T16:10:41.596Z"))
        assert ts_a < ts_b
        assert _filename_timestamp(Path("IMG_20261127_160151.jpg")) is not None
        assert _filename_timestamp(Path("random photo.jpeg")) is None

        # Recursive collection dedupes identical exports (loose copy + Fotos copy)
        dup_dir = root / "dupbook"
        (dup_dir / "Fotos").mkdir(parents=True)
        payload = b"\xff\xd8\xff" + b"x" * 100
        (dup_dir / "File – 2026-11-27T16:10:41.220Z").write_bytes(payload)
        (dup_dir / "Fotos" / "ABC_1_105_c.jpeg").write_bytes(payload)
        (dup_dir / "Fotos" / "DEF_1_105_c.jpeg").write_bytes(b"\xff\xd8\xff" + b"y" * 100)
        tree = _collect_tree_images(dup_dir)
        assert len(tree) == 2, tree

        # "(IMG):" folder markers are stripped from the book title
        t, a = title_author("(IMG): A Cidade Líquida e Outras Texturas (IMG)")
        assert t == "A Cidade Líquida e Outras Texturas" and a == "", (t, a)

        # Trailing <|im_end|> from models like (ocr)cpm must NOT trigger Surya block parsing
        assert _clean_model_text("# POEMA\nLinha um\nLinha dois<|im_end|>") == "# POEMA\nLinha um\nLinha dois"
        # Ordinary prose/verse lines starting with "parte," must not split into fake chapters
        assert _heading("parte, por qualquer processo eletrónico") is None
        assert _heading("Chapter 1") == "Chapter 1"
        assert _heading("Parte II") == "Parte II"

        say("self-test ok")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parser().parse_args(list(argv) if argv is not None else None)
    if args.self_test:
        return self_test()
    try:
        resolve(args)
        return run(args)
    except KeyboardInterrupt:
        say("\nstopped")
        return 130


if __name__ == "__main__":
    sys.exit(main())
