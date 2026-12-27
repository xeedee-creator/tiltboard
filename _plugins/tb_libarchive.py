"""Tiltboard plugin: .cab / .iso archive listing (V3.0.0RC4).

Thin glue module loaded by app.py's plugin registry (tiltboard/_plugins/tb_*.py).
SUPPORTS declares the extensions this plugin serves; the core only imports this
module lazily when a matching file is previewed. No python stdlib covers cab/iso,
so listing() goes through archive_core._libarchive_entries - the pinned
tiltboard/_libs/libarchive-3.8.11-msvc-x64/libarchive.dll + PyEasyArchive glue
chain. A board with either half missing degrades to one honest card line plus a
one-shot console warning (the warning logic lives inside archive_core).

listing() returns the FINAL rendered text (the ├─ / └─ directory tree from
archive_core.render_tree, or the honest error line) - the ?list=1 route ships it
as text/plain, same as the core's inline listing did.
"""
import logging
import archive_core as ac

log = logging.getLogger("tiltboard.libarchive")

SUPPORTS = [".cab", ".iso"]


def listing(real, name, full=False):
    """Render a cab/iso archive as a directory-tree text listing. Returns the text.
    Raises only on truly unexpected errors (the core wraps the call anyway)."""
    entries, err = ac.collect_libarchive(real, name)
    if err is not None:
        return err[0]
    text, _ok = ac.render_tree(entries, name, full)
    return text