# Tiltboard

A tiny single-file web app (Python stdlib only, no dependencies). Type text in the box at the top and click **Post** — it appears as a tilted shape below the composer. Newest posts sit just under the text box; older ones stack toward the bottom of the page. Each card gets a random tilt angle and pastel color.

## Why Tiltboard exists

<p align="center"><img src="screenshots/app_sample01.jpg" width="48%" alt="Tiltboard in the neon theme"></p>
<p align="center"><img src="screenshots/app_sample02.jpg" width="48%" alt="Tiltboard in the classic theme"></p>

A file share, a chat and a bulletin board on one page - with none of the usual ceremony:

- **Login only when you want one, never a database** - open boards stay exactly that: open the page and post. Set `pass_full_access` (optionally `pass_read_only`) in config.json to put a themed login screen in front of everything, with an optional read-only mode for visitors who just browse and react; either way your *Name* badge, style and rows/columns live in browser cookies.
- **Runs as a plain .exe** - zero install: `tiltboard.exe` needs nothing but Windows x64, double-click and it serves itself, reading config.json, chat.txt and styles/ right next to it. The full-preview extras are two optional plugin zips (`plugins.zip` + optional `plugins_ffmpeg.zip`) — drop them next to the exe, the first start unpacks them into `_plugins/` and deletes the zips; without them the core board with its stdlib previews works exactly the same.
- **The whole history is one text file** - every post is one line in `chat.txt`, human-readable, diff-able and portable; restart the server and everything comes back.
- **Share big files without thinking about it** - drag & drop or paste small ones straight onto the box; for anything over 256 MB attach with the paperclip and watch progress fill the text box while ~8 MB slices stream in the background.
- **Every format previews itself — no external viewer, no extra software** - the headline feature of v3.0: PDFs, Word/Excel/PowerPoint, ODF documents, RTF, Markdown, HTML, e-mail, archives (zip/7z/rar/cab/iso/msi), source code with syntax highlighting, images, camera RAW, FITS astro frames, video and audio all render *right on the card* — and a double-click opens a big card with the format's *complete* content (full archive tree, every PDF page, selectable text). The core stays Python-stdlib only; the heavier format libraries live in optional `_plugins/` packs, and a missing one just degrades to an honest "download below" line. See [Previews](#previews).
- **Find any old post instantly** - the search bar filters *all* of chat.txt live as you type, including `u:name`, `f:filename` and plain-text queries.
- **React on any post** - every card carries four always-visible rating icons (👍 👎 ❤ 😀) left of the delete cross; one vote per visitor is remembered in localStorage until the cache is cleared, and counts live in chat.txt itself (`::a:b:c:d` tail on the line), so they survive restarts and are visible to everyone.
- **Easy to make yours** - drop a `header.html` into the app folder for your own banner (logos, company name), pick one of nine built-in styles, or bring your own.

Posted texts persist to `chat.txt` (one line per tilt, newest last) and are restored on restart — the file grows without bound; the board simply pages through it in row-major chunks of *Rows* × *Columns* cards. Tilt angle and color are re-rolled randomly each time.

Full-access visitors can also reorder the board by hand: press a card's empty background, drag it onto another card and release — the two tilts swap places in `chat.txt` and stay there across restarts (read-only sessions keep browsing and reacting as before).

## Formatting

A small escape set works inside the message box; everything you type is stored literally (one line per tilt) and interpreted only when rendering, so it also survives restarts:

| You type                 | You get                                                                                             |
| ------------------------ | --------------------------------------------------------------------------------------------------- |
| `\n`                     | a new line inside the same tilt                                                                     |
| `\bword`                 | **bold** — formats the next non-space token (`\bbold rest of text`)                                 |
| `\uword`                 | <u>underlined</u> word (same rule: the very next token)                                             |
| `\iword`                 | *italic* word (same rule)                                                                           |
| stacked, e.g. `\b\itext` | all prefixes stack on that one word (**bold+italic**), in written order; `\b\btext` = single bold   |
| `` `snippet` ``          | **code** in backticks — literal text; only `\n` still breaks a line (format escapes ignored inside) |
| `~~text~~`               | <s>struck-through</s> span between paired tildes (see **Strikethrough**)                            |
| a plain URL              | clickable link — opens in a new tab (`http://`, `https://`, `ftp://`; see **Links**)                |

Notes:
- **Name badge** - when *Name* in the settings box is not the default `User`, every post starts with `Name:`. On the board that prefix renders inside a small colored badge and the colon itself disappears; chat.txt still stores the plain `name: text` line, so nothing changes for readers of the file.
- A formatting escape applies to exactly one token — the run of characters up to the next space **or the start of another recognized escape**. `\bHello, world!` bolds only `Hello,`, and `\uwork\n\bsee` underlines `work` only, breaks the line, then bolds `see` (a chained escape is never swallowed into the previous word). Type each word separately if you want more.
  - A backslash that does not start a recognized escape stays literal inside its token: `\uLet'\\s` still underlines the whole `Let'\\s`; only a real `\\n`, `\\b`, `\\i` or `\\u` *inside* the word ends it and starts working. Plain text outside of a formatting escape is never affected — Windows paths such as `C:\new\file` keep every backslash.
- Pasted multi-line text arrives exactly as copied - all lines stay visible in the box (it grows to fit them), and on posting every line break becomes a `\n` escape, so chat.txt stays one line per tilt.
- Pasted `<b>…</b>` / `<i>…</i>` / `<u>…</u>` tag pairs are converted at paste time to stacked per-word prefixes (`<b>Hello world</b>` → `\bHello \bworld`, nested tags stack in written order), and pasted `<s>…</s>` / `<strike>…</strike>` / `<del>…</del>` pairs become a single `~~…~~` span. Tags you type by hand stay literal, as always.
- The box starts at exactly **one line of text** (with its icons) and grows dynamically whenever a new line appears - typed or pasted. After posting the page reloads and the box is back to its one-line size.
- **Enter posts the message, Shift+Enter inserts a new line** - handy for multi-line tilts without leaving the box.
- An escape with nothing after it (e.g. a trailing `\b`), an unmatched backtick, and an unclosed `~~` (no closing pair) are all shown literally, not treated as markup — unless the escape is directly followed by a paired `~~span~~`, in which case it applies to the whole span (`\b~~text~~` → bold *and* struck through).
- **Strikethrough** - `~~text~~` strikes everything between the paired tildes; per-word escapes (`\b`, `\u`, `\i`) still work *inside* the span (each formats its own word), and stacked prefixes written before the opening `~~` wrap the whole span (`\b~~text~~` → bold *and* struck through). An unmatched `~~` keeps both tildes as-is.
- **Links** - a URL written as its own word is auto-linked and opens in a new tab. The link runs from the protocol marker to just before the next space, backslash or end-of-line (whichever comes first) — no trimming, so `see https://example.com.` still includes that trailing period, while an escape glued right after it (`\bhttp://…`) bolds it as plain text — keep a space before the URL.

## Previews

Tiltboard provides lightweight previews for many file formats:

- **Text & Code**: `.txt`, `.csv`, `.py`, `.js`, `.c`, `.cpp`, `.cs`, `.vb`, `.bas`, `.vbs`, `.java`, `.json`, `.ps`, `.sql`, `.xml`, `.yaml`, `.properties`, `.http`, `.config`, `.b2mml`, `.wsdl`, `.resx`, `.md`.
- **Archives**: `.zip`, `.7z`, `.rar`, `.cab`, `.gz`, `.tgz`, `.tar`.
- **Documents**: `.pdf`, `.rtf`, `.docx`, `.odt`, `.ods`, `.odp`, `.odg`.
- **Images**: `.bmp`, `.jpeg`, `.jpg`, `.png`, `.gif`, `.tif`, `.tiff`, `.pcx`, `.raw`, `.tga`, `.nrw`.
- **Astronomy**: `.fit` / `.fits` (Base support; use the 2.9.0 fork for advanced tuning).

*Note: For some formats, a lightweight renderer is used to keep the app small and fast. If a specific library is missing, a download link will be provided.* The complete per-format table (what each card renders, the big-card rules and the plugin split) lives further down under [What gets rendered on a card](#what-gets-rendered-on-a-card).

## Attachments

Posts can carry **several files**: click the 📎 icon next to the emoji button (multi-select works), drag files onto the box, or paste images. Each pending file appears as its own paperclip chip inside the text box (top-right corner when it is multi-line) without changing the box's size — new chips stack to the left of earlier ones and wrap to a line below when there is no room on that one. Hovering a clip shows the filename and makes it zoom up with a glow in the current theme's color; a small ✕ fades in beside it while hovering — clicking that removes just that file before posting. On Post, the typed text goes out together with the first file; every remaining file becomes its own tilt.

Tilts can be removed again: hovering any card reveals a small **✕** in its upper-right corner. Clicking it opens a confirm dialog (Delete / Cancel) warning that an existing source file is deleted from disk as well — confirming removes the tilt's line from `chat.txt`, physically deletes the attachment if still present, and reloads the page without that tilt.

On posting, images render as an inline preview inside the tilt (a download icon appears at its bottom-right corner on hover). Other files are rendered directly in the card whenever their content is recognised: PDFs show their first page drawn onto a canvas; PowerPoint .pptx decks render their slides as positioned miniature boxes with true font sizes via a lazy python-pptx import; ODT/ODS/ODP documents extract their formatted body (font size/bold/italic/colour survive) through stdlib zip+XML alone - zero wheels for that whole family; DOCX converts to HTML via mammoth, Markdown renders natively and RTF draws onto a canvas (first page only); source code (.c/.cpp/.cs/.java/.js/.json/.ps/.py/.sql/.xml/.yaml/.toml/.bat/.sh plus XML dialects like .xsd/.rss/.wsdl) gets Prism syntax highlighting from one vendored libs file; plain text, log and ini files display their opening lines as monospace preformatted text while CSV files become a real grid table with a sniffed separator (, ; TAB |); HTML files open in a fully sandboxed frame with no capabilities at all (their scripts never run); video plays inline with native controls; .wmf metafiles, .ico icons and .exe programs rasterize on the server via Windows GDI+ so their picture or first icon appears centred in the card (download-only where that tooling is absent). Every preview is **capped** — long documents render only the beginning plus a hint that the full file is one click away — so cards stay light, and **every card keeps its download link**, whether it previews or not. .xlsx spreadsheets render their first sheet as a real table; only the legacy binary .xls keeps a bare download link. Files land in the data folder (`data_folder`), and `chat.txt` stores only the text plus an absolute link into that folder (a forward-slashed `file:///…` path, spaces %20-escaped) — so tilts keep working across restarts as long as the files stay where they were.

Uploads are routed by how they arrive: files **dragged onto the box or pasted** go out as one multipart request (that method proved reliable even for multi-GB drops — 4 GB verified), while anything attached through the 📎 paperclip always uses a chunked protocol — name reservation, ~8 MB slices streamed one after another, then commit, each step retried automatically. A drop larger than **256 MB** gets a hint to attach it via the paperclip instead of being sent directly.

While the paperclip path is uploading, progress renders *inside* the text box: a semi-transparent blue fill grows across it (typed text stays readable underneath) and a small label pill in its top-right corner shows `filename - x.x MB of y.y MB`, refreshing after every slice. The overlay tracks the box's real height, so even multi-line boxes never show progress spilling past their border.

### What gets rendered on a card

Every attachment type has a preview strategy; anything unlisted falls back to the plain 📄 download icon (the file still downloads fine):

| Attached as                       | Card shows                                                                                                          |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| Image (png/jpg/…)                 | full picture, scaled to fit the card                                                                                |
| PDF                               | page 1 rendered by pdf.js                                                                                           |
| Word `.docx`                      | document body via mammoth                                                                                           |
| Excel `.xlsx`/`.xlsm`             | sheets with the file's own borders/fonts/fills; sheet picker on the big card                                        |
| PowerPoint `.pptx`                | slides as positioned miniatures, true font sizes (python-pptx lazy import)                                          |
| ODF `.odt/.ods/.odp`              | formatted body text via stdlib zip+XML only - zero wheels                                                           |
| Markdown `.md`                    | rendered text (marked)                                                                                              |
| Source code                       | Prism-highlighted snippet (.c/.py/.js/… + XML dialects), vendored libs/prism-tb.min.js                              |
| Plain text                        | small-font snippet of the start, truncated at card edge                                                             |
| CSV `.csv`                        | grid table with sniffed separator (, ; TAB \|); 20 rows on the small card, full scrollable grid on the big card     |
| HTML                              | sandboxed inline preview of the document                                                                            |
| RTF                               | canvas rendering via rtfjs                                                                                          |
| WMF                               | server-side rasterized to PNG (PowerShell GDI+), then shown                                                         |
| `.ico` / `.exe` / `.dll` / `.icl` | PE VERSIONINFO facts line + biggest embedded icon (ICONDIR/.rsrc first), centered (2× only when it fits the card)   |
| E-mail `.eml`                     | pretty mail view - header block, html/plain body, attachment list (stdlib `email`, iframe)                          |
| `.zip` / `.tar`                   | file tree as `├─`/`└─` rows (max 20), stdlib zipfile/tarfile                                                        |
| `.7z` / `.rar`                    | entry listing via lazy py7zr/rarfile import, DLL fallback                                                           |
| `.cab` / `.iso`                   | entry tree via pinned `_libs/` libarchive DLL (ctypes)                                                              |
| Installer `.msi`                  | component/file rows from stdlib `_msi`, zero new wheels                                                             |
| FITS `.fit/.fits`                 | Bayer-demosaiced astro render (stdlib + numpy), tuned via `fits_config.json` — see [FITS_CONFIG.md](FITS_CONFIG.md) |
| Camera RAW                        | `.nef` / `.cr2` / `.nrw` / … via lazy rawpy import, same hidden-import contract                                     |
| PSD/TIF/TGA/PCX                   | Pillow-routed into the PNG cache; `.ai`/`.eps` with a `%PDF-` head go to pdf.js; `.dxf` via vendored dxf-viewer     |
| Video `.mp4/.webm/…`              | native `<video>` player; a codec the browser can't decode degrades to a one-line note                               |
| Audio `.mp3/.wav/…`               | native `<audio>` controls, same graceful degradation                                                                |
| `.avi` / `.mkv` / …               | one metadata line (duration, codecs) via lazy pymediainfo; big card transcodes to webm through ffmpeg               |

Preview parsers are tiny local libraries served from the `libs/` folder next to app.py (pdf.js, mammoth, marked, rtfjs, SheetJS and prism-tb.min.js) — no external requests ever leave your network.

### Full content on double click (big card)
Every in-card preview is capped by design, so cards stay light. Double-clicking a tilt opens a **big card** — a full-window, rotation-free copy of that same post showing the format's *complete* content instead of just its opening snippet: the whole archive tree rather than 20 rows, every page of a PDF (each stretched to fill the big card) rather than page 1 only, an RTF document genuinely widened to fit by pixels computed from its own rendering loop, and video tracks filling the zoomed card's full height. The big card sits in a deliberately narrow column **only** when every single line of its content is at most ~80 characters wide (plain text, code, logs, archive trees) — anything wider than that, plus all images/GIFs/BMPs and any HTML document with long lines or heavy layout, automatically switches to full width instead. Double-clicking the big card again — or clicking its new ✕ button in the top-right corner, whose hover hint says "close", not delete — zooms it back down and dismisses it; the rating row still works on the enlarged copy exactly like on the original small card. The wrapper carries its own shadow and border so an opened big card never visually merges with the cards still sitting beneath it.

A small **I-beam toggle** pinned to the big card's top-left corner flips the whole card into text-selection mode: message text, download-link filenames and every preview slot's content become drag-selectable and copyable while rating/delete/close buttons stay locked out of selection. Clicking it again returns the card to normal non-selectable display; while it is on, double-click can no longer accidentally close the card mid-selection-drag (that collision was exactly why this toggle exists separately instead of being folded into the same dblclick gesture). The button's own colour follows whichever theme polarity the page actually uses — detected at open time from the document's computed `color-scheme`, not guessed per stylesheet — so dark themes keep their original look unchanged and light themes get a distinct tinted treatment rather than an inverted icon that disappears against its own panel. HTML previews need one extra trick to close reliably by double-click anywhere outside their rendered text: instead of trusting the browser's native dblclick event (which flapped intermittently *only* on HTML while every other format closed fine through the normal parent-side handler), the page is re-fetched per open as a fresh, script-free sandboxed iframe copy and a tiny injected glue watches for two rapid left mouse-downs to signal "close" back through postMessage.

## First visit (welcome dialog)

A brand-new visitor — no `tiltboard` cookie and no `tiltboard_seen` marker (cleared cache, new browser, or a board that just switched on a password) — no longer lands straight on the board: a centred **"Welcome to Tiltboard!"** dialog opens titled with the board's name, the name field first (cursor already in it), and every value-box prefilled from `config.json` defaults — style, columns, rows, rotation. A **Next** button walks a 4-step tour (1: fill your name → 2: pick a theme → 3: configure grid + rotation → 4: Start/Login): the hint is a coloured bubble with its own hue per step, and a connector line is drawn down to the flashing control group it explains (columns/rows/rotation share one rectangle; the buttons group gets its own). The **Start/Login** button is always visible on the dialog — labelled "Start" on a locked board (it unlocks first, then the tour), "Login" otherwise. The final step closes the dialog with a fly-to-the-gear animation and reloads the board; after the reload the **gear icon flashes 3×** so the user immediately sees where the settings went. A tiny `tiltboard_seen=1` marker cookie (1 year) is written as soon as the dialog is shown — so it never reappears even when every choice is default — and opening the gear panel by hand also counts as welcomed. The gear panel itself stays exactly as it was: it is both the fallback and the permanent settings path. No config — it is always on.

## Search

The magnifier icon (left of the settings gear) toggles a search bar that live-filters **all** of chat.txt, not just the visible page. At least three characters activate it; matching tilts render exactly like normal posts and the pagers hide while filtering — closing the bar brings back your usual page view.

| You type            | It matches                                          |
| ------------------- | --------------------------------------------------- |
| `hello`             | any line containing *hello* (case-insensitive)      |
| `u:john` / `n:john` | only tilts posted by **john**                       |
| `f:my_pic.jpg`      | tilts whose attached file name contains it          |
| `c:text`            | message bodies only — the `name:` prefix is ignored |

Tokens separated by spaces are AND-ed, e.g. `u:john f:report.pdf` finds John's posts with a report.pdf attachment.

## Sync (server to server)

Tiltboard can mirror another Tiltboard so two locations always hold the same board - one machine runs as the **active** side and keeps the other in step, without any database or external sync tool. Both boards keep their plain `chat.txt` + data folder; nothing about a single-board setup changes unless you opt in.

| Key                | Meaning                                                                               | Fallback when missing |
| ------------------ | ------------------------------------------------------------------------------------- | --------------------- |
| `server_1_sync`    | the passive board to mirror, e.g. `http://10.1.1.2:8000`; set only on the active side | sync off              |
| `sync_token`       | shared secret for the sync handshake; must be **identical on both machines**          | no token gate         |
| `server_2_sync`    | reserved slot for a second remote (parsed but not used in this release)               | -                     |
| `pass_full_access` | password granting full access (post, delete, rate); empty/unset = no login anywhere   | auth off              |
| `pass_read_only`   | optional second password: read, download and rate only; posting/deleting is locked    | ignored alone         |

One board runs the active side and keeps the other passive: set `server_1_sync` only where the mirror is wanted. A passive board is simply a plain Tiltboard without `server_N_sync` in its config.json - it never polls anything and only accepts sync calls that carry the right token. Configuring both sides to point at each other would create two active mirrors fighting over who owns what, so do not do this.

The active side keeps a background worker ticking roughly every 2 seconds (woken immediately by local events). Each tick it first forwards any still-unconfirmed local actions - posts, deletes and ratings are replayed on the passive board with plain HTTP POSTs carrying the shared token, retried at growing intervals up to ~30 s before they are dropped - then asks the passive side for a single handshake (`/sync/state`) that returns its whole line map and data file list in one request.

From the difference between both sides it reconciles chat.txt and the data folder:

- new remote lines are appended locally, missing ones removed,
- a **conflict** - the same tilt ID holding different text on both boards - resolves to **remote-wins**: your local copy is dropped and the passive board's version takes its place. No merging is attempted.
- files that exist on the passive side but not locally are downloaded into the data folder (up to 3 at a time) using the same resumable staging as `slow_upload` - a dot-prefixed `.part` file plus an offset note next to it, an atomic rename once every byte matches the remote size, and ~30 s retries when the network drops. A local file somebody deleted by hand is simply fetched back on the next tick.

Every chat.txt line carries a stable short ID at its very end so both sides can match lines without trusting text equality (plain boards never see it). When sync first switches on, existing lines get IDs once and for all - the backfill is idempotent, nothing is re-stamped. While files are mid-download they stay invisible: dot-prefixed staging names never reach listings or downloads, only a log line tracks their progress.

Security note: Tiltboard has no login **by default** - authentication switches on only when `pass_full_access` is set in config.json (an optional `pass_read_only` adds a browse-and-react tier, see [Configuration](#configuration)). With it off everything behaves exactly as before. With it on, `/post`, `/delete` and `/rate` require the signed role cookie (`/login` issues it), unauthenticated clients get 401 JSON plus a themed login screen instead of the board, and a read-only visitor who tries to post or delete gets a distinct 403 that renders as locked controls rather than an error toast. The token keeps guarding the sync handshake only - `/sync/state` answers 401 when it is configured and does not match; keep both tokens identical and keep the passive side reachable only from trusted networks.

## Run

There are two ways to run the server. Both read **host and port from config.json only** - there is no command-line argument for them (change `"port"` in config.json instead).

### 1. Python script (development / any OS)

Python 3.10+ is all you need - the core uses only the standard library (optional preview wheels such as python-pptx import lazily and degrade to one honest card line when absent):

```
python app.py            # serves http://localhost:8000 per config.json
```

### 2. Standalone Windows x64 executable (no Python on target PC)

Every GitHub Release (this one included) publishes a ready-to-run **tiltboard.exe** as a download asset. Full-preview setup is three files in one folder - download, drop, run:

```
1. tiltboard.exe              # the app itself
2. plugins.zip                # optional - all format-preview libraries (archives, Office, RAW, FITS)
3. plugins_ffmpeg.zip         # optional - bundled ffmpeg for video/audio transcode
```

Double-click `tiltboard.exe` - on the first start it unpacks any plugin zip it finds next to itself into `_plugins/` and deletes the zip. That is it; no install, no manual unzipping. Without the zips the core board with its stdlib previews works exactly the same.

to rebuild it yourself you need one-time build tooling on any Windows x64 machine with Python installed:

```
pip install pyinstaller
python -m PyInstaller --onefile app.py    # writes dist\app.exe (rename it to tiltboard.exe)
```

The exe must live **next to** config.json, chat.txt and styles/ (that is where it looks for them); a `data` folder or your configured data_folder then works exactly as with the script. Both run modes share the same files - you can switch between them freely.

Then open `http://localhost:8000` in a browser — the UI is plain HTML/CSS/vanilla JS (no build step; document previews - pdf.js, mammoth, marked, rtfjs and SheetJS xlsx - load their small parser libraries from a local `libs` folder next to app.py only when such file types are on the board), so any modern evergreen browser works; verified fine on LM Studio's built-in app browser, Opera and Microsoft Edge. Stop with Ctrl+C (texts are kept in `chat.txt`). The app was developed and tested on Python 3.15; the minimum requirement stays 3.10.

Both run modes also write an application log to **tiltboard.log** next to the app: startup info, one INFO line per page open showing the visitor's address plus whatever name/style/cols/rows/rot that browser has stored in its cookies, each posted and deleted tilt as INFO lines, and every failed HTTP request (404 etc.) as a WARNING line. Rotation depends on `"debug"`: standard mode rotates at 1 MB keeping three backups (`tiltboard.log.1-3`); with extended logging on it grows to 10 MB before rotating and keeps ten backups named `tiltboard.debug.log.0-9` (`.0` = newest) that are never deleted automatically. Switching back off while an over-1 MB log is still there saves it once as `tiltboard.log.bak` before starting fresh.

## Configuration

`config.json` next to `app.py` (restart required after changes):

| Key                | Meaning                                                                                                                    | Fallback when missing or invalid |
| ------------------ | -------------------------------------------------------------------------------------------------------------------------- | -------------------------------- |
| `host`             | bind address; `0.0.0.0` = reachable across the network                                                                     | `0.0.0.0`                        |
| `port`             | HTTP port                                                                                                                  | `8000`                           |
| `data_folder`      | uploads + `chat.txt`; empty = auto-created `./data`, relative → from app dir, absolute → as-is                             | `<app>/data`                     |
| `style`            | theme name — any file in `styles/`; default when no visitor preference (cookie) exists                                     | `classic`                        |
| `rows`             | card **rows** filling one board page; 1–1000                                                                               | `35`                             |
| `columns`          | cards **side by side** in each row; 1–100                                                                                  | `1`                              |
| `slow_upload`      | slow-network upload switch; paperclip uploads slice ~256 kB, failed chunks retry every ~30 s                               | `0`                              |
| `debug`            | extended logging switch; `1` logs every action with its parameters and chat.txt line indexes                               | `0`                              |
| `server_1_sync`    | passive board to mirror, e.g. `http://10.1.1.2:8000`; set only on the active side (see [Sync](#sync-server-to-server))     | sync off                         |
| `server_2_sync`    | reserved second mirror slot (mirrored in code, not wired yet)                                                              | sync off                         |
| `sync_token`       | shared secret for the sync handshake; must be identical on both machines                                                   | no token gate                    |
| `pass_supervisor`  | top tier, non-empty: alone may delete any tilt or an `fa:` post (full-access keeps posting/move but loses its own deletes) | no third tier                    |
| `pass_full_access` | password granting full access (post, delete, rate); empty/unset = no login anywhere                                        | auth off                         |
| `pass_read_only`   | optional second password: read, download and rate only; posting/deleting is server-locked for its holders                  | ignored alone                    |
| `rotation`         | card tilt switch - `0` = every card stays flat (zero angle); new-user default for the per-browser Rotation checkbox        | `1`                              |
| `file_preview`     | in-card content render switch - `0` = no previews at all (incl. native images), only meta line + download link             | `1` (on by default)              |
| `mediainfo`        | facts-line switch - `0` = no metadata line on media/picture/archive cards (duration, codec, resolution, EXIF, stats)       | `1` (on by default)              |
| `robot`            | data-folder robot - name of the virtual user that watches the data folder and posts new files as its cards                 | "" (off)                         |

Out-of-range or non-numeric grid values fall back to the defaults (a warning is printed at startup). Pre-1.7.0 configs keep working: a legacy `max_tilts` key is read as `rows`.

**Windows paths.** A full path must double every backslash — `"D:\\Data\\Share\\"` — because a single `\D`, `\i`, … would be an invalid JSON escape and the file stops parsing. Forward slashes need no escaping at all (`"D:/Data/Share/"`) and work equally well; either form is fine.

**Slow uploads (`slow_upload`).** With the key absent or `0`, everything behaves exactly as before. Set to `1` on a machine whose uploads routinely drop mid-transfer: every paperclip upload then slices at ~256 kB instead of 8 MB (the progress bar simply updates more often), and any chunk that fails is retried at its own byte offset about every 30 seconds — the server seeks to that exact position, so repeating a chunk can never duplicate bytes — until it lands or the tab is closed; there is no give-up count. Direct drops/pastes (≤ 256 MB) and everything else are untouched.

**Optional password login (`pass_full_access`, `pass_read_only`).** Both empty or missing = the board stays wide open and nothing about it changes. Set at least one: a correct password issues a signed HMAC-SHA256 cookie carrying only role + signature - no sessions, no timeouts on either side, so re-login with any password simply re-signs. Full access (post/delete/rate) comes from `pass_full_access`; `pass_read_only` additionally grants a read-only tier (read, download and rate only). A read-only key alone is ignored with a startup warning - it needs its full-access counterpart to exist. Identical passwords make every visitor full-access. With auth on, unauthenticated clients receive 401 JSON plus a themed login screen instead of the board; failed attempts are logged (client IP) and ~5 rapid failures per address get HTTP 429 until the minute rolls over.

**Supervisor tier (`pass_supervisor`).** When this key holds its own non-empty password value, its holder is the only one who can delete any tilt or remove a post carrying an "fa:" prefix; `pass_full_access` holders keep posting and mouse-drag reordering but lose every delete right of their own while supervisor exists, and read-only visitors still browse card content and rate. Leaving it empty (or absent) leaves today's two-tier rules untouched, and if any two keys happen to share one password value the higher tier wins: supervisor beats full_access, which beats read_only.

**Per-user override.** The gear icon's settings box offers *Rows* and *Columns* next to *Name* and *Style*. Saved values go into the visitor's browser cookie (`tiltboard`) and beat the config file; new visitors start from the config defaults. Changing the grid reloads the page, re-paginates at that user's own page size (rows × columns), and lays cards out row-major — newest top-left, filling right along each row, oldest of the page bottom-right — with the arrow pair kept for stepping through older pages client-side (no full reload).

**Plugins (`_plugins/`).** Since v3.0.0RC3, format renderers can live outside `app.py` as standalone plugins: any `tb_*.py` module dropped into the `_plugins/` folder next to `app.py` is picked up on the first preview that needs it (a restart re-scans). A plugin is a plain module declaring `SUPPORTS = [".ext", …]` plus a `listing(real_path, name, full=False)` function returning the same HTML fragment the core would — the core maps extensions to plugins and delegates; a missing plugin or its library falls back to the honest "preview unavailable — download below" card line and one console warning. Since RC4 eight plugins ship: `tb_7z`, `tb_rar`, `tb_libarchive` (sharing `archive_core.py`), `tb_pptx`, `tb_raw`, `tb_fits` and `tb_media` (metadata line + ffmpeg transcode; ffmpeg is found on PATH first, then in `_plugins/_libs/ffmpeg/`, then via a lazy `static_ffmpeg` wheel). Everything stdlib-only (ODF, spreadsheets, text, code, images, …) stays in the core, so a core install with no `_plugins/` folder behaves exactly as before.

**Plugin distribution (two zips).** For the exe route, two packs are dropped next to the exe and unpacked automatically on the first start (the zip is deleted afterwards): **`plugins.zip`** (~32 MB) — all plugin wheels/deps plus the `libarchive` DLL, with a `THIRD_PARTY_LICENSES.txt` at the root listing every shipped component and its license; and the optional **`plugins_ffmpeg.zip`** (~39 MB) — one GPL `ffmpeg.exe` with its license and source pointers, for people without ffmpeg on PATH who want the media previews. A `plugins.json` manifest is the *source-route* counterpart (links only, fetched via pip — no redistribution), not a replacement for the zips; the full distribution sketch lives in [PLUGIN_IDEAS.md](PLUGIN_IDEAS.md).

**Astronomy FITS tuning (2.9.0 fork, internal).** The `.fit` / `.fits` preview pipeline (Bayer demosaic, black point, asinh stretch, green balance, grain smoothing, …) was fine-tuned in an internal **2.9.0 fork** whose 14 tuning knobs lived in a separate `fits_config.json` (documented in a local `FITS_CONFIG.md`) — that fork is not distributed; 3.0.0 keeps only the tuned base FIT(S) workflow with no config knobs. The fork may return later as a standalone plugin with its own `fits_config.json` for fine tuning.

**Data-folder robot (`robot`).** Since v3.1.0 a background thread can watch the data folder for you: set `"robot": "MyRobotName"` and every file dropped into the data folder that is not yet on the board gets posted as a card from that user (5 s poll, top level only, subfolders ignored; a file must be stable — same size and mtime — for one interval before it is posted). When the file is deleted from the folder, the robot rewrites the card in place, replacing the `file://…` link with a tombstone comment — `<author>: file <name> removed at 30.12.2026 16:13` (culture date-time, rating tail and line ID survive); a supervisor deletes such tombstone cards manually. The robot acts as a superadmin: it tombstones **any** user's dangling `file://` line, not only its own (absolute-path links are only tombstoned when the file is genuinely gone). The one exception: a dangling line the **robot itself** posted is simply deleted instead of tombstoned — no redundant duplicate; if only the robot had posted, the card disappears with no trace. On a synced board its posts and tombstones propagate to the passive board like any other action. Empty or missing value = robot off (default).

**File size & date on cards.** Since v3.2.0 every file-attachment card shows the file's size in brackets next to the filename — `📄 MyFile.txt (12.4 KB)` on the board, and `📄 MyFile.txt (12.4 KB | 30.12.2026 19:12)` on the big double-click card. The big card shows both created and modified timestamps (`18:40 | 19:12`); when they are within 60 s, or when the modification is earlier than the creation (a copied file), only one stamp is shown. The creation date prefers what the file itself carries, when available: EXIF (images), `dcterms:created` in OOXML core.xml (docx/xlsx/pptx), `meta:creation-date` in ODF meta.xml (odt/ods/…), a PDF `/CreationDate` or XMP `CreateDate` stamp, the PE `TimeDateStamp` (exe/dll - link/build epoch; zeroed or pre-2000 stamps are rejected), RAW camera files (dng/cr2/cr3/nef/nrw/arw/orf/pef/rw2/raf/x3f/… - EXIF for the TIFF-based ones, `encoded_date` via pymediainfo for nrw/cr3/raf/x3f), and - with the pymediainfo plugin lib present - the media container's `encoded_date` (mp4/mkv/mov/wma/…); otherwise it falls back to the filesystem stamps. Date-time is formatted with the OS culture (Windows short-date/time patterns, so `30.12.2026 16:13` on cs-CZ and `12/30/2026 4:13 PM` on en-US), and the robot's tombstone line uses the same stamp. The suffix is never part of the file link and never written to chat.txt: it is resolved from the data folder at render time, so a missing or renamed file simply loses its suffix. No config — it is always on.

## Optional header (header.html)

An optional frame at the top of the page — repository name, logo, company info… — is read from a plain HTML fragment next to `app.py`, on every request:

1. `header.<style>.html` (e.g. `header.neon.html`) wins when present — per-theme override,
2. otherwise `header.html` — shared across all themes,
3. neither file → no header, the board renders exactly as before.

Editing the file needs only a **browser refresh** — it is re-read on each page load, no server restart. A ready-to-adapt template with usage comments ships as [header.example.html](header.example.html): copy it to `header.html` and change the `<h1>` text. Images referenced from a header must live in a `logo` folder placed next to app.py and be addressed as `/logo/<name>` — the server serves that folder inline (since v1.16.1), so banner art never has to go through an attachment upload. To make one file follow every theme's look, style with the CSS variables each stylesheet defines — `var(--tb-ink)` (text), `var(--tb-accent)`, `var(--tb-muted)` (faded) — instead of hard-coded colors; a per-style header file is only needed for a completely different layout, not just a different palette. The fragment may contain any HTML (`<img>`, links, its own `<style>` block with class names starting `tb-header`); no `<html>`/`<body>` wrapper.

## About this app

Tiltboard was created fully by an AI agent running in **LM Studio Bionic** — every line of `app.py`, all nine theme stylesheets and both documentation files were written by the agent; a human only requested features, tested them and approved releases.

- **Model:** `Qwen3.8-27B-Coder390-EfficientThink-Q4LynnStyle-MTP.gguf`, served by LM Studio's llama server with all layers on GPU (offload ratio 1). The earlier build (`...-Q4LynnStyle-Q8MTP.gguf`) was replaced because its responses were too slow.
- **Measured speed** (decode throughput from the November 2026 server logs, per-step `tg` samples): the Q8MTP build averaged a **median of ~14.5 t/s** (mean 34.3, unstable — half of all steps below 25 t/s) over ~328k tokens; the current MTP build holds a **stable median of ~57 t/s** (p25–p75: 43–72, peaks to 109) across ~950k tokens — roughly a 4× speedup that made long agent sessions practical.
- **Memory / KV cache:** ~40K context (40960) with flash attention and a unified, fully GPU-resident KV cache. The K cache is quantized to Q4_0 while the V cache stays at full precision — an asymmetric setup that keeps the big context affordable in VRAM without the slowdown of double-quantizing both tensors. MTP speculative decoding is enabled (draft tokens 0–3 per step). Initial settings were a Q8_0 K/V pair at 16K context; they were swapped for this configuration to fix slow response times.
- **Hardware:** NVIDIA GeForce RTX 4090, 24 GB VRAM (driver 621.01).
- **Timeline:** v1.0.0 started on 2026-11-05; the latest release is v3.2.0 of 2026-12-30 — file size + creation/modification stamps on cards (culture-aware, from embedded metadata) and a real CSV grid preview with sniffed separators - on top of v3.1.0 (data-folder robot: auto-post, delete and tombstone file cards, sync-aware) and the v3.0.0 full-format-preview milestone (archives, ODF/Office documents, spreadsheets with real cell borders, syntax-highlighted code, .eml, icons/exe metadata, camera RAW, FITS, video/audio with ffmpeg transcode, big-card full content with text selection) on top of the earlier run (board grid and pagination, extended navigation, search bar, per-theme header frame, routed uploads with live progress, mobile layout, multiple attachments, per-word text formatting, auto-linked URLs, tilt rating, server-to-server sync, optional three-tier password login, card reordering by drag), plus the `_plugins/` architecture, the two plugin distribution zips and the first-visit welcome dialog with a 4-step settings tour — and development continues.
