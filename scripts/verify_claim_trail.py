#!/usr/bin/env python3
"""
Independent verifier for a Claim Workspace trail bundle (the ZIP of step 6).

Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Needs no database and no network: it opens the ZIP, checks every member against the
SHA-256 the manifest lists (and that nothing was added or removed), recomputes the
Merkle root, and verifies the custody signature over the manifest.

Usage:
    python scripts/verify_claim_trail.py trail.zip [signer_ed25519_public_key_hex]

Pass the signer's public key, as the sender gave it to you some other way, to prove WHO
made the bundle; without it the check proves only that the file is unchanged since the
key it carries signed it. Exit code 0 = verified, 1 = failed, 2 = usage.
"""

import sys
from pathlib import Path

# Allow running from a checkout without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.analytics.claim_bundle import verify_trail_bundle  # noqa: E402
from src.reporting.console_text import (  # noqa: E402
    console_field,
    console_safe,
    console_wrap,
    result_line,
    use_stream,
)

#: Row 1227: every label is 18 columns, so a value cut to 61 (the cut note included) keeps its line within 79; a key
#: made only of hex digits is shown whole, as in the other verifiers.
_LIMIT = 61
_REST = " " * 18


def _say(line: object, *, file=None) -> None:
    """Row 1227: every line goes out through console_safe, so text from the bundle (a member's name, a schema, a key,
    a signature's reason) can never break a line and draw a verdict of its own."""
    print(console_safe(line), file=file if file is not None else sys.stdout)


def _field(value: object) -> str:
    return console_field(value, limit=_LIMIT, whole_hex=False)


def _key(value: object) -> str:
    """A key is shown whole when it is hex (compared by eye with a known key, pasted back as the pin; hex cannot
    spell a verdict), cut like any other field otherwise."""
    return console_field(value, limit=_LIMIT)


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    use_stream(sys.stdout)  # measure what this console will really print (row 1214)
    if len(argv) not in (2, 3):
        _say("usage: python scripts/verify_claim_trail.py <trail.zip> [signer_ed25519_pub_hex]", file=sys.stderr)
        return 2
    try:
        data = Path(argv[1]).read_bytes()
    except OSError as exc:
        _say("VERIFIED        : False")
        for line in console_wrap(f"the file cannot be read ({type(exc).__name__})", first="PROBLEM         : ",
                                 rest=_REST):
            _say(line)
        _say(result_line(1, "NOT VERIFIED", label=16))
        return 1
    pinned = None
    if len(argv) == 3:
        pinned = {"ed25519_pub": argv[2]}
    res = verify_trail_bundle(data, pinned=pinned)
    raw_ident = res.get("identity")
    ident: dict = raw_ident if isinstance(raw_ident, dict) else {}
    raw_signed = res.get("signed_with")
    signed: dict = raw_signed if isinstance(raw_signed, dict) else {}
    _say(f"members checked : {_field(res.get('members'))}")
    # row 1228: the signer shown is the key the signature itself carries (the one the check used); SIGNATURE.json's
    # "identity" block is unsigned, so where it says something else it is shown only as unsigned text
    _say(f"signer ed25519  : {_key(signed.get('ed25519_pub')) if signed.get('ed25519_pub') else 'none'}")
    if ident.get("ed25519_pub") is not None and ident.get("ed25519_pub") != signed.get("ed25519_pub"):
        _say(f"  unsigned text : {_key(ident.get('ed25519_pub'))}")
    variant = signed.get("ml_dsa_variant")
    _say(f"signer ml-dsa   : {_field(variant) if variant else 'none (the signature has no ML-DSA half)'}")
    if ident.get("ml_dsa_variant") is not None and ident.get("ml_dsa_variant") != variant:
        _say(f"  unsigned text : {_field(ident.get('ml_dsa_variant'))}")
    ok = res.get("verified") is True
    # row 1227 (security read): the signer lines show what the signature carries; only a pass checks them
    _say("signer checked  : " + ("yes (the keys above; lines marked unsigned text are not)" if ok else "no (the check failed: lines above are the bundle's word)"))
    _say(f"key checked     : {_field(res.get('key_checked'))}")
    for line in console_wrap(res.get("signature"), first="signature       : ", rest=_REST):
        _say(line)
    for issue in res.get("issues") or []:
        for line in console_wrap(issue, first="PROBLEM         : ", rest=_REST):
            _say(line)
    for note in res.get("notes") or []:  # what a passing check does not vouch for
        for line in console_wrap(note, first="NOTE            : ", rest=_REST):
            _say(line)
    _say(f"VERIFIED        : {ok}")
    # row 1227 (coordinator ruling): the verdict again, last, from the exit code alone: no bundle text is on this line
    _say(result_line(0 if ok else 1, "VERIFIED" if ok else "NOT VERIFIED", label=16))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
