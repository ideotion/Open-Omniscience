"""Row 621: the shapes of file the app itself writes into each folder-backup category's live folder.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

One list for the import scan (what it counts) and the restore (what it places), so the two agree on shapes. (The
restore's other refusals, which depend on this computer's live folders, are not modelled by the scan.)
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable

from src.backup.hf_layout import hf_member_allowed

# Row 621: the shapes of file the app itself writes into each category's live folder. A backup folder sits on a drive
# anyone can edit, so a member's name is the backup's word; only a member of its category's own shape is placed, and a
# category with no shape here places nothing (``member_shape_ok`` answers False). Each shape is the one the app's own
# writer gives: ``src.wiki.dumps.dump_filename``, ``src.geo.osm_downloads.osm_filename`` (codes as
# ``src.geo.osm_regions.is_valid_code`` allows them), the Ollama store's content-addressed blobs and its manifests
# (``src.backup.ollama_models``), and the model cache's own layout (R777, ``hf_member_allowed``).
_OSM_MEMBER_RE = re.compile(r"(?=[a-z-]{1,64}-latest\.)[a-z]+(?:-[a-z]+)*-latest\.osm\.pbf")  # codes: 64 at most
_OLLAMA_BLOB_RE = re.compile(r"blobs/sha256-[0-9a-fA-F]{64}")
_MANIFEST_PART_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9_])?")  # never ending in a dot
#: The registry host may carry a port (``localhost:5000``), as Ollama writes it on a system that allows the colon;
#: ``manifests-v2`` writes that colon ``%3A`` everywhere.
_MANIFEST_HOST_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9_])?(?:(?::|%3[Aa])[0-9]{1,5})?")
_MANIFEST_MAX_PARTS = 8  # a manifest is <host>/<namespace>/<model>/<tag>: four, with room to spare


@functools.lru_cache(maxsize=1)
def _wiki_member_re() -> re.Pattern[str]:
    from src.wiki.dumps import DUMP_KINDS, dump_filename

    # Built from the app's own kinds and its own namer, so a kind added there is restorable here without a second list.
    names = "|".join(re.escape(dump_filename("x", k)[len("xwiki-latest-"):]) for k in DUMP_KINDS)
    return re.compile(rf"(?=[a-z0-9-]{{1,32}}wiki-latest-)[a-z0-9]+(?:-[a-z0-9]+)*wiki-latest-(?:{names})")  # codes: 32 at most


def _ollama_member(rel: str) -> bool:
    if _OLLAMA_BLOB_RE.fullmatch(rel):
        return True
    parts = rel.split("/")
    # In ``manifests-v2`` exactly the four: Ollama looks there first, so a file where it expects a folder would hide models.
    return ((parts[0] == "manifests" and 2 <= len(parts) <= _MANIFEST_MAX_PARTS + 1 or parts[0] == "manifests-v2" and len(parts) == 5)
            and _MANIFEST_HOST_RE.fullmatch(parts[1]) is not None
            and all(_MANIFEST_PART_RE.fullmatch(p) for p in parts[2:]))


_MEMBER_SHAPES: dict[str, Callable[[str], bool]] = {
    "wiki_dumps": lambda rel: _wiki_member_re().fullmatch(rel) is not None,
    "osm_regions": lambda rel: _OSM_MEMBER_RE.fullmatch(rel) is not None,
    "models": _ollama_member,
    "hf_models": hf_member_allowed,
}


def member_shape_ok(category: str, rel: str) -> bool:
    """Row 621: whether ``rel`` (POSIX, below the category folder) is a file of the shape the app writes there."""
    check = _MEMBER_SHAPES.get(category)
    return check is not None and bool(check(rel))
