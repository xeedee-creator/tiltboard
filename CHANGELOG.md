# Changelog

All notable changes to Tiltboard are documented here. Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions use [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [3.2.0] - 2026-12-30

### Added (rc4)
- **Welcome-dialog polish round** - five refinements after the first onboarding test:
  - Title is now **"Welcome to Tiltboard!"** (bold brand name).
  - The dialog prefills every value-box from `config.json` defaults (`DEFAULT_COLUMNS`, `DEFAULT_ROWS`, `DEFAULT_ROTATION`, `DEFAULT_STYLE`), so a new user starts from the admin's chosen baseline instead of empty fields; the phone rule (`cols=1` under 700 px) still wins afterwards.
  - The hint text became a **coloured bubble** - each tour step has its own hue (blue → violet → amber → green) - and a connector line is drawn from the bubble down to the flashing control group (columns/rows/rotation share ONE rectangle; the buttons group gets its own flash). The line is measured in overlay coordinates, so it stays attached at any window size.
  - After the dialog closes, the **gear icon flashes 3×** (yellow glow) once the board reloads - a one-shot `sessionStorage` flag survives the reload, so the user immediately sees where the settings went.
  - **Start/Login is its own tour step**: the button is always visible on the dialog (labelled "Start" on a locked board, "Login" otherwise), and step 4 introduces it with its own bubble + flashing buttons group; the Next button no longer hides it.
- **First-visit onboarding dialog** - a brand-new visitor (no `tiltboard` cookie AND no `tiltboard_seen` marker) no longer just lands on the board: a centred welcome dialog appears with the name field first (cursor in it, hint text explains it prefixes every post), then the same options as the cookie panel - style dropdown (same list, same preselect), columns, rows, rotation - and a Next button that walks a short 3-step tour (1: fill your name → 2: pick a theme → 3: configure your grid + rotation), flashing the matching controls at each step. The final step shows the Start/Finish button, which writes the cookie, closes the dialog with a fly-to-the-gear animation and reloads. On a password-protected board the visitor sees a Start step first, then the tour - the login overlay (z 70) sits under the dialog (z 80) so nothing stacks wrongly. A tiny `tiltboard_seen=1` marker cookie (1 year) is written as soon as the dialog is shown, so the dialog never reappears even when every choice is default (the main cookie only stores non-defaults); opening the gear panel by hand also counts as welcomed. The cookie panel stays as the fallback/settings path - nothing is removed.

### Fixed (rc4)
- **`seen()` never matched** - the old check `p.trim() === FIRST_SEEN` never matched the stored pair `tiltboard_seen=1`, so the welcome dialog greeted again after the login round-trip; it now matches the cookie NAME (`startsWith(FIRST_SEEN + "=")`).
- **Login round-trip persistence** - Start/Login click on the last step with auth: the seen-marker is written at click time (no timeout race), the dialog values are copied into the settings inputs, `tbWriteCookie(...)` runs directly (the settings box is hidden, so closeAndReload would skip it), `tbCookiePrefill(inputs)` applies them, the dialog minimizes out, and `tbRelock(true)` raises the login overlay. The name is no longer lost after login.
- **`tbRelock` exposed on window** + 2-arg call marks the settings box `data-relocked` (the Login step restores it without instant-dismiss); the click handler is wrapped so the event isn't passed as keepHeader.
- **Gear-open cookie prefill** - a fresh `readCookie()` at click time (the load-time snapshot can be stale); covers the box returning without a gear click; name/style/cols/rows/rot all restored.
- **Gear-open toast** - the permanent "Changes are saved to your browser (cookie) and applied on reload." hint is removed from the settings box; a new `#settingsHint` toast shows on gear-open and fades after 3 s.
- **Step-gating** - step 0 only Name editable, step 1 Name+Style, step 2+ all; `.wc-locked` dimming class; Next disabled while Name is empty (step 0 only); flash+gating run before Start too (locked board).
- **Step-1 connector line invisible** - the line targets the row, not the input; threshold h>4→h>2, width 2→3 px.
- **Step-3 hint text** - "Press Start to unlock the board — the password comes next." (locked) / "Ready! Press Login to change user level — or Finish to start posting." (unlocked).
- **Flash loops** - `.wc-flash` / `.wc-flash-btns` now `infinite` (blink until Next is pressed) instead of 2 cycles.
- **`rotRead` helper** - cookie value wins, `window.DEFAULT_ROTATION` as fallback; used by every prefill path.
- **`writeCookie` pure-build** - removed the merge of old cookie keys (the cookie only ever holds 5 keys; absence = default); `Number.isFinite` guards (NaN never enters the cookie string); rot is now symmetric (0 and 1 both written when ≠ default) → fixes the rows return-to-default one-way trap (5→3→5 stuck).
- **`/styles` race fix** (earlier in this RC cycle) - the style dropdown list no longer races the first cookie prefill.

### Added (rc3)
- **Rotation checkbox** - the cookie settings panel (gear icon) gains a **Rotation** checkbox next to the Rows num-box. Unchecking it renders every card perfectly straight (0°) - both the server-rendered initial HTML and JS-appended cards, via a `.tilt { --tilt: 0deg !important; }` override that beats the inline per-card angle without touching either render path; hover/post animations keep running. The state is remembered per browser in the `tiltboard` cookie (`rot=0`, written only when it differs from the default - the same cookie-free-defaults rule as cols/rows). The default for a new user comes from config `"rotation"` (currently `1` = tilt on); the cookie round-trip and the log line (`page opened by … rot=0`) are covered. The config key itself is unchanged - it is now only the new-user default, the checkbox overrides it per browser.

### Fixed (rc3)
- **Rotation checkbox polish** - the new checkbox no longer inherits the text-field styling (padding, full width) of the other settings inputs: it renders as a compact 17×17 square with the theme's accent colour.

### Added (rc2)
- **CSV grid preview** - `.csv` leaves the plain-text family and gets its own renderer: the separator (`,` `;` TAB `|`) is auto-sniffed by counting occurrences over the first 20 lines (comma wins ties), then the values are laid out as a real grid table - solid 1px borders on every cell plus one fat 2px outer frame via `border-collapse`, reusing the table CSS that xlsx/ods already ship. Quoted fields and `""` escapes are honoured (minimal RFC 4180). A UTF-16 LE/BE BOM is detected on the raw bytes and sliced off (it used to leak into the first cell as two junk chars). No separator found in the whole file → the old capped `<pre>` text view stays. The small card fits the columns to the measured slot width and caps at 20 rows, with one compact `… N more columns and M more rows - double-click for the full grid` line below the fat border; the big card re-parses the full file with the same sniffed separator and renders the uncapped grid, scrollable on both axes (raw text is stashed on the slot, so no second fetch).

### Added (rc1)
- **File size on cards** - every file-attachment card now shows the file size in brackets next to the filename: `📄 MyFile.txt (12.4 KB)` on the board, and the fuller shape `📄 MyFile.txt (12.4 KB | 30.12.2026 19:12)` on the big (double-click) card. The info is never part of the file link and never touches chat.txt - it is resolved at render time from `os.stat` on the data folder, so a renamed/moved/deleted file simply loses its suffix. Units follow the mediainfo convention (KB, MB, GB).
- **Created + modified on the big card** - both timestamps are shown (`29.12.2026 18:40 | 29.12.2026 19:12`); when they are within 60 s of each other only one stamp is shown. (Windows ctime is a change-time, and mtime survives copies/sync - robot and `server_1_sync` re-rooted files alike.)
- **Real creation date from embedded metadata** - a copied file gets ctime = copy time while mtime keeps the original's, so the fs stamps alone can read backwards ("created 29.12 → modified 21.12"). The label now prefers a creation date the file itself carries, extracted at render time (cached, fail-soft to the fs stamps): EXIF `DateTimeOriginal` (images), `dcterms:created` in OOXML `docProps/core.xml` (docx/xlsx/pptx), `meta:creation-date` in ODF `meta.xml` (odt/ods/odp/…), PDF `/CreationDate` D:stamp (incl. the `+01'00'` offset form) with an XMP `xmp:CreateDate` fallback, the COFF `TimeDateStamp` of the PE header (exe/dll - the link/build epoch, already UTC; zeroed or pre-2000 stamps are rejected so reproducible builds fall back to the fs stamps), RAW camera files (dng/cr2/cr3/nef/nrw/arw/orf/pef/rw2/raf/x3f/… - EXIF `DateTimeOriginal` for the TIFF-based ones, `encoded_date` via pymediainfo for the container-based ones like nrw/cr3/raf/x3f), and - when the pymediainfo plugin lib is present - `encoded_date` of the first media track (mp4/mkv/avi/mov/wma/…, UTC-normalised). When the modification is earlier than the creation (plain copied file, no embedded date) only the single earlier stamp is shown; the arrow form appears only when the file was genuinely modified after it was created.
- **Culture-aware date-time, straight from the OS** - the stamp is formatted with the Windows short-date + short-time patterns via ctypes `GetDateFormatW`, so a cs-CZ board reads `30.12.2026 16:13` and an en-US board `12/30/2026 4:13 PM`, separator included. The DMY/MDY/YMD order is derived from the formatted string itself, not from `LOCALE_IDATE` - the API flag proved unreliable (it reported MDY on this cs-CZ machine whose actual pattern is DMY); per-order fallback separators (`.`, `/`, `-`) cover a failed API call.
- **Robot tombstone, same stamp** - the v3.1.0 tombstone line (`file <name> removed at …`) now uses the same culture-aware format.
- Both render paths carry it: the JS poller (`tbSetLabel`, all four label call sites) and the server-rendered initial HTML (same `data-size`/`data-mtime` attrs on the download link, so the zoom-clone re-label hook works with no-flash parity).

### Fixed (rc1)
- DMY/MDY order bug introduced mid-cycle: order was taken from `LOCALE_IDATE` while the separator came from `GetDateFormatW` - on this cs-CZ machine the two disagreed and produced `12.29.2026`. Order is now parsed from the formatted string (today's day/month disambiguate; genuinely ambiguous day==month falls back to the API flag).

## [3.1.0] - 2026-12-29

### Added
- **Data-folder robot** - optional background watcher thread. New config key `"robot"`: when it holds a name (e.g. `"robot": "MyRobotName"`), a daemon thread polls the data folder every 5 s and posts every new, stable file (size + mtime unchanged for one interval) as a chat card from that virtual user, in the same format as a real post. Subfolders are ignored; a first scan after (re)start only records the baseline and posts nothing.
- **Tombstones (in-place)** - when a file is deleted from the data folder, the robot rewrites the card, replacing the `file://...` tail with `<author>: file <name> removed at YYYY-MM-DD HH:MM` (rating tail and line ID are preserved); the supervisor deletes tombstone cards manually.
- **Robot = superadmin** - the tombstone scan no longer requires the line to be robot-posted: any user's dangling `file://` line is tombstoned (absolute-path links only when the file is genuinely gone); a live-test bug (human-posted line skipped, card stayed with a 404 attachment) is fixed.
- **Robot drops its own card** - when a vanished file's dangling line is the robot's OWN post, it is deleted from chat.txt instead of tombstoned (a tombstone of the robot's own card would be a redundant duplicate); only human-posted lines get the tombstone. If only the robot had posted, the card is simply removed with no trace. Already-tombstoned legacy robot lines (whose `file://` tail was rewritten) are cleaned up by the same rule, even when no human line remains.
- **Sync support** - robot posts and tombstone rewrites propagate to a passive board via the sync `edit` action, like any other user action.
- Zero dependencies: plain `os.scandir` polling + per-thread wake events, no watchdog library.

### Tests (T1-T9, all pass)
- T1 drop -> post, T2 delete -> tombstone, T3 restart mid-flight (baseline re-absorbs, no duplicate post), T4 already-full folder, T5 ghost file (drop + delete within one tick), T6 rated card tombstone (rating tail survives), T7 two-board sync (post + tombstone forwarded), T8 live tombstone of a human-posted line (superadmin rewrite), T9 robot drops its own card on delete (no tombstone) + legacy tombstoned robot line cleaned.
- Bug found by T1 and fixed: the new-file loop re-observed a file and then the unconditional baseline re-assignment swallowed it before it was ever posted; the baseline is now updated per file.

### Changed
- `config.json` sample: new `"robot": ""` key (empty/missing = robot off, same as pre-3.1).

## [3.0.0] - 2026-12-27

The wide-format release. Eight RCs in one day, one arc: **video/audio preview**, a **plugin architecture** that keeps the core zero-dependency, **metadata lines** on every informative format, **`.eml` mail**, a **richer highlight palette**, and the **big-card scroll + ffmpeg-detection fixes**. The compact bulletin board of 2.x is now a full-preview board — without ever losing its zero-dependency contract: every heavy lib is lazy-imported, every missing lib or plugin degrades to one honest card line, and `"file_preview": 0` still silences everything.

### The 3.0.0 arc
- **RC1–RC2 — media.** Native `<video>`/`<audio>` previews (mp4, webm, m4v, mov, mp3, wav, ogg, flac, …) with honest degradation; `pymediainfo` facts line for the rest (avi, mkv, wma, mpg); ffmpeg webm transcode pipeline (threaded, `.part` + 503 polling, HTTP Range 206 seeking, audio downmix, auth-park self-heal, big-card time carry-over from the small card).
- **RC3–RC4 — plugins.** `_plugins/tb_*.py` registry (`SUPPORTS` + `listing`), all heavy-lib renderers extracted from the core (tb_7z, tb_rar, tb_libarchive, tb_pptx, tb_raw, tb_fits, tb_media + shared `archive_core`); `plugins.zip` (32.1 MB, all deps + libarchive DLL + licenses) and `plugins_ffmpeg.zip` (38.6 MB, gyan ffmpeg.exe) ship as drop-in packs; `file_preview: 1` becomes the default.
- **RC5 — metadata.** One facts line between username and content on pictures (EXIF), native media, archives (files | ratio | method) and exe/dll (VERSIONINFO); `mediainfo` config switch; filename download link on picture cards; 2× icon rule.
- **RC6 — hygiene.** `file_preview: 0` is total (native images included, meta line ellipsized at card edge); `.eml` pretty mail view (stdlib `email`, zero deps); non-CAB `.icl` DIB-scan; exe/dll/ico icon pipelines reordered biggest-icon-first.
- **RC7 — polish.** Six-token `color-mix` highlight palette readable on every theme; `.eml` 20px font + full content on the big card; attach button 16 → 19px.
- **RC8 — fixes.** Big-card scroll fix (html/eml no longer truncated — full document reachable on any window size); ffmpeg detection hardened to an honest 3-tier warning listing every tried path, and the bundled-exe path fixed (`ffmpeg.exe`, not the video's own filename) — a machine with no ffmpeg on PATH now transcodes straight from `plugins_ffmpeg.zip`.

### Notes
- **Versions 2.9.0 (fork)** stays as the frozen astrophotographer edition with the full FITS parameter set; 3.0.0 keeps only the tuned base FIT(S) workflow — no config knobs needed.
- **Distribution:** tiny core (source or exe, native previews only) + optional plugin packs; `plugins.json` is the source-route manifest (links, no redistribution).
- **Automatic plugin unpack** — drop `plugins.zip` and/or `plugins_ffmpeg.zip` next to the exe (or `app.py`) and the first start unpacks each into `_plugins/` and deletes the zip; a failed unpack keeps its zip so the next start retries. No manual unzipping, ever.
- The full RC-by-RC detail is in the blocks below.

## [3.0.0RC8] - 2026-12-27

The final-fix RC — big-card scrolling and the bundled-ffmpeg detection, both found by real-world testing on a second machine.

### Fixed
- **Big-card scroll truncation** — html (and the `.eml` text path) on the big card lost the tail of the document on smaller windows: the iframe height was capped to the *small*-card measure. The full document is now reachable by scroll on any window size (the same fix pattern `.eml` already had).
- **ffmpeg detection (2 bugs)** — the frozen-exe fallback looked for the bundled ffmpeg only relative to `__file__` (empty next to an exe) and then built the path from the *video's* filename instead of `ffmpeg.exe`. `find_ffmpeg()` now also checks `_plugins/_libs/ffmpeg/ffmpeg.exe` next to `sys.executable`, and a failure logs one honest warning listing all three tiers with exact paths: `PATH | <plugin dirs> | static_ffmpeg (reason)`. Verified on a second PC with no ffmpeg anywhere — mkv transcodes from the bundle.

### Changed
- **Distribution zips live in `dist/`** — `plugins.zip` / `plugins_ffmpeg.zip` and the built exe are kept under the gitignored `dist/` folder; the exe auto-extracts either zip found next to it on first start and deletes it afterwards.

## [3.0.0RC7] - 2026-12-27

The highlight-polish RC — a richer syntax-highlight palette on every code-ish format, `.eml` readability fixes, and a more visible attach button.

### Added
- **Richer syntax-highlight palette** — highlighting is no longer style-bound to ~3 colors: comment = ink-55 italic, keyword = accent-600, string = `#c9823d`, number = `#d15b6a`, function = `#a06fd6`, attribute/variable = `#3fa8b8`. All six are `color-mix`'d with `var(--tb-ink)` so every theme (light or dark) keeps readable contrast. Covers all highlighted formats — scripts, json, xml and friends, plus the merged `.md` style (old header font-sizes + colors restored).
- **`.eml` full content on the big card** — `fillFullContent` re-creates the mail iframe with `?eml=1&full=1`, so the 20-line cap on the plain-text fallback lifts on the big card (mails with an html part were never truncated; the param only touches the text path).

### Changed
- **`.eml` font size** — the rendered mail doc (header table + body) goes 12/13px → 20px: 10px effective on the small card (matching the text contract) and a comfortable 20px on the big card, in line with the other text formats. The parse-failure fallback doc matches.
- **Attach (📎) button** — icon font-size 16 → 19px; the thin paperclip glyph was barely visible between the smiley and Post. Height stays 42px so the composer row stays flush.

## [3.0.0RC6] - 2026-12-27

The preview-hygiene RC — `file_preview: 0` finally means *no previews at all*, `.eml` mail gets a pretty rendered view, and every icon-bearing format (exe/dll/ico/icl) now shows the **biggest** embedded icon instead of whatever the first extractor happened to return.

### Added
- **`.eml` mail preview** — stdlib `email` (lazy-imported, zero deps) renders a pretty mail document in the sandboxed iframe: header block (From/To/Date/Subject with decoded MIME words), html or plain body, attachment list. Honours the same preview contract as every other format (small card + big card, selection button, download link).
- **Non-CAB `.icl` containers** — icon libraries that are not real MS-CABs (GUID + wrapper, DIBs raw in the file) are DIB-scanned directly instead of failing with "no embedded DIB image".

### Changed
- **`file_preview: 0` is total** — native inline images (png/jpg/gif/svg/…) no longer render either; only the meta line (when `mediainfo: 1`) and the download link remain. The meta line truncates with `…` before overflowing the small card, full text on the big card.
- **Uniform empty line** — the gap between the metadata line and the content is now identical on every format.
- **exe/dll icon pipeline reordered** — the real PE `.rsrc` tree parse (`_pe_icon_png`, biggest `RT_GROUP_ICON`) runs FIRST, then the raw byte scanner, then GDI+ rasterise, then `_shell_icon_png` (ExtractIconExW/SHGetFileInfo) as last resort. Fixes the raw scanner's false-positive DIB winning over the accurate parse (real System32 shell32.dll → 80×160).
- **ico biggest-entry-first** — the `.ico` branch scans the ICONDIR for the biggest entry before touching GDI+; PNG-compressed entries are served verbatim, DIB entries re-packed into a single-image ICONDIR. GDI+ `ExtractAssociatedIcon` (which only ever returns 16×16) is now last resort. Verified: a 9-entry 256×256-max `.ico` renders 256×256 instead of 16×16.

## [3.0.0RC5] - 2026-12-27

The metadata RC — every picture, media, archive and exe/dll card now carries one info line between the username and the content, and pictures finally get the filename download link like every other format.

### Added
- **Picture metadata line** — when `pymediainfo` is present, picture cards show one line under the image: resolution + EXIF facts (ISO, shutter, F-number, focal length, camera model), e.g. `4080x2304 | ISO 50 | 1/325s | f/1.6 | 24mm | 22101316UG`. Server-rendered via a lazy `tb_media.photo_meta()` import, fail-soft: no lib or no EXIF → no line, no error. Covers inline images **and** the rasterised families (psd/tiff/tga/pcx/RAW/FITS) via the widened `?mediainfo=1` route guard (`PICTURE_EXTS`).
- **Native media metadata line** — `.mp4/.webm/.m4v/.mov/.ogg/.oga/.mp3/.wav/.flac/.m4a/.opus/.aac` cards fetch `?mediainfo=1` from JS and show one line under the player: audio → codec, sample rate, channels, bitrate (e.g. `AC-3 48.0 Khz 2 ch 448k`); video → codec, resolution, bitrate. Empty response = no line, player untouched.
- **exe/dll metadata line** — `_exe_info_line()` parses the PE VERSIONINFO block with pure stdlib (raw UTF-16 scan, no lib) and renders `v3.7.3.0 (product 3,7,3,0) | Audacity 3.7.3 Setup | Audacity`, same `?mediainfo=1` contract as media.
- **Archive metadata line** — one facts line above the file tree: total files | raw→compressed % | method, per format best-effort (zip/tar/7z/rar/…), same `?mediainfo=1` contract.
- **`.icl` support** — MS Installer icon library (an MS-CAB of DIBs); the biggest DIB entry wins and is re-packed as `.ico` and rasterised like any icon.
- **2× icon rule** — ico/exe(icl) icons render at 2× only when the 2× box fits inside the card; the big-card zoom re-renders with the larger card box.
- **Filename download link on picture cards** — `📄 name` link under the image, identical to every other format (server render and JS render in lockstep); the hover ⬇ icon stays.
- **`mediainfo` config switch** — default `1`; set `"mediainfo": 0` to deactivate the facts line everywhere (media, pictures, archives, exe/dll).

### Changed
- **Meta-line position unification** — exactly one line between the username and the content on ALL formats: media above the player, pictures above the picture, exe/dll/ico/icl/wmf above the raster; fail-soft with no "no metadata for this file" text (JS hides empty metas).
- **ico/exe CSS flex-wrap fix** — the meta line sits above the icon, not beside it (slot no longer flex-rows the two).
- **DLL icon via `ExtractAssociatedIcon`** — `_gdi_rasterize` now routes `.dll` through the PowerShell `Icon.ExtractAssociatedIcon` path (Explorer-style shell/icon-cache) instead of `FromFile`, which rejects DLLs; DLLs without their own icon get the shell default, exactly like Explorer. The raw `.rsrc` scan stays first for the exe branch (Audacity keeps its biggest icon).
- **`tb_media.photo_meta()`** — new entry point with its own cache key; General-track snake_case attrs only, never raises, one-time server warning when the lib is missing.
- **`tb_media.meta()` enrichment** — `kind` parameter; audio facts now include sample rate and channels alongside bitrate.

## [3.0.0RC4] - 2026-12-27

The full extraction RC — every heavy-lib renderer is now a plugin and both distribution zips ship next to the code. Core `app.py` drops 6929 → 6363 lines; the zero-dependency contract is untouched (plugins lazy-import their libs, nothing loads at startup, `file_preview: 0` stays inert).

### Added
- **Seven more plugins** — `tb_7z` (lazy `py7zr`), `tb_rar` (lazy `rarfile`), `tb_libarchive` (lazy `libarchive`), `tb_raw` (lazy `rawpy`, camera RAW `.nef`/`.cr2`/`.nrw`/…), `tb_fits` (Bayer demosaic + asinh pipeline, numpy fast path with pure-python fallback), `tb_media` (metadata line + ffmpeg transcode) — plus a shared `archive_core.py` helper the three archive plugins reuse. ODF stays in the core (stdlib-only); the 2.9.0 fork keeps the full FITS parameter set.
- **`plugins.zip` (32.1 MB)** — the pre-built plugin pack: all 23 plugin wheels/deps, the `libarchive` DLL, and a `THIRD_PARTY_LICENSES.txt` at the root covering every shipped component (rarfile = ISC, pymediainfo = MIT, py7zr/pyppmd/pybcj/pyinflate64/pymultivolumefile = LGPL, libarchive python glue = GPL-2.0 / DLL = BSD-2).
- **`plugins_ffmpeg.zip` (38.6 MB)** — the optional media pack: one GPL (gyan) `ffmpeg.exe` with its `LICENSE.txt` and `SOURCE.txt`; dropped into `_plugins/_libs/ffmpeg/` it is found without a PATH install.

### Changed
- **ffmpeg discovery chain in `tb_media`** — PATH → `_plugins/_libs/ffmpeg/ffmpeg.exe` → lazy `static_ffmpeg` wheel; the old `_media_encode` method and its `shutil` import are gone from the core, the `/media/` route and `?mediainfo=1` gate dispatch through the plugin map like every other listing.
- **`plugins.json` repositioned** — it is the *source-route* manifest (links only, no redistribution, the pip-fetch path for source/Linus-style installs), complementary to the zips, not a license replacement.

## [3.0.0RC3] - 2026-12-27

Plugin architecture RC — the first step of the compact-core plan from `PLUGIN_IDEAS.md`: preview code for heavy-lib formats moves out of `app.py` into `tiltboard/_plugins/tb_*.py` modules. The core keeps the zero-dependency contract; libraries stay host-installed and are lazy-imported *inside* the plugin, so nothing extra loads at startup.

### Added
- **Plugin registry in the core** — `PLUGIN_DIR = <app>/_plugins`; on the first preview request the core scans `tb_*.py`, imports them, and maps each module's `SUPPORTS = [".ext", …]` list to its `listing(real, name, full=False)`. A missing plugin or a plugin-side explosion degrades to one honest card line + one console warning, same shape as every other listing failure.
- **`tb_pptx.py` — first extracted plugin** — the whole PowerPoint renderer (positioned slide boxes, proportional cqw spans, small-card-first-slide + tail, full-card all-slides) moved from the core's `_office_text_listing` into `_plugins/tb_pptx.py` (~285 lines, stdlib-only imports; `python-pptx` is imported lazily inside `listing()`). Identical output contract — verified byte-for-byte via `?office=1` and `?office=1&full=1`.

### Changed
- **`file_preview: 1` is now the default** even for the core build — native stdlib previews are on out of the box; users can switch them off. Formats that need heavy libs live in plugins and simply stay inert when the plugin folder or the lib is absent.

## [3.0.0RC2] - 2026-12-26

Media-pipeline hardening RC on top of RC1 — no new formats, everything about making the transcode path robust and the playback feel continuous.

### Changed
- **Threaded transcode** — ffmpeg runs on a daemon thread writing `<name>.webm.part`; readers see a locked `.part` and get 503, the client polls (288 × 5s) instead of blocking a worker; finished files are renamed into `_cache/media/` atomically.
- **Audio in transcodes** — `-c:a libopus -b:a 128k -ac 2`, so AC-3/DTS sources come through the big card with sound (stereo downmix).
- **Big-card carry-over unified** — both native-player and transcode cards resume the big card from the small card's playback timestamp (`#t=…` fragment); small card pauses when the big card opens.

### Fixed
- **HTTP Range 206** in `_ffmpeg_preview` — seeking inside a cached webm no longer restarts or stalls.
- **Probe retry** — the 1-byte Range probe retries `.catch` 3× before declaring the file unplayable, killing spurious "not playable" on slow disks.
- **Auth-park self-heal** — a 401-parked transcode re-arms via a GET (not HEAD) once the session cookie is back, so no card stays stuck on "checking for a playable transcode…".
- **First frame** — `#t=0.001` fragment forces browsers to paint frame 1 instead of a blank poster.

## [3.0.0RC1] - 2026-12-26

First RC of the 3.0.0 big release: video/audio preview, in three user-approved stages. Zero-dependency contract holds — every new import is lazy, and `file_preview: 0` imports nothing.

### Added
- **Native video/audio previews (stage 1)** — mp4, webm, m4v, mov render as `<video controls playsinline>`; mp3, wav, ogg, oga, opus, flac, m4a, aac render as `<audio controls>`. A codec the browser can't decode (hevc mov, exotic aac) degrades to one honest "not playable in this browser - download below" line instead of a dead player; the download link always stays on media cards.
- **pymediainfo metadata line (stage 2)** — containers browsers can't play inline (avi, mkv, mka, wma, mpg, mpeg) show one server-generated line `HH:MM:SS | format | video codec+resolution | audio codec` on the card, via lazy `pymediainfo` (8.0.0, bundles MediaInfoLibrary) behind a `?mediainfo=1` gate; result cached by (path, mtime), never raises, ImportError = one console warning.
- **ffmpeg big-card transcode (stage 3)** — double-clicking a stage-2 card probes `/media/<name>` (1-byte Range): 200 → the full webm is appended and plays (VP9 crf 33, realtime, video-only, cached in `_cache/media/` with mtime-stale rule); 503 → transcode in flight, retried once after 2s; 404 → no ffmpeg around, metadata line + download stay. ffmpeg is found on PATH first, then falls back to a lazy `static_ffmpeg` wheel fetch. Transcodes are big-card-only — the small card never requests `/media/`.

## [2.8.1] - 2026-12-26

### Fixed
- **FITS hot-pixel detector** — the vectorized numpy fast path now matches the pure-python twin exactly: label-convergence fix (was accepting 349,900 px vs twin's 479,119 on fixture 0083), flatness gate widened to size≤8 / spread<24 for 5–8px groups, and poststretch vectorization applied. Rendering time acceptable, no 404 warnings, no errors, picture quality verified.

## [2.8.0] - 2026-12-26

### Added
- **FITS previews (`.fit` / `.fits`)** — Base support with a one-pass hot-pixel detector (replaces single-channel spikes with 8-neighbor average) and a standard asinh-stretch pipeline. All FITS configuration knobs (color boost, green boost, etc.) have been removed to maintain zero-dependency simplicity; advanced tuning is available in the 2.9.0 fork via `FITS_CONFIG.md`.

## [2.9.0] - 2026-12-22

Closes the 2.8.0 RC1–RC6 line (vector/bitmap previews + astronomy FITS) and the 2.7.0 tuning tail (spreadsheet borders/fills, code-highlighting extensions, archive tree line-spacing); one combined entry because 2.8.0 was never sealed on its own.

### Added
- **Astronomy FITS previews (`.fit` / `.fits`)** — a pure-stdlib reader (numpy fast path with a Python fallback) renders uncompressed FITS straight onto the card: `BAYERPAT` Bayer demosaic (GRBG and friends), int16 decoded through its two's-complement `BZERO` bias, and pixels always starting at the 2880-byte block boundary after the `END` card (the NINA header-pad fix — a C# writer that skipped the ASCII padding used to shear the whole mosaic by exactly 1000 pixels). The render pipeline is a full astro stack: per-channel sky-median subtraction, quantile black point, asinh stretch, green/violet balance, saturation lift, S-curve contrast and a value-gated grain smoother — every stage a config knob.
- **`fits_config.json` side file** — all 14 `fits_*` knobs moved out of `config.json` into their own file so the main config stays clean for board/server tuning; a missing file is written out with the user-validated working baseline, a stray `fits_*` key left in `config.json` is superseded per key with a startup warning, and the whole tuning story is documented in **FITS_CONFIG.md** (restart + delete `_cache/fits/*.png` after edits).
- **Camera RAW previews** — `.nef` / `.cr2` / `.nef`-style RAW and Nikon `.nrw` render through a lazy `rawpy` import (hidden-import friendly, zero dependency when absent), same hidden-import contract as the other preview libraries.
- **Vector + bitmap preview batch** — `.psd` / `.tif` / `.tiff` / `.tga` / `.pcx` route through Pillow into the PNG cache; `.ai` / `.eps` files whose head sniffs `%PDF-` go straight to pdf.js; `.dxf` renders client-side through a vendored `dxf-viewer.min.mjs` (three 0.186 bundled inside) with proper WebGL lifecycle cleanup.
- **Multi-sheet xlsx/ods/xlsm sheet picker on the big card** — workbooks with more than one sheet get a dropdown (big card only) to switch the rendered sheet; every sheet keeps the full border/font/fill formatting, not just the first one.
- **Cell border + style rendering for xlsx/ods** — real border lines (solid / dashed / dotted / medium / thick / double, per-edge) drawn from the file's own `fo:border-*` and xlsx border elements, colour taken from the font colour so dark themes stay readable; basic bold/italic/underline plus font size/colour and cell fill colours survive into the table; conditional-format fills are ignored by design.
- **Code-highlighting extensions** — `.properties` and `.http` join the Prism set; the XML-dialect family `.xslt` / `.xsl` / `.xsd` / `.rss` / `.atom` / `.config` / `.b2mml` / `.wsdl` / `.resx` rides the same markup grammar as `.xml`; `.md` keeps its old-style header font sizes with highlighting colours merged in.
- **Archive tree line-spacing fix** — `├─` / `└─` rows render at zero line gap with the connector glyph nudged 2px so the tree stays connected without overlapping the neighbouring line.

### Fixed
- **NINA-style FITS header padding** — pixel data now starts at the 2880-byte block boundary following `END` instead of right after the last header card, fixing the ~25% circular shear on the 3856-wide NGC 7000 mosaics; `BAYERPAT` is parsed from both quoted and padded header values.
- **16-bit signed decode** — `BZERO` is added in a wider dtype instead of int16 math, so saturated 12-bit sensor values (65520) no longer wrap negative and punch black holes in every bright star.
- **xlsx/ods border fidelity** — missing edge lines between adjacent cells, the ODS empty-first-column gap (column A now collapses to minimal width like Excel), and the ODS right-side border fall-apart on wider rows are all resolved; the two-big-card scrollbars and the 30% left offset on ODT are gone, and ODT/PPTX big-card layouts zoom proportionally from the small-card geometry.
- **HTML small-card preview** — renders at 50% scale, horizontally centred like the browser view, and the invisible dblclick overlay keeps working on both card sizes (text-selection I-beam toggle on the big card).

### Notes
- The FITS denoise topic was closed for this release: every denoise variant tested (median, float_median, grain_smooth 20-64, denoise, wide5) gave only worse results by eye — grain lives in the same midtone band as faint nebula texture after the asinh stretch. The working baseline is `asinh 50 / black_point 0.55 / grain_smooth 64 / smooth 0.55`, everything else off; the unsuccessful algorithm variants get cleaned out to a backup fork in the next release, which will carry only the parts that survived.
- FITS tuning is internal release-testing for this version; the parameters and workflow are documented in FITS_CONFIG.md (README points there).

## [2.7.0] - 2026-11-26

### Added
- **PowerPoint + OpenDocument previews (`office_text`)** — `.pptx` decks render their slides as absolutely-positioned miniature boxes through a lazy `python-pptx` import: true pt font sizes, bold/italic runs and solid shape fills survive into inline styling, text-first (no images), with proportional container-query sizing so the same geometry reads correctly at card size AND in the big-card zoom where the whole deck shows. The ODF family `.odt` / `.ods` / `.odp` needs no third-party wheel at all: their `content.xml` is unzipped and parsed with stdlib only, and per-run font size / bold / italic / underline / colour ride into span styles — ODT documents reflow as normal text, ODS spreadsheets come out as real tables carrying the file's own `fo:border-*` edges in the same solid/dashed/dotted/medium/thick/double weight buckets as the xlsx preview.
- **Spreadsheet fidelity + multi-sheet** — `.xlsx` cells now draw their declared border styles and colours per edge, merge ranges render the UNION of every member cell's borders (writers that keep perimeter data on non-origin members no longer lose outer lines), fonts carry size/bold/italic/underline/strike/colour and solid fills paint literally; a painted fill keeps the document's own original ink over it so dark themes stay readable. `.xlsm` rides the xlsx path unchanged — its `vbaProject.bin` macro payload is inert bytes that are never opened, safer than Excel itself. Multi-sheet workbooks: small cards keep their drag-friendly sheet-1 plain table (a dropdown inside a reorderable card would lock), while the big card gains a sheet-picker select on top and renders every worksheet through the same border/font/fill walk. ODS workbooks get the identical picker contract server-side, with hidden sheets spliced in as display:none siblings so zoom geometry never measures invisible content; single-sheet files stay byte-identical to before.
- **Prism-highlighted source previews** — script and config families `.c` / `.cc` / `.cpp` / `.cxx` / `.h` (rides the cpp grammar as its superset) / `.cs` / `.vb` / `.vbs` / `.bas` / `.java` / `.js` / `.json` / `.ps` / `.ps1` / `.py` / `.sql` / `.xml` / `.yaml` / `.yml` / `.toml` / `.bat` / `.cmd` / `.sh` / `.bash` plus Java `.properties` and raw HTTP exchange files `.http` render with syntax highlighting from ONE vendored `libs/prism-tb.min.js` (Prism 1.30.0, sources kept in `prism-src/`) — zero pip installs, works offline in the exe build. Source whose lines all fit ~80 characters reads like a document and takes the narrow big-card variant; every other format keeps its existing layout rule untouched.
- **XML-dialect code previews** (v2.7RC9) — `.xslt` / `.xsl` / `.xsd` / `.rss` / `.atom` / `.config` / `.b2mml` / `.wsdl` / `.resx` route through the same `code` preview path and ride Prism's markup grammar exactly like plain `.xml`; binary `.config` files from some tools degrade to uncoloured markup honestly instead of failing.

### Fixed
- **Archive tree connector rows** — `line-height: 1` made box-drawing glyphs paint slightly into their neighbours (this font draws them a touch taller than the em-box), so `├─` / `└─` connectors looked floating or overlapped; the archive preview's `pre` now runs at line-height 1.2, exactly +2 px of clearance per row at card size and proportionally identical on big cards because the value is unitless.
- **Big-card code + markdown colour** — the zoom re-fetch rebuilt its markup but called a private highlighter across an IIFE boundary that threw silently, stripping colour from every enlarged source card; the grammar now survives cloning through a dataset stash set by the small-card renderer and the big card re-highlights inline behind a `window.Prism` guard, with the ~307 KB cap leaving huge files as plain uncoloured `<code>` instead of freezing the tab. Markdown renders its FULL document through marked on zoom again (the trimmed snippet broke the v2.6 full-content contract) with its heading size hierarchy restored and colour merged via the theme's ink/accent CSS variables.
- **ODS leading gutter + parser robustness** — sheets whose content starts right of column A no longer carry a dead left band: a sheet-global prepass trims bare filler cells strictly before the first painted column width-free (the same advance LibreOffice uses for trailing tails), and the two latent bugs behind a "cannot access local variable 'paints'" crash were removed — the paint collector hoisted out of the row loop, and the trim sentinel initialised at the column cap instead of zero so it can actually drop.

### Notes
- `.odg` wiring stays parked (no decent text extract exists); the rest of the FORMAT_RESEARCH backlog (svg/bmp lists, Pillow bitmap cache, native media tags, RAR5 volumes) remains future work. `python-pptx` is the only new optional wheel and imports lazily — its absence degrades to one honest card line exactly like py7zr/rarfile do.

## [2.6] - 2026-11-24

### Added
- **Three new config.json switches** (`rotation`, `file_preview`, `pass_supervisor`) — every one of them falls back to exactly today's behaviour when the key is missing or empty, so an untouched config file stays byte-for-byte compatible with before.
  - `"rotation": 0` flattens every card's tilt angle to zero while the existing hover/post animations keep running as normal; `"file_preview": 0` turns off in-card content rendering entirely and returns cards to their pre-v2.4 download-link-only look (image attachments still preview, exactly as they did before this switch existed); `"pass_supervisor"` adds a third access tier above `pass_full_access` — when it holds its own non-empty password, only that holder can delete a tilt or remove an "fa:"-prefixed post, while full-access holders keep posting and mouse-drag reordering but lose every delete right of their own, and read-only visitors still browse card content and rate as before. Leaving all three keys empty/absent is behaviourally identical to today's two-tier rules; when any two happen to hold the same password value, precedence resolves supervisor over full-access over read-only.
- **Big-card zoom on double-click** — any tilt now opens a full-window, rotation-free copy of itself on double click: it renders that format's COMPLETE content instead of the capped in-card snippet (the whole archive tree for zip/tar/7z/rar/cab/msi/iso rather than just its first 20 rows, every page of a PDF rather than only page 1 with each page stretched to fill the card, RTF documents widened by an explicit pixel value computed from their own RTFRenderer loop so they genuinely fit the layout instead of relying on CSS scaling alone, video tracks filling the zoomed card's full height). The copy sits in a deliberately narrow column only when every single line of its content is at most 80 characters wide — text-like formats whose natural reading width matches that budget — aligned to the board's top/bottom navigation bar (⏮ ◀◀ ◀ … ▶ ▶▶ ⏭) so it reads as an extension of the page itself; anything wider than that, every image/video/GIF/BMP and any wide HTML document automatically switches to a full-width card instead. Double-clicking again, or a new ✕ control added to its top-right corner whose hover hint says "close" rather than delete, zooms it back down and dismisses it, while the rating row keeps working on the zoomed copy exactly like on the original. The wrapper carries its own shadow and border so an enlarged card never visually merges with the cards still sitting beneath it.
- **Text-selection toggle (big card only)** — a small I-beam switch pinned to the zoomed card's top-left corner flips the whole card into selectable mode: message text, download-link filenames and every preview slot's content become drag-selectable and copyable while rating/delete/close buttons stay locked out of selection; clicking it again returns to normal non-selectable display. While that mode is on, double-click can no longer accidentally close the card mid-selection-drag. The switch's own colour follows whichever theme polarity the page actually uses (detected at open time from the document's computed `color-scheme`, not guessed per stylesheet), with its dark-theme appearance kept byte-for-byte unchanged and only light themes getting a distinct tinted look so they don't invert against their panel.
- **HTML previews close cleanly** — an HTML file zoomed into a big card now closes reliably on double-click anywhere outside its rendered text (or via the new ✕): the page is served as a fresh, script-free sandboxed iframe copy fetched per open, and a tiny injected glue watches for two rapid left mouse-downs to signal "close" back through postMessage instead of trusting the browser's native dblclick event — that was precisely why closing flapped intermittently ONLY on HTML while every other file format closed fine via the normal parent-side handler.

### Fixed
- Archive tree rows now separate icon from filename with exactly one space (`📁 shaders` / `├─ 📄 CAS.hlsl  (3.6 KB)`), not the doubled gap they showed before this fix.
- A malformed config.json no longer silently disables every other setting: loading it now distinguishes "file unreadable" from "present but not valid JSON", and for the latter reports the exact line/column of the syntax error straight into tiltboard.log instead of falling back to all built-in defaults with only a generic warning.

## [2.5] - 2026-11-24

### Added
- **Archive previews on cards** — `.zip` / `.tar` / `.tgz` / `.gz` listed by the stdlib zipfile and tarfile modules (header only, nothing is ever extracted); `.7z` through a lazy py7zr import and `.rar` through a lazy rarfile import - both list metadata without touching extraction, so no unrar.dll or 7-Zip on PATH is needed. Subfolders render as `├─` / `└─` tree lines under a bare root line; any listing is capped at **20 rows**, with an ellipsis row counting exactly what was cut off and the 📄 download link always sitting below the card.
- **Cabinets, disk images and installers** — `.cab` and `.iso` entry trees come from a pinned `_libs/libarchive-3.8.11-msvc-x64` DLL loaded through ctypes glue (`LA_LIBRARY_FILEPATH` set before first use); `.msi` lists its component/file tree straight out of the stdlib `_msi` module - zero new wheels on a stock Windows build, and no payload ever leaves the container during preview.
- **Zero-dependency chain** — py7zr and rarfile are imported lazily at listing time; if either wheel is missing from the interpreter (e.g. an exe rebuilt without `collect_all()` glue), the listing falls through to the vendored libarchive DLL instead of failing. The short fact-only card line appears only when no parser answers at all; the one-shot WARNING with pip and spec-glue detail goes to the server console, never onto a card.
- **Honest failures** — unreadable or protected containers render one plain error line ("unreadable or protected rar - download below"), never fake rows; split volumes (`.001` / `.zNN`) remain an explicit non-goal and show their usual download cards with no archive hint.

## [2.4.0] - 2026-11-22

### Added
- **In-card file previews** — attachments render on the card instead of a bare download icon: PDF (page 1, pdf.js), Word .docx (mammoth), Markdown (marked), Excel .xlsx (first sheet as a table, SheetJS), plain-text files (.txt/.log/.ini/… in a small truncated font), HTML (sandboxed inline preview), RTF (rtfjs canvas) and WMF vector images (rasterized server-side to PNG).
- **Icon cards for .ico / .exe** — the first embedded PE icon is extracted via PowerShell `ExtractAssociatedIcon` and shown centered on the card at native size.
- New `libs/` folder holding the browser rendering libraries (pdf.js, mammoth, marked, SheetJS, rtfjs), committed with the project.

### Fixed
- Filenames with national characters or spaces no longer break preview fetches or chunked uploads (proper URL encoding plus ISO-8859-1-safe request headers).
- Very long filenames no longer lose their ending or extension - only the sanitized stem (name without extension) is capped at 170 chars instead of cutting the whole name at 60.
- Interrupted file downloads now log a quiet one-liner (`client … dropped stream`) instead of dumping a full traceback.
- Stray references to `/screenshots/*` removed — the board no longer 404s on them.

## [2.3.0] - 2026-11-14

### Fixed
- **Synced boards now converge to the same card order** — with two servers mirroring each other, reordering on one side (drag-swap) was not reliably followed by the other: lines existed on both `chat.txt` files, but in a different sequence. The sync apply step is now peer-authoritative about order — an already-known line whose position changed on the remote side moves it into place locally instead of being skipped as "already present" — so both boards settle on identical ordering after every swap, including swaps performed while one server was offline and replayed when it came back.
- **Duplicate line IDs no longer vanish during sync** — defensive keep of lines that carry an ID the other side already owns (a sync race can briefly produce two tokens for the same tilt); both copies are kept verbatim so a user can delete whichever they want, instead of one copy being silently dropped.

### Added
- **Fresh `tiltboard.exe` with the new icon set** — rebuilt as a true multi-size `.ico` (16/32/48/64/128/256) from the provided PNG collection and compiled into the binary; Explorer and the taskbar now show the Tiltboard mark instead of the default placeholder.

## [2.2.0] - 2026-11-13

### Added
- **Reorder cards by dragging them onto each other** — with full access, press and hold a card's empty background (never its text or picture) and move more than 5 px: the original slot turns into a dimmed placeholder while a transparent clone sticks to your cursor, and no text gets selected on the way. Release inside another card's inner zone and both tilts swap places in `chat.txt`, then the page reloads with the new order; dropping back onto itself, releasing outside any card, or an otherwise invalid target changes nothing ("Swap failed - your board was not changed."). A symmetric index guard makes even moving the first (top-left) card anywhere safe. Read-only sessions can still only browse and react — they never see the drag at all.
- **Unified drag preview on every tilt** — while a drag is in flight each real card reacts exactly the same way: it shrinks slightly and sways side to side, the dimmed source slot included; the clone under the cursor stays perfectly static, and releasing stops all motion at once so the theme's normal hover zoom returns immediately.
- **Fresh single-file `tiltboard.exe`** — rebuilt from this code with PyInstaller via tiltboard.spec (Windows x64); first run still creates a default config.json, an empty chat.txt and data/ next to itself.

## [2.1.6] - 2026-11-13

### Added
- **Guest read-only mode** — with `pass_full_access` set and `pass_read_only` empty, a visitor without a cookie no longer hits the login dialog but goes straight in as a read-only guest: board, downloads and ratings stay open; only the composer, search bar and per-tilt delete ✕ disappear (exactly like an explicit read-only session). The settings-bar **Login** button is the upgrade path — entering `pass_full_access` there switches the same tab to full access without clearing anything. A distinct non-empty `pass_read_only` keeps today's behaviour untouched: anonymous visitors still get the password overlay, and that key logs them in as before.

### Fixed
- **FOUC regression — no more single unstyled frame on reload** — a build after v2.1.4 flashed plain text + bare pictures for one frame again, reproducible precisely with cleared browser cache / fresh profiles (a warm-cache sheet applied within the same RTT and masked the hole). Two latent weaknesses combined: the rule that actually hides `body` sat inside `<style id="settingsStyles">`, which the parser only reaches after all card markup — so on any full-document load unstyled cards could paint before it even existed; and the old probe matched a `document.styleSheets` entry by href alone, which appears the instant the `<link>` is parsed while `/style.css` (served `no-store`) is still downloading. The guard now keeps `body { visibility: hidden }` in an inline rule in `<head>` from the very first byte and raises `html.tb-loaded` only once a stylesheet's rules are truly readable — plus load/error listeners and a bounded safety timeout, so a missing or blocked theme can never leave the page invisible. No theme file was touched; all nine styles still set CSS variables only.

## [2.1.5] - 2026-11-13

### Fixed
- **Unauthenticated `/posts` polls no longer flood `tiltboard.log` with WARNING** — a tab loaded while its cookie was still valid keeps running its old poller after the password/config changed, so every background fetch gets rejected; browsers clamp hidden-tab timers to ~once/minute, which surfaces as an endless rhythm of `"GET /posts?page=1&rows=10&cols=3 HTTP/1.1" 401` WARNING lines that drown real problems. The auth gate now tags exactly that rejection — only the `/posts` poll (a `/search`, file download or sync-route 401 still warns) — and `log_message` demotes just this case to DEBUG, so it appears solely with `"debug": 1`; every other ≥400 response logs at WARNING as before. The flag is per-request and consumed on read, which also keeps keep-alive connections safe.
- **A stale tab stops polling the moment its cookie is invalidated** — a 401 from `poll()` now flips the client into auth mode (the same `window.TB_AUTH_MODE` guard that already silences fresh locked-page visitors), so an outdated tab sends at most one more rejected request and then goes quiet until it reloads or logs in again. No UI change, no overlay — only the wasted requests end.

## [2.1.4] - 2026-11-13

### Fixed
- **No more flash of the plain, unstyled board during page reload** — every mutation (posting, deleting, switching style or rows/columns) triggers a full-page reload; since all tilts and images are baked into the HTML server-side while the theme stylesheet (`/style.css`) loads asynchronously, the browser briefly painted one frame of raw text and bare pictures before the theme applied. The shared inline CSS now keeps `body` at `visibility: hidden` until an inline head script raises an `html.tb-loaded` flag once `/style.css` is in effect — via the stylesheet's load/error events plus a quick `document.styleSheets` check for already-cached sheets that skip firing the load event. No theme file was touched (all nine styles only set CSS variables, so the guard works with every theme) and the page can never stay hidden: an errored stylesheet raises the flag too.

## [2.1.3] - 2026-11-13

### Fixed
- **Constant black font color for the emoji component in every style** — a few library symbols render as monochrome text-presentation glyphs (➤ ➔ ○ ● ☢ ✉ 🖥 ⚙ …) and previously inherited their `color` from whichever theme was active, so they could end up invisible (e.g. white symbols on a light panel). The picker now forces fixed black (`#000`) in the shared CSS block — on the panel itself **and** explicitly on every cell (`#emojiPicker button`), which also beats any theme-level generic `button` color rule. No stylesheet was touched; full-color emoji ignore CSS text color and are unaffected.

## [2.1.2] - 2026-11-13

### Changed
- **`header.html` stays visible on the login screen** — with `pass_full_access` set, an unauthenticated visitor's locked page previously hid the entire `.wrap`, suppressing the optional top frame together with the composer and pagers. The pre-login reveal now keeps `.wrap` open (a locked page bakes empty posts/pagers and hides the board too, so nothing sensitive can leak) while still hiding composer, search and pager — header.html renders exactly as it does on a normal board.

## [2.1.1] - 2026-11-12

### Fixed
- **Login dialog now wears the visitor's theme** — a previous build left `--line`/`--field` undefined for the overlay, so it fell back to generic white-on-black in every style. Each of the nine stylesheets (classic, floating, glass, midnight, mono, neon, paper, sunset, terminal) now carries its own v2.1.1 login block mirroring that theme's `.tilt` card: matching scrim tint behind the dialog, per-theme fill/border/shadow/glow on the card and password field, and a themed **Login** button.
- **Hidden username field in the password form** — Chromium's a11y guidance ("Password forms should have (optionally hidden) username fields") is satisfied by a visually-absent `#loginUser` input, silencing the `[DOM]` console warning without changing any visible UI.

## [2.1.0] - 2026-11-12

### Added
- **Optional password login** — two new config keys: `pass_full_access` (post, delete, rate) and `pass_read_only` (read, download, rate only). With neither set the board stays completely open as before; a read-only key alone is ignored with a startup warning, and identical passwords grant everyone full access.
  - A correct password issues a **signed HMAC-SHA256 `tb_auth` cookie** (HttpOnly, SameSite=Lax) carrying only role + signature — no sessions, no server-side state, no timeouts: the same password simply re-signs at any time.
  - With auth on, every data route (`/posts`, `/post`, `/delete`, `/rate`) answers **401 JSON** to unauthenticated clients and serves a themed login screen instead of the board — an overlay built from the same `.dialog` anatomy as the delete confirm, so all nine themes style it automatically. `header.html` renders on that screen too, so visitors can tell they are at the right board.
  - **Read-only role** — the composer box, search icon and per-tilt delete ✕ disappear; rating stays allowed. The server double-checks either way: a RO cookie posting gets a distinct **403 `{"error":"read_only"}`** that the client turns into locked UI instead of an error toast.
  - A **Login** button now sits at the right edge of the settings bar (gear icon): it re-opens the password prompt even while already logged in, which is how a visitor switches between read-only and full access without clearing anything. The box also no longer closes on every keystroke — only Enter or closing it does.
  - Failed logins are captured as INFO lines in `tiltboard.log` (client IP, generic message), with a cheap per-IP cooldown of ~5 tries/minute answering **429** after that; a successful login clears the history for that address.

### Notes
- The sync handshake is untouched and stays token-gated. Peer writes forwarded by an active side now additionally carry an `X-Tiltboard-Pass` header holding its own `pass_full_access`; when one board authenticates, the passive side must hold the identical password or every forward is hard-rejected — a one-sided mismatch fails loudly in both logs instead of silently drifting.

## [2.0.1] - 2026-11-12

### Fixed
- **Style flash on refresh** — after a post or delete the page briefly showed the config-default theme before switching to the visitor's cookie style; an inline script now applies the cookie theme synchronously in `<head>` before first paint, so no wrong-style frame is ever rendered (the later JS swap remains as-is and is idempotent).

## [2.0.0] - 2026-11-12

### Added
- **Server-to-server sync** — one board can now mirror another Tiltboard, strictly one way: set `server_1_sync` (e.g. `http://10.1.1.2:8000`) only on the **active** side and an identical `sync_token` on both machines; a passive board is just a plain board without any sync keys (`server_2_sync` stays parsed but unused this release).
  - A background worker ticks roughly every 2 s (woken immediately by local events) and makes one handshake request per tick against the passive side's new token-gated `/sync/state` endpoint — 401 when `sync_token` is set there and does not match, dot-prefixed staging files excluded from its listings.
  - **Line reconciliation** — every chat.txt line now carries a stable short ID at its very end so both sides can match lines without trusting text equality. First sync-enabled startup stamps existing lines once (idempotent backfill, never re-stamped; plain boards never see IDs). New remote lines are appended locally verbatim under the chat lock, missing local ones removed. A **conflict** — same ID holding different text — resolves to **remote-wins**: the local copy is dropped and the passive version takes its place at the tail of chat.txt (no merging).
  - **File reconciliation** — files that exist on the passive side but not locally are fetched into the data folder, up to 3 in parallel, reusing the `slow_upload` staging skeleton inverted: dot-prefixed `.part` file plus offset note next to it, Range/206 resume, atomic rename only when every byte matches the remote size, ~30 s retry backoff while unreachable (daemon thread dies cleanly on shutdown; log-only progress). A locally hand-deleted data file whose chat.txt line still exists is simply fetched back — self-healing.
  - **Action forwarding** — local posts, deletes and ratings are replayed onto the passive board as plain HTTP POSTs carrying the `X-Tiltboard-Sync` token header; failures stay queued and retry at growing intervals (~30 s cap) until confirmed or dropped with an error log. Without sync keys nothing runs: no worker, no polling, no overhead.
  - **Topology** — one-way active→passive by design; pointing both boards' `server_1_sync` at each other would create two active mirrors fighting over ownership and is documented in the README as the anti-pattern to avoid. Tiltboard has no login anywhere, so the token protects the handshake only — keep passive sides reachable from trusted networks alone.

### Notes
- Single-board installs are untouched: with no `server_1_sync`, none of the sync machinery starts and chat.txt lines stay exactly as before (no ID tail).

## [1.27.0] - 2026-11-12

### Added
- **Visitor logging** — every page load now leaves one INFO line in `tiltboard.log` with the client address and whatever that browser has stored in its `tiltboard` cookie (name, style, columns, rows), e.g. `page opened by 192.168.0.7:51322 - name=Mark style=neon cols=4 rows=10`. First visits and browsers with cleared cookies get `(first visit or cleared cookies - defaults apply from config.json)`. The line is at INFO level, so it shows up even with `"debug": 0`.
- **Favicon + executable icon** — a multi-size `app.ico` (16/24/32/48/64/128/256 px) built from `app_ico_256x256.png` is served at `/favicon.ico` (cached for one day) and embedded in `tiltboard.exe`, so the page shows a tab icon, the `.exe` gets a taskbar/file icon, and the recurring `GET /favicon.ico → 404` WARNING lines are gone. A copy of `app.ico` placed next to the program (or exe) overrides the built-in one — same convention as custom styles.

### Fixed
- The default browser request for `/favicon.ico` no longer lands on a plain 404 and floods `tiltboard.log` with WARNING lines every time somebody opens the board.

## [1.26.0] - 2026-11-12

### Added
- Debug log rotation: with `"debug": 1` in config.json the live log now grows to **10 MB** before rotating and keeps **10 backups named `tiltboard.debug.log.0` … `.9`** (`.0` is always the newest rotation, each rollover shifts older ones up and drops whatever falls past the tenth). With `"debug": 0` nothing changes from before — standard mode still rotates at 1 MB with three backups (`tiltboard.log.1-3`) and never touches the debug backups.

### Changed
- Switching back to `"debug": 0` while an over-1 MB live log is sitting around now saves it **once** as `tiltboard.log.bak` (collision-safe: a pre-existing `.bak` becomes `.bak.1`, then `.bak.2`, …) before starting a fresh empty log — the extended session is kept readable instead of being chopped into 1 MB slices.

### Fixed
- Rollover backups used to be renamed `tiltboard.log.N` (the standard-mode scheme); they are now consistently named `tiltboard.debug.log.N`. A missing `tiltboard.log` on a fresh install no longer skips file-handler creation in either mode, and the startup crash (`NameError: name 'log' is not defined`) from logging before the logger existed has been removed.

## [1.25.0] - 2026-11-12

### Changed
- After a successful post (plain text or file attachment) and after deleting a tilt, the page now navigates to `/` (page 1) instead of reloading in place (`location.reload()`). Previously a stale `?page=N` left in the address bar was re-fetched by that reload — so posting from an old tab always "jumped" back to that same old page. Since new tilts are always placed on top, landing on page 1 also guarantees your own post is visible right away. The settings-box save still reloads in place, and typing a `?page=N` URL directly keeps working as before.

### Fixed
- Deleting or posting while the address bar held an old `/?page=2` (or any other page) no longer "jumps" back to that stale page — every action now shows the fresh board starting at page 1. Related: the earlier `SyntaxWarning` for the invalid escape sequence in the `format_text()` docstring (`app.py`) was removed as well, so Python starts up without warnings.

## [1.24.4] - 2026-11-12

### Changed
- Two pairs exchanged positions in the emoji picker library (`app.py`): ➤︎ (U+27A4 + FE0E) ↔ 🛑 (U+1F6D1), so that ➤︎ sits next to its arrow/circle siblings, and 👏 (U+1F44F Clapping Hands) ↔ 💝 (U+1F49D Heart with Ribbon), so the hand symbols form a single block. Picker order only — no functional change.

## [1.24.3] - 2026-11-11

### Changed
- Three entries swapped in the emoji picker library (`app.py`): U+1F4A0 replaced by U+1F44F (👏 Clapping Hands), U+1F9BF (mechanical leg, previously rendered with a FE0F variation selector) replaced by U+1F984 (🦄 Unicorn — bare codepoint, it is emoji-default by Unicode, so no variation selector needed), and U+1F43F (chipmunk) replaced by U+1F408 (cat 🐈). Nothing else touched; the picker keeps its existing groupings.

## [1.24.2] - 2026-11-11

### Changed
- Four arrow/circle symbols in the emoji picker — ➤ (U+27A4), ➔ (U+2794), ○ (U+25CB) and ● (U+25CF) — now carry U+FE0E (text presentation) instead of U+FE0F, so browsers draw them as plain monochrome glyphs matching the rest of the text symbols rather than as color emoji. Purely a picker-library change in `app.py`; nothing else touched.

## [1.24.1] - 2026-11-11

### Changed
- Cosmetic tuning of the **floating** theme: its page background gradient is now a touch lighter and less blue — a silver-grey tone (`#d9e0ec → #c2cee0 → #a7b8cf` became `#e9edf2 → #d6dde5 → #bfc7cf`) while keeping the same top-to-bottom depth, so cards still read as floating on it. One line in `styles/floating.css`; every other theme is untouched.

## [1.24.0] - 2026-11-11

### Added
- Extended debug logging, switched on with a new `debug` key in `config.json`. Absent or `0`, the log stays as quiet as before (INFO and up). Set to `1` and `tiltboard.log` records every notable action with its parsed parameters: posts report which chat.txt line they became (`line N of M`), deletes and ratings name the exact chat.txt line they act on, upload aborts/chunks log stored name + offset + byte size, and identity lookups explain matches *and* misses (matched line X of Y / no match over N lines). Routine HTTP traffic is logged at DEBUG as well, so expect a busier log in this mode.
- `ensure_default_config()` now seeds fresh installs with `"debug": 0` — existing config files are never touched. The app's own version constant catches up to the changelog (1.23.0 rating release had shipped without bumping it).

## [1.23.0] - 2026-11-11

### Added
- Tilt rating: every card carries a small always-visible row of four icons (👍 👎 ❤ 😀) just left of the delete cross — counts are shared content, so they never hide on hover-out like the ✕ does. Clicking one sends `POST /rate` with the tilt's identity; the server appends or bumps a `::a:b:c:d` counter tail at the end of that line in `chat.txt`, between the display text and any attachment path (`Name: text::1:0:0:0 file://…`). A first rating creates `::1:0:0:0` — zero for the three unclicked icons — later clicks simply increase their own number. Counts survive restarts like everything else in chat.txt.
- Counts render as tiny badges next to their icon, shown only when above zero — an unrated board stays clean. The badge updates in place on the server's response: no page reload, so scroll position is kept and you can keep rating other tilts (delete deliberately still does a full reload).
- One vote per visitor, by the simple method: after a successful rating the browser stores the tilt's fingerprint (`data-text + "|" + data-attach`) in localStorage and dims all four buttons on that card for this visitor. Clearing the cache re-allows voting — exactly as intended.
- Rated lines stay identity-stable everywhere: `find_post_line()` strips the rating tail before comparing text, so delete works unchanged on rated posts; search already runs over stripped display text restored from chat.txt at startup; server-rendered HTML and live-polled cards emit identical rating markup (same classes, same structure).

## [1.22.0] - 2026-11-10

### Added
- Slow-network upload resilience, switched on with a new `slow_upload` key in `config.json`. Absent or `0`, uploads behave exactly as before. Set to `1`, every paperclip upload slices at ~256 kB instead of 8 MB and treats each chunk independently: when one fails (network drop, server hiccup), the client waits about 30 seconds and re-sends that same chunk at its own byte offset — the server seeks to that exact position before writing, so repeating a chunk can never duplicate bytes — retrying every ~30 s until it lands or the tab is closed. There is no give-up count; the progress bar simply updates far more often on small slices.
- Direct drops/pastes (≤ 256 MB) and all non-upload requests are untouched by this mode. The final commit step deliberately keeps its normal four-attempt limit: a dropped *commit* response could not be safely retried without risking a double-posted tilt, so it still aborts and restores the post.

## [1.21.0] - 2026-11-10

### Added
- Clickable links inside tilt text: a URL written as its own word (`http://`, `https://`, `ftp://`) now renders underlined in the current theme's accent color and opens in a **new browser tab** on click. One shared CSS rule serves all themes; no per-style files were touched.
- The link is simply everything from the protocol marker up to just before the next space (or end of line) — no punctuation trimming, so `see https://example.com.` links through `.com.` including that trailing period. Inside ~~spans~~ a URL stops at the span's closing pair.

## [1.20.0] - 2026-11-10

### Fixed
- A cookie *Name* no longer prefixed plain-text posts: since v1.18.0 the prefix lives in the file-posting path (`lineFor`), and the plain-text early return bypassed it — so `chat.txt` received bare messages while attachment posts kept their `Name:` badge. The early return now applies the same rule directly (a default-name post stays unprefixed; everything else becomes `Name: text`).
- The search bar could overlap the magnifier icon in multi-column layouts, because it sized itself to the composer's right edge no matter how far that sat from the browser border. It now trims its width against the icon's actual position (always anchored top-right), keeping an 8px gap on every screen size and theme; resizing while open re-measures live.

## [1.19.1] - 2026-11-10

### Fixed
- Stacked escape combinations (`\b\itext`, `\u\i\btext`, …) rendered only their first escape: the renderer consumed one prefix and stopped, leaving the rest as literal backslashes. All stacked prefixes now parse in written order.
- A `\n` inside a code span (backticks) was not honored; line breaks now work there exactly like everywhere else outside formatting tokens.

## [1.19.0] - 2026-11-10

### Added
- Strikethrough as the fifth formatting escape: type `~~text~~` (paired tildes, Markdown-style) and everything between them renders struck through (`<s>…</s>`). Everything inside stays literal — only `\n` still breaks a line, exactly like code spans — so a stray `~`, an unclosed `~~`, or a lone `~single` all render as-is. Formatting tokens now stop at any tilde too, which keeps combinations such as `\bword~~span~~ tail` from swallowing the span into a bolded word.
- Paste normalizer extended to strike tags: pasted `<s>…</s>`, `<strike>…</strike>` or `<del>…</del>` pairs are converted at paste time to one `~~…~~` span (duplicate/unclosed strike tags stay ignored, as with the other tag kinds). Server and client renderers remain lockstep — chat.txt stores only tildes.

## [1.18.2] - 2026-11-10

### Added
- The pager info now self-proves the active board grid: “Page X of Y · R×C”. First paint announces the configured grid from config.json, and the inline script re-renders it moments later with each visitor’s own effective grid (cookie override or default). If the numbers shown don’t match what you set in the settings box, the page is being served from a stale cache — Ctrl+Shift+R makes that obvious.

### Fixed
- Board grid (rows/columns) appeared to be ignored when changed via config.json or the browser settings box: the whole server side verified correct (defaults baked into the page, CSS, JS), but heuristically cached copies of the page kept running their old inline defaults while server-side things like style updated. The page is now served with `Cache-Control: no-store`, so browsers can never run a stale grid again.

## [1.18.0] - 2026-11-10

### Added
- Multiple attachments in one post: drop several files at once, paste multiple pictures, or pick many in the paperclip dialog. Each file appears as its own chip (paperclip glyph + name on hover) in a row inside the composer field; chips wrap to a next line and grow the field’s height when space runs out. A small ✕ on each chip (fades in on hover) removes just that one file before posting.
- Posting with multiple files: the text-box content goes with the first file only, every additional file becomes its own tilt below it — matching how they are stored in chat.txt (one line per file). If any dropped/pasted file exceeds 256 MB the whole batch aborts *before* anything is posted and you’re steered to the paperclip (which always uses the chunked upload path); nothing is left half-posted.

## [1.17.1] - 2026-11-09

### Fixed
- Deleting a tilt failed with `Delete failed: tilt not found`: the card's identity attribute was emitted as `data-text="… "` with a stray trailing space inside the quotes, so the browser-side delete lookup searched for *text + one extra space* — a string that never exists in `chat.txt`, and every confirm-dialog deletion came back empty. The attribute is now written exactly as stored (`data-text="{text}"`, no padding), so the exact-match lookup finds every line again; verified on all 35 cards.

## [1.17.0] - 2026-11-09

### Added
- Mobile layout (viewport up to ~700 px, desktop untouched): the two fixed top-right buttons (settings gear, search magnifier) shrink from 42 px to 30 px and move in toward the edges; the settings box stacks its four rows vertically so Name, Style, Rows and Columns are all reachable on a narrow screen instead of overflowing one row; the pager bar becomes compact (icons ~⅔ size, gaps halved) so all six navigation icons plus "Page X of Y" fit one line at 375 px.
- New phone visitors now default to **1 column** instead of the config value — full-width cards stacked vertically, because several columns per line would be too small to read on a narrow screen. The choice is prefilled into the first-visit settings box before it is saved; existing cookie holders and desktop defaults are never overwritten.

### Fixed
- The 5-page-jump arrows (two half-width triangles side by side) could fall apart onto two lines in a narrow pager box; `.arrow` now sets `white-space: nowrap`, so the pair always renders as one unit on any screen size. Nothing changes visually where there was room before.

## [1.16.1] - 2026-11-08

### Fixed
- Header logo images came back as `404 (Not Found)`: the server only had a route for attachment downloads (`/files/<name>` from the data folder), so `<img src="/logo/<name>">` in header.html never resolved. The server now serves any file of a `logo` folder placed next to app.py at `/logo/<name>`, inline with the proper content type, guarded by the same path-traversal rule as attachment downloads.

### Docs
- README's header section now documents where banner images must live (`logo` folder beside app.py, referenced as `/logo/<name>`), and the example template's placeholder image points at that route instead of a dead one. `logo/` is gitignored — per-installation logos stay local and never reach the repository.

## [1.16.0] - 2026-11-07

### Added
- Upload routing by source: files dragged onto the box or pasted up to **256 MB** keep using the original single-request multipart POST (that method proved reliable even for multi-GB drops — 4 GB verified); larger drops get a hint to attach via the paperclip instead. The paperclip path always uses the chunked protocol: name reservation → ~8 MB slices streamed one after another → commit, with automatic retries on individual steps.
- Live upload progress while the paperclip path is sending: a semi-transparent blue fill grows across the input text box itself (typed text stays readable underneath), and a small label pill inside the box's top-right corner shows `filename - x.x MB of y.y MB`, updating after every slice. The overlay is pinned to the text box's real height, so it never spills past its border even when the Post button stretches the row.
- Emoji grid extended with five more top-used faces/gestures: 😂 🙏 💯 👌 💪.

## [1.15.0] - 2026-11-07

### Added
- Optional page-top header frame: a plain HTML fragment placed next to `app.py` — `header.html` for all themes, or a per-theme override `header.<style>.html` that wins when present. The file is read fresh on every request, so edits show up with just a browser refresh (no server restart); no header file leaves the board unchanged. A ready-to-adapt template with usage comments ships as `header.example.html`.
- Each stylesheet in `styles/` now defines three additive CSS variables — `--tb-ink`, `--tb-accent`, `--tb-muted` (text, accent, faded color of that theme) — so one shared header fragment adapts to all seven themes without per-style files.

### Fixed
- First-time settings box: Name, Columns and Rows were empty because the prefill only ran on the gear-icon open path; the first-visit show now prefills them from config.json defaults (the style dropdown already filled itself once /styles landed).
- Editing Columns or Rows no longer saves + reloads on the first change (number spinners/wheel fired `change`); the box stays open until Enter is pressed or the gear icon closes it, as before.

### Changed
- Search bar restyle: instead of a full-width top strip it now sits at the very top like before, but sized and styled exactly like the composer text box (same padding, font, border and light field color in every theme - each stylesheet's `textarea#message` rule now also styles `input#searchInput`). Its left edge aligns with the composer input text box and its right edge with the right side of the Post button - it spans exactly the composer row. The width is measured from the form itself, so it follows the board columns automatically and re-measures on window resize.
- The page now starts 8px below the viewport edge instead of 32px (all seven themes), leaving exactly the same gap above the top navigation bar as there is under an active search bar. Opening the search bar pushes the whole page down further (top navigation bar, composer and card grid together) by the input's height plus that same 8px gap, so nothing ever sits under it; closing returns to the compact 8px spacing.

## [1.14.0] - 2026-11-07

### Added
- Search bar: a magnifier icon sits left of the settings gear at the top-right corner. Clicking it reveals a search input; clicking again clears the query and hides the bar. With three characters or more typed, the whole chat.txt is filtered live (case-insensitive substring) and every match renders as an ordinary tilt - badges, image previews and the delete cross included - while both pagers stay hidden.
- Search token prefixes: `n:name` / `u:name` matches only that poster's tilts, `f:name` searches attached file names, `c:text` searches message bodies with the name prefix stripped. A bare word searches the whole line; space-separated tokens are AND-ed (`u:John f:my_doc.txt`). Below three characters or without any searchable character the normal board view returns instantly.
- The search UI is styled through the existing theme variables, so all seven themes adapt automatically and no stylesheet needed changes.

## [1.13.0] - 2026-11-07

### Changed
- Uploads keep their original filename instead of the random UUID prefix: a first upload stores as `report.pdf`; when that name is already taken, the new file lands as `report_1.pdf`, then `_2`, … (number inserted before the extension). Exclusive file creation makes simultaneous uploads race-safe. Already stored attachments and every existing chat.txt line are untouched — old tilts still resolve to their original names.

## [1.12.0] - 2026-11-06

### Added
- Real application logging: the app now writes to `tiltboard.log` next to itself (rotating at 1 MB, keeping 3 old copies) in addition to the console. Startup banner, restored-tilts count, every tilt posted/deleted (with a one-line text digest and attachment name), config fallbacks and data-folder problems are recorded with timestamps; HTTP failures (4xx/5xx) are logged as warnings while routine traffic stays quiet.

### Fixed
- A port that is already in use no longer kills the process with a bare traceback before any banner appears - it is now logged (`cannot bind ...`) and the app exits cleanly, which also explains why earlier `> file.log` redirects sometimes left empty log files behind.

### Added
- Standalone Windows x64 executable: the app can now be shipped and run as a single `app.exe` (built with PyInstaller, `--onefile`) without any Python installation on the target machine. This release ships it in the project folder next to config.json.
- Path resolution is frozen-aware (`sys.frozen`): an exe anchors on its own location instead of the temp unpack directory, so it finds config.json, chat.txt and styles/ exactly like `python app.py` does; plain script mode behaves as before.

### Changed
- README Run section now documents both ways to run the server (Python script / standalone exe) and notes that host and port come from config.json only - there is no CLI argument for them.

### Changed
- Redesigned the pending-file indicator: it is now a frameless paperclip (an SVG that inherits its colour, so each theme gives it its own vivid accent - electric cyan in neon, phosphor green in terminal, warm orange in sunset, ...) that pops into view with a bounce when you attach a file and zooms up with a coloured glow while hovered. No more plain white box.

### Added
- Hovering the paperclip reveals a small ✕ right next to it; clicking it removes the pending file before posting (the filename tooltip on hover is unchanged). Text-box size behaviour is untouched - still zero reflow, exactly as in 1.10.1.

## [1.10.1] - 2026-11-06

### Fixed
- Attaching or dropping a file shrank the composer text box to its minimal one-line size: the pending-attachment chip was a full-width flex item (`flex-basis: 100%`) in the non-wrapping composer row, so it squeezed the textarea. The chip is now an absolutely-positioned 📎 icon inside the text box (top-right corner), completely outside the flex flow — the box keeps its exact size and dynamic growth behavior whether or not a file is pending.

### Changed
- The pending-attachment indicator shows only the paperclip icon; the filename appears on hover (native tooltip). Multi-line boxes show it in the top-right, single-line boxes have it at the right side of that one line. Posting still clears the icon and sends exactly one attachment — second attach replaces the first, as before.

## [1.10.0] - 2026-11-06

### Added
- Four new visual themes in `styles/` — the board now ships **seven** complete looks, each a self-contained stylesheet that the settings dropdown and `/styles` endpoint pick up automatically (no code change needed to add more):
  - `midnight.css` — elegant deep-navy dark theme with a soft indigo glow. Tuned over two iterations until clearly distinct from neon: near-black navy radial background (`#0e1733 → #080d1e → #04060f`), 2px indigo borders on inputs/pills/buttons, and cards with a doubled 4px border over a near-black `#0a0f22` fill plus deep shadows.
  - `mono.css` — strict black-and-white Swiss/brutalist look: no color at all.
  - `sunset.css` — warm peachy light theme with a friendly serif voice (Georgia).
  - `terminal.css` — retro CRT phosphor-green on near-black, monospace type, hard edges.
- The settings box's *Style* dropdown now offers all seven themes; switching stays client-side only (browser cookie + stylesheet swap), so no server restart is ever required to change the look. Visitors without a cookie still get `config.json`'s default (`neon`).

## [1.9.1] - 2026-11-06

### Fixed
- Settings dropdown always showed `classic`: the style cookie was stored and applied to the page correctly, but opening the settings box prefilled only the name/rows/columns — the `<select>` kept showing its first option until something set `.value`, which nothing did. The visitor's theme (cookie or server default) is now preselected both when the box opens and once the dropdown options arrive from `/styles`.

## [1.9.0] - 2026-11-06

### Changed
- Pager arrows are now Unicode media glyphs — ⏮ (first), ◀ (previous), ▶ (next), ⏭ (last): one self-contained symbol per control, so every theme renders identical shapes with no CSS-drawn bars or pipes. The jump-five controls are pairs of full-height, half-width triangles (two ◀ / two ▶); each triangle is an inner span squashed to 50% width inside a `.45em` clipping window pulled by `−.1em`, so the pair tiles exactly one triangle wide in any font — the pitch was tuned across several user-checked iterations and stays as-is.
- The six arrows group into two tight triplets — ⏮ ◀◀ ◀ left of the page info, ▶ ▶▶ ⏭ right of it — with a small inner gap inside each triplet and “Page X of Y” centred between them. Server-rendered markup and the no-reload poller build the same structure; the poller's info span now carries the `pager-info` class too, so its styling survives navigation.
- The bottom navigation bar sits 22px below the board: tilt cards rotate up to ~3° around their centre, so a wide bottom row spills visually past the grid box and used to overlap it.

### Added
- Extended pager: the navigation rows above and below the board now carry the full standard set of controls around the "Page X of Y" info — left side ⏮ (first page), ◀◀ (jump five pages back), ◀ (previous); right side ▶ (next), ▶▶ (jump five pages forward), ⏭ (last page). The jump buttons stay active only while a whole five-page step fits toward that boundary; first/last activate in place. Server-rendered fallback and the no-reload JS poller implement identical rules.

## [1.8.0] - 2026-11-06

### Added
- Hover zoom: a tilt card now scales up slightly (1.04x) with a short ease when the mouse hovers it - the exact same event that reveals the delete cross in its corner, so both appear and disappear together. The card keeps its individual tilt rotation while zoomed and is raised above neighbouring cards for the duration of the hover; keyboard focus on the cross triggers the same effect.

## [1.7.1] - 2026-11-06

### Fixed
- Chained escape combinations: a formatted token (`\b`/`\u`/`\i`) now ends where any recognized escape starts, so `\uwork\n\bsee` underlines *work* only, breaks the line, then bolds *see*. Before this fix the word scan stopped at whitespace only, and a following escape was swallowed into the previous token — e.g. john's post rendered `<u>work\n\bLet'…</u>` with the `\n`/`\b` visible as literal text. Both renderers (server-side `format_text()` and the live poller) apply the same rule; a backslash that does not start a recognized escape still stays literal inside its token.

## [1.7.0] - 2026-11-06

### Added
- **Per-user board grid** - the settings box now offers *Rows* and *Columns* next to *Name* and *Style*. Each visitor decides how many cards fill their page (rows × columns, bounds 1–1000 / 1–100); values persist in the browser cookie and beat `config.json`, new visitors start from the config defaults.
- Cards lay out row-major in a CSS grid: newest top-left, filling right along each row, oldest of the page bottom-right. The board's frame grows with the column count; one column stays pixel-identical to before.
- Paging is now client-side at the visitor's own page size: arrows step through pages without any full reload, disabled on first/last page, "Page X of Y" info included. `?page=N` still seeds the starting page.

### Changed
- `config.json`: `max_tilts` renamed to `rows`, new key `columns` (value 1). A legacy `max_tilts` is still read as `rows` so older configs keep working; out-of-range values fall back to defaults with a startup warning.
- `/posts` now answers `{"total": N, "posts": [...]}` — the poller needs the total item count to compute its own page size. Optional per-request grid params (`?rows=&cols=`) let each visitor fetch exactly their chunk; bare calls keep the config-sized default.

### Fixed
- Stale docstring in `persist_text()` claimed chat.txt was trimmed to one page; it grows without bound (true since 1.5.2).

## [1.6.0] - 2026-11-06

### Added
- **Name badge** - a leading `name:` prefix on any tilt (the one the app itself adds when *Name* is not the default) now renders as a small styled box in front of the text; the colon is no longer displayed. The pattern is identical in both renderers: up to 24 characters without whitespace, `:`, `/`, backslash or backtick, followed by ": " or end of line - so URLs such as `http://...` and escape sequences keep rendering exactly as before.
- Each theme styles the badge with its own look (classic: soft blue pill; neon: cyan-glow chip; paper: warm ink stamp).

## [1.5.10] - 2026-11-06

### Changed
- The composer is one line of text again by default (box + emoji/attach icons on a single row). The textarea now auto-sizes: every new line - Shift+Enter or pasted multi-line content - grows the box height to show it, and after posting the page reload puts it back at one line.
- Pasting no longer rewrites real line breaks into visible `\n` escape text inside the box; the text stays exactly as copied while it is being edited. The `/post` safety net still folds every CR/LF into the two-character `\n` escape before chat.txt sees it, so the one-line-per-tilt contract is unchanged.

## [1.5.9] - 2026-11-06

### Changed
- Inline code spans (text between backticks) now honor `\n` as a real line break while keeping everything else literal — multi-line JSON/config snippets posted inside one tilt finally render with proper new lines instead of a run-on string. `\b`, `\i`, `\u` remain unprocessed inside the span, and both the server renderer (`format_text()`) and the live poller apply the same rule.

## [1.5.8] - 2026-11-06

### Added
- Stacked escape prefixes: chaining any mix of `\b`, `\u`, `\i` in front of one word applies them all to that same word, in written order - `\b\itext` renders **bold + italic** (closing tags unwind in reverse). Duplicate letters are ignored (`\b\btext` = single bold); an escape run with no word after it stays literal as before. Server renderer and live poller stay in lockstep.
- Multi-line paste support: pasted CRLF/CR/LF line breaks become the two-character `\n` escape at cursor position, so tilts render with real new lines while chat.txt keeps exactly one line per tilt. A `/post` safety net maps any stray CR/LF to literal `\n`, so a tilt can never break the file format.
- Pasted `<b>…</b>` / `<i>…</i>` / `<u>…</u>` tag pairs are normalized at paste time into stacked per-word prefixes (`<b>Hello world</b>` → `\bHello \bworld`; nested tags stack in written order and close word-by-word automatically). The box shows exactly what will be posted; hand-typed tags stay literal.

### Changed
- The message input is a two-line textarea (`rows="2"`, no resize grip): **Enter posts, Shift+Enter inserts a new line** (the `\n` escape), and the placeholder no longer carries key hints - that guidance lives in `README.md`. Everything else about posting - cookie name prefixing, attachments, emoji picker cursor handling - works unchanged.

### Fixed
- Paste normalization regex matched literal backslash-r sequences instead of real carriage returns (and produced a one-char replacement), so pasted newlines reached the server as raw CR/LF bytes. It now folds CRLF/CR/LF one-to-one into the two-character `\n` escape at cursor position.
- The `/post` safety net folded only CRLF and CR, letting a bare LF through - chat.txt's one-line-per-tilt contract could break on Mac/Linux-style pastes. Pattern extended to `r"\r\n|\r|\n"` in both the multipart and urlencoded branches.
- All three themes still selected the composer as `input#message` after it became a textarea, so the box fell back to default browser sizing (wrong width/height). Selectors now target `textarea#message`; with `resize: none` + `rows="2"` the box is exactly two lines tall and keeps its previous full-width flex layout.
- Paste normalization prefixed **every** word with a stray backslash whenever no `<b>/<i>/<u>` tag was open (plain pastes, or text outside/after tags), mangling e.g. `Hello world this is underline` into `\Hello \word …`. Words now only receive prefixes while a tag stack is active; plain pasted text arrives in the box untouched.
- The stacked-escape rewrite of the live poller appended every `<b>/<i>/<u>` element as an **empty sibling** next to the word instead of nesting around it - `\bok` became `<b></b>ok<b></b>`: escapes were consumed (no backslashes left) but nothing ever landed inside a tag, so bold/italic/underline never appeared visually. Tags are now built as one nested chain with the word text inside (`<b><i>word</i></b>`), byte-for-byte lockstep with `format_text()`.

## [1.5.7] - 2026-11-05

### Added
- Inline text formatting inside tilts, typed directly in the message box (full reference now lives in `README.md`):
  - `\bword`, `\uword`, `\iword` — bold / underline / italicize the next non-space token (`\bbold rest` renders **bold** rest).
  - `` `snippet` `` — inline code span (backtick-delimited, the convention from Discord/Slack/GitHub); everything between the backticks is literal, no escapes are processed inside.
- Both render paths implement the identical scanner: server-side HTML escaping in `format_text()` and a DOM-building walk in the live poller (`textContent` only) — user input can never inject markup. An escape with nothing to format (e.g. a trailing `\b`) stays literal, as does an unmatched backtick.

### Changed
- The message box no longer carries formatting hints in its tooltip or placeholder; all help moved to the manual (`README.md`, new *Formatting* section).

## [1.5.6] - 2026-11-05

### Added
- Multi-line tilts: type the two characters `\n` (backslash + n) anywhere in the text box and it renders as a real line break inside the posted tilt. The sequence is stored literally in chat.txt, so each tilt still occupies exactly one file line.
- Hint for the feature lives on the input itself: hover tooltip plus the placeholder now mention `\n = new line`.

## [1.5.5] - 2026-11-05

### Added
- Emoji selector: a smiley button sits between the text input and the attachment icon. Clicking it opens a built-in grid of ~90 curated emojis (offline, no CDN library or webfont); picking one inserts it at the current cursor position in the input box (selections are replaced), with the caret landing right after the emoji.
- Picker UX: closes on Escape, on clicking outside, or by toggling the button again. Multi-codepoint emoji (e.g. family faces) are inserted as complete units and render correctly inside posted tilts.
- Optional animation: the picker pops in, cells scale on hover, and any tilt containing an emoji gets a one-shot wiggle on appear - both server-rendered pages and posts injected by the live poller get it.

## [1.5.4] - 2026-11-05

### Added
- Hovering over any tilt reveals a small cross in its upper-right corner; clicking it opens a dialog window with Delete/Cancel buttons warning that the source file/picture will be physically deleted from the server if it still exists. On confirmation the matching line is removed from `chat.txt` and the attachment file inside the data folder is deleted, then the page reloads without the tilt.
- New `POST /delete` endpoint: takes `{"text", "attach"}` JSON; returns 200 with `{"ok":true,"removed_file":bool}`, or 400/404/500 for a bad request, no matching line, or I/O error. Matching is by exact text plus stored filename (re-read from chat.txt on every call), so only the one intended tilt disappears even with duplicate texts. File removal reuses the same path-containment guard as `/files/`, and an already-missing file simply reports `removed_file: false`.

## [1.5.3] - 2026-11-05

### Added
- Hovering over a posted picture reveals a download icon in its right-bottom corner (it fades out again when the mouse leaves). Clicking it automatically saves the image under its original filename, using the same `/files/` attachment endpoint that data-file links already use. The icon is themed per stylesheet and works for both server-rendered pages and posts injected by the live poller.

## [1.5.2] - 2026-11-05

### Added
- Pagination over the whole chat.txt history: `max_tilts` (35) now sizes one page of newest tilts; when the file holds more, left/right arrows appear above and below the board to walk between pages (page 1 = newest chunk, "from bottom backwards"). The left arrow is inactive on the first page, the right arrow on the last one. A small "Page N of M" indicator sits between them.
- Page selection via URL: `/?page=N`. Both the rendered HTML and the `/posts` JSON feed used by the 3-second poller honor it, so a visitor browsing an older page is not yanked back to the newest one by live updates.

### Changed
- The in-memory board now keeps EVERY line of chat.txt (oldest first) instead of only the latest `max_tilts`; page slicing happens at render time. History older than one page survives a server restart and remains reachable through the arrows.

## [1.5.1] - 2026-11-05

### Fixed
- Picture-only posts (attachment without any text) from named users were saved anonymously: the name-prefix rule only fired when the input held text. They now carry the bare prefix, e.g. `leo:` next to the image, like every other post.

## [1.5.0] - 2026-11-05

### Added
- Drag & drop file attachment: dragging a picture or data file onto the message box shows a themed "release to attach" highlight (dashed border in classic, neon glow, hand-cut outline in paper) and dropping it attaches the file exactly like pasting does - the chip appears and Post sends text + attachment. The input placeholder now says so too.

## [1.4.1] - 2026-11-05

### Fixed
- Pasted/picked attachments were never actually sent: the JavaScript built a `FormData` from the form but the pending file has no named form control, so it was silently dropped and only the text arrived (`"file is unable to upload"`). The file is now appended explicitly with its original name before posting.
- Posting text + attachment could produce a doubled name prefix (e.g. `leo: leo: haha`): a second submit event on the same attempt re-prefixed the already-prefixed input and fired a duplicate request. The input, chip, file picker and pending-file state are now cleared immediately after building the multipart body.

## [1.4.0] - 2026-11-05

### Added
- `data/` subfolder inside the app directory (created at startup if missing) where attachments are stored under a collision-proof name: `<uuid12>_<original filename>`.
- Server settings moved into `config.json`: `host` (`"0.0.0.0"`) and `port` (`8000`, integer) - the app now starts from config only, no hardcoded address.
- `data_folder` key in `config.json`: empty or missing means `./data`; full paths are honored too (other local drives, UNC network shares like `\\server\share`). Unreachable target fails loudly at startup instead of falling back silently.
- Pasting pictures and files into the message box attaches them to the post: images render as an inline preview inside the tilt, other files become a download link with file icon. The paperclip button next to Post picks any file without pasting (addition beyond the request - trivially removable).
- Attachments persist in `chat.txt` on the same line as their text: a trailing `file:///<absolute path>` token that is hidden from view when rendering; lines without attachments stay plain text and render exactly as before.

### Changed
- Posts are parsed for the attachment tail on startup, so image/file tilts survive server restarts; missing files degrade to plain text rather than breaking the board. Uploads are written with a `uuid` prefix + sanitized original name so downloads keep recognizable filenames.
- Each stylesheet gained themed visuals for previews and download links (soft shadows in classic, neon glow, hand-cut frames in paper) plus the CSS variables the shared attachment UI uses; the neutral layout itself stays in one place inside `app.py`.

### Notes
- `/files/<name>` serves attachments to every visitor on the network with a path-traversal guard (`realpath` containment check) and a quoted `Content-Disposition`, so non-ASCII filenames survive. Multipart parsing uses the stdlib `email` module (no third-party deps). Config values still require a restart.

## [1.3.1] - 2026-11-05

### Changed
- Server binds to `0.0.0.0` instead of `127.0.0.1`, so other devices on the local network can open the board at `http://<your-ip>:8000`. The startup banner prints that LAN address (best-effort detection via a route-only UDP connect — no packets sent).

## [1.3.0] - 2026-11-05

### Added
- Per-visitor settings, stored in a browser cookie (`tiltboard`) — the server never reads cookies:
  - ⚙ icon fixed in the top-right corner; clicking it toggles a settings box at the top of the page.
  - The box shows **Name** (label + text input on the left) and **Style** (label + dropdown of all available themes, from `styles/`, on the right).
  - First visit with no cookie: the box opens automatically prefilled with defaults (`User` / the style from `config.json`). Closing it via the icon saves the values to the cookie and reloads the page.
- Name prefixing: if the saved name is not the default `User`, every new post is prefixed as `<Name>: <text>` (e.g. `Mark: Hello!`) — done client-side before submit; stored text keeps the prefix.

### Changed
- `/style.css` now accepts an optional `?name=<theme>` override, so a visitor's chosen theme applies after reload without touching `config.json`; unknown names get a 404 and no name falls back to the configured default (served as before).
- New `/styles` endpoint returns the list of available theme names (JSON array) feeding the settings dropdown.
- The page embeds the config-default style (`DEFAULT_STYLE`) for prefilling the dropdown; the stylesheet `<link>` gains an id so JS can swap it to `?name=<saved>`. Settings UI styles live in a small inline block (theme-neutral, using CSS variables from each stylesheet); all content styling remains external.

### Notes
- Default name is `User`; selecting defaults erases the cookie. The 3-second poller and max_tilts behavior are unchanged.

## [1.2.0] - 2026-11-05

### Added
- `style` parameter in `config.json` (default: `"classic"`) selects the visual theme at startup.
- External stylesheets in `styles/`, one per theme, each defining its own full look including a distinct card palette:
  - `classic.css` — the original v1.x pastel look on a light gradient background.
  - `neon.css` — dark cyberpunk theme: monospace font, deep purple-black background, cards with glowing neon borders and text glow.
  - `paper.css` — warm notebook-paper aesthetic: cream ruled background, handwritten-style fonts, hand-cut card corners with hard offset shadows.
- `/style.css` endpoint serving the active stylesheet (content type `text/css`).

### Changed
- All styling extracted from the inline `<style>` block in `app.py` into external CSS files; the page now links `/style.css`. Invalid or missing style names fall back to `classic` with a warning.
- Card coloring moved from Python/inline styles (hex palette) to per-theme CSS: posts carry only a color index (`data-c="0..9"`), which each stylesheet maps to its own colors — so switching themes changes every card's appearance. `/posts` JSON now returns the color index instead of a hex value.
- Startup banner reports the active style name (e.g. `style: classic`).

### Notes
- Style is chosen once at server start; change `config.json` and restart to switch themes.

## [1.1.0] - 2026-11-05

### Added
- `chat.txt` — every posted text is appended as one line (newest last); after each write the file is trimmed to the last `max_tilts` lines. Created on first post.
- `config.json` — configuration in JSON (no new dependencies): currently holds `max_tilts: 30`. If missing or invalid, the app falls back to a built-in default of 30 instead of crashing.
- Texts are restored from `chat.txt` at startup, so previously posted texts survive a server restart. Tilt angle and color are re-rolled randomly for each line (only text persists).

### Changed
- In-memory store replaced: unbounded list → bounded `collections.deque(maxlen=max_tilts)`. The oldest tilt is evicted automatically once more than `max_tilts` posts exist, so the board never shows more than `max_tilts` tilts (newest at top, as before).

## [1.0.0] - 2026-11-05

### Added
- Initial release: text box on top with a **Post** button right next to it; posted text appears below the composer as a tilted shape with a random tilt angle and pastel color, newest at the top of the page.
- Posts are held in memory only — closing the server clears everything.
- Client-side polling (every 3 s) so other users see new posts without reloading the page.
