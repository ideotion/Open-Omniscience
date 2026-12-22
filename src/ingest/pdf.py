"""
PDF text extraction — HONEST about failure.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Shared by the world-law tracker (many official gazettes publish legislation as
PDFs) and the local PDF-document importer. PDF extraction is unreliable BY
NATURE: a scanned/image PDF carries no text layer, and some PDFs decode to
mojibake. The maintainer's ruling (2026-07-14): try it, but never fabricate a
body. So this module extracts text ONLY when it looks like real prose, and
otherwise returns an honest reason (recorded as the caller's status) so the
failure degrades LOUDLY — never a garbage keyword-poisoning body in the corpus.

It is an OPTIONAL seam: ``pypdf`` ships in the ``[pdf]`` pip extra. A core install
has no extractor, so ``extract_pdf_text`` returns ``(None, "…not installed…")``
and the caller records "no usable text" — never a crash. (Mirrors the
segmentation / analysis optional-seam convention.)
"""

from __future__ import annotations

import importlib.util
import io
import logging
import os
import re
from contextlib import suppress

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

_PDF_MAGIC = b"%PDF-"
# Real document prose is overwhelmingly letters + spaces. A scanned/image PDF
# yields little or no text, and a mis-decoded (mojibake) extraction is mostly
# symbols/control chars. Both must degrade to "no text" — never a fabricated body.
_MIN_CHARS = 200  # matches the law tracker's _MIN_TEXT extraction floor
_MIN_ALPHA_RATIO = 0.55  # of the non-space chars, at least this fraction must be letters
_WS_RE = re.compile(r"[ \t\r\f\v]+")


def pdf_available() -> bool:
    """True if the optional PDF extractor (``pypdf``, the ``[pdf]`` extra) is present.

    A LIGHTWEIGHT importability probe (``find_spec`` only) — it never imports
    pypdf, so a mere availability/status check stays cheap (the segmenter-probe
    convention).
    """
    return importlib.util.find_spec("pypdf") is not None


def looks_like_pdf(data: bytes | None, *, content_type: str = "") -> bool:
    """True if the bytes are a PDF (``%PDF-`` magic) OR the server declared one.

    The magic is authoritative (some servers mislabel the content-type); the
    content-type is only a fallback hint when we have no bytes.
    """
    if data and _PDF_MAGIC in data[:1024]:
        return True
    return "application/pdf" in (content_type or "").lower()


def _looks_like_real_text(text: str) -> bool:
    """The mis-extraction guard: real prose is majority letters.

    A scanned page (empty text) or a mojibake decode (mostly symbols / control
    chars) fails this, so we never store garbage as a document body.
    """
    stripped = text.strip()
    if len(stripped) < _MIN_CHARS:
        return False
    non_space = [c for c in stripped if not c.isspace()]
    if not non_space:
        return False
    alpha = sum(1 for c in non_space if c.isalpha())
    return (alpha / len(non_space)) >= _MIN_ALPHA_RATIO


def extract_pdf_text(
    data: bytes | None, *, min_chars: int = _MIN_CHARS, ocr: bool = False
) -> tuple[str | None, str]:
    """Extract a PDF's visible text, returning ``(text, "ok")`` or ``(None, reason)``.

    Reads the born-digital TEXT LAYER first (exact, instant, never hallucinated).
    When that yields nothing (a scanned/image PDF) AND ``ocr`` is set AND the
    optional OCR fallback is available (the ``[ocr]`` extra + the tesseract
    binary), it falls back to OCR — returning ``(text, "ocr")`` so the caller can
    label the LOWER-TRUST provenance (OCR can mis-read; it is never the
    text-layer's exactness).

    ``reason`` is recorded as the caller's status so every failure mode degrades
    loudly and NEVER stores a fabricated body:
      * not a PDF / empty response;
      * no extractor installed (core install);
      * encrypted / corrupt / unsupported file;
      * a scanned or image-only PDF (no text layer) or a mis-decoded one that
        yields little or no real prose (OCR-off, or OCR unavailable / low
        confidence).
    """
    if not data:
        return None, "empty response"
    if not looks_like_pdf(data):
        return None, "not a pdf"
    if not pdf_available():
        # Ruling L6 (2026-09-15) moved pypdf into the DEFAULT install, so this branch no
        # longer describes an operator who declined an extra — it describes a dependency
        # that did not arrive. The refusal stays (it is the honest degrade, and a
        # stripped environment is a real thing), but it no longer sends the reader to a
        # knob that is already on.
        return None, "pdf extractor not installed (pypdf is missing from this install)"

    result = _read_in_child(data)
    refusal = _refusal_reason(result)
    if refusal is not None:
        return None, refusal

    text = _WS_RE.sub(" ", result.get("text") or "")
    text = "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())
    if len(text.strip()) < min_chars or not _looks_like_real_text(text):
        # No usable text layer (a scanned PDF). Fall back to OCR only when asked
        # and available — otherwise stay honest about the scan.
        if ocr and ocr_available():
            return ocr_pdf(data, min_chars=min_chars)
        return None, "no extractable text (likely a scanned/image pdf)"
    return text, "ok"


# --------------------------------------------------------------------------- #
# The text layer is read in a CHILD PROCESS (row 1276, R1125). A crafted PDF can cost a
# reader gigabytes and minutes per document even on a current pypdf (#2773's reads), and
# these bytes come from imports, from law pages fetched without a click, and from the IPCC
# summaries. The child (``pdf_child.py``, run as a script with ``python -I``) holds no
# database handle, no key and no network; it gets the PDF on stdin, so a kill leaves no
# temporary copy; its memory is capped where the system enforces a cap (setrlimit on
# Linux, a job object on Windows; on macOS the wall clock is the bound, and
# ``PDF_LIMITS_NOTE`` says so); its text comes back over a pipe the parent stops reading
# past a fixed size; and the parent kills it at a wall-clock deadline on every system.
# A document stopped by any of these, or with a page pypdf refused under its own safety
# limits, is REFUSED, never stored as "ok"; one with pages that could not be read is
# refused with how many, never stored as a partial body.
# --------------------------------------------------------------------------- #

REASON_SAFETY_LIMIT = "refused by a safety limit"
REASON_PAGES_UNREADABLE = "pages unreadable"

_CHILD_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_child.py")


def _limit(name: str, default: int) -> int:
    try:
        value = int(float(os.getenv(name, "") or default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def pdf_limits() -> dict[str, int]:
    """The per-document budgets, each overridable by an environment variable."""
    return {
        "seconds": _limit("OO_PDF_MAX_SECONDS", 120),
        "memory_bytes": _limit("OO_PDF_MAX_MEMORY_MB", 1024) * 1024 * 1024,
        "max_pages": _limit("OO_PDF_MAX_PAGES", 5000),
        "max_chars": _limit("OO_PDF_MAX_CHARS", 10_000_000),
    }


PDF_LIMITS_NOTE = (
    "Each PDF is read in a separate process that is stopped after a time limit on every system. "
    "Its memory is capped on Linux and Windows; on macOS the time limit is the only bound."
)


def _child_env() -> dict[str, str]:
    """Only what an interpreter needs to start: never the app's settings, keys or proxies."""
    keep = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _read_in_child(data: bytes) -> dict:
    """Run ``pdf_child.py`` on ``data`` under the budgets. Returns its report, or a parent verdict."""
    import json
    import struct
    import subprocess
    import sys
    import threading

    from src.ingest import child_job

    limits = pdf_limits()
    # The text is capped at max_chars characters; JSON escapes a character to at most 12 bytes.
    max_output = limits["max_chars"] * 12 + 65536
    header = json.dumps(limits).encode("utf-8")
    request = struct.pack(">I", len(header)) + header + data
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        child = subprocess.Popen(  # noqa: S603 - fixed argv: this interpreter and our own script
            [sys.executable, "-I", _CHILD_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_child_env(),
            close_fds=True,
            creationflags=creationflags,
        )
    except OSError as exc:
        log_failure(_LOG, "pdf reader process did not start", exc, level=logging.WARNING)
        return {"parent": "start"}
    # On Windows the cap is set before the child is given the document (it blocks on stdin).
    job = child_job.limit_child_memory(child.pid, limits["memory_bytes"])
    chunks: list[bytes] = []
    state = {"size": 0, "over": False}

    def _drain() -> None:
        assert child.stdout is not None
        while True:
            block = child.stdout.read(65536)
            if not block:
                return
            state["size"] += len(block)
            if state["size"] > max_output:
                state["over"] = True
                with suppress(OSError):
                    child.kill()
                return
            chunks.append(block)

    def _feed() -> None:
        assert child.stdin is not None
        with suppress(OSError):  # the child may stop reading once it has been killed
            child.stdin.write(request)
        with suppress(OSError):
            child.stdin.close()

    reader = threading.Thread(target=_drain, daemon=True)
    writer = threading.Thread(target=_feed, daemon=True)
    reader.start()
    writer.start()
    timed_out = False
    try:
        child.wait(timeout=limits["seconds"] + 5)
    except subprocess.TimeoutExpired:
        timed_out = True
        with suppress(OSError):
            child.kill()
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=10)
    finally:
        reader.join(timeout=10)
        writer.join(timeout=10)
        child_job.close(job)
        if child.stdout is not None:
            with suppress(OSError):
                child.stdout.close()
    if timed_out:
        return {"parent": "time"}
    if state["over"]:
        return {"parent": "size"}
    try:
        report = json.loads(b"".join(chunks).decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        # No report: the child ended without writing one. A memory cap ends a process this way.
        return {"parent": "ended", "returncode": child.returncode}
    if not isinstance(report, dict):
        return {"parent": "ended", "returncode": child.returncode}
    report["memory_capped"] = bool(report.get("memory_limited")) or job is not None
    return report


def _refusal_reason(result: dict) -> str | None:
    """None when every page was read within budget; otherwise the stored reason."""
    parent = result.get("parent")
    if parent == "start":
        return "pdf extraction failed: the reader process did not start"
    if parent in ("time", "size"):
        return f"{REASON_SAFETY_LIMIT} ({'time' if parent == 'time' else 'text size'})"
    if parent == "ended":
        return f"{REASON_SAFETY_LIMIT} (the reader stopped, likely its memory limit)"
    if result.get("error") == "bad request":
        return "pdf extraction failed: the reader refused the request"
    if result.get("encrypted"):
        return "encrypted pdf (password required)"
    if result.get("error"):
        return f"pdf extraction failed: {result['error']}"
    stopped = result.get("stopped")
    if stopped:
        which = {"time": "time", "memory": "memory", "chars": "text size", "pages": "page count",
                 "pdf": "pdf structure"}.get(stopped, "limit")
        return f"{REASON_SAFETY_LIMIT} ({which})"
    if result.get("limited"):
        return f"{REASON_SAFETY_LIMIT} (a page's font map)"
    failed = int(result.get("failed") or 0)
    if failed:
        return f"{failed} of {int(result.get('pages') or 0)} {REASON_PAGES_UNREADABLE}"
    return None


# --------------------------------------------------------------------------- #
# OCR fallback for SCANNED / image-only PDFs (optional [ocr] extra).
#
# pypdf reads the text LAYER of a born-digital PDF; a scan has none. When the
# [ocr] extra (pytesseract + pypdfium2 + Pillow) AND the tesseract system binary
# are present, we render each page and OCR it. HONESTY: OCR is a LOWER-TRUST
# class — it can mis-read characters and, on complex multi-column / table
# layouts, MIS-ORDER text — so (a) the result is tagged "ocr" (never the
# authoritative text; the original PDF is always linked), (b) reading order
# RESPECTS tesseract's block/paragraph segmentation so cleanly-separated columns
# are not fused into run-on lines, and (c) a mean-confidence floor rejects a poor
# scan rather than storing a confident-looking wrong body.
# --------------------------------------------------------------------------- #

_OCR_SCALE = 3.0  # ~216 DPI render — enough for body text, bounded for memory


def _ocr_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def ocr_available() -> bool:
    """True if the OCR fallback ([ocr] extra + the tesseract binary) is usable.

    ``OO_PDF_OCR=0`` force-disables it. A lightweight probe — importability
    (``find_spec``) + a ``tesseract`` binary on PATH — so it never imports the
    heavy libs merely to answer (the segmenter-probe convention). pytesseract
    shells out to the tesseract binary, so its presence is required, not just the
    Python wrappers.
    """
    if os.getenv("OO_PDF_OCR", "1") == "0":
        return False
    if not all(importlib.util.find_spec(m) for m in ("pytesseract", "pypdfium2", "PIL")):
        return False
    import shutil

    return shutil.which("tesseract") is not None


def _reconstruct_ocr_text(data: dict) -> tuple[str, float]:
    """Rebuild reading order from tesseract's ``image_to_data`` result, RESPECTING
    its block / paragraph / line segmentation — so a multi-column layout is not
    flattened into left-right-fused lines. Returns ``(text, mean_confidence)``.

    Words are emitted in tesseract's order; a NEW LINE starts on a line change and
    a BLANK LINE on a paragraph/block change. So when tesseract segments the
    columns into separate blocks (the common clean case) each column stays a
    contiguous run — never interleaved with the next column. Mean per-word
    confidence (ignoring tesseract's ``-1`` non-text markers) is the honesty
    signal a poor/complex scan is caught by.
    """
    texts = list(data.get("text") or [])
    n = len(texts)

    def _col(name: str) -> list:
        v = list(data.get(name) or [])
        return v + [0] * (n - len(v))

    block, par, line, conf = _col("block_num"), _col("par_num"), _col("line_num"), _col("conf")
    parts: list[str] = []
    confs: list[float] = []
    prev: tuple | None = None
    for i in range(n):
        try:
            c = float(conf[i])
        except (TypeError, ValueError):
            c = -1.0
        if c >= 0:
            confs.append(c)
        word = (texts[i] or "").strip()
        if not word:
            continue
        cur = (block[i], par[i], line[i])
        if prev is not None:
            if cur[:2] != prev[:2]:
                parts.append("\n\n")  # new paragraph / block (e.g. the next column)
            elif cur[2] != prev[2]:
                parts.append("\n")  # new line within the same block
            else:
                parts.append(" ")  # same line
        parts.append(word)
        prev = cur
    text = re.sub(r"[ \t]+", " ", "".join(parts))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    mean_conf = (sum(confs) / len(confs)) if confs else 0.0
    return text, mean_conf


def ocr_pdf(
    data: bytes | None, *, min_chars: int = _MIN_CHARS, lang: str | None = None,
    max_pages: int | None = None,
) -> tuple[str | None, str]:
    """OCR a scanned PDF, returning ``(text, "ocr")`` or ``(None, reason)``.

    Renders each page (pypdfium2) and OCRs it (tesseract), reconstructing reading
    order per :func:`_reconstruct_ocr_text` (column-respecting) and rejecting a
    scan whose mean confidence is below the floor (``OO_PDF_OCR_MIN_CONF``,
    default 50) — an honest gap beats a confident wrong body. Bounded to
    ``OO_PDF_OCR_MAX_PAGES`` (default 50) pages since OCR is slow.
    """
    if not data:
        return None, "empty response"
    if not looks_like_pdf(data):
        return None, "not a pdf"
    if not ocr_available():
        return None, "ocr not available (install the [ocr] extra + the tesseract binary)"
    lang = lang or (os.getenv("OO_PDF_OCR_LANG", "") or "eng")
    max_pages = max_pages or int(_ocr_env("OO_PDF_OCR_MAX_PAGES", 50.0))
    min_conf = _ocr_env("OO_PDF_OCR_MIN_CONF", 50.0)
    try:
        import pypdfium2 as pdfium
        import pytesseract
        from pytesseract import Output
    except Exception as exc:  # noqa: BLE001 - optional seam, never a crash
        return None, f"ocr import failed: {type(exc).__name__}"

    page_texts: list[str] = []
    page_confs: list[float] = []
    try:
        pdf = pdfium.PdfDocument(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001 - corrupt/unsupported → honest gap
        log_failure(_LOG, "ocr render open failed", exc, level=logging.DEBUG)
        return None, f"ocr failed to open pdf: {type(exc).__name__}"
    try:
        pages = min(len(pdf), max(1, max_pages))
        for pno in range(pages):
            try:
                bitmap = pdf[pno].render(scale=_OCR_SCALE)
                image = bitmap.to_pil()
                tdata = pytesseract.image_to_data(image, lang=lang, output_type=Output.DICT)
                ptext, pconf = _reconstruct_ocr_text(tdata)
                if ptext:
                    page_texts.append(ptext)
                    page_confs.append(pconf)
            except Exception:  # noqa: BLE001 - one bad page must not lose the rest
                continue
    finally:
        with suppress(Exception):
            pdf.close()

    text = re.sub(r"\n{3,}", "\n\n", "\n\n".join(t for t in page_texts if t)).strip()
    mean_conf = (sum(page_confs) / len(page_confs)) if page_confs else 0.0
    if len(text) < min_chars or not _looks_like_real_text(text):
        return None, "no extractable text (blank or unreadable scan)"
    if mean_conf < min_conf:
        return None, f"low-confidence OCR ({mean_conf:.0f}%) — likely a complex layout or poor scan"
    return text, "ocr"
