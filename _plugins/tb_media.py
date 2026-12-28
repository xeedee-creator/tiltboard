"""Tiltboard plugin: media metadata + ffmpeg transcode (V3.0.0RC4).

Thin glue module loaded by app.py's plugin registry (tiltboard/_plugins/tb_*.py).
SUPPORTS declares the stage-2 containers this plugin serves (.avi/.mkv/.mka/.wma/
.mpg/.mpeg). Unlike the listing plugins the core does not call this via
_plugin_listing - it uses its own small .get(ext) dispatch, because media has
three entry points instead of one:

  meta(real, name)      - the one-line metadata string for the ?mediainfo=1
                          route (duration | container | codec/resolution | audio),
                          the card shows it instead of a dead <video> player.
  photo_meta(real, name)- v3.0.0RC5: the same one-line treatment for PICTURES -
                          resolution + whatever the EXIF block carries (ISO,
                          exposure, f-number, focal/distance, camera). The core
                          appends it under image attachments via its own lazy
                          import of this function; missing pymediainfo or no
                          EXIF -> empty string, no card line at all.
  find_ffmpeg(name)     - ffmpeg binary detection: PATH first, then the
                          bundled _plugins/_libs/ffmpeg/ exe, then the
                          static-ffmpeg wheel (lazy import). Returns the binary
                          path or None; logs its own one-shot warning.
  encode(ff, ...)       - the actual vp9/opus webm transcode, spawned by the
                          core on a daemon thread; the .part.webm is the lock.

pymediainfo and static_ffmpeg are both imported lazily INSIDE the functions -
the zero-dependency contract holds exactly like py7zr/rawpy: a wheel-less board
degrades to one honest card line, and file_preview:0 never imports them because
the routes are never hit. MediaInfo.parse is header metadata only - no frames
are decoded. v3.0.0RC5: meta() itself also enriches the NATIVE video/audio
family (mp4/mov/mp3/wav/flac/...) with bitrate, sample rate and channel count -
the core queries it for every attachment on render, so a video card that plays
inline now carries the same one-line facts as a .mkv did.
"""
import logging
import os
import re
import shutil
import subprocess
import sys
import threading

log = logging.getLogger("tiltboard.media")

SUPPORTS = [".avi", ".mkv", ".mka", ".wma", ".mpg", ".mpeg"]

_meta_cache = {}   # (realpath, mtime, kind) -> one-line metadata string; the mtime in the key makes it self-invalidating, no TTL needed
_warned = False    # one-shot: "pymediainfo missing" console warning, per process


def _kb(v) -> str:
    """MediaInfo bit-rate strings arrive like " 23.9 mbps" or "1 281 kb/s" - keep the number + unit, drop the fluff.
    v3.0.0RC5b: the native (non-transcode) path hands over a raw int (448000) instead of a string - normalize to kbps/Mbps too."""
    if isinstance(v, (int, float)):
        return ("%.1fMbps" % (v / 1000000.0)).replace(".0Mbps", "Mbps") if v >= 1000000 else "%dkbps" % (v / 1000.0)
    return re.sub(r"\s+", " ", str(v)).strip().replace(" kb/s", "kbps").replace(" mbps", "Mbps").replace(" bps", "bps")


def meta(real: str, name: str, kind: str = "container") -> str:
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
        if kind != "photo":   # v3.0.0RC5: photo_meta reuses this with its own assembly; the container line stays as it was
            if vid:
                res = "%sx%s" % (vid.width, vid.height) if vid.width and vid.height else ""
                codec = vid.format or "video"
                vb = _kb(vid.bit_rate) if getattr(vid, "bit_rate", None) else ""
                parts.append(" ".join(x for x in (codec, res, vb) if x))
            if aud:
                # v3.0.0RC5: audio facts grew from bare codec to codec + sample rate + channels;
                # v3.0.0RC5b: units made explicit - "48.0kHz" / "128kbps" instead of bare numbers
                sr = getattr(aud, "sampling_rate", None)
                ch = getattr(aud, "channel_count", None) or getattr(aud, "channels", None)
                ab = _kb(aud.bit_rate) if getattr(aud, "bit_rate", None) else ""
                facts = " | ".join(str(x) for x in (
                    (aud.format or "audio"),
                    ("%gkHz" % (float(sr) / 1000.0)) if sr else None,
                    ("%s ch" % ch) if ch else None) if x)
                parts.append("%s%s" % (facts, " | " + ab if ab else ""))
        if parts:
            line = " | ".join(parts)
    except ImportError:
        no_lib = True
        if not _warned:   # one warning per process, never per render
            _warned = True
            log.warning("media metadata unavailable - pymediainfo missing from interpreter; pip install pymediainfo (dev) or add collect_all('pymediainfo') to tiltboard.spec before exe rebuild")
    except Exception as e:
        log.warning("media metadata failed for %s - %r", name, e)   # full detail to server console; card stays short
    # v3.0.0RC5c: no facts -> no line. The reader-less case keeps its one honest note (the per-process
    # console warning above already carries the install hint); a file pymediainfo simply knows nothing about
    # (ico/wmf, bare binaries) used to print "no metadata for this file" on the card - now it stays empty
    # and the card JS drops the blank strip, same rule as every other meta consumer.
    if line is None:
        line = "no metadata reader on this board (pymediainfo)" if no_lib else ""
    if key is not None:
        _meta_cache[key] = line
    return line


def photo_meta(real: str, name: str) -> str:
    """v3.0.0RC5: one-line facts for a PICTURE attachment - resolution first,
    then whatever the EXIF block carries (ISO, exposure time, f-number, focal
    length / distance, camera). MediaInfo surfaces the EXIF tags as Menu
    attributes ("ExposureTime": "1/200"), so the facts are pulled by tag name;
    a file with no EXIF or no pymediainfo returns "" and the core simply renders
    no line - pictures never *regress* to a note. Never raises."""
    key = (real, os.path.getmtime(real), "photo")
    hit = _meta_cache.get(key)
    if hit is not None:
        return hit
    line = ""
    try:
        from pymediainfo import MediaInfo   # lazy - same hidden-import contract as everywhere else
        mi = MediaInfo.parse(real)
        # v3.0.0RC5b: a RAW (NRW) exposes several Image tracks - the first ones are EXIF/thumbnail
        # carriers without dimensions, the real one comes later; take the first WITH pixels
        img = next((t for t in mi.tracks if t.track_type == "Image" and t.width and t.height), None) \
              or next((t for t in mi.tracks if t.track_type == "Image"), None)
        gen = next((t for t in mi.tracks if t.track_type in ("General", None)), None)
        if img is not None:
            parts = []
            if img.width and img.height:
                parts.append("%sx%s" % (img.width, img.height))
            else:
                # v3.0.0RC5b: pymediainfo can parse a RAW's EXIF (NRW) but report no pixels -
                # let lazy PIL supply the resolution so the line still starts with WxH
                try:
                    from PIL import Image
                    with Image.open(real) as im:
                        if im.width and im.height:
                            parts.append("%sx%s" % (im.width, im.height))
                except Exception:
                    pass
            if gen is not None:
                def num(attr):
                    try:
                        return float(getattr(gen, attr, None))
                    except (TypeError, ValueError):
                        return None
                # EXIF facts sit on the General track as snake_case attrs (verified on a real Xiaomi JPEG)
                iso = num("isosensitivity")
                if iso:
                    parts.append("ISO %g" % iso)
                exp = num("shutterspeed_time")   # seconds as float, e.g. 0.00308 -> 1/325s
                if exp is not None and exp > 0:
                    parts.append("%ss" % ("%g" % exp if exp >= 1 else "1/%d" % round(1.0 / exp)))
                fn = num("irisfnumber")
                if fn:
                    parts.append("f/%g" % fn)
                fl = num("lenszoom35mmstillcameraequivalent") or num("lenszoomactualfocallength")
                if fl:
                    parts.append("%gmm" % fl)
                cam = getattr(gen, "encoded_hardware_model", None) or getattr(gen, "writing_hardware", None)
                if cam:
                    parts.append(str(cam).strip())
            line = " | ".join(parts)
    except Exception as e:   # no lib, unreadable file, odd tag - all just mean "no line"
        log.debug("photo metadata failed for %s - %r", name, e)
    if not line:   # v3.0.0RC5b: pymediainfo only knows real containers - FITS/NRW and friends get a fallback
        line = _photo_fallback(real, name)
    if key[1]:
        _meta_cache[key] = line
    return line


def _photo_fallback(real: str, name: str) -> str:
    """v3.0.0RC5b: resolution for pictures pymediainfo can't read - FITS headers (NAXIS1/2, pure stdlib scan)
    and anything PIL can open (NRW/Nikon RAW is TIFF-based, PIL reads it). Returns "WxH" or "". Never raises."""
    try:
        if os.path.splitext(name)[1].lower() in (".fit", ".fits"):
            with open(real, "rb") as f:
                head = f.read(2880 * 4)   # header blocks are 2880-byte padded; 4 blocks is plenty for NAXIS
            w = h = None
            for i in range(0, len(head) - 79, 80):
                card = head[i:i + 80]
                if card[:3] == b"END":
                    break
                kw = card[:80].split(b"=")[0].strip().decode("ascii", "ignore")
                if kw in ("NAXIS1", "NAXIS2"):
                    try:
                        v = int(card.split(b"=")[1].split(b"/")[0])
                    except (IndexError, ValueError):
                        continue
                    if kw == "NAXIS1":
                        w = v
                    else:
                        h = v
            if w and h:
                return "%dx%d" % (w, h)
        try:
            from PIL import Image   # lazy, optional - NRW and other oddball picture formats
            with Image.open(real) as im:
                if im.width and im.height:
                    return "%dx%d" % (im.width, im.height)
        except Exception:
            pass
    except Exception as e:
        log.debug("photo fallback failed for %s - %r", name, e)
    return ""


def find_ffmpeg(name: str):
    """v3.0.0RC4 detection chain: ffmpeg on PATH first, then the optional
    plugins_ffmpeg.zip bundle (_plugins/_libs/ffmpeg/ - no import, just a path
    check, so the zero-dependency contract holds), then the static-ffmpeg wheel
    (lazy import; the wheel ships a full static binary). Returns the binary
    path, or None with a warning - the caller then lets the card stay metadata
    + download. v3.0.0RC8: the bundle is also checked next to the EXE (frozen
    build - sys.executable), not only next to this module; the failure warning
    now names all three tiers with the exact paths tried, so a remote console
    says which one was missing instead of just blaming static-ffmpeg."""
    ff = shutil.which("ffmpeg")
    tried = ["PATH"]
    if not ff:
        # RC8b: the bundled binary is always ffmpeg.exe - the video's name was
        # wrongly used here, so the bundle never matched ("<video>.exe")
        cands = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "_libs", "ffmpeg", "ffmpeg.exe")]
        if getattr(sys, "frozen", False):   # frozen: also look next to the exe itself
            cands.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "_plugins", "_libs", "ffmpeg", "ffmpeg.exe"))
        for bundled in cands:
            tried.append(bundled)
            if os.path.isfile(bundled):
                ff = bundled
                break
    if not ff:
        try:
            from static_ffmpeg import run as _sf_run
            ff = _sf_run.get_or_fetch_platform_executables_else_raise()[0]
        except Exception as e:
            tried.append("static_ffmpeg (%s)" % type(e).__name__)
            log.warning("media transcode of %s: no ffmpeg - tried: %s - card stays metadata + download",
                        name, " | ".join(tried))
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