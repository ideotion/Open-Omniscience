"""The one way the app reads XML that somebody else wrote: within limits.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``defusedxml`` refuses entities and outside files. This reader keeps those refusals and adds its own limits, whoever
wrote the file. No format read here comes near them (sitemaps, law texts, OpenStreetMap change files,
PubMed files, Wikipedia dumps): no attributes declared by the file itself, and the numbers below.

Two readers: :func:`safe_xml_root` gives the whole document, whose size the caller has already limited; :func:`safe_iterparse` reads a
stream and holds one record of it at a time. Each refusal is a ``ValueError``, as ``defusedxml``'s own are, and its text is short.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from typing import Any, Protocol

MAX_NAMESPACE = 200  # bytes of UTF-8; the addresses the known publishers use have fewer than 80
MAX_NAMES = 2000  # different element and attribute names, counted once each; the richest format read here has a few hundred
MAX_NAME = 1000  # characters of one name, its namespace address included
MAX_PREFIXES = 1000  # different namespace prefixes
MAX_DEPTH = 50_000  # elements one inside the other
#: Bytes of one tag, comment or declaration (the text between two tags is not one). Between half of this and this: the parser puts off
#: reading a long one again, so what it still holds can count for up to twice its length.
MAX_TAG = 1024 * 1024
MAX_RECORD = 16 * 1024 * 1024  # bytes of one record of a stream; a Wikipedia page's text is kept under 2 MiB, the rest is smaller
MAX_STREAM = 2 * 1024 * 1024 * 1024  # bytes of one stream, unpacked

_PIECE = 64 * 1024
_MESSAGE = 300


class Readable(Protocol):
    """All the stream reader asks of a source."""

    def read(self, size: int, /) -> bytes: ...


class _Names(dict):
    """The parser's own table of the names it has met, which refuses a long name and to grow past :data:`MAX_NAMES`. It is
    kept until the end of the file, whatever record a name came in."""

    def __setitem__(self, key: str, value: str) -> None:
        if len(key) > MAX_NAME:
            raise ValueError("the file has a name far longer than a real one")
        if len(self) >= MAX_NAMES:
            raise ValueError("the file has more different names than any real one")
        super().__setitem__(key, value)


def _no_declared_attributes(*_declaration: Any) -> None:
    raise ValueError("the file declares attributes of its own, which no real one does")


def _undefined_entity(name: str, is_parameter: bool) -> None:
    if not is_parameter:  # one of the declarations, which an outside file would define, is passed over
        raise ValueError(f"undefined entity &{name[:100]};") from None


class _Namespaces:
    """Told of each namespace a tag declares. The parser keeps every prefix until the end of the file."""

    def __init__(self) -> None:
        self._prefixes: set[str | None] = set()

    def __call__(self, prefix: str | None, uri: str | None) -> None:
        if uri and len(uri.encode("utf-8", "replace")) > MAX_NAMESPACE:
            raise ValueError("the file has a namespace address far longer than a real one")
        if prefix and len(prefix) > MAX_NAME:
            raise ValueError("the file has a name far longer than a real one")
        self._prefixes.add(prefix)
        if len(self._prefixes) > MAX_PREFIXES:
            raise ValueError("the file has more namespace prefixes than any real one")


def _reader(encoding: str | None = None, *, max_depth: int = MAX_DEPTH, max_elements: int | None = None) -> Any:
    from xml.etree.ElementTree import TreeBuilder  # noqa: S405 - builds the tree only; the parsing is defusedxml's

    from defusedxml.ElementTree import DefusedXMLParser

    class Tree(TreeBuilder):
        depth = seen = 0

        def start(self, tag: str, attrs: dict[str, str], /) -> Any:
            self.depth += 1
            self.seen += 1
            if self.depth > max_depth:
                raise ValueError("the file has more elements one inside the other than any real one")
            if max_elements is not None and self.seen > max_elements:
                raise ValueError("the file has more elements than any real one")
            return super().start(tag, attrs)

        def end(self, tag: str, /) -> Any:
            self.depth -= 1
            return super().end(tag)

    reader: Any = DefusedXMLParser(target=Tree(), encoding=encoding)
    reader.parser.AttlistDeclHandler = _no_declared_attributes
    reader.parser.StartNamespaceDeclHandler = _Namespaces()
    # Comments and processing instructions are never used here, so none is handed over.
    reader.parser.CommentHandler = None
    reader.parser.ProcessingInstructionHandler = None
    # The library's handler of all the rest reads the parser's pieces of a text, where a piece may begin anywhere. All it is for, an entity
    # the file never defines, has a handler of its own, told once of each.
    reader.parser.DefaultHandlerExpand = None
    reader.parser.SkippedEntityHandler = _undefined_entity
    reader._names = _Names()  # private to the standard library's parser: tests/test_xml_read.py fails if it is ever renamed
    return reader


class _Pieces:
    """``source``, handed to the parser piece by piece, with what the parser still holds measured before each one."""

    def __init__(self, source: Readable, parser: Any, *, record: int | None, stream: int | None) -> None:
        self._source, self._parser, self._record, self._stream = source, parser, record, stream
        self._given = 0  # bytes given to the parser
        self._freed = 0  # how many of them had been given when the last record was let go

    def let_go(self) -> None:
        self._freed = self._given

    def read(self, size: int = _PIECE) -> bytes:
        if self._given and self._given - self._parser.CurrentByteIndex > MAX_TAG:
            raise ValueError("the file has a tag far longer than a real one")
        if self._record is not None and self._given - self._freed > self._record:
            raise ValueError("the file has a record far larger than a real one")
        if self._stream is not None and self._given > self._stream:
            raise ValueError(f"the file unpacks to more than {self._stream} bytes")
        piece = self._source.read(size)
        self._given += len(piece)
        return piece


def _shortened(exc: Exception) -> Exception:
    """``exc`` without the file's own text at any length: a refused name can be as long as a tag."""
    if isinstance(exc, LookupError):  # named by the file, and no codec of Python's
        return ValueError("the file names an encoding that is not known")
    if isinstance(exc, SyntaxError):  # the parser's own error
        exc.msg = str(exc.msg)[:_MESSAGE]
    for key, value in vars(exc).items():
        if isinstance(value, str):
            setattr(exc, key, value[:_MESSAGE])
    return exc


def safe_xml_root(data: bytes | str, *, max_depth: int = MAX_DEPTH) -> Any:
    """The root element of ``data``, for a reader that walks at most ``max_depth`` levels. Raises what ``defusedxml``'s ``fromstring`` raises, and a ``ValueError`` past a limit."""
    from defusedxml.common import DefusedXmlException

    # A text is already decoded, so its own words about an encoding no longer hold: UTF-8 is what the parser is given.
    reader = _reader("utf-8" if isinstance(data, str) else None, max_depth=max_depth)
    if isinstance(data, str):
        data = data.encode("utf-8")
    pieces = _Pieces(io.BytesIO(data), reader.parser, record=None, stream=None)
    try:
        while piece := pieces.read():
            reader.feed(piece)
        return reader.close()
    except (SyntaxError, LookupError, DefusedXmlException) as exc:
        raise _shortened(exc) from None


def safe_iterparse(
    source: Readable, *, record_level: int, max_bytes: int = MAX_STREAM, max_elements: int | None = None
) -> Iterator[tuple[str, Any]]:
    """The ("start", element) and ("end", element) events of ``source``, as ``defusedxml``'s ``iterparse`` gives them.

    A record is an element ``record_level`` levels under the root, or fewer. Once its "end" event has been used (the caller asks for the
    next one) it is emptied and taken out of the tree, so what is held is one record: the caller keeps none of its elements.
    """
    from defusedxml.common import DefusedXmlException
    from defusedxml.ElementTree import iterparse

    reader = _reader(max_elements=max_elements)
    pieces = _Pieces(source, reader.parser, record=MAX_RECORD, stream=max_bytes)
    open_: list[Any] = []
    try:
        for event, el in iterparse(pieces, events=("start", "end"), parser=reader):
            if event == "start":
                open_.append(el)
                yield event, el
                continue
            open_.pop()
            yield event, el
            if 0 < len(open_) <= record_level:
                el.clear()
                open_[-1].remove(el)
                pieces.let_go()
    except (SyntaxError, LookupError, DefusedXmlException) as exc:
        raise _shortened(exc) from None
