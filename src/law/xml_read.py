"""Read a publisher's XML without the values its own header would add to every element.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``defusedxml`` refuses entities and outside files, but not default attributes: a file whose DOCTYPE declares a thousand of them for an
element gets all of them on every such element, and no count of its tags shows it (measured 2026-12-25: an archive of 4 KB took 88 s
and 10 GB). No publisher read here relies on such defaults, so only the attributes a file really writes are kept.
"""

from __future__ import annotations

from typing import Any


def safe_xml_root(data: bytes | str) -> Any:
    """``defusedxml``'s ``fromstring``, with the attributes the file writes and no others. Raises what ``fromstring`` raises."""
    from xml.etree.ElementTree import TreeBuilder  # noqa: S405 - builds the tree only; the parsing is defusedxml's

    from defusedxml.ElementTree import DefusedXMLParser

    # The builder is named, as ``fromstring`` does: the parser's own default makes elements that a deeply nested file sends into recursion.
    reader: Any = DefusedXMLParser(target=TreeBuilder())
    reader.parser.specified_attributes = True
    reader.feed(data)
    return reader.close()
