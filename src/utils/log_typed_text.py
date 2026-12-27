"""Row 1241 (R1112): what a log line keeps of text a person typed or chose, never the text itself.

Row 1237 took search text out of ``audit/api.log`` (``log_query_scrub.query_shape``). R1112 gives the other logs the same
treatment: a source search, a discovery topic, a group's name, a tag pattern, tags, a source's name and domain, metadata, a
tracked Wikipedia page's title and the words of an error raised over typed text are said by their length (or their count), and
a request body by how many fields it set. These helpers are the one way the modules named in
``tests/test_log_typed_text_row1241.py`` put such a value into a log line; that test fails when a log call there interpolates
anything else that is not a number, a boolean or an id.

Lines older versions wrote are rewritten when the server starts (``log_query_scrub``)."""

from __future__ import annotations

from typing import Any


def text_said(value: Any) -> str:
    """A typed value as a log line keeps it: ``length=N`` for text, ``n=K`` for a list of values, ``none`` when there is none.
    Never its words."""
    if value is None:
        return "none"
    if isinstance(value, str):
        return f"length={len(value)}"
    if isinstance(value, list | tuple | set | frozenset):
        return f"n={len(value)}"
    return f"length={len(str(value))}"


def body_said(body: Any) -> str:
    """A request body as a log line keeps it: how many fields it set, never their names (a metadata body's keys are typed too)
    or their values."""
    if isinstance(body, dict):
        return f"fields={len(body)}"
    if body is None:
        return "fields=0"
    dump = getattr(body, "model_dump", None)
    if callable(dump):
        try:
            return f"fields={len(dump(exclude_unset=True))}"
        except Exception:  # noqa: BLE001 - a model that cannot be dumped is said without its count
            return "fields=?"
    return "fields=?"


def error_said(exc: BaseException) -> str:
    """An error raised over typed text, as a log line keeps it: its class only (its words can quote the text)."""
    return type(exc).__name__
