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


# --------------------------------------------------------------------------- #
#  Your authored annotations
# --------------------------------------------------------------------------- #
def load_mine() -> dict:
    path = _mine_path()
    if not path.exists():
        return {"author_name": _MINE_AUTHOR, "annotations": []}
    try:
        d = json.loads(path.read_text("utf-8"))
        d.setdefault("author_name", _MINE_AUTHOR)
        d.setdefault("annotations", [])
        return d
    except Exception as exc:  # noqa: BLE001 - a bad file must not break the surface
        log_failure(_LOG, "annotations/mine.json unreadable; starting fresh", exc, level=logging.WARNING)
        return {"author_name": _MINE_AUTHOR, "annotations": []}


def _save_mine(d: dict) -> dict:
    atomic_replace(_mine_path(), json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    return d


def set_author_name(name: str) -> dict:
    with file_lock(_mine_path()):  # read, change, write is one section: a second server's edit cannot fall between (R176)
        d = load_mine()
        d["author_name"] = name.strip() or _MINE_AUTHOR
        return _save_mine(d)


def add_annotation(target: str, kind: str, value: str, note: str = "") -> dict:
    """Add an annotation to your authored set (validated)."""
    ann = Annotation(target=target, kind=kind, value=value, note=note)
    with file_lock(_mine_path()):
        d = load_mine()
        d["annotations"].append(ann.to_dict())
        return _save_mine(d)


def remove_annotation(index: int) -> dict:
    with file_lock(_mine_path()):
        d = load_mine()
        if 0 <= index < len(d["annotations"]):
            d["annotations"].pop(index)
        return _save_mine(d)


def export_bundle() -> dict:
    """Sign your authored annotations into a portable bundle."""
    d = load_mine()
    annotations = [Annotation.from_dict(a) for a in d["annotations"]]
    return build_signed_bundle(d.get("author_name", _MINE_AUTHOR), annotations, annotation_signer())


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

    mine = load_mine()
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
                    }
                )

    # Group by (kind, value): each claim lists its asserters; differing values = dissent.
    claims: dict[tuple, list[dict]] = {}
    for c in contributions:
        claims.setdefault((c["kind"], c["value"]), []).append(
            {"author": c["author"], "author_id": c["author_id"], "yours": c["yours"], "note": c.get("note", "")}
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
