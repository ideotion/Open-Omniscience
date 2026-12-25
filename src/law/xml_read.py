"""Read a publisher's XML, and refuse a file made to grow far past its own size.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``defusedxml`` refuses entities and outside files, but not two other ways for a small file to fill the memory (both measured 2026-12-25,
and no count of the tags shows either): attributes its DOCTYPE declares, which the parser adds to every element of that name (an archive
of 4 KB took 88 s and 10 GB), and a namespace address, which the parser copies into every tag name that uses it (6.5 KB took 3.9 GB).
No publisher read here declares attributes in the file itself, and a real address is short: both are refused where they are declared.
"""

from __future__ import annotations

from typing import Any

MAX_NAMESPACE = 200  # characters; the addresses the known publishers use have fewer than 80


def _no_declared_attributes(*_declaration: Any) -> None:
    raise ValueError("the file declares attributes of its own, which no publisher's file here does")


def _short_namespace(_prefix: str | None, uri: str | None) -> None:
    if uri and len(uri) > MAX_NAMESPACE:
        raise ValueError("the file has a namespace address far longer than a real one")


def safe_xml_root(data: bytes | str) -> Any:
    """``defusedxml``'s ``fromstring`` with the two refusals above (a ``ValueError``, as its own are). Raises what ``fromstring`` raises."""
    from xml.etree.ElementTree import TreeBuilder  # noqa: S405 - builds the tree only; the parsing is defusedxml's

    from defusedxml.ElementTree import DefusedXMLParser

    # The builder is named, as ``fromstring`` does: the parser's own default makes elements that a deeply nested file sends into recursion.
    reader: Any = DefusedXMLParser(target=TreeBuilder())
    reader.parser.AttlistDeclHandler = _no_declared_attributes
    reader.parser.StartNamespaceDeclHandler = _short_namespace
    reader.feed(data)
    return reader.close()
