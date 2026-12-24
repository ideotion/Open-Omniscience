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
import tempfile
import threading
from contextlib import suppress
from typing import Any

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
    # Counted, never listed: a list of every character of a 4-million-character body costs
    # hundreds of MB in the app's own process (row 1276's reads measured 540 MB).
    non_space = alpha = 0
    for c in stripped:
        if not c.isspace():
            non_space += 1
            if c.isalpha():
                alpha += 1
    if not non_space:
        return False
    return (alpha / non_space) >= _MIN_ALPHA_RATIO


def extract_pdf_text(
    data: bytes | None, *, min_chars: int = _MIN_CHARS, ocr: bool = False, fetched: bool = True
) -> tuple[str | None, str]:
    """Extract a PDF's visible text, returning ``(text, "ok")`` or ``(None, reason)``.

    Reads the born-digital TEXT LAYER first (exact, instant, never hallucinated).
    When that yields nothing (a scanned/image PDF) AND ``ocr`` is set AND the
    optional OCR fallback is available (the ``[ocr]`` extra + the tesseract
    binary), it falls back to OCR — returning ``(text, "ocr")`` so the caller can
    label the LOWER-TRUST provenance (OCR can mis-read; it is never the
    text-layer's exactness).

    ``fetched``: whether the document came from the network. Going offline ends the reader of one that did (row 1337).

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

    result = _read_in_child(data, fetched=fetched)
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
# Linux, a job object on Windows; on macOS the wall clock is the bound, as docs/SECURITY.md
# says); it may start no program; its text comes back over a pipe the parent stops reading
# past a fixed size; and the parent kills it at a wall-clock deadline on every system.
# A document stopped by any of these, or with a page pypdf refused under its own safety
# limits, is REFUSED, never stored as "ok"; one with pages that could not be read is
# refused with how many, never stored as a partial body.
# --------------------------------------------------------------------------- #

REASON_SAFETY_LIMIT = "refused by a safety limit"
REASON_PAGES_UNREADABLE = "pages unreadable"
REASON_READER_ENDED = "pdf extraction failed: the reader process ended unexpectedly"
# The three refusals above, matched whole (never a substring a remote error message could carry),
# so the law status badge (src/api/law.py) can say "not fully read" (R1126).
_NOT_FULLY_READ = re.compile(
    r"refused by a safety limit \([a-z' ]+\)|\d+ of \d+ pages unreadable"
    r"|pdf extraction failed: the reader process ended unexpectedly \(code (-?\d+|unknown)\)"
)


def reader_ended(reason: str) -> bool:
    """Whether ``reason`` says that the reader process ended before it answered: also what an airplane press, which ends the readers of fetched documents, leaves."""
    return reason.startswith(REASON_READER_ENDED)


def is_not_fully_read(status: str) -> bool:
    """Whether a lower-cased status line is one of this reader's refusals."""
    return _NOT_FULLY_READ.fullmatch(status) is not None

_CHILD_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_child.py")


def _limit(name: str, default: int, ceiling: int) -> int:
    """A positive whole number from the environment, at most ``ceiling``; else ``default``."""
    try:
        value = int(float(os.getenv(name, "") or default))
    except (TypeError, ValueError, OverflowError):
        return default
    return min(value, ceiling) if value > 0 else default


def pdf_limits() -> dict[str, int]:
    """The per-document budgets, each overridable by an environment variable (and bounded)."""
    return {
        "seconds": _limit("OO_PDF_MAX_SECONDS", 120, 3600),
        "memory_bytes": _limit("OO_PDF_MAX_MEMORY_MB", 1024, 16384) * 1024 * 1024,
        "max_pages": _limit("OO_PDF_MAX_PAGES", 5000, 100_000),
        "max_chars": _limit("OO_PDF_MAX_CHARS", 4_000_000, 20_000_000),
    }


def _child_env(tmpdir: str | None = None) -> dict[str, str]:
    """Only what an interpreter needs to start: never the app's settings, keys or proxies."""
    keep = ("PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    if tmpdir:
        # A directory of the call's own, removed afterwards whatever the child did.
        env["TMPDIR"] = env["TEMP"] = env["TMP"] = tmpdir
    return env


def _child_interpreter() -> str | None:
    """The interpreter to run the child with, or None when none can be run safely.

    On Windows a virtual environment's ``python.exe`` is a launcher that starts the real
    interpreter as ITS child, which would sit outside the memory job; so the base interpreter
    is run directly (pypdf's directory is passed in the request), and when it cannot be found
    the reader is refused rather than run through the launcher.
    """
    import sys

    if os.name == "nt" and sys.prefix != sys.base_prefix:
        base = getattr(sys, "_base_executable", "") or ""
        return base if base and base != sys.executable and os.path.isfile(base) else None
    return sys.executable


def _pypdf_path() -> str:
    """The directory pypdf is installed in, without importing it into the app's process."""
    try:
        spec = importlib.util.find_spec("pypdf")
    except (ImportError, ValueError):
        return ""
    locations = list(getattr(spec, "submodule_search_locations", None) or [])
    return os.path.dirname(os.path.abspath(locations[0])) if locations else ""


# At most two readers at once: the law tracker, an import and an IPCC fetch can coincide,
# and each child may use up to the memory budget.
_CHILDREN = threading.BoundedSemaphore(2)

_CPU_SIGNAL = 24  # SIGXCPU: the child's own CPU-time limit


#: The readers running now, each with whether its document was fetched (a law, a report) or is a file of the person's own.
_LIVE: dict[Any, bool] = {}
_LIVE_LOCK = threading.Lock()


def end_children(*, fetched_only: bool = False) -> None:
    """Kill the readers running now, without waiting: every one for the emergency wipe, those of fetched documents when the app goes offline (row 1337).
    Each reads as a reader that ended (``REASON_READER_ENDED``): nothing is stored from it."""
    with _LIVE_LOCK:
        live = list(_LIVE.items())
    for child, fetched in live:
        if fetched or not fetched_only:
            with suppress(OSError):
                child.kill()  # the process only: it may start none, and ``Popen`` never signals a number it has reaped


def _read_in_child(data: bytes, *, fetched: bool = True) -> dict:
    """Run ``pdf_child.py`` on ``data`` under the budgets. Returns its report, or a parent verdict."""
    import json
    import subprocess

    from src.ingest import child_job

    limits = pdf_limits()
    # The text is capped at max_chars characters; JSON escapes a character to at most 12 bytes.
    max_output = limits["max_chars"] * 12 + 65536
    header = json.dumps({**limits, "pypdf_path": _pypdf_path()}).encode("utf-8")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    # Callers expect a reason, never an exception: anything unexpected here (no temporary
    # directory on a full disk, a thread that cannot start) is a reader that could not be run.
    try:
        with _CHILDREN, tempfile.TemporaryDirectory(prefix="oo-pdf-", ignore_cleanup_errors=True) as tmpdir:
            interpreter = _child_interpreter()
            if interpreter is None:
                _LOG.warning("pdf reader: no base interpreter for this virtual environment; not run")
                return {"parent": "start"}
            try:
                # One attempt. -I -S: no environment variables, no user site and no
                # site-packages, so the child sees the standard library and the directory the
                # parent names for pypdf.
                child = subprocess.Popen(  # noqa: S603 - fixed argv: an interpreter and our own script
                    [interpreter, "-I", "-S", _CHILD_SCRIPT],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=_child_env(tmpdir),
                    cwd=tmpdir,
                    close_fds=True,
                    creationflags=creationflags,
                    start_new_session=os.name != "nt",
                )
            except OSError as exc:
                log_failure(_LOG, "pdf reader process did not start", exc, level=logging.WARNING)
                return {"parent": "start"}
            with _LIVE_LOCK:
                _LIVE[child] = fetched
            try:
                from src.ingest import kill_switch_active
                from src.safety.children import may_start

                if (fetched and kill_switch_active()) or not may_start():
                    child.kill()  # it waited for its turn while the app went offline or was wiped; registered first, so a press from here on finds it (row 1337)
                return _run_child(child, child_job, data, header, limits, max_output)
            finally:
                with _LIVE_LOCK:
                    _LIVE.pop(child, None)
    except Exception as exc:  # noqa: BLE001 - never an exception to the caller, always a reason
        log_failure(_LOG, "pdf reader could not be run", exc, level=logging.WARNING)
        return {"parent": "start"}


def _kill(child) -> None:
    """Kill the child and anything it started (its own session on POSIX; the job on Windows)."""
    import signal

    if os.name != "nt":
        with suppress(OSError):
            os.killpg(child.pid, signal.SIGKILL)
    with suppress(OSError):
        child.kill()


def _run_child(child, child_job, data: bytes, header: bytes, limits: dict, max_output: int) -> dict:
    import json
    import struct
    import subprocess

    # On Windows the cap is set before the child is given the document (it blocks on stdin).
    job = child_job.limit_child_memory(child.pid, limits["memory_bytes"])
    if os.name == "nt" and job is None:
        _LOG.warning("pdf reader: the memory cap could not be applied; the time limit still holds")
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
                    child.kill()  # the process only: the main thread may be reaping it now
                return
            chunks.append(block)

    def _feed() -> None:
        assert child.stdin is not None
        with suppress(OSError):  # the child may stop reading once it has been killed
            child.stdin.write(struct.pack(">I", len(header)) + header)
            child.stdin.write(data)
        with suppress(OSError):
            child.stdin.close()

    timed_out = False
    threads = [threading.Thread(target=_drain, daemon=True, name="oo-pdf-read"),
               threading.Thread(target=_feed, daemon=True, name="oo-pdf-feed")]
    try:
        for thread in threads:
            thread.start()
        try:
            child.wait(timeout=limits["seconds"] + 5)
        except subprocess.TimeoutExpired:
            timed_out = True
    finally:
        try:
            # Every way out of here, an exception included, ends the child before the pipes
            # close. Its group is signalled only while it is unreaped; a normal exit needs none,
            # since the child may start no program.
            if child.poll() is None:
                _kill(child)
                with suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=10)
            for thread in threads:
                if thread.ident is not None:
                    thread.join(timeout=10)
        finally:
            child_job.close(job)
            for pipe in (child.stdout, child.stdin):
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()
    if timed_out:
        return {"parent": "time"}
    if state["over"]:
        return {"parent": "size"}
    try:
        report = json.loads(b"".join(chunks).decode("ascii"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        report = None
    chunks.clear()
    checked = _checked_report(report, limits["max_chars"])
    if checked is None:
        # No usable report: the child ended without writing one.
        return {"parent": "ended", "returncode": child.returncode}
    return checked


_STOPS = frozenset({"time", "memory", "chars", "pages", "pdf"})


def _checked_report(report, max_chars: int) -> dict | None:
    """The child's report with every field of the expected type, or None.

    The child is our own script, but it parses hostile bytes; a report that does not have the
    shape it writes is treated as no report at all.
    """
    if not isinstance(report, dict):
        return None
    out: dict = {}
    for key in ("pages", "read", "failed", "limited"):
        value = report.get(key, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        out[key] = value
    text = report.get("text", "")
    stopped = report.get("stopped")
    error = report.get("error")
    if not isinstance(text, str) or (stopped is not None and stopped not in _STOPS):
        return None
    if error is not None and (not isinstance(error, str) or len(error) > 80):
        return None
    if len(text) > max_chars + out["pages"]:
        stopped = "chars"
        text = ""
    # A lone surrogate (a font map can produce one) cannot be stored as UTF-8: replace it.
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")
    out.update(text=text, stopped=stopped, error=error, encrypted=report.get("encrypted") is True)
    return out


def _refusal_reason(result: dict) -> str | None:
    """None when every page was read within budget; otherwise the stored reason."""
    parent = result.get("parent")
    if parent == "start":
        return "pdf extraction failed: the reader process did not start"
    if parent in ("time", "size"):
        return f"{REASON_SAFETY_LIMIT} ({'time' if parent == 'time' else 'text size'})"
    if parent == "ended":
        code = result.get("returncode")
        if isinstance(code, int) and code == -_CPU_SIGNAL:
            return f"{REASON_SAFETY_LIMIT} (time)"  # the child's own CPU-time limit: ours
        # Any other end without a report (a crash, a signal we did not send) is not named as
        # one of our limits: we did not see which it was.
        return f"{REASON_READER_ENDED} (code {code if isinstance(code, int) else 'unknown'})"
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
        return f"{REASON_SAFETY_LIMIT} (a reader limit on a page)"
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

    from src.safety.children import may_start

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
            if not may_start():
                return None, REASON_READER_ENDED  # an emergency wipe (row 1337): the engine is a child too, one for every page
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
