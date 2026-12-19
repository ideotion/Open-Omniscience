#!/usr/bin/env python3
"""
Independent verifier for Open Omniscience evidence bundles.

Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Deliberately standalone: it depends only on `cryptography` and the small Merkle
helper -- NOT on the database or the running app -- so a third party (a court, an
editor, a collaborator) can confirm a bundle's integrity without trusting this
tool. Recomputes the Merkle root from the items and checks the Ed25519 signature.

Usage:
    python scripts/verify_evidence.py bundle.json
Exit code 0 = verified, 1 = failed.
"""

import json
import sys
from pathlib import Path

# Allow running from a checkout without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.reporting.console_text import console_field, console_safe  # noqa: E402
from src.reporting.evidence import verify_bundle  # noqa: E402

#: Row 1214: the most expanded terms printed from a bundle's reading (the rest are counted).
_READING_TERMS_SHOWN = 50

def _say(line: object, *, file=None) -> None:
    """Every line goes out through console_safe: a bundle's own text can never draw a second verdict (row 199)."""
    print(console_safe(line), file=file if file is not None else sys.stdout)


def main(argv: list[str]) -> int:
    # A bundle's own text is printed back; on a cp1252 console (Windows) a non-ASCII case name must not crash it.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    if len(argv) not in (2, 3):
        _say(
            "usage: python scripts/verify_evidence.py <bundle.json> [trusted_public_key_hex]",
            file=sys.stderr,
        )
        _say(
            "  Pass the signer's known public key to prove provenance (not just integrity).",
            file=sys.stderr,
        )
        return 2
    # The browser saves UTF-8; never the locale's codec (cp1252 on Windows broke non-ASCII bundles, row 198).
    bundle = json.loads(Path(argv[1]).read_text(encoding="utf-8-sig"))
    trusted = argv[2] if len(argv) == 3 else None
    try:
        ok, reason = verify_bundle(bundle, trusted_public_key=trusted)
    except (AttributeError, KeyError, TypeError, ValueError):
        ok, reason = False, "malformed bundle: not the shape this app exports"
    manifest = bundle.get("manifest", {}) if isinstance(bundle, dict) else {}
    manifest = manifest if isinstance(manifest, dict) else {}
    _say(f"bundle_version : {console_field(manifest.get('bundle_version'))}")
    _say(f"case_name      : {console_field(manifest.get('case_name'))}")
    _say(f"generated_at   : {console_field(manifest.get('generated_at'))}")
    _say(f"item_count     : {console_field(manifest.get('item_count'))}")
    _say(f"merkle_root    : {console_field(manifest.get('merkle_root'))}")
    # row 1135: a bundle made from a search says which search, how many it matched and that all are in it; that is
    # the signer's statement, checked against the items, not proof of what the signer's library held
    scope = manifest.get("scope")
    if scope is not None and not isinstance(scope, dict):
        _say("scope          : present but malformed (the check below fails it)")
    elif isinstance(scope, dict):
        _say(f"scope          : query {console_field(scope.get('query'), whole_hex=False)}, {console_field(scope.get('match_count'))} "
             f"matched, complete={console_field(scope.get('complete'))} (as stated by the signer)")
        # row 1214: how the signer's Search read the query (cross-language expansion and the forms it added)
        reading = scope.get("reading")
        if isinstance(reading, dict):
            _say(f"reading        : cross-language expansion {'on' if reading.get('expand') is True else 'off'}, "
                 f"exact={console_field(reading.get('exact'))}, near={console_field(reading.get('near'))} "
                 "(as stated by the signer)")
            # a bundle is untrusted input: a malformed list is said so, never a traceback before the verdict, and a
            # long one is cut on screen with the number left out
            terms = reading.get("expanded_terms")
            if terms is not None and not isinstance(terms, list):
                _say("  expanded     : present but malformed (not a list)")
            else:
                shown = [t for t in (terms or []) if isinstance(t, dict)]
                for t in shown[:_READING_TERMS_SHOWN]:
                    langs = t.get("languages")
                    _say(f"  expanded     : {console_field(t.get('term'), whole_hex=False)} -> "
                         + (console_field(langs, whole_hex=False) if isinstance(langs, dict) else "languages malformed"))
                if len(shown) > _READING_TERMS_SHOWN:
                    _say(f"  expanded     : ... and {len(shown) - _READING_TERMS_SHOWN} more term(s), not shown")
        elif reading is not None:
            _say("reading        : present but not an object (not checked)")
        else:
            _say("reading        : not recorded (made before 0.7.0's row 1214: the query was read literally, "
                 "without the forms in other languages Search adds)")
    else:
        _say("scope          : not recorded (an explicit selection, or a bundle made before 0.7: a search bundle "
             "made then held at most the 20,000 most relevant matches)")
    # row 1178: a bundle made from a list of ids or a dossier says how many articles it left out and why
    left_out = manifest.get("left_out")
    well_formed = (isinstance(left_out, dict) and set(left_out) == {"quarantined", "source_being_deleted"}
                   and all(type(v) is int and v >= 0 for v in left_out.values()))
    if "left_out" in manifest and not well_formed:
        _say("left_out       : present but malformed (the check below fails it)")
    elif well_formed:
        _say(f"left_out       : {console_field(left_out.get('quarantined'))} set aside (quarantined), "
             f"{console_field(left_out.get('source_being_deleted'))} from a source being deleted (as stated by the signer)")
    _say(f"public_key     : {console_field(bundle.get('public_key') if isinstance(bundle, dict) else None)}")
    _say(f"VERIFIED       : {ok}  ({reason})")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
