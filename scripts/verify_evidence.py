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

import sys
from pathlib import Path

# Allow running from a checkout without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.reporting.console_text import (  # noqa: E402
    console_field,
    console_safe,
    console_wrap,
    result_line,
    use_stream,
)
from src.reporting.evidence import verify_bundle  # noqa: E402
from src.utils.unique_json import RepeatedFieldError, loads_unique  # noqa: E402

#: Row 1214: a value printed alone after a 17-column label is cut to this many terminal columns (wide characters count
#: 2), so a line of label and value fits 79 columns: no bundle text can begin a row of an 80-column terminal.
_VALUE_MAX = 62


def _value(value: object) -> str:
    """A bundle value that is not a key or a hash, for the end of its own line (see the scope block)."""
    return console_field(value, limit=_VALUE_MAX, whole_hex=False)


def _key(value: object) -> str:
    """A key or a hash: shown whole when it is hex (compared by eye; hex cannot spell a verdict), else cut like a value."""
    return console_field(value, limit=_VALUE_MAX)

#: Row 1214: the most expanded terms printed from a bundle's reading (the rest are counted).
_READING_TERMS_SHOWN = 50
#: Row 1223: the most filters printed from a bundle's scope (a bundle this app signs states at most 19).
_FILTERS_SHOWN = 30

#: Row 1525: the most "read apart" lines printed (this app writes at most three).
_READ_APART_SHOWN = 10

def _say(line: object, *, file=None) -> None:
    """Every line goes out through console_safe: a bundle's own text can never draw a second verdict (row 199)."""
    print(console_safe(line), file=file if file is not None else sys.stdout)


def _say_filters(filters: object) -> None:
    """The filters the signer states (row 1223: a search's; row 1335: a listed set's), each alone on its own line."""
    if isinstance(filters, dict):
        names = list(filters)[:_FILTERS_SHOWN]
        for k in names:
            _say(f"  filter       : {_value(k)}")
            _say(f"    value      : {_value(filters[k])}")
        if len(filters) > _FILTERS_SHOWN:
            _say(f"  filter       : ... and {len(filters) - _FILTERS_SHOWN} more, not shown")
    elif filters is not None:
        _say("  filters      : present but not an object (not checked)")
    else:
        for line in console_wrap("none stated (the search alone, or a bundle made before 0.7.0's row 1223)",
                                 first="  filters      : ", rest=" " * 17):
            _say(line)


def main(argv: list[str]) -> int:
    # A bundle's own text is printed back; on a cp1252 console (Windows) a non-ASCII case name must not crash it.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    use_stream(sys.stdout)  # row 1214: measure what this console will really print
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
    try:
        bundle = loads_unique(Path(argv[1]).read_text(encoding="utf-8-sig"))
    except RepeatedFieldError as exc:  # row 1489
        _say("VERIFIED       : False")
        for line in console_wrap(str(exc), first="  - ", rest="    "):
            _say(line)
        _say(result_line(1, "NOT VERIFIED"))
        return 1
    except (OSError, ValueError, RecursionError) as exc:  # ValueError: JSONDecodeError, UnicodeDecodeError, big ints
        # row 1227 (security read): an unreadable file is refused by name and ends with the RESULT line, never a traceback
        _say("VERIFIED       : False")
        for line in console_wrap(f"not a readable evidence bundle ({type(exc).__name__})", first="  - ", rest="    "):
            _say(line)
        _say(result_line(1, "NOT VERIFIED"))
        return 1
    trusted = argv[2] if len(argv) == 3 else None
    try:
        ok, reason = verify_bundle(bundle, trusted_public_key=trusted)
    except (AttributeError, KeyError, TypeError, ValueError):
        ok, reason = False, "malformed bundle: not the shape this app exports"
    manifest = bundle.get("manifest", {}) if isinstance(bundle, dict) else {}
    manifest = manifest if isinstance(manifest, dict) else {}
    _say(f"bundle_version : {_value(manifest.get('bundle_version'))}")
    _say(f"case_name      : {_value(manifest.get('case_name'))}")
    _say(f"generated_at   : {_value(manifest.get('generated_at'))}")
    _say(f"item_count     : {_value(manifest.get('item_count'))}")
    _say(f"merkle_root    : {_key(manifest.get('merkle_root'))}")
    # row 1135: a bundle made from a search says which search, how many it matched and that all are in it; that is
    # the signer's statement, checked against the items, not proof of what the signer's library held
    scope = manifest.get("scope")
    if scope is not None and not isinstance(scope, dict):
        _say("scope          : present but malformed (the check below fails it)")
    elif isinstance(scope, dict):
        # row 1214 (security reads): each value the bundle supplies sits ALONE at the end of its own line, cut so that
        # label and value fit 79 columns, so no bundle text can begin a visual row of its own (only this script's fixed
        # "... (+N more" note can wrap); none of these is a key or a hash, so none is shown whole for being hex
        for line in console_wrap("stated by the signer (checked against the items below, not proof of the library)",
                                 first="scope          : ", rest=" " * 17):
            _say(line)
        _say(f"  query        : {_value(scope.get('query'))}")
        _say(f"  matched      : {_value(scope.get('match_count'))}")
        _say(f"  complete     : {_value(scope.get('complete'))}")
        # row 1223 (R1091): the filters the signer says narrowed the search, each alone at the end of its own line
        _say_filters(scope.get("filters"))
        # row 1214: how the signer's Search read the query (cross-language expansion and the forms it added)
        reading = scope.get("reading")
        if isinstance(reading, dict):
            _say(f"reading        : cross-language expansion {'on' if reading.get('expand') is True else 'off'} "
                 "(as stated by the signer)")
            _say(f"  exact        : {_value(reading.get('exact'))}")
            # row 1257: the default distance, then each distance a NEAR group in the query names for itself; row 1256: the
            # parts expansion never widens. Bundle text like the rest: one value a line, cut
            _say(f"  near default : {_value(reading.get('near'))}")
            if "near_in_query" in reading:
                _say(f"  near named   : {_value(reading.get('near_in_query'))}")
            if "not_widened" in reading:
                parts = reading.get("not_widened")
                for kind, label in (("phrases", "typed phrase"), ("prefixes", "typed prefix"),
                                    ("near_groups", "typed NEAR  "), ("field_filters", "typed filter")):
                    if not isinstance(parts, dict):
                        _say("  as typed     : present but malformed (not an object)")
                        break
                    if parts.get(kind):
                        _say(f"  {label} : {_value(parts.get(kind))}")
            # a bundle is untrusted input: a malformed list is said so, never a traceback before the verdict, and a
            # long one is cut on screen with the number left out
            terms = reading.get("expanded_terms")
            if terms is not None and not isinstance(terms, list):
                _say("  expanded     : present but malformed (not a list)")
            else:
                shown = [t for t in (terms or []) if isinstance(t, dict)]
                for t in shown[:_READING_TERMS_SHOWN]:
                    langs = t.get("languages")
                    _say(f"  expanded     : {_value(t.get('term'))}")
                    _say(f"    languages  : {_value(langs) if isinstance(langs, dict) else 'malformed'}")
                if len(shown) > _READING_TERMS_SHOWN:
                    _say(f"  expanded     : ... and {len(shown) - _READING_TERMS_SHOWN} more term(s), not shown")
        elif reading is not None:
            _say("reading        : present but not an object (not checked)")
        else:
            for line in console_wrap("not recorded (made before 0.7.0's row 1214: the query was read literally, "
                                     "without the forms in other languages Search adds)",
                                     first="reading        : ", rest=" " * 17):
                _say(line)
    else:
        for line in console_wrap("not recorded (an explicit selection, or a bundle made before 0.7: a search bundle "
                                 "made then held at most the 20,000 most relevant matches)",
                                 first="scope          : ", rest=" " * 17):
            _say(line)
    if "filters" in manifest:  # row 1335: a listed set the "Show" choice narrowed
        _say("listed set     : narrowed before signing, as stated by the signer")
        _say_filters(manifest["filters"])
    # row 1525: when the signer's library was read, and what beside it; bundle text, so one value a line, cut
    read = manifest.get("library_read")
    if isinstance(read, dict):
        _say("library read   : one state of it, as stated by the signer" if read.get("one_state") is True
             else "library read   : not stated to be of one state")
        _say(f"  at           : {_value(read.get('library_as_of'))}")
        _say(f"  within (s)   : {_value(read['library_as_of_within_s'])}" if "library_as_of_within_s" in read
             else "  within       : not stated")
        apart = read.get("read_separately")
        if apart is not None and not isinstance(apart, list):
            _say("  read apart   : present but malformed (not a list)")
        for part in (apart if isinstance(apart, list) else [])[:_READ_APART_SHOWN]:
            _say(f"  read apart   : {_value(part)}")
        if isinstance(apart, list) and len(apart) > _READ_APART_SHOWN:
            _say(f"  read apart   : ... and {len(apart) - _READ_APART_SHOWN} more, not shown")
    elif "library_read" in manifest:
        _say("library read   : present but malformed (not an object; not checked)")
    # row 1178: a bundle made from a list of ids or a dossier says how many articles it left out and why
    left_out = manifest.get("left_out")
    well_formed = (isinstance(left_out, dict) and set(left_out) == {"quarantined", "source_being_deleted"}
                   and all(type(v) is int and v >= 0 for v in left_out.values()))
    if "left_out" in manifest and not well_formed:
        _say("left_out       : present but malformed (the check below fails it)")
    elif well_formed:
        # row 1227 (final read): a count is bounded like any other value (a whole number is all hex digits, so the
        # default would show a 4,000-digit one whole), and the line wraps with an indented rest
        counts = (f"{console_field(left_out.get('quarantined'), 24, whole_hex=False)} set aside (quarantined), "
                  f"{console_field(left_out.get('source_being_deleted'), 24, whole_hex=False)} from a source being "
                  "deleted (as stated by the signer)")
        for line in console_wrap(counts, first="left_out       : ", rest=" " * 17):
            _say(line)
    _say(f"public_key     : {_key(bundle.get('public_key') if isinstance(bundle, dict) else None)}")
    for line in console_wrap(f"{ok}  ({reason})", first="VERIFIED       : ", rest=" " * 17):
        _say(line)
    # row 1227 (coordinator ruling): the verdict again, last, from the exit code alone: no bundle text is on this line
    _say(result_line(0 if ok else 1, "VERIFIED" if ok else "NOT VERIFIED"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
