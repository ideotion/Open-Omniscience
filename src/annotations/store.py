"""
Annotation storage — your authored set, imported bundles, web-of-trust, aggregation.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Local-first, no server, no accounts. Your own annotations live in ``mine.json``; each
imported bundle lives under ``imported/<author_id>.json`` with a per-author **trusted**
flag (opt-in web-of-trust). Aggregation is **transparent**: it returns *who asserted
what*, grouping by claim and surfacing dissent — it never averages assertions into a
hidden number, and it never emits a composite score.
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

from src.annotations import restored_key
from src.annotations.bundle import (
    Annotation,
    annotation_signer,
    author_id,
    build_signed_bundle,
    verify_bundle,
)
from src.monitoring.secret_scrub import log_failure
from src.safety.file_lock import atomic_replace, file_lock
from src.utils.interrupts import kept_items

_LOG = logging.getLogger(__name__)
STORE_VERSION = "oo-annotations-store-1"
_MINE_AUTHOR = "me"


def _dir():
    from src.paths import data_dir

    d = data_dir() / "annotations"
    (d / "imported").mkdir(parents=True, exist_ok=True)
    return d


def _mine_path():
    return _dir() / "mine.json"


def _imported_dir():
    return _dir() / "imported"


def _withheld_path():
    """Row 1079 (R1033): the annotations a backup this installation did not sign would have added to yours, held until you choose.

    Never part of a backup (src/backup/artifact.py leaves it out): the backup they came from still holds them."""
    return _dir() / WITHHELD_FILE


#: Row 1079: the held file's name inside ``annotations/`` (src/backup/artifact.py leaves it out of every backup).
WITHHELD_FILE = "withheld_mine.json"

#: Row 1079 (R1033): an annotation of your set that came from a backup this installation did not sign carries this mark set to
#: ``True``. Your exports never sign a marked one as yours; the panel and the lookup show it as imported.
IMPORTED_MARK = "imported"


def is_imported(a: dict) -> bool:
    """Does this annotation of your set carry the imported mark (row 1079)?"""
    return isinstance(a, dict) and a.get(IMPORTED_MARK) is True


# --------------------------------------------------------------------------- #
#  Your authored annotations
# --------------------------------------------------------------------------- #
def _mine_shape(d) -> bool:
    """The file's own shape: an object whose ``annotations`` (when present) is a list of objects."""
    if not isinstance(d, dict):
        return False
    anns = d.get("annotations", [])
    return isinstance(anns, list) and all(isinstance(a, dict) for a in anns)


def load_mine(*, locked: bool = False) -> dict:
    """Your authored set. A file that cannot be read is never read as empty (row 1028, R1024): a damaged one is moved aside to a dated copy
    (``src/safety/state_file.py``) and a fresh set starts beside it; one that cannot be read just now raises ``StateFileUnavailable``, so an
    edit is refused rather than written over it. ``locked``: the caller holds the file's lock."""
    from src.safety.state_file import read_json_state

    d = read_json_state(_mine_path(), shape=_mine_shape, locked=locked, label="annotations/mine.json")
    if d is None:
        return {"author_name": _MINE_AUTHOR, "annotations": []}
    d.setdefault("author_name", _MINE_AUTHOR)
    d.setdefault("annotations", [])
    return d


def annotation_key(a: dict) -> tuple[str, str, str, str]:
    """An annotation's identity for a merge (row 1052): when it was made, what about, what kind, what value. Annotations carry no id of their
    own, so two with the same four are the same annotation; a differing note is a conflict, and yours is kept."""
    return (str(a.get("created_at", "")), str(a.get("target", "")), str(a.get("kind", "")), str(a.get("value", "")))


#: Bounds on what a restore adds to your set (row 1052): a backup is untrusted input. Your own edits are not bounded here.
MERGE_MAX_ANNOTATIONS = 100_000
_MERGE_MAX_CHARS = {"target": 4096, "kind": 64, "value": 4096, "note": 65536, "created_at": 64}


def merge_mine(incoming: dict, *, signed_here: bool = True) -> dict:
    """Restore (row 1052, R1024): the union of your authored set and a backup's, by :func:`annotation_key`. Yours wins on a conflict and keeps
    your author name; nothing of yours is removed. Your set is what your exports sign as your own claims, so a backup this installation did
    not sign (``signed_here=False``) adds nothing to an existing file of yours, even one with no annotations left: what it would have added is
    counted as ``withheld`` (R800's rule, applied to authored assertions). Where you have no file (or a damaged one was just moved aside) it is
    adopted, as a restore onto a new installation always did; ``unsigned`` in the counts then says so.
    Returns the counts: ``kept`` (yours), ``added`` (from the backup), ``withheld``, ``same`` (in both), ``conflicts`` (in both with another
    note: yours kept), ``refused`` (entries that are not annotations, or past the bounds).

    Row 1079 (R1033): what a backup not signed here adds (adopted where you had no file) carries the imported mark, and so does whatever
    carried it in the backup; your exports never sign a marked annotation as yours. What it would have added to an existing file is kept in
    the held file (:func:`withheld_mine`) until you choose to add it, marked imported, or to let it go."""
    if not _mine_shape(incoming):
        raise ValueError("the backup's annotations file is not an annotations file")
    counts = {"kept": 0, "added": 0, "withheld": 0, "same": 0, "conflicts": 0, "refused": 0, "unsigned": not signed_here}
    held: list[dict] = []
    with file_lock(_mine_path()):
        existed = _mine_path().exists()
        d = load_mine(locked=True)
        # A backup not signed here is adopted only where no file of yours is there now (none existed, or a damaged one was just moved
        # aside), as a restore onto a new installation always did; never into an existing file, even one whose list is empty.
        add = signed_here or not _mine_path().exists()
        name_before = d.get("author_name")
        if add and (not existed or not d["annotations"] and d.get("author_name") == _MINE_AUTHOR):
            # No set of yours to keep the name of (none, or a damaged one just moved aside): the backup's name comes with it.
            name = incoming.get("author_name")
            if isinstance(name, str) and name.strip():
                d["author_name"] = name.strip()[:200]
        seen = {annotation_key(a): a for a in d["annotations"]}
        counts["kept"] = len(d["annotations"])
        entries = incoming.get("annotations", [])
        if len(entries) > MERGE_MAX_ANNOTATIONS:
            counts["refused"] += len(entries) - MERGE_MAX_ANNOTATIONS
            entries = entries[:MERGE_MAX_ANNOTATIONS]
        for raw in entries:
            if "created_at" not in raw:  # from_dict would stamp "now": that is not the backup's annotation, refused
                counts["refused"] += 1
                continue
            try:
                a = Annotation.from_dict(raw).to_dict()  # every field text, a known kind, a target and a value
            except (KeyError, TypeError, ValueError):
                counts["refused"] += 1
                continue
            if any(len(a[k]) > cap for k, cap in _MERGE_MAX_CHARS.items()):
                counts["refused"] += 1
                continue
            if not signed_here or raw.get(IMPORTED_MARK) is True:
                a[IMPORTED_MARK] = True  # row 1079: never signed as yours in an export
            key = annotation_key(a)
            mine = seen.get(key)
            if mine is None:
                seen[key] = a
                if add:
                    d["annotations"].append(a)
                    counts["added"] += 1
                else:
                    counts["withheld"] += 1
                    held.append(a)
            elif (mine.get("note") or "") == (a.get("note") or ""):
                counts["same"] += 1
            else:
                counts["conflicts"] += 1
        if add and (counts["added"] or d.get("author_name") != name_before):
            _save_mine(d)
        if held:
            # Inside your set's lock, as every change to the held file is (the same order everywhere: your set, then the held file).
            counts["withheld_held"], counts["withheld_not_held"] = _hold_withheld(held)
    return counts


def _withheld_shape(d) -> bool:
    return isinstance(d, dict) and isinstance(d.get("annotations", []), list) and all(isinstance(a, dict) for a in d.get("annotations", []))


def _read_withheld(*, locked: bool) -> dict:
    from src.safety.state_file import read_json_state

    d = read_json_state(_withheld_path(), shape=_withheld_shape, locked=locked, label="annotations/" + WITHHELD_FILE)
    if d is None:
        return {"annotations": []}
    d.setdefault("annotations", [])
    return d


#: Row 1079: bounds on the held file, which a backup not signed here fills (untrusted input): entries, and the bytes of their text.
HELD_MAX_ANNOTATIONS = 10_000
HELD_MAX_BYTES = 8 * 1024 * 1024


def _held_bytes(a: dict) -> int:
    """The entry's size as the held file stores it, mark included (security read B: the raw text undercounts an escaped control
    character; the final-head read: the file is written with ``indent=2``, each entry's lines two levels deep, plus ``,\n``)."""
    text = json.dumps({**a, IMPORTED_MARK: True}, ensure_ascii=False, indent=2)
    return len(text.encode("utf-8")) + 4 * (text.count("\n") + 1) + 2


def _hold_withheld(new: list[dict]) -> tuple[int, int]:
    """Add ``new`` to the held file, by :func:`annotation_key` (one already held is not held twice), within :data:`HELD_MAX_ANNOTATIONS`
    and :data:`HELD_MAX_BYTES`. The caller holds your set's lock. Returns how many are held now and how many of ``new`` were not held
    because the file was full (the import report says so)."""
    with file_lock(_withheld_path()):
        d = _read_withheld(locked=True)
        have = {annotation_key(a) for a in d["annotations"]}
        size = sum(_held_bytes(a) for a in d["annotations"])
        dropped = 0
        for a in new:
            k = annotation_key(a)
            if k in have:
                continue
            if len(d["annotations"]) >= HELD_MAX_ANNOTATIONS or size + _held_bytes(a) > HELD_MAX_BYTES:
                dropped += 1
                continue
            have.add(k)
            size += _held_bytes(a)
            d["annotations"].append({**a, IMPORTED_MARK: True})
        d["held_since"] = d.get("held_since") or datetime.now(UTC).isoformat()
        atomic_replace(_withheld_path(), json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        return len(d["annotations"]), dropped


def _held_digest(held: list[dict]) -> str:
    """Which annotations are held, as one value the panel sends back with its answer (security read B): the same number held after another
    import replaced the set is not the set the person was shown."""
    import hashlib

    # the whole stored entries, notes included (the final-head read: the keys alone named a later set with other notes the same)
    entries = sorted(held, key=lambda a: json.dumps(a, ensure_ascii=False, sort_keys=True))
    return hashlib.sha256(json.dumps(entries, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def withheld_mine() -> dict:
    """Row 1079: how many annotations are held from backups this installation did not sign, since when, and which (``digest``)."""
    d = _read_withheld(locked=False)
    return {"count": len(d["annotations"]), "held_since": d.get("held_since"), "digest": _held_digest(d["annotations"])}


def settle_withheld_mine(*, apply: bool, expected_count: int, expected_digest: str) -> dict:
    """Row 1079 (R1033): add the held annotations to your set, each marked imported (``apply``), or let them go; the held file is removed
    either way (the backup they came from still holds them). ``expected_count`` is the number the person was shown: when it no longer
    matches (another import held more since), nothing changes and ValueError says so, so a click never adds more than it named; and
    ``expected_digest`` (from :func:`withheld_mine`, always required) must still name the set that was shown.
    Returns ``added``, ``same`` (already in your set) and ``conflicts`` (in your set with another note: yours kept)."""
    out = {"added": 0, "same": 0, "conflicts": 0}
    with file_lock(_mine_path()), file_lock(_withheld_path()):
        held = _read_withheld(locked=True)["annotations"]
        if len(held) != expected_count:
            raise ValueError(
                f"the number of held annotations is now {len(held)}, not {expected_count}; nothing was changed, look again before deciding"
            )
        if held and expected_digest != _held_digest(held):
            raise ValueError("the held annotations are no longer the ones shown; nothing was changed, look again before deciding")
        if apply and held:
            d = load_mine(locked=True)
            seen = {annotation_key(a): a for a in d["annotations"]}
            for raw in held:
                try:
                    a = Annotation.from_dict(raw).to_dict()
                except (KeyError, TypeError, ValueError):
                    continue
                a[IMPORTED_MARK] = True
                mine = seen.get(annotation_key(a))
                if mine is not None:
                    out["same" if (mine.get("note") or "") == (a.get("note") or "") else "conflicts"] += 1
                    continue
                seen[annotation_key(a)] = a
                d["annotations"].append(a)
                out["added"] += 1
            if out["added"]:
                _save_mine(d)
        if _withheld_path().exists():
            _withheld_path().unlink()
    return out


def _save_mine(d: dict) -> dict:
    atomic_replace(_mine_path(), json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    return d


def set_author_name(name: str) -> dict:
    with file_lock(_mine_path()):  # read, change, write is one section: a second server's edit cannot fall between (R176)
        d = load_mine(locked=True)
        d["author_name"] = name.strip() or _MINE_AUTHOR
        return _save_mine(d)


def add_annotation(target: str, kind: str, value: str, note: str = "") -> dict:
    """Add an annotation to your authored set (validated)."""
    ann = Annotation(target=target, kind=kind, value=value, note=note)
    with file_lock(_mine_path()):
        d = load_mine(locked=True)
        d["annotations"].append(ann.to_dict())
        return _save_mine(d)


def remove_annotation(index: int) -> dict:
    with file_lock(_mine_path()):
        d = load_mine(locked=True)
        if 0 <= index < len(d["annotations"]):
            d["annotations"].pop(index)
        return _save_mine(d)


def export_bundle() -> dict:
    """Sign your authored annotations into a portable bundle. One marked imported (row 1079, R1033: it came from a backup this
    installation did not sign) is never signed as yours: it is left out."""
    d = load_mine()
    annotations = [Annotation.from_dict(a) for a in d["annotations"] if not is_imported(a)]
    # Row 1343: a key a restore placed signs only once the person chose it; asked before the signer is opened, and of it.
    # Under the marker lock, so a new key made in another window is either not begun or whole: never one half of each.
    with restored_key.signing_lock():
        restored_key.refuse_without_choice()
        signer = annotation_signer()
        restored_key.refuse_without_choice(signer)
    return build_signed_bundle(d.get("author_name", _MINE_AUTHOR), annotations, signer)


# --------------------------------------------------------------------------- #
#  Imported bundles + web-of-trust
# --------------------------------------------------------------------------- #
#: The fields an annotation has (``Annotation.to_dict``): all that is read of an entry someone else wrote.
_ENTRY_FIELDS = ("target", "kind", "value", "note", "created_at")
#: An imported author's name is shown up to this length (your own is bounded the same: src/api/annotations.py).
_NAME_MAX_CHARS = 200
#: Characters that only set the writing direction, left out of a name.
_DIRECTION_MARKS = dict.fromkeys([0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)])


def _text(value: object) -> str:
    """What someone else's file gives for a field that holds text, as text this app can always show: text as it is, nothing as
    empty, any other value as its JSON, so an odd one is seen rather than lost."""
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False)
        except (RecursionError, ValueError):  # nested past any use
            return ""
    return value.encode("utf-8", "replace").decode("utf-8")  # half a character (a lone surrogate) cannot be sent to the page


def _entry(raw: object) -> dict | None:
    """One stored or received annotation reduced to the fields an annotation has, each as text (:func:`_text`). Any other field is
    left out; what the record says of its author is read from the record. ``None`` for what is not an object at all."""
    if not isinstance(raw, dict):
        return None
    return {k: _text(raw.get(k)) for k in _ENTRY_FIELDS}


def _entries_of(raw: object) -> list[dict]:
    """:func:`_entry` for each annotation of a bundle or an imported record."""
    return [e for a in (raw if isinstance(raw, list) else ()) if (e := _entry(a)) is not None]


def _key_of(record: object) -> str:
    """An imported record's author id in its one spelling (lower case, no blanks). An older build stored it as it
    came. Empty for what names no author."""
    aid = record.get("author_id") if isinstance(record, dict) else None
    return "".join(_text(aid).split()).lower() if isinstance(aid, str) else ""


def _name_of(record: dict) -> str:
    """The name an imported author gave themselves, or the start of their key when they gave none that can be seen."""
    name = record.get("author_name")
    name = _text(name).translate(_DIRECTION_MARKS).strip()[:_NAME_MAX_CHARS] if isinstance(name, str) else ""
    seen = any(unicodedata.category(c)[0] not in "CZ" for c in name)
    return name if seen else _key_of(record)[:12]


def _remove_older_files(key: str, written: Path) -> None:
    """An imported bundle replaces the author's earlier one, under whatever name an older build filed it. ``written`` itself is never
    removed: not by its name, and, where names ignore case, not by the older name the folder may list it under (looked at under the
    lock every writer of that file takes, so nobody replaces it between the look and the removal)."""
    for other in _older_files_of(key):
        if other.name == written.name:
            continue
        try:
            with file_lock(other):
                if not other.samefile(written):
                    other.unlink()
        except FileNotFoundError:  # gone meanwhile, or never there: the same answer
            continue
        except OSError as exc:  # held open elsewhere (Windows): the bundle is stored; the older file stays listed, to be removed by hand
            log_failure(_LOG, f"an older annotations file {other.name} could not be removed", exc, level=logging.WARNING)


def import_bundle(bundle: dict, *, trusted: bool = True) -> dict:
    """Verify and store an imported bundle. Returns a summary; refuses an invalid one."""
    ok, reason, identity = verify_bundle(bundle)
    if not ok:
        raise ValueError(f"bundle failed verification, not imported: {reason}")
    aid = author_id(identity)
    entries = _entries_of(bundle["manifest"].get("annotations"))
    record = {
        "version": STORE_VERSION,
        "author_id": aid,
        "author_name": _name_of({"author_id": aid, "author_name": bundle["manifest"].get("author_name")}),
        "identity": identity,
        "annotations": entries,
        "trusted": trusted,
        "imported_at": datetime.now(UTC).isoformat(),
        "verify_reason": reason,
    }
    path = _imported_dir() / f"{aid[:32]}.json"
    with file_lock(path):
        atomic_replace(path, json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    _remove_older_files(aid, path)
    return {
        "author_id": aid,
        "author_name": record["author_name"],
        "annotations": len(entries),
        "trusted": trusted,
    }


# A legitimate author_id is the Ed25519 public-key hex (see bundle.author_id); this
# is the WHITELIST the derived filename must satisfy. It doubles as a path-traversal
# guard: an ``author_id`` carrying "/", "\\", ".." or a NUL can never reach the
# filesystem-path derivation below (CWE-22), so a crafted/tampered record inside an
# allow-unverified restore cannot escape the imported/ directory or hijack mine.json.
_SAFE_AUTHOR_ID = re.compile(r"[0-9a-f]{64}")


# R800 / row 339: a trust decision that arrived in a backup signed by ANOTHER installation is withheld, and the record
# carries this marker naming the signer's key until the user applies or declines it (one click, default no). Only this
# module writes it: an incoming record's own copy of the field is always dropped unless the backup is this installation's.
TRUST_WITHHELD = "trust_withheld"
_SIGNER_HEX = re.compile(r"^[0-9a-f]{64}$")


def adopt_imported_record(record: dict, *, allow_trusted: bool = False, withheld_signer: str | None = None) -> dict:
    """Adopt an already-verified imported-author RECORD directly (no re-verification).

    An imported record is written by :func:`import_bundle` AFTER a signed bundle has
    been verified: the manifest + signature are stripped and only the verified content
    (plus a ``verify_reason`` provenance note) is kept. When such a record travels
    inside a backup artifact its original bundle is gone, so it CANNOT be re-verified.
    This adopts the record as-is — mirroring how ``mine.json`` restores — instead of
    re-running :func:`import_bundle` (which correctly rejects a bundle-less record).

    The record is UNTRUSTED input (its bytes come from a restore artifact that may be
    allow-unverified), so it is validated hard: the ``author_id`` must match the safe
    key-hex whitelist (a path-traversal guard — a "../" id cannot reach the path
    derivation), and ``allow_trusted`` gates whether the record's own ``trusted`` flag
    is honoured. The caller sets ``allow_trusted`` True ONLY for a signature-verified
    artifact (whose signature binds the member bytes = the user's own web-of-trust
    decisions); for an unverified artifact the adopted record is written UNtrusted, so
    a crafted record can never silently escalate itself into a trusted contributor —
    the user re-affirms trust explicitly via the web-of-trust UI.

    Local always wins: if a record for this author already exists locally it is kept
    and nothing is overwritten (idempotent — re-running converges).

    R800 / row 339: when the record says ``trusted`` and ``allow_trusted`` is False, the
    trust decision is WITHHELD and the result says so (``trust_withheld``). With a
    ``withheld_signer`` (the 64-hex key of a validly signed backup from another
    installation), the stored record also carries :data:`TRUST_WITHHELD` naming that key,
    so one later click can apply the decisions without reading the backup again.
    """
    if not isinstance(record, dict):
        raise ValueError("imported record is not an object")
    if record.get("version") != STORE_VERSION:
        raise ValueError(
            f"not an imported-author record (version {record.get('version')!r}, "
            f"expected {STORE_VERSION!r})"
        )
    aid = _key_of(record)
    if not _SAFE_AUTHOR_ID.fullmatch(aid):
        raise ValueError("imported record author_id is missing or not a safe identifier")
    if not isinstance(record.get("annotations"), list):
        raise ValueError("imported record has no annotations list")

    imported_dir = _imported_dir()
    path = imported_dir / f"{aid[:32]}.json"
    # Defence in depth: the derived path must resolve to a direct child of imported/.
    if path.resolve().parent != imported_dir.resolve():
        raise ValueError("imported record path escapes the annotations directory")

    incoming_trusted = record.get("trusted") is True
    trusted = incoming_trusted and allow_trusted
    withheld = incoming_trusted and not allow_trusted
    signer = str(withheld_signer or "").lower()
    with file_lock(path):  # the exists check and the write are one section (R176)
        if path.exists() or _older_files_of(aid):  # the file, or a record of the same key an older build filed under another spelling
            # The existing local identity/trust decision ALWAYS wins over an incoming copy.
            return {
                "author_id": aid,
                "author_name": _name_of(record),
                "annotations": len(record["annotations"]),
                "trusted": trusted,
                "trust_withheld": False,  # the local record's own decision stands; nothing is withheld from it
                "adopted": False,
                "reason": "an imported record for this author already exists locally",
            }
        # Write the record with the trust flag the CALLER's verification context allows —
        # never the incoming flag verbatim (an unverified artifact must not auto-trust).
        # a frame of its own: a filtered comprehension under the lock's ``with`` (src/utils/interrupts.py)
        stored = kept_items(record, lambda k, _v: allow_trusted or k != TRUST_WITHHELD)
        stored["trusted"] = trusted
        stored["author_id"] = aid
        stored["author_name"] = _name_of(record)
        stored["annotations"] = _entries_of(record["annotations"])
        if withheld and _SIGNER_HEX.match(signer):
            stored[TRUST_WITHHELD] = {"signer": signer}
        atomic_replace(path, json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "author_id": aid,
        "author_name": _name_of(record),
        "annotations": len(stored["annotations"]),
        "trusted": trusted,
        "trust_withheld": withheld,
        "adopted": True,
    }


def _imported_records() -> list[dict]:
    out = []
    for p in sorted(_imported_dir().glob("*.json")):
        try:
            r = json.loads(p.read_text("utf-8"))
        except Exception as exc:  # noqa: BLE001 - skip a corrupt record, never crash
            log_failure(_LOG, f"imported annotation file {p} unreadable; skipping", exc, level=logging.WARNING)
            continue
        if _key_of(r):
            out.append(r)
        else:
            _LOG.warning("imported annotation file %s names no author; skipping", p)
    return out


def list_authors() -> list[dict]:
    """All imported authors with their trust flag and counts (transparent web-of-trust)."""
    return [
        {
            "author_id": _key_of(r),
            "author_name": _name_of(r),
            "annotations": len(_entries_of(r.get("annotations"))),
            "trusted": bool(r.get("trusted")),
            "imported_at": _text(r["imported_at"]) if isinstance(r.get("imported_at"), str) else None,
            "trust_withheld_by": _withheld_signer(r),
        }
        for r in _imported_records()
    ]


def _withheld_signer(record: object) -> str | None:
    marker = record.get(TRUST_WITHHELD) if isinstance(record, dict) else None
    signer = marker.get("signer") if isinstance(marker, dict) else None
    return signer if isinstance(signer, str) and _SIGNER_HEX.match(signer) else None


def withheld_trust() -> list[dict]:
    """The trust decisions withheld from backups signed by other installations, one group per signer's key."""
    groups: dict[str, list[dict]] = {}
    for r in _imported_records():
        signer = _withheld_signer(r)
        if signer:
            groups.setdefault(signer, []).append({"author_id": _key_of(r), "author_name": _name_of(r)})
    return [{"signer": k, "count": len(v), "authors": v} for k, v in sorted(groups.items())]


def settle_withheld_trust(
    signer: str, *, apply: bool, expected_count: int, expected_authors: list[str] | None = None
) -> int:
    """Apply (trust) or decline (leave untrusted) every decision withheld from ``signer``'s backups; returns how many.

    ``expected_count`` is the number the person was shown: when it no longer matches (another backup from that key
    landed since), nothing changes and ValueError says so, so a click never applies more than it named. With
    ``expected_authors`` (the author ids the person was shown) the SET must match too, so a record removed and another
    from the same key added between the look and the click (the count unchanged) changes nothing either. Each record
    is re-read under its own lock and changed only while it still carries the marker for this signer."""
    signer = str(signer or "").lower()
    if not _SIGNER_HEX.match(signer):
        raise ValueError("not a signing key")
    paths = []
    for p in sorted(_imported_dir().glob("*.json")):
        try:
            r = json.loads(p.read_text("utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt record is skipped, as everywhere here
            continue
        if _key_of(r) and _withheld_signer(r) == signer:  # the records the question lists, and no other
            paths.append((p, _key_of(r)))
    if expected_authors is not None and sorted({a for _p, a in paths}) != sorted(set(map(str, expected_authors))):
        raise ValueError(
            "the withheld trust decisions from this key are no longer the ones shown; nothing was changed, look again "
            "before deciding"
        )
    if len(paths) != expected_count:
        raise ValueError(
            f"the number of withheld trust decisions from this key is now {len(paths)}, not {expected_count}; "
            "nothing was changed, look again before deciding"
        )
    done = 0
    for p, _author in paths:
        with file_lock(p):
            try:
                r = json.loads(p.read_text("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if _withheld_signer(r) != signer:
                continue
            r.pop(TRUST_WITHHELD, None)
            if apply:
                r["trusted"] = True
            atomic_replace(p, json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
            done += 1
    return done


def set_trusted(author_id_value: str, trusted: bool) -> bool:
    """Trust or untrust an imported author (their annotations are included only if trusted), in every record of their key."""
    found = False
    for p in sorted(_imported_dir().glob("*.json")):
        try:
            r = json.loads(p.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not _is_author(r, author_id_value):
            continue
        with file_lock(p):  # read again inside the lock: another server may have changed the record since the scan
            try:
                r = json.loads(p.read_text("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not _is_author(r, author_id_value):
                continue
            r["trusted"] = trusted
            r.pop(TRUST_WITHHELD, None)  # the person decided for this author: nothing is left withheld
            atomic_replace(p, json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
        found = True
    return found


_FILE_NAME = re.compile(r"[0-9a-f]{32}\.json")


def _older_files_of(key: str) -> list[Path]:
    """The files that hold this author's record under a name this build does not give (it names a file by the first 32 digits of the
    key). Only those are opened: a restore asks this once for each author."""
    folder = _imported_dir()
    out = []
    for name in os.listdir(folder):
        if not name.endswith(".json") or _FILE_NAME.fullmatch(name):
            continue
        try:
            r = json.loads((folder / name).read_text("utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt record names no author
            continue
        if _is_author(r, key):
            out.append(folder / name)
    return out


def _is_author(record: object, author_id_value: str) -> bool:
    return bool(_key_of(record)) and _key_of(record) == _key_of({"author_id": author_id_value})


def remove_author(author_id_value: str) -> bool:
    """Remove an imported author entirely, every record of their key — their annotations cleanly disappear."""
    found = False
    for p in sorted(_imported_dir().glob("*.json")):
        try:
            r = json.loads(p.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if _is_author(r, author_id_value):
            # Under the record's lock, as ``set_trusted`` writes it: otherwise a trust toggle that read the
            # record before this unlink replaces it after, and the removed author comes back (audit recheck
            # P10, 2026-11-13). Missing by then is the same answer: the author is gone.
            with file_lock(p):
                p.unlink(missing_ok=True)
            found = True
    return found


# --------------------------------------------------------------------------- #
#  Transparent aggregation — who asserted what, dissent shown not averaged
# --------------------------------------------------------------------------- #
def aggregate_for_target(target: str) -> dict:
    """Every annotation about ``target`` from you + trusted authors, attributed.

    Groups by (kind, value) and lists *who* asserted each — so agreement and dissent
    are both visible. There is deliberately **no** consensus number and **no** score:
    the user reads the attributions and decides.
    """
    norm = (target or "").strip().lower()
    contributions: list[dict] = []

    from src.safety.state_file import StateFileUnavailable

    try:
        mine = load_mine()
    except StateFileUnavailable as exc:  # a page that only shows: your set reads as empty for this one request, and is left as it is
        log_failure(_LOG, "annotations/mine.json could not be read just now; left as it is", exc, level=logging.WARNING)
        mine = {"author_name": _MINE_AUTHOR, "annotations": []}
    for raw in mine.get("annotations", []):
        a = _entry(raw)
        if a is not None and a["target"].strip().lower() == norm:
            contributions.append(
                {
                    **a,
                    "author": mine.get("author_name", _MINE_AUTHOR),
                    "author_id": "me",
                    "yours": True,
                    "trusted": True,
                    "imported": is_imported(raw),  # row 1079: in your set, but from a backup not signed here
                }
            )
    said: set[tuple[str, ...]] = set()  # one author saying one thing again is still one author saying it
    for r in _imported_records():
        if not r.get("trusted"):
            continue
        for a in _entries_of(r.get("annotations")):  # at the read too: a record an older build stored may hold more
            again = (_key_of(r), a["kind"], a["value"], a["note"])
            if a["target"].strip().lower() == norm and again not in said:
                said.add(again)
                contributions.append(
                    {
                        **a,
                        "author": _name_of(r),
                        "author_id": _key_of(r),
                        "yours": False,
                        "trusted": True,
                        "imported": False,  # the mark is about your own set (row 1079); an author's bundle is attributed to them
                    }
                )

    # Group by (kind, value): each claim lists its asserters; differing values = dissent.
    claims: dict[tuple, list[dict]] = {}
    for c in contributions:
        claims.setdefault((c["kind"], c["value"]), []).append(
            {"author": c["author"], "author_id": c["author_id"], "yours": c["yours"], "note": c.get("note", ""), "imported": c.get("imported") is True}
        )
    grouped = [
        {"kind": k, "value": v, "asserted_by": who, "count": len(who)}
        for (k, v), who in sorted(claims.items())
    ]
    # Dissent = a kind that carries more than one distinct value.
    kinds: dict[str, set] = {}
    for k, v in claims:
        if v:  # an entry that states no value disagrees with nobody
            kinds.setdefault(k, set()).add(v)
    dissent = sorted(k for k, vals in kinds.items() if len(vals) > 1)

    return {
        "target": target,
        "total_assertions": len(contributions),
        "claims": grouped,
        "dissent_kinds": dissent,
        "caveat": (
            "These are attributed assertions from you and the authors you chose to trust — "
            "not a consensus, not a verdict, and never averaged into a score. Differing values "
            "for the same kind are shown as dissent, not resolved for you."
        ),
    }
