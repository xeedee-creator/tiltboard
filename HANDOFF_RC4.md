# HANDOFF — Tiltboard V3.0.0RC4: plugin extraction round 2 (raw ✅, fits next, media last)

## Current task

User said: **"ok, then create RC3 checkpoint and start RC4 with the other plugins"** — extract the remaining external-lib-dependent renderers from `app.py` into `_plugins/tb_*.py` modules using the same registry pattern as `tb_pptx`/`tb_7z`.

## State — DONE and verified

### Archive round (previous session, done)
- 4 plugins working: `tb_7z.py` (py7zr), `tb_rar.py` (rarfile), `tb_libarchive.py` (cab/iso), + `tb_pptx.py` (RC3). Shared code: `_plugins/archive_core.py` (342 lines — collectors + render_tree; plugins import it via `import archive_core`, PLUGIN_DIR is on sys.path).
- Core `_archive_listing` (lines ~1443–1482) dispatches 7z/rar/cab/iso to `_plugin_listing(ext, real, name, full)`, zip/tar/msi through `archive_core` collectors.
- Dead code removed from core: `_fmt_size`, `_split_volumes_on_disk`, `_libarchive_entries`. `_is_archive_name` KEPT (2 live uses).
- Smoke-tested via curl `?list=1`: test.zip ✓, CCArmenia.7z ✓, 80.KAV_KIS…rar ✓, DBXUpdateLegacy.cab ✓, OpenXR-Toolkit-1.3.2.msi ✓.

### tb_raw (THIS session, done + verified)
- **`_plugins/tb_raw.py`** created (53 lines): `SUPPORTS` = 21 RAW exts (`.dng .crw .cr2 .cr3 .nef .nrw .arw .sr2 .srf .orf .rw2 .rwl .raf .rfw .pef .x3f .iiq .erf`); `rasterize(src)` → PIL.Image RGB or **None when rawpy missing** (one-shot warning on the function attr `_rawpy_warned`). Thumb-first (JPEG >512B, else BITMAP), full `postprocess()` fallback. rawpy imported lazily inside.
- **Core edit** in `_pil_rasterize` (~line 5472): the old 22-line rawpy block replaced with:
  ```python
  if ext_low in RAW_EXTS:   # v3.0.0RC4: rawpy moved to tb_raw plugin
      m = _plugin_map_get().get("." + ext_low)
      if m is not None and hasattr(m, "rasterize"):
          im = m.rasterize(src)
  ```
  `im is None` falls through to plain `Image.open(src)` unchanged.
- `py_compile` OK; app.py now **6657 lines**. Server restarted, `curl /raw/DSCN0341.NRW` → 200 image/png 2.4MB, `/raw/DSCN0351.NRW` → 200 3.3MB. **tb_raw verified.**

## Immediate next steps

1. **tb_fits** (in progress — was just locating the code): extract only the **numpy fast path** (`_fits_bayer_np` at ~line 306, called at ~line 699 inside the big `_fits_rasterize` function; failure log: "fits numpy fast path failed - falling back to pure-python loops"). Pure-python fallback stays in core. Note: `_fits_sky_smooth` (line 463) and `_fits_poststretch` (line 480) also `import numpy` locally — decide whether they move or stay (they're shared helpers; simplest: move only `_fits_bayer_np` + keep a core hook that delegates to plugin's `bayer_np(...)` if present). The call site at line ~697–702: `if _np is not None: try: if _fits_bayer_np(_np, vals, nax1, nax2, w2, h2, xbayroff, ybayroff, map_a, map_b, seam_blk, lo_all, black_pt, hi_ref, dst): return True except Exception: log.warning(...)`.
2. **tb_media** (last, most entangled): pymediainfo + ffmpeg orchestration, `/media/` route, transcode threads, Range 206. Anchors: `_media_meta_cache`/`MEDIAINFO_EXTS`/`_MEDIA_ENC_LOCK` ~line 905, `_media_meta` follows (~935, pymediainfo lazy import), `_ffmpeg_preview` route at ~5014, `/media/` 503 handling.
3. **Docs at RC4 close**: CHANGELOG.md (RC4 at top, RC3 at line 5), README.md (plugin section ~219), SESSION_STATE.md (12 lines, bump to RC4), memory MCP, git commit on user's word. Cosmetic: banner in app.py still says "v3.0.0RC2" (seen in startup log).

## Plugin registry pattern (reference)

- app.py lines ~968–1015: `_plugin_map` (ext → module, built lazily on first use), `_plugin_map_get()` scans `PLUGIN_DIR` for `tb_*.py`, inserts PLUGIN_DIR into sys.path, imports each, collects `SUPPORTS` lists.
- `_plugin_listing(ext, real, name, full)` — listing contract (returns text/HTML fragment).
- Raw contract is different: `rasterize(src)` — core checks `hasattr(m, "rasterize")`. Fits/media will need similar per-plugin entry points.
- Example plugin: `_plugins/tb_7z.py` (29 lines) — docstring + `SUPPORTS` + `listing()`; lazy wheel import inside; one-shot warning.

## ⚠️ Recovery rules / constraints (user's own)

- **Never `replace_file` on app.py** (unless fully read) — it once wiped 6929 lines to 39. Use `edit_file_tool` or run_python line-splice. Recovery: `git checkout -- app.py`. (tb_raw.py was fine — new file.)
- **@persistent-memory MCP** for findings; keep compact (<16–30K); delete outdated before adding; never read_graph; 1 lookup/turn.
- **"Stop looping"** — don't re-verify endlessly.
- **Smaller code pieces** when editing — big rewrites errored before.
- **No vision (mmproj)** — not installed, crashes.
- Restart :8000 after app.py edits; user tests in browser.
- Git: local commits on ask only, no push.
- Checkpoints: V2.5RC1 … V3.0.0RCx.
- Zero-dependency model: core = stdlib only; libs lazy; missing lib → one honest card line + one-shot console warning. `file_preview: 1` default; 0 = no previews.

## Key facts

- **Git repo** `tiltboard/`: `e012643` RC3, `aee4590` RC2, `997d746` RC1; 2.9.0 fork=`d94eb33`, 2.8.1=`51ff287`, 2.8.0=`442f261`. Tree: RC3 + untracked `_plugins/` (archive_core, tb_7z, tb_rar, tb_libarchive, tb_raw, tb_pptx) + modified app.py (archive round + tb_raw, uncommitted).
- **Runtime**: Python 3.12; python-pptx, py7zr, rarfile, pymediainfo, rawpy, Pillow, numpy installed; ffmpeg on PATH; libarchive DLL at `tiltboard/_libs/libarchive-3.8.11-msvc-x64/libarchive.dll`.
- **Server :8000 RUNNING now** (restarted this session, log `/tmp/tb_rc4.log`). Kill: `netstat -ano | grep :8000` + `taskkill //PID x //F` (Git Bash: double slashes).
- Test files: `tiltboard/data/`: test.zip, CCArmenia.7z, 80.KAV_KIS_05.03.09.rar, DBXUpdateLegacy.cab, OpenXR-Toolkit-1.3.2.msi, DSCN0341.NRW, DSCN0351.NRW. `e:\AI\projects\`: fits files (2026-10-04_*.fits, Light_C_92_30.0s_IRCUT_20260306-031836.fit), iso, msi.
- config.json `file_preview: 1`; stays uncommitted at checkpoints.

## Relevant files

| Path | Significance |
|---|---|
| `E:\AI\projects\tiltboard\app.py` | Core; **6657 lines**; registry ~968–1015; `_pil_rasterize` ~5472; `_fits_rasterize` + numpy call site ~697–702; `_fits_bayer_np` ~306; media anchors ~905+ |
| `E:\AI\projects\tiltboard\_plugins\tb_raw.py` | NEW this session — verified working |
| `E:\AI\projects\tiltboard\_plugins\archive_core.py` | Shared collectors + render_tree |
| `E:\AI\projects\tiltboard\_plugins\tb_7z.py` | Reference plugin pattern (29 lines) |
| `E:\AI\projects\tiltboard\_plugins\tb_pptx.py` | Reference plugin (285 lines) |
| `E:\AI\projects\tiltboard\CHANGELOG.md` | 610 lines; RC3 at line 5 |
| `E:\AI\projects\tiltboard\README.md` | 241 lines; plugin section ~219 |
| `E:\AI\projects\SESSION_STATE.md` | 12 lines; says RC3, bump for RC4 |

## Plan (approved by user's "start RC4 with the other plugins")

Per-plugin: write module → delegate from core via `edit_file_tool` → `py_compile` → restart :8000 → curl-test with a sample file → next. tb_raw done; fits next; media last; docs at close.