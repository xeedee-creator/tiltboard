#!/usr/bin/env python3
"""Tiltboard - a tiny web app where posted text shows up as tilted shapes.

Run:  python app.py     (host/port read from config.json, defaults 0.0.0.0:8000)
Texts persist to chat.txt (one line per tilt, newest last) and are restored on
restart with fresh random tilts/colors; the file grows without bound while the
board pages through it in rows x columns chunks sized by config.json. A tilted
shape may carry an attachment - its path is
stored in the same chat.txt line as a trailing "file:///<path>" token, hidden
from view (images render inline, other files become download links served via
/files/). The look defaults to "style" from config.json; visitors can switch
themes client-side via the settings box (browser cookie) without restarting.
"""
import html
import json
import logging
import mimetypes
import importlib  # v3.0.0RC3: plugin registry - lazy-imports tiltboard/_plugins/tb_*.py by extension
import os
import io
import random
import re
import socket
import subprocess  # v2.4.x: WMF rasterization via Windows System.Drawing
import sys
import hashlib
import hmac  # v2.1.0: signed tb_auth cookie (no session table)
import threading  # v2.0.0: shared lock for every chat.txt write + the sync worker thread
import email.policy
from email.parser import BytesParser  # cgi module is gone on Python >= 3.13 (upload form-data)
import email  # v3.0.0RC6: .eml preview - lazy-imported inside _eml_listing only, never at boot
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from urllib.parse import parse_qs, quote, unquote, urlparse
import time  # v2.0.0: sync worker pacing and retry backoff
import urllib.request
import queue  # v2.0.0: local commit actions awaiting forwarding to the passive board
import zipfile  # v2.5.0: in-card archive listings (zip)
from xml.etree import ElementTree as ET   # v2.7RC1: ODF content.xml text extract (odt/ods/odp), zero third-party library
from xml.sax.saxutils import escape        # v2.7RC1 tier A: escapes office span text so <>&" stay inert in the html fragment
import tarfile  # v2.5.0: in-card archive listings (tar/tgz/gz-tarball)
import gzip     # v2.5.0: single-file gzip archives
try:    # v2.8rc5: OPTIONAL accelerator for the FITS Bayer pipeline only - the pure-python loops stay the contract, numpy just makes a full-res render take seconds instead of minutes; absent numpy (or any failure inside the fast path) falls through to the untouched slow path, so zero-dependency holds either way
    import numpy as _np
except ImportError:
    _np = None

# Frozen (PyInstaller/Nuitka .exe): __file__ points into a temp unpack dir,
# so anchor on the executable itself; plain `python app.py` keeps old behavior.
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
PLUGIN_DIR = os.path.join(BASE_DIR, "_plugins")   # v3.0.0RC3: per-format preview plugins (tb_*.py); libs stay host-installed, only the thin glue lives here
CHAT_PATH = os.path.join(BASE_DIR, "chat.txt")
LOG_PATH = os.path.join(BASE_DIR, "tiltboard.log")
# Styles ship inside the .exe (built with --add-data) so a standalone
# executable works on its own; a styles/ folder dropped next to the program
# always wins, which is how custom themes get installed.
STYLES_DIR = os.path.join(BASE_DIR, "styles")
if not os.path.isdir(STYLES_DIR):
    _bundled = getattr(sys, "_MEIPASS", None)
    if _bundled and os.path.isdir(os.path.join(_bundled, "styles")):
        STYLES_DIR = os.path.join(_bundled, "styles")
# v1.27.0: browser-tab / taskbar icon - the same file is embedded in the .exe itself,
# and a copy next to the program (or exe) wins over the built-in one.
FAVICON_PATH = os.path.join(BASE_DIR, "app.ico")
if not os.path.isfile(FAVICON_PATH):
    _bundled_fav = getattr(sys, "_MEIPASS", None)
    if _bundled_fav and os.path.isfile(os.path.join(_bundled_fav, "app.ico")):
        FAVICON_PATH = os.path.join(_bundled_fav, "app.ico")
# v2.4.x: preview libraries (pdf.js / mammoth / marked / xlsx / rtfjs) ship
# inside the .exe like styles; a libs/ folder next to the program wins.
LIBS_DIR = os.path.join(BASE_DIR, "libs")
if not os.path.isdir(LIBS_DIR):
    _bundled_libs = getattr(sys, "_MEIPASS", None)
    if _bundled_libs and os.path.isdir(os.path.join(_bundled_libs, "libs")):
        LIBS_DIR = os.path.join(_bundled_libs, "libs")


class _DebugRotatingHandler(RotatingFileHandler):
    """Rotation with custom backup names (v1.26.0): the live file stays tiltboard.log,
    but its rotations are named <stem>.debug.log.N - .0 is the newest rotation and each
    rollover shifts older backups up, dropping whatever falls past max_debug_backups.
    Standard mode never writes these names (and never deletes existing ones)."""

    def __init__(self, filename: str, max_bytes: int,
                 max_debug_backups: int = 10, encoding: str | None = "utf-8") -> None:
        super().__init__(filename, mode="a", maxBytes=max_bytes,
                         backupCount=max_debug_backups, encoding=encoding)
        self._debug_stem, _ext = os.path.splitext(filename)   # .../tiltboard.log

    def doRollover(self) -> None:
        stem = self._debug_stem
        last = self.backupCount - 1
        oldest = f"{stem}.debug.log.{last}"
        if os.path.exists(oldest):                       # make room: drop the oldest copy
            try:
                os.remove(oldest)
            except OSError:
                pass
        for i in range(last - 1, -1, -1):
            src = f"{stem}.debug.log.{i}"
            if os.path.exists(src):                      # shift .N -> .N+1, newest becomes .0
                try:
                    os.rename(src, f"{stem}.debug.log.{i + 1}")
                except OSError:
                    break
        if self.stream:
            self.stream.close()
            self.stream = None
        os.rename(self.baseFilename, f"{stem}.debug.log.0")  # current log becomes the newest backup
        try:
            if not self.delay:
                self.stream = self._open()
        except OSError:
            pass


def _init_logging() -> logging.Logger:
    """Persistent app log: tiltboard.log next to the app plus stdout so terminal/nohup
    captures keep working. Routine traffic stays quiet; errors and notable events are
    always recorded. Rotation depends on "debug" from config.json (v1.26.0):
      0 - standard mode, rotates at 1 MB with backups .1-.3
      1 - DEBUG level, rotates at 10 MB and keeps 10 backups named tiltboard.debug.log.0-.9 (.0 = newest)
    Switching back to 0 never deletes those debug backups; if the live log is already
    above 1 MB it is saved as tiltboard.log.bak once and a fresh empty log starts.
    A missing log file on first startup works in both modes."""
    debug = False  # v1.24.0: "debug": 1 in config.json switches the log to DEBUG level
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:   # CONFIG_PATH is defined above, before this runs
            raw = json.load(f)
        flag = str(raw.get("debug", 0)).strip()
        debug = flag == "1" or flag.lower() in ("true", "yes")
    except (OSError, ValueError):  # missing/broken config -> quiet INFO default
        pass
    logger = logging.getLogger("tiltboard")
    logger.setLevel(logging.DEBUG if debug else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    MB = 1_048_576
    if debug:  # v1.26.0: bigger log and more history while extended logging is on
        try:
            file_handler = _DebugRotatingHandler(LOG_PATH, max_bytes=10 * MB,
                                                 max_debug_backups=10)
            file_handler.setFormatter(fmt)
            logger.addHandler(file_handler)
        except OSError:  # a non-writable log must never kill the board
            pass
    else:
        try:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > MB:
                # v1.26.0: leaving debug mode with an oversized log - save it as .bak once
                # (the exists() guard keeps a fresh install without any log from hitting the OSError path)
                bak_path = LOG_PATH + ".bak"
                i, keep = 1, False
                while not keep:
                    try:
                        os.rename(LOG_PATH, bak_path)
                        keep = True
                    except FileExistsError:      # a .bak from an earlier switch already exists
                        bak_path = f"{LOG_PATH}.bak.{i}"
                        i += 1
                logger.info("log over %d MB after debug mode - moved to %s, starting fresh",
                         MB, os.path.basename(bak_path))
            file_handler = RotatingFileHandler(LOG_PATH, maxBytes=MB, backupCount=3,
                                               encoding="utf-8")
            file_handler.setFormatter(fmt)
            logger.addHandler(file_handler)
        except OSError:  # a non-writable log must never kill the board
            pass
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    logger.addHandler(stream)
    return logger


log = _init_logging()
VERSION = "3.0.0"  # v3.0.0: wide-format release - media preview + transcode, plugin architecture (tb_*), metadata lines, .eml, highlight palette
#                  v3.0.0RC7: richer Prism token palette - constant hues (red/violet/teal/amber) ink-blended per theme on top of the accent/ink contract;
#                  v3.0.0RC6: file_preview:0 kills all previews, .eml pretty mail view, ICL/PE/ico biggest-icon-first rendering
#                  v2.1.6: no pass_read_only + full password set -> visitors without a cookie
#                  browse in read-only mode instead of the login dialog; the settings Login
#                  button upgrades them to a full session with pass_full_access;
# v2.1.5: tabs with an invalidated cookie stop polling after the first 401, and their /posts poll's
#         401s are only shown with "debug": 1 (no more WARNING spam);
# v2.1.4: hide unstyled board flash during page reload (FOUC guard);
# v2.1.3: constant black font color for all emoji-component cells in every style;
# v2.1.2: header.html stays visible on the login screen (locked page keeps .wrap open);
# v2.1.x: optional password login (pass_full_access/pass_read_only) - signed tb_auth cookie,
# themed login dialog in every style, settings-bar Login button for role switching
DEFAULT_ROWS, DEFAULT_COLUMNS = 35, 1  # board grid when config.json lacks rows/columns
MAX_ROWS, MAX_COLUMNS = 1000, 100      # hard validation bounds for the same keys
NUM_COLORS = 10  # each stylesheet defines its own palette for data-c="0..9"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
# v2.3.0: in-card preview types for non-image attachments; anything not listed
# here (old .xls binary format has no client-side renderer) keeps the download link only.
PREVIEW_TYPES = {
    ".pdf": "pdf",
    ".docx": "office",
    # v2.7RC1 tier A: .pptx (python-pptx rich walk) + ODF family (.odt/.ods/.odp, stdlib zip+XML only - no LibreOffice,
    # no third-party wheel) extract FORMATTED body text server-side as an HTML fragment for the preview slot: per-run
    # font size / bold / italic / color survive into <span> styling; slides render as absolutely-positioned miniature boxes with proportional cqw font sizing + solid fill colours, text-first (no images);
    # small cards cap at 20 rows, &full=1 lifts that budget for the zoom view. .docx above stays on mammoth (a genuinely
    # different OOXML parser), and .odt is deliberately pulled OFF "office" here because mammoth chokes on ODF content.xml -
    # that mis-routing was silently broken before this fix.
    ".pptx": "office_text",
    ".odt": "office_text", ".ods": "office_text", ".odp": "office_text",
    ".xlsx": "excel", ".xlsm": "excel",   # xlsm IS xlsx with one extra inert member (xl/vbaProject.bin) - identical OPC zip layout, every part our walkers pull is the same XML; macros are never opened so they stay dead bytes, safer than Excel itself
    ".md": "markdown", ".markdown": "markdown",
    ".rtf": "rtf",
    ".wmf": "wmf",   # v2.4.x: bare metafile / native icon / exe's first icon - GDI+ raster on server
    ".ico": "ico",
    ".icl": "icl",   # v3.0.0RC5: MS Installer icon library - CAB container of DIBs; biggest entry wins
    ".exe": "exe",
    ".dll": "exe",   # v3.0.0RC5: .dll rides the exe path (GDI+ icon; PE VERSIONINFO meta line)
    ".psd": "psd", ".tif": "tiff", ".tiff": "tiff",   # v2.8rc1: Pillow-rasterised bitmaps - server PNG cache, same honest-fallback contract as wmf
    ".tga": "tga", ".pcx": "pcx",
    # v2.8rc2: camera RAW family - lazy rawpy (LibRaw) inside _pil_rasterize; .dng is the universal TIFF-based container covering every body that ships no vendor format
    ".dng": "raw", ".crw": "raw", ".cr2": "raw", ".cr3": "raw",
    ".nef": "raw", ".nrw": "raw",   # Nikon RAW - .nrw is the classic one users still carry
    ".arw": "raw", ".sr2": "raw", ".srf": "raw",   # Sony / Minolta
    ".orf": "raw",          # Olympus / Panasonic
    ".rw2": "raw", ".rwl": "raw",                 # Pentax
    ".raf": "raw", ".rfw": "raw",                 # Fujifilm
    ".pef": "raw",
    ".x3f": "raw",          # Sigma Foveon / Phase One
    ".iiq": "raw",          # Phase One IQ series
    ".erf": "raw",          # Epson
    ".fit": "fits", ".fits": "fits",   # v2.8rc2: uncompressed astronomical FITS through our own ~50-line stdlib reader - zero install (no astropy, no numpy); compressed HDUs degrade honestly like any unreadable file
    ".dxf": "dxf",   # v2.8rc1: vendored dxf-viewer ESM bundle in libs/ (three.js included) - zero network, zero pip; .ai/.eps are deliberately NOT here - they are sniffed per file at card bake
    ".txt": "text", ".log": "text", ".ini": "text", ".conf": "text",   # plain-text family stays uncoloured by contract
     ".csv": "csv",   # v3.2.0rc2: separator-sniffed grid (, ; TAB |) - renderCsv parses into a real <table>, the blanket grid CSS draws the solid cell borders
     ".eml": "eml",   # v3.0.0RC6: pretty mail view via the ?eml=1 route (sandboxed iframe, stdlib email only) - header block + html/plain body + attachment list
    ".c": "code", ".cc": "code", ".cpp": "code", ".cxx": "code", ".h": "code",   # v2.7RC6: Prism-highlighted source (renderCode) - .h rides the cpp grammar as its superset
    ".cs": "code", ".vb": "code", ".vbs": "code", ".bas": "code", ".java": "code", ".js": "code",
    ".json": "code", ".ps": "code", ".ps1": "code", ".py": "code", ".sql": "code",
    ".xml": "code", ".xslt": "code", ".xsl": "code", ".xsd": "code",
     ".rss": "code", ".atom": "code", ".config": "code", ".b2mml": "code",   # v2.7RC9: XML-dialect extensions - plain-text markup, ride .xml's path untouched (no new lib)
     ".wsdl": "code", ".resx": "code",   # his '..' - WSDL and resx are XML too; some tools write binary .config which degrades to plain markup honestly
    ".yaml": "code", ".yml": "code",   # pulled OFF plain text so the zoom code branch re-fetches their full content
     ".properties": "code", ".http": "code",   # v2.7RC6: grammars were already vendored in prism-tb.min.js, only the extension routes were missing - Java properties + raw HTTP request/response exchange
    ".bat": "code", ".cmd": "code", ".sh": "code", ".bash": "code", ".toml": "code",
    ".html": "html", ".htm": "html",
    ".mp4": "media", ".webm": "media", ".m4v": "media", ".mov": "media",   # v3.0.0RC1: m4v/mov join the native <video> set - h264 mov plays in Chrome/Edge, hevc mov degrades via the onerror fallback line
    ".ogg": "media", ".oga": "media", ".mp3": "media", ".wav": "media",
    ".flac": "media", ".m4a": "media", ".opus": "media", ".aac": "media",
    # v3.0.0RC1 stage 2: containers browsers can't play inline - the card shows a pymediainfo metadata
    # line (duration/codec/resolution) instead of a dead player; big card offers the ffmpeg transcode when present
    ".avi": "mediainfo", ".mkv": "mediainfo", ".mka": "mediainfo", ".wma": "mediainfo",
    ".mpg": "mediainfo", ".mpeg": "mediainfo",
    # v2.5: archive content listing (server-generated text - never extracted; .7z via lazy py7zr,
    # .rar via lazy rarfile, both with a libarchive fallback chain since rc4; cab/iso go direct
    # through pinned libarchive, msi through the stdlib _msi join - all degrade to one honest card line)
    ".zip": "archive", ".tar": "archive", ".tgz": "archive", ".gz": "archive",
    ".7z": "archive", ".rar": "archive", ".cab": "archive", ".iso": "archive", ".msi": "archive",
}


# v2.8rc2: the camera-RAW set _pil_rasterize routes to rawpy - derived from PREVIEW_TYPES so there is never a second hand-maintained list
RAW_EXTS = frozenset(e.lstrip(".") for e, p in PREVIEW_TYPES.items() if p == "raw")

# v3.0.0RC5: every extension that renders as a PICTURE (inline IMAGE_EXTS + the server-rasterised
# families) - the single set the ?mediainfo=1 photo_meta route and the card JS both key off of,
# derived from PREVIEW_TYPES so it never drifts when a new picture format is added.
PICTURE_TYPES = frozenset(["psd", "tiff", "tga", "pcx", "raw", "fits"])
PICTURE_EXTS = frozenset(e for e, p in PREVIEW_TYPES.items() if p in PICTURE_TYPES) | IMAGE_EXTS


def _fits_sky_smooth(buf8: bytearray, wpx: int, hpx: int, thresh: float) -> None:
    """v2.8rc6 knob fits_grain_smooth: in-place value-gated 3x3 box mean over the stretched bytes, all three channels filtered together.

    Unlike the median (a selector - it halves independent noise but re-textures correlated grain into the same coarse mottling),
    the mean actually averages: flat regions where every neighbour is within thresh levels drop their noise toward sigma/3,
    while any window containing a star edge, filament or banding step fails the gate and keeps the original pixel -
    so structure survives and only the grainy flat field is smoothed. Runs in display byte space AFTER the stretch, so nothing re-amplifies it."""
    import numpy as np   # local: same one-name trick as the passes below - works from both the numpy fast path and the lazy-import slow path
    a = np.frombuffer(buf8, dtype=np.uint8).reshape(hpx, wpx, 3).astype(np.float32)
    P = np.pad(a, ((1, 1), (1, 1), (0, 0)), mode="edge")
    from numpy.lib.stride_tricks import sliding_window_view
    win = sliding_window_view(P, (3, 3), axis=(0, 1))
    m = win.mean(axis=(3, 4))   # (h, w, 3ch) local mean incl. the centre pixel itself (1/9 weight - residual correlation is bounded)
    out = np.where(np.abs(a - m) <= thresh, m, a)
    buf8[:] = np.floor(out + 0.5).astype(np.uint8).tobytes()   # a is a float32 COPY (astype), so the result must be cast back to uint8 and written into buf8 explicitly - tobytes() of the float32 array would be 4x too long and PIL would silently read raw float memory


def _fits_poststretch(buf8: bytearray, wpx: int, hpx: int, nch: int) -> None:
    """v2.8.0: stage-2 saturation lift on the stretched bytes - the only stage-2 pass that survived the 2.8.0 strip, hardcoded at the user-validated fits_color_boost=1.0 (k = 1 + 1 = 2.0); the 2.9.0 fork keeps the knob (green cap / thresholded-median denoise / S-curve contrast LUT removed with it).

    A pure display-space remap that never touches signal-space values: per pixel, BT.601 integer luma, then each channel is pushed away from it by the lift factor and clamped to the byte range.
    nch is 3 for demosaiced Bayer RGB (interleaved R,G,B) and 1 for plain grayscale frames where the saturation pass has nothing to do."""
    if nch == 3:
        k = 2.0
        try:
            import numpy as np   # v2.8.0r5: lazy import - zero-dependency contract, numpy only when the fast path got this far anyway
        except ImportError:
            np = None
        if np is not None:
            # vectorized - same math, no per-pixel python loop. k is exactly 2.0 and (c - lum) is an integer, so round(k*(c-lum)) == 2*(c-lum) with zero rounding ambiguity; int32 keeps r*77+g*150+b*29 (max 150*255=38250) exact. frombuffer on a bytearray is writable, so arr[:] = out lands back in the caller's buffer in place
            arr = np.frombuffer(buf8, dtype=np.uint8).reshape(-1, 3)
            c = arr.astype(np.int32)
            lum = (c[:, 0]*77 + c[:, 1]*150 + c[:, 2]*29) >> 8   # ...exact integer luminance, BT.601...
            out = np.clip(lum[:, None] + 2*(c - lum[:, None]), 0, 255).astype(np.uint8)   # ...clamped to the byte range; near-gray pixels (demosaiced mono frames are exactly that) move only by their tiny channel delta so the lift stays gentle on them while truly colored content saturates hard
            arr[:] = out
            return
        for i in range(wpx*hpx):   # no-numpy fallback: the original per-pixel loop
            r, g, b = buf8[i*3], buf8[i*3+1], buf8[i*3+2]
            lum = (r*77 + g*150 + b*29) >> 8
            nr, ng, nb = lum + round(k*(r - lum)), lum + round(k*(g - lum)), lum + round(k*(b - lum))
            buf8[i*3]   = min(255, max(0, nr))
            buf8[i*3+1] = min(255, max(0, ng))
            buf8[i*3+2] = min(255, max(0, nb))


def _fits_rasterize(src: str, dst: str) -> bool:
    """v2.8rc2: uncompressed FITS (.fit/.fits) -> PNG through a pure-stdlib reader - no astropy, no numpy.

    Walks 2880-byte blocks: parse the header cards we need (END sentinel + BITPIX/NAXIS*), skip
    non-image / NAXIS!=2 HDUs, decode the first renderable 2D image block big-endian via struct at C
    speed, min/max-normalise to 8-bit and hand PIL the raw buffer. Byte-range integer data skips every
    per-pixel pass; float/wide-int data pays ONE pure-Python scale loop (cached PNG forever after).
    Compressed HDUs (CCDSD/RICE) are deliberately out of scope - an unreadable file raises into the
    caller's named-reason 404 line exactly like any other corrupt preview source."""
    import struct
    BLOCK = 2880                       # FITS is a sequence of fixed-size blocks, headers AND data alike
    MAX_PIX = 25_000_000               # ~160 MB worst-case transient tuple - beyond that the one-time decode isn't worth tab RAM; larger frames stay download-only honestly
    try:
        size = os.path.getsize(src)
    except OSError:
        return False
    if size < BLOCK:                   # not even a primary header block - never FITS in any conforming sense
        return False
    with open(src, "rb") as f:
        for _hdu in range(64):         # bounded walk - a corrupted block chain can never spin the reader, and 64 HDUs is more than any real file carries
            if f.tell() + BLOCK > size:
                return False           # truncated stream before another header could even start
            header_start = f.tell()
            end_abs = None             # absolute offset of this HDU's FIRST PIXEL byte; FITS 4.2.1 places it at the block boundary FOLLOWING the block that carries END - writers pad with space cards between the END keyword and that point, so a seek straight past the END card would decode header padding as pixels
            bitpix, naxis, nax1, nax2, axis_prod, ext_like = 0, 0, 0, 0, 1, False   # axis_prod multiplies EVERY NAXISn (skip-seeks must jump whole arrays of any dimensionality); ext_like fires ONLY on card names that exist exclusively in extensions - binary tables and CCSDS compressed images both carry them, plain primary image headers never do
            bzero, bscale = 0.0, 1.0    # FITS 4.1.7: value = (raw - BZERO) * BSCALE; absent keywords mean no bias/scale at all (identity), which is the only honest default
            bayerpat = None                  # FITS 5.2.3.8: 'GRBG'/'RGGB'/etc when this HDU's pixel values are a raw Bayer-mosaicked sensor frame rather than already-demosaiced luminance - plain grayscale files carry no such keyword at all and fall through the normal L-mode path unchanged
            xbayroff = ybayroff = 0          # where the pattern phase actually starts within the array; real sensors almost always declare 0/0 but a cropped/off-centre frame could legally begin mid-pattern, shifting which channel sits at every 2x2 block's corners
            block_no = 0               # how many consecutive 2880-byte header blocks we've consumed for THIS HDU's header before finding END (a header can legally span several whole blocks - more than 36 keyword records)
            while True:
                if f.tell() + BLOCK > size:
                    return False       # truncated mid-header, no END reached
                blk_base = header_start + block_no * BLOCK
                header = f.read(BLOCK)
                found_end_in_this_block = False
                for i in range(BLOCK // 80):
                    card = header[i * 80:(i + 1) * 80].decode("ascii", "replace")   # decode the WHOLE record once, not just its key slice - everything downstream (.lstrip("="), int() on tokens, etc.) already assumes str, and bytes.lstrip passed a bare str literal raises TypeError before we ever reach END
                    key = card[:8].strip()
                    if key == "END":
                        end_abs = blk_base + (i + 1) * 80   # raw byte right after the END keyword record - the bookkeeping start before the standard's own padding rule is applied below
                        end_abs = ((end_abs + BLOCK - 1) // BLOCK) * BLOCK   # v2.9rc3 fix for the mosaic wrap: FITS pads every header to whole 2880-byte blocks, so real pixel data ALWAYS starts at that boundary (verified byte-by-byte on both NINA mosaics and the ZWO .fit fixture - bytes after END are all 0x20 padding). The old raw seek swallowed one pad run per file: harmless for the 1080-wide panel (exactly one lost row) but a 1000-element shear for the 3856-wide mosaics, which read as a circular roll of ~26% of width - his measured x~498 boundary was this padding boundary all along
                        found_end_in_this_block = True
                        break
                    if key.startswith(("TTYPE", "TFORM", "TNAXIS", "TDIM")) or key in ("TTYPHDU", "TFIXED", "TFLOAT", "PCOUNT", "GCOUNT"):
                        ext_like = True    # extension-only card names - deliberately NOT 'any T-word', because ordinary primary keywords like TELESCOP would false-flag every normal image
                        continue
                    if key in ("BAYERPAT", "BAYERSEL"):   # quoted-string cards - handled separately below since everything else in this loop is numeric
                        m_str = card[9:].lstrip().lstrip("=").split("/")[0].strip()   # v2.8rc3 fix: FITS quoted strings may legally use EITHER ' or " (5.2.3.8), and real files pad INSIDE the quotes ('GRBG    ') - strip both quote styles from both ends, then any leftover inner padding; a blind .strip('"') alone kept the single quotes so validation below failed and these mosaicked frames fell through as plain grayscale
                        if m_str[:1] in ("'", '"'):
                            q = m_str[0]; c_q = m_str.find(q, 1)
                            m_str = m_str[1:c_q].strip() if c_q > 1 else ""   # content strictly between the matching quote pair; pad-spaces inside are not part of the value
                        if key == "BAYERPAT": bayerpat = m_str.upper() if len(m_str) == 4 and set(m_str) <= set("RGBG") else None
                        continue
                    if not (key == "BITPIX" or key.startswith("NAXIS") or key in ("BZERO", "BSCALE", "XBAYROFF", "YBAYROFF")):
                        continue           # history, comments, user keywords - irrelevant to the pixel walk
                    rest = card[9:].lstrip().lstrip("=")          # spec value field starts at column 10; '=' or padding may lead
                    token = rest.split("/")[0].split()           # strip the / comment, take the first numeric token
                    if not token:
                        continue                                   # a key card with no value is malformed - leave the zero default and let validation fail it honestly below
                    try:
                        v_num = float(token[0])                   # BSCALE is legitimately a float in scientific notation (e.g. 1E-3) - int() alone would reject that, so parse as float here and narrow to int only for BITPIX/NAXIS below where the spec demands whole numbers
                    except ValueError:
                        return False                               # non-numeric where FITS demands a number -> corrupt, stop the walk
                    if key == "XBAYROFF" or key == "YBAYROFF":
                        xbayroff, ybayroff = (int(v_num), ybayroff) if key == "XBAYROFF" else (xbayroff, int(v_num))
                    elif key == "BZERO": bzero = v_num
                    elif key == "BSCALE": bscale = v_num
                    elif key == "BITPIX": bitpix = int(v_num)
                    elif key == "NAXIS": naxis = int(v_num)
                    else:                                            # NAXISn with digits - EVERY one multiplies the pixel product; axes 1+2 additionally name themselves for the 2D render path (tuple CONSTRUCTION, never item-assignment into a literal tuple)
                        axis_prod *= int(v_num)                   # every axis contributes its length to the total regardless of order
                        if len(key) == 6 and key[5] in ("1", "2"):
                            v_ax = int(v_num)
                            nax1, nax2 = (v_ax, nax2) if key[5] == "1" else (nax1, v_ax)
                block_no += 1
                if found_end_in_this_block or f.tell() >= size:
                    break       # END reached this header (stop consuming blocks for it), or EOF hit before any END card could appear at all
            if end_abs is None:
                return False       # walked every available block of this header without meeting a single END keyword - not a conforming FITS stream anywhere we looked
            data_len = axis_prod * abs(bitpix) // 8 if (naxis > 0 and bitpix != 0) else 0   # element size from BITPIX; NAXIS=0 carries no data unit at all
            padded = ((data_len + BLOCK - 1) // BLOCK) * BLOCK    # every data unit pads to whole blocks - a skip-seek that forgot this slack would land the next header mid-array
            if end_abs + padded > size:
                return False       # truncated stream before this HDU's own array ends, measured from the REAL pixel start (not a block boundary), which is exactly where FITS places an unextended primary array's first byte
            f.seek(end_abs)        # land precisely on pixel byte zero - now ALWAYS a 2880-byte block boundary by construction (extension skip-seeks advance in whole blocks anyway), so this seek decodes true sensor values and never header padding, for both lone primary arrays and extended streams
            if naxis == 2 and bitpix in (-64, -32, -16, 8, 16, 32) and not ext_like:   # a CCSDS compressed 'image' also reads NAXIS=2 with BITPIX=-32 but always carries the extension cards above - ext_like keeps its garbage block away from struct.unpack
                npix = axis_prod   # for NAXIS==2 that product IS nax1*nax2 exactly
                if 4 <= npix <= MAX_PIX:    # degenerate strips (<4 px) and oversized frames both keep walking below (a later small HDU might still render); the console note fires at most once per process, never per render
                    buf = f.read(data_len)
                    if len(buf) != data_len:      # file claims more pixels than it holds - corrupt size fields fail honestly instead of decoding a partial frame
                        return False
                    vals = struct.unpack(">" + str(npix) + {-64: "d", -32: "f", -16: "h", 8: "B", 16: "H", 32: "i"}[bitpix], buf)   # big-endian is the FITS mandate; byte data ignores endianness anyway
                    if bzero or bscale != 1.0:
                        if bitpix == 16:   # v2.8rc3 fix for the black-star-core defect: this camera family stores BZERO-wrapped two's-complement pixel values under a POSITIVE BITPIX (header claims unsigned, bytes really carry signed int16 of T-BZERO). The old code read them >H-unsigned and SUBTRACTED bzero - a double subtraction that pushed every above-half-scale pixel one full 65536 wrap negative: saturated ADU 65520 stored as +32752 (0x7FF0) decoded to -16 = pure black core, while it must read back as (32752*bscale)+bzero = 65520 white. Signed magnitude is recovered first, bias then ADDS back per the spec formula
                            vals = [((v - 65536 if v >= 32768 else v) * bscale + bzero) for v in vals]
                        else:   # float/signed widths unpack signed already; plain uint8 magnitude takes the same order. Scale first, then add the zero-point (FITS 4.1.7 physical = BSCALE*raw + BZERO) - the old (v-bzero)*bscale inverted both terms and decoded any BSCALE != 1 file wrong
                            vals = [(v * bscale + bzero) for v in vals]
                    if (bzero or bscale != 1.0) and bitpix not in (-32, -64) and bayerpat is None:   # v2.8rc3 fix: raw-space 3x3 median only for PLAIN grayscale sensor planes - a Bayer frame's interleaved channels make any 9-pixel window mix spectral samples (around one R corner it holds 4 B + 4 G + 1 R), so filtering there replaced every pixel with another channel's own value -> washed color and crushed contrast before the stretch ever ran. Mosaicked frames skip this pass entirely; they are denoised per-channel on the demosaiced RGB float planes below instead - one isolated hot/dead pixel no longer poisons its own 2x2 channel average (the smoother-picture / cleaner-color improvement), spike pixels take their local median while solid plateaus and real structure pass through untouched; float widths skip it because NaN/Inf spikes already take the finite-filter route, and plain non-bias data keeps every original value exactly
                        med_vals = [0.0] * npix   # preallocated - 8M+ list appends would cost more than the median math itself
                        for y in range(nax2):
                            r0 = (y - 1) * nax1 if y > 0 else y * nax1          # clamped edge rows: top/bottom borders reuse their own row triple instead of padding, so a boundary pixel gets a degenerate window of its own column never an out-of-bounds read
                            r1 = y * nax1
                            r2 = (y + 1) * nax1 if y < nax2 - 1 else y * nax1
                            for x in range(nax1):
                                c0 = x - 1 if x > 0 else x                      # ...the same clamp on the left/right borders
                                c2 = x + 1 if x < nax1 - 1 else x
                                med_vals[r1 + x] = sorted((vals[r0+c0], vals[r0+x], vals[r0+c2],
                                                           vals[r1+c0], vals[r1+x], vals[r1+c2],
                                                           vals[r2+c0], vals[r2+x], vals[r2+c2]))[4]   # the centre of nine samples - exactly what eliminates a lone hot pixel while his measured solid boxes keep their exact values
                        vals = med_vals
                        if not getattr(_fits_rasterize, "_med_noted", False):   # one process-wide console note like every other one-shot here; the pass itself stays silent per file so his log never fills with duplicate lines
                            _fits_rasterize._med_noted = True
                            log.info("FITS preview applies a 3x3 median denoise to bias-corrected sensor frames in their own signal space - plain grayscale on the raw plane, mosaicked frames per-channel AFTER demosaic (a raw-Bayer window mixes channels and used to wash color) - isolated hot pixels drop out; one-time cost per new file, the cached PNG then stays")
                    try:
                        from PIL import Image    # lazy on purpose - same zero-dependency contract as every preview wheel here (file_preview=0 imports nothing at all)
                    except ImportError:
                        log.warning("FITS preview unavailable - Pillow not importable; pip install pillow")
                        return False
                    import math as _math, random as _rnd   # v2.8rc3: ONE shared stretch mapper for every pixel path below (Bayer demosaic R/G/B + float/uint8/int grayscale) instead of four duplicated min/max/k/to8 blocks that each re-derived the same floor clamp - a bug in one used to stay hidden behind the other three
                    if bitpix in (-16, -32, -64):   # only IEEE float widths can carry NaN/Inf at all (flat/dark subtraction math produces them); integer widths pass straight through untouched and keep C-speed min/max semantics via the shared mapper below
                        finite = [v for v in vals if _math.isfinite(v)]
                    else:
                        finite = vals
                    if not finite:
                        lo_all = hi_ref = med_est = 0.0
                    else:
                        lo_all = min(finite); hi_raw = max(finite)   # v2.8rc3 his call - raw extremes kept aside as the fallback ceiling while the working white point gets aggressive...
                        _samp = sorted(_rnd.Random(2880).sample(finite, min(len(finite), 4096))) if len(finite) >= 32 else list(finite)   # deterministic median estimate from a bounded sample - sorting an 8.4M-pixel tuple outright would cost more than the whole one-time rasterise is worth, and the fixed seed keeps a given file's stretch byte-reproducible forever
                        med_est = _samp[len(_samp)//2] if len(_samp) >= 3 else lo_all
                        hi_ref = (_samp[-100:] if len(_samp) >= 3 else list(finite))[len(_samp[-100:])//2]   # ...the white point is now the MEDIAN of the ~100 brightest sampled values instead of the single hottest pixel, so one saturated sensor cell can no longer own the entire stretch range and crush everything below it...
                        if hi_ref <= med_est: hi_ref = hi_raw   # ...degenerate bimodal frames where that robust ceiling fails to clear its own black point fall back to raw max rather than divide by zero inside byte_of's log/asinh denominator; flat frames still land lo==hi and keep the mid-gray contract
                        _bpq = 0.55   # v2.8.0: hardcoded validated black-point quantile (2.9.0 fork keeps the knob)
                        black_pt = _samp[min(len(_samp) - 1, max(0, int(_bpq * (len(_samp) - 1))))] if len(_samp) >= 3 else med_est
                        if black_pt >= hi_ref:
                            # v2.8rc5: the white point is the MEDIAN of the top-100, so a dial pushed near 1.0 lands at or above it (sample max >= that median by construction) - instead of snapping the black point back to the median (which made 1.0 a no-op), RAISE the effective ceiling to one ADU over the dial value: everything below the brightest sample then reads pure black, exactly the "1 = top 4096 of black" contract
                            if hi_ref > lo_all: hi_ref = black_pt + 1.0
                            else: black_pt = med_est   # flat frame (lo==hi) - keep the mid-gray contract untouched
                    def byte_of(v):    # maps one corrected physical value to an 8-bit byte in the resolved curve - flat frames fall out mid-gray, every below-black-point pixel is pure [0], and the ceiling stays a plain 255 in all three curves; both the Bayer R/G/B path and the grayscale L path funnel through here unchanged
                        if hi_ref == lo_all: return 127   # flat frame - mid-gray is the only honest render (unchanged)
                        u = (v - black_pt) / (hi_ref - black_pt)   # v2.8.0: hardcoded validated asinh stretch (2.9.0 fork keeps the curve/alpha knobs) - black point is the 0.55 quantile of the sample, white point stays the robust top-100 median
                        if u <= 0.0: return 0
                        t = _math.asinh(50.0 * u) / _math.asinh(50.0)
                        return min(255, int(t * 255 + 0.5))
                    if bayerpat is not None and naxis == 2:   # a raw Bayer-mosaicked sensor frame, not already-demosaiced luminance - vals (bias/scale already applied above) holds ONE interleaved channel per pixel in the pattern's phase order, so we must un-mosaic it into true RGB rather than stretch it as plain grayscale like every non-mosaicked FITS below this branch
                        w2 = max(0, (nax1 - xbayroff)) // 2    # how many whole 2x2 blocks fit horizontally from the declared phase offset onward
                        h2 = max(0, (nax2 - ybayroff)) // 2    # ...and vertically; an odd trailing row/column simply drops out since a partial block can't form - exactly the "resize to half on both axes" rule, no clamped edge-copying needed for a first-pass un-mosaic
                        if w2 < 1 or h2 < 1:
                            return False   # offset pushed us past every complete block - nothing demosaic-able remains
                        r_idx = g_idx = b_idx = None   # which corner position holds each channel per this exact pattern string - one lookup table shared by all four standard Bayer arrangements instead of four duplicated branches
                        for ch_i, ch in enumerate(bayerpat):   # bayerpat is row-major: char0=TL,char1=TR,char2=BL,char3=BR within one 2x2 block
                            if ch == "R": r_idx = ch_i
                            elif ch == "B": b_idx = ch_i
                            elif ch == "G" and g_idx is None: g_idx = ch_i   # first G corner; the SECOND 'G' (always on the opposite diagonal) gets collected separately below for the average - a valid Bayer pattern guarantees exactly two, never adjacent
                        if r_idx is None or b_idx is None or g_idx is None:
                            return False       # malformed pattern string somehow passed the 4-char RGBG-character check above - don't render garbage silently
                        def corners(pat_s):    # resolve one pattern string to its four corner positions (R, G-first, B, G-other) - callable per candidate so a phase-flipped neighbour panel re-derives its own map instead of duplicating this lookup twice
                            rr = gg = bb = None
                            for ch_i2, ch in enumerate(pat_s):
                                if ch == "R": rr = ch_i2
                                elif ch == "B": bb = ch_i2
                                elif ch == "G" and gg is None: gg = ch_i2
                            return (rr, gg, bb, 3 - gg)   # the second G always sits exactly opposite on the same diagonal within one 2x2 Bayer block - a structural guarantee of the pattern itself
                        def corner_off(w):   # pattern char positions are row-major TL,TR,BL,BR - BL/BR sit one WHOLE raw row below their column pair, NOT two columns over (the old raw_corner added bare which to a single-row base, sampling the next block's top corners for every B and second-G fetch); this maps position -> true in-frame offset once per map so the pixel loop below stays pure addition
                            return w if w < 2 else nax1 + (w - 2)
                        def corner_offs(pat_s):
                            rr, gg, bb, go = corners(pat_s)
                            return (corner_off(rr), corner_off(gg), corner_off(bb), corner_off(go))
                        map_a = corner_offs(bayerpat)    # declared phase for the left/majority region
                        seam_blk = None              # output column where a phase discontinuity was MEASURED in pixel content; None keeps the old single-map demosaic untouched
                        if xbayroff == 0 and ybayroff == 0 and nax1 * nax2 >= 1_000_000:   # mosaicked multi-panel frames restart their own column parity at every panel edge, so the declared BAYERPAT is right on one panel and wrong on its neighbour - that wrong demosaic is exactly his flat red film spreading from the seam to the frame end. We measure that flip out of per-column class sums instead of trusting a single declared phase; small frames carry no panel structure worth scanning for at all
                            s0 = [0.0]*w2; s1 = [0.0]*w2; s2 = [0.0]*w2; s3 = [0.0]*w2    # per-column-pair slot sums in bias-corrected signal space, one array per 2x2 corner class - stride-8 sampled rows only (one even+odd row pair every 8), enough statistics for a clean sign-flip detection without re-walking all 8.4M pixels
                            row_y = 0
                            while row_y + 1 < nax2:
                                base_r = row_y * nax1; base_r2 = (row_y + 1) * nax1    # even row plus the odd row directly under it: one inner pass covers both row parities of a sampled pair exactly once
                                for k in range(w2):
                                    c0 = base_r + 2*k; s0[k] += vals[c0]; s1[k] += vals[c0+1]; s2[k] += vals[base_r2+2*k]; s3[k] += vals[base_r2+2*k+1]
                                row_y += 8
                            f_pref = [0.0]*(w2+1)   # prefix sums of D(k)=(s0+s1)-(s2+s3), the even-row slot sum minus the odd-row one measured per column pair: real mosaicked frames (his NGC7000 lights, verified on both uploads) stitch their panels with an ODD row offset, so from the seam column onward every 2x2 block's rows are parity-shifted and this difference flips sign across it - a step no scene brightness variation can fake, because shifting content between parities is a subtraction, not a scaling
                            f_abs_sum = 0.0
                            for k in range(w2):
                                fv = (s0[k]+s1[k]) - (s2[k]+s3[k]); f_abs_sum += abs(fv); f_pref[k+1] = f_pref[k]+fv
                            tol = max(8.0, f_abs_sum / w2)   # typical |F| scale of THIS frame sets the acceptance bar - a flat dark never false-fires while a real phase step clears it by an order of magnitude
                            best_gap = 0.0; best_s = None
                            for s in range(((w2//8 + 1) & ~1), w2//2, 2):    # scan band 12.5%..50% of width on even column pairs only (a flip can never sit mid-block); his measured seam at output col ~497/498 is ~26% of 1928 pairs - inside the band with room to spare
                                lm = f_pref[s]/s; rm = (f_pref[w2]-f_pref[s])/(w2-s)
                                gap = abs(rm-lm) if s > 0 else abs(rm)
                                if gap > best_gap: best_gap, best_s = gap, s
                            if best_s is not None and best_gap >= tol:
                                seam_blk = best_s    # interface found in pixel content itself, not at a hard-coded fraction; his ground-truth measurement put this boundary at output col ~497/498 and both uploads resolve to pair 500 - the demosaic split below consumes it directly
                        map_b = corner_offs(bayerpat[2]+bayerpat[3]+bayerpat[0]+bayerpat[1]) if seam_blk is not None else None    # the measured discontinuity swaps ROW parity (panels stitched with an odd row offset), so the right region's true pattern is the declared one with its two rows exchanged: TL<->BL and TR<->BR, i.e. chars 0<->2 and 1<->3 - GRBG becomes BGGR exactly, nothing else changes
                        if _np is not None:   # v3.0.0RC4: numpy fast path lives in the tb_fits plugin - same pipeline vectorized; any failure falls through to the untouched pure-python loops below
                            m = _plugin_map_get().get(".fits")
                            if m is not None and hasattr(m, "bayer_np"):
                                try:
                                    if m.bayer_np(_np, vals, nax1, nax2, w2, h2, xbayroff, ybayroff, map_a, map_b, seam_blk, lo_all, black_pt, hi_ref, dst,
                                                  poststretch=_fits_poststretch, sky_smooth=_fits_sky_smooth):
                                        return True
                                except Exception:
                                    log.warning("fits numpy fast path failed - falling back to pure-python loops", exc_info=True)
                        rgb_f = [0.0] * (w2 * h2 * 3)   # v2.8rc3 fix: demosaic lands in physical-signal FLOAT space first instead of straight into stretched bytes - the median denoise has to run on true R/G/B channel planes BEFORE byte_of, because a raw-Bayer-space window mixes channels (the washed-color / crushed-contrast defect), and filtering AFTER stretch would also eat point sources out of 8-bit data
                        for out_idx in range(w2 * h2):
                            m = map_b if (map_b is not None and (out_idx % w2) >= seam_blk) else map_a    # every output column at/after the measured interface demosaics with the row-flipped corner offsets, everything before keeps the declared ones - his x:0..497 good / 498-onwards film measurement maps onto exactly this split
                            base = ybayroff + 2 * (out_idx // w2); base = base * nax1 + xbayroff + 2 * (out_idx % w2)
                            rgb_f[out_idx*3]   = vals[base+m[0]]
                            rgb_f[out_idx*3+1] = (vals[base+m[1]]+vals[base+m[3]])*0.5    # the two G corners averaged in physical-signal space - "average first, scale after" is unchanged by the seam split
                            rgb_f[out_idx*3+2] = vals[base+m[2]]   # R/G/B triplets interleaved exactly as PIL's RGB mode expects downstream
                        _sst = max(1, (w2 * h2) // 4096)   # v2.8RC3 same deterministic stride as every stats pass here - the RAW demosaiced planes must be sampled BEFORE median subtraction floors half of them at zero or the smooth's noise calibration reads the floor instead of signal
                        _raw_samp = [[rgb_f[i*3+ch] for i in range(0, w2*h2, _sst)] for ch in range(3)]   # ~4096 floats per channel - trivial against the 8M-pixel demosaic loop already paid above
                        msub_on = True   # v2.8.0: always on (validated) - per-channel sky-median subtraction in LINEAR space before stretch (2.9.0 fork keeps the knob)
                        if msub_on:
                            step = max(1, (w2 * h2) // 4096)   # deterministic grid-stride sample of at most ~4096 positions per channel - stable median estimate with no RNG and no full-plane second touch, reproducible byte-for-byte like every stats pass in this file
                            med_c = []
                            for ch in range(3):
                                samp_c = [rgb_f[i*3+ch] for i in range(0, w2*h2, step)]
                                med_c.append(sorted(samp_c)[len(samp_c)//2])   # exact np.median equivalent on the sample: centre of the sorted draw
                            for i in range(w2 * h2):
                                v0 = rgb_f[i*3]   - med_c[0]; rgb_f[i*3]   = v0 if v0 > 0.0 else 0.0   # max(0, channel - median) exactly per his snippet... 
                                v1 = rgb_f[i*3+1] - med_c[1]; rgb_f[i*3+1] = v1 if v1 > 0.0 else 0.0   # ...floor at zero so sub-median sky is pure black, no film...
                                v2 = rgb_f[i*3+2] - med_c[2]; rgb_f[i*3+2] = v2 if v2 > 0.0 else 0.0   # ...and every plane now shares the same zero point before the stretch lifts them
                            gtail = []   # v2.8rc3 straight-logic per his call - one top ~100 median per channel plane of the post-subtract residuals, the bright level each channel actually carries after sky subtraction...
                            for ch in range(3):
                                _t_all = sorted(rgb_f[i*3+ch] for i in range(0, w2*h2, step))   # same stride as the subtraction sample above - bounded and deterministic like every stats pass here
                                _tail = _t_all[-100:] if len(_t_all) >= 3 else list(_t_all)
                                gtail.append(_tail[len(_tail)//2])
                            _rb_mid = (gtail[0] + gtail[2]) * 0.5    # neutral target: the red/blue midpoint is where balanced white sits on this frame...
                            auto_g = (_rb_mid / gtail[1]) if (gtail[1] > 1e-9 and _rb_mid > 1e-9) else 1.0   # ...how much green must scale to reach exactly that balance - THIS is the best violet/green ballance he asked for at factor one, calculated from the pixels themselves instead of a hard-coded guess...
                            gboost = min(8.0, max(0.0, auto_g * 0.95))   # v2.8.0: hardcoded validated 0.95 green multiplier on the auto-calibrated baseline (2.9.0 fork keeps the knob)
                            if gboost != 1.0:
                                for i in range(w2 * h2): rgb_f[i*3+1] *= gboost    # ...multiplying post-subtract signal scales nebulosity green while sky stays at its zero point; stars get their G plane lifted too so near-white points stop tipping violet - write \"fits_green_boost\": x in config.json to dial it up or down, 1.0 turns the pass off entirely
                            _hp_cand = {}   # ---- v2.8.0r2 hot-pixel one-pass detector (pure-python twin of the fast-path block above): candidacy is (lo2 < 8.0) AND (hi > 64.0) with NO isolation gate any more, so touching/clustered hot pixels (his R/G/B "maps") qualify too; candidates are grouped into 8-connected components, a component is accepted only when it is compact (<= 8 members - star cores are bigger) AND flat-topped (max-min hi spread < 24.0 ADU - star cores and nebula edges have a gradient); accepted members are replaced by the average of their 8 neighbours, excluding siblings of the same accepted component. In-place writes are safe: a neighbour that is read is never an accepted member (siblings are excluded) and only accepted positions are ever written, so no already-replaced value leaks into a replacement window. Runs BEFORE the pool refit so the mapper endpoints follow the cleaned data. Gates are ADU thresholds in this linear signal space ----
                            if w2 >= 3 and h2 >= 3:
                                _hp_g2 = w2 * 3
                                for y in range(1, h2 - 1):
                                    base = y * _hp_g2
                                    for x in range(1, w2 - 1):
                                        i3 = base + x*3
                                        r, g, b = rgb_f[i3], rgb_f[i3+1], rgb_f[i3+2]
                                        hi = r if r > g else g
                                        if b > hi: hi = b
                                        lo2 = (r + g + b) - hi - (r if r < g and r < b else (g if g < b else b))   # second-largest of the three without a sort
                                        if lo2 < 8.0 and hi > 64.0:
                                            _dom = 0 if (r >= g and r >= b) else (1 if g >= b else 2)   # v2.8.0r3: dominant channel (argmax, first wins - mirrors np.argmax)
                                            _hp_cand[y * w2 + x] = (hi, _dom)   # two channels at the zero floor AND one clear spike
                            if _hp_cand:
                                cid = {}   # flat index -> itself (accepted) or -1 (rejected); absent = not a candidate at all
                                for seed in list(_hp_cand):
                                    if seed in cid: continue   # already grouped by an earlier seed
                                    ds = _hp_cand[seed][1]   # seed's dominant channel - the whole component is same-channel
                                    comp = [seed]; cid[seed] = seed; frontier = [seed]
                                    while frontier:
                                        nf = []
                                        for kk in frontier:
                                            yy = kk // w2; xx = kk % w2
                                            for dy in (-1, 0, 1):
                                                for dx in (-1, 0, 1):
                                                    if dy or dx:
                                                        ny = yy + dy; nx = xx + dx
                                                        if 0 <= ny < h2 and 0 <= nx < w2:
                                                            fp = ny * w2 + nx
                                                            if fp in _hp_cand and fp not in cid and _hp_cand[fp][1] == ds:
                                                                cid[fp] = seed; comp.append(fp); nf.append(fp)
                                        frontier = nf
                                    ok = len(comp) <= 8   # too big for a hot cluster - star core or nebula edge, leave it alone
                                    if ok and len(comp) > 4:   # v2.8.0r4: flatness gate only for 5-8 px groups (twin of the fast-path r4 change)
                                        hv = [_hp_cand[p][0] for p in comp]
                                        ok = (max(hv) - min(hv)) < 24.0   # flat-topped: no gradient across the group - a gradient means real signal, not a hot cluster
                                    for p in comp: cid[p] = p if ok else -1   # rejected members stay untouched and no longer count as siblings for other members' averages
                                    for p in (comp if ok else ()):
                                        yy = p // w2; xx = p % w2
                                        s0 = s1 = s2 = 0.0; n = 0
                                        for dy in (-1, 0, 1):
                                            for dx in (-1, 0, 1):
                                                if dy or dx:
                                                    ny = yy + dy; nx = xx + dx
                                                    fp = ny * w2 + nx
                                                    if 0 <= ny < h2 and 0 <= nx < w2 and cid.get(fp, -1) >= 0: continue   # exclude sibling cluster members from the average
                                                    j3 = (ny * w2 + nx) * 3
                                                    s0 += rgb_f[j3]; s1 += rgb_f[j3+1]; s2 += rgb_f[j3+2]; n += 1
                                        if n:
                                            i3 = p * 3
                                            rgb_f[i3] = s0 / n; rgb_f[i3+1] = s1 / n; rgb_f[i3+2] = s2 / n
                            pool = [x for i in range(0, w2*h2, step) for x in rgb_f[i*3:i*3+3]]   # v2.8rc3 refit: the mapper's endpoints must follow the post-subtract data - after zeroing each plane at its own median (and lifting green by fits_green_boost), real nebulosity sits just above zero while byte_of's black point is still fitted to pre-subtract sky level and hard-clips every residual below it (his \"nebula gone, only stars remain\" report); re-sampling here makes the stretch span exactly the surviving signal instead
                            if pool:
                                _p_sorted = sorted(pool)   # v2.8rc3 his call - one sort feeds everything below: median black point AND aggressive-max ceiling off the same ordered list, no second scan...
                                med_est = _p_sorted[len(_p_sorted)//2]    # ...pooled post-subtract median stays the new black point; a fully flat subtracted frame lands on lo==hi and still falls out mid-gray through byte_of's unchanged check
                                _bp2 = _p_sorted[min(len(_p_sorted) - 1, max(0, int(0.55 * (len(_p_sorted) - 1))))]   # v2.8.0: hardcoded 0.55 quantile (2.9.0 fork keeps the knob)
                                _rb_pool = [rgb_f[i*3+ch] for ch in (0, 2) for i in range(0, w2*h2, step)]   # v2.8rc3 - the white-point tail must be fitted off RED/BLUE residuals ONLY: pooling the boosted green plane into hi_ref made numerator and denominator scale by fits_green_boost together so every value from 0.1 to 3.5 rendered byte-identical (his "still the same, too green at all of them" report) - R/B alone can never chase a gain applied to G...
                                _rb_sorted = sorted(_rb_pool)   # ...one extra bounded sort per render is nothing against the 8M-pixel demosaic loops already paid here
                                hi_ref = _rb_sorted[-100:][(min(len(_rb_sorted), 100)) // 2]   # ...and the residual's white point is the MEDIAN of the ~100 brightest RED/BLUE values - lifted greens overshoot it into honest byte-clipping instead of dragging the ceiling up with them, so his fits_green_boost dial finally moves the picture one step per value - one blown star can no longer stretch the whole range out and starve the nebulosity below it; index stays INSIDE the tail itself (min(n,100)//2) - an offset computed against the full list length would walk far past the end of a 100-element slice on any real image
                                if hi_ref <= med_est: hi_ref = _p_sorted[-1]   # ...same degenerate-frame fallback as the pre-msub pass, raw max taken from this very sorted list
                                med_est = _bp2   # v2.8rc5: dial re-applied AFTER the R/B white-point refit - the refit would otherwise overwrite it; the dial value IS the black point at every position, and at/above the white point the ceiling is raised one ADU over it (mirror of the fast-path rule)
                                if hi_ref <= med_est and hi_ref > lo_all: hi_ref = med_est + 1.0
                                lo_all = _p_sorted[0]    # reassigned in this same function scope so byte_of's closure reads the fresh values at call time - no second mapper to maintain (min == first element of the sort already done above)
                        _sm_v = 0.55   # v2.8.0: hardcoded validated linear-space smooth strength (2.9.0 fork keeps the fits_smooth knob)
                        wide_on = False   # v2.8.0: hardcoded 3x3 window (2.9.0 fork keeps fits_wide5)
                        if _sm_v > 0:
                            sig_max = 0.0
                            for _rs in _raw_samp:    # auto-calibrate the range sigma off the RAW pre-subtract demosaiced planes captured right after the demosaic loop - post-subtraction MAD would read the zero floor as structure and calibrate dead, so signal must be sampled before msub floors it...
                                if not _rs:
                                    continue
                                _srt = sorted(_rs)
                                m0 = _srt[len(_srt)//2]
                                dev = sorted(abs(x - m0) for x in _rs)   # MAD around the sample median, robust to star spikes and hot pixels like every other stats pass in this file...
                                sig_max = max(sig_max, dev[len(dev)//2] * 1.4826)   # ...MAD times 1.4826 is the normal-scale sigma; noisiest channel wins so all three planes share one consistent smoothing reach
                            s_eff = (sig_max if sig_max > 1e-9 else 1.0) * _sm_v   # straight logic per his green_boost call: value ONE means exactly the auto-calculated strength from THIS frame's own pixels, x means x-times that averaging reach before an edge starts gating neighbours off; dead-flat frames floor at one ADU so the math stays defined (all-zero differences already weigh full and render unchanged)
                            npix = w2 * h2
                            if npix > 8_000_000 and w2 >= 8 and h2 >= 8:   # pure-Python cost guard - v2.8RC3: was 2M, which a plain 3856x2180 sensor frame just tripped AFTER the half-res demosaic (1928x1090 = 2.1M), box-averaging it down to a 482x272 miniature on the big card; the gate pass above already runs a 3x3 median over this same 2.1M grid in one render without complaint, so the real downscale threshold is 8M pixels - only 8K-class sensors pay minutes here and get the stride-4 grid; everything else smooths at the full half-res demosaic grid end-to-end
                                wq = (w2 - 4) // 4 + 1
                                hq = (h2 - 4) // 4 + 1
                                _sf = [0.0] * (wq * hq * 3)
                                for qy in range(hq):
                                    r0 = (qy*4)*w2*3; r1 = ((qy*4)+1)*w2*3; r2 = ((qy*4)+2)*w2*3; r3 = ((qy*4)+3)*w2*3   # the four source rows feeding one box row...
                                    for qx in range(wq):
                                        cx3 = qx * 12
                                        o = (qy*wq + qx) * 3
                                        _sf[o]   = ((rgb_f[r0+cx3]     + rgb_f[r0+cx3+3]   + rgb_f[r0+cx3+6]    + rgb_f[r0+cx3+9])     + (rgb_f[r1+cx3]     + rgb_f[r1+cx3+3]   + rgb_f[r1+cx3+6]    + rgb_f[r1+cx3+9])     + (rgb_f[r2+cx3]     + rgb_f[r2+cx3+3]   + rgb_f[r2+cx3+6]    + rgb_f[r2+cx3+9])     + (rgb_f[r3+cx3]     + rgb_f[r3+cx3+3]   + rgb_f[r3+cx3+6]    + rgb_f[r3+cx3+9])) * 0.0625
                                        _sf[o+1] = ((rgb_f[r0+cx3+1]   + rgb_f[r0+cx3+4]   + rgb_f[r0+cx3+7]    + rgb_f[r0+cx3+10])   + (rgb_f[r1+cx3+1]   + rgb_f[r1+cx3+4]   + rgb_f[r1+cx3+7]    + rgb_f[r1+cx3+10])   + (rgb_f[r2+cx3+1]   + rgb_f[r2+cx3+4]   + rgb_f[r2+cx3+7]    + rgb_f[r2+cx3+10])   + (rgb_f[r3+cx3+1]   + rgb_f[r3+cx3+4]   + rgb_f[r3+cx3+7]    + rgb_f[r3+cx3+10])) * 0.0625
                                        _sf[o+2] = ((rgb_f[r0+cx3+2]   + rgb_f[r0+cx3+5]   + rgb_f[r0+cx3+8]    + rgb_f[r0+cx3+11])   + (rgb_f[r1+cx3+2]   + rgb_f[r1+cx3+5]   + rgb_f[r1+cx3+8]    + rgb_f[r1+cx3+11])   + (rgb_f[r2+cx3+2]   + rgb_f[r2+cx3+5]   + rgb_f[r2+cx3+8]    + rgb_f[r2+cx3+11])   + (rgb_f[r3+cx3+2]   + rgb_f[r3+cx3+5]   + rgb_f[r3+cx3+8]    + rgb_f[r3+cx3+11])) * 0.0625   # ...the sixteen same-channel samples of one full box averaged before the smooth sees them - downsampling alone already averages part of the grain away and bounds the pure-Python pass cost to a few seconds
                            else:
                                wq, hq, _sf = w2, h2, rgb_f   # small frames keep native resolution end-to-end; the same downstream code below just runs over whatever grid landed here
                            inv_s2 = 1.0 / (s_eff * s_eff)
                            wr = 1   # v2.8.0: hardcoded 3x3 window (2.9.0 fork keeps fits_wide5)
                            offs = [(dy, dx) for dy in range(-wr, wr + 1) for dx in range(-wr, wr + 1) if (dy or dx)]   # ...window offsets built once per render - radius one is the exact eight-neighbour set the pass shipped with, so a fits_smooth-only config renders byte-for-byte what it rendered before this option existed
                            _new = [0.0] * (wq * hq * 3)   # double-buffered: every window must read THIS stage's input plane unchanged - an in-place sequential update would cascade the blur down-right along scan lines exactly like the byte-space median above refuses to do
                            for oy in range(hq):
                                ybase = oy * wq
                                for ox in range(wq):
                                    nidx = []   # v2.8RC3 - neighbour base indices (already times three) resolved ONCE per pixel outside the channel loop...
                                    for dy, dx in offs:      # ...the clamp and row math cost is shared across all three channels instead of repeated three times per window position
                                        ny = oy + dy
                                        if ny < 0: ny = 0   # clamped edge rows - boundary pixels get a degenerate window of their own row never an out-of-bounds read, exactly like the fixed y0/x2 lines did for radius one
                                        elif ny >= hq: ny = hq - 1
                                        nx = ox + dx
                                        if nx < 0: nx = 0   # ...same clamp on left/right borders
                                        elif nx >= wq: nx = wq - 1
                                        nidx.append((ny * wq + nx) * 3)
                                    ci = (ybase + ox) * 3
                                    for ch in range(3):
                                        v = _sf[ci+ch]
                                        acc = 0.0; wsum = 0.0   # the centre carries weight one by construction below: output stays a convex blend of its own window so nothing amplifies, and stars pinned at the byte ceiling keep their exact values when every neighbour gates off
                                        for nb in nidx:      # ...same-channel neighbours gated on value difference only...
                                            u = _sf[nb+ch]   # R/G/B triplets interleaved as everywhere else - one base index plus the channel offset lands exactly on this pixel's same-channel neighbour
                                            d = v - u; d = -d if d < 0.0 else d   # hat kernel one minus (d/s) squared...
                                            if d < s_eff: q = d*d*inv_s2; wgt = 1.0 - q; acc += wgt*u; wsum += wgt   # ...flat noise content blends toward its neighbourhood mean, any real edge whose neighbours differ by more than s_eff drops to zero weight and stays exactly where it is
                                        _new[ci+ch] = (v + acc) / (1.0 + wsum)
                            _s8 = bytearray(wq * hq * 3)
                            for i in range(wq * hq):    # byte_of maps the smoothed low-res signal with the SAME endpoints fitted from the full-res post-subtract pool above - averaging before stretch shifts values by less than one noise sigma so the mapper's black point / log curve / ceiling stay exactly valid on the averaged grid too
                                _s8[i*3]   = byte_of(_new[i*3])
                                _s8[i*3+1] = byte_of(_new[i*3+1])
                                _s8[i*3+2] = byte_of(_new[i*3+2])   # R/G/B in the exact order PIL's RGB mode expects, no post-conversion channel shuffle needed
                            _fits_poststretch(_s8, wq, hq, 3)   # stage-2 display-space passes run on the smoothed grid too so a hand-set denoise/contrast value behaves identically regardless of which variant renders
                            _fits_sky_smooth(_s8, wq, hq, 64.0)   # v2.8.0: hardcoded grain smoothing on the smoothed-grid exit (2.9.0 fork keeps the knob)
                            im = Image.frombytes("RGB", (wq, hq), bytes(_s8))
                            rgb = im   # no width-cap resize needed: downsampling already lands below the 1920 cap and small native-res frames are far below it - the browser card stretches whatever this PNG carries exactly like every other preview
                            rgb.save(dst, "PNG")
                            return True   # mosaicked + smoothed frame renders through here and never falls through to the plain-grayscale stretch below at all
                        rgb8 = bytearray(w2 * h2 * 3)
                        for i in range(w2 * h2):    # byte_of now maps already-denoised signal - one shared mapper unchanged, flat frames / black floor / plain 255 ceiling all behave exactly as before
                            rgb8[i*3]   = byte_of(rgb_f[i*3])
                            rgb8[i*3+1] = byte_of(rgb_f[i*3+1])
                            rgb8[i*3+2] = byte_of(rgb_f[i*3+2])    # R/G/B in the exact order PIL's RGB mode expects, no post-conversion channel shuffle needed
                        _fits_poststretch(rgb8, w2, h2, 3)   # v2.8rc3 stage-2 (non-linear): green cap toward (R+B)/2 -> thresholded median denoise -> S-curve contrast LUT -> saturation lift, all in display byte space AFTER the stretch - his filter-order rule 2; every op is a no-op when its config knob reads 0 so plain frames stay byte-for-byte
                        _fits_sky_smooth(rgb8, w2, h2, 64.0)   # v2.8.0: hardcoded grain smoothing on the full-res slow-path exit (2.9.0 fork keeps the knob)
                        im = Image.frombytes("RGB", (w2, h2), bytes(rgb8))
                        rgb = im
                        if w2 > 1920:
                            rgb = rgb.resize((1920, max(2, int(h2 * 1920 / w2))), Image.LANCZOS)
                        rgb.save(dst, "PNG")
                        return True   # mosaicked frames render straight through this path and never fall through to the plain-grayscale stretch below at all
                    if bitpix in (-32, -64):
                        buf8 = bytearray(byte_of(v) if _math.isfinite(v) else (255 if v > 0 else 0) for v in vals)   # any non-finite positive value (+Inf) IS a fully-saturated pixel -> max white, never wraps to black; NaN/-Inf carry no usable signal either direction -> honest black
                    else:
                        buf8 = bytearray(byte_of(v) for v in vals)   # uint8 + signed/unsigned integer widths all route through the one shared mapper - bias-corrected astro frames get the log stretch, plain data keeps linear min..max with zero floor, flat frames fall out as mid-gray inside byte_of itself
                    _fits_poststretch(buf8, nax1, nax2, 1)   # v2.8rc3 stage-2 in grayscale too - median + contrast apply to the single L channel, saturation is skipped automatically (nch==1 has no chroma); bytearray instead of bytes because the passes rewrite it in place
                    im = Image.frombytes("L", (nax1, nax2), buf8)      # L mode accepts the byte buffer directly; convert + ceiling mirror every other bitmap route in this file
                    rgb = im.convert("RGB")
                    if nax1 > 1920:
                        rgb = rgb.resize((1920, max(2, int(nax2 * 1920 / nax1))), Image.LANCZOS)   # same width cap the GDI+/Pillow routes apply - no multi-megapixel card images
                    rgb.save(dst, "PNG")
                    return True
                elif not getattr(_fits_rasterize, "_big_warned", False):
                    _fits_rasterize._big_warned = True
                    log.warning("FITS preview of %s skipped - the first image HDU holds %d pixels outside the 4..%.0fM renderable window; frames that big stay download-only",
                                os.path.basename(src), npix, MAX_PIX // 1_000_000)
            if data_len:                       # exactly ONE advance per non-rendering iteration - every path above either RETURNed or falls through here once and only once
                f.seek(end_abs + padded, 0)    # jump this unrenderable array (cube / table / compressed extension / NAXIS=0 header-only) whole; absolute seek from the true pixel start keeps the cursor on the next header's real offset even when that data unit began mid-block like a lone primary array does
        return False   # walked every HDU and found nothing renderable (header-only files, all-extension cubes) -> honest download-only card


def _is_archive_name(name: str) -> bool:
    """v2.5.0: an archive container OR one of its split volumes (backup.zip.001 / backup.tar.z01).

    Used both where the preview type is assigned at post time and by the ?list=1 gate, so a
    posted volume part gets the same 'split hint' card as a regular .zip."""
    low = name.lower()
    # compression wrappers (.gz / .tgz) are NOT containers - they cannot have split
    # volume parts, so only zip/tar bases qualify here; their previews still work.
    if low.endswith((".zip", ".tar")):
        return True
    head, dot, last = low.rpartition(".")
    # NNN-style (zip parts) and zNN-style (WinZip .z01 / tarball .z01 splits) on a container base
    if not dot or not (last.isdigit() or (len(last) > 2 and last[0] == "z" and last[1:].isdigit())):
        return False
    return head.endswith((".zip", ".tar"))


MEDIAINFO_EXTS = (".avi", ".mkv", ".mka", ".wma", ".mpg", ".mpeg")   # v3.0.0RC1: the stage-2 containers - the /media/ transcode route's guard shares this one tuple; v3.0.0RC4: metadata + encode moved to _plugins/tb_media.py, core keeps only the ext guard + the encode lock
_MEDIA_ENC_LOCK = threading.Lock()   # v3.0.0RC2: guards the .part.webm lock-file claim so two probes never stack duplicate ffmpeg processes on one file (the encode itself lives in _plugins/tb_media.py since RC4)


# ---------------------------------------------------------------------------
# v3.0.0 plugin-pack bootstrap - the FROZEN exe consumes plugins.zip /
# plugins_ffmpeg.zip: drop them next to the exe and the FIRST start unpacks them
# into _plugins/ and deletes the zip; no manual unzipping. Both packs are
# flat-rooted: everything inside lands directly under _plugins/ (tb_*.py glue +
# wheels from plugins.zip, _libs/ffmpeg/ffmpeg.exe + LICENSE/SOURCE from
# plugins_ffmpeg.zip). Idempotent: only acts while a pack zip still sits next to
# the exe, and a failed extraction keeps its zip so the next start retries.
# A SOURCE run (python app.py) never consumes the zips - next to the source tree
# they are the permanent distribution copies (git-tracked), re-packed only when
# plugins change; _plugins/ there is maintained by the dev, not by the unpacker.
# ---------------------------------------------------------------------------
_PLUGIN_PACKS = ("plugins.zip", "plugins_ffmpeg.zip")

def _unpack_plugin_packs():
    if not getattr(sys, "frozen", False):
        return  # source run - the zips stay, _plugins/ is already maintained on disk
    for pack in _PLUGIN_PACKS:
        src = os.path.join(BASE_DIR, pack)
        if not os.path.isfile(src):
            continue
        try:
            os.makedirs(PLUGIN_DIR, exist_ok=True)
            with zipfile.ZipFile(src) as zf:
                zf.extractall(PLUGIN_DIR)
        except (OSError, zipfile.BadZipFile) as e:
            log.warning("%s unpack into %s failed (%s) - zip kept, next start retries", pack, PLUGIN_DIR, e)
            continue
        try:
            os.remove(src)
        except OSError as e:
            log.warning("%s unpacked but could not be removed: %s", pack, e)
        log.info("%s unpacked into %s - zip removed, plugins ready", pack, PLUGIN_DIR)


# ---------------------------------------------------------------------------
# v3.0.0RC3 plugin registry - per-format preview plugins in tiltboard/_plugins/
#
# A plugin is a thin tb_<fmt>.py module exposing SUPPORTS = [".ext", ...] and
# listing(real, name, full=False) -> HTML fragment (same contract the core used
# inline). Heavy wheels (python-pptx, py7zr, ...) stay host-installed and are
# imported LAZILY inside listing(), so a plugin file with no matching library on
# disk costs nothing at startup - the zero-dependency model holds: no _plugins/
# folder, no SUPPORTS match, and the core never imports anything extra.
# ---------------------------------------------------------------------------
_plugin_map = None   # ext -> module, built once on first use (restart to re-scan)

def _plugin_map_get():
    global _plugin_map
    if _plugin_map is None:
        _plugin_map = {}
        try:
            names = sorted(os.listdir(PLUGIN_DIR)) if os.path.isdir(PLUGIN_DIR) else []
        except OSError:
            names = []
        if PLUGIN_DIR not in sys.path:
            sys.path.insert(0, PLUGIN_DIR)   # tb_*.py are flat modules, not a package
        for fn in names:
            if not (fn.startswith("tb_") and fn.endswith(".py")):
                continue
            try:
                m = importlib.import_module(fn[:-3])
                for e in getattr(m, "SUPPORTS", []):
                    _plugin_map[e.lower()] = m
            except Exception as e:
                log.warning("plugin %s failed to load: %s", fn, e)
        if _plugin_map:
            log.info("plugins loaded: %s", ", ".join(sorted(_plugin_map)))
    return _plugin_map

def _plugin_listing(ext, real, name, full=False):
    """Dispatch one preview request to the plugin that declares SUPPORTS ext.
    Any plugin-side explosion degrades to one honest card line, same shape as
    every other listing failure."""
    m = _plugin_map_get().get(ext)
    if m is None:
        return "preview plugin missing for %s - drop tb_*.py into _plugins/ or use download below" % esc(ext)
    try:
        return m.listing(real, name, full)
    except Exception as e:
        log.warning("%s plugin listing of %s failed: %s", ext, name, e)
        return "unreadable %s (%s) - download below" % (ext.lstrip("."), esc(e))

# v3.0.0RC6: the iframe glue, extracted from the html ?preview=1 splice into one shared constant so the
# eml doc (built whole, no splice) carries the SAME contract: user-select:none at the root, the tbSel class
# mirror fed by the parent's postMessage, and the directionless tb-dbl mousedown detector (two presses <1s =
# open/close the big card). v2.7RC1 preview anchoring lives here too: the card's half-scale viewport is a
# fixed narrow width, so fixed-size centred documents (mail tables align=center at 700-750px, flex-centred
# widget frames) would float in dead centring bands - the top-left-corner contract of every other small-card
# preview instead says fill from x=0 and trim right. Anchoring lives INSIDE the wrapped copy only; plain
# downloads keep raw centred bytes.
_TB_FRAME_GLUE = (b"<style>*,::before,::after{user-select:none!important;-webkit-user-select:none!important}"
                  b"html.tb-sel *,html.tb-sel ::before,html.tb-sel ::after{user-select:text!important;-webkit-user-select:text!important;cursor;text}"
                  b"table[align='center']{margin-left:0!important;margin-right:auto!important}"
                  b".viewport,[class*='viewport '],[class*=' viewport'],[class*='viewport$']{justify-content:flex-start!important}</style>"
                  b"<script>(function(){var last=0;window.addEventListener('message',function(ev){try{if(!ev.data||typeof ev.data!=='object')return;"
                  b"document.documentElement.classList.toggle('tb-sel',!!ev.data.tbSel)}catch(_){}});"
                  b"document.addEventListener('mousedown',function(e){"
                  b"try{if(document.documentElement.classList.contains('tb-sel'))return;if(e.button)return;"
                  b"if(e.target&&e.target.closest&&e.target.closest("
                  b"'video,audio'))return;}catch(_){}"
                  b"e.preventDefault();var t=Date.now(),d=t-last;last=d<1000?0:t;"
                  b"if(d<1000)try{parent.postMessage('tb-dbl','*')}catch(_){}},true);"
                  b"document.addEventListener('mouseup',function(){try{if(document.documentElement.classList.contains('tb-sel'))return;var s=getSelection&&getSelection();"
                  b"if(s)s.removeAllRanges()}catch(_){}},true);"
                  b"function tbReport(){try{parent.postMessage({tbH:Math.max(document.documentElement.scrollHeight,document.body?document.body.scrollHeight:0)},'*')}catch(_){}}"
                  b"addEventListener('load',tbReport);addEventListener('resize',tbReport);tbReport()})()</script>")

def _eml_listing(real: str, name: str, full: bool = False) -> bytes:
    """v3.0.0RC6: a pretty .eml view as a COMPLETE html document for the sandboxed preview iframe.
    Served by the ?eml=1 route (same iframe contract as the html preview: the doc carries the user-select/tbSel
    glue itself, so dblclick-forward, tb-dbl open and the big-card selection switch all come free).

    Zero new libraries - stdlib email only (lazy import inside this function, never at boot). Walk the MIME
    tree: text/html part is preferred as body (raw, untouched - its own CSS is the mail's design), text/plain
    is the fallback (escaped into <pre>); the header block (From/Subject/Date/To) is always rendered; attachments
    list at the bottom like the archive listing's content. full=True lifts the 20-line text cap for the big card.
    Parse failure degrades to the raw source in a <pre> - never a dead frame."""
    import email
    from email.header import decode_header, make_header

    def dec(v):
        try:
            return str(make_header(decode_header(v or "")))
        except Exception:
            return v or ""

    with open(real, "rb") as f:
        raw = f.read()
    try:
        msg = email.message_from_bytes(raw[:16 * 1024 * 1024], policy=email.policy.default)
    except Exception:
        return (b"<!doctype html><meta charset=utf-8><body style=\"background:transparent;color:inherit\">"
                b"<pre style=\"white-space:pre-wrap;word-break:break-all;margin:0;font:12px monospace\">"
                + html.escape(raw[:200000].decode("utf-8", "replace")).encode("utf-8") + b"</pre>")

    html_part, text_part, atts = None, None, []
    for part in msg.walk():
        ct = part.get_content_type()
        if part.get_content_disposition() == "attachment" or part.get_filename():
            atts.append((part.get_filename() or "(unnamed)", part.get_content_type(), len(part.get_payload(decode=True) or b"")))
            continue
        if ct == "multipart":
            continue
        if html_part is None and ct == "text/html":
            html_part = part
        elif text_part is None and ct == "text/plain":
            text_part = part
    if html_part is None and text_part is None:      # exotic part - take the first non-multipart leaf
        for part in msg.walk():
            if part.get_content_type() != "multipart":
                text_part = part
                break

    hdr = "".join(
        "<tr><td>%s</td><td>%s</td></tr>" % (html.escape(k), html.escape(dec(v)))
        for k, v in (("From", msg.get("From")), ("To", msg.get("To")),
                     ("Subject", msg.get("Subject")), ("Date", msg.get("Date"))) if v)

    if html_part is not None:
        body = html_part.get_content()
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")
        body_html = body
    else:
        try:
            txt = text_part.get_content() if text_part is not None else raw.decode("utf-8", "replace")
        except Exception:
            txt = raw.decode("utf-8", "replace")
        if not full:
            txt = "\n".join(txt.splitlines()[:20]) + "\u2026"
        body_html = "<pre style=\"white-space:pre-wrap;word-break:break-word;margin:0;font:inherit\">%s</pre>" % html.escape(txt)

    att_html = ""
    if atts:
        rows = "".join("<div style=\"padding:1px 0\">%s <span style=\"opacity:.55\">%s</span></div>"
                       % (html.escape(fn), html.escape("%s, %s" % (ct, "%.1f KB" % (n / 1024.0) if n < 1024 * 1024 else "%.1f MB" % (n / 1048576.0))))
                       for fn, ct, n in atts)
        att_html = ("<div style=\"margin-top:14px;padding-top:8px;border-top:1px solid rgba(128,128,128,.4)\">"
                    "<div style=\"opacity:.55;font-size:.72em;letter-spacing:.08em;text-transform:uppercase;margin-bottom:4px\">%s</div>%s</div>"
                    % ("%d attachment%s" % (len(atts), "" if len(atts) == 1 else "s"), rows))

    return (b"<!doctype html><html><head><meta charset=utf-8>" + _TB_FRAME_GLUE + b"</head>"
            b"<body style=\"margin:0;background:transparent;color:inherit;font-size:20px\">"
            b"<table style=\"border-collapse:collapse;font-size:20px;margin-bottom:10px\">%s</table>"
            b"<div style=\"font-size:20px;line-height:1.45;word-break:break-word\">%s%s</div></body></html>"
            # v3.0.0RC7: the doc carries its OWN base size (20px) instead of 12/13px - the small-card
            # iframe's zoom:.5 lands it on the 10px text contract exactly, and the big card's zoom:1
            # shows it at 20px, which reads bigger than the 12px mono text per the same contract
            % (hdr.encode("utf-8"), body_html.encode("utf-8"), att_html.encode("utf-8")))


def _office_text_listing(real: str, name: str, full: bool = False):
    """v2.7RC1 tier A: FORMATTED body text of a .pptx deck or ODF (.odt/.ods/.odp) document as an HTML fragment
    for the in-card preview slot - font size / bold / italic / color survive per run (inline <span> styling with
    true pt sizes), slides get "Slide N of M" separators; no extraction to disk, never raw binary on the client side.
    Small cards cap at ROW_BUDGET rows with an honest tail exactly like _archive_listing does; the zoom view re-fetches
    with full=True for the whole document (plus its own hard safety cap).

    .pptx needs python-pptx (lazy import; degrades to one honest card line + a one-shot log.warning when the wheel is
    absent, the exact pattern _archive_listing uses for py7zr/rarfile). ODF containers need nothing but stdlib
    zipfile + xml.etree: content.xml carries every paragraph/heading/table cell and styles.xml holds their font props."""
    ROW_BUDGET = 20      # small-card row cap - mirrors _archive_listing's capped-listing behaviour one-for-one
    HARD_CAP   = 3000    # pathological deck/document guard; applies even in full mode - an honest tail beats a memory blowout on the card canvas
    ext = os.path.splitext(name)[1].lower()

    def esc(t):
        return escape(str(t))

    def run_span(text, p):      # p = resolved props dict {f,size,b,i,c} - only positives emitted, lean markup otherwise
        style = ""
        if p.get("f"):    style += "font-family:'%s';" % p["f"].replace("'", "\\'")   # single-quoted form: names like Courier New need the space-safe quoting; any embedded quote escaped per css
        if p.get("size"): style += "font-size:%gpt;" % p["size"]   # css pt unit == true point size, no conversion guesswork
        if p.get("b"):    style += "font-weight:bold;"
        if p.get("i"):    style += "font-style:italic;"
        if p.get("c"):    style += "color:%s;" % p["c"]             # only ever a validated #hex or bare css colour name
        body = esc(text)
        return '<span style="%s">%s</span>' % (style, body) if style else body

    blocks = []   # one counted row each: a paragraph div, a table-row div or a slide separator

    def finish():   # shared tail assembly - the pptx branch returns through this BEFORE the ODF code below can run (that fall-through was the tier A bug); odf falls in after building its blocks
        nonlocal blocks
        if not blocks:
            return "no readable content - download below"
        n = len(blocks)
        if n > HARD_CAP:   # pathological deck/document guard applies even in full mode - an honest tail beats a memory blowout on the card canvas
            blocks = blocks[:HARD_CAP] + ['<div class="offmore">… truncated - full document via download below</div>']
        elif not full and n > ROW_BUDGET:   # small-card row budget mirrors _archive_listing's capped listing behaviour one-for-one
            blocks = blocks[:ROW_BUDGET] + ['<div class="offmore">… %d more rows</div>' % (n - ROW_BUDGET)]
        return "".join(blocks)

    if ext == ".pptx":
        # v3.0.0RC3: the pptx renderer moved out of the core into the plugin registry
        # (tiltboard/_plugins/tb_pptx.py). Same contract as before - HTML fragment, small card =
        # first slide + honest tail, full=1 = every slide, lib-missing degrades to one honest
        # card line + one-shot console warning - but the code (and its python-pptx lazy import)
        # now lives outside app.py. ODF keeps the core's finish() below.
        return _plugin_listing(ext, real, name, full)
    # .odt/.ods/.odp: pure stdlib - typography lives in styles.xml as named/auto style entries, so build that map first;
    # content.xml only ever references it by name. A malformed or missing styles.xml degrades to plain unstyled text,
    # never to a failed listing.
    TEXTNS   = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    STYLENS  = "urn:oasis:names:tc:opendocument:xmlns:style:1.0"
    FONONS   = "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
    TABLENS  = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    OFFICENS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    try:
        with zipfile.ZipFile(real) as z:
            content = ET.fromstring(z.read("content.xml"))
            styles_raw = z.read("styles.xml") if "styles.xml" in set(z.namelist()) else b""   # a minimal ODF writer can omit styles.xml entirely
    except Exception as e:
        return "unreadable odf (%s) - download below" % esc(e)

    def parse_style_entry(el):   # shared by both style sources - returns (own font props dict, parent style name or "") for one <style:style>/<style:auto-style> element
        props = {}
        tp = el.find("{%s}text-properties" % STYLENS)
        if tp is not None:
            mfs = re.match(r"^([\d.]+)\s*pt$", (tp.get("{%s}font-size" % FONONS) or "").strip())   # ODF lengths like "24pt" - only pt renders here, cm/in skipped silently
            if mfs: props["size"] = float(mfs.group(1))
            fnm = (tp.get("{%s}font-name" % STYLENS) or tp.get("{%s}font-family" % FONONS) or "").strip()   # LibreOffice writes style:font-name on text-properties; the fo:font-family fallback catches hand-rolled files
            if fnm and fnm.lower() not in ("open", "none"): props["f"] = fnm   # "open"/"none" are ODF's no-font sentinels - inherit instead of faking one
            fw = (tp.get("{%s}font-weight" % FONONS) or "").strip().lower()   # "bold", a number >= 600, or absent/normal
            if fw == "bold" or (fw.isdigit() and int(fw) >= 600): props["b"] = True
            fst = ((tp.get("{%s}font-style" % TEXTNS) or tp.get("{%s}font-style" % FONONS)) or "").strip().lower()   # spec quirk: font-style lives under the text namespace; a fallback read catches hand-rolled files
            if fst in ("italic", "oblique"): props["i"] = True
            col = (tp.get("{%s}color" % FONONS) or "").strip()    # "#RRGGBB" hex, an ODF colour name like "red", or absent -> inherit
            if re.match(r"^#[0-9A-Fa-f]{6}$", col): props["c"] = col.lower()
            elif re.match(r"^[A-Za-z]+$", col) and col not in ("inherit", "currentcolor", "transparent"): props["c"] = col.lower()   # a name css doesn't know the browser just drops - harmless
            umode = (tp.get("{%s}underline-mode" % TEXTNS) or "").strip().lower()   # v2.7RC4: ODF underlines are this text-properties pair - text:underline-mode none/single/all plus an optional underline-style; a bare style without mode is the hand-rolled spelling, explicit none always wins
            ustyle = (tp.get("{%s}underline-style" % TEXTNS) or "").strip().lower()
            if umode != "none" and (umode in ("single", "all") or (not umode and ustyle not in ("", "none"))): props["u"] = True
        bgp = el.find("{%s}table-cell-properties" % STYLENS)   # v2.7RC4 cell fill: LibreOffice writes style:background-color on table-cell-properties, hand-rolled files may spell it fo:-namespaced - either hex literal is a paintable solid background (gradient/hatch <style:background> children skip honestly like non-solid xlsx patterns do)
        if bgp is not None:
            bgc = (bgp.get("{%s}background-color" % STYLENS) or bgp.get("{%s}background-color" % FONONS) or "").strip()
            if re.match(r"^#[0-9A-Fa-f]{6}$", bgc): props["bg"] = bgc.lower()
        pp = el.find("{%s}paragraph-properties" % STYLENS)   # paragraph spacing lives here on the same style element - absent on character styles and most minimal writers, harmless either way
        if pp is not None:
            for key, attr in (("mt", "margin-top"), ("mb", "margin-bottom")):    # resolve()'s dict merge carries them down the chain exactly like size/b/i/c do
                ml = (pp.get("{%s}%s" % (FONONS, attr)) or "").strip()
                mmg = re.match(r"^(-?[\d.]+)\s*(pt|cm|mm|pc|in)$", ml)   # ODF length units - percent and named lengths skipped honestly like cm/in font sizes are
                if mmg:
                    v = float(mmg.group(1)) * {"pt": 1.0, "cm": 28.3465, "mm": 2.83465, "pc": 12.0, "in": 72.0}[mmg.group(2)]
                    if v > 0: props[key] = round(v, 2)
        tcp = el.find("{%s}table-cell-properties" % STYLENS)   # spreadsheet cell borders - LibreOffice writes either per-side fo:border-* attributes OR one CSS-style shorthand (fo:border="thin solid #000000"); both arrive FLAT so resolve()'s plain dict merge inherits side-by-side correctly instead of a child's partial edge set clobbering its parent's
        if tcp is not None:
            sh = (tcp.get("{%s}border" % FONONS) or "").strip()   # the shorthand only fills sides no per-side attribute already owns - explicit fo:border-top beats fo:border exactly like css specificity does
            for key, attr in (("bt", "border-top"), ("br", "border-right"), ("bb", "border-bottom"), ("bl", "border-left")):
                v = (tcp.get("{%s}%s" % (FONONS, attr)) or "").strip() or sh
                if v and v not in ("none", "hidden"): props[key] = v
        return props, (el.get("{%s}parent-style-name" % STYLENS) or "")

    def parse_list_style(el):    # one <text:list-style> -> [(level, bullet_char_or_None, number_format_or_None, start_value), ...] sorted by level; None marker means a numbered entry
        lv = []
        for c in list(el):
            ln = c.tag.split("}")[-1]
            if ln == "list-level-style-bullet":
                ch = (c.get("{%s}bullet-char" % TEXTNS) or "").strip()
                if not ch:    # some writers carry the marker as a <text:bullet-text> element instead of the attribute
                    bt = c.find("{%s}bullet-text" % TEXTNS)
                    ch = "".join(bt.itertext()).strip() if bt is not None else ""
                lv.append((int(c.get("{%s}level" % TEXTNS) or 1), ch or "•", None, 1))
            elif ln == "list-level-style-number":
                nf_el = c.find("{%s}number-format" % TEXTNS)
                nf = ("".join(nf_el.itertext()).strip() if nf_el is not None else "")   # empty number-format still means a plain integer marker - no invented punctuation
                lv.append((int(c.get("{%s}level" % TEXTNS) or 1), None, nf, int(c.get("{%s}start-value" % TEXTNS) or 1)))
        lv.sort(key=lambda x: x[0])
        return lv

    # Document-scoped auto-styles live in content.xml's own <office:automatic-styles> section (LibreOffice writes them there),
    # while Word exports keep named + automatic styles in styles.xml - a resolver that only sees one of the two silently loses
    # half the document's sizing, which is exactly how headings came back smaller than body text. Content.xml entries win a
    # name collision (document scope over template scope per ODF), font-face declarations carry names too but no text props.
    STYLE_CHAIN = {}   # style name -> (own font props dict, parent style name or "")
    LIST_STYLES = {}   # list-style name -> sorted level table - same first-found-wins merge across both files
    cauto = content.find("{%s}automatic-styles" % OFFICENS)   # direct child of office:document-content per spec; a minimal writer may omit it entirely
    for root in (cauto, ET.fromstring(styles_raw) if styles_raw else None):
        if root is None: continue
        try:
            for el in root.iter():
                ln = el.tag.split("}")[-1]
                nm = el.get("{%s}name" % STYLENS) or ""   # text:list-style names sit under style:name too - one namespace covers all three element kinds
                if not nm: continue
                if ln == "list-style":
                    if nm not in LIST_STYLES:
                        LIST_STYLES[nm] = parse_list_style(el)
                elif ln in ("style", "auto-style"):
                    if nm not in STYLE_CHAIN:
                        STYLE_CHAIN[nm] = parse_style_entry(el)
        except Exception: pass   # a broken styles section degrades its own entries to unstyled text - the listing still ships honestly

    def resolve(name):
        merged, seen, cur = {}, set(), name
        chain = []
        while cur and cur not in seen:      # seen-set makes a circular parent reference terminate - hand-edited ODF files exist
            seen.add(cur)
            entry = STYLE_CHAIN.get(cur)
            if entry is None:
                break
            chain.append(entry[0])
            cur = entry[1]
        for props in reversed(chain):       # deepest parent first, so a child's explicit values always win over an inherited one
            merged.update(props)
        return merged

    def odf_inner(el):
        plain = "".join(el.itertext()).strip()   # same empty-paragraph filter the old text-only pass used
        if not plain:
            return ""
        base = resolve(el.get("{%s}style-name" % TEXTNS) or "")

        def collect(node, m):
            out = []
            t = node.text or ""
            if t and (t.strip() or " " in t):   # keep inter-word spacing runs, drop pure whitespace nodes
                out.append(run_span(t, m))
            for child in list(node):
                cm = {**m, **resolve(child.get("{%s}style-name" % TEXTNS) or "")} if child.tag.endswith("}span") else m   # a span's style nests OVER its enclosing paragraph's resolution
                out.append(collect(child, cm))
                tail = child.tail or ""          # tail text belongs to THIS element's context and renders right after the child
                if tail and (tail.strip() or " " in tail):
                    out.append(run_span(tail, m))
            return "".join(out)

        h = collect(el, base)
        mst = ""    # data-driven paragraph margins from the style chain (the template's Heading 12pt/6pt separation) - zero emits no inline override since css default is already 0
        if base.get("mt"): mst += "margin-top:%gpt;" % base["mt"]
        if base.get("mb"): mst += "margin-bottom:%gpt;" % base["mb"]
        mattr = ' style="%s"' % mst if mst else ""
        if el.tag.endswith("}h") and "size" not in base:
            return '<div class="tx offh"%s>%s</div>' % (mattr, h)   # minimal-template headings carry no font-size anywhere - keep them visibly heading-sized via css
        return '<div class="tx"%s>%s</div>' % (mattr, h)

    if ext == ".ods":   # v2.7RC3b parity with the xlsx preview: a real <table> whose cells carry the file's OWN borders - fo:border-* on style:table-cell-properties in per-side OR css-shorthand form, same weight buckets as renderExcel's EDGE map; only the FIRST spreadsheet table ships (xlsx contract), covered cells are skipped so colspan/rowspan come from their origin, and number-columns-repeated expansion is capped by column budget like it used to be
        def ods_edge_css(raw):   # "thin solid #000000" / "2pt dashed red" -> inline css fragment or "" - named widths and pt/cm/mm numbers both bucket into the 1/2/3px scale renderExcel uses, so both spreadsheet formats read identically on a card
            m = re.match(r"^\s*(?:(hair|thin|slim|medium|thick)|([\d.]+)\s*(pt|cm|mm|pc|in))?\s*([a-zA-Z]+)\s+(\S+)?\s*$", raw or "")
            if not m: return ""
            named = m.group(1)
            px = {"hair": 0.5, "thin": 1.0, "slim": 1.0, "medium": 2.0, "thick": 3.0}.get(named) if named else (float(m.group(2)) * {"pt": 4.0 / 3, "cm": 28.3465, "mm": 2.83465, "pc": 16.0, "in": 96.0}[m.group(3)]) if m.group(2) else 1.0
            style = m.group(4).lower()
            if style not in ("solid", "dashed", "dotted", "double"): return ""   # groove/ridge & friends have no card-scale equivalent - honest lineless beats a faked one
            cssw = "4px double" if style == "double" else "%dpx %s" % (max(1, min(3, int(round(px)))), style)
            colr = (m.group(5) or "").strip().lower()
            if not colr or colr in ("black", "#000000", "auto"): return cssw + " currentColor"   # parity with renderExcel's edgeCSS - black ink rides the theme's own text colour on both polarities
            if re.match(r"^#[0-9A-Fa-f]{6}$", colr) or re.match(r"^[A-Za-z]+$", colr): return cssw + " " + colr   # explicit file hues stay literal, same rule as xlsx borders
            return cssw + " currentColor"   # an unresolvable palette token still draws - theme ink rather than a silent drop
        body = content.find("{%s}body" % OFFICENS)
        sheets = []   # v2.7RC7 every <table:table> child of office:spreadsheet in document order - multi-sheet workbooks ship them as siblings, each carrying its LO display name on table:name; the old "first sheet" contract dies here because the picker below makes the choice explicit instead of silent
        if body is not None:
            sp = body.find("{%s}spreadsheet" % OFFICENS)
            if sp is not None:
                for ch in list(sp):
                    if ch.tag.endswith("}table"): sheets.append(ch)
        if sheets:
            MAXC = 40 if not full else 200   # zoom lifts the row budget (HARD_CAP in finish() guards monsters) but never a card's column count - one trailing empty cell claims number-columns-repeated="16384" on its own
            def build_sheet(tbl):   # v2.7RC7 one table element -> (joined odsgrid html, capped); covered/out/nrows/capped/rows/leftcut are per-sheet locals so rowspan bookkeeping and the gutter prepass never bleed across sheets of a workbook
                covered = set()                   # (row, col) inside any multi-cell span except its origin - the same bookkeeping renderExcel's JS map does for xlsx merges
                out = ['<table class="odsgrid">']
                nrows = 0; capped = False
                rows = []   # ODF may wrap rows inside <table:table-header-rows> / <table:table-body-rows> containers - a direct-child-only walk would drop the title row (lekar's "Potvrzení o návštěvě lékaře" lives there) and break every border line after it
                for ch in list(tbl):
                    if ch.tag.endswith("}table-row"): rows.append(ch)
                    elif any(r.tag.endswith("}table-row") for r in list(ch)): rows.extend(r for r in list(ch) if r.tag.endswith("}table-row"))   # one container level deep is all ODF ships
                def paints(c3):   # will this table-cell emit anything visible at all? text or any border edge counts; the tail guard below decides which bare fillers still owe their &nbsp; slot in document order - lives inside build_sheet so the leftcut prepass can call it before any iteration runs, per sheet
                    if c3.tag.split("}")[-1] != "table-cell": return False
                    for p in c3:
                        if p.tag.endswith("}p") and "".join(p.itertext()).strip(): return True
                    st2 = resolve(c3.get("{%s}style-name" % TABLENS) or "")
                    return any(ods_edge_css(st2.get(k, "")) for k in ("bt", "br", "bb", "bl"))
                leftcut = MAXC   # v2.7RC4j - sentinel starts at the column cap: min() against 0 can never rise, and a painted-column candidate is always >= 1, so a zero init would silently disable the whole trim; only sheets that actually paint somewhere drop it below MAXC, bare filler strictly before leftcut then trims width-free like LO's trailing tails - test1-style content starting at B loses its phantom column A entirely instead of leaving an auto-layout gutter where xlsx's !ref origin simply never begins
                for tr2 in rows:
                    c3 = 0
                    for cell2 in list(tr2):
                        if cell2.tag.split("}")[-1] == "covered-table-cell":
                            c3 += min(int(cell2.get("{%s}number-columns-repeated" % TABLENS, "1") or 1), MAXC - c3); continue
                        if cell2.tag.split("}")[-1] != "table-cell" or c3 >= MAXC: break
                        rep2 = int(cell2.get("{%s}number-columns-repeated" % TABLENS, "1") or 1)
                        if paints(cell2): leftcut = min(leftcut, c3); break   # first painting cell of this row decides it; a fully bare/covered row contributes nothing
                        c3 += min(rep2, MAXC - c3)
                for tr in rows:
                    if not full and nrows >= 200: capped = True; break   # small-card row budget - the honest tail below says exactly what is missing
                    nrows += 1
                    col = 0; out.append("<tr>"); rowmark = len(out)   # each table-row opens its own <tr> - an earlier draft closed </tr> without ever opening one, browser tolerance papered over that with implicit trs and cells leaking between rows
                    span_covered_row = False   # every slot of this row is owned by a previous row's rowspan (only covered placeholders consumed) - such a row must stay <tr></tr>: an nbsp pad there would mint a phantom column right of the frame
                    cells_l = list(tr); tail = [False] * len(cells_l)   # tail[j]: some cell strictly after position j still paints a <td>. Bare filler BEFORE meaningful content must emit an &nbsp; slot or document order drags every following rail one column left (lekar's right frame fell apart from row 6 down exactly like this); trailing filler beyond the last painted cell keeps its width-free skip so LO's 16384-repeat tails never stretch rows to MAXC
                    acc = False
                    for j in range(len(cells_l) - 1, -1, -1):
                        tail[j] = acc
                        if paints(cells_l[j]): acc = True
                    for ci, cell in enumerate(cells_l):
                        ln2 = cell.tag.split("}")[-1]
                        if ln2 == "covered-table-cell":   # placeholder inside a horizontal span - it owns no <td> of its own, but its XML slot still advances the column walk exactly as far as the origin's colspan paints; skipping without advancing drifted every following cell onto covered-set coordinates and made them vanish (lekar's title died precisely here)
                            col += min(int(cell.get("{%s}number-columns-repeated" % TABLENS, "1") or 1), MAXC - col); span_covered_row = True; continue
                        if ln2 != "table-cell" or col >= MAXC:   # a column clip stays silent - the xlsx contract caps every sheet at this width; only a genuine row-budget cut earns the honest tail below
                            break
                        rep = min(int(cell.get("{%s}number-columns-repeated" % TABLENS, "1") or 1), MAXC - col)
                        csp = int(cell.get("{%s}number-columns-spanned" % TABLENS) or 0)   # ODF leaves the attribute absent for unspanned cells (default 1); a present-but-empty value must not crash int()
                        rsp = int(cell.get("{%s}number-rows-spanned" % TABLENS) or 0)
                        ptexts = [esc(t) for t in ("".join(p.itertext()).strip() for p in cell if p.tag.endswith("}p")) if t.strip()]   # plain escaped paragraphs, xlsx cells render no styled runs either
                        txt = "<br>".join(ptexts)
                        stl_parts = []
                        st = resolve(cell.get("{%s}style-name" % TABLENS) or "")   # table-cell declares its style with table:style-name - the TABLE namespace, not style: like text:p does; a wrong ns here would silently drop every border and font prop on the sheet
                        for key, pre in (("bt", "border-top:"), ("br", "border-right:"), ("bb", "border-bottom:"), ("bl", "border-left:")):
                            frag = ods_edge_css(st.get(key, ""))
                            if frag: stl_parts.append(pre + frag)
                        if st.get("b"): stl_parts.append("font-weight:bold")   # v2.7RC4 text-style parity with the xlsx preview - same size/b/i/u/c flags parse_style_entry already fills for odt runs, emitted here so borders and typography share one inline style per cell without colliding
                        if st.get("i"): stl_parts.append("font-style:italic")
                        if st.get("u"): stl_parts.append("text-decoration:underline")
                        sz = st.get("size")
                        if sz: stl_parts.append("font-size:%dpx" % max(6, min(40, round(sz * 10 / 11))))   # the file's own pt scaled to the compact card grid exactly like renderExcel does - a default-sized cell lands on ~the inherited grid size untouched
                        c2 = st.get("c")
                        if c2 and c2 != "#000000": stl_parts.append("color:" + c2)   # black ink and missing palette inherit the theme text colour like border edges do; explicit file hues stay literal on every theme
                        bg2 = st.get("bg")
                        if bg2:
                            stl_parts.append("background:" + bg2)   # v2.7RC4: a real file fill paints literally - even black, exactly like the xlsx solid-fill rule
                            if not c2 or c2 == "#000000": stl_parts.append("color:#000000")   # painted fill with missing/black ink forces the document's own original default black literal, so a dark theme's inverted auto-ink can never sit unreadable over a bright fill - identical rule to the xlsx branch
                        stl = ";".join(stl_parts) + (";" if stl_parts else "")
                        has_edges = any(st.get(k) for k in ("bt", "br", "bb", "bl"))
                        bare = not ptexts and not has_edges   # a visible line alone makes an empty-text cell worth emitting even at row-end (the frame's closing edge lives there); font-only styling does NOT claim card width - LO's 16384-repeat tails inherit default fonts through their parent style chain, and counting those as painted stretched every row to MAXC the moment styles became font-aware
                        while rep > 0 and col < MAXC:
                            if (nrows, col) in covered:   # a previous row's rowspan owns this grid slot - consumes width but paints nothing of its own
                                span_covered_row = True; rep -= 1; col += 1; continue
                            if bare and col < leftcut:   # v2.7RC4j leading-gutter trim - same width-free advance as the trailing-tail skip below; uniform across every row by construction (leftcut is one sheet-global grid column), so no border rail can drift and xlsx parity holds for sheets whose !ref starts right of column A
                                rep -= 1; col += 1; continue
                            if bare and not tail[ci]:   # trailing filler beyond the last painted cell stays width-free (the LO 16384-repeat tails must never stretch rows to MAXC)
                                rep -= 1; col += 1; continue
                            attrs = ""
                            if csp > 1 or rsp > 1:
                                for rr2 in range(rsp):
                                    for cc2 in range(csp):
                                        if rr2 or cc2: covered.add((nrows + rr2, col + cc2))
                                if csp > 1: attrs += ' colspan="%d"' % min(csp, MAXC - col)
                                if rsp > 1 and (full or nrows + rsp <= 200): attrs += ' rowspan="%d"' % rsp
                            out.append("<td%s%s>%s</td>" % (attrs, ' style="%s"' % stl if stl else "", txt or ("&nbsp;" if has_edges else "")))   # v2.7RC4i: bare filler still EMITS its slot in order (the document-order guard - skipping one mid-row would drag every following border rail left) but stays EMPTY so auto layout collapses it to minimum width exactly like the xlsx preview's empty cells do; bordered empties keep the &nbsp; box or their frame edge would have nothing to draw around
                            rep -= 1; col += 1
                    if len(out) == rowmark and not span_covered_row:   # a genuinely blank source row still earns one &nbsp; slot so the empty line keeps its height like in Excel/LibreOffice instead of collapsing to zero and fusing the neighbours together - but a row fully owned by rowspans stays an empty <tr>, or that pad td would mint a phantom column right of every frame
                        out.append("<td>&nbsp;</td>")
                    out.append("</tr>")
                out.append("</table>")
                return "".join(out), capped   # the joined frag keeps finish()'s row budget honest - element soup would count every tag as a separate "row" and sever the table mid-stream with an alien tail; capped rides back so the caller decides which offmore line (if any) is owed
            built = []   # (name, html, capped) per sheet in workbook order - names straight from LO's own table:name attribute, numbered fallback for unnamed tables
            for si, tbl in enumerate(sheets):
                nm = esc(tbl.get("{%s}name" % TABLENS) or ("Sheet %d" % (si + 1)))
                html_i, capped_i = build_sheet(tbl)
                built.append((nm, html_i, capped_i))
            if full and len(built) > 1:   # v2.7RC7 big card gets the xlsx-style picker: one select on top plus every sheet as a div it toggles - inline positional handler only (nothing calls into private renderer functions, so no IIFE boundary to cross), and hidden sheets stay display:none which is zero-height, so the zoom narrow/wide geometry check never measures invisible content
                out = ['<div class="odsworkbook">', '<select class="xlsheetpick" onchange="var ds=this.parentNode.querySelectorAll(\'.odssheet\');for(var k=0;k<ds.length;k++)ds[k].style.display=(k===+this.value)?\'\':\'none\'">']
                for i, (nm2, _, _) in enumerate(built): out.append('<option value="%d">%s</option>' % (i, nm2))
                out.append("</select>")
                for i, (_, html_i2, _) in enumerate(built): out.append('<div class="odssheet"%s>%s</div>' % (' style="display:none"' if i else "", html_i2))   # first sheet visible by default exactly like the picker's own first option is selected
                out.append("</div>")
                blocks.append("".join(out))
            else:   # small card, or a single-sheet workbook anywhere: plain odsgrid table with no picker machinery - drag-safe under mouse-down reorder exactly like the xlsx contract keeps its small cards inert; the honest tails say what is missing instead of silently dropping it
                html0 = built[0][1]
                if built[0][2]: html0 += '<div class="offmore">… sheet continues - double-click for the full table</div>'   # a genuine ROW-budget cut on the first sheet only - capped can never be true where this branch runs in full mode
                if not full and len(built) > 1: html0 += '<div class="offmore">… %d more sheets - double-click for the whole workbook</div>' % (len(built) - 1)   # sibling sheets ship nowhere on small cards; the big-card re-fetch is where they get their picker
                blocks.append(html0)
    elif ext == ".odp":  # slide-scoped walk: each presentation:slide subtree gets its own separator, same look as the pptx one
        body = content.find("{%s}body" % OFFICENS)
        pres = None
        if body is not None:
            for child in list(body):
                if child.tag.split("}")[-1] == "presentation":
                    pres = child
                    break
        slide_els = [c for c in list(pres) if c.tag.split("}")[-1] == "slide"] if pres is not None else []   # notes/slides-master siblings excluded by the localname filter
        if slide_els:
            total = max(len(slide_els), 1)
            for n, s_el in enumerate(slide_els, 1):
                blocks.append('<div class="offsep">Slide %d of %d</div>' % (n, total))
                for el in s_el.iter():
                    if el.tag.split("}")[-1] in ("p", "h"):
                        b = odf_inner(el)
                        if b: blocks.append(b)   # p/h never nest in ODF - a flat subtree walk visits each exactly once
        else:          # nonstandard body layout -> the honest superset fallback below still gets every paragraph out
            for el in content.iter():
                if el.tag.split("}")[-1] in ("p", "h"):
                    b = odf_inner(el)
                    if b: blocks.append(b)
    else:  # .odt - structural walk instead of the old flat iter: text:list items get their real marker + indentation,
        # while frames/sections/text-boxes keep exactly the superset paragraph coverage the flat pass had
        counts = {}   # numbering counters keyed by nesting depth; an item resets every deeper counter before it increments its own (standard ODF reset rule)
        def li_marker(levels, depth):
            if not levels:
                return "•"   # a list whose style definition never resolved still keeps an honest bullet and its indentation
            use = max((e for e in levels if e[0] <= depth), key=lambda x: x[0], default=levels[-1])
            ch, nf, sv = use[1], use[2], use[3]
            if ch is not None:
                return ch   # a literal marker wins; LibreOffice writes num-suffix boilerplate on bullet entries that never renders visually - ignored on purpose
            for k in [k for k in counts if k > depth]: del counts[k]
            val = counts.get(depth, sv - 1) + 1   # first item at this depth starts from the level's start-value (usually 1)
            counts[depth] = val
            return re.sub(r"%\d+", lambda m: str(val), nf) if nf else str(val)
        def walk_item(item, levels, depth):   # one text:list-item at nesting level `depth` (1 = top-level list item)
            spans, nested = [], []
            for sub in list(item):
                sln = sub.tag.split("}")[-1]
                if sln in ("p", "h"):
                    b = odf_inner(sub)   # multi-paragraph items flatten to one row with <br> between them - the card preview is a listing, not a typesetter
                    if b and b.startswith('<div class="tx'): spans.append(re.sub(r'^<div [^>]*>', "", b)[:-6])   # strips exactly our own opening tag - with or without a data-driven margin style; an offh heading inside an item still degrades to plain text honestly rather than faking nested block markup
                elif sln == "list": nested.append(sub)
            if spans:
                blocks.append('<div class="tx" style="padding-left:%sem"><span class="offb">%s</span>%s</div>' % (depth * 1.2, esc(li_marker(levels, depth)), "<br>".join(spans)))
            for nl in nested: odt_walk(nl, depth)   # the walk's list dispatch adds +1 itself when it reaches those items
        def odt_walk(node, depth):   # node = a text:list element OR any block-level container; depth = enclosing nesting (0 outside any list)
            if node.tag.split("}")[-1] == "list":
                levels = LIST_STYLES.get(node.get("{%s}style-name" % TEXTNS) or "", [])
                for item in (c for c in list(node) if c.tag.split("}")[-1] == "list-item"):
                    walk_item(item, levels, depth + 1)
            else:
                for ch in list(node):
                    ln = ch.tag.split("}")[-1]
                    if ln == "list": odt_walk(ch, depth)   # pass through - the dispatch above adds +1 exactly once per list boundary
                    elif ln in ("p", "h"):
                        b = odf_inner(ch)
                        if b: blocks.append(b)
                    else: odt_walk(ch, depth)   # text containers / frames / sections - list nesting unchanged
        body = content.find("{%s}body" % OFFICENS)
        odt_walk(body if body is not None else content, 0)

    return finish()   # shared tail for the ODF branches - identical capping behaviour to the pptx path above


def _archive_listing(real: str, name: str, full: bool = False):
    """v3.0.0RC4: plain-text listing of an archive for in-card preview.

    Thin dispatcher now - the entry-collection + tree-walk logic moved into
    _plugins/archive_core.py (collectors + render_tree), and 7z/rar/cab/iso are
    served by registry plugins (tb_7z, tb_rar, tb_libarchive) that lazy-import
    their wheel inside listing(). zip/tar stay stdlib and go through the
    archive_core collectors directly.

    Rendered as a directory tree: root-level entries get the folder/page glyphs,
    everything below them uses ├─ / └─ connectors (no repeated path prefixes),
    sizes on files only. Capped server-side: 19 entry lines + one ellipsis tail
    = 20 lines; full=True (v2.6rc2 zoom view) lifts to a 4096-entry safety bound.
    Splits (.zip.001 / .tar.z01) report how many volume parts exist on disk.

    Returns (text, ok). A tar opened with r:* covers .tar and .tgz; a bare .gz
    that is not a tarball is treated as one gzip-wrapped file."""
    ext = os.path.splitext(name)[1].lower()
    if ext in (".7z", ".rar", ".cab", ".iso"):
        # registry dispatch - each plugin lazy-imports its wheel (py7zr / rarfile /
        # libarchive DLL) and returns the final rendered text (tree or honest line)
        return (_plugin_listing(ext, real, name, full), True)
    try:
        import archive_core as ac
        if ext == ".msi":
            # MSI = OLE compound database; stdlib msilib only - zero deps on Windows builds
            entries, err = ac.collect_msi(real, name)
        elif ext == ".zip" or (ac.is_archive_name(name)
                               and not name.lower().endswith((".tar", ".tgz", ".gz"))):
            # plain .zip - a split volume (.001) also arrives here when its zip part is first
            entries, err = ac.collect_zip(real, name)
        else:
            entries, err = ac.collect_tar(real, name)
        if err is not None:
            return err
        return ac.render_tree(entries, name, full)
    except Exception as e:
        log.warning("archive listing of %s failed: %r", name, e)
        return (f"archive listing failed ({e})", False)


def _archive_info_line(real: str, name: str) -> str:
    """v3.0.0RC5: one line of archive facts for the card meta line (same ?mediainfo=1 contract as
    media/images): file count, raw→stored size + ratio, compression method. Best-effort per format:
    zip/rar/7z report the compressed side when the reader exposes it; tar/cab/iso/msi only report
    count + total. Fail-soft: any problem returns "" (no line shown), never raises."""
    ext = os.path.splitext(name)[1].lower()
    low = name.lower()

    def _line(n: int, raw: int, comp=None, method: str = "") -> str:
        parts = [f"{n} file{'s' if n != 1 else ''}"]
        if raw > 0:
            parts.append(ac.fmt_size(raw))
            if comp is not None and comp > 0 and raw > 0:
                parts.append(f"→ {ac.fmt_size(comp)} ({comp * 100 // raw}%)")
        if method:
            parts.append(method)
        return " | ".join(parts)

    try:
        import archive_core as ac
        if ext == ".zip" or (ac.is_archive_name(name)
                               and not low.endswith((".tar", ".tgz", ".gz"))):
            with zipfile.ZipFile(real) as z:
                infos = [i for i in z.infolist() if not i.is_dir()]
            raw = sum(i.file_size for i in infos)
            comp = sum(i.compress_size for i in infos)
            names = {0: "stored", 8: "deflate", 12: "bzip2", 14: "lzma", 93: "zstd"}
            methods = sorted({names.get(i.compress_type, f"type{i.compress_type}") for i in infos})
            return _line(len(infos), raw, comp, " + ".join(methods) if methods else "")
        if ext == ".7z":
            try:
                import py7zr
                with py7zr.SevenZipFile(real, mode="r") as z:
                    files = [f for f in z.list() if not f.is_directory]
                raw = sum(getattr(f, "uncompressed", 0) or 0 for f in files)
                comp = sum(getattr(f, "compressed", 0) or 0 for f in files)
                return _line(len(files), raw, comp if comp else None)
            except ImportError:
                entries, err = ac.collect_7z(real, name)
                if err is not None:
                    return ""
                files = [e for e in entries if not e[1]]
                return _line(len(files), sum(e[2] for e in files))
        if ext == ".rar":
            try:
                import rarfile
                with rarfile.RarFile(real) as rf:
                    files = [f for f in rf.infolist() if not f.is_dir()]
                raw = sum(f.file_size for f in files)
                comp = sum(getattr(f, "compress_size", 0) or 0 for f in files)
                return _line(len(files), raw, comp if comp else None)
            except ImportError:
                entries, err = ac.collect_rar(real, name)
                if err is not None:
                    return ""
                files = [e for e in entries if not e[1]]
                return _line(len(files), sum(e[2] for e in files))
        if ext in (".tar", ".tgz", ".gz") or low.endswith((".tar.gz", ".tar.bz2", ".tar.xz")):
            with tarfile.open(real, mode="r:*") as t:
                members = t.getmembers()
            files = [m for m in members if m.isfile()]
            raw = sum(m.size for m in files)
            with open(real, "rb") as fh:
                magic = fh.read(6)
            wrapper = "gzip" if magic[:2] == b"\x1f\x8b" else "bzip2" if magic[:3] == b"BZh" else "xz" if magic[:6] == b"\xfd7zXZ" else ""
            return _line(len(files), raw, None, wrapper)
        if ext in (".cab", ".iso"):
            entries, err = ac.collect_libarchive(real, name)
            if err is not None:
                return ""
            files = [e for e in entries if not e[1]]
            return _line(len(files), sum(e[2] for e in files), None, "libarchive")
        if ext == ".msi":
            entries, err = ac.collect_msi(real, name)
            if err is not None:
                return ""
            files = [e for e in entries if not e[1]]
            return _line(len(files), sum(e[2] for e in files), None, "msi")
        return ""
    except Exception as e:
        log.warning("archive info line of %s failed: %r", name, e)
        return ""


def _exe_info_line(real: str) -> str:
    """v3.0.0RC5: one line of facts for .exe/.dll cards, same ?mediainfo=1 contract as media/images.
    Pure-stdlib PE parse: MZ/PE sanity check -> raw UTF-16 scan for the VS_VERSION_INFO
    signature (icon-extractor philosophy - no resource-directory tree walk) -> the
    StringFileInfo sub-block's named children (FileVersion, FileDescription, CompanyName, ...).
    No library needed. Fail-soft: any malformed/absent resource returns "" (no line shown)."""
    try:
        with open(real, "rb") as fh:
            data = fh.read()
        if data[:2] != b"MZ":
            return ""
        e_lfanew = int.from_bytes(data[0x3C:0x40], "little")
        if data[e_lfanew:e_lfanew + 4] != b"PE\0\0":
            return ""
        # v3.0.0RC5: raw UTF-16 scan for the VS_VERSION_INFO signature (same
        # philosophy as the icon extractor - walking the PE resource-directory
        # tree fails in many binaries). Root blob starts 12 bytes before the key.
        key16 = "VS_VERSION_INFO".encode("utf-16-le")
        ver = None
        pos = data.find(key16)
        while pos >= 0:
            cand = pos - 12
            if cand >= 0 and b"\xbd\x04\xef\xfe" in data[cand:cand + 256]:
                ver = cand
                break
            pos = data.find(key16, pos + 2)
        if ver is None:
            return ""
        wlen = int.from_bytes(data[ver:ver + 2], "little") or len(data) - ver
        blob = data[ver:ver + wlen]

        # VS_FIXEDFILEINFO value: 52 bytes starting at its signature; the next
        # sub-block (StringFileInfo) sits right after it.
        sig = blob.find(b"\xbd\x04\xef\xfe")
        if sig < 0:
            return ""
        fields = {}

        def read_key16(b: bytes, i: int) -> int:
            """index just past the UTF-16LE null terminator of the key at i (even offsets only)"""
            j = i
            while j + 1 < len(b) and not (b[j] == 0 and b[j + 1] == 0):
                j += 2
            return j + 2

        p = sig + 52
        while p + 6 <= len(blob):
            slen = int.from_bytes(blob[p:p + 2], "little")
            if slen < 6:
                break
            if p + slen > len(blob):
                # some writers under-report the root wLength (e.g. Audacity 3.7.3
                # says 328 while the StringFileInfo block declares 1250) - trust
                # the sub-block's own length and re-slice from the file (zero-
                # padding would cut every value that crosses the old wLength),
                # capped at 64K
                if slen > 65536 or ver + p + slen > len(data):
                    break
                blob = data[ver:ver + p + slen]
            svlen = int.from_bytes(blob[p + 2:p + 4], "little")
            stype = blob[p + 4]
            if stype == 1:                       # StringFileInfo: string table follows
                k = read_key16(blob, p + 6)
                # bound by the sub-block's own length - some writers (Audacity)
                # also under-report the table's tlen field
                tend = p + slen
                r2 = read_key16(blob, k + 6)     # after the language key (e.g. 040904B0)
                while r2 + 4 <= tend:
                    clen = int.from_bytes(blob[r2:r2 + 2], "little")
                    if clen < 6 or r2 + clen > tend:
                        break
                    cv = blob[r2:r2 + clen]
                    csz = int.from_bytes(cv[2:4], "little")   # value char count
                    j = 6
                    while j + 1 < len(cv) and not (cv[j] == 0 and cv[j + 1] == 0):
                        j += 2
                    key = cv[6:j].decode("utf-16-le", "replace")
                    cq = j + 2
                    cq += (4 - (cq % 4)) % 4     # align to 4
                    val = cv[cq:cq + csz * 2].decode("utf-16-le", "replace").rstrip("\0")
                    fields.setdefault(key, val)
                    r2 += (clen + 3) & ~3
            p += (slen + 3) & ~3
        parts = []
        fv, pv = fields.get("FileVersion", "").strip(), fields.get("ProductVersion", "").strip()
        if fv and fv != ",":  # some writers (hwi_746) keep an all-spaces FileVersion - no 'v' line then
            parts.append(f"v{fv}" + (f" (product {pv})" if pv and pv != fv and pv != "," else ""))
        for k in ("FileDescription", "ProductName", "CompanyName", "LegalCopyright"):
            v = fields.get(k, "").strip()
            if v:
                parts.append(v)
        return " | ".join(parts[:4])
    except Exception as e:
        log.warning("exe info line failed: %r", e)
        return ""


def load_config() -> dict:
    """Read host/port/data_folder/rows/columns/style/slow_upload + sync keys (v2.0.0) from config.json.

    data_folder: empty/missing -> <app>/data; relative values resolve against
    the app folder; absolute paths (incl. UNC \\server\\share) pass through.
    """
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except OSError:  # unreadable config -> defaults
        log.warning("could not read config.json; using built-in defaults")
        raw = {}
    except ValueError as e:  # v2.6RC1: a syntax error in his own file silently disabled EVERY other param - show the exact spot
        log.warning("config.json is not valid JSON (%s); using built-in defaults", e)
        raw = {}
    host = str(raw.get("host", "")).strip() or "0.0.0.0"
    try:
        port = int(raw.get("port", 8000))
    except (TypeError, ValueError):
        log.warning("invalid 'port' in config.json; using 8000")
        port = 8000
    folder = str(raw.get("data_folder", "")).strip()
    if not folder:
        data_folder = os.path.join(BASE_DIR, "data")
    elif os.path.isabs(folder):  # absolute incl. network/UNC paths pass through
        data_folder = folder
    else:                        # relative -> resolve against the app folder
        data_folder = os.path.normpath(os.path.join(BASE_DIR, folder))
    def grid_value(key: str, legacy_key: str | None, default: int, bound: int) -> int:
        if key in raw:                       # "rows"/"columns" win when present
            candidate = raw[key]
        elif legacy_key and legacy_key in raw:   # pre-1.7.0 configs still work
            candidate = raw[legacy_key]
        else:
            return default
        try:
            value = int(candidate)
        except (TypeError, ValueError):
            log.warning("invalid '%s' in config.json; using %d", key, default)
            return default
        if not 0 < value <= bound:           # 1..bound inclusive
            log.warning("'%s' out of range in config.json; using %d", key, default)
            return default
        return value

    rows = grid_value("rows", "max_tilts", DEFAULT_ROWS, MAX_ROWS)      # legacy max_tilts -> rows
    columns = grid_value("columns", None, DEFAULT_COLUMNS, MAX_COLUMNS)
    style = str(raw.get("style", "classic")).strip() or "classic"
    low = raw.get("slow_upload", 0)                # v1.22.0: slow-network switch - absent/0 keeps the current upload path,
    if isinstance(low, str):                       # 1 makes paperclip uploads slice small and retry patiently (client side only)
        try: low = int(low.strip())                # tolerate "1"/"0" written as strings in config.json
        except ValueError: low = None
    if low not in (0, 1):                          # anything else is invalid -> normal mode, loudly so
        log.warning("invalid 'slow_upload' in config.json; using 0")
        low = 0
    def sync_url(key: str) -> str:                 # v2.0.0: optional repo-sync peer - "" keeps single-server mode
        value = str(raw.get(key, "") or "").strip()
        if not value:
            return ""
        if not re.match(r"^https?://", value):     # a URL without scheme would hang the worker silently
            log.warning("invalid '%s' in config.json (needs http:// or https://); sync off for that slot",
                        key)
            return ""
        return value.rstrip("/")

    server_1, server_2 = sync_url("server_1_sync"), sync_url("server_2_sync")  # v2: peer mirrored; slot 2 reserved
    token = str(raw.get("sync_token", "") or "").strip()
    if token and not re.search(r"[!-~]{16,}", token):   # a weak token fails closed - flag it at boot once
        log.warning("short/weak 'sync_token' in config.json - use a long random string on both servers")
    pass_full = str(raw.get("pass_full_access", "") or "").strip()  # v2.1.0: optional password auth - empty pair stays fully open
    pass_ro = str(raw.get("pass_read_only", "") or "").strip()
    if pass_ro and not pass_full:
        log.warning("'pass_read_only' without 'pass_full_access' is ignored - the board stays open")  # user rule: RO alone does nothing
    # v2.6RC1: cosmetic switches - absent key (or anything but clean 0/1) keeps today's behaviour, loudly so;
    # "rotation" is named after the user-facing effect (cards rotated at an angle), not the CSS variable it gates
    rotation = raw.get("rotation", 1)
    if isinstance(rotation, str):                            # tolerate "1"/"0" written as strings (slow_upload pattern)
        try: rotation = int(rotation.strip())
        except ValueError: rotation = None
    file_preview = raw.get("file_preview", 1)
    if isinstance(file_preview, str):
        try: file_preview = int(file_preview.strip())
        except ValueError: file_preview = None
    for _name, value in (("rotation", rotation), ("file_preview", file_preview)):   # v2.6RC1: junk or out-of-range -> default on, console note only
        if value not in (0, 1):
            log.warning(f"invalid '{_name}' in config.json; using 1")
    rotation = 1 if rotation not in (0, 1) else rotation
    file_preview = 1 if file_preview not in (0, 1) else file_preview
    mediainfo = raw.get("mediainfo", 1)                 # v3.0.0RC5: 0 kills the one-line facts strip on media/picture/archive cards
    if isinstance(mediainfo, str):
        try: mediainfo = int(mediainfo.strip())
        except ValueError: mediainfo = None
    if mediainfo not in (0, 1):                         # same pattern as rotation/file_preview - junk -> default on, console note only
        log.warning("invalid 'mediainfo' in config.json; using 1")
        mediainfo = 1
    pass_sup = str(raw.get("pass_supervisor", "") or "").strip()   # v2.6RC1: supervisor delete key
    if pass_sup and not pass_full:
        # v2.6RC1: a supervisor-only board stays OPEN - anonymous acts as full, /delete still needs the key
        log.warning("'pass_supervisor' without 'pass_full_access' - the board stays open; anonymous posts/moves but only the supervisor can delete")
    if pass_sup and pass_sup == pass_full:
        log.warning("'pass_supervisor' identical to 'pass_full_access' - supervisor role wins for that password")
    robot = str(raw.get("robot", "") or "").strip()       # v3.1.0: non-empty -> daemon posts cards for files dropped into the data folder
    return {"host": host, "port": port, "data_folder": data_folder,
            "rows": rows, "columns": columns, "style": style, "slow_upload": low,
            "server_1_sync": server_1, "server_2_sync": server_2, "sync_token": token,
            "pass_full_access": pass_full, "pass_read_only": pass_ro,
            # v2.6RC1: absent keys default to today's behaviour - rotation on, previews on, no supervisor
            "rotation": rotation,
            "file_preview": file_preview,
            "mediainfo": mediainfo,
            "robot": robot,
            "pass_supervisor": pass_sup}


def _bundled_config() -> str | None:
    """Frozen builds carry a copy of the config.json used at build time -
    tiltboard.spec ships it under bundled/ so a bare .exe on a fresh machine
    starts from exactly those settings instead of plain defaults."""
    bundled = getattr(sys, "_MEIPASS", None)
    if not bundled:
        return None
    try:
        with open(os.path.join(bundled, "bundled", "config.json"), encoding="utf-8") as f:
            text = f.read()
    except OSError:  # bundle missing (e.g. hand-built exe) -> plain defaults
        return None
    try:
        json.loads(text)
    except ValueError:  # corrupt bundle would brick first run -> refuse it loudly
        log.warning("bundled config.json is unreadable; using built-in defaults")
        return None
    return text


def ensure_default_config() -> None:
    """A missing config.json is written out so the first run leaves an editable
    file behind next to the program. Frozen builds start from the config bundled
    at build time, plain runs from every default. An existing one - even a broken
    one - is never touched."""
    if os.path.isfile(CONFIG_PATH):
        return
    text = _bundled_config()
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            if text is None:  # unfrozen, or no usable bundle -> every default
                payload = {"host": "0.0.0.0", "port": 8000, "data_folder": "",
                           "rows": DEFAULT_ROWS, "columns": DEFAULT_COLUMNS,
                           "style": "classic", "slow_upload": 0,
                           # v2.0.0: optional repo-sync peer - "" keeps single-server mode
                           "server_1_sync": "", "server_2_sync": "", "sync_token": "",
                           "debug": 0,
                           # v2.1.0: optional password auth - empty values keep the board fully open
                           "pass_full_access": "", "pass_read_only": "",
                           # v2.6RC1: rotation/file_preview 1 = today's behaviour; pass_supervisor empty = no supervisor role
                           "rotation": 1, "file_preview": 1,
                           # v3.0.0RC5: mediainfo 1 = one facts line on media/picture/archive cards
                           "mediainfo": 1,
                           "pass_supervisor": ""}
                json.dump(payload, f, indent=2)
            else:
                f.write(text)
        log.info("no config.json found; wrote %r with defaults", CONFIG_PATH)
    except OSError as e:  # read-only install dir -> run on pure defaults anyway
        log.warning("could not create config.json (%s); using built-in defaults", e)


ensure_default_config()
if not os.path.isfile(CHAT_PATH):  # v1.16.x: first run leaves an empty board file behind
    try:
        with open(CHAT_PATH, "w", encoding="utf-8"):
            pass
        log.info("no chat.txt found; created empty %r", CHAT_PATH)
    except OSError as e:  # read-only install dir -> restore_chat swallows it at startup anyway
        log.warning("could not create chat.txt (%s); board starts empty in memory", e)
CONFIG = load_config()
HOST, PORT, DATA_FOLDER, ROWS, COLUMNS, SLOW_UPLOAD = (CONFIG["host"], CONFIG["port"],
                                            CONFIG["data_folder"], CONFIG["rows"],
                                            CONFIG["columns"], CONFIG["slow_upload"])
PAGE_SIZE = ROWS * COLUMNS  # default page size; visitors may override via cookie

# v2.0.0: every chat.txt read-modify-write (post/delete/rate) and the sync
# worker take this one lock, so two threads can never interleave a rewrite.
_chat_lock = threading.Lock()
SYNC_REMOTE = CONFIG["server_1_sync"]   # "" -> pure single-server mode, zero overhead
SYNC_TOKEN = CONFIG["sync_token"]       # both servers must hold the same string
ROBOT_NAME = CONFIG["robot"]            # v3.1.0: "" -> watcher off; name -> posts/tombstones cards for files dropped into DATA_FOLDER
_ROBOT_TICK = 5.0                       # v3.1.0: data-folder poll interval (user-approved)
# v2.6RC1: config switches that gate rendering (defaults above keep today's behaviour when keys are missing)
ROTATION_OFF = CONFIG["rotation"] == 0            # "rotation": 0 -> every card renders at 0deg; --tilt CSS animations untouched
FILE_PREVIEW = CONFIG["file_preview"] != 0        # "file_preview": 0 -> cards keep the download link only (pre-v2.4)
MEDIAINFO_ON = CONFIG["mediainfo"] != 0           # v3.0.0RC5: "mediainfo": 0 -> no facts line on media/picture/archive cards; the ?mediainfo=1 route answers with ""
AUTH_FULL = CONFIG["pass_full_access"]  # v2.1.0: password granting full access (post/delete/rate/download/read)
AUTH_RO = CONFIG["pass_read_only"]      # different non-empty value -> read-only role; identical to AUTH_FULL -> grants full
# v2.6RC1: pass_supervisor set -> a third role exists and /delete is locked to it alone;
# it also turns the board into a closed one even without pass_full_access.
AUTH_SUPER = CONFIG["pass_supervisor"]
AUTH_ENABLED = bool(AUTH_FULL or AUTH_SUPER)      # empty full-AND-supervisor password means no auth at all
# v2.1.6: full password set but no read-only one -> cookie-less visitors browse in read-only mode
# (board, downloads and ratings stay open; composer/delete hidden); the settings Login button is
# the way to enter pass_full_access and upgrade to a full session
AUTH_GUEST_RO = bool(AUTH_FULL) and not AUTH_RO
# Secret is derived from the three password strings themselves - no third key to manage, no DB.
# Changing ANY configured password invalidates every cookie issued before (by design).
_AUTH_SECRET = hashlib.sha256((AUTH_FULL + "|" + AUTH_RO + "|" + AUTH_SUPER).encode("utf-8")).digest() if AUTH_ENABLED else b""
_LOGIN_FAILS: dict[str, list[float]] = {}   # v2.1.0: per-IP failed-login timestamps (cheap brute-force cooldown)


def _auth_sign(role: str) -> str:
    """HMAC-SHA256 of the role string - the value stored in the HttpOnly tb_auth cookie."""
    return hmac.new(_AUTH_SECRET, role.encode("utf-8"), hashlib.sha256).hexdigest()


def _auth_role(cookie_header: str) -> str | None:
    """'full'/'ro' ('sup' only while pass_supervisor is configured) when a verifying tb_auth cookie
    is present, else None. Open board = always full."""
    if not AUTH_ENABLED:
        return "full"
    roles = ("full", "ro") + (("sup",) if AUTH_SUPER else ())  # v2.6RC1: stale sup cookies die with the config key
    for part in (cookie_header or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if key == "tb_auth":
            role, dot, sig = value.partition(".")
            if dot and role in roles and hmac.compare_digest(sig, _auth_sign(role)):
                return role
    # v2.1.6: no valid tb_auth cookie - a board configured without its own read-only key lets the
    # visitor straight in as 'ro' instead of the login dialog (guest mode; upgrade via Login button).
    # A distinct pass_read_only keeps today's behaviour: anonymous visitors still get the overlay.
    # v2.6RC1: a supervisor-only board must NOT lock anonymous out - they act as full and only lose
    # /delete (do_POST gate + TB_NODL); 'full' is returned, not None. Only fa+ro both set locks them out.
    return "full" if not AUTH_FULL else ("ro" if AUTH_GUEST_RO else None)


def _login_ok(password: str) -> str | None:
    """Role for a candidate password. An identical pass_read_only grants full too (user rule).
    Constant-time compares only - no early exit on mismatch."""
    if not AUTH_ENABLED or not password:
        return "full" if not AUTH_ENABLED else None
    # v2.6RC1: supervisor key first - it implies full everywhere and additionally unlocks /delete
    if AUTH_SUPER and hmac.compare_digest(password, AUTH_SUPER):
        return "sup"
    if hmac.compare_digest(password, AUTH_FULL):
        return "full"
    if AUTH_RO and hmac.compare_digest(password, AUTH_RO):
        return "ro"
    return None
# v2.0.0: every local chat.txt commit (post/rate/delete) wakes the sync worker via
# _sync_dirty() so a change is mirrored within one tick instead of waiting out ~3 s.
_sync_wake = threading.Event()
_robot_wake = threading.Event()  # v3.1.0: robot's own wake event - sharing _sync_wake made the two waiters steal each other's wakeups (tick took 2x the interval)
_pending_actions = queue.Queue()  # (action, payload) tuples the worker forwards before each poll


def _sync_dirty() -> None:  # callable from any request thread; no-op without server_1_sync
    if SYNC_REMOTE:
        _sync_wake.set()

try:  # a configured folder that cannot be created should be loud, not hidden
    os.makedirs(DATA_FOLDER, exist_ok=True)
except OSError as e:
    log.error("data folder %r is not usable: %s", DATA_FOLDER, e)
    sys.exit(1)

# Unbounded store, oldest first: keeps EVERY line of chat.txt so pagination
# and the /posts poller can serve any page (v1.5.2). Page slicing happens at
# render time; newest entries are rendered at the top of each page.
POSTS = []  # items: {"text","tilt","color","attach"?}


def available_styles() -> list[str]:
    """Sorted stems of every .css file in styles/ (the selectable themes)."""
    try:
        return sorted(
            name[:-4] for name in os.listdir(STYLES_DIR) if name.endswith(".css")
        )
    except OSError:  # missing styles dir -> no choices, only the classic fallback
        return []


def load_style():
    """Validate the configured style against styles/ and read its CSS. Returns
    (style_name, css_text); an unknown name falls back to 'classic'."""
    candidate = CONFIG["style"]
    if not os.path.isfile(os.path.join(STYLES_DIR, f"{candidate}.css")):
        log.warning("style %r not found in styles/; using 'classic'", candidate)
        candidate = "classic"
    with open(os.path.join(STYLES_DIR, f"{candidate}.css"), encoding="utf-8") as f:
        return candidate, f.read()


STYLE_NAME, STYLE_CSS = load_style()
STYLES_JSON = json.dumps(available_styles()).encode("utf-8")

# A chat.txt line may end with a trailing "file:///<path>" token naming the
# attachment stored in the data folder (kept on one line to preserve the
# one-line-one-tilt contract). The regex only matches a final token.
ATTACH_RE = re.compile(r"\s+(file://\S+)$")

# v1.23.0: a tilt line may end "Name: text::a:b:c:d file://..." - the rating
# suffix sits between the display text and any attachment tail. Position 1 is
# the thumbs-up count, then thumbs-down, heart, smiley.
RATING_RE = re.compile(r"::(\d+):(\d+):(\d+):(\d+)$")


# v2.0.0 sync: every chat.txt line carries one stable identity at the very end -
# "<8 hex of sha256(display text)>_<monotonic seq>" as a single whitespace-separated
# token after any rating tail and attachment token. The ID never changes once assigned
# (ratings keep it), so remote diffs can match lines by identity instead of position.
# Pre-sync history is backfilled with IDs on the first sync-enabled start.
LINE_ID_RE = re.compile(r" [0-9a-f]{8}_[1-9][0-9]*$")
_id_seq = 0      # caller must hold _chat_lock (persist_text / backfill both do)
_LAST_LINE_ID = ""  # v2.2.0: persist_text() fills it under _chat_lock; add_post() tags the in-memory post

def _strip_line_id(line: str) -> tuple[str, int]:
    """v2.0.0 sync: (line without ID token, seq-or-0). Call before ATTACH_RE/RATING_RE."""
    m = LINE_ID_RE.search(line.rstrip("\n"))
    if not m:
        return line.rstrip("\n"), 0
    base = line[:m.start()]
    return (base or "").rstrip(), int(m.group(0)[1:].rsplit("_", 1)[1])

def _new_line_id(display_text: str) -> str:
    """v2.0.0 sync: fresh ID token for display text without rating tail; caller holds _chat_lock."""
    global _id_seq
    digest = hashlib.sha256(display_text.encode("utf-8")).hexdigest()[:8]
    _id_seq += 1  # v2.2.x fix A: seq must never repeat - sync diff keys lines by this token (was read-only)
    return f"{digest}_{_id_seq}"

def split_line(line: str) -> tuple[str, str | None]:
    """Split a chat.txt line into (display text, attachment path or None)."""
    m = LINE_ID_RE.search(line.rstrip("\n"))  # v2.0.0: strip the stable ID before ATTACH_RE
    if m:
        line = line[:m.start()]
    m = ATTACH_RE.search(line)
    if not m:
        return line.rstrip("\n"), None
    try:  # file://E:/a b.png -> E:/a b.png ; UNC //server/share keeps both slashes
        parsed = urlparse(m.group(1))
        path = unquote(parsed.path)
        if len(parsed.netloc) == 2 and parsed.netloc[1] == ":":
            p = parsed.netloc + path          # file://E:/x -> drive letter in netloc
        elif path.startswith("//"):
            p = path                          # UNC //server/share keeps both slashes
        else:
            p = path.lstrip("/")              # file:///E:/x style
        return line[:m.start()].rstrip(), (p or None)
    except ValueError:
        return line.rstrip("\n"), None


def _new_post(text: str, attach: dict | None = None) -> dict:
    post = {
        "text": text,
        # v2.6RC1: tilt is runtime-only (re-rolled on every boot anyway), so "rotation": 0 just stops the roll -
        # stored history and all --tilt CSS animations stay untouched
        "tilt": 0 if ROTATION_OFF else round(random.uniform(-7, 7), 2),
        "color": random.randrange(NUM_COLORS),
    }
    if attach:
        post["attach"] = attach  # {"url","name","is_image","preview"} - see describe_attach()
    return post


def restore_posts() -> None:
    """Load every persisted tilt from chat.txt so the board survives a restart.

    v1.5.2: ALL non-empty lines are kept - page slicing happens at render
    time, so history older than one page is still reachable after restart.
    Tilt and color are re-rolled randomly. A trailing file:// token is
    re-linked if its file still exists in the data folder, otherwise the raw
    line degrades to plain text.
    """
    try:
        with open(CHAT_PATH, encoding="utf-8") as f:
            lines = [line.rstrip("\n") for line in f if line.strip()]
    except OSError:  # no chat.txt yet - first run
        return
    POSTS.clear()  # v2.3.x sync fix A: rebuild, never append over stale entries (_sync_apply_lines re-runs this)
    log.info("restored %d tilt%s from chat.txt", len(lines), "" if len(lines) == 1 else "s")
    for line in lines:
        im = LINE_ID_RE.search(line)  # v2.2.0: read the sync ID from the raw line - split_line strips it internally
        text, path = split_line(line)
        attach = describe_attach(path) if path else None
        post = _new_post(text, attach)
        if im:
            post["id"] = im.group(0).strip()  # v2.2.0: stable /swap identity (absent pre-sync -> text fallback)
        m = RATING_RE.search(text)  # v1.23.0: peel the rating tail off the display text
        if m:
            post["text"] = text[:m.start()].rstrip()
            post["rating"] = [int(g) for g in m.groups()]
        POSTS.append(post)


def persist_text(text: str, stored_name: str | None = None) -> None:
    """Append a tilt to chat.txt - append-only since v1.5.2.

    The file grows without bound; rows x columns only size each rendered
    page, so history older than one page is never destroyed. With an attachment
    the line becomes "<text> file:///<absolute path>", forward-slashed and
    %20-escaped so split_line() can read it back.
    """
    display = text  # v2.2.x fix B: the attachment path must NOT feed the digest - identical tilts on
    # boards with different data_folder paths mint ONE shared ID (remote diff + local dedupe rely on it)
    if stored_name:
        local = os.path.normpath(os.path.join(DATA_FOLDER, stored_name)) \
            .replace("\\", "/")  # E:\data\x.jpg -> E:/data/x.jpg ; UNC keeps //server
        text += f" file://{local.replace(' ', '%20')}"
    global _LAST_LINE_ID  # v2.2.0: add_post() reads it right after this call (same thread)
    with _chat_lock:  # v2.0.0: appends share one lock with delete/rate rewrites
        token = _new_line_id(display)  # v2.0.0: new posts carry their stable ID at write time
        text += " " + token
        _LAST_LINE_ID = token  # v2.2.0: swap identity for the post being appended right now
        with open(CHAT_PATH, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def backfill_line_ids() -> None:
    """v2.0.0 sync: stable-ID assignment for pre-sync chat.txt history + seq seed.

    Runs unconditionally - in main() and before every /sync/state answer we serve. Idempotent:
    when every line already ends with an ID this is one read pass that only raises the
    in-memory sequence counter above the file's highest seq, so a restart can never let
    _new_line_id() reuse a number an existing line already carries (the passive /sync/state
    map keys lines by ID and would silently collapse such a collision). New posts always get
    their IDs at write time instead (persist_text).
    """
    global _id_seq
    with _chat_lock:
        try:
            lines = open(CHAT_PATH, encoding="utf-8").read().splitlines()
        except OSError:
            return  # unreadable file - the next successful run will retry
        need, max_seq = False, 0
        for ln in lines:
            if not ln.strip():
                continue
            _, seq = _strip_line_id(ln)
            max_seq = max(max_seq, seq)
            if seq == 0:  # no ID yet - this is the pre-sync history
                need = True
        if not need:
            _id_seq = max(_id_seq, max_seq)  # restart seed: continue above every existing seq
            return  # every line already carries an identity - nothing to write
        new_lines, n, changed = [], max_seq, 0
        for ln in lines:
            if not ln.strip():
                new_lines.append(ln)
                continue
            base, seq = _strip_line_id(ln)
            if seq > 0:
                new_lines.append(ln)  # keep byte-for-byte, ID already assigned
                continue
            am = ATTACH_RE.search(base.rstrip("\n"))      # rating tail may sit between text and attach
            base2 = (base[:am.start()] if am else base).rstrip("\n")
            rm = RATING_RE.search(base2)
            if rm:
                base2 = base2[:rm.start()].rstrip()
            n += 1
            new_lines.append(f"{ln} {hashlib.sha256(base2.encode('utf-8')).hexdigest()[:8]}_{n}")
            changed += 1
        tmp = CHAT_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                for ln in new_lines:
                    if ln.strip():
                        f.write(ln + "\n")
            os.replace(tmp, CHAT_PATH)
            _id_seq = n
        except OSError as e:
            log.warning("ID backfill failed: %s - will retry on next start", e)
    log.info("backfilled stable line IDs for %d pre-sync lines (max seq now %d)", changed, n)

def add_post(text: str, stored_name: str | None = None) -> None:
    persist_text(text, stored_name)
    attach_path = os.path.join(DATA_FOLDER, stored_name) if stored_name else None
    post = _new_post(text, describe_attach(attach_path))
    if _LAST_LINE_ID:  # v2.2.0: same stable ID the line just got on disk -> /swap identity travels in memory too
        post["id"] = _LAST_LINE_ID
    POSTS.append(post)
    snippet = text.replace("\n", " ")[:60]  # one-line digest; escapes stay readable
    log.info("tilt posted: %s%s", snippet,
             f" (attachment {stored_name})" if stored_name else "")
    if log.isEnabledFor(logging.DEBUG):  # v1.24.0: extended logging - which chat.txt line this post became
        try:
            with open(CHAT_PATH, encoding="utf-8") as f:
                total = sum(1 for _ in f)
        except OSError:
            total = -1
        log.debug("action=post text=%r attach=%s -> appended as chat.txt line %d of %d",
                  snippet, stored_name or "-", total, max(total, 1))


def _mediainfo_supported(ext: str, name: str) -> bool:
    """v3.0.0RC6: the ONE eligibility check for the ?mediainfo=1 facts line, shared by the
    /files route and describe_attach() - a card's "meta" flag therefore always means the
    route will answer it (empty text = no line; "mediainfo": 0 returns empty everywhere)."""
    return (PREVIEW_TYPES.get(ext) in ("mediainfo", "media") or ext in PICTURE_EXTS
            or PREVIEW_TYPES.get(ext) in ("archive", "exe", "ico", "wmf", "icl") or _is_archive_name(name))


def describe_attach(local_path: str | None) -> dict | None:
    """Web-facing attachment metadata for a file inside the data folder.

    Returns {"url", "name", "is_image", "preview", "meta"} or None when unusable;
    callers degrade to plain text so a moved/removed data folder never breaks rendering.
    """
    if not local_path:
        return None
    try:
        real = os.path.realpath(local_path)
        root = os.path.realpath(DATA_FOLDER)
        if os.path.commonpath([real, root]) != root or not os.path.isfile(real):
            return None  # outside the data folder (or gone) - treat as plain text
    except ValueError:
        return None
    name = os.path.basename(real)
    ext = os.path.splitext(name)[1].lower()
    if FILE_PREVIEW:
        # v2.3.0+ in-card preview type; v2.6RC1: "file_preview": 0 skips the lookup entirely so cards
        # fall back to the plain download link exactly like pre-v2.4 (images keep their <img>, they never had this key)
        if ext in (".ai", ".eps"):   # v2.8rc1: Illustrator's "Create PDF compatible file" output and dual-encoded EPS literally start with %PDF- - sniff it and route straight into the pdf viewer (pdf.js locates its xref at EOF, the PS-era preamble is tolerated). Pure PostScript keeps no preview slot at all - Pillow 10.x dropped PsImagePlugin entirely, so there is NO pure-Python reader left to try; Ghostscript would be a system binary and stays outside this model
            ptype = None
            try:
                with open(real, "rb") as fh:
                    ptype = "pdf" if b"%PDF-" in fh.read(65536) else None
            except OSError:
                pass
        else:
            ptype = PREVIEW_TYPES.get(ext) or ("archive" if _is_archive_name(name) else None)  # v2.5: split volumes too
    else:
        ptype = None
    # v3.0.0RC6: "file_preview": 0 now also suppresses native image previews - is_image flips to False
    # here (the ONE place both the server renderer and the JS live-post re-render read), so pictures fall
    # through to the plain download link exactly like every other previewed format. No JS change needed.
    # v3.2.0rc1: size + creation/modification times ride on the attach dict - both render paths (server HTML
    # and JS) append them next to the filename label (small: "name (12.4 KB)", big card: "name (12.4 KB |
    # 29.12.2026 19:12)" - one date when created == modified, arrow form when they differ). NOT part of the
    # link and never stored in chat.txt - read from the filesystem at render time only, so a renamed/deleted
    # file simply loses its info. Windows st_ctime IS the creation time (the POSIX change-time caveat only
    # applies on Linux/macOS, where it degrades to the same value mtime carries anyway - harmless).
    try:
        st = os.stat(real)
        size, mtime, ctime = st.st_size, int(st.st_mtime), int(st.st_ctime)
    except OSError:
        size, mtime, ctime = None, None, None
    return {"url": "/files/" + quote(name), "name": name,
            "is_image": FILE_PREVIEW and ext in IMAGE_EXTS, "preview": ptype,
            "meta": _mediainfo_supported(ext, name),   # v3.0.0RC6: the facts line survives file_preview:0 (mediainfo:1) - both degraded render paths fetch ?mediainfo=1 for it
            "size": size, "mtime": mtime, "ctime": ctime,   # v3.2.0rc1: None when the file vanished between check and stat
            "created": _tb_created(real, ext, ctime)}   # v3.2.0rc1 round 7: real creation date from embedded metadata (EXIF/OOXML/ODF/PDF) - None when not found, JS then falls back to ctime


# v1.16.2 - paperclip attachments ALWAYS upload chunk-by-chunk (see /upload/init,
# /upload/chunk), so neither the server nor the browser ever buffers a whole
# multi-GB file in RAM; drops/pastes stay on the direct path up to 256 MB.
CHUNK_UPLOAD_LIMIT = 32 * 1024 * 1024
STREAM_BUF = 1024 * 1024  # read/write block size for streaming uploads and downloads


def reserve_upload(filename: str) -> str | None:
    """Reserve a stored file name for a chunked upload (v1.16.0).

    Same sanitisation and collision numbering as save_upload, but the file is
    created empty first - exclusive creation ("xb") makes concurrent uploads
    race-safe. The client then streams chunks into it; /post commits the name.
    """
    base = os.path.basename((filename or "").replace("\\", "/"))
    # v2.4.x: the old [:60] cut the WHOLE name including its extension - a long Czech .docx title lost both its tail and ending. Windows MAX_PATH leaves ~180 chars inside data/, so cap only the sanitized STEM at 170; the extension always survives.
    safe = re.sub(r"[^\w.\-]+", "_", base).strip("._") or "file"
    stem, ext = os.path.splitext(safe)
    if len(stem) > 170:   # very long title: keep the ending readable, never drop its type
        safe = f"{stem[:170]}{ext}"
        stem = stem[:170]
    n = 0
    while True:
        stored_name = f"{stem}_{n}{ext}" if n else safe
        try:
            open(os.path.join(DATA_FOLDER, stored_name), "xb").close()
            return stored_name
        except FileExistsError:
            n += 1
        except OSError as e:
            log.warning("could not reserve attachment %r: %s", stored_name, e)
            return None


def _stored_path(name) -> str | None:
    """Realpath of a client-supplied stored name, or None when it escapes the data folder."""
    if not isinstance(name, str) or not name or os.path.basename(name) != name:
        return None
    real = os.path.realpath(os.path.join(DATA_FOLDER, name))
    try:
        inside = os.path.commonpath([real, os.path.realpath(DATA_FOLDER)]) == os.path.realpath(DATA_FOLDER)
    except ValueError:  # cross-drive / UNC-vs-local mismatch -> outside
        inside = False
    return real if inside and os.path.isfile(real) else None


def save_upload(filename: str, data: bytes) -> str | None:
    """Store an upload inside the data folder under its own name when free.

    The sanitized original basename is used as-is; a collision numbers the file
    before its extension (report.pdf, report_1.pdf, report_2.pdf ...). Exclusive
    creation ("xb") makes concurrent uploads race-safe without any randomness;
    returns the stored file name or None when nothing could be written.
    """
    base = os.path.basename((filename or "").replace("\\", "/"))
    # v2.4.x: the old [:60] cut the WHOLE name including its extension - a long Czech .docx title lost both its tail and ending. Windows MAX_PATH leaves ~180 chars inside data/, so cap only the sanitized STEM at 170; the extension always survives.
    safe = re.sub(r"[^\w.\-]+", "_", base).strip("._") or "file"
    stem, ext = os.path.splitext(safe)
    if len(stem) > 170:   # very long title: keep the ending readable, never drop its type
        safe = f"{stem[:170]}{ext}"
        stem = stem[:170]
    n = 0
    while True:
        stored_name = f"{stem}_{n}{ext}" if n else safe
        try:
            with open(os.path.join(DATA_FOLDER, stored_name), "xb") as f:
                f.write(data)
            return stored_name
        except FileExistsError:
            n += 1
        except OSError as e:
            log.warning("could not store attachment %r: %s", stored_name, e)
            return None


def parse_multipart(body: bytes, content_type: str):
    """Minimal multipart/form-data parser (the cgi module vanished in 3.13).

    v2.4.0: raw-bytes boundary split instead of BytesParser - the email header
    grammar mangled non-latin-1 filename bytes (Czech etc.) and dropped such
    parts from `files` entirely, so a drop produced a post without attachment.
    Browsers always send unescaped UTF-8 inside filename="..."; spaces are fine.

    Returns (fields dict, list of (field_name, filename, payload_bytes)).
    """
    fields: dict[str, str] = {}
    files: list[tuple[str, str | None, bytes]] = []
    m = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not m:
        return fields, files
    delim = b"--" + m.group(1).encode("latin-1", "replace")
    for chunk in body.split(delim):
        if not chunk or chunk.startswith(b"--"):  # piece before first boundary / final terminator
            continue
        part = chunk.lstrip(b"\r\n")  # the CRLF after each boundary line
        if part.endswith(b"\r\n"):    # framing CRLF before the next delimiter - never payload (RFC 2046)
            part = part[:-2]
        raw_head, _, payload = part.partition(b"\r\n\r\n")
        name_m = re.search(rb'name="([^"]*)"', raw_head)
        file_m = re.search(rb'filename="([^"]*)"', raw_head)
        if not name_m:
            continue
        fname = file_m.group(1).decode("utf-8", "replace") if file_m else None
        (files.append((name_m.group(1).decode("latin-1"), fname, payload))
         if fname is not None else fields.__setitem__(name_m.group(1).decode("latin-1"), payload.decode("utf-8", "replace")))
    return fields, files


# v2.1.x - no separate login document any more: unauthenticated visitors get this very page
# (PAGE below) with __POSTS__/pagers baked empty, plus an inline script that reveals the themed
# #loginOverlay and hides composer/search/pager. The gear icon keeps working pre-login, header.html
# renders, and /style.css themes everything like a normal card. /login sets the signed cookie;
# location.replace('/') then re-enters do_GET with that role and fills the board.
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tiltboard</title>
<style>/* v2.1.6: hide the page from the very first byte - the rules in <style id="settingsStyles">
   arrive only after all card markup (line ~805), so a full reload could still paint one unstyled
   frame before they apply; this inline head rule closes that window, revealed by html.tb-loaded.
   The timeout below guarantees reveal even if the theme sheet never applies. */
body { visibility: hidden; }
html.tb-loaded body { visibility: visible !important; }</style>
<link id="theme" rel="stylesheet" href="/style.css">
<script>  /* v2.0.1 hotfix: apply the cookie theme synchronously, before first paint - kills the
   flash of the config-default style that used to show for a moment after every refresh */
(function () {
  try {
    for (const part of document.cookie.split(";")) {
      const idx = part.indexOf("=");
      if (idx > -1 && part.slice(0, idx).trim() === "tiltboard") {
        const s = new URLSearchParams(decodeURIComponent(part.slice(idx + 1))).get("style");
        if (s) document.getElementById("theme").href = "/style.css?name=" + encodeURIComponent(s);
      }
    }
  } catch (e) {}
})();
</script>
<script>/* v2.1.6: raise html.tb-loaded only once /style.css has really applied - the shared CSS below keeps
   body invisible until then, so a reload (post/delete/style/rows-cols) never flashes plain text +
   raw pictures for one frame. A sheet entry appears in document.styleSheets as soon as <link> is
   parsed, even while still downloading - on every cold load (cleared cache / new visitor; /style.css
   is served no-store) the old href-only check revealed too early and flashed. The poll now verifies
   cssRules are actually readable before revealing; 'error' reveals too, and a 1500 ms safety timeout
   guarantees the page can never stay hidden (missing/blocked theme). */
(function () {
  var done = false;
  function ready() { if (!done) { done = true; document.documentElement.classList.add("tb-loaded"); } }
  var l = document.getElementById("theme");
  if (l) { l.addEventListener("load", ready); l.addEventListener("error", ready); }
  (function check() {
    for (var s of document.styleSheets) if ((s.href || "").indexOf("/style.css") > -1) return ready();
    setTimeout(check, 5);
  })();
  setTimeout(ready, 2000);  // bounded reveal: a missing/blocked theme must not hide the page forever
})();
</script>
<script>/* v2.1.x: pre-login visitors still get this document (themed, gear icon live) but the server
   bakes the card area empty and sets TB_AUTH_MODE; the script at <body> start then reveals the
   themed login dialog and hides composer/search/pager until /login issues a signed cookie. */
window.TB_AUTH_MODE = __AUTH_MODE__;
</script>
<link rel="icon" type="image/x-icon" href="/favicon.ico">  <!-- v1.27.0 -->
</head>
<body>
<button id="searchIcon" title="Search tilts &nbsp;(n:name · f:file · c:text)" aria-pressed="false">&#128269;</button>
<input id="searchInput" class="hidden" type="text" maxlength="200" autocomplete="off"
       placeholder="Search…  n:name · f:file · c:text" aria-label="Search tilts">
<button id="settingsIcon" title="Page settings">&#9881;</button>

<div id="settingsBox" class="hidden" aria-hidden="true">
  <div class="row"><label for="nameInput">Name</label><input id="nameInput" type="text" maxlength="30"></div>
  <div class="row"><label for="styleSelect">Style</label><select id="styleSelect"></select></div>
  <div class="row"><label for="colsInput" title="How many cards sit side by side in one row">Columns</label><input id="colsInput" type="number" min="1" max="100"></div>
  <div class="row"><label for="rowsInput" title="How many rows of cards fill one page">Rows</label><input id="rowsInput" type="number" min="1" max="1000"></div>
  <div class="row"><label for="rotInput" title="Unchecked: every card renders perfectly straight, no random tilt">Rotation</label><input id="rotInput" type="checkbox"></div>
  <div class="row"><label></label><button id="reloginBtn" type="button" hidden>Login</button></div>
</div>

<!-- v3.2.0rc4: the old permanent hint line inside the settings box, demoted to a short-lived toast shown when the gear opens the box. -->
<div id="settingsHint" class="hidden" role="status">Changes are saved to your browser (cookie) and applied on reload.</div>

<!-- v3.2.0rc4: first-visit onboarding - a visitor without the tiltboard cookie gets this
     welcome dialog instead of the auto-opened settings box. Same .dialog anatomy as the
     login/delete dialogs, so every theme styles it for free. The Next button walks a short
     tour (name -> theme -> grid -> login) flashing each control; Finish closes it and the
     box flies into the settings gear (same cookie-save + reload path as the gear). -->
<div id="welcomeOverlay" class="hidden" aria-hidden="true">
  <div class="dialog" id="welcomeDialog" role="alertdialog" aria-modal="true"
       aria-labelledby="welcomeTitle">
    <p id="welcomeTitle">Welcome to <b>Tiltboard</b>!</p>
    <p class="hint" id="welcomeHint">Pick a name &mdash; it labels every message you post, so others know who said what.</p>
    <div id="wcLink" aria-hidden="true"></div>  <!-- v3.2.0rc4: connector line from the hint bubble down to the flashed control rectangle -->
    <div class="row" id="wcName"><label for="wcNameInput">Name</label><input id="wcNameInput" type="text" maxlength="30" autocomplete="off"></div>
    <div class="row" id="wcStyle"><label for="wcStyleSelect">Style</label><select id="wcStyleSelect"></select></div>
    <div class="row" id="wcCols"><label for="wcColsInput">Columns</label><input id="wcColsInput" type="number" min="1" max="100"></div>
    <div class="row" id="wcRows"><label for="wcRowsInput">Rows</label><input id="wcRowsInput" type="number" min="1" max="1000"></div>
    <div class="row" id="wcRot"><label for="wcRotInput" title="Unchecked: every card renders perfectly straight, no random tilt">Rotation</label><input id="wcRotInput" type="checkbox"></div>
    <div class="btns" id="wcBtns"><button id="wcStart" type="button" hidden>Start</button><button id="wcNext" type="button">Next</button></div>
  </div>
</div>

<div id="confirmOverlay" class="hidden" aria-hidden="true">
  <div class="dialog" role="alertdialog" aria-modal="true" aria-labelledby="delMsg">
    <p id="delMsg"></p>
    <div class="btns"><button id="delYes">Delete</button><button id="delNo">Cancel</button></div>
  </div>
</div>

<!-- v2.1.x: pre-login shell - same .dialog anatomy as the delete dialog, so every theme styles it -->
<div id="loginOverlay" class="hidden" aria-hidden="true">
  <form id="loginForm" class="dialog">
    <!-- Chromium a11y asks password forms to carry an (optionally hidden) username field;
         .sr-only keeps it in the DOM but visually absent. See styles note v2.1.x -->
    <input id="loginUser" class="sr-only" type="text" autocomplete="username"
           aria-hidden="true" tabindex="-1">
    <p><b>Tiltboard</b> &mdash; access required</p>
    <input id="loginPass" type="password" maxlength="128" autocomplete="current-password"
           placeholder="Access password" aria-label="Access password">
    <p class="hint" id="loginMsg"></p>
    <div class="btns"><button id="loginGo" type="submit">Unlock</button></div>
  </form>
</div>

<div class="wrap">
__HEADER__
__ARROWS_TOP__
    <form class="composer" method="post" action="/post" enctype="multipart/form-data">
    <div class="msg-wrap">
      <textarea id="message" name="message" rows="1" placeholder="Say something... (paste or drop files)" autofocus></textarea>
      <div id="uploadProg" class="hidden"><div id="uploadFill"></div><span id="uploadLabel"></span></div>
      <div id="pendingChips"></div>  <!-- v1.19.x: chips live INSIDE the box, top-right corner -->
    </div>
    <div id="emojiPicker" class="hidden"></div>
    <button id="emojiBtn" type="button" title="Add an emoji">&#128578;</button>
    <button id="attachBtn" type="button" title="Attach a file">&#128206;</button>
      <input id="filePick" type="file" multiple hidden>
      <button id="post" type="submit">Post</button>
    </form>

  <div class="board" id="board">
__POSTS__
  </div>
__ARROWS_BOTTOM__
</div>

<script>/* v2.1.x: runs after all board markup is parsed - an unlocked visitor sees only the
   (themed) login dialog and the settings gear; composer/search/pager stay hidden until the
   signed cookie from /login arrives on location.replace('/'). */
window.TB_AUTH_ENABLED = __AUTH_ENABLED__;  // auth configured at all - Login button in settings even when logged in
  window.tbRelock = function (keepHeader) {  // v2.1.x: shared by the locked-page reveal AND the Login button (re-lock while logged in); v3.2.0rc4: exposed on window so the welcome dialog's Login step can raise it;
    // v2.1.2: keepHeader keeps .wrap visible so header.html still renders on the login screen
    // (a locked page bakes empty posts and pagers, nothing sensitive can leak from it)
    // v3.2.0rc4: relock() marks the box as closed by ITSELF (data-relocked) so the welcome
    // Login step can restore it later WITHOUT opening it first - a plain relock would have
    // dismissed the login overlay instantly (dismissLogin restores a data-relocked box).
    if (arguments.length > 1) {
      var rbx = document.getElementById("settingsBox");
      if (rbx) { rbx.setAttribute("data-relocked", "1"); rbx.setAttribute("aria-hidden", "true"); }
    }
    var w = document.querySelector(".wrap"); if (w && !keepHeader) w.style.display = "none";
    ["searchIcon", "searchInput"].forEach(function (id) { var el = document.getElementById(id); if (el) el.style.display = "none"; });
    var sbx = document.getElementById("settingsBox");
    if (sbx) {
      if (!sbx.classList.contains("hidden")) sbx.setAttribute("data-relocked", "1");  // remember we closed it, so dismiss can reopen
      sbx.classList.add("hidden"); sbx.setAttribute("aria-hidden", "true");
    }
    var lo = document.getElementById("loginOverlay");
    lo.classList.remove("hidden");
    lo.setAttribute("aria-hidden", "false");
    document.getElementById("loginPass").focus();
  };
  var rb = document.getElementById("reloginBtn");   // v2.1.x: Login button in settings - also for logged-in users
  if (rb) { rb.hidden = !window.TB_AUTH_ENABLED; if (window.TB_AUTH_ENABLED) rb.onclick = function () { window.tbRelock(); }; }  // v3.2.0rc4: no-arg call - keepHeader stays undefined (wrap hidden, pre-rc4 behavior); wrapped so the click event is never the (length-1) argument
  if (window.TB_AUTH_MODE) {
    document.querySelectorAll(".composer, .pager, #searchIcon, #searchInput, .arrow, #board")
      .forEach(function (el) { el.style.display = "none"; });  // v2.1.2: #board stays hidden too
    window.tbRelock(true);  // v2.1.2: header.html remains visible on the login screen
  }
  // v2.1.x: a logged-in user who re-locked via the Login button can walk away again -
  // Escape or a click on the backdrop restores exactly what relock() hid (the board,
  // search icons, settings box). Locked visitors just get their locked screen back.
  var loEl = document.getElementById("loginOverlay"), lfEl = document.getElementById("loginForm");
  function dismissLogin() {
    if (!loEl || loEl.classList.contains("hidden")) return;
    loEl.classList.add("hidden"); loEl.setAttribute("aria-hidden", "true");
    var w = document.querySelector(".wrap"); if (w) w.style.display = "";  // v2.1.2: wrap was never hidden on a locked page
    ["searchIcon", "searchInput"].forEach(function (id) {
      var el = document.getElementById(id); if (el) el.style.display = window.TB_AUTH_MODE ? "none" : ""; });
    var sbx = document.getElementById("settingsBox");
    if (sbx && sbx.getAttribute("data-relocked") === "1") {
      sbx.classList.remove("hidden"); sbx.setAttribute("aria-hidden", "false");
      sbx.removeAttribute("data-relocked");
      // v3.2.0rc4: the box comes back WITHOUT a gear click, so its inputs were never prefilled
      // - a later save from this box would have written stale/empty values. Prefill from the
      // cookie (the same read the gear-open path does).
      const s = readCookie();
      const ni = document.getElementById("nameInput"), ss = document.getElementById("styleSelect");
      const ci = document.getElementById("colsInput"), ri = document.getElementById("rowsInput"), roi = document.getElementById("rotInput");
      if (ni) ni.value = (s && s.get("name")) || "User";
      if (ss && s && s.get("style")) ss.value = s.get("style");
      if (ci) ci.value = cleanGrid(s && s.get("cols"), window.DEFAULT_COLUMNS, 100);
      if (ri) ri.value = cleanGrid(s && s.get("rows"), window.DEFAULT_ROWS, 1000);
      if (roi) roi.checked = rotRead(s) === 1;
    }
  }
  if (loEl) {
    loEl.addEventListener("click", function (e) { if (e.target === loEl) dismissLogin(); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !loEl.classList.contains("hidden") && lfEl && !lfEl.classList.contains("busy")) {
        e.preventDefault(); dismissLogin();
      }
    });
  }
</script>
<script>/* v3.2.0rc4: first-visit onboarding. Runs only when the settings IIFE found no
   cookie (it calls tbWelcomeStart); the dialog owns name/style/grid/rotation, walks a
   3-step flashing tour on Next, and its final Finish copies the values into the settings
   inputs, flies into the gear, then saves via the gear's own save+reload path. A locked
   board (TB_AUTH_MODE) shows a Start button first so the login screen is not buried. */
(function () {
  const ov = document.getElementById("welcomeOverlay");
  if (!ov) return;
  const dlg = document.getElementById("welcomeDialog");
  const hint = document.getElementById("welcomeHint");
  const nextBtn = document.getElementById("wcNext");
  const startBtn = document.getElementById("wcStart");
  const rows = ["wcName", "wcStyle", "wcCols", "wcRows", "wcRot"].map(id => document.getElementById(id));
  const nameIn = document.getElementById("wcNameInput");
  const styleSel = document.getElementById("wcStyleSelect");
  const colsIn = document.getElementById("wcColsInput"), rowsIn = document.getElementById("wcRowsInput");
  const rotIn = document.getElementById("wcRotInput");
  const inputs = { name: nameIn, style: styleSel, cols: colsIn, rows: rowsIn, rot: rotIn };  // v3.2.0rc4: one handle for the cookie prefill-back (tbCookiePrefill)
  const locked = !!window.TB_AUTH_MODE;
  // Tour: 0 = name, 1 = style, 2 = grid+rotation, 3 = login (or Finish). Step 0 is the
  // resting state (no flash); Next flashes the row group it is explaining.
  const HINTS = [
    "Pick a name \u2014 it labels every message you post, so others know who said what.",
    "Choose a theme \u2014 it restyles the whole page.",
    "Set the grid: how many cards per row and per page. Rotation: uncheck it for perfectly straight cards.",
  ];
  let step = 0, started = !locked;
  // v3.2.0rc4: the hint is a colored bubble; each step has its own hue, and a connector
  // line is drawn from the bubble down to the flashed (same-colored) control rectangle.
  const BUB = ["#2b7a9e", "#7a52a8", "#b0742a", "#3d7a3d"];
  const link = document.getElementById("wcLink");
  function flash(i) {
    rows.forEach(r => r.classList.remove("wc-flash"));
    dlg.classList.remove("wc-flash-btns");
    link.style.display = "none";
    if (i < 0) return;
    let group;
    if (i === 2) group = rows.slice(2);                 // grid + rotation share ONE rectangle
    else if (i === 3) { group = []; dlg.classList.add("wc-flash-btns"); }  // login/Start step
    else group = [rows[i]];
    group.forEach(r => { void r.offsetWidth; r.classList.add("wc-flash"); });
    // v3.2.0rc4: controls to fill keep blinking until Next is pressed (infinite wcFlash).
    // v3.2.0rc4: step-gating - step 0: only Name editable; step 1: Name+Style; step 2+: all.
    const editable = i <= 0 ? [nameIn] : i === 1 ? [nameIn, styleSel] : [nameIn, styleSel, colsIn, rowsIn, rotIn];
    [nameIn, styleSel, colsIn, rowsIn, rotIn].forEach(el => {
      el.disabled = editable.indexOf(el) === -1;
      el.closest(".row").classList.toggle("wc-locked", el.disabled);
    });
    // Connector: one vertical segment from the bubble bottom to the top of the
    // highlighted group (or the buttons row). The dialog is position:static, so the
    // line is placed in the overlay's coordinate space and the overlay centers it.
    const or = ov.getBoundingClientRect();
    const hb = hint.getBoundingClientRect();
    // v3.2.0rc4: target the row, not the input - the input sits a few px inside the row,
    // which left the step-0 line shorter than the draw threshold (invisible in step 1).
    const target = (i === 3 ? document.getElementById("wcBtns") : group[0]);
    const tb = target.getBoundingClientRect();
    const top = hb.bottom - or.top, h = tb.top - or.top - top;
    if (h > 2) {
      link.style.cssText = "display:block;left:50%;width:3px;top:" + top + "px;height:" + h + "px;";
      link.style.background = BUB[Math.min(i, BUB.length - 1)];
    }
  }
  function paint() {
    // v3.2.0rc4: step-3 hint points at the actual button the user must press next.
    hint.textContent = step < 3 ? HINTS[step] : (locked
      ? "Press Start to unlock the board \u2014 the password comes next."
      : "Ready! Press Login to change user level \u2014 or Finish to start posting.");
    hint.style.background = BUB[Math.min(step, BUB.length - 1)];
    hint.style.borderColor = BUB[Math.min(step, BUB.length - 1)];
    // v3.2.0rc4: the Start/Login button lives on the dialog in both modes - on a
    // locked board it unlocks first, otherwise it is a tour step that introduces it.
    startBtn.hidden = false;
    startBtn.textContent = locked ? "Start" : "Login";
    nextBtn.hidden = locked && !started;
    nextBtn.textContent = step < 3 ? "Next" : "Finish";
    // v3.2.0rc4: Next is not pressable until the name is filled (step 0 only -
    // later steps keep it live even if the name is later cleared).
    nextBtn.disabled = step === 0 && !nameIn.value.trim();
    // v3.2.0rc4: flash+gating run from step 0 even before Start (locked board) -
    // the name step blinks and locks the rest immediately; only focus needs started.
    flash(step);
    if (started) (step === 0 ? nameIn : step === 1 ? styleSel : step === 2 ? colsIn : startBtn).focus();
  }
  nextBtn.addEventListener("click", () => {
    if (locked && !started) { started = true; paint(); return; }
    if (step < 3) { step++; paint(); return; }
    finish();
  });
  startBtn.addEventListener("click", () => {
    // v3.2.0rc4: locked board - Start unlocks first; unlocked board - the Login step's
    // button raises the login overlay (change user level) behind the minimized dialog.
    if (locked && !started) { started = true; paint(); return; }
    if (step === 3 && window.TB_AUTH_ENABLED && window.tbRelock) {
      window.tbMarkSeen();  // v3.2.0rc4: the login round-trip reloads the page - mark seen at click time, so no timeout race can let the dialog greet again after login
      // v3.2.0rc4: persist the name/style/grid picked in the dialog before relocking - the
      // login round-trip used to reload with no cookie written, so the name was lost.
      // The settings box is hidden here, so closeAndReload would have reloaded (skipped by
      // its hidden-box guard) - copy into the inputs and write the cookie directly instead.
      const nm = nameIn.value.trim() || "User";
      document.getElementById("nameInput").value = nm;
      styleSel.value && (document.getElementById("styleSelect").value = styleSel.value);
      document.getElementById("colsInput").value = colsIn.value;
      document.getElementById("rowsInput").value = rowsIn.value;
      document.getElementById("rotInput").checked = rotIn.checked;
      window.tbWriteCookie && window.tbWriteCookie(nm, styleSel.value, colsIn.value, rowsIn.value, rotIn.checked ? 1 : 0);
      window.tbCookiePrefill(inputs);  // v3.2.0rc4: the welcome inputs just became the cookie - re-read it back so the dialog never holds a stale value the settings box would later re-save
      dlg.classList.add("wc-min"); ov.classList.add("wc-min-out");  // same minimize-out as Finish, but no save/reload
      setTimeout(() => {
        ov.classList.add("hidden"); ov.setAttribute("aria-hidden", "true");
        window.tbRelock(true);
      }, 380);
    }
  });
  nameIn.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); nextBtn.click(); } });
  nameIn.addEventListener("input", () => { nextBtn.disabled = step === 0 && !nameIn.value.trim(); });  // v3.2.0rc4: live Next enable/disable while typing
  function finish() {
    // Copy into the settings inputs, then let the gear's own save+reload persist them.
    document.getElementById("nameInput").value = nameIn.value.trim() || "User";
    styleSel.value && (document.getElementById("styleSelect").value = styleSel.value);
    document.getElementById("colsInput").value = colsIn.value;
    document.getElementById("rowsInput").value = rowsIn.value;
    document.getElementById("rotInput").checked = rotIn.checked;
    // v3.2.0rc4: write the cookie immediately on Finish too (same as the Login branch) -
    // tbCloseAndReload's hidden-box guard used to skip the write on a locked board, so the
    // name never reached chat.txt. The direct write is idempotent with the later save.
    window.tbWriteCookie && window.tbWriteCookie(nameIn.value.trim() || "User", styleSel.value, colsIn.value, rowsIn.value, rotIn.checked ? 1 : 0);
    window.tbCookiePrefill(inputs);  // keep the dialog inputs in sync with the just-written cookie
    dlg.classList.add("wc-min"); ov.classList.add("wc-min-out");
    setTimeout(() => {
      ov.classList.add("hidden"); ov.setAttribute("aria-hidden", "true");
      window.tbMarkSeen();  // the dialog was completed - never show it again
      // The settings IIFE exposes its own save+reload (writeCookie + location.reload),
      // so the persist path is a direct call - no gear-toggle trick that could open the box.
      // v3.2.0rc4: the gear's 3x flash must survive this reload - leave a one-shot flag
      // the reloaded page picks up (see the flash block at the end of this IIFE).
      try { sessionStorage.setItem("tb_gearflash", "1"); } catch (e) {}
      (window.tbCloseAndReload || function () { document.getElementById("settingsIcon").click(); })();
    }, 380);
  }
  // v3.2.0rc4: gear flash after Finish - the flag is set in finish() right before the
  // reload, so the reloaded page flashes the gear 3x to point at where settings went.
  try {
    if (sessionStorage.getItem("tb_gearflash")) {
      sessionStorage.removeItem("tb_gearflash");
      const gear = document.getElementById("settingsIcon");
      if (gear) {
        gear.classList.add("wc-gear-flash");
        gear.addEventListener("animationend", () => gear.classList.remove("wc-gear-flash"), { once: true });
      }
    }
  } catch (e) {}

  window.tbWelcomeStart = function () {
    window.tbMarkSeen();  // shown at all = this browser has been welcomed (all-default Finish writes no main cookie, so without this marker the dialog would return on every reload)
    ov.classList.remove("hidden"); ov.setAttribute("aria-hidden", "false");
    // v3.2.0rc4: prefill every value-box from the server defaults (config.json) - the
    // no-cookie path used to leave cols/rows/rotation empty until the gear prefilled them.
    colsIn.value = window.DEFAULT_COLUMNS;
    rowsIn.value = window.DEFAULT_ROWS;
    rotIn.checked = window.DEFAULT_ROTATION === 1;
    if (styleSel.options.length) styleSel.value = window.DEFAULT_STYLE;  // options may not have landed from /styles yet - the settings IIFE re-preselects once they do
    if (window.matchMedia("(max-width: 700px)").matches) colsIn.value = 1;  // v1.17.0 phone rule, same as the old box prefill
    paint();
    // v3.2.0rc4: re-measure the connector on the next frame - the overlay just left
    // display:none in this same tick, so a browser that still reports stale rects here
    // would draw (or skip) the step-0 line with wrong geometry.
    requestAnimationFrame(() => flash(step));
  };
})();
</script>
<script>window.DEFAULT_STYLE = "__DEFAULT_STYLE__";
window.DEFAULT_ROWS = __DEFAULT_ROWS__;
window.DEFAULT_COLUMNS = __DEFAULT_COLUMNS__;
window.DEFAULT_ROTATION = __DEFAULT_ROTATION__;  // v3.2.0rc3: per-visitor tilt switch - 1 = cards keep their random tilt, 0 = all render straight (cookie 'rot' only written when it differs from this)
window.SLOW_UPLOAD = __SLOW_UPLOAD__;
window.TB_DT = "__TB_DT__";    // v3.2.0rc1 round 2: culture date order (MDY|DMY|YMD) from the OS locale - the card labels' tbDt() reads it
window.TB_DSEP = "__TB_DSEP__";  // v3.2.0rc1 round 2: culture date separator ("." for cs-CZ, "/" or "-" for en-US)
window.TB_RO = __RO_ROLE__;  // v2.1.0: read-only visitor - composer and delete crosses vanish
window.TB_NODL = __NO_DEL__;  // v2.6RC1: supervisor mode - the delete cross is sup-session only (composer stays)
if (window.TB_RO) { document.querySelectorAll(".composer, .del").forEach(function (el) { el.style.display = "none"; }); }
else if (window.TB_NODL) { document.querySelectorAll(".del").forEach(function (el) { el.style.display = "none"; }); }</script>
<script>
// Settings live in a browser cookie - the server never sees them.
(function () {
  const COOKIE = "tiltboard", DEFAULT_NAME = "User", FIRST_SEEN = "tiltboard_seen";
  // v3.2.0rc4: a separate, tiny marker cookie says "this browser has been through the
  // welcome dialog". The main cookie is only written when a value differs from the
  // default, so a Finish with all-default choices would leave no main cookie and the
  // dialog would reappear forever - the marker breaks that loop without changing the
  // main cookie's lean format.
  function seen() { return document.cookie.split(";").some(p => p.trim().startsWith(FIRST_SEEN + "=")); }  // v3.2.0rc4: match the cookie NAME - the old === FIRST_SEEN compared against "tiltboard_seen" but the stored pair is "tiltboard_seen=1", so seen() was never true and the welcome dialog greeted again after the login round-trip
  function markSeen() { document.cookie = FIRST_SEEN + "=1;path=/;max-age=31536000"; }
  const icon = document.getElementById("settingsIcon");
  const box = document.getElementById("settingsBox");
  const nameInput = document.getElementById("nameInput");
  const styleSelect = document.getElementById("styleSelect");

  const colsInput = document.getElementById("colsInput");   // v1.7.0: board grid
  const rowsInput = document.getElementById("rowsInput");
  const rotInput = document.getElementById("rotInput");     // v3.2.0rc3: per-visitor tilt switch

  function readCookie() {
    for (const part of document.cookie.split(";")) {
      const idx = part.indexOf("=");
      if (idx > -1 && part.slice(0, idx).trim() === COOKIE)
        return new URLSearchParams(decodeURIComponent(part.slice(idx + 1)));
    }
    return null;
  }

  // A cookie grid value is only trusted inside its bound - anything else
  // (missing, garbage, out of range) silently falls back to the default.
  function cleanGrid(v, def, max) {
    const n = parseInt(v, 10);
    return Number.isFinite(n) && n >= 1 && n <= max ? n : def;
  }

  // v3.2.0rc4: one rot read-rule for the whole page - cookie value if present, else the
  // config.json default. The old rule only ever stored "0", so with a server default of 1
  // an uncheck wrote rot=0 but a re-check wrote NOTHING (1 === default) - the cookie kept
  // rot=0 and every later save re-derived the same string: the one-way rotation trap.
  function rotRead(s) { return s && s.get("rot") !== null ? parseInt(s.get("rot"), 10) : window.DEFAULT_ROTATION; }
  function writeCookie(name, style, colsRaw, rowsRaw, rot) {
    // v3.2.0rc4: PURE build - no merge of the old cookie. The cookie only ever holds these
    // 5 keys and every caller (gear save, welcome Finish/Login) passes all 5, so a merge
    // could only re-insert a stale value that a return-to-default write (rows=5, rot=1,
    // ...) skips by design - that was the one-way rows trap. Absence from the cookie now
    // simply means "default".
    const params = new URLSearchParams();
    // Inputs hand over strings - normalize before the default comparison,
    // otherwise "35" !== 35 and every reload writes a pointless cookie.
    const cols = parseInt(colsRaw, 10), rows = parseInt(rowsRaw, 10);
    if (name !== DEFAULT_NAME) params.set("name", name);
    if (style && style !== window.DEFAULT_STYLE) params.set("style", style);
    if (Number.isFinite(cols) && cols !== window.DEFAULT_COLUMNS) params.set("cols", cols);  // defaults stay cookie-free - NaN (empty input) falls through, never into the cookie string
    if (Number.isFinite(rows) && rows !== window.DEFAULT_ROWS) params.set("rows", rows);
    if (rot !== window.DEFAULT_ROTATION) params.set("rot", rot);    // v3.2.0rc4: symmetric - both 0 and 1 get written when they differ from the server default
    document.cookie = params.toString()
      ? COOKIE + "=" + encodeURIComponent(params.toString()) + ";path=/"
      : COOKIE + "=;path=/;max-age=0";  // back to defaults -> forget the cookie
  }

  // First visit: pre-fill from cookie or defaults, then reveal the settings box below.
  const saved = readCookie();
  const firstVisit = !saved && !seen();  // v3.2.0rc4: no cookie AND not yet welcomed
  const name = (saved && saved.get("name")) || DEFAULT_NAME;
  const style = (saved && saved.get("style")) || window.DEFAULT_STYLE;
  let cols = cleanGrid(saved && saved.get("cols"), window.DEFAULT_COLUMNS, 100); // v1.17.0: mobile first-visit default may lower this
  const rows = cleanGrid(saved && saved.get("rows"), window.DEFAULT_ROWS, 1000);
  const rot = rotRead(saved);  // v3.2.0rc4: same rule as every prefill path (cookie wins, config.json as fallback)

  if (saved) {  // remember this visitor's theme - no server round-trip needed
    document.getElementById("theme").href = "/style.css?name=" + encodeURIComponent(style);
  }

  // v3.2.0rc3: per-visitor rotation. --tilt is baked INLINE on every card (server-rendered
  // HTML + JS appends), and an inline custom property cannot be beaten by a class rule -
  // so the only override that also straightens already-rendered cards is a stylesheet rule
  // with !important. One rule, zero changes to either render path.
  if (rot === 0) {  // v3.2.0rc4: straighten whenever the effective rot is 0 - the old
                    // rot !== DEFAULT_ROTATION test missed exactly the re-check-then-uncheck trap it caused
    const rs = document.createElement("style");
    rs.textContent = ".tilt { --tilt: 0deg !important; }";
    document.head.appendChild(rs);
  }

  function closeAndReload() {  // persist the current box values, then apply them
    if (box.classList.contains("hidden")) { location.reload(); return; }  // v3.2.0rc4: a closed box's inputs are stale - never save from them (merge alone would have kept old values, but a deliberate reset would be impossible)
    writeCookie(nameInput.value.trim() || DEFAULT_NAME, styleSelect.value,
                colsInput.value, rowsInput.value, rotInput.checked ? 1 : 0);
    location.reload();
  }
  window.tbCloseAndReload = closeAndReload;  // v3.2.0rc4: the welcome dialog saves through this - a direct call, not a gear toggle
  window.tbWriteCookie = writeCookie;  // v3.2.0rc4: the welcome Login step saves without a reload (the login round-trip reloads anyway)
  window.tbCookiePrefill = function (tgt) {  // v3.2.0rc4: copy the cookie (fresh read) into a set of input elements under the keys name/style/cols/rows/rot - the welcome dialog calls this right after writing, so its own inputs never hold a value the settings box would later re-save over the cookie
    const s = readCookie();
    tgt.name.value = (s && s.get("name")) || DEFAULT_NAME;
    if (s && s.get("style")) tgt.style.value = s.get("style");
    tgt.cols.value = cleanGrid(s && s.get("cols"), window.DEFAULT_COLUMNS, 100);
    tgt.rows.value = cleanGrid(s && s.get("rows"), window.DEFAULT_ROWS, 1000);
    tgt.rot.checked = rotRead(s) === 1;
  };
  window.tbMarkSeen = markSeen;

  icon.addEventListener("click", () => {
    if (box.classList.contains("hidden")) {  // opening: prefill from cookie (fresh read) with config.json as fallback
      const s = readCookie();                // v3.2.0rc4: re-read at click time - the load-time snapshot can be stale (cookie written after page load)
      nameInput.value = (s && s.get("name")) || DEFAULT_NAME;
      styleSelect.value = (s && s.get("style")) || window.DEFAULT_STYLE;  // an empty select would show its first option
      colsInput.value = cleanGrid(s && s.get("cols"), window.DEFAULT_COLUMNS, 100);
      rowsInput.value = cleanGrid(s && s.get("rows"), window.DEFAULT_ROWS, 1000);
      rotInput.checked = rotRead(s) === 1;  // v3.2.0rc4: fresh read - cookie value wins, config.json only as fallback
      if (document.getElementById("welcomeOverlay") && !seen()) markSeen();  // v3.2.0rc4: opening the box by hand also counts as welcomed - the dialog must not stack on top of it
      box.classList.remove("hidden");
      box.setAttribute("aria-hidden", "false");
      showSettingsHint();                  // v3.2.0rc4: the old hint line became a toast - show it briefly on open
    } else closeAndReload();               // closing = save + reload with new style
  });

  // v3.2.0rc4: toast helper - shown on gear-open, fades itself after 3s; re-arming is safe (timer reset).
  let settingsHintTimer = 0;
  function showSettingsHint() {
    const h = document.getElementById("settingsHint");
    if (!h) return;
    h.classList.remove("hidden", "fade");
    clearTimeout(settingsHintTimer);
    settingsHintTimer = setTimeout(() => {
      h.classList.add("fade");
      setTimeout(() => h.classList.add("hidden"), 420);
    }, 3000);
  }

  nameInput.addEventListener("keydown", (e) => { if (e.key === "Enter") closeAndReload(); });
  colsInput.addEventListener("keydown", (e) => { if (e.key === "Enter") closeAndReload(); });
  rowsInput.addEventListener("keydown", (e) => { if (e.key === "Enter") closeAndReload(); });
  styleSelect.addEventListener("change", closeAndReload);
  rotInput.addEventListener("change", closeAndReload);  // v3.2.0rc3: a checkbox is safe to save on change (no spinner mid-edit like cols/rows)
  // cols/rows deliberately have NO change listener: typing or using the number
  // spinner must not fire a save+reload mid-edit - Enter or the gear closes them.

  fetch("/styles").then((r) => r.json()).then((list) => {  // fill the dropdown
    for (const s of list) {
      const opt = document.createElement("option");
      opt.value = opt.textContent = s;
      styleSelect.appendChild(opt);
    }
    // v3.2.0rc4: the welcome dialog keeps its own <select> - mirror the same list into it
    const wcSel = document.getElementById("wcStyleSelect");
    if (wcSel) for (const s of list) {
      const opt = document.createElement("option");
      opt.value = opt.textContent = s;
      wcSel.appendChild(opt);
    }
    // Preselect the visitor's theme (cookie or server default): a freshly
    // populated <select> shows its FIRST option until .value is set, so without
    // this line the dropdown always opened on 'classic'.
    if (![...styleSelect.options].some(o => o.value === style)) styleSelect.value = window.DEFAULT_STYLE;
    else styleSelect.value = style;
    if (wcSel) wcSel.value = style;  // same preselect for the welcome dialog's own dropdown (also covers the case the dialog opened before /styles landed)
  });

  // Requirement: a non-default name prefixes every new post as "Mark: Hello!".
  // Picture-only posts get the bare prefix too ("leo:"), so an attachment
  // without text is never anonymous. The prefixed value is what gets posted,
  // so this listener must never fire twice on one attempt (the file path
  // below clears the input right away).
  document.querySelector("form").addEventListener("submit", () => {
    const msg = document.getElementById("message");
    const t = msg.value.trim();
    // v1.18.0: prefixing moved into the submit loop below - one attempt posts N files, so it must happen once per file, not once per submit event
  });

  if (firstVisit) {  // first visit: show the settings box so choices can be made
    // v1.17.0: a phone gets one column by default - full-width cards stacked
    // vertically, because several columns per line would be too small to read on a
    // narrow screen. Existing visitors are untouched (saved != null), and this
    // prefills the open box only; nothing is written until the user closes it or presses Enter.
    if (window.matchMedia("(max-width: 700px)").matches) cols = 1;
    nameInput.value = name;       // prefill like the icon-open path does - the box is
    colsInput.value = cols;       // shown without a click, so its inputs would stay empty
    rowsInput.value = rows;       // (the style dropdown prefills itself once /styles lands)
    rotInput.checked = rot === 1; // v3.2.0rc3: same prefill as the icon-open path
    // v3.2.0rc4: the welcome dialog supersedes the auto-opened settings box - it owns
    // the same choices and ends by saving through closeAndReload(), so the box only
    // stays a fallback for the rare case the dialog markup is missing.
    if (document.getElementById("welcomeOverlay")) {
      window.tbWelcomeStart && window.tbWelcomeStart();
    } else {
      box.classList.remove("hidden");
      box.setAttribute("aria-hidden", "false");
    }
  }

  // Attachments (v1.18.0): any number of files wait as chips in the composer
  // row, each remembered with the source it came from - a batch may mix
  // dropped pictures, pasted ones and paperclip picks freely.
  const form = document.querySelector(".composer");
  const message = document.getElementById("message");
  const chipsRow = document.getElementById("pendingChips");
  const pick = document.getElementById("filePick");
  let pendingFiles = [];                  // v1.18.0: { file, source } - posting order is array order
  const DROP_MAX = 256 * 1024 * 1024;     // drops/pastes stay on the direct path up to this, then suggest the clip icon
  const CHUNK_SIZE = 8 * 1024 * 1024;     // slice size for chunked uploads (paperclip always chunks)
  const SLOW_CHUNK = window.SLOW_UPLOAD ? 256 * 1024 : CHUNK_SIZE; // v1.22.0: small slices when config.json says slow_upload
  const CLIP_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>';

  // v1.16.x: progress overlay over the text box - fill grows with uploaded bytes,
  // label on the left edge shows "filename - x / y MB" (same rounding as alerts)
  const upProg = document.getElementById("uploadProg");
  const upFill = document.getElementById("uploadFill");
  const upLabel = document.getElementById("uploadLabel");
  function syncOverlay() {   // the .msg-wrap wrapper stretches to match the taller Post button,
    if (upProg.classList.contains("hidden")) return;       // so pin the overlay to the textarea's real box
      upProg.style.height = message.offsetHeight + "px";     // instead of covering the whole wrapper
  }                                                           // (the fill would otherwise spill past its border)
  function showUpload(name, done, total) {
    syncOverlay();
    upLabel.textContent = name + " - " + (done / 1048576).toFixed(1) + " MB of " + (total / 1048576).toFixed(1) + " MB";
    upFill.style.width = Math.min(100, done * 100 / total) + "%";
    upProg.classList.remove("hidden");
  }
  function hideUpload() { upProg.classList.add("hidden"); }

  function renderChips() {   // v1.19.x: first attachment sits in the box's top-right corner, later ones to its left
    chipsRow.replaceChildren(...pendingFiles.map((p, idx) => {
      const span = document.createElement("span");
      span.className = "chip";                  // v1.10.2 look kept: clip inherits the theme color via currentColor
      span.title = p.file.name;                 // name appears on hover only
      span.innerHTML = CLIP_SVG;
      const x = document.createElement("button");  // tiny ✕ fades in beside its own chip (CSS sibling rule)
      x.className = "chip-x"; x.type = "button";
      x.title = "Remove this attachment"; x.textContent = "\u2715";
      x.addEventListener("click", (e) => {
        e.preventDefault();
        pendingFiles.splice(idx, 1);            // v1.18.0: each chip removes exactly its own file
        pick.value = "";
        renderChips(); message.focus();
      });
      span.appendChild(x);
      return span;
    }));
    fitChips();
  }

  const fitChips = () => {  // v1.19.x: wrapped chip rows live INSIDE the box - grow it until every chip + one text line show
    message.style.height = "auto";                  // (offsetHeight is zero while empty, so the guard falls back to the typed-text height)
    message.style.height = Math.max(message.scrollHeight,
                                    chipsRow.children.length ? chipsRow.offsetHeight + 24 : 0) + "px";
  };

  function addPending(list, source) {   // a batch of files from one gesture (drop / paste / clip)
    for (const f of list) {
      if (!f || !f.name) continue;      // empty clipboard slots have no name - skip them quietly
      pendingFiles.push({ file: f, source });
    }
    renderChips();
  }

  document.getElementById("attachBtn").addEventListener("click", () => pick.click());
  pick.addEventListener("change", () => { addPending([...pick.files], "clip"); pick.value = ""; });
  message.addEventListener("paste", (e) => {  // pasted pictures/files -> attachments (all of them, v1.18.0)
    const files = [...(e.clipboardData && e.clipboardData.items || [])]
      .filter((it) => it.kind === "file").map((it) => it.getAsFile()).filter(Boolean);
    if (files.length) { addPending(files, "paste"); e.preventDefault(); }
  });

  // Pasted text arrives exactly as copied: multi-line content keeps its real line
  // breaks (the /post safety net folds them to \\n escapes for chat.txt) and literal
  // <b>/<i>/<u> tag pairs become stacked per-word prefixes, visible before posting.
  const fitBox = () => {  // v1.5.10: one line by default, grows with every new line
    message.style.height = "auto";
    message.style.height = message.scrollHeight + "px";
  };
  const insertAtCursor = (text) => {
    if (!document.execCommand || !document.execCommand("insertText", false, text)) {
      message.setRangeText(text, message.selectionStart, message.selectionEnd, "end");
      fitBox();
      message.focus();
    } else { message.focus(); fitBox(); }  // execCommand keeps native undo
  };
  const escapeWord = (word) => {  // a backslash in pasted text cannot start an escape
    return word.includes("\\") ? "\\\\" + word : word;  // doubled -> renders as one literal backslash
  };
  const normalizeTags = (s) => {  // <b>/<i>/<u> pairs -> stacked per-word prefixes, written order; v1.19.x: <s>/<strike>/<del> -> ~~span~~
    let out = "", stack = [], m;
    while ((m = s.match(/^(.*?)(?:<\/(b|i|u|s|strike|del)>|<(b|i|u|s|strike|del)>)/is))) {
      const plainPart = processPlain(m[1]);  // segment before the tag
      const name = (m[2] || m[3]).toLowerCase();   // strike/del normalise to s
      if (m[2]) {                              // closing: prefixes shrink with it
        const removed = stack.pop();
        out += plainPart + ((/^(s|strike|del)$/.test(removed || "")) ? "~~" : "");  // v1.19.x: close the strikethrough span only if we opened one
      } else {                                 // opening, duplicates ignored like format_text()
        if (!stack.includes(name)) {
          stack.push(name);
          out += plainPart + ((/^(s|strike|del)$/.test(name)) ? "~~" : "");  // v1.19.x: open the strikethrough span
        } else out += plainPart;
      }
      s = s.slice(m[0].length);
    }
    return out + processPlain(s);
    function processPlain(text) {  // every word gets the current prefix stack
      let res = "";
      const wordRe = /^(\s+|[^\s<]+)(.*)$/s;
      while (text.length) {
        const w = text.match(wordRe);
        if (!w) { res += escapeWord(text); break; }  // stray '<' is not a tag - stays literal
        // v1.5.8 fix: only prefix words inside an open <b>/<i>/<u> tag; plain pasted text passes through untouched
        // v1.19.x: while a strikethrough span is open, words stay bare (they live inside ~~...~~, which renders literal)
        res += /^\s/.test(w[1]) || !stack.length ? w[1]
             : stack.some((t) => /^(s|strike|del)$/.test(t)) ? w[1]   // v1.19.x: inside an open ~~ span words stay bare (renders literal)
             : "\\" + stack.join("") + escapeWord(w[1]);
        text = w[2];
      }
      return res;
    }
  };
  message.addEventListener("paste", (e) => {
    const plain = e.clipboardData.getData("text/plain");
    if (!plain || [...(e.clipboardData.items || [])].some((it) => it.kind === "file")) return;  // files handled above
    e.preventDefault();  // text paste -> normalize tags only, newlines stay real
    insertAtCursor(normalizeTags(plain));
  });
  message.addEventListener("keydown", (e) => {  // textarea: Enter posts, Shift+Enter inserts a line break
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      form.requestSubmit();
    }
  });
  message.addEventListener("input", fitBox);  // v1.5.10: typing/pasting/Shift+Enter grows the box

  // Drag & drop: dropping a file onto the box attaches it exactly like pasting.
  form.addEventListener("dragover", (e) => {
    if (!(e.dataTransfer && [...e.dataTransfer.types].includes("Files"))) return;
    e.preventDefault();                       // allow the drop
    form.classList.add("drop-target");       // themed "release me" hint
  });
  form.addEventListener("dragleave", (e) => {  // ignore moves between child elements
    if (!form.contains(e.relatedTarget)) form.classList.remove("drop-target");
  });
  form.addEventListener("drop", (e) => {
    e.preventDefault();
    form.classList.remove("drop-target");
    addPending([...(e.dataTransfer ? e.dataTransfer.files : [])], "drop");   // v1.18.0: every dropped file becomes its own chip
  });

  form.addEventListener("submit", (e) => {
    const msg = document.getElementById("message");
    if (!msg.value.trim() && !pendingFiles.length) { e.preventDefault(); return; }
    e.preventDefault();                     // v1.16.2: drops/pastes stay direct up to DROP_MAX, the paperclip always chunks
    const files = pendingFiles.slice();     // v1.18.0: posting order - file 0 carries the text, each later one gets its own tilt
    const text = msg.value.trim();
    if (!files.length) {                    // v1.16.x: a plain text post never touches the upload paths
      const fd = new FormData(form);
      // Regression fix (v1.20.0): since v1.18.0 the name prefix lives in lineFor(), but that only runs on the file path -
      // this early return bypassed it, so a cookie name never reached chat.txt for plain-text posts again.
      // Same rule as lineFor(0); called directly here because lineFor() is TDZ-unreachable from inside its own callback scope.
      fd.set("message", name === DEFAULT_NAME ? text : name + ": " + text);
      // v1.25.0: go to page 1 after posting - the new tilt is always on top, and reloading
      // a stale URL (e.g. /?page=2 left over from earlier browsing) would hide it.
      fetch("/post", { method: "POST", body: fd }).then((r) => location.href = "/").catch(fail);
      return;
    }
    // v1.18.0 pre-flight: one oversized drop/paste aborts the whole batch BEFORE anything is posted -
    // nothing half-done, every chip stays untouched while the user re-attaches via the paperclip.
    const tooBig = files.filter((p) => p.source !== "clip" && p.file.size > DROP_MAX);
    if (tooBig.length) {
      alert(tooBig.map((p) => p.file.name).join("\n") +
            " - over 256 MB, too big for a direct drop.\nPlease attach it with the paperclip icon instead (it uploads in pieces).\nNothing was posted.");
      return;
    }
    function fail(detail, idx) { hideUpload(); pendingFiles.splice(0, idx); renderChips(); pick.value = ""; msg.value = text; alert("Upload failed - your post was restored." + (detail ? "\n(" + detail + ")" : "") + (idx > 1 ? "\nThe first " + (idx - 1) + " file(s) were already posted." : "")); }
    const label = () => files.length > 1 ? " (file " + postIdx + " of " + files.length + ")" : "";
    let postIdx = 0;
    // v1.18.0: the name prefix is applied here, per file - once at attempt start, so a second submit event on
    // this same batch can never re-prefix (the old listener now only guards plain-text posts).
    const lineFor = (i) => {  // chat.txt keeps the "user: text" shape; extra files get the bare prefix when one exists
      if (name === DEFAULT_NAME) return i === 0 ? text : "";
      return i === 0 ? name + ": " + text : name + ":";
    };
    // The batch is posted sequentially, one file at a time - each post reuses the
    // battle-tested single-file paths verbatim (direct multipart or chunked), so
    // nothing upload-side had to be re-invented. Input + chips are cleared right away.
    pendingFiles = []; renderChips(); pick.value = "";
    msg.value = "";
    const postJson = (path, payload) => fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }).then((r) => r.json());
    // v1.16.1: one flaky request no longer kills the whole transfer - every step
    // is retried (3 tries, 2 s / 4 s apart); chunk data never changes on retry.
    const withRetry = async (lbl, task) => {
      for (let attempt = 1; ; attempt++) {
        try { return await task(); }
        catch (err) { if (attempt > 3) throw new Error(lbl + " failed after 4 tries: " + err.message); await new Promise((w) => setTimeout(w, 2000 * attempt)); }
      }
    };
    // v1.22.0: slow_upload mode - a chunk that fails is simply retried at the SAME offset every ~30 s
    // (the server seeks to X-Chunk-Offset and overwrites, so repeating it can never duplicate bytes),
    // until it lands or the visitor closes the tab; no give-up count. Normal mode keeps withRetry.
    const slowStep = async (lbl, task) => {
      for (; ; ) { try { return await task(); } catch { await new Promise((w) => setTimeout(w, 30000)); } }
    };
    const step = window.SLOW_UPLOAD ? slowStep : withRetry;  // v1.22.0: only the chunk loop swaps to this
    const sendFile = (i, file, source, line) => {
      if (source === "clip") {              // v1.16.2: paperclip always chunks - retry-safe for any size
        let stored = null;                  // kept in outer scope so the catch below can abort it by name
        return withRetry("upload/init", () => postJson("/upload/init", { name: file.name || "pasted" }))
          .then(async (res) => {
            if (!res.ok || !res.stored) throw new Error(res.error || "could not reserve a file name");
            stored = res.stored;
            showUpload(file.name + label(), 0, file.size);   // v1.16.x: overlay appears as soon as the transfer starts
            for (let off = 0; off < file.size; off += SLOW_CHUNK) {   // ~8 MB slices normally, ~256 kB in slow_upload mode; server streams to disk in 1 MB reads
              await step("chunk " + Math.round(off / SLOW_CHUNK + 1), () =>    // v1.22.0: slowStep (30 s cadence) when SLOW_UPLOAD, withRetry otherwise
                fetch("/upload/chunk", { method: "POST", headers: { "X-Stored-Name": encodeURIComponent(stored), "X-Chunk-Offset": String(off) }, body: file.slice(off, Math.min(off + SLOW_CHUNK, file.size)) })  // v2.4.x: header must stay ISO-8859-1 - national chars percent-encoded here, unquoted on the server
                  .then((r) => { if (!r.ok) throw new Error("HTTP " + r.status); }));
              showUpload(file.name + label(), off + SLOW_CHUNK, file.size);   // v1.16.x: advance the bar after each successful slice
            }
            return withRetry("commit", () => postJson("/post", { message: line, attach_stored: stored }));  // commit = same line format as a normal attachment post
          })
          .catch((err) => {
            if (stored) fetch("/upload/abort", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ stored: stored }) }).catch(function () {});  // best-effort cleanup of the partial file
            throw err;
          });
      }
      const fd = new FormData();             // v1.16.x direct path - one attachment per post, exactly as before
      fd.set("message", line);
      fd.append("attachment", file, file.name || "pasted");
      return fetch("/post", { method: "POST", body: fd });
    };
    const runBatch = (i) => {
      postIdx = i + 1;                        // v1.18.0: the overlay counter knows which file of the batch is uploading
      // v1.25.0: same as the plain-text post - land on page 1, never re-fetch a stale ?page=N
      if (i >= files.length) { location.href = "/"; return; }
      sendFile(i, files[i].file, files[i].source, lineFor(i))
        .then(() => runBatch(i + 1))          // v1.18.0: each extra file is its own tilt - posted one after another
        .catch((err) => fail(err && err.message, i));
    };
    runBatch(0);
  });
})();
</script>
<script>/* v2.1.x: submit -> /login -> fresh '/' carrying the signed tb_auth cookie */
(function () {
  const form = document.getElementById("loginForm");
  // v2.1.x: guard on TB_AUTH_ENABLED, not TB_AUTH_MODE - the latter is only baked into the
  // pre-login document, so a logged-in user re-locking via the settings Login button had no
  // working submit and could not dismiss the dialog ("can't be closed" bug). With this guard,
  // Enter/backdrop/Esc all work on both paths.
  if (!form || !window.TB_AUTH_ENABLED) return;
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    const msg = document.getElementById("loginMsg");
    const pass = document.getElementById("loginPass").value;
    fetch("/login", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: pass }) }
    ).then(function (r) { return r.text().then(function (t) {
        let j = null; try { j = JSON.parse(t); } catch (_) {}
        if (!j || !j.ok) throw new Error(j && j.error ? j.error : "login failed");
        location.replace("/");
      }); }).catch(function (err) {
      msg.textContent = String(err.message || err);
      document.getElementById("loginPass").focus();
    });
  });
})();
</script>
<script>
// Live update: poll /posts every 3 seconds and refresh only the board,
// so other people's posts appear without a manual page reload.
(function () {
  const board = document.getElementById("board");
  let lastSig = "";

  /* v3.2.0rc1: file info next to the filename label - one helper, two shapes: the small card shows
     just the size ("name (12.4 KB)"), the big-card clone shows "name (12.4 KB | 29.12.2026 19:12)"
     (two stamps with an arrow when creation and modification differ by more than a minute).
     The label is rebuilt as a text node + one span, visible on the board too (round 2), so the info is
     never part of the link text and never touches chat.txt. Date order/separator come from the OS
     culture (window.TB_DT injected by the server) - same rule as the robot tombstone stamp. */
  window.tbSetLabel = tbSetLabel;   // v3.2.0rc1: the zoom clone (separate IIFE) re-labels its copy with big=true via this bridge
  function tbSetLabel(el, a, big) {
    const name = a ? a.name : (el.getAttribute("data-fn") || "");
    el.setAttribute("data-fn", name);
    if (a) {   // v3.2.0rc1: ride size + both times on the link so the clone (and any future re-render) can rebuild the big-card label from attributes alone
      if (a.size != null) el.setAttribute("data-size", a.size); else el.removeAttribute("data-size");
      if (a.mtime != null) el.setAttribute("data-mtime", a.mtime); else el.removeAttribute("data-mtime");
      if (a.ctime != null) el.setAttribute("data-ctime", a.ctime); else el.removeAttribute("data-ctime");
      if (a.created != null) el.setAttribute("data-created", a.created); else el.removeAttribute("data-created");   // v3.2.0rc1 round 7: embedded creation date (EXIF/OOXML/ODF/PDF)
    }
    el.textContent = "\u{1F4C4} " + name;   // the link text itself stays clean - no info, no re-fetch needed
    if (!a || a.size == null) return;
    let info;
    if (big) {
      /* v3.2.0rc1 round 7: the arrow is only meaningful when the file was really modified after its
         creation. a.created is the embedded creation date (EXIF/OOXML/ODF/PDF) when the file carries
         one; otherwise fall back to fs ctime - and when mtime is EARLIER than that (a copied file:
         ctime = copy time, mtime = original's) show only the modification, one stamp. */
      let cre = a.created != null ? a.created : a.ctime;
      if (cre != null && a.mtime != null && a.mtime < cre - 60) cre = a.mtime;   // v3.2.0rc1 round 7b: copied file - original mtime is earlier than the copy-time ctime, so the single stamp must be the modification, not the fallback
      info = " (" + tbSize(a.size) + " | " + tbDt(cre != null ? cre : a.mtime);
      if (cre != null && a.mtime != null && a.mtime - cre > 60)
        info += " \u2192 " + tbDt(a.mtime);   // only when the file was modified later - one stamp is enough otherwise
      info += ")";
    } else {
      info = " (" + tbSize(a.size) + ")";
    }
    const sp = document.createElement("span");
    sp.className = "tb-finfo";   // round 2: visible on the board; the zoom clone re-labels the same span to the big shape
    sp.textContent = info;
    el.appendChild(sp);
  }
  function tbSize(n) {   // round 2: ONE unit convention (same KB/MB/GB + space as the mediainfo line), both shapes
    if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
    return n + " B";
  }
  function tbDt(epoch) {   // round 2: culture-aware stamp - window.TB_DT is "MDY"|"DMY"|"YMD" + TB_DSEP, injected from the OS locale by the server
    const order = window.TB_DT || "YMD", sep = window.TB_DSEP || "-";
    const d = new Date(epoch * 1000), p = (n) => String(n).padStart(2, "0");
    const y = d.getFullYear(), m = p(d.getMonth() + 1), day = p(d.getDate());
    const hm = p(d.getHours()) + ":" + p(d.getMinutes());
    return (order === "MDY" ? m + sep + day + sep + y : order === "DMY" ? day + sep + m + sep + y : y + sep + m + sep + day) + " " + hm;  // round 2: MDY = 12/29/2026, DMY = 29.12.2026, YMD = 2026-12-29
  }
  // DOM-safe by construction (element + text nodes only, no innerHTML). depth limits ~~
  // nesting to one level; any further paired ~~ stays literal. `stop` bounds a span's
  // content walk to its own closing pair - v1.19.1 fix: without it the recursive call ran
  // past the closer and rendered it as an unmatched literal ~~.
  function fmtWalk(text, i, parent, depth, stop) {
    const n = (stop === undefined ? text.length : Math.min(stop, text.length));
    while (i < n) {
      const ch = text[i];
      if (ch === "\\" && "nubi".includes(text[i + 1] || "")) {
        const esc = text[++i];
        if (esc === "n") { parent.appendChild(document.createElement("br")); i++; continue; }
        // v1.5.8: stacked escapes - every chained \b/\u/\i prefix applies to the same word;
        // opens in written order, closes in reverse.
        const fmts = [esc];
        let j = i + 1;
        while (j < text.length && text[j] === "\\"
               && "bui".includes(text[j + 1] || "")) {
          if (!fmts.includes(text[j + 1])) fmts.push(text[j + 1]);
          j += 2;
        }
        let k = j;  // v1.7.1: a token ends where any recognized escape starts or at ~ - lockstep
        while (k < text.length && !/\s/.test(text[k]) && text[k] !== "~"
               && !(text[k] === "\\" && "nubi".includes(text[k + 1] || ""))) k++;
        if (k > j) {
          // v1.5.8 fix: nest the tags around the word - lockstep with format_text()
          let cur = parent;
          for (const t of fmts) { const el = document.createElement(t); cur.appendChild(el); cur = el; }
          cur.appendChild(document.createTextNode(text.slice(j, k)));  // text nodes only: no injection
          i = k;
        } else if (text.startsWith("~~", j)) {
          // v1.19.1: no word after the escapes, but a ~~span~~ follows - stacked prefixes wrap
          // its whole content; recurse into the span (depth-limited).
          const end = text.indexOf("~~", j + 2);
          if (end !== -1 && depth < 2) {
            let cur = parent;
            for (const t of fmts) { const el = document.createElement(t); cur.appendChild(el); cur = el; }
            const sEl = document.createElement("s");
            cur.appendChild(sEl);
            fmtWalk(text, j + 2, sEl, depth + 1, end);   // v1.19.1: bounded by the closing pair
            i = end + 2;
          } else { parent.appendChild(document.createTextNode(text.slice(i - 1, j))); i = j; }
        } else {
          // no word after the escapes (and no ~~span right behind) - keep them literal
          parent.appendChild(document.createTextNode(text.slice(i - 1, j)));
          i = j;
        }
      } else if (ch === "`") {
        const end = text.indexOf("`", i + 1);
        if (end !== -1) {
          const el = document.createElement("code");
          // v1.5.9: \n still breaks lines inside code spans; all else literal.
          let buf = "";
          for (let t = i + 1; t < end;) {
            if (text[t] === "\\" && text[t + 1] === "n") {
              if (buf) { el.appendChild(document.createTextNode(buf)); buf = ""; }
              el.appendChild(document.createElement("br"));
              t += 2;
            } else { buf += text[t]; t++; }
          }
          if (buf) el.appendChild(document.createTextNode(buf));
          parent.appendChild(el);
          i = end + 1;
        } else { parent.appendChild(document.createTextNode(ch)); i++; }
      } else if (text.startsWith("~~", i)) {
        // v1.19.0: ~~text~~ strikethrough - lockstep with format_text();
        // v1.19.1: escapes work inside the span too, nested pairs stay literal.
        const end = text.indexOf("~~", i + 2);
        if (end !== -1 && depth < 2) {
          const el = document.createElement("s");
          parent.appendChild(el);
          fmtWalk(text, i + 2, el, depth + 1, end);   // v1.19.1: bounded by the closing pair
          i = end + 2;
        } else { parent.appendChild(document.createTextNode("~~")); i += 2; }  // unmatched ~~ stays literal
      } else if (ch === "\n") { parent.appendChild(document.createElement("br")); i++; }
      else {
        // v1.21.0: auto-link URLs - lockstep with _fmt_loop(): find a known protocol
        // marker at this position, then copy everything up to the next space or backslash
        // (v1.21.1: so an escape like \n right after it is honoured) or the stop-bounded
        // end of the line - whichever comes first.
        let url = null;
        for (const p of ["http://", "https://", "ftp://"]) {
          if (text.startsWith(p, i)) {
            let endU = text.indexOf(" ", i);                    // v1.21.1: space or backslash
            const bsU = text.indexOf("\\", i);                  // terminates the href so a glued \n escape still works
            if (bsU !== -1 && (endU === -1 || bsU < endU)) endU = bsU;
            url = (endU === -1 || endU > n) ? text.slice(i, n) : text.slice(i, endU);
            break;
          }
        }
        if (url !== null && url.length > 0) {
          const a = document.createElement("a");
          a.className = "lnk";
          a.href = url;                              // DOM property: no escaping needed
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = url;
          parent.appendChild(a);
          i += url.length;
        } else { parent.appendChild(document.createTextNode(ch)); i++; }  // text nodes only: no injection
      }
    }
  }

  function render(posts) {  // newest first, as returned by /posts
    if (!posts.length) {
      const p = document.createElement("p");
      p.className = "empty";
      p.textContent = "Nothing posted yet - your tilted shapes will appear here.";
      board.replaceChildren(p);
      return;
    }
    const frag = document.createDocumentFragment();
    for (const post of posts) {
      const div = document.createElement("div");
      div.className = "tilt";
      div.style.setProperty("--tilt", post.tilt + "deg");
      div.dataset.c = post.color;
      if ([...post.text].some((ch) => ch.codePointAt(0) > 0xFFFF)) div.classList.add("has-emoji");
      const span = document.createElement("span");
      span.className = "text";
      const nm = /^([^:/\\\n`]{1,24}):(?: |$)/.exec(post.text);  // v1.6.0: name badge
      let i = nm ? nm[0].length : 0;  // same escape set as format_text(), DOM-safe by construction
      if (nm) { const u = document.createElement("span"); u.className = "user";
                u.textContent = nm[1]; span.appendChild(u); }
      fmtWalk(post.text, i, span, 0);  // v1.19.1: shared escape walk - lockstep with format_text()
      if (post.attach) {
        if (post.attach.is_image) {
          const wrap = document.createElement("span");  // v1.5.3: hover-download icon
          wrap.className = "attach-img";
          const img = document.createElement("img");   // inline preview inside the tilt
          img.className = "preview";
          img.src = post.attach.url;
          img.alt = post.attach.name;
          const dl = document.createElement("a");      // bottom-right download icon on hover
          dl.href = post.attach.url;
          dl.download = post.attach.name;              // saves with the original name
          dl.className = "dl";
          dl.title = "Download";
          dl.textContent = "\u2B07";
          wrap.appendChild(img);
          wrap.appendChild(dl);
          div.appendChild(span);                      // v3.0.0RC5: meta line sits between name and picture, fetched from the same route the JS media cards use
          const mli = document.createElement("div");
          mli.className = "tb-media-meta";   // v3.0.0RC5: styling lives in the one shared CSS rule
          div.appendChild(mli);
          fetch(post.attach.url + "?mediainfo=1")
            .then(function (r) { return r.ok ? r.text() : ""; })
            .then(function (t) { t = (t || "").trim(); if (t) mli.textContent = t; })
            .catch(function () {});
          div.appendChild(wrap);
          const dli = document.createElement("a");  // v3.0.0RC5: filename link, same as other formats
          dli.href = post.attach.url;
          dli.download = post.attach.name;
          dli.className = "download";
          tbSetLabel(dli, post.attach, false);   // v3.2.0rc1: name + size suffix
          div.appendChild(dli);
        } else if (post.attach.preview) {              // v2.3.0: in-card preview + download link
          const slot = document.createElement("span");
          slot.className = "preview-slot";
          slot.dataset.type = post.attach.preview;
          slot.dataset.url = post.attach.url;           // same URL the server HTML uses
          div.appendChild(span);
          div.appendChild(slot);
        } else if (post.attach.meta) {                 // v3.0.0RC6: no picture/preview but the facts route still answers - one meta line + download link
          div.appendChild(span);
          const mli2 = document.createElement("div");
          mli2.className = "tb-media-meta";   // v3.0.0RC5: styling lives in the one shared CSS rule
          mli2.dataset.metaUrl = post.attach.url;
          div.appendChild(mli2);
          window.tbFillMeta(mli2);
          const a = document.createElement("a");
          a.href = post.attach.url;
          a.className = "download";
          tbSetLabel(a, post.attach, false);   // v3.2.0rc1: name + size suffix
          div.appendChild(a);
        } else {                                       // data file -> download link only
          const a = document.createElement("a");
          a.href = post.attach.url;
          a.className = "download";
          tbSetLabel(a, post.attach, false);   // v3.2.0rc1: name + size suffix
          div.appendChild(span);
          div.appendChild(a);
        }
        if (post.attach && post.attach.preview) {      // download link kept on every card
          const dl2 = document.createElement("a");
          dl2.href = post.attach.url;                  // downloads with the original name
          dl2.download = post.attach.name;
          dl2.className = "download";
          tbSetLabel(dl2, post.attach, false);   // v3.2.0rc1: name + size suffix
          div.appendChild(dl2);
        }
      } else div.appendChild(span);
      // v1.5.4: same delete cross + identity as the server-rendered cards
      const del = document.createElement("button");
      del.className = "del";
      del.title = "Delete this tilt";
      del.textContent = "\u2715";  // U+2715, same glyph as &#10005; in the server HTML
      div.dataset.text = post.text;
      div.dataset.attach = post.attach ? post.attach.name : "";
      div.dataset.id = post.id || "";  // v2.2.0: identity token for drag & drop swap
      // v1.23.0: rating row - same structure the server HTML emits
      const rate = document.createElement("span");
      rate.className = "rate";
      const counts = Array.isArray(post.rating) ? post.rating : [0, 0, 0, 0];
      [["up", "\u{1F44D}", "Rate up"], ["down", "\u{1F44E}", "Rate down"],
       ["heart", "\u2764\uFE0F", "Love it"], ["smile", "\u{1F600}", "Funny"]]
        .forEach(([name, glyph, title], k) => {
          const b = document.createElement("button");
          b.className = "rate-btn";
          b.dataset.icon = name;
          b.title = title;
          b.textContent = glyph;
          if (counts[k] > 0) {  // zero counts render no badge, same as the server HTML
            const c = document.createElement("b");
            c.textContent = String(counts[k]);
            b.appendChild(c);
          }
          rate.appendChild(b);
        });
      div.appendChild(rate);
      div.appendChild(del);
      frag.appendChild(div);
    }
    board.replaceChildren(frag);
    markRated();  // v1.23.0 fix: re-apply vote marks AFTER the swap - marking the
                  // old DOM before replaceChildren was a no-op (re-rate bug)
    if (window.tbRebootPreviews) window.tbRebootPreviews();  // v2.4.x: fresh slots need rendering
  }

  // v1.7.0: per-visitor board grid - this user's own rows x columns decides
  // how many cards fill a page, so paging is owned here. The URL's ?page= still
  // seeds the starting page; arrows step within the visitor's own pages without
  // any full reload. (readCookie is re-declared locally: separate IIFE scope.)
  const params = new URLSearchParams(location.search);
  function readCookie() {
    for (const part of document.cookie.split(";")) {
      const idx = part.indexOf("=");
      if (idx > -1 && part.slice(0, idx).trim() === "tiltboard")
        return new URLSearchParams(decodeURIComponent(part.slice(idx + 1)));
    }
    return null;
  }
  const savedGrid = readCookie();
  function gridVal(v) { return parseInt(v, 10); }
  let rows = gridVal(savedGrid && savedGrid.get("rows"));
  if (!(rows >= 1 && rows <= 1000)) rows = window.DEFAULT_ROWS;
  let cols = gridVal(savedGrid && savedGrid.get("cols"));
  if (!(cols >= 1 && cols <= 100)) cols = window.DEFAULT_COLUMNS;

  // The board is a CSS grid: --cols drives the column count, and the wrap's
  // max-width grows with it so multi-column layouts get real room (a single
  // column keeps the classic 640px frame exactly).
  const rootStyle = document.documentElement.style;
  function applyGrid() {
    rootStyle.setProperty("--cols", cols);
    document.querySelector(".wrap").style.maxWidth = (cols <= 1 ? 640 : Math.min(cols * 452 - 18 + 32, 1700)) + "px";
  }
  applyGrid();

  let page = Math.max(parseInt(params.get("page"), 10) || 1, 1);  // ?page= seeds it
  const postsUrl = () => "/posts?page=" + page + "&rows=" + rows + "&cols=" + cols;

  function renderPager(totalPages) {
    // Rebuild BOTH server-rendered pagers (top and bottom of the board) with
    // arrows matching THIS visitor's page size - the injected ones only seed
    // the first paint at the config grid.
    const mk = (href, label, disabled, cls) => {
      const el = document.createElement(disabled ? "span" : "a");
      el.className = "arrow" + (disabled ? " disabled" : "") + (cls ? " " + cls : "");
      el.innerHTML = label;  // v1.9.x: Unicode media glyphs; jump-5 arrows are a tight
                             // pair of full-height, half-width triangles (see .arrow .half)
      if (!disabled) el.href = href;
      return el;
    };
    for (const p of document.querySelectorAll(".pager")) {
      const info = document.createElement("span");
      info.className = "pager-info";  // same class the server renders - themes style this
      info.textContent = "Page " + page + " of " + totalPages;
      // v1.9.x: full navigation set as two tight triplets - ⏮ ◀◀ ◀ left of the
      // info span and ▶ ▶▶ ⏭ mirrored on its right (same rules as render_pager,
      // this visitor's pages).
      const leftGroup = document.createElement("span");
      leftGroup.className = "pager-group";
      leftGroup.append(
        mk(page > 1 ? "/?page=1" : null, '<span class="g">\u23EE</span>', page <= 1, "pg-end"),
        mk(page > 5 ? "/?page=" + (page - 5) : null, '<span class="half"><span>\u25C0</span></span><span class="half"><span>\u25C0</span></span>', !(page > 5)),
        mk(page > 1 ? "/?page=" + (page - 1) : null, '<span class="gs">\u25C0</span>', page <= 1));
      const rightGroup = document.createElement("span");
      rightGroup.className = "pager-group";
      rightGroup.append(
        mk(page < totalPages ? "/?page=" + (page + 1) : null, '<span class="gs">\u25B6</span>', page >= totalPages),
        mk(page + 5 <= totalPages ? "/?page=" + (page + 5) : null, '<span class="half"><span>\u25B6</span></span><span class="half"><span>\u25B6</span></span>', !(page + 5 <= totalPages)),
        mk(page < totalPages ? "/?page=" + totalPages : null, '<span class="g">\u23ED</span>', page >= totalPages, "pg-end"));
      p.replaceChildren(leftGroup, info, rightGroup)
    }
  }

  async function poll() {
    if (window.TB_AUTH_MODE) return;  // v2.1.x: locked visitor - /posts would only ever 401
    if (window.tiltSearchActive && window.tiltSearchActive()) return;  // v1.14.0: filter owns the board
    try {
      const res = await fetch(postsUrl(), { cache: "no-store" });
      // v2.1.5: our cookie is gone (password changed, cookies cleared elsewhere) - any further poll would
      // 401 every tick; park in auth mode so the guard above stops poll() until this tab reloads or logs in
      if (res.status === 401) { window.TB_AUTH_MODE = true; return; }
      if (!res.ok) return;
      const data = await res.json();  // v1.7.0: {total, posts} - total drives the pager
      const posts = data.posts || [];
      renderPager(Math.max(1, Math.ceil(data.total / (rows * cols))));
      const sig = JSON.stringify(posts);  // re-render only when something changed
      if (sig !== lastSig) { lastSig = sig; render(posts); }
    } catch (_) { /* server briefly unreachable - try again next tick */ }
  }

  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest(".pager .arrow");
    if (!a || !a.href) return;             // disabled arrow -> nothing happens
    e.preventDefault();                    // step pages without a full reload
    page = Math.max(1, parseInt(a.href.split("page=")[1], 10));
    lastSig = "";                          // new page: force the re-render below
    poll();
  });

  document.addEventListener("visibilitychange", () => {
    // v3.0.0RC2: caught up on focus AND self-heal the auth park - a one-off 401 (cookie cleared
    // elsewhere, password changed mid-session) used to freeze the board until a manual reload;
    // one probe on refocus either re-arms the poller (200) or re-parks it (401) at no real cost
    if (!document.hidden) {
      lastSig = "";
      if (window.TB_AUTH_MODE) {
        window.TB_AUTH_MODE = false;
        fetch(postsUrl(), { cache: "no-store" }).then(res => {
          if (res.status === 401) window.TB_AUTH_MODE = true;  // still locked - re-park quietly
        }).catch(() => {});
      }
      poll();
    }
  });
  poll();
  setInterval(poll, 3000);
  window.tiltRender = render;                       // v1.14.0: shared by the search filter
  window.tiltRefresh = () => { lastSig = ""; poll(); };  // v1.14.0: re-arm after a search closes
})();
</script>

<script>
// v1.14.0: search bar - a live filter over the whole chat.txt, toggled by the
// magnifier left of the settings gear. Three characters or more activate it;
// space-separated tokens are AND-ed with prefix shortcuts (n:/u: poster name,
// f: attachment file name, c: message body only). Results reuse render(), so a
// match looks exactly like a normal tilt - and both pagers hide while active.
(function () {
  const icon = document.getElementById("searchIcon");
  const input = document.getElementById("searchInput");
  let searching = false, seq = 0;

  window.tiltSearchActive = () => searching;  // the poller skips rendering while this is on

  const wrap = document.querySelector(".wrap");
  function place() {  // left = composer text box, right = Post button's edge;
                      // push the whole page down so it keeps an 8px gap under the bar
    const c = document.querySelector("form.composer");
    if (!c) return;
    const r = c.getBoundingClientRect();
    let width = Math.max(200, r.width);
    // v1.20.0: the magnifier is fixed to the browser's right border - in multi-column layouts the composer's rect
    // can run past it and the bar overlaps the icon; trim the width instead (both rects are viewport-relative).
    const ir = icon.getBoundingClientRect();
    if (r.left + width > ir.left - 8) width = Math.max(160, ir.left - 8 - r.left);   // keep an 8px gap before the icon
    input.style.left = r.left + "px";
    input.style.width = width + "px";
    if (wrap && !input.classList.contains("hidden")) {
      wrap.style.paddingTop = (8 + input.offsetHeight + 8) + "px";   // themes give an 8px top gap already
    }
  }
  window.addEventListener("resize", () => { if (!input.classList.contains("hidden")) place(); });

  function showResults(posts, q) {
    for (const p of document.querySelectorAll(".pager")) p.classList.add("hidden");
    if (!posts.length) {  // render()'s own empty note talks about posting, not searching
      const e = document.createElement("p");
      e.className = "empty";
      e.textContent = 'No tilts match \u201C' + q + '\u201D.';
      board.replaceChildren(e);
      return;
    }
    window.tiltRender(posts);  // the poller's own renderer - badges, pictures and delete cross included
  }

  function close() {
    searching = false;
    input.value = "";
    if (wrap) wrap.style.paddingTop = "";   // back to the stylesheet's 8px gap
    input.classList.add("hidden");
    icon.setAttribute("aria-pressed", "false");
    for (const p of document.querySelectorAll(".pager")) p.classList.remove("hidden");
    window.tiltRefresh && window.tiltRefresh();  // back to the visitor's normal page
  }

  function run(q) {
    const my = ++seq;
    fetch("/search?q=" + encodeURIComponent(q), { cache: "no-store" })
      .then((r) => r.ok ? r.json() : null)
      .then((d) => { if (my === seq && d) showResults(d.posts || [], q); });  // stale responses dropped
  }

  input.addEventListener("input", () => {
    const q = input.value.trim();
    if (q.length < 3 || !/[\w:]/.test(q)) {   // below the minimum, or nothing searchable in it
      searching = false;
      for (const p of document.querySelectorAll(".pager")) p.classList.remove("hidden");
      window.tiltRefresh && window.tiltRefresh();
      return;
    }
    if (!searching) {
      searching = true;  // the poller now skips rendering - filter results stay put
      for (const p of document.querySelectorAll(".pager")) p.classList.add("hidden");
    }
    run(q);
  });

  icon.addEventListener("click", () => {
    if (!input.classList.contains("hidden")) { close(); return; }  // second click: clear + hide
    input.classList.remove("hidden"); place(); input.focus();
    icon.setAttribute("aria-pressed", "true");
  });
})();
</script>
<script>
// v1.5.4: delete a tilt - hover cross -> Delete/Cancel dialog -> POST /delete.
// The server removes the matching line from chat.txt and physically deletes
// the source file/picture if it still exists in the data folder.
(function () {
  const overlay = document.getElementById("confirmOverlay");
  const msg = document.getElementById("delMsg");
  let pending = null;

  function openDialog(card) {
    pending = { text: card.dataset.text, attach: card.dataset.attach || null };
    const what = pending.attach ? (card.querySelector(".attach-img") ? "its picture" : "the attached file") : "";
    msg.textContent = `Delete \u201C${pending.text}\u201D? ${what} will be physically deleted from the server too.`.trim();
    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");
  }

  function closeDialog() {
    pending = null;
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
  }

  document.getElementById("delNo").addEventListener("click", closeDialog);
  overlay.addEventListener("click", (e) => { if (e.target === overlay) closeDialog(); }); // backdrop = cancel
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDialog(); });

  document.getElementById("delYes").addEventListener("click", () => {
    const post = pending;
    closeDialog();
    fetch("/delete", { method: "POST",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({ text: post.text, attach: post.attach }) })
      .then((r) => r.json().catch(() => ({})))
      // v1.25.0: after a successful delete, show the fresh board on page 1 -
      // reloading in place could re-fetch a stale ?page=N from the address bar.
      .then((res) => { if (res && res.ok) location.href = "/"; else alert("Delete failed: " + ((res && res.error) || "unknown error")); })
      .catch(() => alert("Delete failed - could not reach the server."));
  });

  // v1.23.0: one vote per visitor per tilt - localStorage is the simple
  // method; clearing browser cache re-allows rating, exactly as intended.
  function rateFp(card) { return "rated:" + card.dataset.text + "|" + (card.dataset.attach || ""); }
  function markRated() {
    for (const card of document.querySelectorAll(".tilt")) {
      if (!localStorage.getItem(rateFp(card))) continue;
      for (const b of card.querySelectorAll(".rate-btn")) b.classList.add("rated");
    }
  }
  window.markRated = markRated;  // v1.23.0 fix: render() in the poller script re-applies vote
                                 // marks on every re-render - it needs cross-script reach
  function rateTilt(btn) {
    const card = btn.closest(".tilt");
    fetch("/rate", { method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ text: card.dataset.text,
                                           attach: card.dataset.attach || null,
                                           icon: btn.dataset.icon }) })
      .then((r) => r.json().catch(() => ({})))
      .then((res) => {
        if (!res || !res.ok) { alert("Rating failed: " + ((res && res.error) || "unknown error")); return; }
        localStorage.setItem(rateFp(card), "1");  // remember this visitor's vote
        const counts = Array.isArray(res.rating) ? res.rating : [0, 0, 0, 0];
        card.querySelectorAll(".rate-btn").forEach((b, k) => {  // update in place - no reload,
          b.classList.add("rated");                            // scroll position is kept
          let badge = b.querySelector("b");
          if (counts[k] > 0) {
            if (!badge) badge = document.createElement("b"), b.appendChild(badge);
            badge.textContent = String(counts[k]);
          } else if (badge) badge.remove();
        });
      })
      .catch(() => alert("Rating failed - could not reach the server."));
  }
  // One listener for every card on the board, live-polled or server-rendered.
  document.getElementById("board").addEventListener("click", (e) => {
    const del = e.target.closest && e.target.closest(".tilt .del");
    if (del) { openDialog(del.closest(".tilt")); return; }
    const rb = e.target.closest && e.target.closest(".tilt .rate-btn");
    if (rb && !rb.classList.contains("rated")) rateTilt(rb);
  });
})();
</script>
<script>
/* v2.2.0: drag & drop card swapping (full-access visitors only). Mousedown on a tilt's
   background, more than 5px of movement starts the drag; when the card sits inside another
   tilt's inner rectangle (the middle 2/3 zone per spec), both cards pulse as a swap preview;
   releasing there POSTs /swap with both cards' identity tokens and reloads the page.
   Mousedown on the tilt's text is NOT a drag: native text selection keeps working there,
   while background drags preventDefault() so no text gets selected along the way. */
(function () {
  if (window.TB_RO) return;  // read-only visitors never get reordering
  const board = document.getElementById("board");
  if (!board) return;
  // preview animation injected at runtime so no theme .css file is touched:
  // while a drag is held, EVERY hovered card shrinks AND rocks side-to-side (translate,
  // so it composes with each card's own --tilt rotation) - one uniform behavior for all
  const st = document.createElement("style");
  st.textContent = ".tilt.tb-swap-prev { animation: tbSwapPreview .35s ease-in-out infinite alternate; }\n"
    + "@keyframes tbSwapPreview { from { translate: -8px 0; opacity:.92; } to { translate: 8px 0; opacity:1; } }\n"
    + ".tb-drag-active .tilt:hover { transform: rotate(var(--tilt)) scale(.9) !important; z-index:3; transition:transform .15s ease; animation: tbSwapPreview .35s ease-in-out infinite alternate !important; }\n"
    + ".tilt.tb-drag-ghost { position:fixed !important; margin:0 !important; pointer-events:none; z-index:9999; opacity:.6; box-shadow:0 8px 24px rgba(0,0,0,.35) !important; }\n"
    + "@keyframes tbGhostPop { from { scale:.85; } to { scale:1; } }";
  document.head.appendChild(st);
  let heldCard = null, startX = 0, startY = 0, dragging = false;
  // the transparent clone that sticks to the cursor while a drag is active
  let ghost = null;

  function cardFromEvent(e) {
    const el = e.target;
    // ignore interactive content: buttons (delete / rate), links, pictures,
    // composer and any open overlay - only a tilt's own background starts a drag
    if (!el || !el.closest) return null;
    if (el.closest("button, a, img, .composer, #confirmOverlay, #loginOverlay")) return null;
    if (el.closest(".tilt .text")) return null;  // text area: native selection only, never a drag
    if (!document.getElementById("settingsBox").classList.contains("hidden")) return null;
    return el.closest(".tilt") || null;
  }

  function innerZoneHit(x, y) {
    for (const other of board.querySelectorAll(".tilt")) {
      if (other === heldCard) continue;
      const r = other.getBoundingClientRect();
      const dx = x - r.left, dy = y - r.top, w = r.width, h = r.height;
      // user spec: the middle 2/3 zone of a card
      if (dx >= w / 6 && dx < 5 * w / 6 && dy >= h / 6 && dy < 5 * h / 6) return other;
    }
    return null;
  }

  function setPreview(hit) {
    if (target === hit) return;
    board.querySelectorAll(".tb-swap-prev").forEach(el => el.classList.remove("tb-swap-prev"));
    target = hit;
    if (hit && dragging) { heldCard.classList.add("tb-swap-prev"); target.classList.add("tb-swap-prev"); }
  }

  function disarm() {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
  }

  function killGhost() { if (ghost) { ghost.remove(); ghost = null; } }

  function moveGhost(x, y) {
    // centered on the cursor: card stays under the mouse no matter where it was pressed
    const r = ghost.getBoundingClientRect();
    ghost.style.left = Math.round(x - r.width / 2) + "px";
    ghost.style.top = Math.round(y - r.height / 2) + "px";
  }

  function makeGhost(card, x, y) {
    if (ghost) return;  // one clone per drag
    const r = card.getBoundingClientRect();
    ghost = card.cloneNode(true);        // deep copy: text, rating row, buttons all travel along
    ghost.classList.add("tb-drag-ghost");
    ghost.style.width = r.width + "px";  // grid columns size .tilt, so fix the width explicitly
    document.body.appendChild(ghost);
    moveGhost(x, y);
  }

  function releaseVisuals() {
    killGhost();                        // a released drag drops its ghost
    heldCard.style.opacity = "";
    document.body.classList.remove("tb-drag-active");  // hover zoom + wiggle stop after release
  }

  function onMove(e) {
    if (!heldCard) return;
    if (!dragging) {  // the >5px threshold: a click or micro-slide never drags
      const dist = Math.abs(e.clientX - startX) + Math.abs(e.clientY - startY);
      if (dist < 5) return;
      dragging = true;
      document.body.classList.add("tb-drag-active");  // every hovered card now shrinks instead of zooming
      heldCard.style.opacity = "0.5";  // original stays behind as a dimmed empty slot
      makeGhost(heldCard, e.clientX, e.clientY);
    }
    e.preventDefault();  // an active drag never starts native text selection along its path
    if (dragging && ghost) moveGhost(e.clientX, e.clientY);  // the clone sticks to the cursor
  }

  function onUp(e) {
    if (!heldCard) return;
    const card = heldCard, wasDragging = dragging, hit = innerZoneHit(e.clientX, e.clientY);
    disarm(); releaseVisuals();
    heldCard = null; dragging = false;
    if (!wasDragging || !hit) return;  // plain click or released outside any zone
    fetch("/swap", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ idA: card.dataset.id || "",
                             textA: card.dataset.text || "",
                             attachA: card.dataset.attach || "",
                             idB: hit.dataset.id || "", textB: hit.dataset.text || "",
                             attachB: hit.dataset.attach || "" })
    }).then(r => r.json()).then(j => {
      if (j.ok) location.reload();
      else alert("Swap failed - your board was not changed.");
    }).catch(() => alert("Swap failed - could not reach the server."));
  }

  board.addEventListener("mousedown", e => {
    if (e.button !== 0 || dragging) return;
    const card = cardFromEvent(e);
    if (!card) return;
    e.preventDefault();  // background press: no accidental text selection may start from it
    heldCard = card; startX = e.clientX; startY = e.clientY; dragging = false;
    document.addEventListener("mousemove", onMove);   // armed until the threshold
    document.addEventListener("mouseup", onUp, { once: true });
  });
})();
</script>
<script>
/* v2.6rc2: double-click any card -> quick FLIP zoom into the borderless big card (no rotation,
   theme untouched); double-click the big card to fly back to its original spot and close.
   The clone rides inside a plain fixed wrapper sized by ALL four insets at once - left+right
   together make the both-axes fill structurally guaranteed, no flex/relative rules of .tilt can
   fight it (first rc2 pass cloned the .tilt itself and only ever stretched to the viewport's left).
   In-card content is unclipped in CSS; text + archive previews additionally re-fetch their UNCAPPED
   full listing here. Interactive content (buttons, links, media) keeps owning dblclicks on both paths. */
(function () {
  let srcEl = null, zoomed = null, busy = false;       // one zoom at a time; mid-flight is inert
  let selOn = false;                                   // v2.6rc3: text-selection switch state of the open big card - ON flips user-select inside preview content and hands dblclicks to native word-selection, OFF restores display-only lock + close gesture
  const TEXT_CAP = 16 * 1024 * 1024;                   // v2.6rc2: zoom-view text slice ceiling (MiB-scale)
                                                       // - huge logs stay bounded in tab memory,
                                                       // an honest truncation tail + download hint replace the cut

  function open(src) {
    if (busy || zoomed) return;
    busy = true;
    srcEl = src;
    const wrap = document.createElement("div");        // plain box: pure CSS inset sizing, zero theme interference
    const clone = src.cloneNode(true);                 // the .tilt stays a normal child -> keeps every theme rule
    clone.classList.remove("has-emoji", "tb-swap-prev");   // one-shot wiggle / drag preview stay on the board
    /* v2.6rc2 doc-width rule: documents (pdf/office/docx), archive listings and text whose lines all
       stay <= 80 chars zoom at nav-bar width (~640 px, centred); wide html, images and long-line text
       keep the full-viewport width */
    let narrow = true;                                 // a plain-text card without any preview slot reads like a document
    const zslot = clone.querySelector(".preview-slot");
    if (zslot) {
      const t = zslot.dataset.type || "";
      const isDeck = /\.pptx(\?|$)/i.test(zslot.getAttribute("data-url") || "");   // v2.7RC1: .pptx decks are fixed-aspect canvas content like images - they stretch wide or their miniature geometry collapses to unreadable micro-text; odt/ods/odp office_text stays a narrow document
      narrow = (t === "pdf" || t === "office" || (t === "office_text" && !isDeck) || t === "archive" || t === "markdown" || t === "rtf" || t === "csv")   // v2.7RC1 tier A: formatted office previews are documents - they reflow to the nav-bar width like their docx siblings, never wide; v3.2.0rc2: csv grids are tables, same document contract
        || (t === "text" && ((zslot.querySelector("pre")?.textContent || "").split("\n").every((l) => l.length <= 80)))
        || (t === "code" && ((zslot.querySelector("pre")?.textContent || "").split("\n").every((l) => l.length <= 80)));   // v2.7RC6: source with short lines reads like a document - narrow variant, same rule as text
    } else if (clone.querySelector("img.preview, .attach-img")) narrow = false;   // v2.6rc2: image attachments carry no preview-slot - their picture IS the content, so gif/bmp etc. always zoom wide
    wrap.className = "tb-zoom-wrap" + (narrow ? " tb-zoom-narrow" : "");
    // v2.6rc2: the narrow frame must hug the live nav-bar edges - .wrap padding differs per theme skin, so measure the real
    // .pager rect instead of guessing a constant; on the locked page the pager is hidden and the CSS max() fallback stays in effect untouched.
    if (narrow) { const p = document.querySelector(".pager"); const pr = p ? p.getBoundingClientRect() : null; if (pr && pr.width > 0) { wrap.style.left = pr.left + "px"; wrap.style.right = Math.max(0, window.innerWidth - pr.right) + "px"; } }
    /* v2.6rc3: the WRAP no longer scrolls itself - an inner box owns overflow so the selection switch (absolute top-left of the
       wrap) can't scroll away with content; the clone rides in the inner and stays a plain .tilt child, every theme rule intact */
    const inner = document.createElement("div");
    inner.className = "tb-zoom-inner";
    wrap.appendChild(inner);
    inner.appendChild(clone);
    /* v2.6rc3: text-selection switch - big card ONLY (a throwaway child of the wrap, gone with close(), off by default every open).
       ON flips user-select inside preview content and hands dblclicks to native word-selection; OFF restores display-only lock */
    const selBtn = document.createElement("button");
    selBtn.type = "button";
    selBtn.className = "tb-sel-btn";
    selBtn.title = "Text selection - click to allow selecting & copying any text on this card (dblclick stops closing it)";
    selBtn.innerHTML = '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M2.8 2h3.4 M4.5 2v12 M2.8 14h3.4"/><rect x="7.9" y="4.6" width="5.6" height="7.4"/></svg>';
    selBtn.addEventListener("click", (e) => { e.stopPropagation(); setSel(!selOn); }, true);
    let scheme = ""; try { scheme = getComputedStyle(document.documentElement).colorScheme || ""; } catch (_) {}
    if (/light/.test(scheme)) wrap.classList.add("tb-sel-light");   // the sheet's own declared polarity - normal/auto (no theme) stays on the dark default
    wrap.appendChild(selBtn);
    document.body.appendChild(wrap);   /* v2.6rc2: body-attach MUST precede the slot-width measurement below - a detached node reports clientWidth 0 */
    /* mono previews in BOTH zoom variants get a proportional big-card bump: narrow spans its card width exactly (full 80-char line, no right-edge clipping),
       wide runs at ~53% of that span size (two "still too big" feedback passes - /90 after /72 was cut) so it reads comfortably larger than the small card without shouting; long lines h-scroll inside the slot per the v2.6rc2 contract.
       The custom property rides on the SLOT, not the <pre>, so fillFullContent's innerHTML swap can't wipe it; the zoom CSS block consumes --tb-zs-fs. */
    if (zslot) { const tt = zslot.dataset.type || "";
      const sps = getComputedStyle(zslot);
      const iw = Math.max(0, zslot.clientWidth - parseFloat(sps.paddingLeft || 0) - parseFloat(sps.paddingRight || 0));
      if (tt === "text" || tt === "archive" || tt === "code" || tt === "csv") {   // mono family: /48 spans exactly on narrow; /90 = the same formula at ~53% on wide (floor() keeps every line from overflowing); csv keeps the mono grid font so column edges stay aligned (v3.2.0rc2)
        zslot.style.setProperty("--tb-zs-fs", Math.max(10, Math.floor(iw / (narrow ? 48 : 90))) + "px");   // mono advance 0.6em -> 80ch == 48em of width on narrow; wide keeps the ratio, just smaller
      } else if (narrow && (tt === "office" || tt === "markdown" || tt === "office_text")) {   // reflow types never zoom wide by rule - the v2.6rc2 narrow-only reading-size bump is unchanged
        zslot.style.setProperty("--tb-zs-fs", Math.max(13, Math.floor(iw / 40)) + "px");   /* v2.6rc2: proportional body text ~0.5em advance -> /40; docx/odt reflow to the slot width (no bitmap to stretch), so a bigger reading size is the right fix - floor() keeps embedded <pre>/tables from overflowing */
      }
    }
    // v2.6rc2: the zoom clone lives outside #board, so board-scoped delegation never reaches its
    // controls - .del becomes a pure close button (hint changed), and rate buttons forward to the
    // source card's own buttons, which the board listener already handles end-to-end; the clone
    // ticks over instantly as feedback.
    /* v3.2.0rc1: re-label every file link inside the clone with the BIG shape - size + mtime ride on the
       link as data-attrs (set by tbSetLabel on the board), so no attach object needs to survive the clone. */
    clone.querySelectorAll("a.download[data-fn]").forEach(function (el) {
      const sz = el.getAttribute("data-size");
      if (sz == null) return;
      const cr = el.getAttribute("data-created");
      window.tbSetLabel(el, { name: el.getAttribute("data-fn"), size: Number(sz), mtime: Number(el.getAttribute("data-mtime") || 0), ctime: Number(el.getAttribute("data-ctime") || 0), created: cr == null ? null : Number(cr) }, true);
    });
    const xd = clone.querySelector(".del");
    if (xd) {
      xd.title = "Close preview";
      xd.addEventListener("click", (e) => { e.stopPropagation(); close(); }, true);
    }
    const srcButtons = src.querySelectorAll(".rate-btn");   // same order as the clone's copy
    clone.querySelectorAll(".rate-btn").forEach((b, i) => b.addEventListener("click", () => {
      if (b.classList.contains("rated")) return;
      const orig = srcButtons[i];
      b.classList.add("rated");                             // instant feedback on the big card
      if (orig && !orig.classList.contains("rated")) orig.click();   // fetch + badge via board path
    }));
    /* v2.6rc3: the spliced html doc inside learns selection state ONLY through postMessage (opaque sandbox origin shares zero CSS/DOM) -
       re-send current state on load so a toggle made before its parse finished is never lost */
    const selIframe = clone.querySelector('.preview-slot[data-type="html"] iframe, .preview-slot[data-type="eml"] iframe');
    if (selIframe && !selIframe.__tbSelBound) { selIframe.__tbSelBound = true; selIframe.addEventListener("load", () => setSel(selOn)); }
    const r = src.getBoundingClientRect();             // rotated source rect is the honest visual origin
    const w = wrap.getBoundingClientRect();            // plain div: this IS the CSS inset box, no surprises possible
    wrap.style.transformOrigin = "0 0";
    wrap.style.transition = "none";
    wrap.style.transform = `translate(${r.left - w.left}px, ${r.top - w.top}px) scale(${Math.max(r.width / w.width, 1e-6)}, ${Math.max(r.height / w.height, 1e-6)})`;
    wrap.style.pointerEvents = "none";                 // no dblclick may fire mid-flight
    zoomed = { wrap: wrap, clone: clone, selBtn: selBtn, srcSlot: zslot ? src.querySelector(".preview-slot") : null };   /* v2.7RC1 proportional-zoom anchor: the live small-card slot defines the layout identity office_text scales from */
    requestAnimationFrame(() => {                      // two frames: the start pose must commit first
      requestAnimationFrame(() => {
        wrap.style.transition = "transform 150ms ease-out";   // quick, per spec
        wrap.style.transform = "";
        setTimeout(() => { busy = false; if (zoomed && zoomed.wrap === wrap) wrap.style.pointerEvents = ""; }, 220);
      });
    });
    if (narrow) clone.classList.add("tb-zoom-narrow");   // v3.2.0rc1: the clone must carry the narrow class too (the WRAP has it) or the server-rendered big-card label's (size | date) would stay hidden by the board rule
    fillFullContent(clone);                            // async un-trim of text / archive previews inside the clone
  }

  function fillFullContent(clone) {
    /* boot() filled these slots in the source card with server-capped (text) or 20-line-sliced
       (archive) content; markdown/office/excel are capBlocks-CSS-only so unclip alone reveals their
       full DOM, and html/media are whole by nature. pdf + rtf paint onto <canvas> elements whose
       pixels do NOT survive cloneNode - re-render them fresh into the clone via the exposed bridge. */
    const slots = clone.querySelectorAll(".preview-slot");
    for (const slot of slots) {
      const t = slot.dataset.type, url = slot.dataset.url;
      if (!url) continue;
      if (t === "pdf" || t === "rtf" || t === "dxf") {   // v2.8rc1: DXF joins the canvas-bridge group - its pixels die with cloneNode just like pdf/rtf's
        const rr = window.__tbZoomRender && window.__tbZoomRender[t];
        if (!rr) continue;                                          // preview script never ran? keep the clone's empty canvas as-is
        (async () => {                                              // fail soft: a broken re-render must not kill the zoom view
          try { slot.innerHTML = ""; await rr(slot); } catch (e) { console.warn("zoom canvas re-render failed:", url, e); }
        })();
        continue;
      }
      if (t === "office_text") {   // v2.7RC1 tier A: the formatted fragment re-fetch lifts the card's 20-row budget - the zoom view shows the whole deck/document
        (async () => {
          try {
            const r2 = await fetch(url + (url.includes("?") ? "&" : "?") + "office=1&full=1");   // its own hard safety cap stays server-side inside, like archive's does
            if (!r2.ok) throw new Error("listing HTTP " + r2.status);
            slot.innerHTML = "";
            const d = document.createElement("div");
            d.className = "officerich";
            d.innerHTML = await r2.text();   // server-escaped fragment - safe by construction
            /* v2.7RC1 final office_text zoom contract (user-verified iterations): NO transform scaling at all - wide pptx decks stretch to the full slot width through sldbox's own width:100% + container-type:inline-size (cqw fonts scale proportionally with zero blur), narrow ODT documents reflow and word-wrap at the card edge. The old sw-fixed layout + scale(k) miniature inflated a 400px deck to ~2.2x frame height on wide viewports - that was the scrollbar-running-past-the-document bug */
            slot.appendChild(d);   // plain flow: the fragment's own sldbox/aspect-ratio/cqw machinery owns every dimension from here on
          } catch (e) { console.warn("zoom full-content failed:", url, e); }   // fail soft: the card's trimmed preview stays visible
        })();
        continue;
      }
      if (t === "csv") {   // v3.2.0rc2: big card re-parses the stashed raw text uncapped - same srcEl-stash contract as excel's __tbXls; a stale clone without the stash re-fetches and re-sniffs, so it can never render empty
        const CS = srcEl ? srcEl.querySelector(".preview-slot") : null;
        const C = CS && CS.__tbCsv;
        (async () => {
          try {
            let raw = C ? C.raw : await (await fetch(url)).text();
            let sep = C ? C.sep : window.__tbCsvRender.sniff(raw);
            if (!sep) return;   // not a grid after all - the cloned <pre> stays as-is
            slot.innerHTML = window.__tbCsvRender.table(window.__tbCsvRender.parse(raw, sep));
          } catch (e) { console.warn("csv full-content failed:", url, e); }   // fail soft: the capped clone stays visible
        })();
        continue;
      }
      if (t === "excel") {   // v2.7RC4e: the picker is BIG CARD ONLY - small cards keep their drag-friendly plain table; read the source slot's stashed closure (cloneNode strips properties, srcEl survives through shared IIFE scope) and build a live select above the sheet-1 table
        const XS = srcEl ? srcEl.querySelector(".preview-slot") : null;
        const X = XS && XS.__tbXls;
        if (X && X.names.length > 1) {   // one-sheet workbooks keep the cloned static table as-is - no chrome where there is nothing to pick
          const escS = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
          slot.innerHTML = '<select class="xlsheetpick">' + X.names.map((n, i) => '<option value="' + i + '"' + (i === 0 ? " selected" : "") + ">" + escS(n) + "</option>").join("") + '</select><div class="xlsheetbody">' + X.sheetHtml(0) + "</div>";   // the workbook's own SheetNames escaped verbatim, sheet 1 rendered up front through the same closure that built it on the small card - identical caps and styling by construction
          slot.querySelector(".xlsheetpick").onchange = function() { slot.querySelector(".xlsheetbody").innerHTML = X.sheetHtml(parseInt(this.value, 10) || 0); };   // body-only rebuild - the select survives its own re-render untouched so this handler never detaches; no fetch, no parse, nothing to wipe empty
        }
        continue;
      }
      if (t === "mediainfo" || t === "media") {   // v3.0.0RC2: both video families share one carry-over - pause the small card, re-apply its timestamp on the big clone (the #t=0.001 fragment wins at load); only a not-yet-upgraded mediainfo clone re-arms the probe (stale "checking…" note removed first)
        const srcV = srcEl && srcEl.querySelector(".preview-slot video");
        const wasT = srcV ? srcV.currentTime : 0, wasPlay = srcV ? !srcV.paused : false;
        if (srcV) srcV.pause();   // the small card must not keep playing behind the big one
        if (slot.querySelector("video")) {
          if (srcV && wasT > 1) {   // continue from the small card's position - re-apply once the big video has metadata
            const bv = slot.querySelector("video");
            bv.addEventListener("loadedmetadata", function h() {
              bv.removeEventListener("loadedmetadata", h);
              bv.currentTime = wasT;
              if (wasPlay) bv.play().catch(function() {});
            });
          }
          continue;
        }
        if (t === "mediainfo") {   // native media is always cloned WITH its <video>; only mediainfo clones can lack one
          var n0 = slot.querySelector(".preview-more"); if (n0) n0.remove();
          if (window.__tbMediaTranscode) window.__tbMediaTranscode(slot);
        }
        continue;
      }
      if (t === "eml") {   // v3.0.0RC7: re-create the iframe with full=1 so the text-fallback's 20-line cap lifts on the big card (html-part mails are whole by nature - full only touches the plain-text path); the cloned iframe's ?eml=1 src would keep the cap, and the big-card CSS rule matches any iframe by descendant selector, so no extra styling is needed
        var ef = document.createElement("iframe");
        ef.sandbox = "allow-scripts";                       // same opaque-origin contract as renderEml; the doc's own glue (theme + user-select) rides along from the route
        ef.src = url + (url.includes("?") ? "&" : "?") + "eml=1&full=1";
        slot.textContent = "";
        slot.appendChild(ef);
        continue;
      }
      if (!(t === "text" || t === "archive" || t === "code" || t === "markdown")) continue;   // v2.7RC6 fix: code + markdown both hold raw source in <pre> and re-fetch the FULL file through the same Range path as plain text (md was never fetched here before - its big card stayed trimmed to ~20 lines, breaking the v2.6rc2 full-content contract)
      let pre = slot.querySelector("pre");
      (async () => {
        try {
          let text, note = "";
          if (t === "text" || t === "code" || t === "markdown") {
            // raw full file already streams from /files/<name>; the existing resume Range path slices it
            const r2 = await fetch(url, { headers: { Range: `bytes=0-${TEXT_CAP - 1}` } });
            if (!r2.ok && r2.status !== 206) throw new Error("HTTP " + r2.status);
            text = await r2.text();
            const m = /\/(\d+)\s*$/.exec(r2.headers.get("Content-Range") || "");   // bytes A-B/TOTAL
            if (r2.status === 206 && m && Number(m[1]) > TEXT_CAP)
              note = `\u2026 truncated at ${(TEXT_CAP >> 20)} MiB - full file via download below`;
            const zw = clone.closest(".tb-zoom-wrap");   // v2.6rc2: the WHOLE document decides the width variant - one late line >80 chars (or an unscannable truncated tail) means wide; everything else flips back to narrow now that the real text is in hand
            if (zw) { let tooWide = false; for (const l of text.split(/\r?\n/)) if (l.length > 80) { tooWide = true; break; } zw.classList.toggle("tb-zoom-narrow", !(tooWide || note));
              // v2.8rc2: a narrow->wide flip invalidates open()'s narrow-computed --tb-zs-fs - re-measure against the slot's NEW width with that variant's own ratio (narrow /48, wide /90 = ~53%) so the mono font keeps its proportional rule (markdown can't flip wide by rule, archive never flips here)
              if (t === "text" || t === "code") { const sps = getComputedStyle(slot); const iw2 = Math.max(0, slot.clientWidth - parseFloat(sps.paddingLeft || 0) - parseFloat(sps.paddingRight || 0)); if (iw2 > 0) slot.style.setProperty("--tb-zs-fs", Math.max(10, Math.floor(iw2 / (zw.classList.contains("tb-zoom-narrow") ? 48 : 90))) + "px"); }
            }
          } else {   // archive: server tree walker with the card's line budget lifted (its own safety cap stays inside)
            const r2 = await fetch(url + "?list=1&full=1");
            if (!r2.ok) throw new Error("listing HTTP " + r2.status);
            text = await r2.text();
          }
          if (!pre) { pre = document.createElement("pre"); slot.textContent = ""; slot.appendChild(pre); }
          if (t === "code") {   // v2.7RC6 fix: rebuild the language-x markup with the FULL source, then re-highlight inline - highlightCode() is private to the preview IIFE and threw here silently before, which stripped colour from every big code card; code's grammar comes from the dataset stash renderCode set
            pre = document.createElement("pre"); slot.textContent = "";
            var zl = slot.dataset.lang || "";   // deliberately NO cross-scope codeLang() call - RC5 lesson; a soft-failed code render never sets dataset.lang, so its big card honestly degrades to plain uncoloured full text
            if (zl) pre.className = "language-" + zl;
            var zc = document.createElement("code"); if (zl) zc.className = "language-" + zl;
            zc.textContent = (text || "") + note;         // honest tail on truncation, same style as the card's ellipsis line
            pre.appendChild(zc); slot.appendChild(pre);
            if (window.Prism && zc.textContent.length <= 307200) Prism.highlightElement(zc);   // inline guard replaces the cross-scope highlightCode call; window.Prism is guaranteed loaded by the small-card renderer that ran for exactly this slot - the cap leaves huge files as plain uncoloured <code> instead of freezing the tab
          } else if (t === "markdown") {   // v2.7RC6b: big card renders the FULL markdown through marked again, same div.md-rendered hook the small card uses - its colour rules apply untouched at zoom size; window.marked is guaranteed loaded by renderMarkdown which ran for this slot earlier
            if (!window.marked || typeof window.marked.parse !== "function") { pre.textContent = (text || "") + note; }   // soft-fail mirror of the small card: plain unrendered full text, nothing lost
            else {
              var mb = document.createElement("div");
              mb.className = "md-rendered";
              slot.textContent = ""; slot.appendChild(mb);
              mb.innerHTML = window.marked.parse(text || "");   // note stays OUT of the parser - a truncation tail is UI text, not markdown
              if (note) { var mt = document.createElement("div"); mt.className = "md-tail"; mt.textContent = note; mb.appendChild(mt); }
            }
          } else {
            pre.textContent = (text || "") + note;
          }
        } catch (e) { console.warn("zoom full-content failed:", url, e); }   // fail soft: trimmed preview stays visible
      })();
    }
  }

  /* v2.6rc3: text-selection switch state for the open big card - ON flips user-select inside preview content and hands dblclicks to native
     word-selection (both close paths checked below), OFF restores display-only lock + the dblclick-close gesture. The spliced html doc keeps its own
     copy of the flag on an <html> class, reachable ONLY through this postMessage pair - no CSS/DOM ever crosses a sandboxed frame boundary. */
  function setSel(on) {
    if (!zoomed || on === selOn) return;
    selOn = on;
    zoomed.wrap.classList.toggle("tb-sel", on);        // CSS re-enables user-select across the whole card text - message, filenames, previews alike; buttons stay locked
    const b = zoomed.selBtn;
    if (b) { b.classList.toggle("on", on);
      b.title = on ? "Text selection ON - drag or double-click anywhere on the card to select & copy; click for read-only mode" : "Text selection - click to allow selecting & copying any text on this card (dblclick stops closing it)"; }
    const f = zoomed.clone.querySelector('.preview-slot[data-type="html"] iframe, .preview-slot[data-type="eml"] iframe');
    if (f && f.contentWindow) { try { f.contentWindow.postMessage({ tbSel: on }, "*"); } catch (_) {} }   // spliced doc mirrors the flag onto <html>.tb-sel itself
  }

  function close() {
    const z = zoomed;
    if (!z || busy) return;
    busy = true;
    selOn = false;                                     // v2.6rc3: the switch dies with the card - next open starts display-only again, dblclick-close restored
    const wrap = z.wrap, clone = z.clone;
    wrap.style.pointerEvents = "none";                 // swallow dblclicks while flying home
    const r = srcEl ? srcEl.getBoundingClientRect() : null;   // the board may have scrolled since open
    wrap.style.transition = "transform 150ms ease-in";
    if (r) {
      const w = wrap.getBoundingClientRect();          // transform alone carries it home along the same path
      wrap.style.transformOrigin = "0 0";
      wrap.style.transform = `translate(${r.left - w.left}px, ${r.top - w.top}px) scale(${Math.max(r.width / w.width, 1e-6)}, ${Math.max(r.height / w.height, 1e-6)})`;
    } else {
      // original card is gone (deleted while zoomed?) -> shrink in place instead
      wrap.style.transformOrigin = "50% 50%";
      wrap.style.transform = "scale(.2)";
    }
    setTimeout(() => {
      wrap.querySelectorAll(".preview-slot").forEach((s) => {   // v2.8rc1: free the big card's WebGL context before its canvas leaves the DOM - otherwise every open/close cycle leaks one and Chrome kills rendering after ~15
        if (typeof s.__tbDxfDestroy === "function") try { s.__tbDxfDestroy(); } catch (_) {}
      });
      wrap.remove();
      if (zoomed === z) zoomed = null;                 // a fresh open may already own the slot
      busy = false;
    }, 180);
  }

  /* v2.6rc2 fix round 2: a dblclick inside a sandboxed preview iframe reaches the parent ONLY via this postMessage channel -
     native events never cross an opaque frame boundary, which is why html previews could never be opened by double-clicking
     their interior (every other format's dblclick lands on parent DOM and hits the handler below). The spliced copy posts a
     DIRECTIONLESS "tb-dbl" marker; the parent resolves the action from state: zoomed -> close(); not zoomed -> open() the card
     that owns the sender iframe, found by matching e.source against each live <iframe>'s contentWindow (MessageEvent.source is
     populated regardless of origin). "tb-close" stays accepted so an older spliced copy already loaded in a tab still closes.
     Anything that isn't one of our two exact markers is ignored - other frames/pages may message freely. */
  window.addEventListener("message", (e) => {
    if (e.data !== "tb-dbl" && e.data !== "tb-close") {
      // v3.0.0RC8: {tbH:n} = the preview iframe reporting its FULL content height (spliced/eml glue posts it on
      // load+resize). On the BIG card only, the iframe is resized to that height and its own scroll is turned off,
      // so .tb-zoom-inner becomes the single scroll owner - the old fixed calc(100vh-96px) box clipped the doc's
      // bottom by however much of the card the username/file rows ate, and the inner bar sat below the fold.
      // Small cards keep their 760px/zoom:.5 box with inner scrolling untouched. Stale cached copies without the
      // glue simply never report and keep the CSS fallback height.
      if (e.data && typeof e.data === "object" && typeof e.data.tbH === "number") {
        let g = null;
        for (const fr of document.querySelectorAll("iframe")) if (fr.contentWindow === e.source) { g = fr; break; }
        if (g && g.closest && g.closest(".tb-zoom-wrap")) {
          g.style.height = Math.max(e.data.tbH, 200) + "px";
          g.style.overflow = "hidden";
        }
      }
      return;
    }
    if (busy || zoomed) { if (!selOn) close(); return; }        // v2.6rc3: selection mode ON - the frame's dblclick belongs to native word-selection, not zoom-close
    let f = null;                                               // small-card path: locate the sender iframe
    for (const fr of document.querySelectorAll("iframe")) if (fr.contentWindow === e.source) { f = fr; break; }
    const card = f && f.closest ? f.closest(".tilt") : null;
    if (card && document.getElementById("board")) open(card);   // same entry as the native path below
  });
  document.addEventListener("dblclick", (e) => {
    if (document.body.classList.contains("tb-drag-active")) return;   // an in-flight drag owns the mouse
    const t = e.target;
    if (!t || !t.closest) return;
    if (t.closest("a, button, select, video, audio")) return;         // v2.7RC4d: +select - the excel sheet picker is interactive content too, a dblclick on it switches sheets and must not close the zoom
    const big = t.closest(".tb-zoom-wrap");
    if (big) { if (selOn) return; close(); return; }               // v2.6rc3: selection mode ON -> dblclicks in this card select words instead of closing it
    const card = t.closest(".tilt");
    if (!card || !document.getElementById("board")) return;        // composer / header / pager never zoom
    open(card);
  });
})();
</script>
<script>
// v1.5.5: emoji picker - a built-in grid between the text box and attachment icon.
// Offline by design: no CDN library, just curated \u{...} escapes (ASCII-safe source).
(function () {
  const btn = document.getElementById("emojiBtn");
  const pick = document.getElementById("emojiPicker");
  const msg = document.getElementById("message");
  if (!btn || !pick || !msg) return;

  // Curated grid (~135 emoji). \u{...} escapes keep the source free of raw emoji.
  // FE0F (variation selector) is appended to text-default symbols so they always
  // render as color glyphs - without it browsers may show a plain monochrome char.
  const EMOJIS = [
    "\u{1F600}","\u{1F602}","\u{1F603}","\u{1F604}","\u{1F605}","\u{1F606}","\u{1F923}","\u{1F609}",
    "\u{1F60A}","\u{1F60B}","\u{1F642}","\u{1F60C}","\u{1F917}","\u{1F920}","\u{1F633}",
    "\u{1F601}","\u{1F929}","\u{1F92A}","\u{1F92D}","\u{1FAE3}","\u{1F92E}","\u{1F973}","\u{1F624}",
    "\u{1F625}","\u{1F62D}","\u{1F61E}","\u{1F61C}","\u{1F628}","\u{1F60F}","\u{1F914}",
    "\u{1F91D}","\u{1F924}","\u{1F634}","\u{1F629}","\u{1F631}","\u{1F97A}","\u{1F60D}",
    "\u{1F61A}","\u{1F61B}","\u{1F622}","\u{1F62E}","\u{1F975}","\u{1F644}",
    "\u{1F90D}","\u{1F636}","\u{1F648}","\u{1F64B}","\u{2764}\uFE0F","\u{1F495}","\u{1F49D}",
    "\u{1F494}","\u{1F49A}","\u{1F44F}","\u{270C}","\u{1F596}","\u{1F44C}","\u{1F44D}",
    "\u{1F44E}","\u{1F91F}","\u{1F918}","\u{270B}","\u{1FAF0}","\u{1F919}","\u{1F64F}","\u{1F4AA}","\u{1F4AF}",
    "\u{1FAF5}","\u{1F91C}","\u{1F64C}","\u{1F389}","\u{1F38A}","\u{2728}","\u{1F4AC}",
    "\u{1F525}","\u{1F60E}","\u{1F913}","\u{1F9D0}","\u{1F928}","\u{1F47A}","\u{1F47B}",
    "\u{1F47D}","\u{2620}\uFE0F","\u{1F4A9}","\u{1F431}","\u{1F432}","\u{1F98A}","\u{1F436}",
    "\u{1F43B}","\u{1F984}","\u{1F99B}","\u{1F98E}","\u{1F42D}","\u{1F407}","\u{1F986}","\u{1F9D9}","\u{1F9A1}",
    "\u{1F43E}","\u{1F408}","\u{1F427}","\u{1F437}","\u{1F41F}","\u{1F95D}","\u{1F98B}",
    "\u{1F430}","\u{1F41A}","\u{1F43C}","\u{2615}","\u{1F37D}\uFE0F","\u{1F37E}","\u{1F37A}",
    "\u{1F37B}","\u{1F354}","\u{1F951}","\u{1F95A}","\u{1F36B}","\u{1F490}","\u{274C}","\u{1F6D1}",
    "\u{2705}","\u{274E}","\u{1F382}","\u{1F9E8}","\u{26BD}","\u{1F3C0}","\u{1F440}",
    "\u{1F30D}","\u{1F3ED}","\u{1F6A6}","\u{27A4}\uFE0E","\u{2794}\uFE0E","\u{25CB}\uFE0E",
    "\u{25CF}\uFE0E","\u{1F31E}","\u{1F308}","\u{26A1}","\u{2744}\uFE0F","\u{1F384}",
    "\u{1F5A5}\uFE0F","\u{1F50D}","\u{1F4C4}","\u{2709}\uFE0F","\u{2699}\uFE0F",
    "\u{1F6AC}","\u{2622}\uFE0F"
  ];

  for (const e of EMOJIS) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "emojiCell";
    b.textContent = e; b.title = e;
    pick.appendChild(b);
  }

  function toggle(force) {
    const show = force !== undefined ? force : pick.classList.contains("hidden");
    pick.classList.toggle("hidden", !show);
  }

  btn.addEventListener("click", (e) => { e.stopPropagation(); toggle(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") toggle(false); });
  document.addEventListener("click", (e) => {
    if (!pick.classList.contains("hidden") && !pick.contains(e.target) && e.target !== btn) toggle(false);
  });

  pick.addEventListener("click", (e) => {
    const cell = e.target.closest && e.target.closest(".emojiCell");
    if (!cell) return;
    msg.focus();
    // Insert at the real cursor position; multi-codepoint emoji stay one unit.
    const start = msg.selectionStart != null ? msg.selectionStart : msg.value.length;
    const end = msg.selectionEnd != null ? msg.selectionEnd : start;
    msg.setRangeText(cell.textContent, start, end, "end");  // caret lands after the emoji
    msg.dispatchEvent(new Event("input", { bubbles: true }));
  });
})();
</script>
<script>
// v2.3.0: attachment previews inside cards - pdf / office (docx|odt) / markdown /
// plain text / html / media. Libraries are fetched from /libs/ on demand and cached
// per browser session; every card keeps its download link regardless of preview type.
(function () {
  "use strict";
  var loaded = {};                                       // url -> Promise, load each lib once
  function loadLib(url) {
    if (!loaded[url]) loaded[url] = new Promise(function (res, rej) {
      var s = document.createElement("script");
      s.src = url;                                        // /libs/* served with year-long cache
      s.onload = res;
      s.onerror = function () { rej(new Error("lib failed: " + url)); };
      document.head.appendChild(s);
    });
    return loaded[url];
  }
  var pdfWorkerSet = false;
  async function renderPdf(slot) {
    await loadLib("/libs/pdf.js-3.11.174.min.js");
    if (!pdfWorkerSet) { window.pdfjsLib.GlobalWorkerOptions.workerSrc = "/libs/pdf.worker.min.js"; pdfWorkerSet = true; }
    var r = await fetch(slot.dataset.url);                // /files/ sets the real Content-Type
    var doc = await window.pdfjsLib.getDocument({ data: await r.arrayBuffer() }).promise;
    var inZoom = !!slot.closest(".tb-zoom-wrap");   /* v2.6rc2 fix: multi-page rendering ONLY inside the zoomed big card; original-size cards go back to a single page-1 render (see numPages guard below) */
    /* v2.4.x: clientWidth includes the slot's padding - subtract it so the canvas keeps a visible gap to the card edge */
    var pcs = getComputedStyle(slot);
    var avail = (slot.clientWidth || 360) - parseFloat(pcs.paddingLeft || 0) - parseFloat(pcs.paddingRight || 0);
    /* v2.6rc2 fix: small cards cap at numPages=1 (original behaviour restored); big card loops every page and stacks them */
    for (var pi = 1; pi <= (inZoom ? doc.numPages : Math.min(1, doc.numPages)); pi++) {
      var page = await doc.getPage(pi);
      var base = page.getViewport({ scale: 1 });
      var fitW = inZoom ? avail : Math.min(avail, base.width);   // v2.6rc2: stretch-to-width inside the big card (portrait pages upscale to fill it), small cards keep natural size
      var view = page.getViewport({ scale: fitW / base.width });
      if (!inZoom && view.height > 520) view = page.getViewport({ scale: 520 / base.height });   // max-height clamp (small cards only)
      var cv = document.createElement("canvas");          // pdf.js draws to a canvas, not HTML
      cv.width = Math.floor(view.width);
      cv.height = Math.floor(view.height);
      await page.render({ canvasContext: cv.getContext("2d"), viewport: view }).promise;
      slot.appendChild(cv);
    }
  }
  async function renderHtmlDoc(slot) {                    // docx / odt -> capped HTML
    await loadLib("/libs/mammoth.browser.min.js");
    var r = await fetch(slot.dataset.url);                // mammoth needs an ArrayBuffer
    var res = await window.mammoth.convertToHtml({ arrayBuffer: await r.arrayBuffer() });
    capBlocks(slot, res.value);
  }
  async function renderMarkdown(slot) {   // v2.7RC6b: back to RENDERED markdown through marked (pre-RC6 behaviour - his header/chapter font-size hierarchy survives exactly as approved before), the Prism raw-source swap is undone; colour now comes from CSS riding the SAME accent/ink contract Prism tokens use (see the .md-rendered block below) instead of a grammar pass, so size AND colour merge in one output. window.marked missing = soft-fail to plain unrendered text like every other renderer degrades
    await loadLib("/libs/marked.min.js");
    var r = await fetch(slot.dataset.url);                // text/markdown - plain fetch is enough
    slot.innerHTML = "";
    if (!window.marked || typeof window.marked.parse !== "function") { var p0 = document.createElement("pre"); p0.textContent = (await r.text()) + "\u2026"; slot.appendChild(p0); return; }
    var box = document.createElement("div");
    box.className = "md-rendered";
    box.innerHTML = window.marked.parse((await r.text()) || "");   // marked reads plain markdown text - same injection surface as the pre-RC6 renderer he already approved
    slot.appendChild(box);
  }
  var CODE_EXT = { c:"c", cc:"cpp", cpp:"cpp", cxx:"cpp", h:"cpp", cs:"cs", vb:"vb", vbs:"vb", bas:"vb",
                   java:"java", js:"javascript", json:"json", ps:"powershell", ps1:"powershell", py:"python", sql:"sql",
                   xslt:"markup", xsl:"markup", xsd:"markup", rss:"markup", atom:"markup",
                   config:"markup", b2mml:"markup", wsdl:"markup", resx:"markup",   // v2.7RC9: XML dialects ride markup, same as .xml
                   xml:"markup", yaml:"yaml", yml:"yaml", bat:"batch", cmd:"batch", sh:"bash", bash:"bash",
                   toml:"toml", properties:"properties", http:"http" };                          // v2.7RC6: extension -> Prism grammar id, mirrors the server's "code" map (sources in libs/prism-src/)
  function codeLang(url) {                                // same pure ext sniff on both cards - no shared state needed across script scopes
    var m = /\.([a-z0-9]+)(?:[?#].*)?$/i.exec(((url || "").split("/").pop() || ""));
    return m ? CODE_EXT[m[1].toLowerCase()] : null;
  }
  function highlightCode(el) {                            // v2.7RC6: Prism on huge sources would freeze the tab - a plain uncoloured <code> beats a hung renderer (the ~300KB cap from FORMATS_RESEARCH §4)
    if (!window.Prism || !el) return;
    if ((el.textContent || "").length <= 307200) Prism.highlightElement(el);
  }
  async function renderCode(slot) {                       // script/config files - Prism-highlighted source, first ~20 lines on small cards exactly like renderText
    var lang = codeLang(slot.dataset.url); if (!lang) return renderText(slot);   // unknown ext degrades to the plain-text path instead of failing the card
    await loadLib("/libs/prism-tb.min.js");
    slot.dataset.lang = lang;                              // v2.7RC6: survives cloneNode, so the zoom glue reads it without any cross-scope function call (the RC5 lesson)
    var r = await fetch(slot.dataset.url);
    var lines = (await r.text()).split(/\r?\n/).slice(0, 20);   // first ~20 lines only, like renderText
    slot.innerHTML = "";
    var pre = document.createElement("pre");
    pre.className = "language-" + lang;
    var code = document.createElement("code");
    code.className = "language-" + lang;
    code.textContent = lines.join("\n") + (lines.length ? "\u2026" : "");
    pre.appendChild(code); slot.appendChild(pre);
    highlightCode(code);
  }
  async function zipPartText(buf, want) {             // v2.7RC3b: pull one named part out of an xlsx zip via central directory + DecompressionStream - pure browser APIs; null when the part is absent or unreadable (caller degrades to lineless rather than failing the card)
    var view = new DataView(buf), u8 = new Uint8Array(buf);
    var eocd = -1;                                    // end-of-central-directory record: the zip spec allows a comment tail of up to 0xFFFF bytes, so scan back that far from the end
    for (var p = buf.byteLength - 22; p >= Math.max(0, buf.byteLength - 65558); p--)
      if (view.getUint32(p, true) === 0x06054b50) { eocd = p; break; }
    if (eocd < 0) return null;
    var n = view.getUint16(eocd + 10, true), off = view.getUint32(eocd + 16, true);   // zip stores every field little-endian - a missing flag reads the bytes reversed and walks into garbage offsets
    for (var i = 0; i < n && off >= 0 && off + 4 <= buf.byteLength && view.getUint32(off, true) === 0x02014b50; i++) {
      var nameLen = view.getUint16(off + 28, true), extraLen = view.getUint16(off + 30, true), comLen = view.getUint16(off + 32, true);
      var method = view.getUint16(off + 10, true), clen = view.getUint32(off + 20, true), lOff = view.getUint32(off + 42, true);   // central dir: compression method, compressed size, local-header offset
      var name = new TextDecoder("utf-8").decode(u8.subarray(off + 46, off + 46 + nameLen));
      if (name === want) {
        var ln = view.getUint16(lOff + 26, true), le = view.getUint16(lOff + 28, true);   // local header carries its own lengths - the data starts only after them
        var dStart = lOff + 30 + ln + le;
        if (method === 0) return new TextDecoder("utf-8").decode(u8.subarray(dStart, dStart + clen));   // stored: raw bytes already
        if (method !== 8) return null;                                              // deflate is the only other method xlsx actually uses in practice
        try {
          var rs = new Response(new Blob([u8.slice(dStart, dStart + clen)]).stream().pipeThrough(new DecompressionStream("deflate-raw")));
          return await rs.text();
        } catch (e) { return null; }
      }
      off += 46 + nameLen + extraLen + comLen;
    }
    return null;
  }
  async function xlsxBordersFromZip(buf) {           // v2.7RC4f multi-sheet styling: SheetJS CE never fills border edges (its wb.Styles.Borders stays all {}) and fonts ride the same gap, so the preview parses xl/styles.xml AND every worksheet part itself - zero new deps; any failure yields empty maps per sheet, i.e. a lineless unstyled table instead of a broken one
    if (!("DecompressionStream" in window)) return { b: [], f: [] };   // v2.7RC4f contract change: returns {b: per-sheet border maps by ref, f: per-sheet font maps by ref} indexed in workbook sheet order
    var stylesXml = await zipPartText(buf, "xl/styles.xml");
    if (!stylesXml) return { b: [], f: [] };
    var doc = new DOMParser().parseFromString(stylesXml, "application/xml");
    function colOf(edgeEl) {                         // the <color> child of a border edge: ARGB hex when rgb is present (edgeCSS strips alpha), black for Excel's auto marker and legacy palette index 64, null otherwise -> neutral grey downstream
      var cs = edgeEl.getElementsByTagNameNS("*", "color");
      if (!cs.length) return null;
      var c0 = cs[0], rgb = c0.getAttribute("rgb") || "";
      if (/^[0-9a-fA-F]{8}$/.test(rgb)) return { rgb: rgb };
      if (c0.hasAttribute("auto") || c0.getAttribute("indexed") === "64") return { rgb: "FF000000" };
      return null;                                   // theme colours have no resolvable palette on the client - honest fallback below
    }
    function flagOn(el, name) {                      // v2.7RC4: CT_BooleanProperty semantics shared by <b>/<i>/<u>/<strike> - bare element presence means ON unless val spells 0/false/none explicitly (<u val="none"> is the only spelling that turns underline off when present)
      var fe = el.getElementsByTagNameNS("*", name);
      if (!fe.length) return false;
      var v = fe[0].getAttribute("val");
      if (v == null) return true;
      return !(v === "0" || /false/i.test(v) || v === "none");
    }
    var fonts = [];                                   // v2.7RC4: <fonts> index order IS the fontId contract in styles.xml - b/i/u/strike flags, sz in pt, colour child resolved by the same colOf borders use
    var fontEls = doc.getElementsByTagNameNS("*", "font");
    for (var fi2 = 0; fi2 < fontEls.length; fi2++) {
      var fe2 = fontEls[fi2], szEl = fe2.getElementsByTagNameNS("*", "sz");
      fonts.push({ w: flagOn(fe2, "b"), i: flagOn(fe2, "i"), u: flagOn(fe2, "u"), st: flagOn(fe2, "strike"), sz: (szEl.length && szEl[0].getAttribute("val")) ? parseFloat(szEl[0].getAttribute("val")) : 0, col: colOf(fe2) });
    }
    var fills = [];                                   // v2.7RC4 cell fill colours: <fills> index order IS the fillId contract; patternType solid paints fgColor (bgColor is the pattern backdrop - ignored for solid), every other pattern stays honestly unpainted
    var DEFAULT_INDEXED = ["00000000", "00FFFFFF", "00FF0000", "0000FF00", "000000FF", "00FFFF00", "00FF00FF", "0000FFFF", "00000000", "00FFFFFF", "00FF0000", "0000FF00", "000000FF", "00FFFF00", "00FF00FF", "0000FFFF", "00800000", "00008000", "00000080", "00808000", "00800080", "00008080", "00C0C0C0", "00808080", "009999FF", "00993366", "00FFFFCC", "00CCFFFF", "00660066", "00FF8080", "000066CC", "00CCCCFF", "00000080", "00FF00FF", "00FFFF00", "0000FFFF", "00800080", "00800000", "00008080", "000000FF", "0000CCFF", "00CCFFFF", "00CCFFCC", "00FFFF99", "0099CCFF", "00FF99CC", "00CC99FF", "00FFCC99", "003366FF", "0033CCCC", "0099CC00", "00FFCC00", "00FF9900", "00FF6600", "00666699", "00969696", "00003366", "00339966", "00003300", "00333300", "00993300", "00993366", "00333399", "00333333"];   // the built-in 64-entry indexed palette Excel uses when workbook.xml carries no custom <colors> part - openpyxl's COLOR_INDEX verbatim; alpha byte is a legacy convention (slice(2) below yields plain #RRGGBB)
    function localName(t) { return String(t).replace(/^[^:]+:/, "").toLowerCase(); }
    var fillEls = doc.getElementsByTagNameNS("*", "fill");
    for (var fli = 0; fli < fillEls.length; fli++) {
      var pf = fillEls[fli].getElementsByTagNameNS("*", "patternFill"), pfg = null;
      if (pf.length && pf[0].getAttribute("patternType") === "solid")
        for (var pci = 0; pci < pf[0].childNodes.length; pci++) {   // OOXML fills carry <fgColor>/<bgColor> elements - local name fgColor, NOT a <color> child like border edges do, so colOf can't be reused here
          var fce = pf[0].childNodes[pci];
          if (fce.nodeType === 1 && localName(fce.tagName) === "fgcolor") {
            var frgb = fce.getAttribute("rgb") || "";
            if (/^[0-9a-fA-F]{8}$/.test(frgb)) pfg = { rgb: frgb };   // explicit ARGB literal paints straight
            else if (pfg === null) {                                  // no rgb: indexed="N" resolves through the built-in table when the workbook defines no custom palette - idx13 is classic highlight yellow, which is exactly why these files' highlights vanished before; theme/auto still have no client-side value and stay honestly unpainted
              var fidx = parseInt(fce.getAttribute("indexed") || "", 10);
              if (fidx >= 0 && fidx < DEFAULT_INDEXED.length) pfg = { rgb: DEFAULT_INDEXED[fidx] };
            }
          }
        }
      fills.push(pfg ? { rgb: pfg.rgb } : null);
    }
    function edgeOf(borderEl, side) {                // one side of a <border> element -> the same {style,color:{rgb}} shape SheetJS would emit for c.s.b, or null when that edge carries no line
      var els = borderEl.getElementsByTagNameNS("*", side);
      if (!els.length || !els[0].getAttribute("style")) return null;
      return { style: els[0].getAttribute("style"), color: colOf(els[0]) };
    }
    var borders = [], bEls = doc.getElementsByTagNameNS("*", "border");   // index order IS the borderId contract in styles.xml
    for (var bi = 0; bi < bEls.length; bi++) {
      var be = {}, anyEdge = false, sides = ["left", "right", "top", "bottom"];
      for (var si = 0; si < 4; si++) {
        var e2 = edgeOf(bEls[bi], sides[si]);
        if (e2) { be[sides[si][0]] = e2; anyEdge = true; }   // left->l right->r top->t bottom->b: the first letter is exactly that mapping
      }
      borders.push(anyEdge ? be : null);
    }
    var borderIds = [], fontIds = [], fillIds = [];             // worksheet s="n" indexes into <cellXfs> ONLY - cellStyleXf must not shift these indices; fontIds/fillIds ride the same walk v2.7RC4
    var xfsEl = doc.getElementsByTagNameNS("*", "cellXfs");
    if (xfsEl.length) {
      for (var xi = 0; xi < xfsEl[0].childNodes.length; xi++) {
        var xf = xfsEl[0].childNodes[xi];
        borderIds.push((xf.nodeType === 1 && xf.getAttribute("borderId")) ? parseInt(xf.getAttribute("borderId"), 10) : 0);
        fontIds.push((xf.nodeType === 1 && xf.getAttribute("fontId")) ? parseInt(xf.getAttribute("fontId"), 10) : 0);   // a missing fontId is the default font - index 0 by contract
        fillIds.push((xf.nodeType === 1 && xf.getAttribute("fillId")) ? parseInt(xf.getAttribute("fillId"), 10) : 0);    // same walk, v2.7RC4 fills ride along
      }
    }
    var wsPaths = [];                                       // v2.7RC4f: EVERY worksheet part in workbook order - styles.xml is workbook-wide, only the per-part cell->styleIndex maps differ; document order IS the SheetNames contract so si indexes straight through
    var wbXml = await zipPartText(buf, "xl/workbook.xml");
    if (wbXml) {
      var wdoc = new DOMParser().parseFromString(wbXml, "application/xml");
      var shEls = wdoc.getElementsByTagNameNS("*", "sheet"), relsDict = {};   // Id -> Target for the whole workbook in one pass - every sheet's r:id resolves through it
      var relsXml = await zipPartText(buf, "xl/_rels/workbook.xml.rels");
      if (relsXml) {
        var rdoc = new DOMParser().parseFromString(relsXml, "application/xml");
        for (var ri2 = 0; ri2 < rdoc.documentElement.childNodes.length; ri2++) {
          var rel = rdoc.documentElement.childNodes[ri2];
          if (rel.nodeType === 1 && rel.getAttribute("Id")) relsDict[rel.getAttribute("Id")] = String(rel.getAttribute("Target"));
        }
      }
      for (var ai = 0; ai < shEls.length; ai++) {           // every <sheet r:id> in document order - exactly the order SheetJS hands back as SheetNames
        var ridA = null, attrs = shEls[ai].attributes;
        for (var au = 0; au < attrs.length; au++) if (/^r$/i.test(attrs[au].prefix)) { ridA = attrs[au].value; break; }   // the 'r' prefix is workbook.xml's relationships namespace
        var tgt = ridA ? relsDict[ridA] : null;
        if (!tgt) continue;                                 // an unresolvable r:id skips that sheet honestly - its map slot stays empty and content still renders via SheetJS values
        if (tgt.charAt(0) === "/") tgt = tgt.slice(1);
        wsPaths.push(/^xl\//.test(tgt) ? tgt : "xl/" + tgt);   // targets are relative to the workbook.xml part's folder (xl/) unless absolute already
      }
    }
    function walkSheet(wsd) {                                // one worksheet DOM -> its own {b,f} pair through the shared workbook-wide style tables above; identical logic for every part, nothing here knows which sheet it is
      var map = {}, fmap = {}, cEls = wsd.getElementsByTagNameNS("*", "c");   // every <c r=".." s="n"> - empty self-closing cells included (style without value still carries borders AND fonts)
      for (var ci = 0; ci < cEls.length; ci++) {
        var refAttr = cEls[ci].getAttribute("r"), sIdx = parseInt(cEls[ci].getAttribute("s") || "0", 10);
        if (!refAttr) continue;
        var bid = borderIds[sIdx], fid2 = fontIds[sIdx];
        var beRef = (typeof bid === "number" && borders[bid]) ? borders[bid] : null;   // out-of-range style index on a malformed file -> no border rather than an exception
        if (beRef) map[refAttr] = beRef;                              // only cells that actually carry a line enter the map - everything else stays lineless by construction
        var fo = fonts[fid2], fil = fills[fillIds[sIdx]];   // a fill alone puts the ref in the font map - background is the only style it needs there
        if ((fo && (fo.w || fo.i || fo.u || fo.st || fo.sz)) || fil) {
          fmap[refAttr] = { w: !!(fo && fo.w), i: !!(fo && fo.i), u: !!(fo && fo.u), st: !!(fo && fo.st), sz: (fo && fo.sz) || 0, col: (fo && fo.col) || null, bg: fil || null };
        }
      }
      return { b: map, f: fmap };
    }
    var mapsB = [], mapsF = [];                              // per-sheet border / font-fill maps - an unreadable part leaves just its slot empty, lineless degradation scoped to one sheet only
    for (var wi = 0; wi < wsPaths.length; wi++) {
      var oneXml = await zipPartText(buf, wsPaths[wi]);
      if (!oneXml) { mapsB.push({}); mapsF.push({}); continue; }   // a single unreadable part must not kill the other sheets
      var one = walkSheet(new DOMParser().parseFromString(oneXml, "application/xml"));
      mapsB.push(one.b); mapsF.push(one.f);
    }
    return { b: mapsB, f: mapsF };
  }
  async function renderExcel(slot) {                      // v2.7RC3b: .xlsx -> SheetJS table, borders/fonts parsed from the zip parts ourselves - CE 0.20.3 never fills c.s.b (wb.Styles.Borders stays all {}), so xlsxBordersFromZip reads xl/styles.xml + EVERY worksheet part via DecompressionStream (v2.7RC4f multi-sheet styling); every declared edge draws with the file's own style and colour on every sheet, a borderless form like lekar_2015.xlsx-style stays lineless exactly as it looks in Excel
    await loadLib("/libs/xlsx.full.min.js");              // UMD exposes window.XLSX - values + table structure only, borders never come from this build
    var buf = await (await fetch(slot.dataset.url)).arrayBuffer();   // one awaited ArrayBuffer feeds both readers below - handing the un-awaited Promise to DataView would throw and kill the whole preview; /files/ carries the real Content-Type
    var wb = window.XLSX.read(buf, { type: "array", cellStyles: true, raw: false });
    var xmaps = await xlsxBordersFromZip(buf);                 // v2.7RC4f: per-SHEET arrays now - xmaps.b[si] / xmaps.f[si]; styles.xml is workbook-wide so every sheet resolves through the same shared tables; an empty slot degrades one sheet only, never a broken card
    if (!wb.SheetNames.length) throw new Error("workbook has no sheets");
    var EDGE = {                                          // every OOXML borderStyle -> CSS width+style, the way Excel draws it on screen; unlisted styles stay lineless (never fake a line)
      hair: "1px solid", thin: "1px solid", slim: "1px solid", medium: "2px solid", thick: "3px solid",
      double: "4px double", dotted: "1px dotted", dashed: "1px dashed",   // dash-dot patterns have no CSS native - approximated by the nearest pattern family at the file's own weight
      dashDot: "2px dashed", dashDotDot: "2px dotted", mediumDashed: "2px dashed",
      mediumDashDot: "2px dashed", mediumDashDotDot: "2px dotted" };
    function edgeCSS(e) {                                 // one SheetJS border side -> "" unless the style is a known line; colour rule: explicit non-black ARGB from the file stays literal on every theme, everything else (auto/index-64 ink and unresolvable colours) rides currentColor - light lines on dark themes, dark ones on light, zero theme sniffing
      var css = (e && e.style) ? EDGE[e.style] : "";
      if (!css) return "";
      var h = (e.color && e.color.rgb) ? String(e.color.rgb) : "";
      var col = h.length === 8 ? "#" + h.slice(2) : (h.length === 6 ? "#" + h : "");
      if (!col || col === "#000000") return css + " currentColor";   // black ink and missing palette info follow the theme's own text colour - visible on both polarities by construction
      return css + " " + col;                                  // explicit file colours keep their hue on every theme; width carries the file's own weight (hair reads thinner than medium, as in Excel)
    }
    var escX = function(t) { return String(t).replace(/[&<>"]/g, function(c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); };   // sheet text is data, never markup - above the picker so option labels escape before any push
    function xlsSheetTable(si) {                          // v2.7RC4d: one worksheet -> table string. covered/spanOf are per-call locals or sheet 1's merge spans leak into whichever sheet renders next; bmap/fmaps stay sheet-1-only because the zip walker resolves one part, so later sheets degrade to content-only honestly
      var ws = wb.Sheets[wb.SheetNames[si]];
      var R = ws["!ref"] ? window.XLSX.utils.decode_range(ws["!ref"]) : null;
      if (!R) return "<pre>(empty sheet)</pre>";          // an empty worksheet still earns its name in the picker, then one honest line here
      var covered = {}, spanOf = {};                      // merge bookkeeping: every cell inside a multi-cell range except its top-left is skipped; the origin carries colspan/rowspan (the v2.7RC3 contract, now per-sheet)
      (ws["!merges"] || []).forEach(function(mg) {
        for (var mr = mg.s.r; mr <= mg.e.r; mr++)
          for (var mc = mg.s.c; mc <= mg.e.c; mc++)
            if (mr > mg.s.r || mc > mg.s.c) covered[mr + "," + mc] = true;
        spanOf[mg.s.r + "," + mg.s.c] = [mg.e.c - mg.s.c + 1, mg.e.r - mg.s.r + 1];
      });
      var maxR = Math.min(R.e.r, R.s.r + 199), maxC = Math.min(R.e.c, R.s.c + 39);   // pathological !ref guard per sheet - a stray format can claim the whole grid; a capped table beats an unbounded string build
      var out = ["<table>"];

    for (var rr = R.s.r; rr <= maxR; rr++) {
      out.push("<tr>");
      for (var cc = R.s.c; cc <= maxC; cc++) {
        if (covered[rr + "," + cc]) continue;
        var ref = window.XLSX.utils.encode_cell({ r: rr, c: cc });   // v2.7RC3b: one address feeds both the SheetJS value lookup and our hand-parsed border map
        var cell = ws[ref];
        var txt = cell ? (cell.w != null ? cell.w : String(cell.v == null ? "" : cell.v)) : "";   // .w holds the formatted display text with raw:false
        var spn = spanOf[rr + "," + cc], attrs = "";
        if (spn && (spn[0] > 1 || spn[1] > 1)) attrs = ' colspan="' + spn[0] + '" rowspan="' + spn[1] + '"';
        var stl = "", b;   // v2.7RC4g: merged origins draw the UNION of every member's edges - Excel keeps per-cell border definitions INSIDE a merge range and renders all of them as its perimeter; using only the origin cell's borders made writers that keep edge data on non-origin members (Návštěva_lékaře_2015.xlsx, D2:I4 merged with right=medium on I2-4) lose their outer lines, while consolidating writers like lekar_2015 happened to render fine
        if (spn && (spn[0] > 1 || spn[1] > 1)) {
          var bm = {}, hasB = false;
          for (var mr2 = rr; mr2 < rr + spn[1]; mr2++)
            for (var mc2 = cc; mc2 < cc + spn[0]; mc2++) {
              var mb2 = (xmaps.b[si] || {})[window.XLSX.utils.encode_cell({ r: mr2, c: mc2 })];   // the per-sheet map covers styled EMPTY cells inside the merge too - they carry their edges with no value at all
              if (mb2) { hasB = true; if (!bm.t && mb2.t) bm.t = mb2.t; if (!bm.r && mb2.r) bm.r = mb2.r; if (!bm.b && mb2.b) bm.b = mb2.b; if (!bm.l && mb2.l) bm.l = mb2.l; }   // first non-null per side wins: perimeter edges sit on exactly one ring of members, so any-member union IS Excel's drawn box
            }
          b = hasB ? bm : ((cell && cell.s) ? cell.s.b : null);
        } else {
          b = (xmaps.b[si] || {})[ref] || ((cell && cell.s) ? cell.s.b : null);   // v2.7RC4f: per-sheet map from the multi-part walk - no si gate and no cross-sheet ref collision possible by construction
        }
        if (b) {
          var bt = edgeCSS(b.t); if (bt) stl += "border-top:" + bt + ";";
          var brd = edgeCSS(b.r); if (brd) stl += "border-right:" + brd + ";";
          var bb = edgeCSS(b.b); if (bb) stl += "border-bottom:" + bb + ";";
          var bl = edgeCSS(b.l); if (bl) stl += "border-left:" + bl + ";";
        }
        var fm = (xmaps.f[si] || {})[ref];                     // v2.7RC4f: same per-sheet rule as borders above - fonts/fills now resolve for every worksheet part the walker parsed
        if (fm) {
          if (fm.w) stl += "font-weight:bold;";
          if (fm.i) stl += "font-style:italic;";
          var dec = [];
          if (fm.u) dec.push("underline");
          if (fm.st) dec.push("line-through");
          if (dec.length) stl += "text-decoration:" + dec.join(" ") + ";";
          if (fm.sz) stl += "font-size:" + Math.max(6, Math.min(40, Math.round(fm.sz * 10 / 11))) + "px;";   // card grid base is 10px for Excel's default 11pt - the file's own sizes keep their proportions on a compact scale, clamped so a pathological sz can't blow the layout
          var fhex = (fm.col && fm.col.rgb) ? String(fm.col.rgb) : "";
          var ink = /^[0-9a-fA-F]{8}$/.test(fhex) ? ("#" + fhex.slice(2).toLowerCase()) : "";   // explicit file colour normalised to #RRGGBB, "" when the palette is theme/auto/missing
          if (ink && ink !== "#000000") stl += "color:" + ink + ";";   // explicit non-black file ink stays literal on every theme; black or missing palette follows the theme text colour - zero theme sniffing, except where a painted fill below demands the document's own original ink
          var bhex = (fm.bg && fm.bg.rgb) ? String(fm.bg.rgb) : "";
          if (/^[0-9a-fA-F]{8}$/.test(bhex)) {   // v2.7RC4 fill: unlike font ink, a true #000000 background IS painted literally - an author choosing black fill meant it; and on ANY painted fill the document's own original (black) ink stays literal too, so a dark theme's inverted auto-ink can never sit unreadable over a bright fill
            stl += "background-color:#" + bhex.slice(2).toLowerCase() + ";";
            if (!ink || ink === "#000000") stl += "color:#000000;";   // forced default-black literal, exactly what Excel itself renders there on every theme
          }
        }
        out.push("<td" + attrs + (stl ? ' style="' + stl + '"' : "") + ">" + escX(txt) + "</td>");   // spn/attrs resolved up top with the border union - one span lookup per cell, not two
      }
      out.push("</tr>");
    }
      if (maxR < R.e.r || maxC < R.e.c) out.push("<tr><td colspan=\"" + (maxC - R.s.c + 1) + "\">…</td></tr>");   // honest tail like every other capped preview
      return out.join("");
    }                                                      // end xlsSheetTable - renderExcel always paints sheet 1 here; the big-card picker (fillFullContent) re-uses this same closure via __tbXls
    capBlocks(slot, xlsSheetTable(0));   // v2.7RC4e: small card is ALWAYS the plain sheet-1 table - no select ever sits in a drag-to-reorder card where the board's mousedown eats its open gesture (the "locked dropdown" he reported); the picker lives only on the zoomed big card
    slot.__tbXls = { names: wb.SheetNames, sheetHtml: xlsSheetTable };   // v2.7RC4e: hand the zoom view what it needs without re-fetching or re-parsing - a closure stashed as a property on the LIVE source slot; cloneNode strips properties but fillFullContent reads them off srcEl through shared scope
  }
  function capBlocks(slot, html) {                        // ~20 block lines / ~800 chars + hint
    // v2.5.x: kill disallowed <img> refs in the SOURCE before DOM insertion - README.md's
    // "screenshots/..." used to hit :8000 and 404 on every card render; only our own file
    // stream, data: URIs or absolute http(s) may load at all.
    html = String(html).replace(/<img\b[^>]*>/gi,
      (tag) => { const m = /src=["']?([^"' >]+)/i.exec(tag); return (m && /^(?:\/files\/|data:|https?:\/\/)/.test(m[1])) ? tag : ""; });
    slot.innerHTML = html;
    for (const im of slot.querySelectorAll("img"))        // v2.4.1: images embedded in a preview that can't load vanish -
      if (!/^(?:\/files\/|data:|https?:\/\/)/i.test(im.getAttribute("src") || "")) {  // relative paths would hit :8000 and 404 (e.g. README.md
        im.remove();                                       // screenshots) instead of showing a broken box
      } else if (im.complete && !im.naturalWidth) im.remove();
      else im.addEventListener("error", () => im.remove()); // remote/absolute src that fails later is removed too
    if (slot.textContent.length > 800 || slot.children.length > 24)
      slot.appendChild(hint());                           // CSS max-height is the backstop
  }
  async function renderRtf(slot) {                        // v2.5.x: real RTF rendering via rtfjs (libs/rtfjs.global.js - canvas per page)
    try {
      await loadLib("/libs/rtfjs.global.js");             // UMD script tag -> window.RTFRenderer
      var src = await (await fetch(slot.dataset.url)).text();   // .rtf is plain text to a browser fetch
      slot.innerHTML = "";
      var inZoomRtf = !!slot.closest(".tb-zoom-wrap");   /* v2.6rc2 fix: rtf multi-page only inside the zoomed card; small cards keep first page */
      var res = window.RTFRenderer.render(src, slot);    // sync parse->layout->canvas, stacked vertically in the slot
      for (let i = 0; i < res.canvases.length; i++) {
        const cv = res.canvases[i];
        if (!inZoomRtf && i > 0) { cv.remove(); continue; }   /* v2.6rc2 fix: small card - strip every canvas past page 1 (restores original behaviour); big card keeps the whole document */
        cv.style.maxWidth = "100%";
        cv.style.height = "auto";
        if (inZoomRtf) cv.style.width = "100%";   /* v2.6rc2 fix: RTFRenderer.render writes its own INLINE pixel width onto each canvas - that beats the stylesheet's width:100%, so only an inline override of equal rank can stretch a narrow internal page to fill the card */
      }
      if (!res || !res.pageCount) throw new Error("rtfjs produced no pages");
    } catch (e) {
      await renderRtfLegacy(slot);                       // corrupt rtf / lib missing -> v2.3.0 plain-text preview
    }
  }
  async function renderRtfLegacy(slot) {                 // v2.3.0 plain-text backup - kept for rollback
    var src = await (await fetch(slot.dataset.url)).text();
    src = src.replace(/(?:\\'[0-9a-fA-F]{2})+/gi, (m) => {                   // 'hh runs are UTF-8 bytes of one character
      var b = [];
      for (var i = 0; i < m.length; i += 4) b.push(parseInt(m.substr(i + 2, 2), 16));
      try { return new TextDecoder("utf-8", { fatal: false }).decode(new Uint8Array(b)); } catch (e) { return ""; }
    });
    src = src.replace(/\\u(\d+)\s?[?!]/g, (m, d) => String.fromCharCode((parseInt(d) + 0x10000) % 0x10000)); // \uN? unicode escape
    src = src.replace(/\\(?:par|line|sect)\b/g, "\n");                      // paragraph / line breaks survive as newlines
    src = src.replace(/\\(?:[a-zA-Z]+-?\d*|[^\s0-9])\s?/g, " ");           // every control word AND symbol (\fs24 \*, \~, ...) -> space: plain text only
    src = src.replace(/[{}]/g, "");                                          // group braces vanish entirely
    var lines = src.split("\n").map((s) => s.trim()).filter(Boolean).slice(0, 20);   // first ~20 real lines only
    slot.innerHTML = "";
    var pre = document.createElement("pre");              // same capped <pre> as plain text files
    pre.textContent = lines.join("\n") + (lines.length ? "…" : "");
    slot.appendChild(pre);
  }
  async function renderText(slot) {                       // log / ini / conf ... capped <pre>
    var r = await fetch(slot.dataset.url);
    var lines = (await r.text()).split(/\r?\n/).slice(0, 20);   // first ~20 lines only
    slot.innerHTML = "";
    var pre = document.createElement("pre");              // monospace preview of the raw content
    pre.textContent = lines.join("\n") + (lines.length ? "…" : "");
    slot.appendChild(pre);
  }
  function csvParse(text, sep) {                          // v3.2.0rc2: minimal RFC4180-ish parser - quoted fields, "" escape, CRLF; no libs, one pass
    var rows = [], row = [], cur = "", q = false;
    for (var i = 0; i < text.length; i++) {
      var ch = text[i];
      if (q) {
        if (ch === '"') { if (text[i + 1] === '"') { cur += '"'; i++; } else q = false; }
        else cur += ch;
      } else if (ch === '"' && cur === "") q = true;
      else if (ch === sep) { row.push(cur); cur = ""; }
      else if (ch === "\n") { row.push(cur); rows.push(row); row = []; cur = ""; }
      else if (ch !== "\r") cur += ch;
    }
    if (cur !== "" || row.length) { row.push(cur); rows.push(row); }
    return rows;
  }
  function csvSniff(text) {                               // count each candidate over the first 20 lines; most frequent wins, comma > ; > TAB > | on ties; 0 hits = "" (not a grid)
    if (text.charCodeAt(0) === 0xFEFF) text = text.slice(1);   // BOM: a UTF-16 file decoded as UTF-8 would leave 00 00 between bytes and no tab would ever count
    var head = text.split(/\r?\n/).slice(0, 20).join("\n");
    var best = "", bestN = 0;
    [",", ";", "\t", "|"].forEach(function (sep) {
      var n = head.split(sep).length - 1;
      if (n > bestN) { bestN = n; best = sep; }
    });
    return best;
  }
  function csvTable(rows) {                               // the blanket .preview-slot table CSS draws the solid 1px cell borders; the csvgrid class swaps the collapsed outer edge for one fat 2px line (inner stays 1px)
    var out = ["<table class=\"csvgrid\"><tbody>"];
    for (var i = 0; i < rows.length; i++) {
      out.push("<tr>");
      for (var j = 0; j < rows[i].length; j++) out.push("<td>" + rows[i][j].replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;") + "</td>");
      out.push("</tr>");
    }
    out.push("</tbody></table>");
    return out.join("");
  }
  function csvFitCols(rows, budget) {                     // v3.2.0rc2: small-card width fit - 10px mono is ~6px/char, each cell adds 12px padding + 2px borders; keep the left columns that fit the card, return a tail note for the dropped ones (big card re-parses the FULL grid from __tbCsv, this only trims the preview)
    var bw = budget || 380, widths = [], cols = 0;
    for (var i = 0; i < rows.length; i++)
      for (var j = 0; j < rows[i].length; j++)
        widths[j] = Math.max(widths[j] || 0, rows[i][j].length);
    for (var j = 0; j < widths.length; j++) {
      var need = widths[j] * 6 + 14;
      if (cols && bw - need < 0) return { keep: widths.slice(0, j), dropped: widths.length - j };
      bw -= need; cols++;
    }
    return { keep: widths, dropped: 0 };
  }
  async function renderCsv(slot) {                        // v3.2.0rc2: sniff the separator, parse into a real grid table - no separator found degrades to the old capped <pre>
    var buf = await (await fetch(slot.dataset.url)).arrayBuffer();   // v3.2.0rc2: fetch().text() only knows UTF-8, so a UTF-16 file arrives as NUL-mangled garbage - detect the BOM on the raw bytes, decode with the right codec and slice the 2-byte BOM off (it was leaking into the first cell as two junk chars)
    var raw;
    if (buf.byteLength >= 2 && new Uint8Array(buf, 0, 2)[0] === 0xFF && new Uint8Array(buf, 0, 2)[1] === 0xFE) raw = new TextDecoder("utf-16le").decode(buf.slice(2));
    else if (buf.byteLength >= 2 && new Uint8Array(buf, 0, 2)[0] === 0xFE && new Uint8Array(buf, 0, 2)[1] === 0xFF) raw = new TextDecoder("utf-16be").decode(buf.slice(2));
    else raw = new TextDecoder().decode(buf);
    var sep = csvSniff(raw);
    if (!sep) { await renderText(slot); return; }
    var rows = csvParse(raw, sep);
    var fit = csvFitCols(rows, Math.max(200, (slot.clientWidth || 380) - 24));   // v3.2.0rc2: budget = the slot's own measured width minus padding, not a guessed 380 - wide cards keep more columns, narrow ones trim sooner
    var shown = rows.slice(0, 20).map(function (r) { return r.slice(0, fit.keep.length); });
    var html = csvTable(shown);
    var t1 = fit.dropped ? fit.dropped + " more columns" : "", t2 = rows.length > 20 ? (rows.length - 20) + " more rows" : "";   // v3.2.0rc2: one compact tail line BELOW the table (outside the fat border), not two in-table rows
    if (t1 || t2) html += '<div class="csvtail">… ' + (t1 ? (t2 ? t1 + " and " + t2 : t1) : t2) + " - double-click for the full grid</div>";
    slot.__tbCsv = { raw: raw, sep: sep };                // raw+sep stashed on the LIVE source slot - the big card re-parses uncapped through the same contract as __tbXls (cloneNode strips properties, srcEl survives)
    capBlocks(slot, html);
  }
  function renderIframe(slot) {                           // html file: sandbox="allow-scripts" - scripts run in an OPAQUE origin, zero parent escape
    var f = document.createElement("iframe");             // the spliced copy's own dblclick glue postMessages "tb-close" up (the only channel that crosses a sandboxed frame)
    f.sandbox = "allow-scripts";
    /* no srcdoc here at all: an empty one would beat `src` in the render order and show up as text */
    f.scrolling = "no";                              // v2.6rc2: no inner scrollbars on small cards - same trim-only rule as text/archive
    /* v2.6rc2: the preview iframe loads the WRAPPED copy (?preview=1) whose injected user-select:none + dblclick forwarder
       own the in-frame behaviour; plain /files/ downloads keep the raw bytes */
    f.src = slot.dataset.url + (slot.dataset.url.includes("?") ? "&" : "?") + "preview=1";
    slot.appendChild(f);
  }
  function renderEml(slot) {                              // v3.0.0RC6: .eml = server-rendered complete html doc in the SAME iframe contract as html preview
    var f = document.createElement("iframe");             // sandbox="allow-scripts"; the doc's own user-select/tbSel glue rides along (route injects it)
    f.sandbox = "allow-scripts";
    f.scrolling = "no";                                    // no inner scrollbars on small cards - same trim-only rule as text/html
    f.src = slot.dataset.url + (slot.dataset.url.includes("?") ? "&" : "?") + "eml=1";
    slot.appendChild(f);
  }
  function renderMedia(slot) {                            // video / audio: native inline playback
    /* v2.4.x: the old test only matched names containing the literal word "video." - every other .mp4
       (e.g. my_movie.mp4) became an <audio> element and stayed silent; decide by real extension now.
       v3.0.0RC1: m4v/mov joined the video set, and every element carries an onerror line - a codec the
       browser can't decode (hevc mov, exotic aac) degrades to one honest note instead of a dead player */
    var n = ((slot.dataset.url || "").split("/").pop() || "").toLowerCase();
    var isVid = /\.(mp4|webm|m4v|mov)$/.test(n);
    var el = document.createElement(isVid ? "video" : "audio");
    if (isVid) el.setAttribute("playsinline", "");        // iOS Safari refuses fullscreen-locked inline playback without it
    el.onerror = function () {                            // fired on container OR codec failure - one honest line, download link below stays untouched
      if (slot.__tbMediaDead) return;                     // already degraded once
      slot.__tbMediaDead = true;
      slot.textContent = "(not playable in this browser - download below)";
    };
    /* v3.0.0RC1: the #t=0.001 media fragment makes the browser decode + PAINT the first frame right away -
       preload=metadata alone leaves a black box until play is pressed, so the small card now shows a real
       poster frame + controls with no extra request (harmless on the big card too, which reuses this src) */
    el.src = slot.dataset.url + (slot.dataset.url.includes("#") ? "" : "#t=0.001");
    el.controls = true;                                   // play/pause, seek, volume - built in
    el.preload = "metadata";
    /* v3.0.0RC5: one metadata line ABOVE the player (codec/resolution/bitrate or sample-rate/channels/bitrate) -
       the same ?mediainfo=1 route the stage-2 containers use, now also answering native media. Pure decoration:
       a failed or empty fetch just leaves no line, the player is already appended and untouched */
    var meta = document.createElement("div");
    meta.className = "tb-media-meta";   // v3.0.0RC5: styling lives in the one shared CSS rule, same look as the stage-2 container line
    slot.appendChild(el);
    slot.insertBefore(meta, el);   // meta above the player; el must be a child first or insertBefore throws
    tbMediaMeta(slot, meta);
  }
  function tbMediaMeta(slot, meta) {              // v3.0.0RC5: one shared facts-line fetch for every media card - empty answer (e.g. config "mediainfo": 0) just leaves no line
    fetch(slot.dataset.url + "?mediainfo=1")
      .then(function (r) { return r.ok ? r.text() : ""; })
      .then(function (t) { t = (t || "").trim(); if (t) meta.textContent = t; })
      .catch(function () {});
  }
  async function renderMediaInfo(slot) {                  // v3.0.0RC1 stage 2: .avi/.mkv/.mka/.wma/.mpg/.mpeg - browsers can't play these inline, so the card shows one server-generated metadata line (lazy pymediainfo) instead of a dead player
    slot.innerHTML = "";
    var meta = document.createElement("div");
    meta.className = "tb-media-meta";
    var pre = document.createElement("pre");
    pre.textContent = "";
    slot.appendChild(meta);
    slot.appendChild(pre);
    tbMediaMeta(slot, meta);
    tbMediaTranscode(slot);   // v3.0.0RC2: EVERY card probes now - the small card upgrades from metadata line to a real player (first frame + controls) as soon as the webm exists; the probe is a 1-byte Range so a cached transcode costs nothing and no-ffmpeg falls back to the line silently
  }
  function tbMediaTranscode(slot) {                // v3.0.0RC1 stage 3: player upgrade - /media/ returns 200 webm when a transcode exists (or one is produced on the spot), 503 while an encode runs, 404 = no ffmpeg and the metadata line + download below stay as-is. v3.0.0RC2: the encode moved to a server-side thread, so 503 becomes a patient poll (every 5s, up to ~24min) instead of one retry - a 90-minute movie just takes a while, the note says so
    var base = slot.dataset.url.replace("/files/", "/media/");
    var note = document.createElement("div");
    note.className = "preview-more";
    note.textContent = "checking for a playable transcode…";
    slot.appendChild(note);
    var tries = 0, warned = false, netTries = 0;
    (function probe() {
      fetch(base, { method: "GET", headers: { Range: "bytes=0-0" } }).then(function(r) {   // 1-byte Range: cheap existence check even mid-download
        if (r.ok) {
          var v = document.createElement("video");
          v.src = base + "#t=0.001"; v.controls = true; v.playsinline = true; v.preload = "metadata";   // v3.0.0RC2: same first-frame fragment as the native players - poster frame paints without pressing play
          v.style.cssText = "display:block;width:100%;margin-top:6px";
          v.onerror = function() { v.remove(); note.textContent = "not playable in this browser - download below"; };
          slot.appendChild(v); note.remove();
        } else if (r.status === 503 && ++tries <= 288) {
          if (tries === 2) { warned = true; note.textContent = "transcoding in progress - the player appears when ready…"; }
          setTimeout(probe, 5000);
        } else {
          if (warned) note.textContent = "transcode not ready - download below"; else note.remove();
        }
      }).catch(function() {   // v3.0.0RC2: a transient network blip must not kill the note permanently (it used to remove() on the first catch) - retry a few times, then degrade like the 404 path
        if (++netTries <= 3) setTimeout(probe, 5000);
        else if (warned) note.textContent = "transcode not ready - download below";
        else note.remove();
      });
    })();
  }
  window.__tbMediaTranscode = tbMediaTranscode;   // bridge to the zoom scope's fillFullContent - same pattern as __tbZoomRender, the clone's <pre> line survives cloneNode so only the probe is re-armed there
  function renderGdiPreview(slot, t) {              // v2.4.x: .wmf / .ico / .exe -> server-side GDI+ raster (cached)
    var im = document.createElement("img");
    im.style.cssText = (t === "wmf")                                   // big metafiles fill the card
      ? "width:100%;height:auto;display:block;background:#fff;border-radius:4px"
      : "max-width:100%;display:block;margin:0 auto;background:#fff";  // icons: native size, centered - no stretch
    if (t !== "wmf") im.onload = function () {            /* v3.0.0RC5: ico/exe/icl -> 2x, but only when the 2x box still fits INSIDE the card (user rule: 2x is for icons whose doubled size is smaller than the card) - a 256px source on a small card would otherwise be clamped by maxWidth into a squashed aspect; big-card zoom re-renders with the much larger card box so the same icons get their 2x there */
      var w = im.naturalWidth, h = im.naturalHeight;
      if (w > 0) {
        var card = slot.closest(".tilt") || slot.parentElement;
        var cw = card ? card.clientWidth : 0, ch = card ? card.clientHeight : 0;
        var k = (cw && ch && w * 2 <= cw && h * 2 <= ch) ? 2 : 1;
        im.style.width = (w * k) + "px"; im.style.height = (h * k) + "px"; im.style.maxWidth = "100%";
      }
    };
    im.onerror = () => { slot.textContent = "preview unavailable - download below"; };
    im.src = "/" + t + "/" + unescape(encodeURIComponent(slot.dataset.url.slice("/files/".length)));
    /* v3.0.0RC5: meta line ABOVE the GDI+ raster (exe/dll PE VERSIONINFO, ico, wmf) - inserted before the img so it sits between username and content, same order as renderRastPreview; fail-soft, no line on empty */
    var meta = document.createElement("div");
    meta.className = "tb-media-meta";
    slot.appendChild(meta);
    slot.appendChild(im);
    fetch(slot.dataset.url + "?mediainfo=1")
      .then(function (r) { return r.ok ? r.text() : ""; })
      .then(function (t2) { t2 = (t2 || "").trim(); if (t2) meta.textContent = t2; })
      .catch(function () {});
  }
  function renderRastPreview(slot) {                // v2.8rc1: .psd/.tif(f)/.tga/.pcx -> server-side Pillow raster (cached PNG)
    /* v3.0.0RC5: one metadata line ABOVE the raster (.raw/.fits/.psd/.tiff/.tga/.pcx ride this path, not the is_image one) -
       same ?mediainfo=1 contract and same .tb-media-meta class as the media + picture lines; fail-soft, no line on empty */
    var meta = document.createElement("div");
    meta.className = "tb-media-meta";
    slot.appendChild(meta);
    var im = document.createElement("img");
    im.style.cssText = "max-width:100%;height:auto;display:block;margin:0 auto;background:#fff;border-radius:4px";
    /* v2.8rc1: a 2nd failure must not rewrite the slot - the big-card re-render runs in parallel with this small one and both share the same dataset.url; the onerror line is already there */
    im.onerror = () => { if (slot.querySelector("img") === im) slot.textContent = "preview unavailable - download below"; };
    im.src = "/" + slot.dataset.type + "/" + unescape(encodeURIComponent(slot.dataset.url.slice("/files/".length)));
    slot.appendChild(im);
    fetch(slot.dataset.url + "?mediainfo=1")
      .then(function (r) { return r.ok ? r.text() : ""; })
      .then(function (t) { t = (t || "").trim(); if (t) meta.textContent = t; })
      .catch(function () {});
  }
  /* v2.8rc1: live DXF viewers must be destroyed when their card is re-rendered or the zoom closes, otherwise every open leaks a WebGL context (Chrome caps active contexts and the next drawing silently dies) */
  var dxfLive = [];
  async function renderDxf(slot) {                 // v2.8rc1: vendored dxf-viewer bundle - one ESM file in libs/ with three.js inside, zero network / zero pip
    slot.textContent = "";
    for (var i = dxfLive.length - 1; i >= 0; i--)   // a re-render of this exact slot destroys its old viewer first
      if (dxfLive[i].el === slot) { try { dxfLive[i].viewer.Destroy(); } catch (_) {} dxfLive.splice(i, 1); }
    var mod = await import("/libs/dxf-viewer.min.mjs");   // module cache - loaded once per page regardless of card count
    var inZoom = !!(slot.closest && slot.closest(".tb-zoom-wrap"));   // same idiom as renderPdf: the big card renders full-size, everything else stays miniature
    var box = document.createElement("div");
    box.style.cssText = "width:100%;height:" + (inZoom ? "76vh" : "235px") + ";background:#fff;border-radius:4px;overflow:hidden";
    slot.appendChild(box);
    var viewer = new mod.DxfViewer(box, { autoResize: true });   // the library creates its own canvas inside the box and tracks its size
    dxfLive.push({ el: slot, viewer: viewer });
    slot.__tbDxfDestroy = function () { try { viewer.Destroy(); } catch (_) {} };   // v2.8rc1: the zoom close() reads this DOM-node stash - a self-contained closure needs no cross-IIFE reference
    await viewer.Load({ url: slot.dataset.url });                // no workerFactory on purpose - main-thread parse, no separate worker file to serve
    try {                                                        // fit the drawing into view once loaded; a missing/odd Bounds shape degrades to the library's default framing instead of killing the card
      var b = viewer.GetBounds();
      if (b && b.min && b.max) viewer.FitView(b.min.x, b.max.x, b.min.y, b.max.y);
    } catch (_) {}
  }
  function hint() {
    var h = document.createElement("div");
    h.className = "preview-more";
    h.textContent = "… open the file for full content";
    return h;
  }
  async function renderArchive(slot) {                   // v2.5: ask server for the tree listing -> capped <pre>
    var r = await fetch(slot.dataset.url + "?list=1");   // like plain text: first ~20 lines, smaller font
    if (!r.ok) throw new Error("listing HTTP " + r.status);
    var lines = (await r.text()).split(/\r?\n/).slice(0, 20);
    slot.innerHTML = "";
    /* v3.0.0RC5: one info line ABOVE the tree (files count | raw -> compressed % | method, per format best-effort) -
       same ?mediainfo=1 contract and same .tb-media-meta class as the media/picture lines; fail-soft, no line on empty */
    var meta = document.createElement("div");
    meta.className = "tb-media-meta";
    slot.appendChild(meta);
    var pre = document.createElement("pre");
    pre.textContent = lines.join("\n") + (lines.length ? "…" : "");
    slot.appendChild(pre);
    fetch(slot.dataset.url + "?mediainfo=1")
      .then(function (r) { return r.ok ? r.text() : ""; })
      .then(function (t) { t = (t || "").trim(); if (t) meta.textContent = t; })
      .catch(function () {});
  }
  async function renderOfficeText(slot) {                // v2.7RC1 tier A: .pptx/.odt/.ods/.odp - a server-generated FORMATTED fragment
    var r = await fetch(slot.dataset.url + (slot.dataset.url.includes("?") ? "&" : "?") + "office=1");   // not a line list anymore: positioned slide boxes + proportional cqw-sized spans; the row cap (one block per slide for pptx) is applied server-side (full=0 default)
    if (!r.ok) throw new Error("listing HTTP " + r.status);
    slot.innerHTML = "";
    var d = document.createElement("div");
    d.className = "officerich";
    d.innerHTML = await r.text();   // server-escaped fragment - safe by construction, same trust boundary as every other preview render here
    slot.appendChild(d);
  }
  async function render(slot) {                           // dispatch on data-type, fail soft
    try {
      var t = slot.dataset.type;
      if (t === "pdf") await renderPdf(slot);
      else if (t === "office") await renderHtmlDoc(slot);
      else if (t === "markdown") await renderMarkdown(slot);
      else if (t === "excel") await renderExcel(slot);
      else if (t === "rtf") await renderRtf(slot);
      else if (t === "wmf" || t === "ico" || t === "exe" || t === "icl") renderGdiPreview(slot, t);
      else if (t === "psd" || t === "tiff" || t === "tga" || t === "pcx" || t === "raw" || t === "fits") renderRastPreview(slot);   // v2.8rc1+rc2: Pillow-rasterised bitmaps, camera RAW via lazy rawpy, and uncompressed FITS through the stdlib reader - one shared cached-PNG contract for all of them
      else if (t === "office_text") await renderOfficeText(slot);   // v2.7RC1: pptx + ODF text extract
      else if (t === "text") await renderText(slot);
      else if (t === "csv") await renderCsv(slot);   // v3.2.0rc2: separator-sniffed grid table
      else if (t === "code") await renderCode(slot);   // v2.7RC6: Prism-highlighted source family
      else if (t === "html") renderIframe(slot);
      else if (t === "eml") renderEml(slot);   // v3.0.0RC6: pretty mail view - same iframe contract, ?eml=1 route
      else if (t === "media") renderMedia(slot);
      else if (t === "mediainfo") await renderMediaInfo(slot);   // v3.0.0RC1 stage 2: browser-unplayable containers - metadata line, big card offers ffmpeg
      else if (t === "dxf") await renderDxf(slot);           // v2.8rc1: vendored dxf-viewer canvas drawing
      else if (t === "archive") await renderArchive(slot);   // v2.5: server-generated listing
    } catch (e) {                                         // one broken file must not kill the page
      console.warn("preview failed:", slot.dataset.url, e);
      slot.textContent = "(preview unavailable - download below)";
    }
  }
  function tbFillMeta(el) {   // v3.0.0RC6: one facts line fetch - empty text = no line, fail-soft; also used by the live-post re-render (window.tbFillMeta)
    fetch(el.dataset.metaUrl + "?mediainfo=1")
      .then(function (r) { return r.ok ? r.text() : ""; })
      .then(function (t) { t = (t || "").trim(); if (t) el.textContent = t; })
      .catch(function () {});
  }
  window.tbFillMeta = tbFillMeta;
  function boot() {
    for (var d = dxfLive.length - 1; d >= 0; d--) { try { dxfLive[d].viewer.Destroy(); } catch (_) {} }   // v2.8rc1: the board swap wiped every small-card canvas - free their WebGL contexts before re-rendering
    dxfLive.length = 0;
    var slots = document.querySelectorAll(".preview-slot");
    for (var i = 0; i < slots.length; i++) render(slots[i]);   // every card, no hover needed
    var metas = document.querySelectorAll(".tb-media-meta[data-meta-url]");   // v3.0.0RC6: degraded (file_preview:0) cards - fill the facts line the server left empty
    for (var j = 0; j < metas.length; j++) tbFillMeta(metas[j]);
  }
  // v2.6rc2: the zoom viewer re-renders canvas-based previews into its clone - expose exactly that, nothing more
  window.__tbZoomRender = { pdf: renderPdf, rtf: renderRtf, dxf: renderDxf };   // v2.8rc1: DXF re-renders full-size in the big card through the same canvas bri
  window.__tbCsvRender = { parse: csvParse, sniff: csvSniff, table: csvTable };  // v3.2.0rc2 fix: the zoom IIFE's csv branch cannot see this IIFE's csv parsers (same wall that once broke renderExcel) - bridge them out so the big card re-parses the FULL grid instead of fail-softing to the capped clonedge
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
  // v2.4.x: the live-update/search render() below replaces #board wholesale, so any
  // previews filled by boot() would be wiped - every board swap re-invokes this.
  window.tbRebootPreviews = boot;
})();
</script>
<style id="settingsStyles">
/* v2.1.4: hold the page invisible until /style.css has loaded and applied (see tb-loaded flag in
   <head>) - no more plain unstyled text + bare pictures for a moment on every full-page reload */
body { visibility: hidden; }
html.tb-loaded body { visibility: visible; }
#settingsIcon { position: fixed; top: 12px; right: 14px; z-index: 60; width: 42px; height: 42px;
  border-radius: 50%; border: none; cursor: pointer; font-size: 22px; line-height: 1;
  background: var(--panel, #fff); color: var(--ink, #333); box-shadow: 0 2px 8px rgba(0,0,0,.25); }
#settingsIcon:hover { transform: rotate(45deg); transition: transform .2s; }
/* v1.14.0: search toggle + bar - theme-aware through the same variables as #settingsIcon */
#searchIcon { position: fixed; top: 12px; right: 66px; z-index: 60; width: 42px; height: 42px;
  border-radius: 50%; border: none; cursor: pointer; font-size: 20px; line-height: 1;
  background: var(--panel, #fff); color: var(--ink, #333); box-shadow: 0 2px 8px rgba(0,0,0,.25); }
#searchIcon:hover { transform: scale(1.12); transition: transform .15s; }
#searchInput { position: fixed; top: 8px; left: 0; z-index: 61;
  width: 300px; height: 42px; line-height: 40px; box-sizing: border-box; outline: none; }
/* its padding / font / border / background come from each theme's textarea#message
   rule (shared selector), so the search bar looks exactly like the composer text box */
#settingsBox { position: fixed; top: 0; left: 0; right: 0; z-index: 50; display: flex; gap: 18px;
  align-items: center; padding: 14px 70px 14px 20px; background: var(--panel, #fff);
  color: var(--ink, #333); box-shadow: 0 4px 16px rgba(0,0,0,.3); }
#settingsBox .row { display: flex; align-items: center; gap: 8px; }
#settingsBox label { font-weight: 700; white-space: nowrap; }
#settingsBox input, #settingsBox select { padding: 6px 10px; border-radius: 8px;
  border: 1px solid var(--line, #ccc); background: var(--field, #fff); color: inherit; font-size: 14px; }
#settingsBox input[type="checkbox"] { padding: 0; width: 17px; height: 17px; accent-color: var(--accent, #4a7cff); cursor: pointer; }  /* v3.2.0rc3: the Rotation checkbox - keep it a compact square, not a full-width text field */
/* v3.2.0rc4: gear-open toast - was #settingsBox .hint, now a short-lived bubble under the gear that fades itself out */
#settingsHint { position: fixed; top: 60px; right: 14px; z-index: 60; max-width: 260px;
  padding: 8px 12px; border-radius: 10px; font-size: 12px; line-height: 1.4;
  background: var(--panel, #fff); color: var(--ink, #333); box-shadow: 0 2px 8px rgba(0,0,0,.25);
  animation: settingsHintIn .25s ease-out; }
#settingsHint.hidden { display: none; }
#settingsHint.fade { animation: settingsHintOut .4s ease-in forwards; }
@keyframes settingsHintIn { from { opacity: 0; transform: translateY(-6px); } to { opacity: 1; transform: none; } }
@keyframes settingsHintOut { to { opacity: 0; transform: translateY(-6px); } }
.hidden { display: none !important; }
/* attachment affordances shared by every theme (visuals live in the stylesheets) */
button#attachBtn { flex: none; padding: 8px 10px; border-radius: 8px; cursor: pointer; font-size: 19px;
  border: 1px solid var(--line, #ccc); background: var(--field, #fff); color: inherit; }  /* v3.0.0RC7: 16 -> 19px (+~19%) - the thin paperclip glyph was barely visible between smiley and Post */
button#attachBtn:hover { transform: scale(1.12); transition: transform .15s; }
.msg-wrap { position: relative; display: block; flex: 1; min-width: 0; }
/* v1.17.x: every composer child gets one exact line height, so the text box,
   search bar and all buttons sit flush on every theme (PC + mobile). The
   auto-grow inline style still wins when the user types a new line */
textarea#message { width: 100%; box-sizing: border-box; min-height: 42px; }
button#emojiBtn, button#attachBtn, button#post { height: 42px; }
/* v1.19.x: pending attachments live INSIDE the text box - a right-anchored row of
   chips in its top-right corner, completely outside the composer flex flow (so smiley
   and paperclip buttons keep their normal single gap). Chips fill right-to-left; when
   they run out of room they wrap to a second line inside the box and fitChips() grows
   the textarea until every chip + one text line stay visible. Each clip keeps its own
   tiny ✕ (fades in on hover) that removes just that file, plus the v1.10.x pop-in +
   glow - currentColor paints each chip in the theme's vivid accent */
#pendingChips { position: absolute; top: 6px; right: 8px; z-index: 2;
  max-width: calc(100% - 16px); display: flex; flex-direction: row-reverse;
  align-items: center; gap: 6px; flex-wrap: wrap; }
.chip { position: relative; display: inline-flex;
  align-items: center; justify-content: center; width: 24px; height: 24px; cursor: default;
  color: var(--line, #9aa7b5);
  animation: chipPop .3s cubic-bezier(.34,1.56,.64,1); transition: transform .18s ease-out, filter .18s ease-out; }
.chip:hover { transform: scale(1.25) rotate(-8deg);
  filter: drop-shadow(0 0 5px currentColor) drop-shadow(0 0 12px currentColor); transition-delay: .4s; }
@keyframes chipPop { from { opacity: 0; transform: scale(.3); } to { opacity: 1; transform: none; } }
/* the ✕ sits just left of its clip and only becomes visible while hovering it or the chip */
.chip-x { position: absolute; right: 26px; top: 50%; transform: translateY(-50%);
  width: 18px; height: 18px;
  padding: 0; border: none; border-radius: 50%; background: transparent; color: inherit;
  font-size: 12px; line-height: 1; cursor: pointer; opacity: 0; transition: opacity .15s, transform .15s; }
.chip:hover .chip-x, .chip-x:hover { opacity: .9; }
.chip-x:hover { transform: translateY(-50%) scale(1.3); }
/* upload progress (v1.16.x): a semi-transparent fill painted over the text box
   while the paperclip path is sending - typed text stays readable underneath,
   label with filename + x / y MB sits on the left edge; structure here, any theme can restyle */
#uploadProg { position: absolute; inset: 0; z-index: 2; pointer-events: none; overflow: hidden; }
#uploadFill { position: absolute; top: 0; bottom: 0; left: 0; width: 0%;
  background: rgba(56,139,253,.40); transition: width .15s ease-out; }
#uploadLabel { position: absolute; top: 6px; right: 8px; z-index: 3; font-size: 12px;
  line-height: 1.4; color: #fff; background: rgba(0,0,0,.55); border-radius: 6px;
  padding: 2px 8px; max-width: calc(100% - 16px);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tilt { display: flex; flex-direction: column; gap: 8px; align-items: flex-start; }
.tilt .text { white-space: pre-wrap; overflow-wrap: anywhere; }
.tilt img.preview { max-width: 100%; border-radius: 6px; }
.tilt a.download { text-decoration: none; font-size: 14px; opacity: .85; }
/* picture download icon (v1.5.3) - structure here, theme visuals in the stylesheets */
.attach-img { position: relative; display: inline-block; line-height: 0; }
.attach-img .dl { position: absolute; right: 6px; bottom: 6px; opacity: 0; transition: opacity .15s;
  text-decoration: none; font-size: 14px; line-height: 1; padding: 3px 7px; border-radius: 6px; }
.attach-img:hover .dl, .attach-img:focus-within .dl { opacity: 1; }
/* tilt rating (v1.23.0) - a small always-visible row just left of the
   delete cross; counts are shared content so they never hide on hover-out.
   Structure here, theme visuals in the stylesheets. */
.rate { position: absolute; top: 4px; right: 36px; z-index: 2; display: flex; gap: 1px; }
.rate-btn { border: none; background: transparent; cursor: pointer; font-size: 13px;
  line-height: 1; padding: 3px 4px; border-radius: 8px; opacity: .55;
  transition: opacity .15s, transform .15s; }
.rate-btn:hover { opacity: 1; transform: scale(1.2); }
.rate-btn b { font-size: 9px; font-weight: 700; margin-left: 1px; vertical-align: top; }
.rate-btn.rated { opacity: .3; pointer-events: none; }  /* this visitor already voted */
/* tilt delete (v1.5.4) - structure here, theme visuals in the stylesheets */
.tilt { position: relative; transition: transform .15s ease; }  /* v1.8.0: hover zoom */
.tilt .del { position: absolute; top: 6px; right: 8px; z-index: 2; width: 22px; height: 22px;
  border-radius: 50%; border: none; cursor: pointer; font-size: 12px; line-height: 1;
  opacity: 0; transition: opacity .15s, transform .15s; }
.tilt:hover .del, .tilt:focus-within .del { opacity: .8; }
.tilt .del:hover { opacity: 1; transform: scale(1.2); }
/* v1.9.x: pager arrows form two triplets (⏮ ◀◀ ◀ … ▶ ▶▶ ⏭) around the page
   info - one flex group per side with a full-character inner gap, and
   space-between on .pager distributes only between the three top-level items.
   Each arrow is a fixed-height box centred by line-height alone: no baseline,
   so fonts that draw media glyphs or squashed triangles slightly off-centre
   can't shift one icon up/down relative to its neighbours */
/* the icon ink now sits ~2px below its anchor-box centre (desktop squash +
   translateY tweak), so optically-centre the middle page text by moving it
   3px down - user instruction, all themes inherit this */
.pager-info { transform: translateY(3px); }
.pager-group { display: inline-flex; align-items: center; gap: 2em; }
.arrow { box-sizing: border-box; height: 42px; line-height: 40px; font-family: "Segoe UI Symbol", "Cascadia Code", "Noto Sans Symbols 2", monospace; }
/* v1.17.x: flat labels - arrow glyphs are squashed (same width, same box size,
   no per-glyph nudges) and kept on the inner span so theme hover transforms
   on the anchor stay intact. First/last-page glyphs use .g; the step arrows
   (.gs) and jump-5 triangles read a touch taller than them at desktop 34px,
   so they get one extra notch of squash (~85 percent of their current height).
   The mobile block below restores the uniform phone look. */
/* every inner glyph span gets the SAME fixed box (42px = .arrow height) so all
   four glyph kinds share one baseline and one vertical centre BEFORE squashing;
   scaleY then shrinks each around that common centre -> equal centres, no drift.
   Ink heights measured from the actually-rendering font (Segoe UI Symbol):
   U+25C0/25B6 = 126px @160px font (0.787em), U+23EE/23ED = 100px (0.625em).
   .g stays at the original uniform squash (.7) - first/last icons are NOT
   touched; .gs and jump-5 halves get .6 so their ink lands at ~85% of the
   working-state triangle height while pg-end keeps its exact old size. */
.arrow .g, .arrow .gs { display: inline-block; height: 42px; line-height: 42px;
  transform-origin: center; }
.arrow .g { transform: scaleY(.7); }
/* user tweak 2026-11-09: step + jump-5 icons sit 2px lower and at 95% of the
   previous squash (0.6 -> 0.57); first/last icons (.g) remain untouched */
.arrow .gs { transform: translateY(2px) scaleY(.57); }
/* v1.9.x: tilt cards rotate up to ~3deg around their centre, so a wide bottom row
   spills visually below the grid box - keep the bottom pager clear of it */
#board { margin-bottom: 22px; }
/* v1.9.x: pager arrows are Unicode media glyphs (⏮ U+23EE, ◀ U+25C0,
   ▶ U+25B6, ⏭ U+23ED) - no CSS bar box and no letter-spacing tricks left;
   each arrow is one self-contained symbol so it renders identically in
   every theme. The two jump-5 arrows are a tight pair of full-height,
   half-WIDTH triangles that tile to exactly one triangle's width in ANY font:
   each .half is a narrow clipping window and an inner span squashes its glyph
   with scaleX(.5) from the left edge. Spacing is user-verified (v1.9.x
   iteration): W = .45em windows with a -.1em pull give 0.35em pitch per
   triangle - tighter reads as triangles sitting on each other, looser leaves
   a visible gap, so this pitch stays as-is across all themes. */
.arrow .half { display: inline-block; width: .45em; margin-right: -.1em; overflow: hidden; }
.arrow .half > span { display: inline-block; height: 42px; line-height: 42px;
  transform: translateY(2px) scaleX(.5) scaleY(.57); transform-origin: left center; }
/* tilt hover zoom (v1.8.0) - same :hover event as the delete cross; keeps each card's rotation */
.tilt:hover, .tilt:focus-within { transform: rotate(var(--tilt)) scale(1.04); z-index: 3; }
/* emoji picker (v1.5.5) - constant black glyph color in every style (v2.1.3): monochrome
   text-presentation symbols must never inherit a theme's light/dark ink and vanish on the panel */
.composer { position: relative; }
button#emojiBtn { flex: none; padding: 8px 10px; border-radius: 8px; cursor: pointer; font-size: 16px;
  border: 1px solid var(--line, #ccc); background: var(--field, #fff); color: inherit; }
button#emojiBtn:hover { transform: scale(1.12) rotate(-8deg); transition: transform .15s; }
#emojiPicker { position: absolute; left: 0; top: calc(100% + 8px); z-index: 40; width: min(92vw, 360px);
  max-height: 280px; overflow-y: auto; padding: 10px; border-radius: 12px;
  background: var(--panel, #fff); color: #000; border: 1px solid var(--line, #ccc);
  box-shadow: 0 8px 24px rgba(0,0,0,.3); display: grid; gap: 2px;
  grid-template-columns: repeat(auto-fill, minmax(36px, 1fr)); }
#emojiPicker button { font-size: 20px; line-height: 1; padding: 5px 2px; border: none; background: transparent;
  color: #000; cursor: pointer; border-radius: 8px; }
#emojiPicker button:hover { transform: scale(1.3); background: rgba(127,127,127,.15); transition: transform .1s; }
@keyframes emojiPopIn { from { opacity: 0; transform: translateY(-6px) scale(.94); } to { opacity: 1; transform: none; } }
#emojiPicker:not(.hidden) { animation: emojiPopIn .18s ease-out; }
/* optional flourish: a posted tilt carrying an emoji wiggles once */
@keyframes tiltWiggle {
  25% { transform: rotate(calc(var(--tilt, 0deg) + 4deg)) scale(1.06); }
  60% { transform: rotate(calc(var(--tilt, 0deg) - 3deg)); }
}
.tilt.has-emoji { animation: tiltWiggle .5s ease-in-out; }
#confirmOverlay { position: fixed; inset: 0; z-index: 70; display: flex;
  align-items: center; justify-content: center; background: rgba(0, 0, 0, .45); }
#confirmOverlay.hidden { display: none !important; }
.dialog { max-width: min(92vw, 380px); padding: 18px 22px; border-radius: 12px;
  background: var(--panel, #fff); color: var(--ink, #333);
  box-shadow: 0 10px 40px rgba(0, 0, 0, .4); font-size: 15px; }
.dialog p { margin: 0 0 16px; overflow-wrap: anywhere; }
.dialog .btns { display: flex; gap: 10px; justify-content: flex-end; }
.dialog button { padding: 7px 18px; border-radius: 8px; cursor: pointer;
  font-size: 14px; font-weight: 600; border: 1px solid var(--line, #999);
  background: var(--field, #fff); color: inherit; }
#loginOverlay { position: fixed; inset: 0; z-index: 70; display: flex;
  align-items: center; justify-content: center; background: rgba(0, 0, 0, .45); }
#loginOverlay.hidden { display: none !important; }
#loginPass { width: 100%; box-sizing: border-box; padding: 8px 12px; margin-bottom: 6px;
  border-radius: 8px; border: 1px solid var(--line, #999); background: var(--field, #fff);
  color: inherit; font-size: 14px; }
#loginGo { width: 100%; margin-top: 6px; }
#delNo:hover { opacity: .75; }
/* v3.2.0rc4: first-visit welcome dialog - reuses the .dialog anatomy; rows mirror the
   settings box, the tour flashes one row at a time, and the close animation shrinks the
   dialog into the fixed gear button (top 12px, right 14px) before the settings save+reload. */
#welcomeOverlay { position: fixed; inset: 0; z-index: 80; display: flex;
  align-items: center; justify-content: center; background: rgba(0, 0, 0, .45); }
#welcomeOverlay.hidden { display: none !important; }
#welcomeDialog { width: min(360px, 90vw); transition: none; }
#welcomeDialog .row { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
#welcomeDialog .row label { flex: 0 0 68px; font-size: 13px; }
#welcomeDialog .row input, #welcomeDialog .row select { flex: 1; min-width: 0; box-sizing: border-box;
  padding: 6px 10px; border-radius: 8px; border: 1px solid var(--line, #999);
  background: var(--field, #fff); color: inherit; font-size: 14px; }
#welcomeDialog .row input[type="checkbox"] { flex: 0 0 auto; width: 17px; height: 17px; }
#welcomeDialog .row.wc-flash { animation: wcFlash 1.1s ease-in-out infinite; border-radius: 8px; }
@keyframes wcFlash {
  0%, 100% { box-shadow: 0 0 0 0 rgba(255, 200, 0, 0); background: transparent; }
  50% { box-shadow: 0 0 0 4px rgba(255, 200, 0, .55); background: rgba(255, 200, 0, .12); } }
/* v3.2.0rc4: hint bubble + connector line + login-step flash (colors set per step in JS) */
#welcomeHint { border: 2px solid transparent; border-radius: 10px; padding: 8px 12px; margin-bottom: 22px;
  color: #fff; text-shadow: 0 1px 1px rgba(0,0,0,.35); transition: background .25s, border-color .25s; }
#wcLink { position: absolute; display: none; pointer-events: none; z-index: 1; border-radius: 2px; }
#welcomeDialog.wc-flash-btns #wcBtns { animation: wcFlash 1.1s ease-in-out infinite; border-radius: 8px; }
/* v3.2.0rc4: rows gated by the current step (not fillable yet) are dimmed */
#welcomeDialog .row.wc-locked label { opacity: .45; }
#welcomeDialog .row.wc-locked input, #welcomeDialog .row.wc-locked select { opacity: .5; }
/* v3.2.0rc4: after the dialog flies into the gear, the gear itself flashes 3x so the
   visitor knows where the settings went. */
#settingsIcon.wc-gear-flash { animation: wcGearFlash .9s ease-in-out 3; }
@keyframes wcGearFlash {
  0%, 100% { box-shadow: 0 2px 8px rgba(0,0,0,.25); transform: scale(1); }
  50% { box-shadow: 0 0 0 6px rgba(255, 200, 0, .6); transform: scale(1.18); } }
#welcomeDialog.wc-min { transform-origin: top right; animation: wcMin .38s ease-in forwards; }
@keyframes wcMin {
  to { transform: translate(42vw, -42vh) scale(.06); opacity: .2; } }
#welcomeOverlay.wc-min-out { animation: wcFade .38s ease-in forwards; }
@keyframes wcFade { to { opacity: 0; } }
/* v2.1.x: screen-reader-only helper (login form's hidden username field) */
.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
  overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
/* v1.17.0: the jump-5 arrows are two inline spans - without nowrap a narrow box
   wraps them onto two lines (the "falling apart" seen on phones). Desktop never
   wrapped because it fits, so this changes nothing visually there */
.arrow { white-space: nowrap; }
/* v1.17.0 mobile layout (~<=700px): the fixed top icons and the one-row settings
   box were built for wide screens - on a phone they crowd the page and the four
   controls overflow, so the user can't reach/save them all. Everything below is
   media-scoped; desktop rules above are untouched.
   1) both round buttons shrink from 42px to 30px (glyphs scale with the font)
      and move in toward the edges;
   2) #settingsBox stacks its rows vertically so Name / Style / Rows / Columns
      each get a full line - all four reachable at ~360px width. The right padding
      no longer reserves room for two fixed icons sitting inside it.
   3) pager: the user-verified icon shapes stay, only sizes drop one step
      (font 34 -> 22px, box 42 -> 28px). .arrow's inline height/line-height pair
      is kept in lockstep so glyphs stay centred exactly as on desktop. The
      2em inner gaps between triplets halve to 1em so all six icons plus the
      page info fit one line at 375px; the whole bar also gets a little smaller */
@media (max-width: 700px) {
  #settingsIcon, #searchIcon { top: 8px; width: 30px; height: 30px; font-size: 16px; }
  #settingsIcon { right: 10px; }
  #searchIcon { right: 46px; }
  #settingsBox { flex-direction: column; align-items: stretch; gap: 10px;
    padding: 12px 14px; }
  #settingsBox .row { justify-content: space-between; width: 100%; }
  #settingsBox input, #settingsBox select {
    flex: 1; min-width: 0; box-sizing: border-box; text-align: center; }
  /* the search bar's right edge must clear both shrunken round buttons;
     left+right instead of a vw-based width - immune to scrollbar quirks.
     max-width guards against intrinsic input sizing on narrow engines */
  #searchInput { width: auto; max-width: calc(100vw - 94px); right: 84px; top: 6px; }
  /* only Post gets half its desktop size - emoji/paperclip stay as-is, so the
     composer row frees exactly one button's worth of room for text */
  button#post { padding: 10px 12px; font-size: 14px; }
  .pager { padding: 2px 4px; }
  .arrow { font-size: 22px; height: 28px; line-height: 26px; }
  /* phones already looked uniform with every glyph at the base squash -
     undo the desktop-only extra flattening for step and jump-5 arrows;
     same shared fixed box as desktop (scaled to phone .arrow height) so
     alignment stays identical to what was approved on mobiles */
  .arrow .g, .arrow .gs { height: 28px; line-height: 28px; }
  .arrow .half > span { height: 28px; line-height: 28px; }
  .arrow .gs { transform: scaleY(.7); }
  .arrow .half > span { transform: scaleX(.5) scaleY(.7); transform-origin: left center; }
  .pager-group { gap: 1em; }
  /* phone icons were never shifted - keep the text exactly centred there */
  .pager-info { font-size: 10px; transform: none; }
}
/* v1.21.0: auto-linked URLs inside tilt text - clickable, opens a new tab.
   One rule here (always loaded) serves every theme; the colour resolves from
   each theme's own --tb-accent via var(). */
.text a.lnk { color: var(--tb-accent, #4a73b5); text-decoration: underline;
  overflow-wrap: anywhere; }
.text a.lnk:hover { filter: brightness(1.12); }
/* v2.4.x: in-card previews - theme-independent sizing so every style gets the same edge gap
   and clamps (per-theme sheets only restyle colours, never layout). Padding on the slot keeps
   PDF canvas / docx HTML away from card edges; overflow:hidden is the right+bottom clip for
   text lines that exceed a card. */
.preview-slot { display: block; width: 100%; box-sizing: border-box;
  padding: 8px 10px; margin: 4px 0; overflow: hidden; }
/* plain-text + archive previews (log/csv/ini/listings...): small mono, hard-capped - long
   lines clip at the card edge. v2.6rc2 shrank the font to 10px x 1.5 = 15px/line, so the fixed
   348 px cap shows ~23 uncapped lines while the server-side capped 20-line previews stay fully visible */
.preview-slot pre { font-size: 10px; line-height: 1.5;
  white-space: pre; overflow: hidden; max-height: 348px; }   /* v2.6rc2: a bit smaller, still trim-only (no scrollbars anywhere on small cards) */
/* v3.0.0RC5: the ONE metadata line style shared by every picture/media/raster card - same 10px rhythm and
   theme-inherited ink as the stage-2 container line (a <pre> in the slot), no per-renderer inline copies */
.tb-media-meta { font-size: 10px; line-height: 1.5; margin: 0 0 2px;
  max-width: 100%;   /* v3.0.0RC6: .tilt is a column flex with align-items:flex-start, so children size to CONTENT - without this cap the nowrap line just overflows the card and the ellipsis never engages */
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.preview-slot > .tb-media-meta { margin-bottom: 8px; }   /* v3.0.0RC6: slot-internal meta (media/raster/archive/GDI) only had the 2px margin, while tilt-level metas ride the flex gap:8px - one rhythm everywhere, a real gap before the content */
.tb-zoom-wrap .tb-media-meta { white-space: pre-wrap; overflow-wrap: anywhere; overflow: visible; text-overflow: clip; }   /* v3.0.0RC6: big card shows the COMPLETE facts line - wrap instead of ellipsis */
.tb-finfo { display: inline; }   /* v3.2.0rc1 round 2: the (size) span rides INSIDE the clean download link and is visible on the board too; the big-card clone re-labels it to (size | date) via JS */
.preview-slot[data-type="archive"] pre { line-height: 1.2; }   /* v2.7RC8b: zero leading (1) made box-drawing glyphs draw slightly into their neighbours' rows - this font paints them ~taller than the em-box, so a touch of clearance is mandatory; +20% is exactly +2px/line at the 10px card mono and lands between the old broken-gutter 1.5 and the overlapping 1 (unitless keeps big cards proportionally identical); text/code previews still ride their own reading rhythm untouched */
/* markdown / docx previews share one slightly smaller font and a bottom cap - right side is
   clipped by the slot's own overflow rule above */
.preview-slot[data-type="markdown"], .preview-slot[data-type="office"],
.preview-slot[data-type="office_text"] { font-size: 11px;   /* v2.7RC1 tier A: rich office spans ride their own true pt sizes - the slot base only styles plain runs */
  max-height: 420px; }
/* v2.7RC6: Prism-highlighted source previews - small cards trim right+bottom through pre's existing rule, no scrollbars anywhere
   .token colours ride each theme's OWN --tb-ink/--tb-accent so dark AND light stay readable without shipping a prism theme */
/* v2.7RC6b: markdown renders as a DOCUMENT through marked again (pre-RC6 structure) - heading sizes come from UA defaults RELATIVE to the slot's inherited reading size, so the 11px small card / --tb-zs-fs zoom rule scales every level proportionally untouched; colour rides the SAME accent/ink contract Prism tokens use on source previews, merged in without any grammar pass */
.preview-slot[data-type="markdown"] .md-rendered { font-size: inherit; line-height: 1.45; }
.preview-slot[data-type="markdown"] .md-rendered h1,
.preview-slot[data-type="markdown"] .md-rendered h2,
.preview-slot[data-type="markdown"] .md-rendered h3,
.preview-slot[data-type="markdown"] .md-rendered h4 { color: var(--tb-accent); font-weight: 600; }   /* headings take the accent like keyword/tag do on highlighted source - his "chapters in different sizes" contract stays, colour added */
.preview-slot[data-type="markdown"] .md-rendered code { color: color-mix(in srgb, var(--tb-accent) 55%, var(--tb-ink)); background: none; font-size: .92em; }   /* inline code gets the string-tint without a background box that would clash with dark themes */
.preview-slot[data-type="markdown"] .md-rendered blockquote { opacity: .7; font-style: italic; border-left: 2px solid var(--tb-accent); padding-left: .6em; margin-left: 0; }   /* quotes fade like comment tokens do on source - same .55-ish family, kept readable */
.preview-slot[data-type="markdown"] .md-tail { opacity: .7; font-size: .9em; margin-top: .4em; }
/* v3.0.0RC7: richer token palette - Prism/IDE convention (comments muted, strings amber, keywords blue-violet, numbers red, functions violet, attrs/vars teal) mapped onto Tiltboard's theme contract. Theme hues stay on structural tokens (keyword/tag=accent, string=accent tint, comment=ink-55); constant hues (red/violet/cyan/amber) join in, each blended with var(--tb-ink) via color-mix so ONE constant value self-adapts to both polarities: dark themes lift toward light ink, light themes deepen toward dark ink. Older browsers without color-mix keep the plain-ink fallback lines. */
.preview-slot .token.comment, .preview-slot .token.prolog, .preview-slot .token.doctype,
.preview-slot .token.cdata { color: var(--tb-ink); opacity: .55; font-style: italic; }
.preview-slot .token.punctuation { color: inherit; opacity: .75; }
.preview-slot .token.operator { color: color-mix(in srgb, #c98a3d 70%, var(--tb-ink)); }
.preview-slot .token.keyword, .preview-slot .token.tag, .preview-slot .token.atrule,
.preview-slot .token.important { color: var(--tb-accent); font-weight: 600; }
.preview-slot .token.string, .preview-slot .token.char, .preview-slot .token.attr-value,
.preview-slot .token.url { color: var(--tb-ink); }
.preview-slot .token.string, .preview-slot .token.char, .preview-slot .token.attr-value,
.preview-slot .token.url { color: color-mix(in srgb, #c9823d 72%, var(--tb-ink)); }   /* strings: classic editor amber, ink-blended per theme; no-color-mix browsers keep the plain ink line above */
.preview-slot .token.number, .preview-slot .token.boolean, .preview-slot .token.null,
.preview-slot .token.constant, .preview-slot .token.symbol { color: color-mix(in srgb, #d15b6a 78%, var(--tb-ink)); font-weight: 600; }   /* numbers/constants: rose-red constant */
.preview-slot .token.function, .preview-slot .token.class-name, .preview-slot .token.builtin,
.preview-slot .token.title { color: color-mix(in srgb, #a06fd6 80%, var(--tb-ink)); font-weight: 600; }   /* functions/types: violet constant, replaces the old underline */
.preview-slot .token.attr-name, .preview-slot .token.property, .preview-slot .token.variable,
.preview-slot .token.selector, .preview-slot .token.decorator, .preview-slot .token.annotation,
.preview-slot .token.namespace { color: color-mix(in srgb, #3fa8b8 78%, var(--tb-ink)); }   /* names/props/vars: teal constant */
.preview-slot .token.regex, .preview-slot .token.escape { color: color-mix(in srgb, #d15b6a 55%, #c9823d 45%); font-weight: 600; }   /* regex/escapes: red-amber blend, no ink mix needed - mid-tone both themes */
/* xlsx preview: SheetJS renders a real <table> - compact grid, clipped on both sides like text */
.preview-slot[data-type="excel"] { max-height: 420px; overflow: hidden; }
.preview-slot select.xlsheetpick { font-size: 11px; padding: 2px 4px; width: 100%; box-sizing: border-box; margin-bottom: 6px; }   /* v2.7RC7 unscoped on purpose - both the xlsx picker fillFullContent builds in-browser and the ODS workbook select the server splices into office_text fragments live under .preview-slot, so one rule styles both pickers identically; theme ink inherited (no hardcoded colour) so both polarities stay clean */
.preview-slot table { border-collapse: collapse; width: 100%; font-size: 10px; }
.preview-slot th, .preview-slot td { border: 1px solid rgba(128,128,128,.35); padding: 2px 6px;
  text-align: left; }
.preview-slot[data-type="excel"] th, .preview-slot[data-type="excel"] td { border: none; }   /* v2.7RC3: the uniform fake grid dies for spreadsheets - renderExcel's inline styles draw the file's OWN border style per declared edge (solid/dashed/dotted/double, hair..thick); a borderless form like lekar_2015.xlsx stays lineless exactly as it looks in Excel */
.preview-slot table.csvgrid { border: 2px solid rgba(128,128,128,.55); }   /* v3.2.0rc2: csv grid gets a fat outer frame - with border-collapse the table's own border replaces the 1px edges, so only the outer line thickens */
.preview-slot .csvtail { font-size: 10px; opacity: .7; padding: 3px 2px 0; }   /* v3.2.0rc2: the "… N more columns and rows" hint sits below the fat border, one compact line */
.preview-slot table.odsgrid td, .preview-slot table.odsgrid th { border: none; }   /* v2.7RC3b: the ODS table ships through the office_text slot - same contract as excel slots, the server-built inline styles draw the file's OWN fo:border edges and the blanket grid stays dead underneath */
/* pdf.js paints into a fixed-size canvas - centre it inside its padded slot so the visible gap
   stays equal on both sides even when fit-to-width leaves slack */
.preview-slot[data-type="pdf"] canvas { display: block; margin: 0 auto;
  border-radius: 4px; }
/* html files and media players fill the card width (gap from slot padding), capped vertically */
.preview-slot iframe { width: 100%; height: 380px; border: none; display: block;
  overflow: hidden; }   /* v2.6rc2: html previews trim right+bottom exactly like pre - the zoom scope below re-enables scrolling */
.preview-slot[data-type="html"] iframe, .preview-slot[data-type="eml"] iframe { width: 200%; height: 760px; zoom: .5; }   /* v2.7RC1 small-card-only half-scale per his request (he later tried x.4 and explicitly reverted): declared box doubled, then zoomed back - the outer footprint stays exactly 100%x380px while the document inside renders at 50% in BOTH axes (proportional), showing a 2x-wide/2x-tall region trimmed right+bottom as before; big cards reset this below */
.preview-slot video, .preview-slot audio { width: 100%; max-height: 320px;
  background: #000; border-radius: 4px; }
/* v2.4.x: icon-type previews (.ico/.exe) centre the raster on both axes in the remaining
   card space, and their download link leaves flow for a fixed bottom-centre spot */
.preview-slot[data-type="ico"], .preview-slot[data-type="exe"] { display: flex; flex-wrap: wrap;
  align-items: center; justify-content: center; align-content: center; min-height: 120px; }
/* v3.0.0RC5: the meta line is a flex ITEM of the icon slot's centring row - without a full-width
   basis it sits BESIDE the raster (vertically centred left of it). flex-basis 100% claims its own
   first line; the img then wraps below and stays centred as before. */
.preview-slot[data-type="ico"] .tb-media-meta, .preview-slot[data-type="exe"] .tb-media-meta { flex: 0 0 100%; text-align: center; }
.tilt[data-icard] a.download { position: absolute; bottom: 4px; left: 50%;
  transform: translateX(-50%); white-space: nowrap; z-index: 1; }
/* the "more content below" hint added by capBlocks */
.preview-more { font-size: 11px; opacity: .6; text-align: center; margin-top: 4px; }
/* v2.6rc2: double-click zoom viewer - a plain fixed wrapper sized by all four insets at once, so
   both axes fill viewport-minus-margins (left+right together make axis-forgetting impossible);
   the cloned .tilt is an ordinary child inside, keeping every theme rule but rotation/animation,
   stretched to full width; in-card content unclipped + scrollable instead of clipped at card edge.
   FLIP animates transform on the wrapper only (see the tb-zoom script above). */
.tb-zoom-wrap { position: fixed !important; left: 28px; top: 28px; right: 28px; bottom: 48px;
  overflow: hidden; z-index: 80; box-sizing: border-box;            /* v2.6rc3: scroll ownership moved to .tb-zoom-inner so the selection switch pinned here can't scroll away with content */
  border: 1px solid rgba(128,140,160,.4);                             /* v2.6rc2: visible frame + deep halo so the big card reads as one raised surface
   instead of blending into the wall-to-wall board behind it - comment must close BEFORE the next declaration, and the rule itself ends with } on the box-shadow line */
  box-shadow: 0 24px 64px rgba(0,0,0,.5), 0 4px 16px rgba(0,0,0,.35); }
/* v2.6rc3: text-selection switch - pinned top-left of the WRAP (which no longer scrolls itself), big card only; inverted+pressed state flips colour so it reads in every theme skin */
.tb-zoom-inner { width: 100%; height: 100%; overflow: auto; overscroll-behavior: contain; box-sizing: border-box; }   /* scroll owner moved here so the switch stays pinned while content scrolls - contain stops wheel events chaining to the board once this inner reaches its end (that chain used to scroll the small cards behind the big card past the last slide) */
.tb-sel-btn { position: absolute; left: 8px; top: 8px; z-index: 5; width: 26px; height: 26px; padding: 0; margin: 0; box-sizing: border-box; display: flex; align-items: center; justify-content: center; cursor: pointer;
  color: #dbe4f0; background: rgba(15,20,32,.58); border: 1px solid rgba(128,140,160,.5); border-radius: 6px; }   /* v2.6rc3 fix (z-index: the universal .tilt:hover rule without !important still lifts the clone to z-index 3 over this chip - it must outrank that or it vanishes while hovered) + dark polarity = the original chip, byte-identical to what was already working */
/* v2.6rc3 light themes: JS reads the sheet's own color-scheme at open() and tags the wrap with tb-sel-light - no CSS magic function involved at all */
.tb-zoom-wrap.tb-sel-light .tb-sel-btn { color: var(--tb-ink, #2c3e50); background: rgba(255,255,255,.68); border-color: rgba(90,100,120,.55); }
.tb-sel-btn svg * { fill: none; stroke: currentColor; stroke-width: 1.3; stroke-linecap: round; }
.tb-sel-btn rect { stroke-dasharray: 2 1.4; }   /* dotted box around the I-beam = "text you can grab" */
.tb-sel-btn:hover { background: rgba(15,20,32,.78); }
.tb-zoom-wrap.tb-sel-light .tb-sel-btn:hover { background: rgba(255,255,255,.9); }
.tb-sel-btn.on { color: #10161f; background: #dbe4f0; transform: translateY(1px); }   /* dark ON = the original inverted pair, untouched */
.tb-zoom-wrap.tb-sel-light .tb-sel-btn.on { color: #fff; background: var(--tb-accent, #4a73b5); border-color: transparent; }   /* light ON = accent fill reads as pressed without inverting */   /* inverted + pressed = clearly stuck on */
/* selection-mode overrides (v2.6rc3 extended): the WHOLE card becomes selectable while ON - plain tilt message text, file names on the bottom
   download links and every preview alike; only control buttons stay locked (!important outranks the zoom block's own user-select:none on .tilt) */
.tb-zoom-wrap.tb-sel .tilt, .tb-zoom-wrap.tb-sel .tilt * { user-select: text !important; -webkit-user-select: text !important; cursor: text; }
.tb-zoom-wrap.tb-sel .tilt button { user-select: none !important; -webkit-user-select: none !important; cursor: pointer; }   /* rating + close cross keep control behaviour */
/* doc-width zoom (tb-zoom-narrow): centred span like the board's nav bar - ~640 px wide, never inside
   the 28 px side margins even on small viewports; full width stays the default for wide content */
.tb-zoom-wrap.tb-zoom-narrow { left: max(28px, calc(50% - 304px)); right: max(28px, calc(50% - 304px)); }
   /* v2.6rc2: span = the pager's own rendered width (.wrap caps at 640 but pads itself 16 px per side -> bar spans 608), so card edges line up with the nav bar, not .wrap's outer edge */
.tb-zoom-wrap .tilt { margin: 0 !important; transition: none !important; transform: none !important;
  max-width: none !important; box-sizing: border-box; min-height: 100%;        /* theme card cap (max-width: min(420px,90%)) is for the grid only - */
  align-items: center !important; justify-content: center !important;
  user-select: none; border-radius: 0 !important; }    /* v2.6rc2: square corners - a rounded clone would leak board
                                                        content through its corner slivers inside the wrap frame */
.tb-zoom-wrap .preview-slot, .tb-zoom-wrap .preview-slot * { user-select: none; }   /* v2.6rc2 fix: the previous `text` re-enable still caught "outside text" pixels - a <pre>'s box spans full card width and its empty lines are single newline nodes across that whole line, so dblclick selected blank fragments; previews are display-only (copy = download button), selection is off entirely */
.tb-zoom-wrap .preview-slot { max-height: none !important; overflow: auto; max-width: 100%; }   /* wide tree lines h-scroll INSIDE the slot; many lines -> wrap v-scrolls */
.tb-zoom-wrap .preview-slot[data-type="office_text"] { overflow: visible; }   /* v2.7RC1: ALL office_text variants (wide decks + narrow ODT documents) hand scroll ownership to .tb-zoom-inner - the slot's own auto rendered a second vertical bar beside it on big cards */
.tb-zoom-wrap.tb-zoom-narrow .preview-slot { overflow-x: hidden; }        /* v2.6rc2: narrow variant = vertical scroll ONLY; oversized line ends clip at the card edge exactly like small cards do */
.tb-zoom-wrap.tb-zoom-narrow .preview-slot[data-type="csv"] { overflow: auto; }   /* v3.2.0rc2: a csv grid is a table, not a document - the big card scrolls on BOTH axes instead of clipping the right columns */
.tb-zoom-wrap .preview-slot table.csvgrid { width: max-content; min-width: 100%; }   /* v3.2.0rc2: columns keep their natural width in the big card - the slot scrolls sideways instead of squeezing 13 columns into the viewport */
/* v2.6rc2: image attachments in the big card - the span becomes block so a photo can't ride an inline baseline, and every raster fits the card width (height follows its own aspect) instead of overflowing it or staying stuck at its natural size */
.tb-zoom-wrap .attach-img { display: block; margin: 0 auto; max-width: 100%; }
.tb-zoom-wrap img.preview { display: block; margin: 0 auto; width: 100%; height: auto; box-sizing: border-box; }   /* v2.8rc5: definite width, not just a max - the FITS smooth/gate pass renders big frames at half resolution (1928x1090 for a 3856x2180 sensor), and max-width only SHRINKS wider images, so the half-res PNG floated at its native size instead of filling the card; width:100% restores the v2.6rc2 "images always use the wide variant, stretched to the card" rule for every raster (browser upscale is smooth, aspect preserved by height:auto) */
.tb-zoom-wrap .preview-slot video { max-height: none; height: calc(100vh - 160px); }   /* v2.6rc2: player fills the big card's content height instead of floating at its 320px small-card cap - letterboxing absorbs any aspect mismatch; audio stays a bar */
.tb-zoom-wrap .preview-slot[data-type="rtf"] canvas { display: block; margin: 0 auto; width: 100%; height: auto; }   /* v2.6rc2 fix: definite width, not just a max - rtfjs canvases narrower than the card stretched to fill it (slight upscale, aspect preserved) instead of floating centred in gaps */
.tb-zoom-wrap .preview-slot pre { max-height: none; overflow: visible; }
.tb-zoom-wrap .preview-slot[data-type="text"] pre,
.tb-zoom-wrap .preview-slot[data-type="archive"] pre,
.tb-zoom-wrap .preview-slot[data-type="code"] pre { font-size: var(--tb-zs-fs, 12px); }   /* v2.8rc2: mono family in BOTH variants - open() sizes the font per variant (narrow = exact span of card width, wide = ~53% of that) so a full line never clips; long lines h-scroll inside the slot */
.tb-zoom-wrap.tb-zoom-narrow .preview-slot[data-type="office"],
.tb-zoom-wrap.tb-zoom-narrow .preview-slot[data-type="markdown"] { font-size: var(--tb-zs-fs, 14px); line-height: 1.5; }   /* docx/markdown keep the v2.6rc2 reading-size rule - office_text left this on purpose below */
/* v2.7RC1 full-width contract for ODF (replaces the earlier proportional-transform rule): the big narrow card reflows the fragment at the slot's own width - runs keep their true pt sizes from the document, headings/margins stay data-driven inline, and text word-wraps at the right edge of the card. No font-size or line-height override here: it would diverge from what reads 100% correct on the small card */
.tb-zoom-wrap .sldbox { overflow: hidden; }   /* zoom-only: an unclipped shape may now exceed its source box and must die at the slide canvas edge instead of painting over the next slide's separator (small cards keep their per-shape clip + visible flow tail) */
.preview-slot[data-type="office_text"] .sldbox { line-height: 1.25; }   /* v2.7RC1 fix: shape text was inheriting the theme sheet's loose body line-height (up to double spacing) - explicit PowerPoint single-lead kills the doubled gaps AND stops inflated lines from overflowing their boxes into neighbours */
.preview-slot[data-type="office_text"] .sldbox div, .preview-slot[data-type="office_text"] .trow { margin: 0; }   /* v2.7RC1: shape blocks and table rows are bare positioned divs that still carried the UA block margin - at miniature scale that rendered as doubled line spacing between every text group */
.preview-slot[data-type="office_text"] .tx { margin: 0; }   /* v2.7RC1: body paragraphs flow tight like the template's Standard style - heading separation comes purely from data-driven inline margins, not a blanket css gap */
.preview-slot[data-type="office_text"] .offh { font-weight: bold; font-size: 1.3em; }   /* minimal-template headings carry no font size anywhere - css keeps them visibly heading-sized, no hard-coded colour (theme-polarity safe) */
.preview-slot[data-type="office_text"] .offb { margin-right: .45em; white-space: nowrap; }   /* ODT list marker glyph - colour inherited like every other tier A rule so dark/light themes both stay clean; indentation arrives as an inline padding-left from the server */
.preview-slot[data-type="office_text"] .offsep { opacity: .55; font-size: .72em; letter-spacing: .08em; text-transform: uppercase; margin: .9em 0 .4em; }   /* slide separator - no borders or backgrounds so dark/light themes both stay clean */
.preview-slot[data-type="office_text"] .offmore { opacity: .55; font-size: .9em; margin-top: .6em; }   /* the honest row-count tail, same visual weight as archive's ellipsis line */
.tb-zoom-wrap .preview-more { display: none; }            /* the CSS backstop no longer clips here */
.tb-zoom-wrap .preview-slot[data-type="html"] iframe, .tb-zoom-wrap .preview-slot[data-type="eml"] iframe { width: 100%; height: calc(100vh - 96px); zoom: 1; overflow: auto; }   /* big card keeps full document scale; this height is only the FALLBACK - the iframe's tbH report (v3.0.0RC8) resizes it to the full content height and switches its own scroll off, so .tb-zoom-inner scrolls the whole card */
</style>
<script>/* v2.1.x: last-resort pass - whatever ran earlier (IIFEs, poller, cache),
   the locked page must end up with only the login dialog + settings gear visible.
   Runs after every other script on the page, so no later code can un-hide these. */
if (window.TB_AUTH_MODE) {
  document.querySelectorAll(".composer, .pager, #searchIcon, #searchInput, .arrow")
    .forEach(function (el) { el.style.display = "none"; });
  var lo2 = document.getElementById("loginOverlay");
  if (lo2 && !window.__TB_UNLOCKED__) lo2.classList.remove("hidden");
}
</script>
</body>
</html>
"""



def grid_from_query(query: str) -> tuple[int, int]:
    """v1.7.0: ?rows=&cols= override the config board for this request only;
    each value is bounded (0<rows<=MAX_ROWS, 0<cols<=MAX_COLUMNS), and an
    invalid or missing one falls back to the configured default."""
    q = parse_qs(query)

    def one(key: str, default: int, bound: int) -> int:
        try:
            v = int(q.get(key, [None])[0])
        except (TypeError, ValueError):
            return default
        return v if 0 < v <= bound else default

    return one("rows", ROWS, MAX_ROWS), one("cols", COLUMNS, MAX_COLUMNS)


NAME_RE = re.compile(r"^([^:/\\`\n]{1,24})(?::(?: |$))")


def _post_name(post: dict):
    """Poster prefix of a raw chat.txt line - the same rule as the badge in render()."""
    m = NAME_RE.match(post["text"])
    return (m.group(1), post["text"][len(m.group(0)):]) if m else (None, post["text"])


def search_posts(query: str) -> list:
    """v1.14.0 live filter over chat.txt content.

    Space-separated tokens are AND-ed; every token is a case-insensitive substring
    match with an optional prefix - n:/u:<text> searches the poster name, f:<text>
    the attached file's name and c:<text> only the message body (name stripped).
    A bare token searches the whole line. Newest first, like /posts.
    """
    toks = []
    for t in query.split():
        if t[:2] in ("n:", "u:") and len(t) > 2:   # an empty value matches nothing
            toks.append((t[2], t[2:].lower()))
        elif t[:2] == "f:" and len(t) > 2:
            toks.append(("f", t[2:].lower()))
        elif t[:2] == "c:" and len(t) > 2:         # body only, name prefix excluded
            toks.append(("c", t[2:].lower()))
        else:
            toks.append((None, t.lower()))
    out = []
    for p in reversed(POSTS):  # newest first
        name, body = _post_name(p)
        fname = (p.get("attach") or {}).get("name", "").lower()
        ok = True
        for kind, needle in toks:
            if kind is None:      ok = needle in p["text"].lower()
            elif kind == "f":     ok = needle in fname
            elif kind == "c":     ok = needle in body.lower()  # c: ignores the name prefix
            else:                 ok = bool(name) and needle in name.lower()  # n:/u:
            if not ok:
                break
        if ok:
            out.append(p)
    return out


def total_pages(size: int | None = None) -> int:
    """How many pages of `size` tilts chat.txt currently holds (>=1). The
    config rows x columns grid applies when no visitor override is given."""
    n = size or PAGE_SIZE
    return max(1, -(-len(POSTS) // n))  # ceil division


def posts_for_page(page: int, size: int | None = None) -> list[dict]:
    """Newest-first slice for `page` (1 = newest chunk), clamped to range."""
    n = size or PAGE_SIZE
    page = min(max(int(page), 1), total_pages(n))
    end = len(POSTS) - (page - 1) * n  # oldest-first boundary, exclusive
    start = max(end - n, 0)
    return list(reversed(POSTS[start:end]))


def _nav_arrow(href, label, active, cls=""):
    """One pager control (v1.9.0): an <a> when usable, a greyed-out span otherwise."""
    c = "arrow" + ((" " + cls) if cls else "")
    if active:
        return f'<a class="{c}" href="{href}">{label}</a>'
    return f'<span class="{c} disabled">{label}</span>'


def render_pager(current: int, total: int) -> str:
    """Top/bottom navigation row (v1.9.0). Standard order around the page info:
    |<  <<  <   Page X of Y   >  >>  >|
    |< goes to page 1, << jumps five pages back (active only while a whole
    jump fits), < steps one page back; right side mirrors it. Controls that
    cannot apply in place render as disabled spans.

    v1.9.x: the two jump-5 arrows are a tight pair of full-height, half-width
    triangles (two U+25C0 / two U+25B6), not the single media glyphs
    U+23EA/U+23E9 - those don't match the triangle style. Each glyph sits in an
    inner span squashed with scaleX(.5) inside a narrow `.half` clipping window,
    so the pair tiles to one triangle's width in any font (see `.arrow .half`).
    """
    left = (
        '<span class="pager-group">'
        + _nav_arrow("/?page=1", '<span class="g">&#9198;</span>', current > 1, "pg-end")
        + _nav_arrow(f"/?page={current - 5}", '<span class="half"><span>&#9664;</span></span><span class="half"><span>&#9664;</span></span>', current > 5)
        + _nav_arrow(f"/?page={current - 1}", '<span class="gs">&#9664;</span>', current > 1) + '</span>')
    right = (
        '<span class="pager-group">'
        + _nav_arrow(f"/?page={current + 1}", '<span class="gs">&#9654;</span>', current < total)
        + _nav_arrow(f"/?page={current + 5}", '<span class="half"><span>&#9654;</span></span><span class="half"><span>&#9654;</span></span>', current + 5 <= total)
        + _nav_arrow(f"/?page={total}", '<span class="g">&#9197;</span>', current < total, "pg-end") + '</span>')
    return f'<div class="pager">{left}<span class="pager-info">Page {current} of {total}</span>{right}</div>'


# v1.6.0: the "name:" prefix on a chat.txt line becomes a badge; the colon itself
# is not rendered. A name = up to 24 chars, no whitespace / ':' / '/' / '\\' / backtick,
# followed by ": " or end of line (so URLs like http://... stay untouched).
NAME_RE = re.compile(r"^([^:/\\\n`]{1,24}):(?: |$)")

# v1.21.0: bare URLs in post text become clickable links that open a new tab.
# Only explicit schemes match, so attachment hrefs (file:/relative paths) can never be hit.
URL_PREFIXES = ("http://", "https://", "ftp://")


def _fmt_loop(raw: str, start: int, out: list, depth: int = 0,
              stop: int | None = None) -> None:
    """Escape-interpret raw[start:] and append HTML to `out` (no name badge).
    v1.19.1: ~~ spans behave like a formatting word - escapes work inside them,
    and an escape run with no word right before a paired ~~ wraps the whole span.
    Spans nest at most one level deep; any further ~~ pair stays literal, same
    spirit as code spans.

    v1.19.1 fix: `stop` bounds the walk - a span's content is interpreted only up to its
    own closing pair (previously the recursive call ran past it and rendered the closer
    as an unmatched literal ~~)."""
    i = start
    n = len(raw) if stop is None else min(stop, len(raw))
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n and raw[i + 1] in "nubi":
            esc = raw[i + 1]
            if esc == "n":
                out.append("<br>")
                i += 2
                continue
            fmts = [esc]
            j = i + 2
            while j < n and raw[j] == "\\" and j + 1 < n \
                    and raw[j + 1] in "bui":
                if raw[j + 1] not in fmts:  # duplicates ignored, e.g. \u005cb\u005cbtext
                    fmts.append(raw[j + 1])
                j += 2
            k = j
            # v1.7.1: a token ends where a recognized escape starts, so chained escapes
            # (e.g. \uwork\n\bsee) each fire instead of being swallowed into one word.
            # v1.19.0: a token also ends at any tilde, so ~~spans~~ never swallow
            # formatted words (and vice versa) - same boundary as code spans.
            while k < n and not raw[k].isspace() \
                    and raw[k] != "~" \
                    and not (raw[k] == "\\" and k + 1 < n and raw[k + 1] in "nubi"):
                k += 1
            if k > j:  # a word really follows the escape(s)
                out.append("".join(f"<{t}>" for t in fmts))
                out.append(html.escape(raw[j:k]))
                out.append("".join(f"</{t}>" for t in reversed(fmts)))
                i = k
            elif raw[j:j + 2] == "~~":   # v1.19.1: no word, but a ~~span~~ follows - the
                end = raw.find("~~", j + 2)  # stacked escapes wrap its whole content
                if end != -1 and depth < 2:
                    out.append("".join(f"<{t}>" for t in fmts))
                    out.append("<s>")
                    _fmt_loop(raw, j + 2, out, depth + 1, end)   # v1.19.1: bounded by the closing pair
                    out.append("</s>")
                    out.append("".join(f"</{t}>" for t in reversed(fmts)))
                    i = end + 2
                else:      # no closing pair (or nested too deep) - literal escapes
                    out.append(html.escape(raw[i:j]))
                    i = j
            else:      # no word and no span after - keep the sequence literal, escaped
                out.append(html.escape(raw[i:j]))
                i = j
        elif ch == "`":
            end = raw.find("`", i + 1)
            if end != -1:
                # v1.5.9: \n still breaks lines inside code spans, all else literal.
                # escape first (entities contain no backslash) so the replace is safe.
                inner = html.escape(raw[i + 1:end]).replace("\\n", "<br>")
                out.append(f"<code>{inner}</code>")
                i = end + 1
            else:          # unmatched backtick stays literal
                out.append(html.escape(ch))
                i += 1
        elif ch == "~" and raw[i:i + 2] == "~~":   # v1.19.0: ~~text~~ strikethrough span
            end = raw.find("~~", i + 2)
            if depth < 2 and end != -1:
                # v1.19.1: escapes work inside the span too (\b/\u/\i per word, \n line breaks);
                # any further ~~ pair inside stays literal.
                out.append("<s>")
                _fmt_loop(raw, i + 2, out, depth + 1, end)   # v1.19.1: bounded by the closing pair
                out.append("</s>")
                i = end + 2
            else:          # unmatched ~~ (or a nested pair) keeps both tildes literal
                out.append(html.escape(raw[i:i + 2]))
                i += 2
        elif ch == "\n":   # real newline kept as a safety no-op since v1.5.6
            out.append("<br>")
            i += 1
        elif any(raw.startswith(p, i) for p in URL_PREFIXES):   # v1.21.0: auto-link URLs -> new tab
            # v1.21.1: the href ends at a space, a backslash (so an escape like \n right
            # after it is honoured as its own sequence), or end-of-line - whichever comes first.
            end = raw.find(" ", i)
            bs = raw.find("\\", i)
            if bs != -1 and (end == -1 or bs < end):
                end = bs
            if end == -1:
                end = n
            url = raw[i:end]
            out.append(f'<a class="lnk" href="{html.escape(url, quote=True)}" '
                       f'target="_blank" rel="noopener noreferrer">{html.escape(url)}</a>')
            i = end
        else:
            out.append(html.escape(ch))
            i += 1


def format_text(raw: str) -> str:
    """Safe HTML for one tilt's stored text. The escape set is documented in
    readme.md - every character not consumed by an escape or a span is
    html.escape()d, so user input can never inject markup:
      \\n        new line          `code`  inline code span, literal inside
      ~~text~~   strikethrough span - escapes work inside it (per word) and stacked
                 prefixes before it wrap the whole content; an unmatched ~~ keeps both tildes as-is
      \\bword    bold the next non-space token (\\u/\\i likewise)
      stacked    prefixes apply together in written order - \\b\\itext becomes <b><i>text</i></b>
                 with closing tags unwound in reverse; duplicate letters are ignored. An escape
                 run without a word after it stays literal, unless a ~~span~~ follows (v1.5.8/v1.19.1).
      A formatted token ends where any recognized escape starts or at the first tilde,
                 so \\uwork\\n\\bsee underlines work only, breaks the line, then bolds see -
                 chained escapes never get swallowed into the previous word (v1.7.1).
      name:     leading "name:" prefix renders as a badge; the colon disappears
                 (the app adds this prefix itself - see README)
      http(s):// / ftp(s)://  URLs written as their own word are auto-linked and open in
                 a new tab; the link ends at a space, a backslash or end-of-line - so an escape
                 glued right after (http://my_domain\n...) is honoured. Inside `code` spans they
                 stay literal, and an escape glued to one (\bhttp://...) bolds it as plain text -
                 keep a space before the URL (v1.21.0/v1.21.1).
    """
    out = []
    m = NAME_RE.match(raw)          # v1.6.0: name badge, colon hidden
    if m:
        out.append(f'<span class="user">{html.escape(m.group(1))}</span>')
        i = m.end()                 # past name + ':' and one space (or end of string)
    else:
        i = 0
    _fmt_loop(raw, i, out)          # v1.19.1: shared loop - also used inside ~~ spans
    return "".join(out)


def _tb_size_txt(n) -> str:   # v3.2.0rc1 round 2: ONE unit convention everywhere (same KB/MB/GB + space as the mediainfo line) - small and big card share it
    if n >= 1048576: return f"{n / 1048576:.1f} MB"
    if n >= 1024: return f"{n / 1024:.1f} KB"
    return f"{n} B"


_TB_DT_CACHE: dict = {}   # v3.2.0rc1 round 2: culture date order/separator, resolved once from the OS locale


def _tb_dt_order() -> tuple[str, str]:
    """(date order, date separator) from the user's Windows locale, for the card labels and the robot
    tombstone stamp alike. Order: GetLocaleInfoEx(NULL = user default) with LOCALE_IDATE (0x25) ->
    0=MDY, 1=DMY, 2=YMD. Separator: GetDateFormatW (6-arg: LCID, DATE_SHORTDATE, SYSTEMTIME*, NULL
    fmt, buf, len) formats today's short date per the user culture - e.g. "29.12.2026" (cs-CZ) or
    "12/29/2026" (en-US) - and the first non-digit/non-space char is the culture's real separator.
    Non-Windows / any failure falls back to the typical per-order separator; last resort ISO with "-"."""
    if "o" in _TB_DT_CACHE: return _TB_DT_CACHE["o"]
    order, sep = "YMD", "-"
    try:
        import ctypes, re
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        buf = ctypes.create_unicode_buffer(16)
        if k32.GetLocaleInfoEx(None, 0x25, buf, 16) > 0:   # LOCALE_IDATE
            order = {"0": "MDY", "1": "DMY", "2": "YMD"}.get(buf.value, "YMD")
        # Separator: ask the OS to format today's short date, then take the first non-digit, non-space
        # char. (LOCALE_ISEPDAT is a dead end - it returns a 0/1 flag string, not the char.)
        class _ST(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ushort) for n in ("wYear", "wMonth", "wDayOfWeek", "wDay",
                                                       "wHour", "wMinute", "wSecond", "wMilliseconds")]
        k32.GetDateFormatW.restype = ctypes.c_int
        k32.GetDateFormatW.argtypes = [wintypes.LCID, wintypes.DWORD, ctypes.POINTER(_ST),
                                       wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_int]
        lt = time.localtime()
        stt = _ST(lt.tm_year, lt.tm_mon, 0, lt.tm_mday, lt.tm_hour, lt.tm_min, lt.tm_sec, 0)
        raw = ctypes.create_unicode_buffer(64)
        if k32.GetDateFormatW(0x0400, 0x00000001, ctypes.byref(stt), None, raw, 64) > 0:  # LOCALE_USER_DEFAULT, DATE_SHORTDATE
            for ch in raw.value:
                if not ch.isdigit() and not ch.isspace():
                    sep = ch
                    break
            # Order from the formatted string itself (ground truth; LOCALE_IDATE can disagree with the
            # culture's actual short-date pattern): the 4-digit group's position gives YMD, and for the
            # rest compare today's day/month against the two 2-digit groups. day==month is ambiguous ->
            # keep the LOCALE_IDATE value.
            groups = re.findall(r"\d+", raw.value)
            if len(groups) == 3:
                y4 = [i for i, g in enumerate(groups) if len(g) == 4]
                if y4 and y4[0] == 2:   # year last -> DMY or MDY, tell them apart by today's day/month
                    a, b = groups[0], groups[1]
                    if int(a) == lt.tm_mday and int(b) == lt.tm_mon: order = "DMY"
                    elif int(a) == lt.tm_mon and int(b) == lt.tm_mday: order = "MDY"
                elif y4:
                    order = "YMD"
        else:
            sep = {"DMY": ".", "MDY": "/", "YMD": "-"}.get(order, "-")
    except Exception:
        pass
    _TB_DT_CACHE["o"] = (order, sep)
    return _TB_DT_CACHE["o"]


_TB_CRE_CACHE: dict = {}   # v3.2.0rc1 round 7: embedded creation dates are expensive to re-read (zip/PDF parse, PIL) - keyed (real, ext, ctime), same lifetime rule as the mediainfo cache
_TB_W3CDTF_PAT = rb"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"   # 6 capture groups, so the parse helper's W3CDTF branch fires; a trailing Z/+/-HH:MM right after is picked up as the offset


def _tb_created(real: str, ext: str, fallback) -> int | None:
    """v3.2.0rc1 round 7: the file's REAL creation epoch from embedded metadata, or None.

    A copied file gets ctime = copy time while mtime keeps the original's, so the fs stamps alone
    can read backwards ("created 29.12 -> modified 21.12"). The label therefore prefers a creation
    date the file itself carries: EXIF DateTimeOriginal (images), dcterms:created in OOXML
    docProps/core.xml (docx/xlsx/pptx), meta:creation-date in ODF meta.xml (odt/ods/...), or a raw
    /CreationDate scan in PDF. Fail-soft everywhere: any problem returns None and the label falls
    back to the fs stamps. Never raises."""
    key = (real, ext, fallback)
    if key in _TB_CRE_CACHE: return _TB_CRE_CACHE[key]
    val = None
    try:
        if ext in (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".odg", ".odf", ".odb", ".odc", ".fods") \
                or _is_archive_name(os.path.basename(real)):
            with zipfile.ZipFile(real) as z:   # OOXML: docProps/core.xml carries dcterms:created (W3CDTF) - ODF has no core.xml, only meta.xml, so each is checked by name
                names = z.namelist()
                if "docProps/core.xml" in names:
                    val = _tb_created_parse(z.read("docProps/core.xml").decode("utf-8", "replace"),
                                            _TB_W3CDTF_PAT)
                if val is None and "meta.xml" in names:   # ODF: meta:creation-date, same W3CDTF shape
                    val = _tb_created_parse(z.read("meta.xml").decode("utf-8", "replace"),
                                            rb"meta:creation-date[^>]*>" + _TB_W3CDTF_PAT)
        elif ext == ".pdf":
            with open(real, "rb") as fh:
                head = fh.read(1 << 20)   # CreationDate sits in the info dict, near the start in practice
            val = _tb_created_parse(head, rb"/CreationDate\s*\(?D:(\d{14})")
            if val is None:   # XMP packet alternative: <xmp:CreateDate>2026-12-30T15:40:00+01:00</xmp:CreateDate>
                val = _tb_created_parse(head, rb"xmp:CreateDate[^>]*>" + _TB_W3CDTF_PAT)
        elif ext in (".jpg", ".jpeg", ".tif", ".tiff", ".heic", ".heif", ".webp"):
            from PIL import Image   # lazy contract - Pillow is only a preview-time dependency
            with Image.open(real) as im:
                ex = im.getexif()
                val = _tb_created_parse(str(ex.get(36867) or ex.get(306) or ""),
                                        rb"(\d{4})[:-](\d{2})[:-](\d{2})[ T]+(\d{2}):(\d{2}):(\d{2})")
        elif ext in (".dng", ".crw", ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".sr2", ".srf",
                     ".orf", ".pef", ".rw2", ".rwl", ".raf", ".rfw", ".x3f", ".iiq", ".erf"):
            # v3.2.0rc1 round 7d: camera RAWs - TIFF-based ones (dng/cr2/nef/orf/...) carry a normal EXIF IFD that Pillow reads;
            # the rest (nrw/cr3/raf/x3f) are not libtiff-readable, so pymediainfo's encoded_date is the fallback. Absent libs -> fail-soft None.
            try:
                from PIL import Image
                with Image.open(real) as im:
                    ex = im.getexif()
                val = _tb_created_parse(str(ex.get(36867) or ex.get(306) or ""),
                                        rb"(\d{4})[:-](\d{2})[:-](\d{2})[ T]+(\d{2}):(\d{2}):(\d{2})")
            except Exception:
                pass
            if val is None:
                from pymediainfo import MediaInfo   # same lazy hidden-import contract as the media branch
                for tr in MediaInfo.parse(real).tracks:
                    if getattr(tr, "encoded_date", None):
                        val = _tb_created_parse(tr.encoded_date.encode("utf-8", "replace"), _TB_W3CDTF_PAT)
                        break
        elif ext in (".mp4", ".m4v", ".mkv", ".mka", ".avi", ".mov", ".wmv", ".wma", ".mpg", ".mpeg",
                     ".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".aac", ".webm",
                     ".mts", ".m2ts", ".ts", ".3gp"):
            from pymediainfo import MediaInfo   # lazy - the same hidden-import contract as tb_media; absent lib -> None (fail-soft)
            for tr in MediaInfo.parse(real).tracks:
                if getattr(tr, "encoded_date", None):
                    val = _tb_created_parse(tr.encoded_date.encode("utf-8", "replace"), _TB_W3CDTF_PAT)
                    break
        elif ext in (".exe", ".dll"):
            import struct   # round 7b: PE COFF TimeDateStamp - link/build epoch, already UTC, returned raw (no W3CDTF parse)
            with open(real, "rb") as fh:
                head = fh.read(1024)   # e_lfanew + PE sig + COFF header all live in the first KB in practice
            if head[:2] == b"MZ":
                pe = struct.unpack_from("<I", head, 0x3C)[0]
                if pe + 12 <= len(head) and head[pe:pe + 4] == b"PE\0\0":
                    ts = struct.unpack_from("<I", head, pe + 8)[0]   # COFF: Machine+2, Sections+2, TimeDateStamp at pe+8
                    if 946684800 < ts < 4294967295:   # reject zeroed (reproducible builds) and pre-2000 junk; 2096-era shell32 stamps are genuine, keep them
                        val = ts
    except Exception:
        pass
    _TB_CRE_CACHE[key] = val
    return val


def _tb_created_parse(blob, pat: bytes) -> int | None:
    """v3.2.0rc1 round 7: one regex + one calendar parse for every creation-date source. W3CDTF (OOXML/
    ODF/PDF-XMP) may carry a Z (UTC) or a +/-HH:MM offset; EXIF is wall-clock local time with no offset.
    The offset is applied by shifting the naive epoch with time.mktime, so the returned value is always a
    correct absolute epoch whatever the host culture is."""
    if isinstance(blob, str): blob = blob.encode("utf-8", "replace")   # OOXML/ODF/EXIF callers hand over str; the patterns are bytes
    m = re.search(pat, blob)
    if not m: return None
    g = m.groups()
    try:
        if len(g) == 1:   # PDF D:YYYYMMDDHHMMSS - classic form has no offset, the D:...+01'00' form does (window scan below)
            ep = time.mktime((int(g[0][0:4]), int(g[0][4:6]), int(g[0][6:8]),
                              int(g[0][8:10]), int(g[0][10:12]), int(g[0][12:14]), 0, 0, -1))
        else:             # 6 groups: W3CDTF 2025-12-29T02:30:57[Z|+/-HH:MM] or EXIF YYYY:MM:DD HH:MM:SS (no offset)
            ep = time.mktime((int(g[0]), int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), 0, 0, -1))
        return ep - _tb_epoch_off(blob, m.end())
    except (ValueError, OverflowError, OSError):
        return None


def _tb_epoch_off(blob: bytes, pos: int) -> int:
    """v3.2.0rc1 round 7: UTC offset right after a date stamp, if the source carries one: Z, +HH:MM,
    +HHMM, the PDF D: form +HH'00', or a bare UTC tag (pymediainfo's encoded_date). re.match on a
    12-byte window at pos (a search+$ anchor would never fire mid-blob); 0 when nothing offset-shaped
    follows - that is how EXIF stays wall-clock. A UTC tag means the stamp is UTC, so the offset is the
    host's current UTC offset (altzone when DST is in effect)."""
    mo = re.match(rb"\s*(Z|UTC|[+-]\d{2}[:']?\d{2})", blob[pos:pos + 12])
    if not mo or mo.group(1) == b"Z": return 0
    if mo.group(1) == b"UTC": return time.altzone if time.localtime().tm_isdst else time.timezone
    body = re.sub(rb"[^0-9]", b"", mo.group(1)[1:])
    return (1 if mo.group(1)[0:1] == b"+" else -1) * (int(body[0:2]) * 3600 + int(body[2:4]) * 60)


def _tb_dt(epoch: int) -> str:   # v3.2.0rc1 round 2: one culture-aware stamp, e.g. "29.12.2026 19:12" (cs-CZ) or "12/29/2026 19:12" (en-US)
    order, sep = _tb_dt_order()
    lt = time.localtime(epoch)
    y, m, d = str(lt.tm_year), str(lt.tm_mon).zfill(2), str(lt.tm_mday).zfill(2)
    day, mon, yr = {"MDY": (d, m, y), "DMY": (d, m, y), "YMD": (y, m, d)}[order]
    return f"{day}{sep}{mon}{sep}{yr} {lt.tm_hour:02d}:{lt.tm_min:02d}"


def _tb_dl_attrs(attach) -> str:        # v3.2.0rc1: data-attrs so the zoom-clone re-label hook can rebuild the label from the server HTML too
    s = f' data-fn="{html.escape(attach["name"], quote=True)}"'
    if attach.get("size") is not None: s += f' data-size="{attach["size"]}"'
    if attach.get("mtime") is not None: s += f' data-mtime="{attach["mtime"]}"'
    if attach.get("ctime") is not None: s += f' data-ctime="{attach["ctime"]}"'
    if attach.get("created") is not None: s += f' data-created="{attach["created"]}"'   # v3.2.0rc1 round 7: embedded creation date, when the file carries one
    return s


def _tb_finfo(attach) -> str:           # v3.2.0rc1: small shape on the server - visible on the board too (round 2), the JS clone re-labels with the big shape
    if attach.get("size") is None: return ""
    return f'<span class="tb-finfo">({_tb_size_txt(attach["size"])})</span>'


def render_posts(page: int = 1) -> str:
    """Render one page of tilt cards as HTML, newest first."""
    if not POSTS:
        return '<p class="empty">Nothing posted yet - your tilted shapes will appear here.</p>'
    cards = []
    for post in posts_for_page(page):
        text = format_text(post["text"])  # v1.5.7: escape set, see readme.md
        tilt = f'{post["tilt"]}deg'
        attach = post.get("attach")
        emoji_cls = " has-emoji" if any(ord(ch) > 0xFFFF for ch in post["text"]) else ""
        extra = ""
        # v1.5.4: hover a tilt -> small cross in its upper-right corner
        delete_btn = '<button class="del" title="Delete this tilt">&#10005;</button>'
        if attach:
            if attach["is_image"]:
                # v1.5.3: hover a picture -> download icon in its right-bottom corner
                # v3.0.0RC5: one metadata line (pymediainfo, fail-soft) between the name and the picture
                # (same spot as the container mediainfo line) + filename download link, same pattern as every format
                meta_line = ""
                try:
                    tbm = _plugin_map_get().get("tb_media") or importlib.import_module("tb_media")
                    meta_line = tbm.photo_meta(os.path.join(DATA_FOLDER, attach["name"]), attach["name"])
                except Exception:
                    meta_line = ""
                meta_html = (f'<div class="tb-media-meta">{html.escape(meta_line)}</div>') if meta_line else ""   # v3.0.0RC5: styling in the one shared CSS rule
                extra = (f'{meta_html}'
                         f'<span class="attach-img"><img class="preview" '
                         f'src="{html.escape(attach["url"])}" alt="{html.escape(attach["name"])}">'
                         f'<a class="dl" href="{html.escape(attach["url"])}" '
                         f'download="{html.escape(attach["name"], quote=True)}" '
                         f'title="Download">&#11015;</a></span>'
                         f'<a class="download" href="{html.escape(attach["url"])}" '
                         f'{_tb_dl_attrs(attach)}>'
                         f'\U0001F4C4 {html.escape(attach["name"])}{_tb_finfo(attach)}</a>')
            elif attach.get("preview"):
                # v2.3.0: in-card preview slot (renderer below) + download link always kept
                ptype = html.escape(attach["preview"])
                extra = (f'<span class="preview-slot" data-type="{ptype}" '
                         f'data-url="{html.escape(attach["url"])}"></span>'
                         f'<a class="download" href="{html.escape(attach["url"])}" '
                         f'{_tb_dl_attrs(attach)}>'
                         f'\U0001F4C4 {html.escape(attach["name"])}{_tb_finfo(attach)}</a>')
            else:
                # v3.0.0RC6: no picture/preview (file_preview:0) but the facts route still answers -
                # one .tb-media-meta line above the download link; boot() fills [data-meta-url] via JS
                # (plain fetch, no plugin import here, so previews-off stays zero-dependency).
                meta_html = (f'<div class="tb-media-meta" data-meta-url="{html.escape(attach["url"])}"></div>'
                             if attach.get("meta") else "")
                extra = (f'{meta_html}'
                         f'<a class="download" href="{html.escape(attach["url"])}" '
                         f'{_tb_dl_attrs(attach)}>'
                         f'\U0001F4C4 {html.escape(attach["name"])}{_tb_finfo(attach)}</a>')
        # v1.23.0: rating row, always visible (counts are shared content),
        # positioned just left of the delete cross - structure here, theme
        # visuals in the stylesheets; zero counts render no badge at all.
        counts = post.get("rating") or [0, 0, 0, 0]
        rate_icons = (("up", "\U0001F44D", "Rate up"), ("down", "\U0001F44E", "Rate down"),
                      ("heart", "\u2764\uFE0F", "Love it"), ("smile", "\U0001F600", "Funny"))
        rate_btns = " ".join(
            f'<button class="rate-btn" data-icon="{name}" title="{title}">{glyph}'
            + (f"<b>{c}</b>" if c else "") + "</button>"
            for (name, glyph, title), c in zip(rate_icons, counts))
        rate_row = f'<span class="rate">{rate_btns}</span>'
        # the button's identity rides on data-* so one click handler can serve
        # every card - quote=True keeps quotes/newlines inside the attribute
        attach_name = html.escape(attach["name"], quote=True) if attach else ""
        icard = ' data-icard' if (attach and attach.get("preview") in ("ico", "exe")) else ""  # v2.4.x
        cards.append(f'<div class="tilt{emoji_cls}{icard}" data-c="{post["color"]}" style="--tilt: {tilt} "'
                     f'data-text="{html.escape(post["text"], quote=True)}"'
                     f'data-attach="{attach_name}"'
                     f'data-id="{html.escape(str(post.get("id", "")), quote=True)}">{rate_row}{delete_btn}'
                     f'<span class="text">{text}</span>{extra}</div>')
    return "\n".join(cards)


def _header_html() -> str:
    """Optional page-top frame (v1.15.0). `header.<style>.html` wins when present,
    otherwise plain `header.html`. Read fresh on every request, so editing the
    file shows up on a normal browser refresh — no server restart needed.
    No header file = an empty string and the board renders exactly as before."""
    for name in (f"header.{STYLE_NAME}.html", "header.html"):
        path = os.path.join(BASE_DIR, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                return f.read()
        except OSError as exc:  # unreadable/corrupt header must never kill the board
            log.warning("could not read %s: %s", path, exc)
    return ""


def _visitor_from_cookie(cookie_header: str) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    """v1.27.0: decode the 'tiltboard' cookie written by the settings box - an encoded
    query string (name=..&style=..&cols=..&rows=..&rot=..) carrying only values that differ from
    defaults. Missing or unreadable parts stay None, so a log line shows exactly what this
    browser remembers."""
    out = {"name": None, "style": None, "cols": None, "rows": None, "rot": None}
    for part in (cookie_header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == "tiltboard" and value:
            fields = parse_qs(unquote(value))  # one unquote: JS encodes the query string once
            for field in out:
                if field in fields:
                    out[field] = fields[field][0]
    return out["name"], out["style"], out["cols"], out["rows"], out["rot"]


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes = b"", headers=None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_stream(self, status: int, fileobj, length: int, headers=None) -> None:
        """v2.0.0 sync: stream an open binary handle without buffering it in RAM - /files/
        uses this for full downloads and 206 partials so a multi-GB attachment is never
        materialized as one bytes object (a plain _send would read the whole file first)."""
        self.send_response(status)
        self.send_header("Content-Length", str(length))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        sent = 0
        try:
            while sent < length:  # bounded writes - the loop exits on short read / EOF too
                chunk = fileobj.read(min(STREAM_BUF, length - sent))
                if not chunk:
                    break
                self.wfile.write(chunk)
                sent += len(chunk)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # client aborted mid-stream (tab closed, refresh during download): WinError 10054
            # surfaces as ConnectionResetError, 10053 as ConnectionAbortedError - neither a fault.
            log.info("client %s dropped stream at byte %d/%d - ignored",
                     self.client_address[0], sent, length)

    def _css_for(self, name_param: str | None) -> tuple[bytes, bool]:  # (css_bytes, ok)
        """Resolve a /style.css request: an explicit ?name= overrides the config
        default. Unknown names fall back to the configured theme."""
        if name_param and os.path.isfile(os.path.join(STYLES_DIR, f"{name_param}.css")):
            with open(os.path.join(STYLES_DIR, f"{name_param}.css"), encoding="utf-8") as f:
                return f.read().encode("utf-8"), True
        return STYLE_CSS.encode("utf-8"), not name_param

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        self._quiet_401 = False  # v2.1.5: per-request flag, set by the auth gate and read/cleared by log_message
        # v2.0.0 sync handshake - the single endpoint a peer server calls for a full diff.
        if path == "/sync/state":
            self._handle_sync_state()
            return
        if AUTH_ENABLED and path.startswith(("/search", "/posts", "/files/")):
            # v2.1.0: data routes need a valid role; the shell page stays open so its baked-in
            # flag can render the login dialog before anything is served to unauthenticated users
            if _auth_role(self.headers.get("Cookie") or "") is None:
                # v2.1.5: a stale tab with an invalidated cookie polls /posts every 3 seconds (once per
                # minute when the browser throttles it in the background) - that expected 401 gets demoted
                # to debug-only by log_message via this flag; other routes' 401s stay at WARNING level
                self._quiet_401 = path == "/posts"
                self._send(401, json.dumps({"ok": False, "error": "login required"}).encode("utf-8"),
                           {"Content-Type": "application/json", "Cache-Control": "no-store"})
                return
        if path in ("/", "/index.html"):
            role_now = _auth_role(self.headers.get("Cookie") or "")  # 'full' on open boards, else 'full'/'ro'/None
            # v2.1.x: no valid cookie -> same shell page with the card area baked empty; the
            # script at <body> start then reveals the themed login overlay (composer, search and
            # pagers stay hidden until /login succeeds and location.replace('/') re-enters here).
            locked = AUTH_ENABLED and role_now is None
            # v1.27.0: who's here - client address plus whatever this browser has stored
            host, port_no = self.client_address[0], self.client_address[1]
            n_v, s_v, c_v, r_v, t_v = _visitor_from_cookie(self.headers.get("Cookie") or "")
            if n_v or s_v or c_v or r_v or t_v:
                log.info("page opened by %s:%d - name=%s style=%s cols=%s rows=%s rot=%s",
                         host, port_no, n_v, s_v, c_v, r_v, t_v)
            else:
                log.info("page opened by %s:%d (first visit or cleared cookies - defaults apply from config.json)",
                         host, port_no)
            query_page = parse_qs(parsed.query).get("page", ["1"])[0]
            try:  # ?page=N picks the page to show; garbage falls back to page 1
                requested = min(max(int(query_page), 1), total_pages())
            except ValueError:
                requested = 1
            pager = "" if locked else render_pager(requested, total_pages())
            page = PAGE.replace("__POSTS__", "" if locked else render_posts(requested))
            page = (page.replace("__ARROWS_TOP__", pager).replace("__ARROWS_BOTTOM__", pager))
            page = (page.replace("__HEADER__", _header_html())           # optional top frame
                    .replace("__DEFAULT_STYLE__", STYLE_NAME)      # dropdown default
                    .replace("__DEFAULT_ROWS__", str(ROWS))
                    .replace("__DEFAULT_COLUMNS__", str(COLUMNS))
                    .replace("__SLOW_UPLOAD__", str(SLOW_UPLOAD))       # v1.22.0: slow-network upload switch
                    .replace("__DEFAULT_ROTATION__", "0" if ROTATION_OFF else "1"))  # v3.2.0rc3: server default for the per-visitor Rotation checkbox
            # role_now was computed at the top of this branch; locked visitors see only the overlay.
            page = page.replace("__AUTH_MODE__", "true" if locked else "false")
            page = page.replace("__RO_ROLE__", str(role_now == "ro").lower())  # v2.1.0: hide composer + delete crosses
            page = page.replace("__NO_DEL__", str(bool(AUTH_SUPER) and role_now != "sup").lower())  # v2.6RC1: bool() first - empty pass_supervisor must emit false, not an empty string
            page = page.replace("__AUTH_ENABLED__", "true" if AUTH_ENABLED else "false")  # v2.1.x: Login button visibility
            page = page.replace("__TB_DT__", _tb_dt_order()[0]).replace("__TB_DSEP__", _tb_dt_order()[1])  # v3.2.0rc1 round 2: culture date order/separator for the card labels' tbDt()
            body = page.encode("utf-8")
            # v1.18.1: no-store - the grid (rows/cols) and all settings logic live in this
            # document's inline JS, so a heuristically cached copy would silently ignore the
            # visitor's cookie preferences while server-side things (style) kept working.
            self._send(200, body, {"Content-Type": "text/html; charset=utf-8",
                                   "Cache-Control": "no-store"})
        elif path == "/style.css":
            name_param = parse_qs(parsed.query).get("name", [None])[0]  # per-visitor theme
            body, ok = self._css_for(name_param)
            if not ok:  # unknown theme requested explicitly -> plain 404
                self._send(404, b"")
                return
            self._send(200, body, {"Content-Type": "text/css", "Cache-Control": "no-store"})
        elif path == "/favicon.ico":  # v1.27.0: tab icon - also ends the default 404 warning storm
            try:
                with open(FAVICON_PATH, "rb") as f:
                    self._send(200, f.read(), {"Content-Type": "image/x-icon",
                                               "Cache-Control": "public, max-age=86400"})
            except OSError:  # icon missing on this install -> plain 404 as before
                self._send(404, b"Not found")
        elif path == "/styles":  # theme list for the settings dropdown
            self._send(200, STYLES_JSON, {"Content-Type": "application/json"})
        elif path == "/search":  # v1.14.0: live filter of chat.txt (n:/u: name, f: file, c: body)
            q = parse_qs(parsed.query).get("q", [""])[0].strip()
            self._send(200, json.dumps({"posts": search_posts(q)}).encode("utf-8"),
                       {"Content-Type": "application/json", "Cache-Control": "no-store"})
        elif path == "/posts":  # JSON snapshot for the client-side poller
            query_page = parse_qs(parsed.query).get("page", ["1"])[0]
            rows, cols = grid_from_query(parsed.query)  # v1.7.0: per-visitor page size
            size = rows * cols
            try:
                requested = min(max(int(query_page), 1), total_pages(size))
            except ValueError:
                requested = 1
            newest_first = posts_for_page(requested, size)  # attach included when present
            # v1.7.0: the poller needs len(POSTS) to count its own pages -
            # one page of JSON alone cannot say "page 2 exists".
            body = json.dumps({"total": len(POSTS), "posts": newest_first}).encode("utf-8")
            self._send(200, body, {"Content-Type": "application/json", "Cache-Control": "no-store"})
        elif path.startswith("/libs/"):   # v2.3.0: preview libraries (pdf.js / mammoth / marked) from <app-folder>/libs/
            name = unquote(path[len("/libs/"):])
            root = os.path.realpath(LIBS_DIR)
            real = os.path.realpath(os.path.join(root, name))  # traversal guard (same rule as /logo/, /files/)
            try:
                contained = os.path.commonpath([real, root]) == root
            except ValueError:      # cross-drive / UNC-vs-local mismatch -> outside folder
                contained = False
            if not contained or not os.path.isfile(real):
                self._send(404, b"Not found")
                return
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            if name.lower().endswith((".js", ".mjs")):   # v2.8rc1: dynamic import() of the vendored ESM bundle is MIME-gated - Python's mimetypes table misses .mjs and Chrome refuses an octet-stream module outright
                ctype = "text/javascript"
            with open(real, "rb") as f:
                body = f.read()
            # version-pinned files: cache them for a year, re-validated only on app update
            self._send(200, body, {"Content-Type": ctype,
                                   "Cache-Control": "public, max-age=31536000"})
        elif path.startswith(("/wmf/", "/ico/", "/exe/", "/icl/")):  # v2.4.x: GDI+ raster previews (.wmf/.ico/.exe); v3.0.0RC5: +.icl
            self._gdi_preview(path)
        elif path.startswith("/media/"):  # v3.0.0RC1 stage 3: ffmpeg webm transcode for the stage-2 containers, big card only
            self._ffmpeg_preview(path)
        elif path.startswith(("/psd/", "/tif/", "/tiff/", "/tga/", "/pcx/", "/raw/", "/fits/")):   # v2.8rc1 + rc2: Pillow-rasterised bitmaps, camera RAW via lazy rawpy, and uncompressed FITS through the pure-stdlib reader
            self._pil_preview(path)
        elif path.startswith("/logo/"):  # v1.16.1: static assets for header.html from <app-folder>/logo/
            name = unquote(path[len("/logo/"):])
            root = os.path.realpath(os.path.join(BASE_DIR, "logo"))
            real = os.path.realpath(os.path.join(root, name))  # traversal guard (same rule as /files/):
            try:
                contained = os.path.commonpath([real, root]) == root
            except ValueError:      # cross-drive / UNC-vs-local mismatch -> outside folder
                contained = False
            if not contained or not os.path.isfile(real):
                self._send(404, b"Not found")
                return
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            with open(real, "rb") as f:
                body = f.read()
            self._send(200, body, {"Content-Type": ctype})  # inline: <img> in the header renders it
        elif path.startswith("/files/"):
            name = unquote(path[len("/files/"):])
            real = os.path.realpath(os.path.join(DATA_FOLDER, name))  # traversal guard:
            root = os.path.realpath(DATA_FOLDER)
            try:
                contained = os.path.commonpath([real, root]) == root
            except ValueError:      # cross-drive / UNC-vs-local mismatch -> outside folder
                contained = False
            if not contained or not os.path.isfile(real):
                self._send(404, b"Not found")
                return
            # v2.5: ?list=1 asks for the in-card preview of an archive - a generated text/plain listing, never raw bytes (plain download stays unchanged).
            # Gate = PREVIEW_TYPES' archive extensions (.zip/.tar/.tgz/.gz/.7z/.rar/.cab/.iso/.msi) OR _is_archive_name() - the name check still catches
            # split-volume parts like .zip.001 whose bare extension is not in the map, so both classifications stay in sync.
            qs = parse_qs(parsed.query)
            if name.lower().endswith(".eml") and qs.get("eml") == ["1"]:
                # v3.0.0RC6: ?eml=1 = the pretty mail view (complete html doc for the sandboxed iframe) -
                # header block + html/plain body + attachment list; &full=1 lifts the 20-line cap on the big card
                try:
                    eml_doc = _eml_listing(real, name, full=(qs.get("full") == ["1"]))
                except Exception as e:
                    log.warning("eml preview of %s failed: %s", name, e)
                    eml_doc = (b"<!doctype html><meta charset=utf-8><body style=\"background:transparent;color:inherit\">"
                               b"<pre style=\"white-space:pre-wrap;margin:0;font:20px monospace\">%s</pre>"
                               % html.escape("eml preview failed (%s) - download below" % e).encode())
                self._send(200, eml_doc, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"})
                return
            if PREVIEW_TYPES.get(os.path.splitext(name)[1].lower()) == "office_text" and qs.get("office") == ["1"]:
                # v2.7RC1 tier A: the preview slot loads a server-generated FORMATTED html fragment (span-level font size/
                # bold/italic/color, slide separators), never raw binary; &full=1 lifts the 20-row card budget for the zoom view
                try:
                    office_html = _office_text_listing(real, name, full=(qs.get("full") == ["1"]))
                except Exception as e:
                    office_html = f"listing failed ({e}) - download below"
                self._send(200, office_html.encode("utf-8"),
                           {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"})
                return
            if ((PREVIEW_TYPES.get(os.path.splitext(name)[1].lower()) == "archive" or _is_archive_name(name))
                    and qs.get("list") == ["1"]):  # v2.5 gate unchanged; &full=1 (v2.6rc2 zoom view) lifts the card's line budget
                try:  # fail-soft: a listing problem degrades to a note, never a 404 the browser can't display
                    listing_text, _ok = _archive_listing(real, name, full=(qs.get("full") == ["1"]))
                except Exception as e:
                    listing_text = f"listing failed ({e}) - download below"
                self._send(200, listing_text.encode("utf-8"),
                           {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"})
                return
            # v3.0.0RC1 stage 2: ?mediainfo=1 on the browser-unplayable containers (.avi/.mkv/.mka/.wma/.mpg/.mpeg) -
            # the card slot loads one server-generated metadata line (duration/codec/resolution via lazy pymediainfo),
            # never raw bytes; big card offers the ffmpeg transcode on top of it in stage 3.
            # v3.0.0RC5: the guard widens - native playable media (.mp4/.mp3/...) now answer ?mediainfo=1 too (the
            # card JS fetches the same one-line facts to display under the player), and pictures answer it as well
            # (photo_meta: resolution + EXIF facts, empty string = no line). tb_media is reached directly for both
            # families - _plugin_map only carries the stage-2 SUPPORTS list.
            # v3.0.0RC5: archives answer it too - one facts line (file count, raw→stored + ratio, method) via
            # _archive_info_line, the same .tb-media-meta slot the pictures/media use; "" = no line.
            _extm = os.path.splitext(name)[1].lower()
            if qs.get("mediainfo") == ["1"] and _mediainfo_supported(_extm, name):   # v3.0.0RC6: one shared eligibility check (helper above describe_attach) - a card's "meta" flag always means this route answers; v3.0.0RC5c: icl rides the GDI-preview path too, so it must answer ?mediainfo=1 like its siblings
                if not MEDIAINFO_ON:                  # v3.0.0RC5: "mediainfo": 0 -> empty line everywhere; the card JS drops empty text, so no strip is shown
                    self._send(200, b"", {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"})
                    return
                try:  # fail-soft: a metadata problem degrades to a note, never a 404 the browser can't display
                    _mmod = _plugin_map_get().get(_extm)
                    if _mmod is None:   # natives/images: tb_media itself is the metadata reader
                        try:
                            _mmod = importlib.import_module("tb_media")
                        except Exception:
                            _mmod = None
                    if PREVIEW_TYPES.get(_extm) == "archive" or _is_archive_name(name):
                        meta_line = _archive_info_line(real, name)
                    elif _extm in (".exe", ".dll"):
                        # v3.0.0RC5: PE version resource - pure-stdlib parse, no library needed
                        meta_line = _exe_info_line(real)
                    elif _extm in PICTURE_EXTS:
                        # v3.0.0RC5b: pictures are ALWAYS read via tb_media.photo_meta - the plugin map may carry
                        # a format module instead (.nrw -> tb_raw, .fits -> tb_fits) and those have no photo_meta
                        if _mmod is not None and hasattr(_mmod, "photo_meta"):
                            meta_line = _mmod.photo_meta(real, name)
                        else:
                            try:
                                meta_line = importlib.import_module("tb_media").photo_meta(real, name)
                            except Exception:
                                meta_line = ""
                    else:
                        meta_line = _mmod.meta(real, name) if _mmod else ""  # v3.0.0RC5: no reader -> no line (JS hides empty metas)
                except Exception as e:
                    meta_line = f"metadata failed ({e}) - download below"
                self._send(200, meta_line.encode("utf-8"),
                           {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"})
                return
            # v2.6rc2: ?preview=1 on .html/.htm - the preview iframe loads this WRAPPED copy, not the raw file.
            # user-select:none lives INSIDE the framed document (a sandboxed frame ignores every parent-page CSS rule,
            # which is exactly why double-clicking empty space kept selecting text before), plus an injected mousedown detector: two presses within ~1s close the card (the OS 'dblclick'
            # event only exists for faster double-taps, which is why closing used to fail sometimes) and its preventDefault
            # swallows native text-selection at the root. Byte-level splice, no decoding - windows-1250 / cp936 originals keep their bytes intact; the response
            # declares its charset explicitly (meta scan) instead of leaving encoding to browser auto-detection.
            # Plain downloads and Range sync take the untouched stream path below; only this query-flagged view wraps.
            if qs.get("preview") == ["1"] and name.lower().endswith((".html", ".htm")):
                if os.path.getsize(real) <= 16 * 1024 * 1024:   # same ceiling as the JS TEXT_CAP - over it, fall through raw
                    with open(real, "rb") as f:
                        raw = f.read()
                    # v2.6rc2 fix: national characters were lost because a bare Content-Type leaves encoding to browser luck.
                    # Scan the first 4KB for a charset declaration (HTML5 requires it early) and say so explicitly;
                    # BOM-prefixed files are handled natively by the parser before any meta is even read.
                    mcs = re.search(rb"charset\s*=\s*[\"']?\s*([A-Za-z0-9_\-]+)", raw[:4096], re.IGNORECASE)
                    ctype = "text/html; charset=" + mcs.group(1).decode("ascii") if mcs else "text/html"
                    # v2.6rc2 fix: dblclick-inside-frame can't reach the parent by ANY event path (opaque sandbox origin),
                    # so the splice now carries a tiny forwarder script too - postMessage is the one channel that crosses an
                    # opaque frame; the preview iframe keeps only allow-scripts, never allow-same-origin, so this glue runs
                    # in full isolation with zero parent-DOM escape. UTF-16 files get the glue re-encoded to match their BOM,
                    # otherwise ASCII bytes inside a 2-byte stream would corrupt the first run of the document.
                    # v2.6rc2 round 2: the marker is now DIRECTIONLESS ("tb-dbl") because a dblclick inside a SMALL card must
                    # OPEN the zoom too - and native events never cross an opaque sandbox boundary, so ONLY this postMessage can
                    # ever carry the gesture up; the parent resolves open-vs-close from its own state. Guard list shrank to media
                    # only: inputs/labels/contenteditable were the leak zones (a saved copy of Tiltboard itself - full of <input>
                    # and <label> - kept word-selecting through them), and a preview file has no business taking caret focus anyway.
                    # v2.6rc2 round 3: the button guard was INVERTED in round 2 ("!e.button" returns on primary clicks, where
                    # button===0) - left mousedowns never reached preventDefault or postMessage, which is why html frames kept
                    # selecting text and stayed dblclick-dead in both directions despite clean splices. Now: skip non-primary.
                    # v2.6rc3: the big-card selection switch reaches this doc through the ONLY channel that crosses an opaque sandbox origin -
                    # parent posts {tbSel:boolean}, the glue mirrors it onto an <html> class (CSS flips user-select for every descendant), and while
                    # set BOTH event handlers go fully silent so native drag + dblclick-word selection work unimpeded; copies already loaded keep their old behaviour until reloaded.
                    # v3.0.0RC6: the glue (tbSel mirror + tb-dbl detector + anchoring) is one shared constant, _TB_FRAME_GLUE -
                    # the same bytes the eml doc carries whole; only the encoding dance below is html-route specific.
                    style = _TB_FRAME_GLUE
                    bom = 2 if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else 0
                    if bom:                                            # UTF-16 doc - ASCII patterns can never match its bytes, so the splice always lands right after its own BOM and the glue must speak UTF-16 too or it corrupts the first run of the document
                        style = style.decode("ascii").encode("utf-16-le" if raw[:2] == b"\xff\xfe" else "utf-16-be")   # no second BOM emitted - the file's stays at byte 0
                    m = re.search(rb"</head>", raw, re.IGNORECASE)      # splice point: before </head>, else before <body>, else just past the BOM (bare fragment)
                    if not m:
                        m = re.search(rb"<body", raw, re.IGNORECASE)
                    pos = max(m.start(), bom) if m else bom             # never land under a BOM; browser synthesizes html/head/body around a bare fragment too
                    self._send(200, raw[:pos] + style + raw[pos:],
                               {"Content-Type": ctype, "Cache-Control": "no-store"})
                    return
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            size = os.path.getsize(real)
            # v2.0.0: a Range request means the caller already holds the first N bytes and wants
            # only the rest - that is the resume primitive the sync worker uses for interrupted
            # downloads (and it lets any HTTP client resume an attachment after a network loss).
            start = 0
            rmatch = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", "") or "")
            if rmatch and rmatch.group(1).isdigit():
                start = max(int(rmatch.group(1)), 0)
                end_inclusive = int(rmatch.group(2)) if rmatch.group(2) else size - 1
                end_inclusive = min(end_inclusive, size - 1)
            else:
                end_inclusive = size
            ranged = bool(rmatch)
            remaining = (end_inclusive - start + 1) if ranged else size  # bytes this request wants
            with open(real, "rb") as f:
                if ranged and start > 0:  # skip the bytes we already have on the other side
                    f.seek(start)
                # v2.4.x: a raw Czech/Chinese filename used to crash send_header here - latin-1
                # cannot encode ř/ě/č and the whole response died with zero bytes (browser saw
                # "Failed to fetch"). UTF-8 -> latin-1 smuggling is what every Windows browser expects.
                quoted = name.replace("\\", "\\\\").replace('"', '\\"').encode("utf-8").decode("latin-1")
                # v2.4.x: html files must go out WITHOUT the attachment header - a browser that
                # navigates an inline frame to such a URL paints nothing (the card showed only its
                # background color). Saving still works: the card's <a download="..."> forces it.
                dispo = {} if name.lower().endswith((".html", ".htm")) else {"Content-Disposition": f'attachment; filename="{quoted}"'}
                if ranged:  # 206 partial content - the peer appends to its .part and resumes from start
                    self._send_stream(206, f, remaining, {"Content-Type": ctype, **dispo,
                                                          "Content-Range": f"bytes {start}-{end_inclusive}/{size}",
                                                          "Accept-Ranges": "bytes"})
                else:  # full file - streamed too, never buffered whole in RAM
                    self._send_stream(200, f, remaining, {"Content-Type": ctype, **dispo,
                                                           "Accept-Ranges": "bytes"})
        else:
            self._send(404, b"Not found")

    def _gdi_preview(self, path: str) -> None:
        """v2.4.x: serve /wmf/, /ico/ and /exe/ as cached PNG previews (native size).

        Rasterize first when the cache is missing or stale (an early 404 on a cold cache would
        make conversion unreachable), then verify what actually exists before serving.
        Every failure is logged with full evidence - a 404 here is exactly what turns a card
        into 'preview unavailable', so the log must name the reason."""
        ext = path.split("/")[1]
        name = unquote(path[len(ext) + 2:])
        real = os.path.realpath(os.path.join(DATA_FOLDER, name))
        root = os.path.realpath(DATA_FOLDER)
        try:
            contained = os.path.commonpath([real, root]) == root
        except ValueError:
            contained = False
        if not contained or not (real.lower().endswith("." + ext)
                                 or (ext == "exe" and real.lower().endswith(".dll"))):  # v3.0.0RC5: .dll cards are routed to /exe/ (same PE extractor)
            log.warning("%s preview 404 for %r - not in data/ or extension mismatch", ext, name)
            self._send(404, b"Not found")
            return
        cache_dir = os.path.join(BASE_DIR, "_cache", ext)
        cached = os.path.realpath(os.path.join(cache_dir, os.path.basename(name) + ".png"))
        if not os.path.isfile(real):
            log.warning("%s preview 404 for %r - file missing in data/", ext, name)
            self._send(404, b"Not found")
            return
        if not (os.path.isfile(cached) and os.path.getmtime(cached) >= os.path.getmtime(real)):
            try:
                os.makedirs(cache_dir, exist_ok=True)
                if ext == "exe":  # v3.0.0RC6: real .rsrc tree parse first (biggest RT_GROUP_ICON) -
                                  # the raw byte scanner below only finds stray DIB blobs and can win with garbage
                    ok = False
                    png = self._pe_icon_png(real)
                    if png:
                        with open(cached, "wb") as f:
                            f.write(png)
                        ok = True
                    if not ok:  # v3.0.0RC5: biggest embedded icon from raw .rsrc (PNG or DIB+mask)
                        raw = self._wrap_ex_icon_blob(self._extract_first_ex_icon(real))
                        if raw:
                            with open(cached + ".raw", "wb") as f:
                                f.write(raw)
                            ok = self._gdi_rasterize(cached + ".raw", cached)
                    if not ok:  # extractor found nothing (stripped .rsrc) -> Explorer-style fallback
                        ok = self._gdi_rasterize(real, cached)
                    if not ok:  # v3.0.0RC6: last resort - the shell's own icon (dll icons often live in the icon cache, not raw .rsrc bytes)
                        blob = self._shell_icon_png(real)
                        if blob:
                            with open(cached, "wb") as f:
                                f.write(blob)
                            ok = True
                    if not ok:
                        log.warning("exe preview of %s failed - no usable embedded icon", name)
                elif ext == "ico":    # v3.0.0RC6: scan ICONDIR for the biggest entry FIRST
                                      # (GDI+ ExtractAssociatedIcon only returns the 16x16);
                                      # _largest_ico_image_bytes returns PNG entries verbatim or
                                      # re-packs the biggest DIB into a single-image ICONDIR
                    embedded = self._largest_ico_image_bytes(real)
                    if embedded:
                        with open(cached + ".raw", "wb") as f:
                            f.write(embedded)
                        ok = self._gdi_rasterize(cached + ".raw", cached)
                    else:  # no usable ICONDIR raster -> last resort, GDI+ FromFile on the file itself
                        ok = self._gdi_rasterize(real, cached)
                    if not ok:
                        log.warning("ico preview of %s failed: no embedded raster image", name)
                elif ext == "icl":   # v3.0.0RC5: MS Installer icon library (MS-CAB of DIBs) -
                                     # decompress, pick the biggest DIB, re-pack + rasterise like .ico
                    embedded = self._largest_icl_image_bytes(real)
                    if embedded:
                        embedded = self._wrap_ex_icon_blob(embedded)  # GDI+ needs ICONDIR, not a bare DIB
                    if not embedded:
                        log.warning("icl preview of %s failed: no embedded DIB image", name)
                    else:
                        with open(cached + ".raw", "wb") as f:
                            f.write(embedded)
                        self._gdi_rasterize(cached + ".raw", cached)  # re-encode via memory stream
                else:      # wmf
                    if not self._gdi_rasterize(real, cached):
                        log.warning("wmf preview of %s failed - GDI+ FromFile rejected it", name)
            except Exception as e:  # conversion crashed -> client falls back to download-only
                log.warning("%s preview of %s failed: %s: %s", ext, name,
                            type(e).__name__, str(e).strip()[:300])
        if not (os.path.isfile(cached)
                and cached.startswith(os.path.realpath(cache_dir) + os.sep)):  # traversal guard
            log.warning("%s preview 404 for %r after conversion - cache empty", ext, name)
            self._send(404, b"Not found")
            return
        with open(cached, "rb") as f:
            body = f.read()
        self._send(200, body, {"Content-Type": "image/png", "Cache-Control": "public, max-age=86400"})

    def _ffmpeg_preview(self, path: str) -> None:
        """v3.0.0RC1 stage 3: serve /media/ as a browser-playable transcode (webm) of the
        containers stage 2 could only describe (.avi/.mkv/.mka/.wma/.mpg/.mpeg).

        v3.0.0RC2: EVERY card probes this route (the small card upgrades too). Detection order:
        ffmpeg on PATH, then the static-ffmpeg wheel (lazy import; zero-dependency contract holds -
        no binary and no wheel = one honest 404 and the card stays metadata + download). The
        transcode is cached under _cache/media/<name>.webm with the same mtime-stale rule as the
        GDI+ previews. The encode runs on a daemon thread - the .part.webm is the lock - so a
        90-minute movie no longer blocks a request thread for minutes; re-requests while it
        encodes get 503 and the client polls patiently instead of giving up."""
        name = unquote(path[len("/media/"):])
        real = os.path.realpath(os.path.join(DATA_FOLDER, name))
        root = os.path.realpath(DATA_FOLDER)
        try:
            contained = os.path.commonpath([real, root]) == root
        except ValueError:
            contained = False
        if not contained or not real.lower().endswith(MEDIAINFO_EXTS):
            log.warning("media transcode 404 for %r - not in data/ or not a stage-2 container", name)
            self._send(404, b"Not found")
            return
        if not os.path.isfile(real):
            log.warning("media transcode 404 for %r - file missing in data/", name)
            self._send(404, b"Not found")
            return
        cache_dir = os.path.join(BASE_DIR, "_cache", "media")
        cached = os.path.realpath(os.path.join(cache_dir, os.path.basename(name) + ".webm"))
        if not (os.path.isfile(cached) and os.path.getmtime(cached) >= os.path.getmtime(real)):
            _mmod = _plugin_map_get().get(os.path.splitext(name)[1].lower())   # v3.0.0RC4: tb_media owns ffmpeg detection + the encode
            ff = _mmod.find_ffmpeg(name) if _mmod else None
            if not ff and not _mmod:
                log.warning("media transcode of %s: no tb_media plugin loaded - card stays metadata + download", name)
            if ff:
                os.makedirs(cache_dir, exist_ok=True)
                tmp = cached + ".part.webm"
                with _MEDIA_ENC_LOCK:
                    already = os.path.isfile(tmp)
                    if not already:
                        open(tmp, "wb").close()   # the lock file: whoever creates it owns the encode
                if not already:
                    threading.Thread(target=_mmod.encode, args=(ff, real, tmp, cached, name),
                                     daemon=True).start()
            # 503 (not 404) while an encode runs or no ffmpeg exists - the client polls patiently
            if not os.path.isfile(cached):
                self._send(503, b"transcode in progress or unavailable - download below")
                return
        with open(cached, "rb") as f:
            size = os.path.getsize(cached)
            # v3.0.0RC2: honor Range. The probe is a 1-byte request - without this it dragged the
            # whole 651MB body and aborted ("dropped stream" flood per probe), and the <video>
            # element needs the TAIL of a non-faststart webm (Cues) for duration/seek: a 200-from-0
            # answer made the browser retry, abort and stall the player. Same 206 shape as /files/.
            rmatch = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", "") or "")
            if rmatch:
                start = max(int(rmatch.group(1)), 0)
                if start >= size:
                    self._send(416, b"", {"Content-Range": f"bytes */{size}"})
                    return
                end_inclusive = min(int(rmatch.group(2)) if rmatch.group(2) else size - 1, size - 1)
                f.seek(start)
                self._send_stream(206, f, end_inclusive - start + 1,
                                  {"Content-Type": "video/webm",
                                   "Content-Range": f"bytes {start}-{end_inclusive}/{size}",
                                   "Accept-Ranges": "bytes", "Cache-Control": "public, max-age=86400"})
            else:
                self._send_stream(200, f, size,
                                  {"Content-Type": "video/webm", "Accept-Ranges": "bytes",
                                   "Cache-Control": "public, max-age=86400"})

    @staticmethod
    def _largest_ico_image_bytes(ico_path) -> bytes | None:
        """v2.4.x: biggest embedded raster of a .ico (multi-image files keep every size).

        PNG-compressed entries come back as-is; classic BITMAPINFOHEADER images are re-packed
        with an ICONDIR so GDI+ can load them from memory. None = no usable raster inside."""
        import struct
        try:
            with open(ico_path, "rb") as f:
                data = f.read()
            if len(data) < 6 or data[:4] != b"\x00\x00\x01\x00":
                return None
            count = struct.unpack("<H", data[4:6])[0]
            best, best_w = None, 0
            for i in range(count):
                rec = data[6 + i * 16:22 + i * 16]
                if len(rec) < 16:
                    break
                w, h, _cc, _res, planes, bpp, isize, off = struct.unpack("<BBBBHHII", rec)
                real_w, real_h = (w or 256), (h or 256)
                chunk = data[off:off + isize]
                if len(chunk) < isize:
                    continue
                if chunk[:8] == b"\x89PNG\r\n\x1a\n":
                    if real_w > best_w:
                        best, best_w = bytes(chunk), real_w     # PNG entry - serve verbatim
                    continue
                ihdr_size = struct.unpack("<I", chunk[:4])[0] if len(chunk) >= 8 else 0   # BITMAPINFOHEADER biSize
                pix = chunk[ihdr_size:]
                bmp = pix + (b"\x00" * (-len(pix) & 3))   # bottom-up, rows padded to 4-byte boundary
                # re-pack as a single-image ICONDIR so GDI+ FromFile can load it from memory:
                # header Reserved(H)=0 Type(H)=1 Count(H)=1 + one full IMAGE_ICONDIRENTRY (offset=22)
                packed_entry = struct.pack("<BBBBHHII",
                                           w or 256, h or 256,
                                           struct.unpack_from("<B", rec, 2)[0],
                                           struct.unpack_from("<B", rec, 3)[0],
                                           struct.unpack_from("<H", rec, 4)[0],
                                           struct.unpack_from("<H", rec, 6)[0],
                                           len(bmp), 22)
                if real_w > best_w:
                    best, best_w = (b"\x00\x00\x01\x00" + struct.pack("<H", 1) + packed_entry + bmp), real_w
            return best
        except Exception:
            return None

    @staticmethod
    def _largest_icl_image_bytes(icl_path) -> bytes | None:
        """v3.0.0RC5: biggest DIB inside an .icl (MS Installer icon library = MS-CAB container).

        Pure stdlib (struct + zlib). The CAB's CFFILE table is walked to concatenate every
        member's decompressed bytes (typeCompress 0 = raw, 1 = MSZIP raw-deflate after a
        2-byte header), then the joined stream is scanned for BITMAPINFOHEADER DIBs exactly
        like the exe .rsrc walk - keep the largest, first-on-tie. Result goes through
        _wrap_ex_icon_blob for the ICONDIR re-pack. None = no usable DIB inside."""
        import struct, zlib
        try:
            with open(icl_path, "rb") as f:
                data = f.read()
            if len(data) < 40:
                return None
            blob = bytearray()
            if data[:4] != b"MSCF":
                # v3.0.0RC6: not a real MSCF CAB - a GUID + 36KB wrapper container whose DIBs
                # sit raw in the file (record table at 36864, 0x80000000 last-chunk flags).
                # Skip the CAB walk entirely and DIB-scan the raw bytes instead.
                blob = bytearray(data)
                return Handler._icl_pick_largest_dib(blob)
            cb_cab, coff_files = struct.unpack_from("<II", data, 8)
            if coff_files + 4 > len(data):
                return None
            n_folders = struct.unpack_from("<H", data, coff_files)[0]
            folders = []
            for i in range(n_folders):
                rec = data[coff_files + 2 + i * 14: coff_files + 16 + i * 14]
                if len(rec) < 14:
                    break
                coff_dir, type_comp, cf_data = struct.unpack_from("<IHI", rec, 0)
                folders.append((coff_dir, type_comp, cf_data))
            p = coff_files + 2 + n_folders * 14
            n_files = struct.unpack_from("<H", data, p)[0]
            p += 2
            blob = bytearray()
            for _ in range(n_files):
                flags = struct.unpack_from("<H", data, p)[0]
                p += 8                                     # FLAGS + Time1/2 + Date
                nl = data[p]; p += 1                       # name length (1-byte) + name (utf-16 when flagged)
                name = data[p:p + nl * (2 if flags & 0x0008 else 1)]
                p += nl * (2 if flags & 0x0008 else 1)
                if flags & 0x0080:                         # compressed size present (only when not fully uncompressed)
                    p += 4
                p += 4                                     # target uncomp size (ignored - folders carry it)
                folder = folders[min(struct.unpack_from("<H", data, p)[0], len(folders) - 1)]
                p += 2
                i_off, type_comp, cf_data = folder
                i = i_off
                while i < cf_data:                         # this member's RGB data is one or more chunks of its folder
                    rgci = data[i:i + 8]
                    if len(rgci) < 8:
                        break
                    c_off, c_comp, _c_uncomp = struct.unpack_from("<III", rgci, 0)
                    chunk = data[c_off:c_off + c_comp]
                    if type_comp == 1:
                        chunk = zlib.decompressobj(-15).decompress(chunk[2:])   # MSZIP: 2-byte header + raw deflate
                    blob += chunk
                    if not (c_comp & 0x80000000):
                        break                              # last chunk of the folder (no continuation bit)
                    i = c_off + c_comp
            return Handler._icl_pick_largest_dib(blob)
        except Exception as e:
            log.debug("icl extract failed for %s: %s", os.path.basename(icl_path), e)
            return None

    @staticmethod
    def _icl_pick_largest_dib(blob) -> bytes | None:
        """v3.0.0RC6: scan a byte stream for classic BITMAPINFOHEADER DIBs (same rules as the
        .rsrc / MSCF-icl walk), keep the largest by pixel count, first-on-tie."""
        import struct
        best, best_px = None, -1
        pos = blob.find(b"\x28\x00\x00\x00")
        while pos >= 0:
            if len(blob) < pos + 40:
                break
            w_, h_ = struct.unpack_from("<ii", blob, pos + 4)
            planes_, bpp_ = struct.unpack_from("<HH", blob, pos + 12)
            comp_, _nrchans = struct.unpack_from("<II", blob, pos + 16)
            if (planes_ == 1 and bpp_ in (4, 8, 24, 32) and comp_ == 0
                    and 0 < w_ <= 512 and abs(h_) <= 512):
                rowbytes = ((w_ * bpp_ + 31) // 32) * 4
                end = pos + 40 + rowbytes * abs(h_) + (((w_ + 31) // 32) * 4) * abs(h_)  # pixels + AND mask
                if end <= len(blob):
                    px_ = w_ * abs(h_)
                    if px_ > best_px:
                        best, best_px = bytes(blob[pos:end]), px_
            pos = blob.find(b"\x28\x00\x00\x00", pos + 4)
        if best is None:
            log.debug("icl: no DIB image inside container")
        return best

    @staticmethod
    def _gdi_rasterize(src: str, dst: str) -> bool:
        """v2.4.x: render a bare .wmf/.ico (GDI+ FromFile), or an executable's first embedded
        icon ([System.Drawing.Icon]::ExtractAssociatedIcon), natively sized on a white bitmap.
        No pip dependency - one external powershell process saves the result as PNG."""
        # paths arrive via -File args (ps1 stays pure ASCII) - inline interpolation broke on umlaut
        # and apostrophe file names. [System.Drawing.Icon]::ExtractAssociatedIcon is what Windows
        # Explorer itself uses for .exe icons; no PE parsing or pip deps needed.
        img_stmt = ("[System.Drawing.Icon]::ExtractAssociatedIcon($src)"
                    if src.lower().endswith((".exe", ".dll"))  # v3.0.0RC5: DLLs route here too - their icons live in the shell/icon cache, not raw-scannable .rsrc bytes, so FromFile rejects them
                    else "[System.Drawing.Image]::FromFile($src)")
        script = (
            "$src = $args[0]\r\n"
            "$dst = $args[1]\r\n"
            "try {\r\n"
            "  Add-Type -AssemblyName System.Drawing\r\n"
            f"  $img = {img_stmt}\r\n"
            "  if ($img.Width -lt 2 -or $img.Height -lt 2) { Write-Host 'FAIL: no size'; exit }\r\n"
            "  $w = [Math]::Min([int]$img.Width, 1920); $h = [int]($img.Height * $w / $img.Width)\r\n"
            "  if ($h -lt 2) { $h = 2 }\r\n"
            "  $bmp = New-Object System.Drawing.Bitmap([int]$w,[int]$h)\r\n"
            "  $g = [System.Drawing.Graphics]::FromImage($bmp)\r\n"
            "  $g.Clear([System.Drawing.Color]::White)\r\n"
            "  $g.DrawImage($img,0,0,$bmp.Width,$bmp.Height)\r\n"
            "  $bmp.Save('OUTPUT',[System.Drawing.Imaging.ImageFormat]::Png)\r\n"
            "  $g.Dispose(); $bmp.Dispose(); $img.Dispose()\r\n"
            "  Write-Host SAVED\r\n"
            "} catch { Write-Host ('FAIL: ' + $_.Exception.Message); exit }\r\n"
        ).replace("INPUT", src).replace("OUTPUT", dst)
        # unique per worker thread - two browsers converting different .wmf/.ico/.exe files at once
        # must not overwrite each other's script mid-run (ThreadingHTTPServer)
        ps1 = os.path.join(os.path.dirname(dst), "_convert_0x%x.ps1" % threading.get_ident())
        try:
            with open(ps1, "w", encoding="ascii") as f:
                f.write(script)
            r = subprocess.run(["powershell", "-NoProfile", "-File", ps1, src, dst], capture_output=True,
                               text=True, timeout=120)
        finally:
            try:
                os.remove(ps1)
            except OSError:  # powershell may still hold the handle - next run overwrites it
                pass
        if "SAVED" not in (r.stdout or ""):  # GDI+ rejected it - let the caller's fallback fire
            return False
        log.debug("gdi raster ok: %s -> png in cache", os.path.basename(src))
        return True

    _PIL_PREFIXES = {"psd": ("psd",), "tif": ("tif",), "tiff": ("tif", "tiff"),   # v2.8rc1: route prefix -> accepted real extensions (.tif/.tiff share one viewer type)
                    "tga": ("tga",), "pcx": ("pcx",),
                    "raw": tuple(RAW_EXTS),    # v2.8rc2: one /raw/ route serves the whole camera-RAW family - derived set above, never a hand list
                    "fits": ("fit", "fits")}   # v2.8rc2: stdlib FITS reader, same lazy-import + honest-fallback contract as every other preview wheel here

    def _pil_preview(self, path: str) -> None:
        """v2.8rc1: serve /psd/, /tif(f)/, /tga/ and /pcx/ as cached PNG previews.

        Same contract as _gdi_preview - cache beside the app folder, staleness by mtime,
        every failure logged so a 404 always has a named reason on the server side."""
        ext = path.split("/")[1]
        name = unquote(path[len(ext) + 2:])
        real = os.path.realpath(os.path.join(DATA_FOLDER, name))
        root = os.path.realpath(DATA_FOLDER)
        try:
            contained = os.path.commonpath([real, root]) == root
        except ValueError:
            contained = False
        real_ext = os.path.splitext(name)[1].lower().lstrip(".")
        if not contained or real_ext not in self._PIL_PREFIXES.get(ext, ()):   # extension must belong to its own route prefix
            log.warning("%s preview 404 for %r - not in data/ or extension mismatch", ext, name)
            self._send(404, b"Not found")
            return
        cache_dir = os.path.join(BASE_DIR, "_cache", real_ext)
        cached = os.path.realpath(os.path.join(cache_dir, os.path.basename(name) + ".png"))
        if not os.path.isfile(real):
            log.warning("%s preview 404 for %r - file missing in data/", ext, name)
            self._send(404, b"Not found")
            return
        if not (os.path.isfile(cached) and os.path.getmtime(cached) >= os.path.getmtime(real)):
            try:
                os.makedirs(cache_dir, exist_ok=True)
                if not self._pil_rasterize(real, cached):
                    log.warning("%s preview of %s failed - Pillow could not rasterise it", ext, name)
            except Exception as e:   # conversion crashed -> client falls back to download-only
                log.warning("%s preview of %s failed: %s: %s", ext, name,
                            type(e).__name__, str(e).strip()[:300])
        if not (os.path.isfile(cached)
                and cached.startswith(os.path.realpath(cache_dir) + os.sep)):   # traversal guard
            log.warning("%s preview 404 for %r after conversion - cache empty", ext, name)
            self._send(404, b"Not found")
            return
        with open(cached, "rb") as f:
            body = f.read()
        self._send(200, body, {"Content-Type": "image/png", "Cache-Control": "public, max-age=86400"})

    @staticmethod
    def _pil_rasterize(src: str, dst: str) -> bool:
        """v2.8rc1: .psd/.tif/.tiff/.tga/.pcx -> flattened PNG through Pillow (in-process); v2.8rc2 adds camera RAW via rawpy.

        Unlike the GDI+ path there is no subprocess - Pillow's own readers composite PSD layer stacks,
        de-palette TGA and decode classic PCX natively, and rawpy (LibRaw) demosaics the sensor data of every
        body in RAW_EXTS - preferring the embedded JPEG thumb when one exists because it skips all demosaic math.
        Both wheels import lazily inside this function: with "file_preview": 0 nothing preview-related may import at
        all, and a missing wheel degrades to one honest card line + its single warning instead of a startup crash."""
        try:
            from PIL import Image   # lazy on purpose - see the contract note above
        except ImportError:
            log.warning("bitmap preview unavailable - Pillow not importable; pip install pillow")
            return False
        ext_low = os.path.splitext(src)[1].lower().lstrip(".")
        if ext_low in ("fit", "fits"):   # v2.8rc2: uncompressed FITS through the stdlib reader above - zero install cost, no numpy, no astropy; compressed HDUs degrade to the same honest line as any unreadable file
            return _fits_rasterize(src, dst)
        im = None
        if ext_low in RAW_EXTS:   # v3.0.0RC4: the rawpy (LibRaw) demosaic math moved out of the core into the tb_raw plugin - same contract: embedded JPEG/bitmap thumb first, full postprocess() as the fallback, None when the wheel is absent (the plain Pillow path below then raises the honest named-reason 404 line)
            m = _plugin_map_get().get("." + ext_low)
            if m is not None and hasattr(m, "rasterize"):
                im = m.rasterize(src)
        if im is None:                           # non-RAW formats (and RAW when the wheel is absent) ride the plain Pillow path unchanged - UnidentifiedImageError raises into _pil_preview's named-reason log exactly as before
            im = Image.open(src)
        im.load()                                # force the full decode now (a PSD composite flattens here)
        rgb = im.convert("RGB")                  # palettes / alpha / CMYK all normalise to one storable format
        w, h = rgb.size
        if w < 2 or h < 2:
            return False
        if w > 1920:                             # same ceiling the GDI+ script applies - no multi-megapixel card images
            rgb = rgb.resize((1920, max(2, int(h * 1920 / w))), Image.LANCZOS)
        rgb.save(dst, "PNG")
        return True


    @staticmethod
    def _pe_icon_png(path: str) -> bytes | None:
        """v3.0.0RC6: biggest RT_GROUP_ICON of a PE file as PNG, parsed straight from .rsrc.

        ExtractIconExW only returns a dll's own icons for system-located/trusted files, so the
        resource directory is walked here (pure struct): collect RT_ICON blobs, take the biggest
        entry of the biggest icon group, rebuild a full ICONFILE and hand it to
        CreateIconFromResourceEx (handles both PNG-compressed and classic DIB icons). The HICON
        is rasterized with the same off-screen DC trick as the shell path. Fail-soft: None on
        anything odd and the caller keeps its ExtractIconExW / SHGetFileInfo fallbacks."""
        import struct
        import ctypes
        from ctypes import wintypes
        try:
            from PIL import Image
        except ImportError:
            return None
        try:
            with open(path, "rb") as f:
                data = f.read()
            if data[:2] != b"MZ":
                return None
            pe = struct.unpack_from("<I", data, 0x3C)[0]
            if data[pe:pe + 4] != b"PE\x00\x00":
                return None
            nsec = struct.unpack_from("<H", data, pe + 6)[0]
            optlen = struct.unpack_from("<H", data, pe + 20)[0]
            rsrc = None
            for i in range(nsec):
                o = pe + 24 + optlen + i * 40
                if data[o:o + 8].rstrip(b"\x00").lower() == b".rsrc":
                    _, _, rsz, rptr = struct.unpack_from("<IIII", data, o + 8)
                    rsrc = data[rptr:rptr + rsz]
                    break
            if not rsrc or len(rsrc) < 24:
                return None
            # level 1: types - 3 = RT_ICON, 14 = RT_GROUP_ICON
            # directory header: Name/Value/ID (12 bytes) + counts at +12/+14, entries at +16
            nnames = struct.unpack_from("<H", rsrc, 12)[0]
            nids = struct.unpack_from("<H", rsrc, 14)[0]
            icons, groups = {}, []
            for k in range(nnames + nids):
                eo = 16 + k * 8
                nameoff, toff = struct.unpack_from("<II", rsrc, eo)
                if nameoff & 0x80000000:
                    continue                      # named type (string) - not needed
                tid = nameoff
                if tid not in (3, 14):
                    continue
                soff = toff & 0x7FFFFFFF          # always a subdirectory at level 1
                c2 = struct.unpack_from("<H", rsrc, soff + 12)[0] + struct.unpack_from("<H", rsrc, soff + 14)[0]
                for j in range(c2):
                    idoff, doff = struct.unpack_from("<II", rsrc, soff + 16 + j * 8)
                    if doff & 0x80000000:
                        continue                  # icon subdirectory - rare, skip
                    rid = idoff if not (idoff & 0x80000000) else -struct.unpack_from("<H", rsrc, idoff)[0]
                    doff &= 0x7FFFFFFF
                    dsz = struct.unpack_from("<I", rsrc, doff + 4)[0]
                    if tid == 3:
                        icons[rid] = rsrc[doff:doff + dsz]
                    else:
                        groups.append(rsrc[doff:doff + dsz])
            if not icons or not groups:
                return None
            # biggest entry (width*height) of the biggest group; RT_ICON 0 is the 256px one
            best = None
            for g in groups:
                if len(g) < 20:
                    continue
                cnt = struct.unpack_from("<H", g, 4)[0]
                for j in range(cnt):
                    eo = 6 + j * 14
                    if len(g) < eo + 14:
                        break
                    bw, bh, _, _, _, bpp, bytes_in_res, icon_id = struct.unpack("<BBBBHHHIH", g[eo:eo + 14])
                    w_, h_ = bw or 256, bh or 256
                    blob = icons.get(icon_id)
                    if blob is None:               # negative id = named RT_ICON - skip
                        continue
                    if best is None or w_ * h_ > best[0] * best[1]:
                        best = (w_, h_, bpp, bytes_in_res, icon_id, blob)
            if best is None:
                return None
            w_, h_, bpp, bytes_in_res, icon_id, blob = best
            if len(blob) < bytes_in_res:
                return None
            # ICONFILE = ICONDIR(6) + ICONDIRENTRY(16) + image bytes - CreateIconFromResourceEx
            # wants exactly that, and takes PNG-compressed RT_ICON blobs as-is (bPng flag).
            entry = struct.pack("<BBBBHHHIH", w_ if w_ < 256 else 0, h_ if h_ < 256 else 0,
                                0, 0, 1, bpp, bytes_in_res, icon_id)
            iconfile = struct.pack("<HHH", 0, 1, 1) + entry + blob[:bytes_in_res]
            user32 = ctypes.windll.user32
            user32.CreateIconFromResourceEx.restype = wintypes.HICON
            user32.CreateIconFromResourceEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                                        wintypes.BOOL, ctypes.c_uint32,
                                                        ctypes.c_int32, ctypes.c_int32, ctypes.c_uint32]
            user32.CreateIconFromResourceEx.argtypes[0] = ctypes.c_char_p
            hicon = user32.CreateIconFromResourceEx(iconfile, len(iconfile), True, 0, 0, 0, 0x00000002)  # LR_DEFAULTSIZE
            if not hicon:
                return None
            size = max(32, min(256, max(w_, h_)))
            screen = ctypes.windll.gdi32.CreateCompatibleDC(None)
            bmp = ctypes.windll.gdi32.CreateCompatibleBitmap(screen, size, size)
            old = ctypes.windll.gdi32.SelectObject(screen, bmp)
            ctypes.windll.user32.DrawIconEx(screen, 0, 0, hicon, size, size, 0, None, 0x0003)  # DI_NORMAL
            bi = ctypes.c_ubyte * 40               # BITMAPINFOHEADER: size,w,h,planes,bpp,comp,..
            struct.pack_into("<IiiHHIIiiII", bi, 0, 40, size, -size, 1, 32, 0, 0, 0, 0, 0, 0)
            buf = (ctypes.c_ubyte * (size * size * 4))()
            ctypes.windll.gdi32.GetDIBits(screen, bmp, 0, size, buf, ctypes.cast(bi, ctypes.c_void_p), 0)
            ctypes.windll.gdi32.SelectObject(screen, old)
            ctypes.windll.gdi32.DeleteObject(bmp)
            ctypes.windll.gdi32.DeleteDC(screen)
            user32.DestroyIcon(hicon)
            img = Image.frombuffer("RGBA", (size, size), bytes(buf), "raw", "BGRA", 0, 1)
            if not img.getbbox():
                return None
            out = io.BytesIO()
            img.convert("RGB").save(out, format="PNG")
            log.debug("pe icon: %s -> %dx%d (%d group(s)) png", os.path.basename(path), w_, h_, len(groups))
            return out.getvalue()
        except Exception as e:
            log.debug("pe icon parse failed for %s: %s", os.path.basename(path), e)
            return None

    @staticmethod
    def _shell_icon_png(path: str) -> bytes | None:
        """v3.0.0RC6: the shell's own icon for a file, as PNG bytes.

        DLL icons often live in the Windows icon cache instead of raw-scannable .rsrc
        bytes, so the raw extractor and GDI+ both reject them - but Explorer still shows
        them. SHGetFileInfo asks the shell itself, then the HICON is rasterized to a
        32bpp DIB and re-encoded with Pillow (already the optional preview lib - no
        Pillow = None, card stays download-only). ctypes only, no new dependencies."""
        import ctypes
        from ctypes import wintypes
        try:
            from PIL import Image
        except ImportError:
            log.debug("shell icon: Pillow missing - cannot encode HICON")
            return None
        try:
            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                            ("biHeight", ctypes.c_long), ("biPlanes", ctypes.c_ushort),
                            ("biBitCount", ctypes.c_ushort), ("biCompression", wintypes.DWORD),
                            ("biSizeImage", wintypes.DWORD), ("biXPels", ctypes.c_long),
                            ("biYPels", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                            ("biClrImportant", wintypes.DWORD)]

            def rasterize(hicon, size=256):
                """Draw a HICON into an off-screen 32bpp DIB - DrawIconEx picks the best
                embedded resolution (incl. 256px PNG-compressed variants) and scales it."""
                screen = ctypes.windll.gdi32.CreateCompatibleDC(None)
                bmp = ctypes.windll.gdi32.CreateCompatibleBitmap(screen, size, size)
                old = ctypes.windll.gdi32.SelectObject(screen, bmp)
                ctypes.windll.user32.DrawIconEx(screen, 0, 0, hicon, size, size, 0, None, 0x0003)  # DI_NORMAL
                bi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), size, -size, 1, 32, 0, 0, 0, 0, 0, 0)
                buf = (ctypes.c_ubyte * (size * size * 4))()
                ctypes.windll.gdi32.GetDIBits(screen, bmp, 0, size, buf, ctypes.byref(bi), 0)
                ctypes.windll.gdi32.SelectObject(screen, old)
                ctypes.windll.gdi32.DeleteObject(bmp)
                ctypes.windll.gdi32.DeleteDC(screen)
                img = Image.frombuffer("RGBA", (size, size), bytes(buf), "raw", "BGRA", 0, 1)
                if not img.getbbox():        # fully transparent - nothing drawn
                    return None
                return img

            # 0) direct PE resource parse - ExtractIconExW only returns a dll's own icons
            #    for system-located/trusted files (a data-dir copy of shell32.dll reports 0
            #    while the System32 original reports 335), so walk .rsrc ourselves first
            own = self._pe_icon_png(path)
            if own is not None:
                return own

            # 1) the file's OWN embedded icons (ExtractIconExW reads the icon group in .rsrc;
            #    SHGetFileInfo alone would only give the generic file-type icon for dlls)
            count = ctypes.windll.shell32.ExtractIconExW(ctypes.c_wchar_p(path), -1, None, None, 0)
            if count and count > 0:
                icons = (wintypes.HICON * count)()
                if ctypes.windll.shell32.ExtractIconExW(ctypes.c_wchar_p(path), 0, icons, None, count) > 0:
                    best = None
                    for hicon in icons:
                        if not hicon:
                            continue
                        img = rasterize(hicon)
                        ctypes.windll.user32.DestroyIcon(hicon)
                        if img:
                            best = img       # last one wins - big sizes come later in the group
                    if best is not None:
                        out = io.BytesIO()
                        best.convert("RGB").save(out, format="PNG")
                        log.debug("shell icon: %s -> own icon (of %d), png", os.path.basename(path), count)
                        return out.getvalue()

            # 2) fallback: the icon the shell shows for this file (generic type icon)
            class SHFILEINFO(ctypes.Structure):
                _fields_ = [("hIcon", wintypes.HICON), ("iIcon", wintypes.UINT),
                            ("dwAttributes", wintypes.DWORD),
                            ("szDisplayName", wintypes.WCHAR * 260),
                            ("szTypeName", wintypes.WCHAR * 80)]

            class BITMAP(ctypes.Structure):
                _fields_ = [("bmType", ctypes.c_short), ("bmWidth", ctypes.c_long),
                            ("bmHeight", ctypes.c_long), ("bmWidthBytes", ctypes.c_long),
                            ("bmPlanes", ctypes.c_ushort), ("bmBitsPixel", ctypes.c_ushort),
                            ("bmBits", ctypes.c_void_p)]

            class ICONINFO(ctypes.Structure):
                _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                            ("yHotspot", wintypes.DWORD), ("hbmMask", wintypes.HBITMAP),
                            ("hbmColor", wintypes.HBITMAP)]

            shi = SHFILEINFO()
            got = ctypes.windll.shell32.SHGetFileInfoW(ctypes.c_wchar_p(path), 0, ctypes.byref(shi),
                                                       ctypes.sizeof(shi), 0x00000100)  # SHGFI_ICON -> Explorer's icon for this file
            if not got or not shi.hIcon:
                return None
            ii = ICONINFO()
            ctypes.windll.user32.GetIconInfo(shi.hIcon, ctypes.byref(ii))
            bmp = BITMAP()
            ctypes.windll.gdi32.GetObjectW(ii.hbmColor or ii.hbmMask, ctypes.sizeof(bmp), ctypes.byref(bmp))
            w_, h_ = bmp.bmWidth, bmp.bmHeight
            if w_ < 2 or h_ < 2 or w_ > 512 or h_ > 512:   # sanity - shell icons top out at 256px
                ctypes.windll.user32.DestroyIcon(shi.hIcon)
                return None
            img = rasterize(shi.hIcon, size=max(32, min(256, max(w_, h_))))
            ctypes.windll.user32.DestroyIcon(shi.hIcon)
            if ii.hbmMask:
                ctypes.windll.gdi32.DeleteObject(ii.hbmMask)
            if ii.hbmColor:
                ctypes.windll.gdi32.DeleteObject(ii.hbmColor)
            if img is None:
                return None
            out = io.BytesIO()
            img.save(out, format="PNG")
            log.debug("shell icon: %s -> %dx%d png", os.path.basename(path), w_, h_)
            return out.getvalue()
        except Exception as e:   # non-Windows / odd shell state - fail soft, download link still works
            log.debug("shell icon extract failed for %s: %s", os.path.basename(path), e)
            return None

    @staticmethod
    def _extract_first_ex_icon(exe_path) -> bytes | None:
        """v2.4.x: largest embedded icon image of an executable, straight from the .rsrc section.

        Pure Python (struct only - no pip deps). Walking the PE resource directory tree fails in
        many binaries (named entries are mislabelled and leaf offsets decode to garbage), so this
        reads the .rsrc raw file range once and returns the largest image blob found inside: a
        PNG-compressed icon (Vista+, walked over chunk lengths) or a classic BITMAPINFOHEADER DIB
        with its AND mask - which is exactly what Windows' own icon picker shows for these files."""
        import struct
        try:
            with open(exe_path, "rb") as f:
                dos = f.read(64)
                if len(dos) < 64 or dos[:2] != b"MZ":
                    return None
                pe_off = struct.unpack("<I", dos[0x3C:0x40])[0]
                f.seek(pe_off)
                if f.read(4) != b"PE\x00\x00":
                    return None
                coff = f.read(20)            # Machine H, Nsec H, TDS D, PtrSym D, NumSym D, OptLen H, Char H
                nsec = struct.unpack("<H", coff[2:4])[0]
                opt_len = struct.unpack("<H", coff[16:18])[0]   # COFF is 20 bytes; optional header follows it
                f.seek(pe_off + 24 + opt_len)
                sec_hdrs, sections = f.read(nsec * 40), []
                for i in range(nsec):    # section: Name(8) VSize(D) VA(D) RawSize(D) RawPtr(D)
                    s = sec_hdrs[i * 40:(i + 1) * 40]
                    vsize, vaddr, rawsize = struct.unpack("<III", s[8:20])
                    rawptr = struct.unpack("<I", s[20:24])[0]
                    sections.append((s[:8].rstrip(b"\x00"), vaddr, rawptr, rawsize, vsize))
                rsrc = next((sec for sec in sections if sec[0] == b".rsrc"), None)
                if rsrc is None:
                    return None
                _nm_r, rv_base, rw_ptr, rs_size, rs_vsize = rsrc   # .rsrc raw file range: [rw_ptr, rw_ptr + span)

                raw_span = rs_size or rs_vsize             # raw size may be 0 on stripped binaries - fall back to virtual size
                if not (rs_size and rw_ptr < os.path.getsize(exe_path)):
                    return None                            # malformed section table: .rsrc starts past end of file
                                                           # (.rsrc need NOT be the last section - read truncates at EOF)

                f.seek(rw_ptr)
                data = f.read(raw_span)          # whole section in one read - the tree walker below is gone on purpose

                def png_end(start):             # walk chunks (IHDR..IEND) to where this PNG stops, or None if truncated
                    i = start + 8
                    while True:
                        if len(data) < i + 12:
                            return None
                        length = struct.unpack("<I", data[i:i+4])[0]
                        end = i + 12 + length
                        if data[i+4:i+8] == b"IEND":
                            return end
                        i = end                 # next chunk starts right after this one's CRC
                best_png, best_w = None, 0             # PNG-compressed icon (Vista+) - keep the largest declared width
                pos = data.find(b"\x89PNG\r\n\x1a\n")
                while pos >= 0:
                    if len(data) < pos + 24 or data[pos+12:pos+16] != b"IHDR":   # chunk type field: 8-byte sig, then length(4) + "IHDR"
                        pass
                    else:
                        end = png_end(pos)
                        pw, _ph = struct.unpack(">HH", data[pos+16:pos+20])      # biWidth/biHeight inside IHDR
                        if end and (pw or 256) > best_w:
                            best_png, best_w = data[pos:end], (pw or 256)
                    pos = data.find(b"\x89PNG\r\n\x1a\n", pos + 8)
                best_dib, best_px = None, -1          # classic BITMAPINFOHEADER DIB + AND mask - keep the largest pixel count
                pos = data.find(b"\x28\x00\x00\x00")  # biSize=40 is the first 4 bytes of a BITMAPINFOHEADER
                while pos >= 0:
                    if len(data) < pos + 40:
                        break
                    w_, h_ = struct.unpack_from("<ii", data, pos + 4)   # height signed: negative = top-down storage
                    planes_, bpp_ = struct.unpack_from("<HH", data, pos + 12)
                    comp_, _nrchans = struct.unpack_from("<II", data, pos + 16)
                    if (planes_ == 1 and bpp_ in (32, 24) and comp_ == 0          # BI_RGB only - palette/compressed stay out of scope
                            and 0 < w_ <= 512 and abs(h_) <= 512):                # icon-scale sanity bounds
                        rowbytes = ((w_ * bpp_ + 31) // 32) * 4                   # rows are padded to a DWORD boundary
                        end = pos + 40 + rowbytes * abs(h_) + (((w_ + 31) // 32) * 4) * abs(h_)   # pixels + AND mask
                        if end <= len(data):
                            px_ = w_ * abs(h_)
                            if px_ > best_px:                       # real icon groups carry >=32x32 entries, so stray pixel hits lose
                                best_dib, best_px = data[pos:end], px_
                    pos = data.find(b"\x28\x00\x00\x00", pos + 4)
                if best_w * best_w >= abs(best_px):      # PNG wins on area - it is the sharper rendition of the same icon
                    return best_png
                log.debug("ex-icon: no image blob inside .rsrc (%s, %d bytes)", os.path.basename(exe_path), len(data))
                return best_dib or None
        except Exception as e:   # corrupt / partially readable exe - fail soft, download link still works
            log.debug("ex-icon extract failed for %s: %s", os.path.basename(exe_path), e)
            return None

    @staticmethod
    def _wrap_ex_icon_blob(raw: bytes | None) -> bytes | None:
        """v2.4.x: RT_ICON payloads are raw image streams, not .ico containers.

        PNG entries already load under any extension (GDI+ sniffs content), classic images are
        bare BITMAPINFOHEADER DIBs with an AND mask glued on - GDI+'s icon codec only detects a
        proper ICONDIR header, so re-pack those into a single-image .ico exactly like the .ico
        fallback does. None in -> None out (caller logs + download-only)."""
        import struct
        if not raw or len(raw) < 4:
            return None
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            # PNG-compressed icon (Vista+) - pass through VERBATIM, no ICONDIR re-pack: GDI+ sniffs
            # the PNG signature itself, and a synthetic entry around it would just be extra bytes
            # that make its image-size decode disagree with the IHDR. Serve as-is.
            return raw
        if len(raw) >= 40 and struct.unpack("<I", raw[0:4])[0] == 40 \
                and 0 < abs(struct.unpack_from("<i", raw, 4)[0]) <= 512:
            # classic BITMAPINFOHEADER DIB (+ AND mask): GDI+'s icon codec needs a real ICONDIR
            w = struct.unpack_from("<I", raw, 4)[0]
            h = abs(struct.unpack_from("<i", raw, 8)[0]) or w   # height signed: negative = top-down
            planes, bpp = struct.unpack_from("<HH", raw, 12)
            entry = struct.pack("<BBBBHHII",  # v3.0.0RC5: 256px icons store as 0 in ICONDIR (was inverted -> struct overflow)
                                w % 256, h % 256,
                                0, 0, planes & 0xFFFF or 1, bpp & 0xFFFF or 32,
                                len(raw), 22)
            return b"\x00\x00\x01\x00" + struct.pack("<H", 1) + entry + raw
        return None

    def _auth_gate(self) -> str | None:
        """v2.1.0 - role for this request ('full'/'ro'), or None after a 401 JSON body was sent."""
        role = _auth_role(self.headers.get("Cookie") or "")
        if role is not None:
            return role
        self._send(401, json.dumps({"ok": False, "error": "login required"}).encode("utf-8"),
                   {"Content-Type": "application/json", "Cache-Control": "no-store"})
        return None

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/login":  # v2.1.0: password -> signed tb_auth cookie (open board: always ok)
            self._handle_login()
            return
        peer_pass = self.headers.get("X-Tiltboard-Pass")  # v2.1.0: forwarded write from the sync worker
        if peer_pass is not None and not hmac.compare_digest(peer_pass, AUTH_FULL):
            # no local human sends this header - one-sided config or wrong credential -> hard refuse
            self._send(401, json.dumps({"ok": False, "error": "sync credential mismatch"}).encode("utf-8"),
                       {"Content-Type": "application/json", "Cache-Control": "no-store"})
            return
        role = "full" if (peer_pass is not None and AUTH_FULL) else self._auth_gate()  # open board -> 'full'; forwarded peer write skips the cookie gate
        if role == "ro" and parsed.path != "/rate":
            # v2.1.0: read-only may only rate - post/delete/upload get a distinct body the client
            # turns into locked UI instead of an error toast (the composer is hidden for RO anyway)
            self._send(403, json.dumps({"ok": False, "error": "read_only"}).encode("utf-8"),
                       {"Content-Type": "application/json", "Cache-Control": "no-store"})
            return
        # v2.6RC1: supervisor mode - full-access sessions keep posting/rating/reordering but lose /delete;
        # only the sup role passes (open boards without pass_supervisor are untouched by this line).
        # Note for sync setups: a peer forwarded with X-Tiltboard-Pass arrives as 'full' and so cannot
        # delete on a supervisor-mode passive board either - the .del flag hides it client-side anyway.
        if AUTH_SUPER and parsed.path == "/delete" and role != "sup":
            self._send(403, json.dumps({"ok": False, "error": "supervisor_only"}).encode("utf-8"),
                       {"Content-Type": "application/json", "Cache-Control": "no-store"})
            return
        if parsed.path == "/delete":    # v1.5.4: remove one tilt + its source file
            self._handle_delete()
            return
        if parsed.path == "/swap":     # v2.2.0: drag & drop card reordering (RO gate above keeps it full-access only)
            self._handle_swap()
            return
        if parsed.path == "/rate":      # v1.23.0: tilt rating, one vote per visitor
            self._handle_rate()
            return
        if parsed.path == "/edit":      # v3.1.0: robot tombstone rewrite (forwarded from the active board)
            self._handle_edit()
            return
        if parsed.path == "/upload/init":       # v1.16.0: chunked upload of big attachments - streamed, constant RAM
            self._upload_init()
            return
        if parsed.path == "/upload/chunk":
            self._upload_chunk()
            return
        if parsed.path == "/upload/abort":
            self._upload_abort()
            return
        if parsed.path != "/post":
            self._send(404, b"Not found")
            return
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        ctype = self.headers.get("Content-Type", "")
        if ctype.startswith("multipart/form-data"):  # post carrying an attachment
            fields, files = parse_multipart(body, ctype)
            # v1.5.8: a real newline smuggled in by any client would break the
            # one-line-per-tilt contract of chat.txt - fold it into the \\n escape.
            message = re.sub(r"\r\n|\r|\n", "\\\\n", (fields.get("message") or "").strip())  # safety net: any real newline becomes a literal \n escape
            _, filename, payload = next(iter(files), ("attachment", None, b""))
            stored_name = save_upload(filename, payload) if payload else None
        elif ctype.startswith("application/json"):  # v1.16.0: commit a finished chunked upload
            req = json.loads(body.decode("utf-8"))
            message = re.sub(r"\r\n|\r|\n", "\\\\n", str(req.get("message") or "").strip())  # same newline safety net as the other paths
            real = _stored_path(req.get("attach_stored")) if req.get("attach_stored") else None
            stored_name = os.path.basename(real) if real and os.path.isfile(real) else None  # unknown/aborted name -> plain text post, no broken link
            if message or stored_name:
                add_post(message, stored_name)
                _sync_dirty()  # v2.0.0: wake the worker - this commit must reach the passive board
                _pending_actions.put(("post", {"text": message, "attach": stored_name}))
            # The chunked client parses this reply as JSON. A 302 would make fetch() follow
            # it to the HTML board page and crash r.json() - so answer with plain JSON here.
            self._send(200, json.dumps({"ok": True}).encode(), {"Content-Type": "application/json"})
            return
        else:  # plain text post - the form's default urlencoded path
            message = re.sub(r"\r\n|\r|\n", "\\\\n", parse_qs(body.decode("utf-8")).get("message", [""])[0].strip())  # safety net: any real newline becomes a literal \n escape
            stored_name = None
        if message or stored_name:
            add_post(message, stored_name)
            _sync_dirty()  # v2.0.0: wake the worker - this commit must reach the passive board
            _pending_actions.put(("post", {"text": message, "attach": stored_name}))
        self._send(302, headers={"Location": "/"})

    def _handle_login(self):
        """v2.1.0 POST /login - verify password and issue a signed HttpOnly tb_auth cookie."""
        if not AUTH_ENABLED:  # open board: accept anything, return the full role for uniformity
            self._send(200, json.dumps({"ok": True, "role": "full"}).encode("utf-8"),
                       {"Content-Type": "application/json"})
            return
        length = int(self.headers.get("Content-Length", 0) or 0)
        try:
            password = str(json.loads(self.rfile.read(length) or b"{}").get("password") or "")
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode("utf-8"),
                       {"Content-Type": "application/json"})
            return
        now = time.time()
        ip = self.client_address[0]
        fails = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 60.0]  # sweep stale entries
        _LOGIN_FAILS[ip] = fails
        if len(fails) >= 5:  # cheap brute-force cooldown ~5 attempts / minute per IP
            self._send(429, json.dumps({"ok": False, "error": "too many tries"}).encode("utf-8"),
                       {"Content-Type": "application/json"})
            return
        role = _login_ok(password)
        if role is None:
            fails.append(now)
            log.info("login failed from %s", ip)  # generic message - don't leak which roles exist
            self._send(401, json.dumps({"ok": False, "error": "bad password"}).encode("utf-8"),
                       {"Content-Type": "application/json"})
            return
        _LOGIN_FAILS.pop(ip, None)  # success clears the failure history for this IP
        cookie = f"tb_auth={role}.{_auth_sign(role)}; HttpOnly; SameSite=Lax; Path=/"
        log.info("login ok from %s (role=%s)", ip, role)
        self._send(200, json.dumps({"ok": True, "role": role}).encode("utf-8"),
                   {"Content-Type": "application/json", "Set-Cookie": cookie})

    # --- v2.0.0 sync handshake -------------------------------------------------

    def _handle_sync_state(self):
        """GET /sync/state - full diff material for the active peer: every chat line keyed by its
        stable ID plus every stored file with its size.

        Serving this route means WE are the passive side, so make sure our own lines carry IDs
        first (one-time backfill) - the peer's remote-wins diff needs a stable identity per line.
        The token gate is opt-in: an empty sync_token on this board leaves the endpoint open,
        which also keeps pure single-server installs with no peer at zero overhead. Partial or
        in-progress downloads (.part plus its .off bookkeeping) are not real attachments yet, so
        they stay out of the map.
        """
        if SYNC_TOKEN:
            provided = self.headers.get("X-Tiltboard-Sync", "")
            if provided != SYNC_TOKEN:  # wrong or missing token -> JSON error per the app convention
                self._send(401, json.dumps({"ok": False, "error": "sync token mismatch"}).encode(),
                           {"Content-Type": "application/json", "Cache-Control": "no-store"})
                return
        provided_pass = self.headers.get("X-Tiltboard-Pass", "")  # v2.1.0: peer credential
        if not hmac.compare_digest(provided_pass, AUTH_FULL):  # both empty -> open sync; one-sided or wrong -> refuse
            self._send(401, json.dumps({"ok": False, "error": "sync credential mismatch"}).encode(),
                       {"Content-Type": "application/json", "Cache-Control": "no-store"})
            return
        backfill_line_ids()  # idempotent: no-op when every line already carries its ID
        lines = {}
        with _chat_lock:
            try:
                with open(CHAT_PATH, encoding="utf-8") as f:
                    raw_lines = [ln.rstrip("\n") for ln in f]
            except OSError:
                raw_lines = []
        dropped_no_id = 0
        for ln in raw_lines:  # skip blanks and the one-time backfill marker if present
            m = LINE_ID_RE.search(ln)
            if not m:
                if ln.strip():
                    dropped_no_id += 1
                    log.debug("sync/state: line without ID after backfill - %r", ln[:80])
                continue
            key = m.group(0)
            if key in lines:  # v2.2.x: residual duplicate would be hidden by last-wins - surface it
                log.warning("sync/state: duplicate line ID %s in chat.txt - earlier copy is shadowed", key.lstrip())
            lines[key] = ln
        files = {}
        try:
            for entry in os.scandir(DATA_FOLDER):
                if not entry.is_file() or entry.name.startswith("."):
                    continue  # staging names are dot-prefixed: .part bodies and .off offsets
                files[entry.name] = entry.stat().st_size
        except OSError:
            pass
        log.debug("sync/state serving to %s: %d line(s) with ID, %d file(s), dropped_no_id=%d, chat.txt lines total=%d",
                  self.client_address[0], len(lines), len(files), dropped_no_id, len(raw_lines))
        self._send(200, json.dumps({"lines": lines, "files": files}).encode("utf-8"),
                   {"Content-Type": "application/json", "Cache-Control": "no-store"})

    # --- v1.16.0: chunked upload of big attachments ---------------------------
    # Files above CHUNK_UPLOAD_LIMIT arrive in ~8 MB pieces (file.slice on the client), so
    # neither side ever holds a whole multi-GB body; every read below stays at STREAM_BUF bytes.

    def _upload_init(self):
        """POST /upload/init {name} - reserve a stored name for a chunked upload."""
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode())
            return
        stored = reserve_upload(req.get("name")) if isinstance(req.get("name"), str) else None
        self._send(200 if stored else 409,
                   json.dumps({"ok": bool(stored), "stored": stored}).encode())

    def _upload_chunk(self):
        """POST /upload/chunk, header X-Stored-Name (+ X-Chunk-Offset) - write one chunk to disk.

        v2.4.x: clients percent-encode the stored name for ISO-8859-1-only headers (Czech etc.); unquote
        restores it exactly - an ASCII name without '%' passes through untouched."""
        stored_name = urllib.parse.unquote(self.headers.get("X-Stored-Name") or "")
        real = _stored_path(stored_name)
        if not real:  # unknown or escaping name -> nothing to append to
            self._send(404, json.dumps({"ok": False, "error": "unknown upload"}).encode())
            return
        try:
            total = int(self.headers.get("Content-Length", 0))  # v1.24.0: remember for the debug log
            remaining = total
            offset = int(self.headers.get("X-Chunk-Offset", -1))
            # v1.16.1: with X-Chunk-Offset the write is idempotent - seek to this chunk's own byte
            # offset instead of appending, so a retried request after a dropped connection can never
            # duplicate bytes (sequential uploads keep the file exactly at that position).
            out = open(real, "r+b" if offset >= 0 else "ab")
            if offset >= 0:
                out.seek(offset)
            with out:  # stream to disk in STREAM_BUF reads - constant RAM
                while remaining > 0:
                    buf = self.rfile.read(min(STREAM_BUF, remaining))
                    if not buf:
                        break
                    out.write(buf)
                    remaining -= len(buf)
        except OSError as e:
            log.warning("chunked upload failed: %s", e)
            self._send(500, json.dumps({"ok": False, "error": str(e)}).encode())
            return
        if log.isEnabledFor(logging.DEBUG):  # v1.24.0: extended logging - which chunk landed on disk
            try:
                size = os.path.getsize(real)
            except OSError:
                size = -1
            log.debug("action=upload/chunk stored=%s offset=%d wrote=%d bytes file-size=%d",
                      stored_name, offset, total - remaining, size)
        self._send(200, json.dumps({"ok": True}).encode())

    def _upload_abort(self):
        """POST /upload/abort {stored} - best-effort removal of a partial upload."""
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode())
            return
        log.debug("action=upload/abort stored=%r", req.get("stored"))  # v1.24.0: extended logging
        real = _stored_path(req.get("stored")) if isinstance(req.get("stored"), str) else None
        if real and os.path.isfile(real):
            try:
                os.remove(real)
            except OSError as e:  # an abandoned name simply stays on disk
                log.warning("could not remove partial upload %r: %s", real, e)
        self._send(200, json.dumps({"ok": True}).encode())

    def _handle_edit(self):
        """POST /edit - v3.1.0: apply a robot tombstone rewrite forwarded from the active board.

        The peer sends {line_id, text}; we find our own chat.txt line by its ID token and swap
        its content (ID token + position preserved). The old attachment is already gone from the
        data folder (that deletion is what triggered the tombstone), but a passive board may
        still hold a local copy, so we unlink it when no surviving line names it (fix-B pattern).
        Peer auth arrives via X-Tiltboard-Pass; no supervisor check - a rewrite is not a delete."""
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            line_id, text = str(req.get("line_id", "")), str(req.get("text", ""))
            if not line_id or not text:
                raise ValueError("missing line_id/text")
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode())
            return
        old_attach = None
        try:
            with _chat_lock:  # whole read-modify-write of chat.txt atomized (same pattern as /delete)
                with open(CHAT_PATH, encoding="utf-8") as f:
                    lines = [ln.rstrip("\n") for ln in f]
                idx = None
                for i, ln in enumerate(lines):
                    m = LINE_ID_RE.search(ln)
                    if m and m.group(0)[1:] == line_id:
                        idx = i + 1
                        break
                if idx is None:
                    self._send(404, json.dumps({"ok": False, "error": "line not found"}).encode(),
                               {"Content-Type": "application/json"})
                    return
                raw = lines[idx - 1]
                am = ATTACH_RE.search(_strip_line_id(raw)[0])
                if am:
                    old_attach = am.group(1).rstrip("/").rsplit("/", 1)[-1]
                id_m = LINE_ID_RE.search(raw)
                lines[idx - 1] = text + (id_m.group(0) if id_m else "")  # keep the ID token; position unchanged
                with open(CHAT_PATH, "w", encoding="utf-8") as f:
                    for ln in lines:  # every other line is preserved byte-for-byte
                        if ln.strip():
                            f.write(ln + "\n")
        except OSError as e:
            self._send(500, json.dumps({"ok": False, "error": str(e)}).encode())
            return
        try:  # keep the in-memory store consistent until the page reloads
            for p in POSTS:
                if p.get("id") == line_id:
                    m2 = RATING_RE.search(text)
                    p["text"] = text[:m2.start()].rstrip() if m2 else text
                    if m2:
                        p["rating"] = [int(g) for g in m2.groups()]
                    p.pop("attach", None)
                    break
        except Exception:  # cache only; chat.txt is the source of truth
            pass
        if old_attach:  # unlink a leftover local copy unless another line still names it
            try:
                with open(CHAT_PATH, encoding="utf-8") as f:
                    rest = [ln.rstrip("\n") for ln in f]
                keep_name = old_attach.lower()
                still = any((a := ATTACH_RE.search(_strip_line_id(ln2)[0])) and
                            unquote(a.group(1).rstrip("/").rsplit("/", 1)[-1].lower()) == keep_name
                            for ln2 in rest)
                if not still:
                    fpath = os.path.join(DATA_FOLDER, old_attach)
                    if os.path.isfile(fpath):
                        os.remove(fpath)
                        log.info("edit: unlinked orphaned attachment %s", fpath)
            except OSError:
                pass
        log.info("edit: robot tombstone applied to line %s", line_id)
        self._send(200, json.dumps({"ok": True}).encode(), {"Content-Type": "application/json"})

    def _handle_delete(self):
        """POST /delete - remove one tilt from chat.txt and its source file.

        The client sends the exact text plus the attachment's stored name (or
        null). find_post_line() re-reads chat.txt fresh, so a concurrent post
        or blank line can never shift the match. Only lines that split back to
        exactly this identity are removed; if the attachment file still lives
        inside the data folder it is physically deleted too.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            text, name = str(req.get("text", "")), req.get("attach")
            attach_name = name if isinstance(name, str) and name else None
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode())
            return
        idx = find_post_line(text, attach_name)
        if not idx:
            self._send(404, json.dumps({"ok": False, "error": "tilt not found"}).encode())
            return
        log.debug("action=delete text=%r attach=%s", text[:80], attach_name)  # v1.24.0: extended logging
        removed_file = False
        try:
            with _chat_lock:  # v2.0.0: whole read-modify-write of chat.txt atomized
                with open(CHAT_PATH, encoding="utf-8") as f:
                    lines = [ln.rstrip("\n") for ln in f]
                _text, path = split_line(lines[idx - 1])
                if path and attach_name and os.path.basename(path) == attach_name:
                    real, root = os.path.realpath(path), os.path.realpath(DATA_FOLDER)
                    inside = True
                    try:
                        inside = os.path.commonpath([real, root]) == root
                    except ValueError:  # cross-drive / UNC-vs-local mismatch -> outside
                        inside = False
                    if inside and os.path.isfile(real):
                        os.remove(real)  # physically delete the source file/picture
                        removed_file = True
                del lines[idx - 1]
                with open(CHAT_PATH, "w", encoding="utf-8") as f:
                    for ln in lines:  # every other line is preserved byte-for-byte
                        if ln.strip():
                            f.write(ln + "\n")
        except OSError as e:
            self._send(500, json.dumps({"ok": False, "error": str(e)}).encode())
            return
        try:  # keep the in-memory store consistent until the page reloads
            for i, p in enumerate(POSTS):
                if p["text"] == text and (not attach_name or
                        (p.get("attach") and p["attach"]["name"] == attach_name)):
                    del POSTS[i]
                    break
        except Exception:  # memory is only a cache; chat.txt is the source of truth
            pass
        snippet = text.replace("\n", " ")[:60]
        log.info("tilt deleted (chat.txt line %d): %s%s", idx, snippet,
                 f" (source file {attach_name} removed)" if removed_file else "")
        _sync_dirty()  # v2.0.0: queue the deletion for forwarding to the passive board
        _pending_actions.put(("delete", {"text": text, "attach": attach_name}))
        self._send(200, json.dumps({"ok": True, "removed_file": removed_file}).encode(),
                   {"Content-Type": "application/json"})

    def _handle_swap(self):  # v2.2.0: drag & drop card reordering - two tilts exchange places
        """POST /swap - exchange the positions of two tilts in chat.txt.

        The client sends both cards' identities (idA/textA/attachA, idB/...
        textA is the display text exactly as rendered - rating tails and ID
        tokens are stripped before it reaches us). Identity priority: the stable
        v2.0 line-ID token when present, else content match via find_post_line()
        (same semantics /delete uses). The two whole lines are swapped byte-for-byte,
        so ratings, attachments, names and IDs all travel with their cards.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode())
            return
        idA, textA = str(req.get("idA", "")), str(req.get("textA", ""))
        att_rawA = req.get("attachA")
        attachA = att_rawA if isinstance(att_rawA, str) and att_rawA else None
        idB, textB = str(req.get("idB", "")), str(req.get("textB", ""))
        att_rawB = req.get("attachB")
        attachB = att_rawB if isinstance(att_rawB, str) and att_rawB else None
        if not (idA or textA) or not (idB or textB):
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode())
            return
        log.debug("action=swap A(id=%s %r) <-> B(id=%s %r)",  # v1.24.0: extended logging
                  idA or "-", textA[:60], idB or "-", textB[:60])
        try:  # same benign race as /delete and /rate accept for their index lookup
            lines = [ln.rstrip("\n") for ln in open(CHAT_PATH, encoding="utf-8")]
        except OSError as e:
            self._send(500, json.dumps({"ok": False, "error": str(e)}).encode())
            return

        def id_index(token):  # stable v2.0 line-ID token wins when the card carries one
            if not token:
                return 0
            hits = []
            for n, ln in enumerate(lines, 1):
                m = LINE_ID_RE.search(ln)
                if m and m.group(0).strip() == token:
                    hits.append(n)
            if len(hits) > 1:  # v2.2.x: duplicated line-ID - first match is ambiguous, say so loudly
                log.warning("swap id '%s' occurs %d times (lines %s) - using the FIRST one; "
                            "the board has duplicate line IDs, repair chat.txt tokens",
                            token, len(hits), hits)
            return hits[0] if hits else 0
        idxA, idxB = id_index(idA), id_index(idB)  # pre-sync rows fall back to /delete semantics
        if not idxA:  # same benign race as /delete and /rate accept for their index lookup
            idxA = find_post_line(textA, attachA)
        if not idxB:
            idxB = find_post_line(textB, attachB)
        if not (idxA and idxB):
            self._send(404, json.dumps({"ok": False, "error": "tilt not found"}).encode())
            return
        try:
            if idxA == idxB:  # released inside its own zone - nothing to move
                log.debug("swap no-op (same line %d) - ignored", idxA)  # v1.24.0: extended logging
                self._send(200, json.dumps({"ok": True}).encode(),
                           {"Content-Type": "application/json"})
                return
            with _chat_lock:  # v2.0.0: the whole read-swap-write of chat.txt stays atomic
                lines = [ln.rstrip("\n") for ln in open(CHAT_PATH, encoding="utf-8")]
                if not (1 <= idxA <= len(lines)) or not (1 <= idxB <= len(lines)):  # v2.2.0: newest tilt is line len() - must stay valid
                    self._send(404,
                               json.dumps({"ok": False, "error": "tilt not found"}).encode())
                    return
                lines[idxA - 1], lines[idxB - 1] = (lines[idxB - 1], lines[idxA - 1])  # byte-for-byte swap
                with open(CHAT_PATH, "w", encoding="utf-8") as f:
                    for ln in lines:  # every other line is preserved byte-for-byte
                        if ln.strip():
                            f.write(ln + "\n")
        except OSError as e:
            self._send(500, json.dumps({"ok": False, "error": str(e)}).encode())
            return
        def matches(p, text, attach):  # display text + stored attachment name identify a card
            if p.get("text") != text:
                return False
            pname = (p.get("attach") or {}).get("name", "") if isinstance(p.get("attach"), dict) else None
            return attach is None or pname == attach
        try:  # mirror the new order in memory - restore_posts() only runs at startup
            ia = ib = None
            for n, p in enumerate(POSTS):
                if ia is None and ((idA and p.get("id") == idA)
                        or (not idA and matches(p, textA, attachA))):
                    ia = n
                elif ib is None and n != ia and ((idB and p.get("id") == idB)
                        or (not idB and matches(p, textB, attachB))):
                    ib = n
            if ia is not None and ib is not None:
                POSTS[ia], POSTS[ib] = POSTS[ib], POSTS[ia]
        except Exception:  # memory is only a cache; chat.txt is the source of truth
            pass
        log.info("tilts swapped (chat.txt lines %d <-> %d): %r <-> %r", idxA, idxB,
                 textA[:40], textB[:40])
        _sync_dirty()  # v2.0.0: queue the swap for forwarding to the passive board
        _pending_actions.put(("swap", {"idA": idA, "textA": textA, "attachA": attachA,
                                       "idB": idB, "textB": textB, "attachB": attachB}))
        self._send(200, json.dumps({"ok": True}).encode(),
                   {"Content-Type": "application/json"})

    def _handle_rate(self):
        """POST /rate - add one vote (up/down/heart/smile) to a tilt.

        The client sends the exact text plus the attachment's stored name or
        null, like /delete. find_post_line() re-reads chat.txt fresh and skips
        rating tails when comparing identity, so rated lines still match. The
        "::a:b:c:d" tail is rebuilt between the display text and any file://
        token; bytes from the attachment marker onward are preserved verbatim.
        A brand-new line gets "::0:0:0:0" with just the clicked icon bumped,
        so the four counts always exist after the first rating.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            text, name = str(req.get("text", "")), req.get("attach")
            attach_name = name if isinstance(name, str) and name else None
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode())
            return
        log.debug("action=rate icon=%s text=%r attach=%s",
                  req.get("icon", "?"), text[:80], attach_name)  # v1.24.0: extended logging
        icon_idx = {"up": 0, "down": 1, "heart": 2, "smile": 3}.get(req.get("icon", ""))
        if icon_idx is None:
            self._send(400, json.dumps({"ok": False, "error": "bad request"}).encode())
            return
        idx = find_post_line(text, attach_name)
        if not idx:
            self._send(404, json.dumps({"ok": False, "error": "tilt not found"}).encode())
            return
        try:
            with _chat_lock:  # v2.0.0: whole read-modify-write of chat.txt atomized
                with open(CHAT_PATH, encoding="utf-8") as f:
                    lines = [ln.rstrip("\n") for ln in f]
                raw = lines[idx - 1]
                id_m = LINE_ID_RE.search(raw)   # v2.0.0: the stable ID token rides at the very end
                line_no_id = (raw[:id_m.start()].rstrip() if id_m else raw)
                m = ATTACH_RE.search(line_no_id)      # keep the attachment tail byte-for-byte
                base = (line_no_id[:m.start()] if m else line_no_id).rstrip()
                counts = [0, 0, 0, 0]
                rm = RATING_RE.search(base)
                if rm:
                    counts = [int(g) for g in rm.groups()]
                    base = base[:rm.start()].rstrip()
                counts[icon_idx] += 1
                lines[idx - 1] = (f"{base}::{counts[0]}:{counts[1]}:{counts[2]}:{counts[3]}"
                                  + (line_no_id[m.start():] if m else "")
                                  + ((id_m.group(0) or " ") if id_m else ""))
                with open(CHAT_PATH, "w", encoding="utf-8") as f:
                    for ln in lines:  # every other line is preserved byte-for-byte
                        if ln.strip():
                            f.write(ln + "\n")
        except OSError as e:
            self._send(500, json.dumps({"ok": False, "error": str(e)}).encode())
            return
        try:  # keep the in-memory store consistent until the page reloads
            for p in POSTS:
                if p["text"] == text and (not attach_name or
                        (p.get("attach") and p["attach"]["name"] == attach_name)):
                    p["rating"] = counts
                    break
        except Exception:  # memory is only a cache; chat.txt is the source of truth
            pass
        log.info("tilt rated %s (chat.txt line %d): %d:%d:%d:%d", req.get("icon", "?"), idx, *counts)
        _sync_dirty()  # v2.0.0: queue the rating for forwarding to the passive board
        _pending_actions.put(("rate", {"icon": req.get("icon"), "text": text, "attach": attach_name}))
        self._send(200, json.dumps({"ok": True, "rating": counts}).encode(),
                   {"Content-Type": "application/json"})

    def log_message(self, fmt, *args):  # route stdlib access logging into tiltboard.log
        line = fmt % args if args else fmt
        code = None
        # The stdlib calls this as ('"%s" %s %s', requestline, '200', '-') — the numeric
        # status is a trailing arg but NOT last (last is size, usually '-'), so scan
        # backwards for the first purely-numeric argument.
        for a in reversed(args):
            try:
                code = int(str(a))
                break
            except ValueError:
                continue
        # v2.1.5: the /posts poll's 401 from a locked tab (do_GET sets _quiet_401 for that one route)
        # is expected noise - only shown with "debug": 1; every other failure remains visible at WARNING
        quiet = getattr(self, "_quiet_401", False) and code == 401
        self._quiet_401 = False  # consume it so a stale value can't leak into the next request
        if code is not None and code >= 400 and not quiet:
            log.warning("request: %s", line)   # failures always visible
        else:
            log.debug("request: %s", line)     # routine traffic (and quieted polls) stay quiet


def find_post_line(text: str, attach_name: str | None) -> int:
    """1-based index of the chat.txt line holding this exact tilt (0 = none).

    Identity is content-based - text must match exactly and, when the tilt has
    an attachment, the stored file's basename must equal `attach_name`. This
    survives blank lines or appends happening since startup; a text-only
    duplicate removes just one of them, which is what "delete this tilt" means.
    Attachment names stay unique while their files exist (save_upload numbers
    collisions with _1, _2 ...), so a real duplicate needs the same text and a
    file whose number was freed by deleting its old tilt.
    """
    try:
        with open(CHAT_PATH, encoding="utf-8") as f:
            lines = [ln.rstrip("\n") for ln in f]
    except OSError:
        log.debug("find_post_line unreadable chat.txt for text=%r", text[:80])  # v1.24.0: extended logging
        return 0
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        t, path = split_line(line)
        if RATING_RE.sub("", t) != text:  # v1.23.0: a rating tail must not break identity
            continue
        if attach_name is None or (path and os.path.basename(path) == attach_name):
            log.debug("find_post_line matched chat.txt line %d of %d",
                      i + 1, len(lines))  # v1.24.0: extended logging
            return i + 1
    log.debug("find_post_line no match for text=%r attach=%s (%d lines)",
              text[:80], attach_name, len(lines))  # v1.24.0: extended logging
    return 0


def local_lan_ip():
    """Best-effort LAN IP for the startup banner (UDP connect sends no packets)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ---------------------------------------------------------------------------
# v2.0.0 sync worker
# ---------------------------------------------------------------------------
# Active side only (server_1_sync set). Every tick the worker first forwards any
# locally committed actions to the passive board, then pulls the peer's full state
# and reconciles chat.txt line-by-line (remote-wins on same-ID conflicts), then
# downloads missing data files with Range-resume. On any transport error it backs
# off ~30 s and keeps ticking - the thread never dies from a single failed tick.
_SYNC_TICK = 2.0          # steady-state poll interval in seconds
_SYNC_BACKOFF = 30.0      # cooldown after a failed forward or pull before retrying
_FETCH_WORKERS = 3        # concurrent file downloads during large initial syncs
_FORWARD_FAIL_DROP = 5    # drop an action with a log entry after this many retries


def _sync_headers() -> dict:
    headers = {"User-Agent": "TiltboardSync/" + VERSION}
    if SYNC_TOKEN:
        headers["X-Tiltboard-Sync"] = SYNC_TOKEN
    if AUTH_FULL:  # v2.1.0: pass_full_access doubles as the peer credential for every sync call
        headers["X-Tiltboard-Pass"] = AUTH_FULL
    return headers


def _sync_push_file(stored_name: str) -> None:
    """Push a local attachment to the passive board via its chunked upload flow.
    No-op when the file already exists there (size matches)."""
    src = os.path.join(DATA_FOLDER, stored_name)
    if not os.path.isfile(src):
        log.warning("sync forward: local attach missing from data folder: %s", stored_name)
        return stored_name
    size = os.path.getsize(src)
    try:
        req = urllib.request.Request(SYNC_REMOTE + "/files/" + urllib.parse.quote(stored_name),
                                     headers=_sync_headers())
        with urllib.request.urlopen(req, timeout=10) as resp:
            if int(resp.headers.get("Content-Length") or 0) == size:
                return stored_name  # already there - nothing to do
    except Exception:
        pass  # 404 (or unreachable) means we must upload it
    init_data = json.dumps({"name": stored_name}).encode()
    req = urllib.request.Request(SYNC_REMOTE + "/upload/init",
                                 headers={**_sync_headers(), "Content-Type": "application/json"},
                                 data=init_data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        init_resp = json.loads(resp.read().decode())
    stored_name = init_resp.get("stored") or stored_name
    if not os.path.join(DATA_FOLDER, stored_name).startswith(DATA_FOLDER):
        raise RuntimeError(f"sync forward: unsafe stored name from remote {stored_name!r}")
    chunk = 8 * 1024 * 1024
    off = 0
    with open(src, "rb") as fh:
        while True:
            part = fh.read(chunk)
            if not part:
                break
            req = urllib.request.Request(SYNC_REMOTE + "/upload/chunk",
                                         data=part,
                                         headers={**_sync_headers(),  # v2.4.x: same ISO-8859-1 header rule as the browser
                                                   "X-Stored-Name": urllib.parse.quote(stored_name),
                                                   "X-Chunk-Offset": str(off),
                                                   "Content-Type": "application/octet-stream"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                resp.read()
            off += len(part)
    log.info("sync forward: uploaded %s (%d bytes) to passive board", stored_name, size)


def _sync_forward(action: str, payload: dict) -> None:
    """POST one local commit action to the passive board with its client JSON keys."""
    if action == "post":
        body = {"message": payload["text"]}
        attach = payload.get("attach")
        if attach:
            attached = _sync_push_file(attach)
            body["attach_stored"] = attached or payload.get("attach")
    elif action == "delete":
        body = {"text": payload["text"], "attach": payload.get("attach")}
    elif action == "swap":  # v2.2.0: forward the swap to a passive board's /swap
        body = {k: payload.get(k) for k in ("idA", "textA", "attachA",
                                            "idB", "textB", "attachB")}
    elif action == "edit":  # v3.1.0: robot tombstone rewrite - no file to push (attachment already gone)
        body = {"line_id": payload["lineID"], "text": payload["text"]}
    else:  # rate
        body = {"icon": payload.get("icon"), "text": payload["text"],
                "attach": payload.get("attach")}
    path = "/" + action
    data = json.dumps(body).encode()
    req = urllib.request.Request(SYNC_REMOTE + path, data=data,
                                 headers={**_sync_headers(),
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def _sync_forward_queue() -> None:
    """Drain pending local actions; keep failing ones queued for the next tick."""
    if not SYNC_REMOTE or _pending_actions.empty():
        return
    retry: list[tuple[str, dict]] = []
    fails: dict[int, int] = {}
    while True:
        try:
            action, payload = _pending_actions.get_nowait()
        except queue.Empty:
            break
        try:
            _sync_forward(action, payload)
            log.info("sync forward ok: %s", action)
        except Exception as e:
            idx = id(payload)
            fails[idx] = fails.get(idx, 0) + 1
            if fails[idx] >= _FORWARD_FAIL_DROP:
                log.error("sync forward dropped after %d tries: %s (%s)",
                          fails[idx], action, e)
            else:
                retry.append((action, payload))
    for item in retry:
        _pending_actions.put(item)


def _sync_pull_state() -> dict | None:
    try:
        req = urllib.request.Request(SYNC_REMOTE + "/sync/state",
                                     headers=_sync_headers())
        with urllib.request.urlopen(req, timeout=10) as resp:
            state = json.loads(resp.read().decode("utf-8"))
            log.debug("sync pull ok from %s: %d line(s), %d file(s)",
                      SYNC_REMOTE, len(state.get("lines") or {}), len(state.get("files") or {}))
            return state
    except Exception as e:
        log.debug("sync pull failed: %s", e)
        return None


def _sync_rehome(line: str) -> str:
    """Re-root a remote chat.txt line's trailing file:// token onto this board's data folder.

    persist_text() bakes each peer's own absolute path into every attachment token, so one and the same
    tilt carries different link roots on each side (file://D:/peer/data/x.jpg there vs ... here).
    Sync fetches data files by stored name, so once downloaded the local file is at DATA_FOLDER/<name>;
    only the root of the path inside the token needs rewriting. UNC tokens or names without a local
    counterpart pass through untouched rather than being mangled."""
    if not line:
        return line
    mid = LINE_ID_RE.search(line)   # trailing ID token would otherwise block the EOL attachment match below
    body, idtok = ((line[:mid.start()] or "").rstrip(), mid.group(0)) if mid else (line, "")
    m = ATTACH_RE.search(body)
    if not m:
        log.debug("sync_rehome: no attachment token in %r", line[:80])
        return line  # no attachment tail - plain text, nothing to re-root
    try:
        parsed = urllib.parse.urlsplit(m.group(1))
        netloc = parsed.netloc
        path = urllib.parse.unquote(parsed.path)
        if len(netloc) == 2 and netloc[1] == ":":   # file://D:/x/y.jpg -> drive sits in the netloc
            name = os.path.basename((netloc + path).replace("/", os.sep))
        elif netloc.startswith("//") or path.startswith("\\\\"):
            log.debug("sync_rehome: UNC token left untouched in %r", m.group(1))
            return line  # UNC - no local counterpart yet, leave alone
        else:                                              # file:///D:/x/y.jpg -> drive in the path
            name = os.path.basename(path.replace("/", os.sep))
    except Exception:
        log.debug("sync_rehome: unparseable token %r - left untouched", m.group(1))
        return line  # unparseable token - leave it untouched
    if not name or os.path.basename(name) != name \
            or not os.path.isfile(os.path.join(DATA_FOLDER, name)):
        log.debug("sync_rehome: local file NOT present for %r (expected in %s) - token left as-is",
                  name, DATA_FOLDER)
        return line  # must exist locally (sync fetched it by stored name)
    local = "file://" + os.path.normpath(os.path.join(DATA_FOLDER, name)).replace("\\", "/")
    log.debug("sync_rehome: %r -> %r", m.group(1), local)
    return body[:m.start(1)] + local + idtok  # keep the separating space; re-append ID token byte-identical


def _sync_apply_lines(state: dict) -> bool:
    """Reconcile chat.txt against the remote lines map under _chat_lock.
    Returns False when the peer's backfill has not run yet (empty lines)."""
    raw_remote = state.get("lines") or {}
    if not raw_remote:
        return False
    # keys arrive with LINE_ID_RE's leading space; drop it so every lookup below is space-free,
    # and re-root each remote line's attachment path onto our own data folder before comparing
    remote = {k[1:] if k.startswith(" ") else k: _sync_rehome(v) for k, v in raw_remote.items()}
    log.debug("sync apply: remote map has %d line(s)", len(remote))
    with open(CHAT_PATH, "r", encoding="utf-8", errors="replace") as fh:
        local_lines = [ln.rstrip("\n") for ln in fh if ln.strip()]
    log.debug("sync apply: local chat.txt has %d non-empty line(s)", len(local_lines))
    local_ids: set[str] = set()
    keep: list[str] = []
    dropped_lines: list[str] = []  # v2.3.x fix B: REMOTELY DELETED lines (strict mirror)
    conflict_lids: set[str] = set()  # same ID on both sides, different text -> remote wins
    for ln in local_lines:
        stripped, _seq = _strip_line_id(ln)
        m = LINE_ID_RE.search(stripped) or LINE_ID_RE.search(ln)
        lid = m.group(0)[1:] if m else None
        if lid and lid in local_ids:  # defensive - IDs are unique by construction
            keep.append(ln)
            continue
        local_ids.add(lid or ln)
        rtext = remote.get(lid) if lid else None
        if lid is None:
            keep.append(ln)  # ID-less line - no counterpart on the peer, never dropped
            continue
        if rtext is None:
            # v2.3.x sync fix B (strict mirror): a local line whose ID the remote map does not carry was
            # deleted on the peer (or its forward was dropped) - drop it locally too and unlink an attachment
            # nothing else references anymore. Safe: the forward queue drains before every pull, so no freshly-
            # posted local line can be missing from a successful pull's map; a failed pull skips this whole pass.
            dropped_lines.append(ln)
            log.debug("sync apply: REMOTELY DELETED line %s -> dropping locally: %r", lid, stripped[:60])
            continue
        if _strip_line_id(rtext.rstrip("\n"))[0] == stripped:
            keep.append(ln)  # identical content on both sides (IDs stripped from the remote value)
            log.debug("sync apply: line %s IDENTICAL on both sides - kept", lid)
            continue
        conflict_lids.add(lid)  # dropped from keep; the remote copy is appended below
        log.debug("sync apply: CONFLICT id=%s local=%r remote=%r -> remote wins, local dropped",
                  lid, stripped[:60], _strip_line_id(rtext.rstrip('\n'))[0][:60])
    # NOTE: keys of the lines map are IDs in the peer's chat.txt line order; values carry full line
    # text with that ID at end. That iteration IS the peer's authoritative sequence, so the rewrite
    # below emits shared/conflict/remote-only lines exactly there instead of scattering them - a remote-
    # only tilt must display where the peer shows it (their top = newest), not as our oldest tail line.
    kept_ids: set[str] = set()
    to_append: list[str] = []
    for rid, rtext in remote.items():
        if rid == "::":
            continue
        stripped_r, _seq = _strip_line_id(rtext.rstrip("\n"))
        m = LINE_ID_RE.search(stripped_r) or LINE_ID_RE.search(rtext.rstrip("\n"))
        rlid = m.group(0)[1:] if m else None
        if rlid is not None:
            rid_key = rlid
        else:
            rid_key = rid  # pre-backfill remote key form - tolerate it, never re-append ours
        if rid_key in local_ids and rid_key not in conflict_lids:
            log.debug("sync apply: remote line %s already present locally - keep its peer position", rid_key)
            continue  # identical copy kept above, or a pre-backfill key we never re-append
        to_append.append(rtext.rstrip("\n"))
        kept_ids.add(rid_key)
    # v2.3.x sync fix B: unlink attachments of REMOTELY DELETED lines when no surviving line still names
    # them. Duplicate-tolerant by design - a name referenced by any kept/appended line stays on disk;
    # conflict-lid drops are NOT handled here (their remote copy is appended; _sync_files fetches the file).
    if dropped_lines:
        surviving_names: set[str] = set()
        for ln2 in [*keep, *(t.rstrip("\n") for t in to_append)]:
            am = ATTACH_RE.search(_strip_line_id(ln2)[0])
            if am:
                surviving_names.add(am.group(1).rstrip("/").rsplit("/", 1)[-1].lower())
        for ln3 in dropped_lines:
            am = ATTACH_RE.search(_strip_line_id(ln3)[0])
            if not am:
                continue
            name = unquote(am.group(1).rstrip("/").rsplit("/", 1)[-1].lower())
            fpath = os.path.join(DATA_FOLDER, name)
            if name in surviving_names:
                log.debug("sync apply: dropped line %s attachment kept (still referenced): %r",
                          _strip_line_id(ln3)[0][-24:], name)
                continue
            try:
                if os.path.isfile(fpath):
                    os.remove(fpath)
                    log.info("sync unlink REMOTELY DELETED attachment: %s", fpath)
                else:
                    log.debug("sync apply: dropped line %s has no local attachment file to remove: %r",
                              _strip_line_id(ln3)[0][-24:], name)
            except OSError as exc:
                log.warning("sync unlink REMOTELY DELETED attachment failed for %r - %s", fpath, exc)
    # v2.3.x sync fix C (ordering): emit shared + remote-only lines in the PEER's map iteration order
    # (= its chat.txt line order; new posts sit at file TOP there), then any local-only leftovers - id-
    # less legacy and duplicate-ID defensive keeps - after them. Dropped/conflict lines stay excluded as
    # before. Content of a shared line is our own byte text (already re-homed); only its position may move.
    new_lines: list[str] = []
    local_by_id: dict[str, str] = {}
    for ln in keep:
        m2 = LINE_ID_RE.search(ln)
        lid2 = m2.group(0)[1:] if m2 else None
        if lid2 and lid2 not in local_by_id:
            local_by_id[lid2] = ln
    moved_lids: list[str] = []
    placed_ids: set[str] = set()  # lids already emitted at their peer slot - leftovers below keep only what this missed
    for rid, rtext in remote.items():
        if rid == "::":
            continue
        stripped_r, _seq = _strip_line_id(rtext.rstrip("\n"))
        m3 = LINE_ID_RE.search(stripped_r) or LINE_ID_RE.search(rtext.rstrip("\n"))
        rlid2 = m3.group(0)[1:] if m3 else None
        rid_key2 = rlid2 if rlid2 is not None else rid
        ln_local = local_by_id.get(rid_key2)
        placed_ids.add(rid_key2)
        if ln_local is not None and rid_key2 in conflict_lids:
            new_lines.append(rtext.rstrip("\n"))  # conflict - peer's copy wins content AND position
        elif ln_local is not None:
            new_lines.append(ln_local)            # shared identical text, now at the peer's slot
            if local_lines.index(ln_local) != len(new_lines):
                moved_lids.append(rid_key2)
        elif rid_key2 in kept_ids:                # remote-only / pre-backfill - was appended at our tail before
            new_lines.append(rtext.rstrip("\n"))
    for ln in keep:  # leftovers - id-less legacy lines + duplicate-ID defensive keeps, never moved by this pass
        m4 = LINE_ID_RE.search(ln)
        lid3 = m4.group(0)[1:] if m4 else None
        if lid3 is None or lid3 not in placed_ids:
            new_lines.append(ln)
    log.debug("sync apply: verdict - %d local line(s), %d kept (drops=%d conflict-lid), peer order %d line(s)%s",
              len(local_lines), len(keep), len(local_lines) - len(keep), len(new_lines),
              ", moved " + str(moved_lids) if moved_lids else "")
    changed = False
    if new_lines != local_lines:
        log.debug("sync apply: REWRITING chat.txt to peer sequence (%d -> %d lines)", len(local_lines), len(new_lines))
        tmp = CHAT_PATH + ".sync.tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            for ln in new_lines:
                fh.write(ln + "\n")
        os.replace(tmp, CHAT_PATH)
        changed = True
    if changed:
        restore_posts()
    return True


def _sync_fetch_file(name: str, size: int) -> None:
    """Download one data file with dot-prefixed staging and Range resume."""
    dest = os.path.join(DATA_FOLDER, name)
    part = os.path.join(DATA_FOLDER, "." + name + ".part")
    off_path = os.path.join(DATA_FOLDER, "." + name + ".off")
    have = 0
    if os.path.isfile(part) and os.path.isfile(off_path):
        try:
            with open(off_path, "r", encoding="utf-8") as fh:
                have = int(fh.read().strip() or 0)
        except Exception:
            have = 0
        log.debug("sync fetch %s: resuming from offset %d of %d", name, have, size)
    url = SYNC_REMOTE + "/files/" + urllib.parse.quote(name)
    while True:
        headers = _sync_headers()
        if have > 0:
            headers["Range"] = f"bytes={have}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                code = resp.status
                total = int(resp.headers.get("Content-Length") or 0)
                mode = "ab" if (code == 206 and have > 0) else "wb"
                if mode == "wb":
                    have = 0
                with open(part, mode, buffering=1024 * 1024) as fh:
                    while True:
                        chunk = resp.read(8 * 1024 * 1024)
                        if not chunk:
                            break
                        have += fh.write(chunk)
        except Exception as e:
            log.debug("sync fetch %s retry from offset %d: %s", name, have, e)
            with open(off_path, "w", encoding="utf-8") as fh:
                fh.write(str(have))
            time.sleep(_SYNC_BACKOFF)
            continue
        if os.path.isfile(part) and os.path.getsize(part) == size:
            os.replace(part, dest)
            try:
                os.remove(off_path)
            except OSError:
                pass
            log.info("sync fetched %s (%d bytes)", name, size)
            return
        with open(off_path, "w", encoding="utf-8") as fh:
            fh.write(str(have))
        if have >= size:
            os.replace(part, dest)
            try:
                os.remove(off_path)
            except OSError:
                pass
            return
    


def _sync_files(state: dict) -> None:
    remote = state.get("files") or {}
    local = set()
    if os.path.isdir(DATA_FOLDER):
        for entry in os.scandir(DATA_FOLDER):
            if not entry.name.startswith(".") and entry.is_file():
                local.add(entry.name)
    pending = [(n, s) for n, s in remote.items() if n not in local]
    lock = threading.Lock()
    threads: list[threading.Thread] = []

    def _claim():
        with lock:
            if not pending:
                return None
            return pending.pop(0)

    def _worker() -> None:
        while True:
            got = _claim()
            if got is None:  # queue drained - exit cleanly (no StopIteration gymnastics)
                return
            name, size = got
            try:
                _sync_fetch_file(name, size)
            except Exception as e:
                log.debug("sync fetch %s failed: %s", name, e)

    with lock:
        count = len(pending)
        for _ in range(min(_FETCH_WORKERS, count)):
            t = threading.Thread(target=_worker, daemon=True)
            threads.append(t)
            t.start()
    if count:
        log.info("sync fetch pool started: %d file(s), worker cap %d", count, min(_FETCH_WORKERS, count))
    else:
        log.debug("sync files: all %d remote file(s) already present locally - nothing to download",
                  len(remote))
    for t in threads:  # join every worker; each keeps claiming until the queue is dry
        t.join()


def _sync_worker() -> None:
    log.info("sync worker started: mirroring %s", SYNC_REMOTE)
    first_tick = True
    tick_no = 0
    while True:
        try:
            _sync_wake.wait(timeout=_SYNC_TICK)
            _sync_wake.clear()
            _sync_forward_queue()
            tick_no += 1
            log.debug("sync worker: tick #%d", tick_no)
            state = _sync_pull_state()
            if not isinstance(state, dict):
                log.debug("sync worker: tick #%d got no state (peer unreachable) - skipping diff", tick_no)
                continue  # next tick after a quiet backoff-free gap
            ok = _sync_apply_lines(state) 
            if not ok and first_tick:
                log.info("sync: passive board still backfilling line IDs - skipping line diff this tick")
            elif not ok:
                pass  # passive side genuinely empty; local file stays untouched
            else:
                _sync_files(state)
        except Exception as e:
            log.warning("sync worker tick error (retrying in %ds): %s", int(_SYNC_BACKOFF), e)
            time.sleep(_SYNC_BACKOFF)
        finally:
            first_tick = False


# ---------------------------------------------------------------------------
# v3.1.0: Robot - a data-folder watcher. "robot": "Name" in config.json turns it on:
# a daemon thread polls DATA_FOLDER (top level only, subfolders ignored) every 5 s.
# A new stable file (size+mtime unchanged across one interval) that no chat.txt line
# references gets posted as a card under that name; when a referenced file is deleted from
# the folder the robot rewrites that line in place into a tombstone ("file <name> removed
# at <datetime>") - no matter WHO posted the card (the robot is the superadmin that may
# rewrite anyone's line) - so the record stays until a supervisor deletes it manually.
# The first scan after (re)start only baselines the folder - a data dir that is already
# full of files posts nothing.
# ---------------------------------------------------------------------------
# a tombstoned robot line: "Admin: file <name> removed at <stamp>" (no file:// tail left)
ROBOT_TOMB_RE = re.compile(r"file (\S+) removed at [\d./-]{8,10} \d{2}:\d{2}")  # v3.2.0rc1: tolerant of the old ISO stamp AND the new culture stamp (29.12.2026 19:12) so old chat.txt lines still parse


def _robot_referenced_names() -> set[str]:
    """Lowercased attachment basenames named by any current chat.txt line."""
    names: set[str] = set()
    try:
        with open(CHAT_PATH, encoding="utf-8") as f:
            for ln in f:
                am = ATTACH_RE.search(_strip_line_id(ln)[0])
                if am:
                    names.add(unquote(am.group(1).rstrip("/").rsplit("/", 1)[-1]).lower())
    except OSError:
        pass
    return names


def _robot_folder_names() -> set[str]:
    """Top-level filenames of DATA_FOLDER (subfolders ignored)."""
    out: set[str] = set()
    try:
        with os.scandir(DATA_FOLDER) as it:
            for ent in it:
                try:
                    if ent.is_file():
                        out.add(ent.name)
                except OSError:
                    continue
    except OSError as e:
        log.debug("robot: scandir failed: %s", e)
    return out


def _robot_tombstone(idx: int, name: str) -> None:
    """Rewrite chat.txt line idx (1-based) in place: the file:// tail becomes a
    tombstone comment "<author>: file <name> removed at <datetime>". The line's ID token,
    any rating tail and its position survive; the attachment file is already gone from the
    folder, so nothing to unlink. Caller holds _chat_lock; the whole-file rewrite follows
    the _handle_delete pattern (os.replace)."""
    with open(CHAT_PATH, encoding="utf-8") as f:
        lines = [ln.rstrip("\n") for ln in f]
    if not (1 <= idx <= len(lines)):
        return
    raw = lines[idx - 1]
    base, _seq = _strip_line_id(raw)
    m = ATTACH_RE.search(base)
    if not m:  # already tombstoned (or no attachment) - nothing to do
        return
    head = base[:m.start()].rstrip()          # "author:" (+ rating tail if present)
    rm = RATING_RE.search(head)
    stamp = _tb_dt(int(time.time()))   # v3.2.0rc1 round 2: same culture-aware stamp as the card labels ("29.12.2026 19:12" cs-CZ)
    if rm:  # a rated card keeps its rating tail at the very end of the line
        text = head[:rm.start()].rstrip() + " file " + name + " removed at " + stamp + rm.group(0)
    else:
        text = head + " file " + name + " removed at " + stamp
    lines[idx - 1] = text + raw[m.end():]     # raw[m.end():] carries the trailing ID token
    tmp = CHAT_PATH + ".robot.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            for ln in lines:
                if ln.strip():
                    fh.write(ln + "\n")
        os.replace(tmp, CHAT_PATH)
    except OSError as e:
        log.warning("robot tombstone rewrite failed for %r: %s", name, e)
        return
    lid_m = LINE_ID_RE.search(raw)
    lid = lid_m.group(0)[1:] if lid_m else None
    try:  # keep the in-memory cache consistent until the next reload
        for p in POSTS:
            if lid and p.get("id") == lid:
                m2 = RATING_RE.search(text)
                p["text"] = text[:m2.start()].rstrip() if m2 else text
                if m2:
                    p["rating"] = [int(g) for g in m2.groups()]
                p.pop("attach", None)
                break
    except Exception:  # cache only; chat.txt is the source of truth
        pass
    log.info("robot: %r removed from data folder - tombstoned chat.txt line %d", name, idx)
    _sync_dirty()  # v3.1.0: the rewrite must reach a passive board too
    _pending_actions.put(("edit", {"lineID": lid, "text": text}))


def _robot_drop_line(idx: int, name: str) -> None:
    """Delete chat.txt line idx (1-based) entirely. Used when a vanished file's dangling
    line is the robot's OWN card (the robot posted it when the file appeared, so a
    tombstone would be redundant - only human-posted lines get tombstoned). The rewrite
    follows the _robot_tombstone pattern (os.replace); caller holds _chat_lock and
    processes drops highest-index-first so remaining indices stay valid."""
    with open(CHAT_PATH, encoding="utf-8") as f:
        lines = [ln.rstrip("\n") for ln in f]
    if not (1 <= idx <= len(lines)):
        return
    raw = lines[idx - 1]
    base, _seq = _strip_line_id(raw)
    lid_m = LINE_ID_RE.search(raw)
    lid = lid_m.group(0)[1:] if lid_m else None
    rm = RATING_RE.search(base)
    text = base[:rm.start()].rstrip() if rm else base.rstrip()
    lines.pop(idx - 1)
    tmp = CHAT_PATH + ".robot.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            for ln in lines:
                if ln.strip():
                    fh.write(ln + "\n")
        os.replace(tmp, CHAT_PATH)
    except OSError as e:
        log.warning("robot line drop failed for %r: %s", name, e)
        return
    try:  # keep the in-memory cache consistent until the next reload
        for i, p in enumerate(POSTS):
            if lid and p.get("id") == lid:
                del POSTS[i]
                break
    except Exception:  # cache only; chat.txt is the source of truth
        pass
    log.info("robot: %r removed from data folder - dropped own card (chat.txt line %d)", name, idx)
    _sync_dirty()  # the drop must reach a passive board too
    _pending_actions.put(("delete", {"text": text, "attach": name}))


def _robot_worker() -> None:
    log.info("robot started: watching %s as '%s' every %ds", DATA_FOLDER, ROBOT_NAME, int(_ROBOT_TICK))
    baseline: set[str] | None = None   # first scan records the folder, posts nothing
    seen: dict[str, tuple[int, int]] = {}  # name -> (size, mtime) from the previous scan
    while True:
        _robot_wake.wait(timeout=_ROBOT_TICK)
        _robot_wake.clear()
        try:
            folder = _robot_folder_names()
            if baseline is None:
                baseline = folder
                for name in folder:
                    try:
                        st = os.stat(os.path.join(DATA_FOLDER, name))
                        seen[name] = (st.st_size, st.st_mtime)
                    except OSError:
                        pass
                log.info("robot baseline: %d file(s) in folder - nothing posted", len(baseline))
                continue
            referenced = _robot_referenced_names()
            # 1) new files: unchanged across one full interval -> post a card as ROBOT_NAME
            for name in sorted(folder - baseline):
                if name in referenced:
                    baseline.add(name)  # already has a card (human-posted or robot's own)
                    continue
                try:
                    st = os.stat(os.path.join(DATA_FOLDER, name))
                except OSError:
                    baseline.add(name)  # vanished before we could post it - forget it
                    continue
                prev = seen.get(name)
                if prev is None or (st.st_size, st.st_mtime) != prev:
                    seen[name] = (st.st_size, st.st_mtime)  # first sighting or still changing - re-observe
                    continue  # stays OUTSIDE baseline -> next tick it is still "new" and gets its 2nd sighting
                add_post(ROBOT_NAME + ": " + name, stored_name=name)
                _sync_dirty()
                _pending_actions.put(("post", {"text": ROBOT_NAME + ": " + name, "attach": name}))
                log.info("robot: new file posted as card: %s", name)
                baseline.add(name)
            baseline &= folder  # forget vanished files (they may re-appear and count as new again)
            seen = {name: seen[name] for name in folder if name in seen}
            # 2) vanished files: tombstone EVERY dangling file:// line, whoever posted it
            # (v3.1.0: the robot is the superadmin - it may rewrite any user's line).
            # Exception: the robot's OWN card for that file is dropped instead of
            # tombstoned - a tombstone of its own post would be redundant.
            with _chat_lock:  # one lock for the scan + rewrite, same as post/delete/rate
                try:
                    with open(CHAT_PATH, encoding="utf-8") as f:
                        raws = [ln.rstrip("\n") for ln in f if ln.strip()]
                except OSError:
                    raws = []
                drops: list[tuple[int, str]] = []
                for i, raw in enumerate(raws, start=1):
                    base, _seq = _strip_line_id(raw)
                    am = ATTACH_RE.search(base)
                    if not am and base.startswith(ROBOT_NAME + ":"):
                        # a tombstoned robot line lost its file:// tail (ATTACH_RE no longer
                        # matches) - still drop it: its tombstone is redundant with the
                        # human's own tombstone (v3.1.0 legacy duplicate cleanup)
                        tm = ROBOT_TOMB_RE.search(base)
                        if tm:
                            drops.append((i, tm.group(1)))
                        continue
                    if not am:
                        continue
                    fname = unquote(am.group(1).rstrip("/").rsplit("/", 1)[-1])
                    if fname in folder:
                        continue  # file is back - leave the card alone
                    ref = am.group(1)[len("file://"):]
                    if "/" in ref or "\\" in ref:
                        # absolute path (browser upload) - only tombstone when the file itself is gone;
                        # a path living outside DATA_FOLDER must never be touched
                        if os.path.isfile(unquote(ref)):
                            continue
                    if base.startswith(ROBOT_NAME + ":"):
                        drops.append((i, fname))  # the robot's own card - drop it, no tombstone needed
                    else:
                        _robot_tombstone(i, fname)
                for i, dname in sorted(drops, reverse=True):  # highest index first - indices stay valid
                    _robot_drop_line(i, dname)
        except Exception as e:
            log.warning("robot tick error (retrying next tick): %s", e)


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """v2.6rc2: a client vanishing mid-response (tab closed, or dblclick-close killing an in-flight ?preview=1 fetch)
       used to dump a full WinError 10053/10054 traceback per request - normal socket noise on a LAN board, not a fault."""
    def handle_error(self, request, client_address):
        exc = sys.exception()                       # set by the except-frame in process_request_thread that called us
        if isinstance(exc, (ConnectionAbortedError, BrokenPipeError, ConnectionResetError)):
            return                                  # browser went away mid-write - nothing to log
        super().handle_error(request, client_address)

def main():
    _unpack_plugin_packs()  # v3.0.0: plugins.zip / plugins_ffmpeg.zip next to the app -> unpack into _plugins/, delete the zip
    backfill_line_ids()  # v2.0.0 sync: stable-ID backfill + _id_seq seed (idempotent, always runs)
    restore_posts()
    if SYNC_REMOTE:  # v2.0.0 active side - start the sync daemon before serving
        threading.Thread(target=_sync_worker, name="tiltboard-sync", daemon=True).start()
        if not AUTH_FULL:  # v2.1.0: a password-protected peer will refuse our uncredentialed sync calls
            log.warning("server_1_sync set but pass_full_access empty - "
                        "a password-protected peer board will reject this server's sync")
    if ROBOT_NAME:  # v3.1.0: data-folder watcher (runs on active and passive boards alike)
        threading.Thread(target=_robot_worker, name="tiltboard-robot", daemon=True).start()
    try:
        server = QuietThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:  # port already in use etc. - record it instead of dying silently
        log.error("cannot bind %s:%d: %s", HOST, PORT, e)
        sys.exit(1)
    lan_ip = local_lan_ip()
    log.info("Tiltboard v%s running at http://localhost:%d "
             "(also on network: http://%s:%d) "
             "(default style: %s, themes: %s) "
             "(data folder: %s) "
             "(Ctrl+C to stop, texts persist in chat.txt; board grid "
             "%dx%d, page size %d)",
             VERSION, PORT, lan_ip, PORT, STYLE_NAME,
             ", ".join(available_styles()), DATA_FOLDER, ROWS, COLUMNS, PAGE_SIZE)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")


if __name__ == "__main__":
    main()

