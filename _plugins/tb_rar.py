"""Tiltboard plugin: .rar archive listing (V3.0.0RC4).

Thin glue module loaded by app.py's plugin registry (tiltboard/_plugins/tb_*.py).
SUPPORTS declares the extensions this plugin serves; the core only imports this
module lazily when a matching file is previewed. rarfile is imported lazily
INSIDE listing() - a wheel-less board falls back to libarchive (archive_core's
pinned DLL chain), and a board with neither degrades to one honest card line
plus a one-shot console warning, exactly the contract the core's
_archive_listing used. rarfile reads header metadata only - no WinRAR/unrar.dll
needed (that would be required for extraction, which cards never do).

listing() returns the FINAL rendered text (the ├─ / └─ directory tree from
archive_core.render_tree, or the honest error line) - the ?list=1 route ships it
as text/plain, same as the core's inline listing did.
"""
import logging
import archive_core as ac

log = logging.getLogger("tiltboard.rar")

SUPPORTS = [".rar"]


def listing(real, name, full=False):
    """Render a .rar archive as a directory-tree text listing. Returns the text.
    Raises only on truly unexpected errors (the core wraps the call anyway)."""
    entries, err = ac.collect_rar(real, name)
    if err is not None:
        return err[0]
    text, _ok = ac.render_tree(entries, name, full)
    return text