"""The app's one reader of other people's XML (``src/xml_read.py``): its limits, and that nothing in the app reads XML past it."""

from __future__ import annotations

import bz2
import io
import re
import subprocess
import sys
from pathlib import Path

import pytest
from defusedxml.common import EntitiesForbidden

from src import xml_read

_SRC = Path(__file__).resolve().parent.parent / "src"

LONG = "http://example.org/" + "a" * xml_read.MAX_NAMESPACE
DECLARED = b'<!DOCTYPE r [<!ATTLIST e a CDATA "x">]><r><e/></r>'
LONG_ADDRESS = f'<r xmlns="{LONG}"><e/></r>'.encode()
LONG_PREFIXED = f'<r><e xmlns:p="{LONG}" p:a="1"/></r>'.encode()
MANY_NAMES = b"<r>" + b"".join(b"<e%d/>" % i for i in range(xml_read.MAX_NAMES + 1)) + b"</r>"
MANY_ATTRIBUTE_NAMES = b"<r>" + b"".join(b'<e a%d=""/>' % i for i in range(xml_read.MAX_NAMES + 1)) + b"</r>"
MANY_PREFIXES = b"<r>" + b"".join(b'<e xmlns:p%d="u"/>' % i for i in range(xml_read.MAX_PREFIXES + 1)) + b"</r>"
DEEP = b"<r>" * (xml_read.MAX_DEPTH + 1) + b"</r>" * (xml_read.MAX_DEPTH + 1)
PAST_A_LIMIT = {
    "a long name": b"<r><" + b"e" * (xml_read.MAX_NAME + 1) + b"/></r>",
    "a long attribute name": b"<r><e " + b"a" * (xml_read.MAX_NAME + 1) + b'=""/></r>',
    "a long prefix": b"<r><e xmlns:" + b"p" * (xml_read.MAX_NAME + 1) + b'="u"/></r>',
    "many prefixes": MANY_PREFIXES,
    "deep": DEEP,
    "declared attributes": DECLARED,
    "long address": LONG_ADDRESS,
    "long address with a prefix": LONG_PREFIXED,
    "many names": MANY_NAMES,
    "many attribute names": MANY_ATTRIBUTE_NAMES,
}


def _whole(data: bytes) -> None:
    xml_read.safe_xml_root(data)


def _stream(data: bytes) -> None:
    for _ in xml_read.safe_iterparse(io.BytesIO(data), record_level=1):
        pass


@pytest.mark.parametrize("read", [_whole, _stream])
@pytest.mark.parametrize("what", PAST_A_LIMIT)
def test_a_file_past_a_limit_is_refused(read, what):
    with pytest.raises(ValueError, match="the file (declares attributes|has a namespace address|has a name far|has more (different names|namespace prefixes|elements one))"):
        read(PAST_A_LIMIT[what])


@pytest.mark.parametrize("read", [_whole, _stream])
def test_entities_are_still_refused(read):
    with pytest.raises(EntitiesForbidden):
        read(b'<!DOCTYPE r [<!ENTITY a "b">]><r>&a;</r>')


def test_a_real_file_reads_as_before():
    from defusedxml.ElementTree import fromstring, tostring

    data = (
        '<!DOCTYPE urlset SYSTEM "x.dtd"><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:n="http://www.google.com/schemas/sitemap-news/0.9"><url xml:lang="fr"><loc>https://example.org/é</loc>'
        '<n:news n:kind="a">b</n:news></url></urlset>'
    ).encode()
    assert tostring(xml_read.safe_xml_root(data)) == tostring(fromstring(data))
    seen = [(event, el.tag) for event, el in xml_read.safe_iterparse(io.BytesIO(data), record_level=1)]
    assert seen[0] == ("start", "{http://www.sitemaps.org/schemas/sitemap/0.9}urlset") and len(seen) == 8


@pytest.mark.parametrize("read", [_whole, _stream])
def test_as_deep_as_the_limit_is_read_and_depth_is_not_a_count(read):
    read(b"<r>" * xml_read.MAX_DEPTH + b"</r>" * xml_read.MAX_DEPTH)
    read(b"<r>" + b"<e></e>" * (2 * xml_read.MAX_DEPTH) + b"</r>")


@pytest.mark.parametrize("read", [_whole, _stream])
def test_the_same_prefix_may_be_declared_on_every_element(read):
    read(b"<r>" + b'<e xmlns:p="u"/>' * (2 * xml_read.MAX_PREFIXES) + b"</r>")


@pytest.mark.parametrize("read", [_whole, _stream])
def test_an_encoding_nobody_knows_is_a_short_refusal(read):
    with pytest.raises(ValueError, match="^the file names an encoding that is not known$"):
        read(b'<?xml version="1.0" encoding="' + b"n" * 10_000 + b'"?><r/>')


def test_a_pubmed_refusal_and_its_count_of_the_unknown_are_short():
    from src.medical.pubmed_xml import ParseTally, parse_pubmed

    name = b"n" * 900
    with pytest.raises(ValueError, match="not a PubMed file") as caught:
        list(parse_pubmed(io.BytesIO(b"<" + name + b"/>")))
    assert len(str(caught.value)) < 300
    tally = ParseTally()
    assert list(parse_pubmed(io.BytesIO(b"<PubmedArticleSet><" + name + b"/></PubmedArticleSet>"), tally)) == []
    assert "nnn" in repr(tally) and len(repr(tally)) < 600


def test_as_many_names_as_the_limit_are_read():
    names = b"".join(b"<e%d/>" % i for i in range(xml_read.MAX_NAMES - 1))  # and the root
    assert len(xml_read.safe_xml_root(b"<r>" + names + names + b"</r>")) == 2 * (xml_read.MAX_NAMES - 1)


@pytest.mark.parametrize("read", [_whole, _stream])
def test_one_tag_has_a_limit_and_the_text_between_two_has_not(read):
    a_long_text = b"<r><e>" + b"t" * (2 * xml_read.MAX_TAG) + b"</e></r>"
    read(a_long_text)
    many_attributes = b"<r><e " + b" ".join(b'a%d=""' % i for i in range(xml_read.MAX_TAG // 4)) + b"/></r>"
    a_long_value = b'<r><e a="' + b"v" * (2 * xml_read.MAX_TAG) + b'"/></r>'
    for data in (many_attributes, a_long_value):
        with pytest.raises(ValueError, match="a tag far longer"):
            read(data)


def test_the_limit_on_an_address_counts_its_bytes():
    address = "http://example.org/" + "é" * (xml_read.MAX_NAMESPACE // 2)
    assert len(address) < xml_read.MAX_NAMESPACE
    with pytest.raises(ValueError, match="namespace address"):
        _whole(f'<r xmlns="{address}"/>'.encode())


def test_a_text_is_read_whatever_encoding_it_names():
    assert xml_read.safe_xml_root('<?xml version="1.0" encoding="iso-8859-1"?><r>é</r>').text == "é"
    assert xml_read.safe_xml_root('<?xml version="1.0" encoding="iso-8859-1"?><r>é</r>'.encode("latin-1")).text == "é"
    assert xml_read.safe_xml_root("<r>é</r>".encode("utf-16")).text == "é"


@pytest.mark.parametrize("read", [_whole, _stream])
@pytest.mark.parametrize("make", [b'<!DOCTYPE r [<!ENTITY %s "b">]><r/>', b'<!DOCTYPE r SYSTEM "x"><r>&%s;</r>'])
def test_a_refusal_never_carries_the_files_text_at_length(read, make):
    with pytest.raises(Exception) as caught:  # noqa: PT011 - two kinds of error, one property
        read(make % (b"n" * 100_000))
    assert "nnn" in str(caught.value) and len(str(caught.value)) < 500
    assert caught.value.__suppress_context__


def test_a_stream_holds_one_record_at_a_time(monkeypatch):
    monkeypatch.setattr(xml_read, "MAX_RECORD", 100_000)
    record = b"<e>" + b"<f/>" * 10_000 + b"</e>"
    root, most, seen = None, 0, 0
    for event, el in xml_read.safe_iterparse(io.BytesIO(b"<r>" + record * 20 + b"</r>"), record_level=1):
        root = el if root is None else root
        most = max(most, len(root))
        seen += event == "end" and el.tag == "e" and len(el) == 10_000
    assert seen == 20 and most <= 2, "each record was whole when it was given, and let go after"
    with pytest.raises(ValueError, match="a record far larger"):
        _stream(b"<r><e>" + b"<f/>" * 100_000 + b"</e></r>")
    with pytest.raises(ValueError, match="a record far larger"):
        _stream(b"<r><e/>" + b"t" * 400_000 + b"</r>")  # text under the root is held too


def test_what_no_format_knows_is_let_go_in_a_change_file(monkeypatch):
    from src.osm.changes import parse_osc

    monkeypatch.setattr(xml_read, "MAX_RECORD", 100_000)
    unknown = b"<u/>" * 100_000
    data = b"<osmChange>" + unknown + b"<create>" + unknown + b'<node id="1" lat="1" lon="2"><tag k="a" v="b"/></node></create></osmChange>'
    (change,) = parse_osc(io.BytesIO(data))
    assert (change.osm_id, change.lat, change.tags) == (1, 1.0, {"a": "b"})


@pytest.mark.parametrize("read", [_whole, _stream])
def test_comments_and_instructions_are_passed_over(read, monkeypatch):
    handed: list = []
    made = xml_read._reader

    def watched(*args, **kw):
        reader = made(*args, **kw)
        handed.extend([reader.parser.CommentHandler, reader.parser.ProcessingInstructionHandler])
        return reader

    monkeypatch.setattr(xml_read, "_reader", watched)
    read(b"<?a b?><!--c--><r><?a b?>one<!--c-->two</r>")
    assert handed == [None, None]
    assert xml_read.safe_xml_root(b"<r><?a b?>one<!--c-->two</r>").text == "onetwo"


_LONG_TEXTS = """
import io, sys
from src import xml_read
def both(data):
    out = []
    for read in (xml_read.safe_xml_root, lambda d: list(xml_read.safe_iterparse(io.BytesIO(d), record_level=1))[0][1]):
        try:
            out.append(read(data) is not None)
        except ValueError as exc:
            out.append(str(exc)[:16])
    return out
for encoding in ("utf-8", "utf-16", "iso-8859-1"):
    head = f'<?xml version="1.0" encoding="{encoding}"?>'
    for at in range(1000, 1050):
        text = "n" * at + "&amp;" + "n" * 2000
        for body in (f"<r><!--{text}--></r>", f"<!--{text}--><r/>", f"<r><?p {text}?></r>", f"<r><![CDATA[{text}]]></r>"):
            assert both((head + body).encode(encoding)) == [True, True], (encoding, at, body[:9])
    undefined = (head + '<!DOCTYPE r SYSTEM "x"><r>&' + "n" * 900 + ";</r>").encode(encoding)
    assert both(undefined) == ["undefined entity"] * 2, encoding
    undefined = (head + '<!DOCTYPE r SYSTEM "x"><r a="&' + "n" * 3000 + ';"/>').encode(encoding)
    both(undefined)
    both((head + '<!DOCTYPE r SYSTEM "x"><r>&' + "n" * 3000 + ";</r>").encode(encoding))
    assert both((head + '<!DOCTYPE r SYSTEM "x" [%outside;]><r/>').encode(encoding)) == [True, True]
print("read")
"""


def test_a_long_text_is_read_in_every_encoding():
    """In a process of its own: many files in a row, each read or refused."""
    done = subprocess.run([sys.executable, "-c", _LONG_TEXTS], capture_output=True, text=True, cwd=_SRC.parent, timeout=300)
    assert (done.returncode, done.stdout) == (0, "read\n"), done.stderr[-2000:]


def test_a_stream_has_a_limit_on_its_size():
    data = b"<r>" + b"<e/>" * 100_000 + b"</r>"
    assert sum(1 for _ in xml_read.safe_iterparse(io.BytesIO(data), record_level=1, max_bytes=len(data))) == 200_002
    with pytest.raises(ValueError, match="unpacks to more than 100000 bytes"):
        for _ in xml_read.safe_iterparse(io.BytesIO(data), record_level=1, max_bytes=100_000):
            pass


@pytest.mark.parametrize("what", PAST_A_LIMIT)
def test_each_reader_refuses_in_its_own_words(what):
    from src.ingest.sitemap import SitemapError, parse_sitemap_xml
    from src.law.adapters import AdapterRefusal
    from src.law.adapters.clml import parse_clml
    from src.law.adapters.gii import parse_gii
    from src.medical.pubmed_xml import parse_pubmed
    from src.osm.changes import parse_osc

    data = PAST_A_LIMIT[what]
    with pytest.raises(SitemapError, match="malformed sitemap XML: the file "):
        parse_sitemap_xml(data)
    for parse in (parse_clml, parse_gii):
        with pytest.raises(AdapterRefusal, match="not well-formed xml"):
            parse(data)
    with pytest.raises(ValueError, match="the file "):
        list(parse_osc(io.BytesIO(data)))
    # The PubMed reader looks at the root's name first, so the same content goes under the right one.
    with pytest.raises(ValueError, match="the file "):
        list(parse_pubmed(io.BytesIO(re.sub(rb"<(/?)r\b", rb"<\1PubmedArticleSet", data).replace(b"DOCTYPE r", b"DOCTYPE PubmedArticleSet"))))


PAGE = b"<page><title>%s</title><ns>0</ns><id>%d</id><revision><id>7</id><text>words</text></revision></page>"


def _dump(folder: Path, blocks: list[bytes]) -> None:
    from src.wiki.dumps import dump_filename

    data, index = b"", []
    for i, block in enumerate(blocks, start=1):
        index.append(f"{len(data)}:{i}:T{i}\n")
        data += bz2.compress(block)
    (folder / dump_filename("zz", "pages-articles-multistream")).write_bytes(data)
    (folder / dump_filename("zz", "pages-articles-multistream-index")).write_bytes(bz2.compress("".join(index).encode()))


@pytest.mark.parametrize("what", ["size", "address", "elements"])
def test_a_dump_block_past_a_limit_is_refused_and_the_others_are_read(tmp_path, monkeypatch, what):
    from src.wiki import dumpread

    monkeypatch.setattr(dumpread, "_MAX_BLOCK_BYTES", 50_000)
    monkeypatch.setattr(dumpread, "_MAX_BLOCK_ELEMENTS", 500)
    big = {"size": b" " * 100_000, "address": LONG_ADDRESS, "elements": b"<e/>" * 1_000}[what] + PAGE % (b"T1", 1)
    _dump(tmp_path, [big, PAGE % (b"T2", 2)])
    assert [p["title"] for p in dumpread.iter_pages("zz", base_dir=tmp_path)] == ["T2"]
    refused = dumpread.find_page("zz", "T1", base_dir=tmp_path)
    assert (refused["found"], refused["reason"]) == (False, "block-unreadable")
    assert dumpread.find_page("zz", "T2", base_dir=tmp_path)["wikitext"] == "words"


def test_a_block_larger_than_one_read_is_whole(tmp_path):
    from src.wiki import dumpread

    text = b"0123456789abcdef" * 200_000  # 3.2 MB, several times what one call hands back
    _dump(tmp_path, [(PAGE % (b"T1", 1)).replace(b"words", text), PAGE % (b"T2", 2)])
    assert dumpread.find_page("zz", "T1", base_dir=tmp_path)["wikitext"] == text.decode()


def test_a_block_is_unpacked_a_piece_at_a_time(tmp_path):
    from src.wiki import dumpread

    _dump(tmp_path, [b" " * 50_000_000])
    with open(dumpread.dump_paths("zz", tmp_path)["data"], "rb") as fh:
        block = dumpread._BlockStream(fh, 0)
        most = total = 0
        while piece := block.read(16 * 1024):
            total += len(piece)
            most = max(most, len(piece), len(block._ready))
    assert total == 50_000_000 + len(b"<root></root>") and most <= dumpread._READ_CHUNK


def test_a_damaged_block_ends_with_the_pages_before_the_damage(tmp_path):
    from src.wiki import dumpread

    _dump(tmp_path, [PAGE % (b"T1", 1) + b"<page><broken", PAGE % (b"T2", 2)])
    assert [p["title"] for p in dumpread.iter_pages("zz", base_dir=tmp_path)] == ["T1", "T2"]


def test_a_long_index_line_is_read_in_pieces(tmp_path):
    from src.wiki import dumpread

    index = tmp_path / "index.bz2"
    index.write_bytes(bz2.compress(b"0:1:One\n" + b"x" * 1_000_000 + b"\n5:2:Two\n"))
    lines = list(dumpread._index_lines(index))
    assert (lines[0], lines[-1]) == ("0:1:One\n", "5:2:Two\n") and max(map(len, lines)) <= dumpread._INDEX_LINE
    assert dumpread._scan_index(index, "Two")[0]["pageid"] == 2


def test_a_uk_law_text_is_read_once_whatever_its_metadata_holds():
    from src.law.adapters import AdapterRefusal, clml

    def act(metadata: str) -> str:
        return (
            f"<Legislation>{metadata}<Primary><Body><P1><Pnumber>1</Pnumber><Text>The law is this.</Text></P1></Body></Primary></Legislation>"
        )

    inside = "<Metadata>" * 200 + "<Title>An Act</Title>" + "</Metadata>" * 200
    root = xml_read.safe_xml_root(act(inside + "<Metadata><Title>Another</Title></Metadata>"))
    assert [len(clml._metadata_elements(root)), len(set(clml._metadata_elements(root)))] == [203, 203]
    assert clml.parse_clml(act(inside)).title == "An Act"
    with pytest.raises(AdapterRefusal) as refused:
        clml.parse_clml(act("<Metadata>" * clml.MAX_DEPTH + "</Metadata>" * clml.MAX_DEPTH))
    assert refused.value.reason == "not well-formed xml" and "one inside the other" in refused.value.detail


def test_a_uk_heading_is_one_label_whatever_is_inside_it():
    from src.law.adapters import AdapterRefusal, clml

    def act(inside: str) -> str:
        return f"<Legislation><Primary><Body>{inside}</Body></Primary></Legislation>"

    law = "<P1><Pnumber>1</Pnumber><Text>The law is this.</Text></P1>"
    nested = act("<Part><Title>A " * 60 + "name" + "</Title></Part>" * 59 + "</Title>" + law + "</Part>")
    (provision,) = clml.parse_clml(nested).provisions
    assert provision.path == ("A " * 60 + "name",), "one container, one label"
    as_deep = clml.parse_clml(act("<Part><Title>A</Title>" * clml.MAX_CONTAINERS + law + "</Part>" * clml.MAX_CONTAINERS))
    assert as_deep.provisions[0].path == ("A",) * clml.MAX_CONTAINERS
    with pytest.raises(AdapterRefusal) as refused:
        clml.parse_clml(act("<Part>" * (clml.MAX_CONTAINERS + 1) + law + "</Part>" * (clml.MAX_CONTAINERS + 1)))
    assert refused.value.reason == "structure nested too deeply"
    with pytest.raises(AdapterRefusal, match="structure nested too deeply"):  # counted through what is no container
        clml.parse_clml(act("<Part><Content>" * (clml.MAX_CONTAINERS + 1) + law + "</Content></Part>" * (clml.MAX_CONTAINERS + 1)))


def test_the_headings_above_a_provision_have_a_limit_together():
    from src.law import adapters
    from src.law.adapters.clml import parse_clml
    from src.law.adapters.gii import parse_gii

    def uk(length: int) -> str:
        part = f"<Title>{'h' * (length // 2)}</Title>"
        return (
            f"<Legislation><Primary><Body><Part>{part}<Chapter>{part}<P1><Pnumber>1</Pnumber><Text>The law.</Text></P1></Chapter></Part>"
            "</Body></Primary></Legislation>"
        )

    def german(length: int) -> str:
        unit = "".join(
            f"<norm><metadaten><gliederungseinheit><gliederungskennzahl>{code}</gliederungskennzahl><gliederungsbez>{'h' * (length // 2)}"
            "</gliederungsbez></gliederungseinheit></metadaten></norm>"
            for code in ("010", "010010")
        )
        return (
            f"<dokumente><norm><metadaten><jurabk>G</jurabk><langue>Gesetz</langue></metadaten></norm>{unit}<norm><metadaten>"
            "<enbez>§ 1</enbez></metadaten><textdaten><text><Content><P>Das Gesetz.</P></Content></text></textdaten></norm></dokumente>"
        )

    for parse, law in ((parse_clml, uk), (parse_gii, german)):
        assert sum(map(len, parse(law(adapters.MAX_PATH)).provisions[-1].path)) == adapters.MAX_PATH
        with pytest.raises(adapters.AdapterRefusal) as refused:
            parse(law(adapters.MAX_PATH + 2))
        assert refused.value.reason == "a heading too long to be one"


def test_provisions_with_one_address_are_one_row_and_a_short_warning(caplog):
    from src.law.adapters import MAX_PATH, Provision
    from src.law.model import store_provisions

    class Rows(list):
        add = list.append

        def query(self, *_what):
            return self

        def filter_by(self, **_which):
            return self

        def delete(self):
            return 0

        def flush(self):
            return None

    rows = Rows()
    alike = [Provision(number="1", heading=None, text=text, path=("h" * MAX_PATH,)) for text in ("one", "two")]
    assert store_provisions(rows, document_lane_key="d", revision_lane_key="r", provisions=alike) == 1
    assert [row.text for row in rows] == ["one"] and rows[0].address == "h" * 512
    (record,) = caplog.records
    assert "duplicate provision address" in record.getMessage() and len(record.getMessage()) < 400


def test_a_title_without_a_word_is_read_once(monkeypatch):
    from src.law.adapters import clml

    read: list = []
    whole = clml._all_text
    monkeypatch.setattr(clml, "_all_text", lambda el: read.append(el) or whole(el))
    root = xml_read.safe_xml_root("<Legislation><Metadata>" + "<Title>" * 50 + "</Title>" * 50 + "<Title>An Act</Title></Metadata></Legislation>")
    assert clml._read_metadata(root)["title"] == "An Act" and len(read) == 2


def test_a_sitemap_with_a_long_root_name_is_refused_in_few_words():
    from src.ingest.sitemap import SitemapError, parse_sitemap_xml

    with pytest.raises(SitemapError) as caught:
        parse_sitemap_xml(b"<" + b"n" * 900 + b"/>")
    assert "neither sitemapindex" in str(caught.value) and len(str(caught.value)) < 300


def test_nothing_in_the_app_reads_xml_past_this_reader():
    """A new reader of XML goes through ``src/xml_read.py``; each file named here imports an XML module for another reason."""
    another_reason = {
        "xml_read.py",  # the reader itself
        "catalog/skos.py",  # read by scripts/thesaurus_build.py only, never by the running app
        "api/link_analysis.py",  # writes XML
        "wiki/dumpread.py",  # the name of the parse error
        "monitoring/native_libs.py",  # lxml's version
    }
    imports = re.compile(r"^\s*(?:from|import)\s+(?:defusedxml|xml|lxml)\b(?!\.common)", re.M)
    found = {p.relative_to(_SRC).as_posix() for p in _SRC.rglob("*.py") if imports.search(p.read_text(encoding="utf-8"))}
    assert found == another_reason
