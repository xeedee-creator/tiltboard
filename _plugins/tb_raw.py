"""Tiltboard plugin: camera-RAW rasterising (V3.0.0RC4).

Loaded by app.py's plugin registry (tiltboard/_plugins/tb_*.py). SUPPORTS
declares the extensions this plugin serves; the core only imports this module
lazily when a matching file is previewed. rawpy (LibRaw) is imported lazily
INSIDE rasterize() - a wheel-less board degrades to None (the core's plain
Pillow path raises its honest named-reason 404 line) plus one one-shot console
warning, exactly the contract the core's _pil_rasterize used inline.

rasterize(src) returns a PIL.Image (RGB) or None when the wheel is absent.
Order of preference is unchanged from the core's inline code: the camera's own
embedded JPEG/bitmap thumbnail first (near-zero decode cost, skips all demosaic
math), full postprocess() only when no usable thumb exists.
"""
import logging

log = logging.getLogger("tiltboard.raw")

SUPPORTS = [".dng", ".crw", ".cr2", ".cr3",
            ".nef", ".nrw",
            ".arw", ".sr2", ".srf",
            ".orf",
            ".rw2", ".rwl",
            ".raf", ".rfw",
            ".pef",
            ".x3f",
            ".iiq",
            ".erf"]


def rasterize(src):
    """rawpy (LibRaw) -> PIL.Image RGB, or None when rawpy is not installed.
    A corrupt/foreign container raises - the core caller's except gives the
    named-reason 404 line, same contract as Image.open."""
    try:
        import rawpy
    except ImportError:
        if not getattr(rasterize, "_rawpy_warned", False):   # one console note per process, never per render
            rasterize._rawpy_warned = True
            log.warning("RAW preview unavailable - rawpy missing from interpreter; pip install rawpy (libraw wrapper)")
        return None
    from PIL import Image
    import io
    with rawpy.imread(src) as rp:
        try:                        # the camera's own JPEG preview rides inside every RAW file - near-zero decode cost, skips all demosaic math
            th = rp.extract_thumb()
            if th.format == rawpy.ThumbFormat.JPEG and len(th.data) > 512:
                return Image.open(io.BytesIO(th.data))
            if th.format == rawpy.ThumbFormat.BITMAP and th.data is not None:   # bitmap thumbs ship as plain RGB numpy arrays per the libraw contract
                return Image.fromarray(th.data, "RGB")
        except Exception:
            pass                    # some bodies embed nothing usable -> the full decode below decides the card line
        return Image.fromarray(rp.postprocess(), "RGB")   # full pipeline - demosaic + white balance; slow on a big sensor but complete, cached forever after this one pass