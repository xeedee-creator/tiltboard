# Tiltboard — Footprint & Plugin design notes (historical ADR)

> Status: **implemented** in 3.0.0, kept as design rationale. The question that started it:
> Tiltboard is meant to be a compact file-share/chat/bulletin board, but 2.x + 3.0
> previews grew it. Is v3.0.0 allowed to be big, or should parts be plugins/downloads?
>
> **Answer shipped:** neither proposal verbatim — 3.0.0 distributes `plugins.zip` +
> optional `plugins_ffmpeg.zip` (gitignored, built into `dist/`); the frozen exe
> auto-extracts them next to itself on first run and deletes the zips. Core stays
> zero-dependency; `"file_preview": 0` keeps the pure-stdlib bulletin board. The
> measurements and license matrix below remain the reference for any future plugin.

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

## Proposal 1 — tiers + plugin folder (source distribution) *(superseded by zip-extract model)*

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

## Proposal 2 — compiled portable releases (end users, no installation) *(lite/full two-exe idea; shipped as one exe + optional zips)*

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

## Open decisions — resolved in 3.0.0

- [x] Tiers 0/1/2 semantics → not adopted; `"file_preview": 0/1` + `"mediainfo": 0/1` instead, media via optional `plugins_ffmpeg.zip`.
- [x] `_plugins/` folder model → yes; exe extracts `plugins.zip` next to itself on first run, then deletes it. Devs drop `tb_*.py` plugins into `_plugins/` (gitignored).
- [x] Vendored libarchive.dll → shipped inside `plugins.zip` (no manual `_libs/` drop needed).
- [x] static-ffmpeg → separate optional `plugins_ffmpeg.zip` (for users without ffmpeg on PATH); dev machine uses PATH ffmpeg. 3-tier detection: PATH → bundled → metadata-only card.
- [x] numpy → excluded; FITS rasterizer is pure-python (2.8.0 decision held).
- [x] Release assets → one portable exe + `plugins.zip` (files previews) + `plugins_ffmpeg.zip` (media); put all in one folder and run the exe — done.