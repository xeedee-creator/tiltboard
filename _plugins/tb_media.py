"""Tiltboard plugin: media metadata + ffmpeg transcode (V3.0.0RC4).

Thin glue module loaded by app.py's plugin registry (tiltboard/_plugins/tb_*.py).
SUPPORTS declares the stage-2 containers this plugin serves (.avi/.mkv/.mka/.wma/
.mpg/.mpeg). Unlike the listing plugins the core does not call this via
_plugin_listing - it uses its own small .get(ext) dispatch, because media has
three entry points instead of one:

  meta(real, name)      - the one-line metadata string for the ?mediainfo=1
                          route (duration | container | codec/resolution | audio),
                          the card shows it instead of a dead <video> player.
  find_ffmpeg(name)     - ffmpeg binary detection: PATH first, then the
                          static-ffmpeg wheel (lazy import). Returns the binary
                          path or None; logs its own one-shot warning.
  encode(ff, ...)       - the actual vp9/opus webm transcode, spawned by the
                          core on a daemon thread; the .part.webm is the lock.

pymediainfo and static_ffmpeg are both imported lazily INSIDE the functions -
the zero-dependency contract holds exactly like py7zr/rawpy: a wheel-less board
degrades to one honest card line, and file_preview:0 never imports them because
the routes are never hit. MediaInfo.parse is header metadata only - no frames
are decoded.
"""
import logging
import os
import shutil
import subprocess
import threading

log = logging.getLogger("tiltboard.media")

SUPPORTS = [".avi", ".mkv", ".mka", ".wma", ".mpg", ".mpeg"]

_meta_cache = {}   # (realpath, mtime) -> one-line metadata string; the mtime in the key makes it self-invalidating, no TTL needed
_warned = False    # one-shot: "pymediainfo missing" console warning, per process


def meta(real: str, name: str) -> str:
    """v3.0.0RC1 stage 2 (moved from core in RC4): one honest metadata line for
    the containers browsers can't play inline - the card shows this instead of a
    dead player; big card offers the ffmpeg transcode (stage 3) when a binary is
    around. Returns a short text line, never raises."""
    global _warned
    key = None
    try:
        key = (real, os.path.getmtime(real))
        hit = _meta_cache.get(key)
        if hit is not None:
            return hit
    except OSError:
        key = None
    line = None
    no_lib = False
    try:
        from pymediainfo import MediaInfo   # lazy - the hidden-import contract, same as rawpy/py7zr
        mi = MediaInfo.parse(real)
        gen = next((t for t in mi.tracks if t.track_type in ("General", None)), None)
        vid = next((t for t in mi.tracks if t.track_type == "Video"), None)
        aud = next((t for t in mi.tracks if t.track_type == "Audio"), None)
        parts = []
        if gen and gen.duration:
            ms = int(float(gen.duration))
            parts.append("%02d:%02d:%02d" % (ms // 3600000, ms % 3600000 // 60000, ms % 60000 // 1000))
        if gen and gen.overall_format:
            parts.append(gen.overall_format)
        if vid:
            res = "%sx%s" % (vid.width, vid.height) if vid.width and vid.height else ""
            codec = vid.format or "video"
            parts.append(" ".join(x for x in (codec, res) if x))
        if aud:
            parts.append(aud.format or "audio")
        if parts:
            line = " | ".join(parts)
    except ImportError:
        no_lib = True
        if not _warned:   # one warning per process, never per render
            _warned = True
            log.warning("media metadata unavailable - pymediainfo missing from interpreter; pip install pymediainfo (dev) or add collect_all('pymediainfo') to tiltboard.spec before exe rebuild")
    except Exception as e:
        log.warning("media metadata failed for %s - %r", name, e)   # full detail to server console; card stays short
    if line is None:
        line = "no metadata reader on this board (pymediainfo)" if no_lib else "no metadata for this file"
    if key is not None:
        _meta_cache[key] = line
    return line


def find_ffmpeg(name: str):
    """v3.0.0RC4 detection chain: ffmpeg on PATH first, then the optional
    plugins_ffmpeg.zip bundle (_plugins/_libs/ffmpeg/ - no import, just a path
    check, so the zero-dependency contract holds), then the static-ffmpeg wheel
    (lazy import; the wheel ships a full static binary). Returns the binary
    path, or None with a warning - the caller then lets the card stay metadata
    + download."""
    ff = shutil.which("ffmpeg")
    if not ff:
        bundled = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_libs", "ffmpeg", name + ".exe")
        if os.path.isfile(bundled):
            ff = bundled
    if not ff:
        try:
            from static_ffmpeg import run as _sf_run
            ff = _sf_run.get_or_fetch_platform_executables_else_raise()[0]
        except Exception as e:
            log.warning("media transcode of %s: no ffmpeg on PATH and static-ffmpeg unavailable (%s) - card stays metadata + download",
                        name, type(e).__name__)
    return ff


def encode(ff: str, real: str, tmp: str, cached: str, name: str) -> None:
    """v3.0.0RC2 (moved from core in RC4): the actual encode, off the request
    thread - vp9 crf33 webm with opus audio (the old -an video-only encode left
    the <video> element silent - webm+opus plays everywhere; -ac 2 downmixes
    5.1 AC-3 sources, which libopus rejects with EINVAL/-22). The .part.webm
    lock is dropped on every exit path; os.replace makes the result atomic."""
    try:
        with open(os.devnull, "wb") as devnull:
            rc = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y",
                                 "-i", real, "-c:v", "libvpx-vp9", "-crf", "33", "-b:v", "0",
                                 "-row-mt", "1", "-deadline", "realtime", "-cpu-used", "8",
                                 "-c:a", "libopus", "-b:a", "128k", "-ac", "2", "-f", "webm", tmp],
                                stdout=devnull, stderr=devnull, timeout=3600).returncode
        if rc == 0 and os.path.getsize(tmp) > 0:
            os.replace(tmp, cached)
            log.info("media transcode ready: %s -> _cache/media/%s.webm", name, os.path.basename(name))
        else:
            log.warning("media transcode of %s failed (ffmpeg rc=%s) - card stays metadata + download", name, rc)
            try:
                os.remove(tmp)
            except OSError:
                pass
    except subprocess.TimeoutExpired:
        log.warning("media transcode of %s timed out (3600s) - card stays metadata + download", name)
        try:
            os.remove(tmp)
        except OSError:
            pass
    except Exception as e:
        log.warning("media transcode of %s failed: %s: %s", name, type(e).__name__, str(e).strip()[:300])
        try:
            os.remove(tmp)
        except OSError:
            pass