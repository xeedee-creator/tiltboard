# Tiltboard — Footprint & Plugin Ideas (design notes, NOT implemented)

> Status: **frozen for discussion** after 3.0.0RC2. The question that started it:
> Tiltboard is meant to be a compact file-share/chat/bulletin board, but 2.x + 3.0
> previews grew it. Is v3.0.0 allowed to be big, or should parts be plugins/downloads?

## Measured library breakdown (2026-12-26, on-disk, Py 3.12 site-packages)

| Lib                |   Size | Role                                |
| ------------------ | -----: | ----------------------------------- |
| numpy (+.libs)     | 51.2MB | FITS fast path only, **optional**   |
| pymediainfo 8.0    | 11.1MB | MediaInfo.dll 11.05MB; code 29KB    |
| lxml               |  8.8MB | python-pptx dependency              |
| Pillow             |  7.0MB | bitmaps, FITS PNG out               |
| libarchive vendored|  6.9MB | dll 3.5 + bsdtar 3.3 + glue 0.13    |
| python-pptx        |  2.4MB | PPTX preview                        |
| rawpy              |  2.4MB | raw_r.dll + vcomp140                |
| psutil             |  0.8MB | py7zr dep                           |
| py7zr + deps       |  0.9MB | 7z listing                          |
| rarfile            | 0.05MB | RAR listing                         |
| static-ffmpeg      |  ~80MB | NOT installed; PATH ffmpeg used now |

- Total excl. numpy/static-ffmpeg ≈ 43MB; big four (pymediainfo, lxml, Pillow, libarchive) = 34MB.
- 3.0's *new* weight is really only media: pymediainfo 11MB + ffmpeg. 2.x stack was already ~28MB.
- pymediainfo/lxml exceed the 5MB rule on-disk; under it if measured by wheel download size.

## Proposal 1 — tiers + plugin folder (source distribution)

- `"file_preview"`: `0` = off (pure stdlib bulletin) · `1` = files tier (2.x set) · `2` = + media.
- `tiltboard/_plugins/` — gitignored drop-target; app.py does one `sys.path.insert(0, …)` at startup.
- `tiltboard/plugins.json` — **committed manifest**, the only thing in git (no 3rd-party bytes):
  per plugin: pypi name, version, license, size, tier, or direct dll/ffmpeg download URL + sha256.
- CLI: `python app.py --plugins list | fetch <name|files|media|all>`;
  fetch = `pip install --target _plugins` (pip resolves deps: psutil, pyppmd, …).
- Card/log fallback message names the missing lib + fetch command.
- Licensing: manifest = links only (like requirements.txt) → no redistribution → no GPL issues.
  Licenses: numpy/lxml/libarchive/rawpy/psutil BSD; Pillow/pptx MIT; py7zr LGPL-3;
  rarfile GPL-2+; pymediainfo GPL-3 (+MediaInfo.dll, PyPI ships it); static-ffmpeg GPL build.
  All are runtime imports in separate modules → two-works reading holds. (Verify via METADATA.)
- Effort: `--plugins` CLI + sys.path ≈ 60–80 lines; tier gating ≈ 30; manifest ≈ 40 JSON lines.

## Proposal 2 — compiled portable releases (end users, no installation)

Two exes, one spec (`TB_FULL=1` env flag switches hiddenimports), same tag:

| Asset                  | Contents                       | Size          |
| ---------------------- | ------------------------------ | ------------- |
| tiltboard-3.0.0-lite   | core onedir, `file_preview: 0` | ~15–20MB      |
| tiltboard-3.0.0-full   | + all preview libs + ffmpeg    | ~120–150MB    |
| tiltboard-3.0.0-src    | core zip (app+manifest+docs)   | <1MB          |

Catches (all known PyInstaller):
1. C-extension DLLs need `collect_all(...)` per lib in the spec (breaks most often).
2. Runtime DLL search: `os.add_dll_directory()` bootstrap when `sys.frozen` (MediaInfo, raw_r, libarchive, ffmpeg).
3. **onedir, not onefile** — onefile re-extracts to temp every launch; slow + AV rescan.
4. numpy stays OUT of both (2.8.0 already chose pure-python FITS); power users → `--plugins fetch`.
5. ffmpeg in full exe = the size decision; recommendation: bundle static-ffmpeg, else "full" isn't full.
6. Unsigned big exe → SmartScreen/AV false positives; code-signing cert optional.
7. Version drift: both build from same commit; only spec differs.

## Open decisions (user, next time)

- [ ] Tiers 0/1/2 semantics — approve?
- [ ] `_plugins/` folder model vs keep pip-into-host-Python?
- [ ] Vendored libarchive.dll: move to `_plugins/` or stay in `_libs/` as documented manual drop?
- [ ] static-ffmpeg: bundle in full exe / PATH-only with download hint / opt-in fetch?
- [ ] numpy: excluded from exes (agreed direction) — confirm.
- [ ] Which release assets 3.0.0 actually ships (lite+full+src? just full?).