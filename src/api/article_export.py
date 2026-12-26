"""
The article export, made and sent piece by piece (row 1356).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The export used to hold every matching article, text included, and then the whole file beside them, before it sent a byte: on a
large library that is more memory than the computer has. Now only the ids are held (eight bytes each), in the file's order. The
rows are read :data:`PIECE_ROWS` at a time, each from the file that holds it, and written out before the next ones are read.
Nothing is put on disk on the way: an encrypted library must not leave a readable copy of itself behind.

The first piece is made before the answer starts, so a refusal is still an ordinary error. A failure after that can no longer
change the status, so the answer is CUT (:class:`~src.api.export_slots.MadeInPieces`): the browser sees a download that failed,
never a shorter file that looks whole.
"""

from __future__ import annotations

import csv
import io
import json
from array import array
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from fastapi import HTTPException

#: Articles read and written at a time.
PIECE_ROWS = 100

#: Said when a part of the library that was searched a moment ago can no longer be read.
PART_NOT_READ = "A part of your library could not be read, so the export was not made. Try again."


def rows_in_pieces(
    session: Any, ids: Sequence[int], where: dict[int, int], load: Callable[[Any, list[int]], list],
    check: Callable[[], None],
) -> Iterator[list]:
    """The articles of ``ids``, in that order, :data:`PIECE_ROWS` at a time. ``where`` names the segment file of the ids a
    segment holds; ``load`` reads the others from the main file. An article deleted since the ids were read is left out; a
    segment file that cannot be read ends the export (its articles would be missing without a word)."""
    from src.database import segment_search as ss

    for at in range(0, len(ids), PIECE_ROWS):
        check()
        part = list(ids[at : at + PIECE_ROWS])
        by_seg: dict[int, list[int]] = {}
        for i in part:
            if i in where:
                by_seg.setdefault(where[i], []).append(i)
        held: dict[int, Any] = {}
        if by_seg:
            segs = ss.active()
            if segs is None:
                raise HTTPException(status_code=503, detail=PART_NOT_READ)
            held, missed = ss.load_rows(session, segs, by_seg)
            if missed:
                raise HTTPException(status_code=503, detail=PART_NOT_READ)
        # A chosen set may name an article twice, and the file keeps the repeat: one read for both.
        for a in load(session, list(dict.fromkeys(i for i in part if i not in where))):
            held[a.id] = a
        yield [held[i] for i in part if i in held]


def csv_pieces(rows: Iterator[list], header: list[str], line: Callable[[Any], list]) -> Iterator[bytes]:
    """A CSV file: ``header``, then ``line(article)`` for each. The header goes out with the first articles."""
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(header)
    for some in rows:
        writer.writerows(line(a) for a in some)
        yield stream.getvalue().encode("utf-8")
        stream.seek(0)
        stream.truncate()
    left = stream.getvalue()
    if left:  # no article at all: the header alone
        yield left.encode("utf-8")


def _json(value: Any) -> bytes:
    """As ``JSONResponse`` writes it."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def json_pieces(rows: Iterator[list], head: dict, item: Callable[[Any], dict], tail: dict) -> Iterator[bytes]:
    """``head``, the articles as ``"articles"``, then ``"count"`` and ``tail``, as one JSON object. ``count`` comes after the
    articles because it is the number written: an article deleted meanwhile is in neither."""
    out = _json(head)[:-1] + b',"articles":['
    n = 0
    for some in rows:
        body = b",".join(_json(item(a)) for a in some)
        if body:
            out += (b"," if n else b"") + body
        n += len(some)
        if out:
            yield out
        out = b""
    yield out + b"]," + _json({"count": n, **tail})[1:]


def compact(ids: Any) -> array:
    """``ids`` in eight bytes each."""
    return array("q", ids)
