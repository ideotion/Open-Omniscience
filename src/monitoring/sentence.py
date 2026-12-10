"""A sentence and its values, kept apart (row 850).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. A run journal's writers handed over one finished sentence, so the mask that reduces it for the Diagnostics zip
(``src.monitoring.vocab_mask``) had to guess which words the app wrote and which came from a label, a folder, a file or a
source. A value that happens to be an app word, and that no label holds, passed as that word. Here the writer says which
characters are values, and the mask masks them without reading them.

HOW A WRITER SAYS IT. ``said("no room in {target}: {needed} needed", target=folder, needed=judged(human_bytes(n)))`` renders
exactly what the f-string rendered, and the result is a ``str`` (every reader, the user's own journal included, sees the same
text as before) that also carries ``values``: the ``(start, end)`` of each value in it. Every value is one, WHATEVER IT HOLDS,
with three stated exceptions that the mask judges by its own rules as it did before, never keeps unread:

* a number (``int``, ``float``), ``True``, ``False`` and ``None``: the app's own figures (the mask's number rule still caps them);
* :func:`judged`: a text the app did not write and has no better name for (an operating system's error, a thread's name, a
  figure with its unit, a constant of the source). Judging is what the mask did to the whole sentence before this row;
* another sentence handed in whole (``{failure}``): its own values stay values at their new place.

WHERE IT TRAVELS. The positions are positions in THIS text. Anything that makes another text out of it (a cut, a ``+``, an
f-string, ``str()``, JSON) gives a plain ``str`` back with no positions, which the mask reads as it read every text before
this row: nothing is ever kept because a position went missing. :func:`within` finds a sentence again inside a text made
from it (``secret_scrub.record_text``: an exception's words after the passphrase scrub, for ``raise MergeError(said(...))``),
and the run journal writes the positions beside the text (``msg`` and ``msg_values``), so the text on disk is the text as
it was.

It never raises: a template and values that do not fit give the text ``str.format`` would not, with ALL of it a value.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

Spans = tuple[tuple[int, int], ...]

#: A template's pieces: ``{{``, ``}}``, or one field ``{name}``, ``{name!r}``, ``{name:spec}`` (a plain name, no attribute, no
#: index, no field inside a spec: a writer names every value it hands over).
FIELD = re.compile(r"\{\{|\}\}|\{([A-Za-z_][A-Za-z0-9_]*)(?:!([rsa]))?(?::([^{}]*))?\}")

#: What a text may carry at most; a list past it is not read (the mask then reads the text as it always did).
MAX_VALUES = 256


class Sentence(str):
    """A finished text that knows where its values are (``values``: sorted ``(start, end)`` pairs, never overlapping).
    Made by :func:`sentence_with`; a bare ``Sentence(text)`` has none."""

    values: Spans = ()


def sentence_with(text: str, values: object = ()) -> Sentence:
    """``text`` as a :class:`Sentence` whose values stand at ``values`` (checked: :func:`checked_spans`)."""
    made = Sentence(text)
    if isinstance(values, list | tuple) and len(values) > MAX_VALUES:
        # More values than a text may carry (a list of hundreds of names): one value from the first to the last, so
        # none is lost and what stands between them goes with them.
        values = ((min(a for a, _b in values), max(b for _a, b in values)),)
    made.values = checked_spans(values, len(made))
    return made


class Judged:
    """A value the mask reads by its own rules (:func:`judged`)."""

    __slots__ = ("value",)

    def __init__(self, value: object) -> None:
        self.value = value


def judged(value: object) -> Judged:
    """Mark ``value`` as a text the mask judges word by word, as it judged the whole sentence before row 850: an operating
    system's error, a thread's name (kept only when the source gives a thread that name), a size with its unit, a constant
    of the source. Never for a label, a folder, a file, a host or anything a user or a source named."""
    return Judged(value)


def checked_spans(values: object, length: int) -> Spans:
    """``values`` as sorted, merged ``(start, end)`` pairs inside ``0..length``; ``()`` for anything that is not a list of at
    most :data:`MAX_VALUES` pairs of whole numbers (a journal line is read from disk: its positions are checked like its
    text). A pair that reaches outside the text is cut to it, an empty one is dropped."""
    if not isinstance(values, list | tuple) or len(values) > MAX_VALUES:
        return ()
    pairs: list[tuple[int, int]] = []
    for pair in values:
        if not isinstance(pair, list | tuple) or len(pair) != 2:
            return ()
        a, b = pair
        if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, int) or not isinstance(b, int):
            return ()
        a, b = max(0, a), min(length, b)
        if a < b:
            pairs.append((a, b))
    pairs.sort()
    merged: list[tuple[int, int]] = []
    for a, b in pairs:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return tuple(merged)


def _converted(value: object, conversion: str | None) -> object:
    if conversion == "r":
        return repr(value)
    if conversion == "s":
        return str(value)
    if conversion == "a":
        return ascii(value)
    return value


def said(template: str, /, **values: object) -> Sentence:
    """``template`` filled like ``template.format(**values)`` (``{name}``, ``{name!r}``, ``{name:,}``), as a
    :class:`Sentence` that knows where each value landed. See the module's text for what counts as a value."""
    try:
        parts: list[str] = []
        spans: list[tuple[int, int]] = []
        at = 0
        read = 0
        for field in (*FIELD.finditer(template), None):
            literal = template[read:field.start()] if field is not None else template[read:]
            if "{" in literal or "}" in literal:
                raise ValueError("a brace that is not a field")
            parts.append(literal)
            at += len(literal)
            if field is None:
                break
            read = field.end()
            name, conversion, spec = field.group(1), field.group(2), field.group(3)
            if name is None:  # "{{" or "}}": one brace
                parts.append(field.group(0)[0])
                at += 1
                continue
            value = values[name]
            own = isinstance(value, Judged) or value is None or isinstance(value, bool | int | float)
            if isinstance(value, Judged):
                value = value.value
            if isinstance(value, Sentence) and not conversion and not spec:
                spans.extend((at + a, at + b) for a, b in value.values)
                text = str.__str__(value)
            else:
                text = format(_converted(value, conversion), spec or "")
                if not own:
                    spans.append((at, at + len(text)))
            parts.append(text)
            at += len(text)
        return sentence_with("".join(parts), tuple(spans))
    except Exception:  # noqa: BLE001 - a sentence is written while something else is being reported: it never raises
        try:
            text = f"{template} {sorted(values)}"
        except Exception:  # noqa: BLE001
            text = "a sentence that could not be written"
        return sentence_with(text, ((0, len(text)),))


def joined(separator: str, items: Iterable[object]) -> Sentence:
    """``separator.join(items)`` for a list a sentence names (``{refused}``): an item that is a :class:`Sentence` keeps its
    own values at their new place, any other item is a value whole, and the separator is the app's. Never raises."""
    try:
        parts: list[str] = []
        spans: list[tuple[int, int]] = []
        at = 0
        for n, item in enumerate(items):
            if n:
                parts.append(separator)
                at += len(separator)
            if isinstance(item, Sentence):
                text = str.__str__(item)
                spans.extend((at + a, at + b) for a, b in item.values)
            else:
                text = str(item)
                spans.append((at, at + len(text)))
            parts.append(text)
            at += len(text)
        return sentence_with("".join(parts), tuple(spans))
    except Exception:  # noqa: BLE001 - see said()
        text = "a list that could not be written"
        return sentence_with(text, ((0, len(text)),))


def within(text: str, sentence: object) -> str:
    """``text`` as a :class:`Sentence` when ``sentence`` is one and stands in ``text`` unchanged, exactly once (an exception's
    words after the scrub, behind its class name or before its notes); otherwise ``text`` as it is. A text the scrub
    rewrote, or a cut one, no longer holds the sentence and stays a plain text."""
    if not isinstance(sentence, Sentence) or not sentence.values or isinstance(text, Sentence):
        return text
    inner = str.__str__(sentence)
    at = text.find(inner)
    if at < 0 or text.find(inner, at + 1) >= 0:
        return text
    return sentence_with(text, tuple((at + a, at + b) for a, b in sentence.values))


def spans_of(text: object) -> list[list[int]] | None:
    """What a record writes beside a text: its values' positions as lists (JSON), or ``None`` when it carries none."""
    if isinstance(text, Sentence) and text.values:
        return [[a, b] for a, b in text.values]
    return None
