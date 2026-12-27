#!/usr/bin/env python3
"""
Independent verifier for Open Omniscience custody-log bundles.

Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Standalone like scripts/verify_evidence.py: depends only on the small custody
verification code (which needs `cryptography`, and `pqcrypto` only to check the
post-quantum half of hybrid signatures) -- NOT on the database or running app. A
third party (court, editor, collaborator) can confirm a custody chain offline.

Usage:
    python scripts/verify_custody.py custody_bundle.json [--pin] [--accept-unendorsed-rotation]
Exit code 0 = verified, 1 = failed, 2 = bad arguments, 3 = verified in the older bundle format (weaker guarantee),
4 = verified only by accepting an unendorsed key change (R716; it wins over 3).

--accept-unendorsed-rotation (R716) is needed when the signing key changed and the previous key could not vouch for
the change: keys re-created after a restore or a lost key folder, a post-quantum key re-created, or post-quantum
signing turned off before 0.5.1 (a log from then shows entries signed with both halves, then with the Ed25519 half
alone, with no record). Accepting it proves NOTHING about who made that change: someone holding the earlier Ed25519
key alone, or a forger who cut the log, writes the same. The verdict then never reads as a plain "verified": the
VERIFIED line says the change was unendorsed, and the exit code is 4. Use it only if you know, from elsewhere, why the
key changed and which key follows.

Bundle formats (R714). The app writes bundle format 2: its signed head commits to every entry's hash, so an entry
swapped, reordered, added or removed anywhere in the bundle is refused by name. A bundle from a development build
before that change is format 1: its head commits only to its count and last entry. It still verifies, but exits 3
and prints why it is weaker: in a one-item bundle (whose entries are not linked to each other) any entry but the last
could have been swapped for another one signed by the same key. Export it again from the app for the full check. The
format is read from the signed head; the bundle's top-level "bundle_format" is informational only.

A change of signing key is followed through its key-rotation record: endorsed by the previous key, it passes and is
named; unendorsed (the previous key was gone), it is refused unless --accept-unendorsed-rotation is given. A record
that only adds a post-quantum (ML-DSA) half passes, named; one that drops or replaces it needs the previous identity's
endorsement (both halves), or it is unendorsed.

With --pin, the head and every entry must be signed by the signer identity embedded in the
bundle (internal-consistency pinning); across a key rotation, each stretch of the chain is
held to the identity its rotation record introduced instead; where a 0.5.1 record introduced it, or for the head, a
signature stripped to its Ed25519 half under an identity that names an ML-DSA key is refused. In every mode, an entry
that drops or replaces the ML-DSA key its identity had shown, with no record, is refused (before any 0.5.1 record it
passes with --accept-unendorsed-rotation, named). To prove the bundle came from a *known*
signer, compare the printed signer public keys to that signer's known keys.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.custody.log import ACCEPTED_UNENDORSED_NOTE, scope_note, verify_export_report  # noqa: E402
from src.reporting.console_text import (  # noqa: E402
    console_field,
    console_safe,
    console_wrap,
    result_line,
    use_stream,
)
from src.utils.unique_json import RepeatedFieldError, loads_unique  # noqa: E402


def _say(line: object, *, file=None) -> None:
    """Every line goes out through console_safe: a bundle's own text can never draw a second verdict (row 199)."""
    print(console_safe(line), file=file if file is not None else sys.stdout)


def main(argv: list[str]) -> int:
    # A bundle's own text is printed back; a lone surrogate in it has no UTF-8 form and must not crash the report.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    use_stream(sys.stdout)  # row 1214: measure what this console will really print
    args = [a for a in argv[1:] if not a.startswith("--")]
    flags = {a for a in argv[1:] if a.startswith("--")}
    unknown = flags - {"--pin", "--accept-unendorsed-rotation"}
    if unknown:
        # A misspelt --pin must not verify without the pin it was meant to add.
        _say(f"unknown option(s): {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    if len(args) != 1:
        _say(
            "usage: python scripts/verify_custody.py <custody_bundle.json> [--pin] [--accept-unendorsed-rotation]", file=sys.stderr
        )
        return 2

    try:
        bundle = loads_unique(Path(args[0]).read_text(encoding="utf-8-sig"))  # UTF-8 as saved; never the locale's codec
    except RepeatedFieldError as exc:  # row 1489
        _say("VERIFIED       : False")
        _say("ISSUES:")
        for line in console_wrap(str(exc), first="  - ", rest="    "):
            _say(line)
        _say(result_line(1, "NOT VERIFIED"))
        return 1
    except (OSError, ValueError, RecursionError) as exc:  # ValueError: JSONDecodeError, UnicodeDecodeError, >4300-digit ints
        # A file cut mid-record is not JSON at all: refused by name, never a traceback.
        _say("VERIFIED       : False")
        _say("ISSUES:")
        for line in console_wrap(f"not a readable custody bundle ({type(exc).__name__}: {exc}); a file cut mid-record "
                                 "reads like this", first="  - ", rest="    "):
            _say(line)
        _say(result_line(1, "NOT VERIFIED"))
        return 1
    if not isinstance(bundle, dict):
        bundle = {"entries": bundle}
    report = verify_export_report(
        bundle, require_signer="--pin" in flags, accept_unendorsed_rotation="--accept-unendorsed-rotation" in flags
    )
    ok, issues = report["verified"], report["issues"]

    raw_signer = bundle.get("signer")
    signer: dict = raw_signer if isinstance(raw_signer, dict) else {}
    # From the signed head when there is one (row 46): the bundle's top-level copies are not signed.
    raw_head = bundle.get("head")
    shown: dict = raw_head if isinstance(raw_head, dict) else bundle
    # row 1214 (round 6 security reads): each bundle value alone at the end of its own line, cut so label and value
    # fit 79 columns; a key is shown whole only when it is hex (compared by eye; hex cannot spell a verdict)
    _say(f"log_version    : {console_field(shown.get('log_version'), limit=62, whole_hex=False)}")
    _say(f"item_id        : {console_field(shown.get('item_id'), limit=62, whole_hex=False)}")
    _say(f"entry_count    : {console_field(shown.get('entry_count'), limit=62, whole_hex=False)}")
    _say(f"signer ed25519 : {console_field(signer.get('ed25519_pub'), limit=62)}")
    # row 1228: the signer block is not signed, and nothing compares its ml_dsa_variant with anything. The variant
    # shown as the signer's is the head signature's own (the one its check used); the bundle's named variant is shown
    # only as unsigned text, when there is no ML-DSA key or when it differs from the signature's
    has_ml_key = isinstance(signer.get("ml_dsa_pub"), str) and bool(signer.get("ml_dsa_pub"))
    # read from the raw bundle whatever the verdict was, so every shape is taken apart by hand: never a traceback
    raw_head_sig = bundle.get("head_signature")
    raw_ml = raw_head_sig.get("ml_dsa") if isinstance(raw_head_sig, dict) and raw_head_sig.get("algorithm") == "hybrid" \
        else None
    signed_variant = raw_ml.get("variant") if has_ml_key and isinstance(raw_ml, dict) else None
    if not isinstance(signed_variant, str):
        signed_variant = None
    named = signer.get("ml_dsa_variant")
    if not has_ml_key:
        _say("signer ml-dsa  : none (no ML-DSA key in this bundle, so nothing checked it)")
    elif signed_variant is None:
        _say("signer ml-dsa  : none (the head signature has no ML-DSA half)")
    else:
        _say(f"signer ml-dsa  : {console_field(signed_variant, limit=62, whole_hex=False)}")
    if named is not None and named != signed_variant:
        _say(f"  unsigned text: {console_field(named, limit=62, whole_hex=False)}")
    _say(f"  ml-dsa key   : {console_field(signer.get('ml_dsa_pub'), limit=62)}")
    # row 1227 (security read): these lines are what the bundle carries; only a pass checks them against its head
    _say("signer checked : " + ("yes (the keys above; lines marked unsigned text are not)" if ok else "no (the check failed: lines above are the bundle's word)"))
    if ok:  # what a "verified" covers, said only beside one
        # row 1227: a line that may quote the bundle is wrapped by this script, every continuation indented, so no
        # row of the bundle's text starts at column 0 where it could read as a verdict
        for line in console_wrap(scope_note(bundle, report["notes"]), first="scope          : ", rest=" " * 17):
            _say(line)
        for n in report["notes"]:
            for line in console_wrap(n, first="key rotation   : ", rest=" " * 17):
                _say(line)
        # R714: an old-format bundle is never reported as equal to a new one.
        for line in console_wrap(report["format_note"] or "the signed head commits to every entry hash",
                                 first="format         : ", rest=" " * 17):
            _say(line)
    unendorsed = ok and report["accepted_unendorsed"]
    verdict = (f"{ok}" + (" (old format: weaker guarantee)" if ok and report["format_note"] else "")
               + (f" -- UNENDORSED KEY CHANGE ACCEPTED: {ACCEPTED_UNENDORSED_NOTE}" if unendorsed else ""))
    for line in console_wrap(verdict, first="VERIFIED       : ", rest=" " * 17):
        _say(line)
    if issues:
        _say("ISSUES:")
        for i in issues:
            for line in console_wrap(i, first="  - ", rest="    "):
                _say(line)
    if not ok:
        code, meaning = 1, "NOT VERIFIED"
    elif unendorsed:
        # R716: never a plain "verified" when an unendorsed key change was accepted
        code, meaning = 4, "verified, unendorsed key change accepted"  # fits one 79-column row
    elif report["format_note"]:
        code, meaning = 3, "verified, older and weaker bundle format"  # R714: never the same answer
    else:
        code, meaning = 0, "VERIFIED"
    # row 1227 (coordinator ruling): the verdict again, last, from the exit code alone: no bundle text is on this line
    _say(result_line(code, meaning))
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
