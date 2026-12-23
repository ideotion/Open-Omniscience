"""Row 1275 (R1123): the advisory's hostile /ToUnicode case stays bounded; other PDF shapes are row 1276.

pypdf before 7.2.0 carries CVE-2026-150312 / GHSA-vxwm-8m4v-3m2w: a crafted /ToUnicode cmap
makes ``extract_text`` split the whole map into tokens before any size check. 7.2.0 moved
one check, but ``prepare_cm`` still split the map on ``<`` first: measured here, a 24 KB PDF
whose cmap inflates to 12 MB peaked at 290 MB and 13-16 s on both 6.21.4 and 7.2.0, and a
70 KB one at 866 MB. 7.3.1 limits that work early (pypdf #4613), so the floor is 7.4.2.

Every reachable path goes through ``src.ingest.pdf.extract_pdf_text``: an imported PDF
(``src/ingest/pdf_import.py``), a tracked law page (``src/law/track.py``) and the IPCC
summaries (``src/ingest/ipcc_spm.py``). These fixtures are built in memory, so the test
needs no network and commits no binary. Since row 1276 that function reads the PDF in a child
process, so the memory and time figures here are taken from pypdf run IN THIS PROCESS on the
same bytes (``tracemalloc``'s peak sees pypdf's allocations because pypdf is pure Python):
they pin pypdf's own bounds, and the app's result is checked separately.
"""

from __future__ import annotations

import contextlib
import io
import time
import tracemalloc
import zlib

import pytest

pypdf = pytest.importorskip("pypdf")

from src.ingest.pdf import extract_pdf_text  # noqa: E402


def _pdf(objects: list[bytes]) -> bytes:
    """A minimal PDF with a correct cross-reference table; object 1 is the catalog."""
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


def _stream(data: bytes, extra: bytes = b"") -> bytes:
    packed = zlib.compress(data, 9)
    return b"<< /Length %d /Filter /FlateDecode %s>>\nstream\n" % (len(packed), extra) + packed + b"\nendstream"


def _hostile_cmap_pdf(pairs: int) -> bytes:
    """One page whose font's /ToUnicode map holds ``pairs`` bfchar entries on one line."""
    cmap = (
        b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"1 beginbfchar\n" + b"<41> <0041> " * pairs + b"\nendbfchar\nendcmap\nend\nend\n"
    )
    content = b"BT /F1 12 Tf 72 720 Td (AAAA) Tj ET"
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>",
        _stream(cmap),
    ])


def _pypdf_reads(data: bytes) -> None:
    # What the reader process does with the bytes, done here so tracemalloc can see it.
    with contextlib.suppress(pypdf.errors.LimitReachedError):
        reader = pypdf.PdfReader(io.BytesIO(data))
        for page in reader.pages:
            with contextlib.suppress(pypdf.errors.LimitReachedError):
                page.extract_text()


def _measured(data: bytes) -> tuple[tuple[str | None, str], float, float]:
    # Tracing may already be on (PYTHONTRACEMALLOC, -X tracemalloc): reset the peak rather than
    # read the session's, and leave tracing as it was found.
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    tracemalloc.reset_peak()  # the peak becomes what is traced now, not zero: subtract that
    base, _ = tracemalloc.get_traced_memory()
    started = time.monotonic()
    try:
        _pypdf_reads(data)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not was_tracing:
            tracemalloc.stop()
    seconds = time.monotonic() - started
    return extract_pdf_text(data), (peak - base) / 1e6, seconds


def test_a_hostile_tounicode_cmap_stays_bounded():
    # 1,000,000 entries: 24 KB on disk, 12 MB once inflated. 6.21.4 and 7.2.0 both peaked at
    # 290 MB here; 7.4.2 refuses the map early at about 27 MB.
    data = _hostile_cmap_pdf(1_000_000)
    assert len(data) < 40_000
    (text, reason), peak_mb, seconds = _measured(data)
    assert peak_mb < 100, f"extracting a 24 KB PDF peaked at {peak_mb:.0f} MB"
    assert seconds < 10, f"extracting a 24 KB PDF took {seconds:.1f} s"
    assert text is None
    assert reason == "refused by a safety limit (a reader limit on a page)", reason
    # The map itself is refused (the page's own text, four letters, is under any prose
    # threshold, so the gap above would hold on any pypdf; this is what tells them apart).
    with pytest.raises(pypdf.errors.LimitReachedError):
        pypdf.PdfReader(io.BytesIO(data)).pages[0].extract_text()


def test_pypdf_floor_is_the_one_that_bounds_cmap_work():
    import re

    # The module actually imported, not the installed metadata; the leading release
    # numbers only, so "8.0" or "7.5.0rc1" parse too.
    release = tuple(int(part) for part in re.findall(r"\d+", pypdf.__version__)[:3])
    assert release + (0,) * (3 - len(release)) >= (7, 4, 2)


def test_an_encrypted_pdf_with_a_password_is_an_honest_gap():
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt(user_password="secret", owner_password="owner", algorithm="RC4-128")
    buffer = io.BytesIO()
    writer.write(buffer)
    text, reason = extract_pdf_text(buffer.getvalue())
    assert text is None
    assert reason == "encrypted pdf (password required)"


def test_a_huge_page_count_stays_bounded():
    writer = pypdf.PdfWriter()
    for _ in range(5_000):
        writer.add_blank_page(width=612, height=792)
    buffer = io.BytesIO()
    writer.write(buffer)
    (text, reason), peak_mb, seconds = _measured(buffer.getvalue())
    assert text is None and reason
    assert peak_mb < 200, f"5,000 blank pages peaked at {peak_mb:.0f} MB"
    assert seconds < 60, f"5,000 blank pages took {seconds:.1f} s"


def test_a_large_embedded_stream_the_text_never_uses_stays_bounded():
    # An embedded file that inflates to 50 MB beside a one-line page: text extraction must not
    # decode it.
    content = b"BT /F1 12 Tf 72 720 Td (Hello) Tj ET"
    data = _pdf([
        b"<< /Type /Catalog /Pages 2 0 R /Names << /EmbeddedFiles << /Names [(blob.bin) 6 0 R] >> >> >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Filespec /F (blob.bin) /EF << /F 7 0 R >> >>",
        _stream(b"\0" * 50_000_000, b"/Type /EmbeddedFile "),
    ])
    (_text, reason), peak_mb, seconds = _measured(data)
    assert reason
    assert peak_mb < 40, f"a page beside a 50 MB embedded file peaked at {peak_mb:.0f} MB"
    assert seconds < 10
