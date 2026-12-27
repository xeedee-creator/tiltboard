"""Tiltboard core helper: archive entry collection + directory-tree rendering.

v3.0.0RC4: the entry-collection + tree-walk logic that used to live inside
app.py's _archive_listing moved here so archive plugins (tb_7z, tb_rar,
tb_libarchive, ...) can reuse it without duplicating the tree renderer.

Contract:
  render_tree(entries, name, full=False) -> (text, ok)
      The ├─ / └─ directory tree, 19-entry card budget (20 lines with the
      ellipsis tail), 4096-entry safety bound when full=True.

  collect_zip(real, name) -> (entries, error)
      Plain .zip (or a split .001 whose zip part is first).

  collect_tar(real, name) -> (entries, error)
      tarfile r:* auto-detects gzip/bzip2/xz wrappers; a bare .gz that is not a
      tarball is treated as one gzip-wrapped file.

  collect_libarchive(real, name) -> (entries, error)
      cab/iso via the pinned libarchive DLL.

  collect_msi(real, name) -> (entries, error)
      MSI = OLE compound database; stdlib msilib only.

  collect_7z(real, name) -> (entries, error)
      7z via lazy py7zr; libarchive fallback when py7zr is absent.

  collect_rar(real, name) -> (entries, error)
      rar via lazy rarfile; libarchive fallback when rarfile is absent.

  fmt_size, is_archive_name, split_volumes_on_disk are also exported.

Only stdlib is used - zero-dependency model holds for the helpers themselves.
"""
import os
import zipfile
import tarfile
import gzip
import logging

log = logging.getLogger("tiltboard.archive")

FOLDER = "\U0001F4C1 "
PAGE = "\U0001F4C4 "
MAX_LINES_CARD = 19
MAX_LINES_FULL = 4096


def fmt_size(n: int) -> str:
    """Human-readable byte size (KB/MB/GB, one decimal)."""
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.1f} KB"
    return f"{n} B"


def is_archive_name(name: str) -> bool:
    """Archive container OR one of its split volumes (backup.zip.001 / backup.tar.z01)."""
    low = name.lower()
    if low.endswith((".zip", ".tar")):
        return True
    head, dot, last = low.rpartition(".")
    if not dot or not (last.isdigit() or (len(last) > 2 and last[0] == "z" and last[1:].isdigit())):
        return False
    return head.endswith((".zip", ".tar"))


def split_volumes_on_disk(real: str, last_segment: str):
    """Sibling volume parts of this split on disk - empty list when there are none."""
    head, _dot, _last = os.path.basename(real).rpartition(".")
    siblings = sorted(p for p in os.listdir(os.path.dirname(real))
                      if is_archive_name(p)
                      and (p[:-len(last_segment)].lower() + "." == head.lower() + "."
                           or p.startswith(head + ".")))
    return siblings


def _split_card_line(real, name):
    """(text, ok) card line for a split-volume part - names every sibling found on disk."""
    head, dot, last = name.rpartition(".")
    siblings = split_volumes_on_disk(real, last)
    if len(siblings) > 1:
        return (f"\u2026 split archive ({len(siblings)} volume{'s' if len(siblings) == 1 else 's'} on disk):\n"
                + "\n".join(PAGE + s for s in siblings), True)
    return (f"{last}: split-volume part - the other parts are missing", False)


def collect_zip(real: str, name: str):
    """Plain .zip (or a split .001 whose zip part is first). (entries, error)."""
    entries = []
    try:
        with zipfile.ZipFile(real) as z:
            for info in sorted(z.infolist(), key=lambda i: (not i.is_dir(), i.filename.lower())):
                entries.append((info.filename.replace("\\", "/"), info.is_dir(),
                                0 if info.is_dir() else info.file_size))
        return (entries, None)
    except zipfile.BadZipFile:
        if is_archive_name(name):
            return ([], _split_card_line(real, name))
        return ([], ("not a readable archive - download below", False))


def collect_tar(real: str, name: str):
    """tarfile r:* auto-detects gzip/bzip2/xz wrappers; a bare .gz that is not a
    tarball is treated as one gzip-wrapped file. (entries, error)."""
    entries = []
    try:
        with tarfile.open(real, mode="r:*") as t:
            for m in sorted(t.getmembers(), key=lambda x: (not x.isdir(), x.name.lower())):
                entries.append((m.name.replace("\\", "/"), m.isdir(),
                                0 if m.isdir() else m.size))
        return (entries, None)
    except tarfile.TarError:
        if name.lower().endswith(".gz") and not name.lower().endswith((".tgz", ".tar.gz")):
            try:
                with gzip.open(real, mode="rb") as _g:
                    return ([], (PAGE + os.path.basename(name)[: -len(".gz")]
                                 + f"  ({fmt_size(os.path.getsize(real))})", True))
            except OSError:
                pass
        if is_archive_name(name):
            return ([], _split_card_line(real, name))
    except OSError as e:
        return ([], (f"archive listing failed ({e})", False))
    return ([], (f"{name}: unknown archive format or corrupted file", False))


def collect_libarchive(real: str, name: str):
    """cab/iso via the pinned libarchive DLL. (entries, error)."""
    ext = name.rsplit(".", 1)[-1]
    try:
        entries = _libarchive_entries(real)
    except Exception as e:
        log.warning("%s listing via libarchive failed for %s - %r", ext, name, e)
        return ([], ("unreadable " + ext + " - download below", False))
    if entries is None:
        return ([], (ext.capitalize() + " preview unavailable on this board", False))
    return (entries, None)


def collect_msi(real: str, name: str):
    """MSI = OLE compound database; stdlib msilib only. (entries, error)."""
    entries = []
    try:
        import warnings as _warnings
        with _warnings.catch_warnings():
            _warnings.simplefilter("ignore")
            import msilib
    except ImportError:
        if not getattr(collect_msi, "_warned", False):
            collect_msi._warned = True
            log.warning("msi preview unavailable - stdlib msilib/_msi absent from this python build (Windows-only C extension)")
        return ([], ("no msi reader on this board", False))
    try:
        db = msilib.OpenDatabase(real, False)

        def _rows(sql):
            v = db.OpenView(sql)
            v.Execute(msilib.CreateRecord(0))
            out = []
            r = v.Fetch()
            while r is not None:
                n = r.GetFieldCount()
                row = []
                for i in range(n):
                    s = r.GetString(i + 1) or ""
                    row.append(int(s) if s.isdigit() else s)
                out.append(row)
                r = v.Fetch()
            return out

        dmap = {}
        for row in _rows("SELECT * FROM Directory"):
            if len(row) >= 3 and isinstance(row[0], str):
                seg = (row[2] or "").split("|")[-1]
                dmap[row[0]] = ((row[1] or ""), seg)
        cdir = {}
        for row in _rows("SELECT * FROM Component"):
            if len(row) >= 3 and isinstance(row[0], str):
                cdir[row[0]] = row[2] or ""

        def _dirpath(comp_id):
            d, seen = cdir.get(comp_id), set()
            parts = []
            while d and d in dmap and d not in seen:
                seen.add(d)
                par, seg = dmap[d]
                if seg and seg.lower() != "sourcedir":
                    parts.append(seg)
                d = par
            return "/".join(reversed(parts))

        for row in _rows("SELECT * FROM File"):
            if len(row) >= 4 and isinstance(row[0], str):
                fname = (row[2] or "").split("|")[-1]
                size = row[3] if isinstance(row[3], int) else 0
                rel = _dirpath(row[1])
                entries.append(((rel + "/" + fname) if rel else fname, False, size))
        db.Close()
        return (entries, None)
    except Exception as e:
        log.warning("msi listing failed for %s - %r", name, e)
        return ([], ("unreadable msi - download below", False))


def _libarchive_entries(real: str):
    """libarchive listing hop shared by 7z/rar fallback chains and cab/iso.
    Returns [(path, is_dir, size), ...]; None when either half of the backend
    is absent; read errors propagate."""
    dll = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_libs",
                       "libarchive-3.8.11-msvc-x64", "libarchive.dll")
    if not os.path.exists(dll):
        if not getattr(_libarchive_entries, "_warned_nodll", False):
            _libarchive_entries._warned_nodll = True
            log.warning("libarchive preview unavailable - pinned DLL missing at tiltboard/_plugins/_libs/libarchive-3.8.11-msvc-x64/libarchive.dll (cab/iso previews and the 7z/rar fallback chains need it)")
        return None
    os.environ.setdefault("LA_LIBRARY_FILEPATH", dll)
    try:
        from libarchive.adapters.archive_read import file_reader
    except ImportError:
        if not getattr(_libarchive_entries, "_warned_noglue", False):
            _libarchive_entries._warned_noglue = True
            log.warning("libarchive preview unavailable - PyEasyArchive glue missing from interpreter; pip install libarchive==0.4.7 (its wheel build needs LA_LIBRARY_FILEPATH exported first)")
        return None
    with file_reader(real) as r:
        entries = []
        for e in r:
            nm = (e.pathname or "").replace("\\", "/")
            if not nm or nm == ".":
                continue
            is_dir = bool(e.filetype.IFDIR)
            entries.append((nm, is_dir, 0 if is_dir else int(e.size)))
        return entries


def collect_7z(real: str, name: str):
    """7z via lazy py7zr; libarchive fallback when py7zr is absent. (entries, error)."""
    entries = []
    try:
        import py7zr
        with py7zr.SevenZipFile(real, mode="r") as z:
            for fi in sorted(z.list(), key=lambda f: (not f.is_directory, f.filename.lower())):
                entries.append((fi.filename.replace("\\", "/"), fi.is_directory,
                                0 if fi.is_directory else (fi.uncompressed or 0)))
        return (entries, None)
    except ImportError:
        if not getattr(collect_7z, "_py7zr_warned", False):
            collect_7z._py7zr_warned = True
            log.warning("7z preview unavailable - py7zr missing from interpreter; pip install py7zr (dev) or add collect_all('py7zr') to tiltboard.spec before exe rebuild")
        try:
            entries = _libarchive_entries(real)
        except Exception as e:
            log.warning("7z listing via libarchive failed for %s - %r", name, e)
            return ([], ("unreadable or protected 7z - download below", False))
        if entries is None:
            return ([], ("no 7z reader installed on this board", False))
        return (entries, None)
    except Exception as e:
        log.warning("7z listing failed for %s - %r", name, e)
        return ([], ("unreadable or protected 7z - download below", False))


def collect_rar(real: str, name: str):
    """rar via lazy rarfile; libarchive fallback when rarfile is absent. (entries, error)."""
    entries = []
    try:
        import rarfile
        with rarfile.RarFile(real) as rf:
            for fi in sorted(rf.infolist(), key=lambda f: (not f.is_dir(), f.filename.lower())):
                entries.append((fi.filename.replace("\\", "/"), fi.is_dir(),
                                0 if fi.is_dir() else fi.file_size))
        return (entries, None)
    except ImportError:
        if not getattr(collect_rar, "_rarfile_warned", False):
            collect_rar._rarfile_warned = True
            log.warning("rar preview unavailable - rarfile missing from interpreter; pip install rarfile (dev) or add collect_all('rarfile') to tiltboard.spec before exe rebuild")
        try:
            entries = _libarchive_entries(real)
        except Exception as e:
            log.warning("rar listing via libarchive failed for %s - %r", name, e)
            return ([], ("unreadable or protected rar - download below", False))
        if entries is None:
            return ([], ("no rar reader on this board", False))
        return (entries, None)
    except Exception as e:
        log.warning("rar listing failed for %s - %r", name, e)
        return ([], ("unreadable or protected rar - download below", False))


def render_tree(entries, name: str = "", full: bool = False):
    """Render (entries, full) as a directory tree. Returns (text, ok).

    entries: [(path, is_dir, size), ...] with forward-slash paths.
    """
    MAX_LINES = MAX_LINES_CARD if not full else MAX_LINES_FULL
    root_children = {}
    for path, is_dir, size in entries:
        segs = [seg for seg in path.split("/") if seg]
        if not segs:
            continue
        cmap = root_children
        for part in segs[:-1]:
            node = cmap.setdefault(part, {"children": {}, "is_dir": False, "size": 0})
            cmap = node["children"]
        node = cmap.setdefault(segs[-1], {"children": {}, "is_dir": False, "size": 0})
        node["is_dir"] = node["is_dir"] or is_dir
        node["size"] = max(node["size"], size)

    lines, omitted = [], [0]

    def _sorted_children(children_dict):
        def _is_folder(nd):
            return nd["is_dir"] or bool(nd["children"])
        return sorted(children_dict.items(),
                      key=lambda kv: (not _is_folder(kv[1]), kv[0].lower()))

    def _count_entries(dct):
        return sum(1 + _count_entries(nd["children"]) for nd in dct.values())

    def _walk(children_dict, prefix="", depth=0):
        items = _sorted_children(children_dict)
        for idx, (cname, cdata) in enumerate(items):
            if len(lines) >= MAX_LINES:
                omitted[0] += sum(1 + _count_entries(cdata_tail["children"])
                                  for _cname, cdata_tail in items[idx:])
                break
            conn = "" if depth == 0 else ("\u2514\u2500 " if idx == len(items) - 1 else "\u251c\u2500 ")
            glyph = FOLDER if cdata["is_dir"] or bool(cdata["children"]) else PAGE
            tail = f"  ({fmt_size(cdata['size'])})" if not cdata["is_dir"] and not cdata["children"] else ""
            lines.append(prefix + conn + glyph + cname + tail)
            cont = prefix + (("\u2502   " if idx < len(items) - 1 else "    ") if depth > 0 else "")
            if cdata["children"]:
                _walk(cdata["children"], cont, depth + 1)

    _walk(root_children)
    text = "\n".join(lines)
    if omitted[0] > 0:
        text += f"\n\u2026 {omitted[0]} more entr{'y' if omitted[0] == 1 else 'ies'}"
    return (text, True)