"""Row 1276 (R1125): a PDF's text is read in a child process held to time, memory and size budgets.

#2773's security reads found that even pypdf 7.4.2 lets one crafted PDF cost gigabytes and
minutes (whitespace-padded font maps, many pages sharing one large text stream, pages of tiny
text tokens), and that a page the reader refused was dropped while the rest was stored as
"ok". These tests build such files in memory and check that the app refuses them under a
named reason, inside its budget, without storing a partial body; that the child gets none of
the app's environment and no network; and that no other module parses PDFs in the app's own
process.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

import pytest

pytest.importorskip("pypdf")

from src.ingest import pdf as pdfmod  # noqa: E402
from src.ingest.pdf import (  # noqa: E402
    REASON_PAGES_UNREADABLE,
    REASON_SAFETY_LIMIT,
    _refusal_reason,
    extract_pdf_text,
)
from tests.js_source_helper import function_source  # noqa: E402

_ROOT = Path(__file__).resolve().parents[1]
_FIX = Path(__file__).parent / "fixtures" / "pdf"


def _pdf(objects: list[bytes]) -> bytes:
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return out.getvalue()


def _stream(data: bytes) -> bytes:
    packed = zlib.compress(data, 9)
    return b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(packed) + packed + b"\nendstream"


def _shared_content_pdf(content: bytes, pages: int, to_unicode: bytes | None = None) -> bytes:
    """``pages`` pages that all draw the same content stream (object 3) in font F1."""
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    objects = [b"", b"", _stream(content), font]
    if to_unicode is not None:
        objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 5 0 R >>"
        objects.append(_stream(to_unicode))
    first = len(objects) + 1
    for _ in range(pages):
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 3 0 R >>"
        )
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = b" ".join(b"%d 0 R" % (first + i) for i in range(pages))
    objects[1] = b"<< /Type /Pages /Kids [" + kids + b"] /Count %d >>" % pages
    return _pdf(objects)


_CMAP_HEAD = (
    b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
    b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
)


@pytest.fixture
def budgets(monkeypatch):
    def _set(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, str(value))

    return _set


def test_a_normal_pdf_still_reads_through_the_child():
    text, reason = extract_pdf_text((_FIX / "text_statute.pdf").read_bytes())
    assert reason == "ok"
    assert text and len(text) > 200


def test_many_pages_sharing_a_large_text_stream_are_refused_by_size(budgets):
    budgets(OO_PDF_MAX_CHARS=200_000)
    content = b"BT /F1 12 Tf 72 720 Td (" + b"Lorem ipsum " * 50_000 + b") Tj ET"
    data = _shared_content_pdf(content, pages=30)
    assert len(data) < 50_000
    started = time.monotonic()
    text, reason = extract_pdf_text(data)
    assert text is None
    assert reason == f"{REASON_SAFETY_LIMIT} (text size)"
    assert time.monotonic() - started < 60


def test_pages_of_tiny_text_tokens_are_stopped_by_the_clock(budgets):
    budgets(OO_PDF_MAX_SECONDS=1)
    content = b"BT /F1 12 Tf 72 720 Td " + b"(A) Tj " * 1_900_000 + b"ET"
    data = _shared_content_pdf(content, pages=4)
    started = time.monotonic()
    text, reason = extract_pdf_text(data)
    elapsed = time.monotonic() - started
    assert text is None
    assert reason == f"{REASON_SAFETY_LIMIT} (time)"
    # one second of budget, then at most one page's work before the check, or the parent's kill
    assert elapsed < 20, f"took {elapsed:.1f} s"


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS does not enforce a child's memory cap; the clock bounds it")
def test_a_whitespace_padded_font_map_is_stopped_by_the_memory_cap(budgets):
    budgets(OO_PDF_MAX_MEMORY_MB=300, OO_PDF_MAX_SECONDS=120)
    cmap = _CMAP_HEAD + b"1 beginbfchar\n41" + b" " * 70_000_000 + b"0041\nendbfchar\nendcmap\nend\nend\n"
    data = _shared_content_pdf(b"BT /F1 12 Tf 72 720 Td (AAAA) Tj ET", pages=1, to_unicode=cmap)
    assert len(data) < 200_000
    text, reason = extract_pdf_text(data)
    assert text is None
    assert reason == f"{REASON_SAFETY_LIMIT} (memory)", reason


def test_a_page_refused_by_pypdf_refuses_the_whole_file_rather_than_storing_the_rest():
    prose = b"BT /F1 12 Tf 72 720 Td (" + b"The statute applies to every person in the territory. " * 20 + b") Tj ET"
    hostile = _CMAP_HEAD + b"1 beginbfchar\n" + b"<41> <0041> " * 1_000_000 + b"\nendbfchar\nendcmap\nend\nend\n"
    hostile_font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>"
    plain_font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    data = _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [7 0 R 8 0 R] /Count 2 >>",
        _stream(prose),
        plain_font,
        hostile_font,
        _stream(hostile),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 3 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 3 0 R >>",
    ])
    text, reason = extract_pdf_text(data)
    assert text is None, "a file with a refused page must never be stored as a partial body"
    assert reason == f"{REASON_SAFETY_LIMIT} (a reader limit on a page)"


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ({"parent": "time"}, f"{REASON_SAFETY_LIMIT} (time)"),
        ({"parent": "size"}, f"{REASON_SAFETY_LIMIT} (text size)"),
        ({"parent": "ended", "returncode": -24}, f"{REASON_SAFETY_LIMIT} (time)"),
        # Plan's condition on R1125: a cause we did not see is never named as one of our limits.
        ({"parent": "ended", "returncode": -9}, "pdf extraction failed: the reader process ended unexpectedly (code -9)"),
        ({"parent": "ended", "returncode": -11}, "pdf extraction failed: the reader process ended unexpectedly (code -11)"),
        ({"parent": "ended", "returncode": 0xC0000017}, f"pdf extraction failed: the reader process ended unexpectedly (code {0xC0000017})"),
        ({"parent": "ended", "returncode": 1}, "pdf extraction failed: the reader process ended unexpectedly (code 1)"),
        ({"parent": "ended", "returncode": None}, "pdf extraction failed: the reader process ended unexpectedly (code unknown)"),
        ({"stopped": "memory"}, f"{REASON_SAFETY_LIMIT} (memory)"),
        ({"stopped": "pages"}, f"{REASON_SAFETY_LIMIT} (page count)"),
        ({"limited": 1, "pages": 3}, f"{REASON_SAFETY_LIMIT} (a reader limit on a page)"),
        ({"failed": 2, "pages": 9}, f"2 of 9 {REASON_PAGES_UNREADABLE}"),
        ({"encrypted": True}, "encrypted pdf (password required)"),
        ({"pages": 3, "read": 3, "failed": 0, "limited": 0, "text": "x"}, None),
    ],
)
def test_every_child_outcome_has_one_named_reason(report, expected):
    assert _refusal_reason(report) == expected


def test_the_import_tally_counts_both_refusals():
    from src.ingest.pdf_import import _empty_tally, _tally_one

    tally = _empty_tally()
    _tally_one(tally, {"status": "skipped", "filename": "a.pdf", "reason": f"{REASON_SAFETY_LIMIT} (time)"})
    _tally_one(tally, {"status": "skipped", "filename": "b.pdf", "reason": f"1 of 4 {REASON_PAGES_UNREADABLE}"})
    _tally_one(tally, {"status": "skipped", "filename": "c.pdf", "reason": "encrypted pdf (password required)"})
    # Matched whole: a reason that only ENDS like the reader's sentence is not counted.
    _tally_one(tally, {"status": "skipped", "filename": "d.pdf", "reason": "pdf extraction failed: x 3 of 40 pages unreadable"})
    assert (tally["skipped"], tally["refused_limit"], tally["pages_unreadable"]) == (4, 1, 1)


def test_the_child_gets_none_of_the_apps_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DB_PASSPHRASE", "not-for-the-child")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    monkeypatch.setenv("PYTHONPATH", "/somewhere")
    env = pdfmod._child_env(str(tmp_path))
    assert not any(name.startswith(("OO_", "PYTHONPATH")) for name in env)
    assert not any("proxy" in name.lower() for name in env)
    assert env["TMPDIR"] == env["TEMP"] == env["TMP"] == str(tmp_path)


@pytest.mark.parametrize("value", ["inf", "1e999", "nan", "-5", "abc", ""])
def test_a_bad_budget_value_falls_back_rather_than_raising(monkeypatch, value):
    monkeypatch.setenv("OO_PDF_MAX_SECONDS", value)
    assert pdfmod.pdf_limits()["seconds"] == 120


def test_budgets_are_bounded(monkeypatch):
    monkeypatch.setenv("OO_PDF_MAX_MEMORY_MB", "99999999")
    monkeypatch.setenv("OO_PDF_MAX_SECONDS", "1e9")
    limits = pdfmod.pdf_limits()
    assert limits["memory_bytes"] == 16384 * 1024 * 1024
    assert limits["seconds"] == 3600


@pytest.mark.parametrize(
    "report",
    [
        {"pages": "x", "failed": 1},
        {"pages": 1, "text": 7},
        {"pages": 1, "stopped": "anything"},
        {"pages": 1, "error": "x" * 500},
        {"pages": -1},
        [1, 2],
        None,
    ],
)
def test_a_report_of_the_wrong_shape_is_no_report(report):
    assert pdfmod._checked_report(report, 1000) is None


def test_an_overlong_text_in_a_report_is_refused_by_size():
    checked = pdfmod._checked_report({"pages": 1, "read": 1, "text": "a" * 5000}, 1000)
    assert checked is not None and checked["stopped"] == "chars" and checked["text"] == ""


def test_a_child_that_cannot_load_pypdf_says_so():
    script = str(_ROOT / "src" / "ingest" / "pdf_child.py")
    probe = (
        f"import runpy, sys; mod = runpy.run_path({script!r})\n"
        "sys.modules['pypdf'] = None\n"
        "print(mod['extract'](b'%PDF-1.4', {})['error'])\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=60)  # noqa: S603
    assert out.stdout.strip() == "pypdf could not be loaded by the reader process", out.stderr


def test_no_reader_is_run_through_a_windows_venv_launcher(monkeypatch):
    # Without a base interpreter the launcher would put the parser outside the memory job.
    monkeypatch.setattr(pdfmod, "_child_interpreter", lambda: None)
    assert pdfmod._read_in_child(b"%PDF-1.4") == {"parent": "start"}


def test_a_child_refuses_a_pypdf_other_than_the_one_named():
    script = str(_ROOT / "src" / "ingest" / "pdf_child.py")
    probe = (
        f"import runpy; mod = runpy.run_path({script!r})\n"
        "print(mod['extract'](b'%PDF-1.4', {'pypdf_path': '/not/the/apps/site-packages'})['error'])\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=60)  # noqa: S603
    assert out.stdout.strip() == "the reader process loaded another pypdf than the app's", out.stderr


def test_a_form_pypdf_could_not_decode_refuses_the_page():
    # pypdf catches its own limit on a form XObject and only logs it, returning the rest of the
    # page: that page lost text, so the file is refused rather than stored without it.
    prose = b"BT /F1 12 Tf 72 720 Td (" + b"The statute applies to every person in the territory. " * 10 + b") Tj ET /Fm1 Do"
    form = b"BT /F1 12 Tf 72 700 Td (SECRET CLAUSE) Tj ET " + b" " * 80_000_000
    packed = zlib.compress(form, 9)
    data = _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [6 0 R] /Count 1 >>",
        _stream(prose),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> "
        b"/Length %d /Filter /FlateDecode >>\nstream\n" % len(packed) + packed + b"\nendstream",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> /XObject << /Fm1 5 0 R >> >> /Contents 3 0 R >>",
    ])
    text, reason = extract_pdf_text(data)
    assert text is None
    assert reason == f"{REASON_SAFETY_LIMIT} (a reader limit on a page)" or reason.endswith(REASON_PAGES_UNREADABLE), reason


@pytest.mark.skipif(os.name == "nt", reason="a shell script stands in for the decoder")
def test_the_child_starts_no_program(tmp_path, monkeypatch):
    # pypdf runs jbig2dec from PATH for a JBIG2 stream; the child must never start it.
    marker = tmp_path / "ran"
    fake = tmp_path / "bin" / "jbig2dec"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    blob = b"DOCUMENT BYTES " * 100
    data = _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [5 0 R] /Count 1 >>",
        b"<< /Length %d /Filter /JBIG2Decode >>\nstream\n" % len(blob) + blob + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 3 0 R >>",
    ])
    extract_pdf_text(data)
    assert not marker.exists()


def test_the_child_refuses_every_network_call():
    script = str(_ROOT / "src" / "ingest" / "pdf_child.py")
    probe = (
        f"import runpy, socket; mod = runpy.run_path({script!r}); mod['_no_network']()\n"
        "for call in (lambda: socket.socket(), lambda: socket.create_connection(('127.0.0.1', 9)),\n"
        "             lambda: socket.getaddrinfo('example.org', 80)):\n"
        "    try:\n        call()\n    except OSError:\n        continue\n    raise SystemExit('reached the network')\n"
        "print('refused')\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=60)  # noqa: S603
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "refused"


def test_a_killed_child_leaves_no_temporary_directory(budgets, monkeypatch, tmp_path):
    # Each reader gets a directory of its own (its TMPDIR and working directory); it is removed
    # afterwards whatever the child did. Here the child writes a file there and never answers,
    # so the parent's wall-clock kill is what ends it.
    budgets(OO_PDF_MAX_SECONDS=1)
    roots = tmp_path / "roots"
    roots.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(roots))
    stuck = tmp_path / "stuck.py"
    sentinel = tmp_path / "wrote"
    stuck.write_text(
        "import os, time\nopen(os.path.join(os.getcwd(), 'copy.pdf'), 'wb').write(b'x')\n"
        f"open({str(sentinel)!r}, 'w').write(os.getcwd())\ntime.sleep(600)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pdfmod, "_CHILD_SCRIPT", str(stuck))
    started = time.monotonic()
    assert pdfmod._read_in_child(b"%PDF-1.4") == {"parent": "time"}
    assert time.monotonic() - started < 30
    assert sentinel.read_text(encoding="utf-8").startswith(str(roots)), "the child did not write in its own directory"
    assert list(roots.iterdir()) == []


def test_the_letter_ratio_is_counted_not_listed():
    assert pdfmod._looks_like_real_text("Ordinary words of a statute. " * 20)
    assert not pdfmod._looks_like_real_text("%$#@! 12345 " * 40)


def test_no_module_parses_pdfs_in_the_apps_own_process():
    # The child script is the one place pypdf is imported; the law tracker, the importer and the
    # IPCC fetch all reach it through extract_pdf_text.
    import ast

    offenders = []
    for path in (_ROOT / "src").rglob("*.py"):
        if path.name == "pdf_child.py":
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        for node in ast.walk(ast.parse(source)):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Call) and ast.unparse(node.func).endswith(("import_module", "__import__")):
                names = [arg.value for arg in node.args[:1] if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            if any(name == "pypdf" or name.startswith("pypdf.") for name in names):
                offenders.append(str(path.relative_to(_ROOT)))
    assert offenders == []
    track = (_ROOT / "src" / "law" / "track.py").read_text(encoding="utf-8")
    assert "from src.ingest.pdf import extract_pdf_text" in track


def test_every_reason_the_reader_stores_is_said_in_the_active_language():
    # R1125: the reasons are shown x12. Every reason _refusal_reason can produce for a reader
    # refusal, driven through the function itself, must be one ooPdfReasonText knows, and every
    # text it maps to must be a key in all 12 locales.
    import json
    import re

    outcomes = [{"stopped": stop} for stop in pdfmod._STOPS]
    outcomes += [{"parent": "time"}, {"parent": "size"}, {"limited": 1, "pages": 1}]
    outcomes += [{"parent": "ended", "returncode": code} for code in (-pdfmod._CPU_SIGNAL, -9, 1, None)]
    produced = {_refusal_reason(outcome) for outcome in outcomes}
    causes = {m.group(1) for r in produced if (m := re.fullmatch(r"refused by a safety limit \((.+)\)", r))}
    assert len(causes) >= 6, causes
    core = (_ROOT / "src" / "static" / "app-core.js").read_text(encoding="utf-8")
    block = function_source(core, "ooPdfReasonText")
    mapped = dict(re.findall(r'"([^"]+)": "(Refused by a safety limit: [^"]+)"', block))
    assert causes <= set(mapped), causes - set(mapped)
    ended = re.search(r"const ended = /\^(.+?)\$/\.exec", block)
    assert ended, "ooPdfReasonText no longer matches the reader-ended sentence"
    pattern = ended.group(1)  # the JS literal's escapes read the same in Python's re
    for reason in produced - {f"{REASON_SAFETY_LIMIT} ({c})" for c in causes}:
        # what is left is the reader-ended sentence: the JS's own pattern must match it
        assert re.fullmatch(pattern, reason), (pattern, reason)
    keys = set(mapped.values()) | {
        "{n} of {m} pages could not be read; not stored",
        "The PDF reader stopped unexpectedly (code {code}); not stored",
        "latest fetch not fully read; last good copy kept",
        "latest fetch not fully read; nothing stored yet",
    }
    for path in (_ROOT / "src" / "static" / "locales").glob("*.json"):
        missing = keys - set(json.loads(path.read_text(encoding="utf-8")))
        assert not missing, (path.name, missing)


def test_an_encrypted_pdf_with_an_empty_password_still_reads_without_site_packages():
    # The child runs with -S: pypdf's optional cryptography must still load from the directory
    # the parent names.
    pypdf = pytest.importorskip("pypdf")
    pytest.importorskip("cryptography")
    reader = pypdf.PdfReader(str(_FIX / "text_statute.pdf"))
    writer = pypdf.PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(user_password="", owner_password="owner", algorithm="AES-256")
    buffer = io.BytesIO()
    writer.write(buffer)
    text, reason = extract_pdf_text(buffer.getvalue())
    assert reason == "ok" and text


def test_a_law_whose_latest_fetch_was_not_fully_read_says_so():
    from src.api.law import _verdict_of

    assert _verdict_of(f"{REASON_SAFETY_LIMIT} (time)") == "not_fully_read"
    assert _verdict_of(f"3 of 40 {REASON_PAGES_UNREADABLE}") == "not_fully_read"
    assert _verdict_of("pdf extraction failed: the reader process ended unexpectedly (code -9)") == "not_fully_read"
    assert _verdict_of("no usable text extracted") == "empty"
    # Matched whole: a remote error message ending in the same words is not a reader refusal
    # (the security reads built one from a zip member name).
    steered = "no usable text: gesetze-im-internet zip archive refused: archive member unreadable: File name 'x 3 of 40 pages unreadable"
    assert _verdict_of(steered) != "not_fully_read"
