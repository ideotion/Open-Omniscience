"""Read a JSON document that a signature is checked over, and refuse one that gives a field twice.

JSON lets an object give the same field twice and does not say which one counts, and a signature here is checked over
what was READ, so such a document is refused: its content must be the same for every reader. No file this app writes gives
a field twice (``json.dumps`` of a dict cannot), so nothing genuine is refused.

Kept import-light (standard library only): the backup scan and the command-line verifiers use it.
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
from typing import Any

#: The reason shown for such a file. It names no field: the field's name is the file's own text.
REPEATED_FIELD = (
    "the file gives the same field twice, so two programs could read different content in it; it is refused, whatever "
    "its signature says"
)


class RepeatedFieldError(ValueError):
    """A JSON object gives the same field twice, at any depth. A ``ValueError``, as a document that is not JSON is."""

    def __init__(self) -> None:
        super().__init__(REPEATED_FIELD)


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise RepeatedFieldError
    return out


def loads_unique(text: str | bytes | bytearray) -> Any:
    """``json.loads``, except that a field given twice in one object raises :class:`RepeatedFieldError`. Fields are
    compared as read, so one spelled with an escape (``\\u0061`` for ``a``) is the same field."""
    return json.loads(text, object_pairs_hook=_once)


def gives_a_field_twice(*objects: Any) -> bool:
    """Whether one of ``objects`` gives a field in two letter cases (``manifest`` and ``Manifest``), which a reader that
    ignores case takes for one field. For the parts of a signed file that its signature does NOT cover, whose field names
    are the app's own: never for signed or free-form content, where two such names are two genuine fields."""
    return any(isinstance(o, dict) and len({str(k).casefold() for k in o}) != len(o) for o in objects)


__all__ = ["REPEATED_FIELD", "RepeatedFieldError", "gives_a_field_twice", "loads_unique"]
