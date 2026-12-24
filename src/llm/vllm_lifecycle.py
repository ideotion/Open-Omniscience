"""
vLLM lifecycle: detect / start / stop / install / default-model download / context
auto-tune (B2, 2026-07-24 field-feedback Session B).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

vLLM is a MANAGED EXTERNAL PROCESS, exactly like Ollama -- never a core
dependency (torch stays banned from ``pyproject.toml``). This module owns:

  * a dedicated venv under the data dir (never the app's own interpreter/venv --
    torch/CUDA must never leak into the core install);
  * a marker file proving a completed install (never a subprocess probe on every
    health check -- ``is_installed()`` is a cheap file-existence check);
  * starting/stopping the OpenAI-compatible server as a subprocess bound to
    loopback;
  * the context-size auto-tune math (``compute_server_args``), pure + testable;
  * the consented, task-manager-visible install job (drags torch/CUDA, multi-GB
    -- disclosed BEFORE consent, never silently downloaded).

RULED (A12, §8 out-of-scope): vLLM's CPU mode is NOT viable on this project's
fleet and must never be presented as an option -- ``start()`` REFUSES outright
when no GPU is detected, pointing at Ollama instead. This is the honest
"CPU-only machine + install attempt -> refusal, not a doomed install" (B2.3).

Nothing here is GPU-verified in this sandbox (no GPU present) -- the mechanism
is proven with an injectable runner (tests never spawn a real subprocess); a
maintainer on the GPU-equipped VM (per A12's hardware ground truth) is the
live-validation gate, stated honestly in every status payload's absence of a
fabricated "verified" claim.
"""

from __future__ import annotations

import json
import logging
import math
import os
import platform
import re
import shutil
import signal
import subprocess  # noqa: S404 - fixed argv, no shell; every call site documents why
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from src.llm.weights_pin import PinMismatch as _PinMismatch
from src.monitoring.secret_scrub import log_failure, record_text, scrubbed
from src.paths import data_dir
from src.safety.file_lock import atomic_replace, file_lock

_LOG = logging.getLogger(__name__)

# The exact version verified against PyPI's JSON API 2026-07-25 (this sandbox can
# reach pypi.org; huggingface.co/docs.vllm.ai were blocked, so verification stopped
# at what was reachable). Bump only after re-verifying against
# https://pypi.org/pypi/vllm/json -- never guessed (the fabricated-endpoint burn).
# 2026-07-25: confirmed 0.26.0 is the current release on PyPI (non-yanked,
# uploaded the same day) -- one release ahead of the previously-pinned 0.25.1,
# which was correct as of ITS OWN verification date and simply went stale by a
# day (vLLM ships fast). Re-verified the wheel SHAPE is unchanged: both 0.25.1
# and 0.26.0 publish only `cp38-abi3-manylinux_2_28_{x86_64,aarch64}` wheels +
# a source sdist -- LINUX ONLY, no macOS/Windows wheel at all (see
# platform_support() below, added the same day this was caught).
VLLM_VERIFIED_VERSION = "0.26.0"
VLLM_VERIFIED_AS_OF = "2026-07-25"
#: Row 620: the lowest Jinja2 the vLLM venv may resolve. vLLM renders a model's chat template (data in the model's own files,
#: a restored backup's included) through Jinja's sandbox on every chat request, and the sandbox's known escapes are fixed only
#: from here: GHSA-cpwx-vrp4-4pq7 / CVE-2025-27516 (``|attr`` reaching ``str.format``, fixed in 3.1.6) and
#: GHSA-q2x7-8rv6-6q7h / CVE-2024-56326 (indirect ``str.format`` calls, fixed in 3.1.5). Read 2026-12-02 from osv.dev and the
#: GitLab advisory database; nothing later than 3.1.6 was listed. Installed beside vLLM in the same resolve, never a second step.
JINJA2_FLOOR = "3.1.6"
JINJA2_FLOOR_AS_OF = "2026-12-02"
_VENV_FLOORS: tuple[str, ...] = (f"jinja2>={JINJA2_FLOOR}",)

DEFAULT_HOST = "127.0.0.1"

# A disclosed ESTIMATE, never a precise fabricated figure: vLLM pulls torch + CUDA
# runtime wheels alongside itself, a well-known heavy combination. Shown to the
# operator BEFORE consenting to install (B2.3).
ESTIMATED_INSTALL_SIZE_NOTE = (
    "several GB (typically 5-10 GB combined: vLLM + torch + the CUDA runtime "
    "wheels) -- an estimate, not a measured figure; the actual download size "
    "depends on your platform and is shown by pip as it runs."
)

# --- Install resource floors (V2, 2026-07-29) ------------------------------- #
# DERIVED, not guessed: ESTIMATED_INSTALL_SIZE_NOTE above puts the download at
# 5-10 GB, and pip holds each wheel AND its unpacked contents at the same time,
# so peak usage sits materially above the download size. Below this floor the
# install CANNOT succeed, which is why it is a HARD refusal that no
# acknowledgement overrides.
INSTALL_DISK_FLOOR_BYTES = 15 * 1024**3

# A DISCLOSED HEURISTIC, never a sourced requirement. vLLM's serving process
# needs host RAM for the Python process, the CUDA context and the model-loading
# path, on TOP of GPU VRAM -- but no minimum has been measured for this
# project's fleet, and this project does not assert thresholds it cannot source.
# So below this floor the operator is WARNED with the real number and must
# acknowledge; they are never refused, because they may know something this
# check does not.
LOW_RAM_WARN_BYTES = 8 * 1024**3

# Bounded tail of pip output, used for BOTH failure CLASSIFICATION (the other
# half of the CLAUDE.md:519-520 lesson: "point TMPDIR at the install volume +
# classify disk-full vs network failures honestly") and the V3 attempt journal.
# Bounded by construction -- a multi-GB install emits a lot of lines and none of
# them may accumulate.
_OUTPUT_TAIL_LINES = 50
_OUTPUT_LINE_CHARS = 400
_ENOSPC_MARKERS = ("no space left on device", "errno 28")

#: The OTHER half of the recorded "classify disk-full vs network failures honestly"
#: rule, which had only ever been built for disk. Two field installs aborted on this
#: after 22 and 76 minutes, and the operator's report was "aborted for unknown
#: reasons" -- the cause was in the journal's captured output and never on a surface.
_NET_TIMEOUT_MARKERS = ("network timeout", "uv_http_timeout", "timed out", "read timeout")

#: How much of the installer's own last output rides an UNCLASSIFIED failure message.
#: Bounded so a runaway progress bar cannot become the error text, and large enough to
#: carry uv's multi-line error block (a `x Failed to ...` with its indented reasons).
_ERROR_TAIL_LINES = 8
_ERROR_TAIL_CHARS = 600

# RAM-backed filesystems (mirrors forensics._VOLATILE_FS): pip unpacking multi-GB
# wheels into one of these is the Errno-28-while-df-reports-free-disk condition.
_VOLATILE_FILESYSTEMS = frozenset({"tmpfs", "ramfs"})


class VllmLifecycleError(Exception):
    """Base class for vLLM lifecycle failures (install/start/stop)."""


class VllmUnsupportedError(VllmLifecycleError):
    """No GPU detected -- vLLM's CPU mode is not viable on this fleet (RULED)."""


# --------------------------------------------------------------------------- #
#  Paths + the install marker
# --------------------------------------------------------------------------- #
def venv_dir() -> Path:
    """The dedicated vLLM venv -- NEVER the app's own interpreter (isolates
    torch/CUDA from core; a broken vLLM install can never break the app)."""
    override = os.getenv("OO_VLLM_VENV_DIR")
    return Path(override) if override else (data_dir() / "vllm_venv")


def _marker_path() -> Path:
    return venv_dir() / ".oo_vllm_installed.json"


def server_log_path() -> Path:
    """Where the vLLM server's own stdout/stderr is captured.

    Field report 2026-07-29: a maintainer set a HuggingFace model, clicked start, and
    got "doesn't work" with nothing to act on. Root cause was here -- the server was
    spawned with stdout AND stderr to DEVNULL, so every startup failure (a gated or
    misspelled repo id, a missing HF token, and above all a CUDA OOM when the weights
    do not fit the card) killed the process SILENTLY. The UI could then only report
    "not running", forever, with no way to learn why.

    A server whose failures are invisible is not diagnosable, and this project's rule
    is to degrade LOUDLY. The log is truncated at each start so it always describes the
    CURRENT attempt rather than accumulating unboundedly.
    """
    return venv_dir() / "server.log"


# How much of the server log the status payload carries, from EACH END. Bounded so
# the Settings panel never has to render a multi-megabyte field.
#
# BOTH ends, because the root cause can be at either (field report 2026-08-02). This
# used to keep only the tail, on the stated assumption that "a CUDA OOM message puts
# the actionable numbers at the END". That is true when a RUNNING server dies, and
# exactly false for the failure that actually reached the field: vLLM's EngineCore is
# a CHILD process, so it prints its own traceback FIRST and the parent APIServer then
# dumps ~20 KB of its own stack ending in the words "See root cause above." The
# retained tail was therefore guaranteed to hold the useless half. The operator's
# bundle showed precisely that -- 29,855 bytes of log, the last 8,000 kept, and the
# reason the server died sitting in the 21,855 that were thrown away.
_LOG_HEAD_BYTES = 8000
#: Status polling only: a live log larger than this is not scanned whole on every poll. This protects the COST OF A POLL (measured: the per-line scrub
#: takes about 1.1 s on 16 MB and about 0.14 s on 2 MB, against 0.07 s for the bounded read of both ends; a long-running
#: server's access log can reach hundreds of MB, and /api/llm/vllm/status is polled), not the passphrase: the head and the tail are still
#: scrubbed from a line boundary and the middle is counted and stated as not scanned. The Diagnostics bundle's ``server_log`` member is
#: read through status() and so is bounded the same way; only its failed-log member (``newest_failed_start_log``) is read whole.
_STATUS_LOG_SCAN_BYTES = 2_000_000
#: Extra bytes read before the tail window when a big log is not scanned whole, so the window starts on a line boundary.
_TAIL_ALIGN_MARGIN = 1_000_000
#: The most of ONE line that is ever held in memory at once (a copy each as bytes, text, stripped text, scrubbed text and bytes again, so
#: about five times this). It protects MEMORY, not the passphrase: a runaway progress bar writes megabytes with no newline. A line longer than
#: this is not shown, in whole or in part; a marker that counts its bytes stands in its place.
_MAX_LINE_BYTES = 1_000_000
_LOG_TAIL_BYTES = 8000


def _read_line(fh) -> tuple[bytes, int | None]:
    """One line of a binary file with at most ``_MAX_LINE_BYTES`` held: ``(line, None)``, or ``(b"", n)`` for a line of ``n`` bytes that was
    too long to hold (the rest of it is read in pieces and dropped), or ``(b"", None)`` at the end of the file."""
    piece = fh.readline(_MAX_LINE_BYTES)
    if len(piece) < _MAX_LINE_BYTES or piece.endswith(b"\n"):
        return piece, None
    n = len(piece)
    while True:
        nxt = fh.readline(_MAX_LINE_BYTES)
        if not nxt:
            return (piece, None) if n == len(piece) else (b"", n)  # exactly the bound at the end of the file is a whole line
        n += len(nxt)
        if len(nxt) < _MAX_LINE_BYTES or nxt.endswith(b"\n"):
            return b"", n


def _scrubbed_lines(fh, held: list[int] | None = None) -> Iterator[bytes]:
    """The lines of a binary file, each taken through the scrub whole (its line ending kept aside) and re-encoded. Every byte that comes out
    of here has been scrubbed; a line too long to hold comes out as a marker that counts its bytes.

    ``held`` is for a log a running server is still writing: its last line may be unfinished (the server's output is block-buffered, so a
    write can stop inside a key), and a half line is a fragment no scrub can recognise. With a list given, an unterminated last line is not
    emitted; its byte count is appended to ``held``."""
    while True:
        piece, big = _read_line(fh)
        if big is not None:
            yield f"[a line of {big:,} bytes is not shown: it is too long to check for the passphrase in one piece]\n".encode()
            continue
        if not piece:
            return
        if held is not None and not piece.endswith((b"\n", b"\r")):
            held.append(len(piece))
            return
        line = piece.decode("utf-8", errors="replace")
        body = line.rstrip("\r\n")
        yield (scrubbed(body) + line[len(body):]).encode("utf-8")


def _scrubbed_log_ends(
    path: Path,
    *,
    head_cap: int,
    keep: int,
    scan_bound: int | None = None,
    hold_unfinished: bool = False,
) -> dict:
    """Stream a log line by line through the scrub, keeping its first ``head_cap`` bytes and its last ``keep`` bytes.

    Every byte is counted and none is withheld: ``file_size`` is the file's size on disk, ``scrubbed_bytes`` the scrubbed text's length
    (``None`` when the middle was not scanned, see ``scan_bound``; it differs from the file size wherever a key, an invalid byte or an
    overlong line was replaced). The scrub sees one WHOLE line before any cut, so a key that straddles a head or tail cut keeps no prefix; a
    passphrase that itself holds a line break cannot match across two lines, which is a stated limit. When the middle is not scanned the tail
    starts at or after where the head stopped, so no text is shown twice, and ``gap_bytes`` is the file bytes between them.
    ``tail_note`` says why the tail is empty when a big log's last stretch holds no line boundary to start from; ``held_back_bytes`` counts
    an unfinished last line kept out while the server is still writing (``hold_unfinished``). May raise OSError."""
    file_size = path.stat().st_size
    head = bytearray()
    # (scrubbed line, file offset where it ends): the offsets say how many FILE bytes lie between the head and the tail
    window: deque[tuple[bytes, int]] = deque()
    window_bytes = 0
    window_from = 0  # file offset where the oldest line still in the window starts
    total = 0
    held: list[int] | None = [] if hold_unfinished else None

    def _push(out: bytes, end: int) -> None:
        nonlocal window_bytes, window_from
        window.append((out, end))
        window_bytes += len(out)
        while window and window_bytes - len(window[0][0]) >= keep:
            gone, window_from = window.popleft()
            window_bytes -= len(gone)

    whole = scan_bound is None or file_size <= scan_bound
    tail_note = None
    gap = None
    with path.open("rb") as fh:
        head_end = 0
        for out in _scrubbed_lines(fh, held):
            total += len(out)
            if len(head) < head_cap:
                head += out[: head_cap - len(head)]
            if not whole and (len(head) >= head_cap or fh.tell() >= (scan_bound or 0)):
                head_end = fh.tell()
                break
            _push(out, fh.tell())
        else:
            head_end = fh.tell()
        if not whole:
            window.clear()
            window_bytes = 0
            start = max(0, file_size - keep - _TAIL_ALIGN_MARGIN)
            if start <= head_end:
                start = head_end  # already on a line boundary, and nothing is shown twice
                fh.seek(start)
            else:
                fh.seek(start)
                _read_line(fh)  # the partial line the seek landed in, dropped whole; the window starts on a line boundary
            window_from = fh.tell()
            held = [] if hold_unfinished else None
            for out in _scrubbed_lines(fh, held):
                _push(out, fh.tell())
            joined = b"".join(w[0] for w in window)
            if not window and file_size > head_end and not held:
                tail_note = (
                    "the end of the log has no line break to start from within the part read (one long line, for example a progress "
                    "bar), so no tail is shown; the byte counts above are the file's"
                )
            # file bytes between the head and the tail; the part of the oldest tail line that the byte cut drops is counted at its scrubbed length
            gap = max(0, window_from - head_end) + max(0, len(joined) - keep)
    joined = b"".join(w[0] for w in window)
    return {
        "file_size": file_size,
        "scrubbed_bytes": total if whole else None,
        "head": bytes(head),
        "tail": joined[-keep:],
        "whole": whole,
        "tail_note": tail_note,
        "gap_bytes": gap,
        "held_back_bytes": held[0] if held else 0,
    }


def _held_back_note(ends: dict) -> dict:
    """The additive keys that say an unfinished last line was kept out of a live log (empty when nothing was)."""
    n = ends.get("held_back_bytes") or 0
    if not n:
        return {}
    return {
        "held_back_bytes": n,
        "held_back_note": f"the last {n:,} bytes are an unfinished line, held back while the server is still writing: a half line cannot be checked for the passphrase",
    }


def server_log_tail(
    *,
    limit: int = _LOG_TAIL_BYTES,
    head_limit: int = _LOG_HEAD_BYTES,
    scan_bound: int | None = None,
) -> dict:
    """Both ends of the last server start's output, for the UI and the diagnostics
    bundle. Degrades to a stated absence -- never an empty string that would read as
    "the server said nothing wrong".

    ``tail`` keeps its meaning (the last bytes) so existing readers are unaffected;
    ``head`` and ``elided_bytes`` are additive. When the whole file fits, ``head`` is
    absent rather than a duplicate of ``tail`` -- a reader must never be shown the same
    text twice and left to wonder whether the server said it twice.

    ``bytes`` is the file's size on disk; ``scrubbed_bytes`` is the scrubbed text's length, which differs wherever a key, an invalid byte or an overlong line was replaced.
    ``scan_bound`` is for status polling only (see ``_STATUS_LOG_SCAN_BYTES``): a log above it has its middle counted, not scanned,
    and says so with ``scanned_whole: False``."""
    p = server_log_path()
    try:
        if not p.is_file():
            return {"available": False, "reason": "no server log yet (never started here)"}
        # scrubbed on READ, line by line, BEFORE the head/tail cut: the live log is the server's own output and can echo a path, a URL or a config line
        ends = _scrubbed_log_ends(p, head_cap=head_limit, keep=limit, scan_bound=scan_bound, hold_unfinished=process_alive())
        size = ends["file_size"]
        tail = ends["tail"]
        if ends["whole"] and ends["scrubbed_bytes"] <= limit:
            return {
                "available": True,
                "path": str(p),
                "bytes": size,
                "scrubbed_bytes": ends["scrubbed_bytes"],
                "scanned_whole": True,
                "truncated": False,
                "elided_bytes": 0,
                "tail": tail.decode("utf-8", errors="replace"),
                **_held_back_note(ends),
            }
        if ends["whole"]:
            head = ends["head"][: min(head_limit, max(0, ends["scrubbed_bytes"] - limit))]
            elided = ends["scrubbed_bytes"] - len(head) - limit
        else:
            head = ends["head"]
            elided = ends["gap_bytes"] or 0
        return {
            "available": True,
            "path": str(p),
            "bytes": size,
            "scrubbed_bytes": ends["scrubbed_bytes"],
            "scanned_whole": ends["whole"],
            "truncated": True,
            # Stated, never implied: a reader must be able to tell that the two halves
            # are not contiguous, and by how much.
            "elided_bytes": elided,
            "head": head.decode("utf-8", errors="replace"),
            "tail": tail.decode("utf-8", errors="replace"),
            **({"tail_note": ends["tail_note"]} if ends["tail_note"] else {}),
            **_held_back_note(ends),
        }
    except OSError as exc:
        log_failure(_LOG, "could not read the vLLM server log", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the status poll and the UI; the log keeps the detail.
        return {"available": False, "reason": "could not read the server log (see the log)"}


#: Fatal signatures, MOST SPECIFIC FIRST -- the cause, then the generic wrappers around
#: it. Order is the whole design: "Engine core initialization failed. See root cause
#: above." matches too, and matching it first would hand back the sentence that says the
#: answer is somewhere else.
_FATAL_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    (
        "cuda-oom",
        "CUDA error: out of memory",
        "The GPU ran out of memory while starting. It is not a driver or model problem: "
        "the weights loaded and the KV cache was allocated, and the card then had nothing "
        "left for CUDA-graph capture. A smaller model, a shorter max_model_len, or a lower "
        "gpu_memory_utilization all fix it.",
    ),
    ("cuda-oom", "torch.AcceleratorError", ""),
    (
        # Ahead of the generic traceback entry, because the traceback this produces is
        # a hundred lines of httpx/huggingface_hub ending in "Cannot send a request,
        # as the client has been closed" -- true, and not the reason.
        "offline",
        "Temporary failure in name resolution",
        "The server could not reach huggingface.co to revalidate the model's metadata. "
        "That lookup is not needed when the weights are already cached, and the app now "
        "starts the server in Hugging Face's offline mode so it cannot happen; a log "
        "showing this came from a build before that fix, or from a server started "
        "outside the app.",
    ),
    (
        "port-taken",
        "Address already in use",
        "Something is already listening on vLLM's port.",
    ),
    (
        "gated-repo",
        "gated repo",
        "The model repository requires accepting its licence on Hugging Face first.",
    ),
    (
        "cuda-toolkit-missing",
        "Could not find nvcc",
        "A component asked to COMPILE a CUDA kernel and this machine has the NVIDIA "
        "driver but no CUDA toolkit (nvcc). In vLLM 0.26 that component is FlashInfer's "
        "top-k/top-p sampler, which JIT-compiles at the very END of engine init -- so "
        "the model loads into VRAM, sits there for a moment, and the server then dies "
        "with the card already full. The app now starts the server with the native "
        "PyTorch sampler whenever no toolkit is present, so this cannot happen; a log "
        "showing it came from a build before that fix. Installing a CUDA toolkit also "
        "resolves it, but is not required to run models.",
    ),
)

#: Matched only AFTER the specific table and the terminal-exception search below. These
#: two say a failure HAPPENED without saying what it was: ``EngineCore failed to start``
#: and the top line of a stack. Kept last on purpose -- when they matched first they
#: returned a window of stack frames while the real ``RuntimeError`` sat a hundred lines
#: further down (field report 2026-08-09).
_GENERIC_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    ("engine-init", "EngineCore failed to start", ""),
    ("traceback", "Traceback (most recent call last)", ""),
)

#: A Python traceback's LAST line -- ``SomeError: what went wrong`` -- is the reason.
#: Tolerates vLLM's ``(EngineCore pid=NNNN) `` line prefix.
_EXCEPTION_LINE_RE = re.compile(
    r"^(?:\([A-Za-z]+ pid=\d+\)\s*)?(?:[A-Za-z_][A-Za-z0-9_.]*\.)?"
    r"[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Interrupt)\s*:\s*\S"
)

#: Terminal exceptions that report SOMEONE ELSE'S failure. vLLM's API server re-raises
#: whatever killed its EngineCore child, and its message says so in as many words -- so
#: it is always present, always last, and never the answer. Skipping these is what makes
#: "take the first terminal exception" correct rather than merely usually-right.
_WRAPPER_EXCEPTIONS = (
    "Engine core initialization failed",
    "See root cause above",
    "EngineCore failed to start",
)

#: Lines of context kept BEFORE a matched signature -- enough to show the call site
#: (which function was allocating) without pasting a whole stack. A CEILING, not a
#: quota: lead is added only from whatever budget the failure itself leaves (see
#: ``failure_excerpt``).
_EXCERPT_LEAD_LINES = 6


def _window_around(lines: list[str], idx: int, limit: int) -> str:
    """``limit`` characters around ``lines[idx]``, spending the budget on the MATCH and
    what follows it before buying any leading context.

    Lead is added one whole line at a time, nearest the match first, and only while it
    fits in what is left over. A partial line of context is worse than no line: it reads
    as a truncated message rather than as context that was skipped."""
    tail = "\n".join(lines[idx:])[:limit]
    room = limit - len(tail)
    kept: list[str] = []
    for line in reversed(lines[max(0, idx - _EXCERPT_LEAD_LINES) : idx]):
        cost = len(line) + 1  # the newline that will join it
        if cost > room:
            break
        kept.insert(0, line)
        room -= cost
    return "\n".join([*kept, tail]).strip()


#: The most of the log ``failure_excerpt`` searches for a signature: it protects the cost of a status poll, and a cause past it is not found.
_EXCERPT_READ_BYTES = 4_000_000


def failure_excerpt(*, limit: int = 900) -> dict:
    """The part of the server log that EXPLAINS a failed start.

    Field report 2026-08-04, and it refutes this module's own previous answer. A start
    was fixed once by keeping the log's tail, then again by keeping both ends on the
    reasoning that "EngineCore is a child, so its traceback prints FIRST". In the real
    46,867-byte log the actual cause -- ``CUDA error: out of memory`` -- sits at byte
    27,405: outside the 8,000-byte head AND outside the 8,000-byte tail. The head was
    vLLM's banner and a config dump; the tail was "See root cause above."

    Both fixes were guesses about WHERE. So stop guessing and SEARCH: find the first
    known fatal signature and return a window around it, most specific signature first.
    Falls back to the head when nothing matches -- with no recognised signature the
    beginning is as good a guess as any, and it at least shows what was launched.

    THE BUDGET BELONGS TO THE FAILURE, and getting that backwards is a third way this
    function has been wrong (field report 2026-08-06, ten identical deaths). The window
    used to be built as "six lines of lead, then everything after, truncated to
    ``limit``" -- but vLLM prefixes every line with ``(EngineCore pid=NNNNNN) INFO
    MM-DD HH:MM:SS [file.py:NNN]``, so six lead lines cost ~660 characters. Against the
    400-character budget the start journal passes, the lead consumed the ENTIRE window
    and the matched line was truncated away: every persisted record held the six lines
    BEFORE the error and never the error. The instrument built to survive the log being
    overwritten could only preserve the part that was not evidence.

    So: give the matched line and everything after it the budget first, then spend
    whatever remains on context, nearest line first, whole lines only. Lead is a
    courtesy; the failure is the point.

    Never raises: an unreadable log returns ``{"available": False, "reason": ...}``.
    """
    p = server_log_path()
    try:
        if not p.is_file():
            return {"available": False, "reason": "no server log yet (never started here)"}
        # The log is rewritten "wb" per start, so this is ONE attempt's output. Bounded
        # anyway: a runaway progress bar must not pull megabytes into a UI poll.
        with p.open("rb") as fh:
            raw = fh.read(_EXCERPT_READ_BYTES + 1)  # one byte more tells the end of the file from a cut
        cut = len(raw) > _EXCERPT_READ_BYTES
        raw = raw[:_EXCERPT_READ_BYTES]
        # A read that ends mid-line (the bound, or a running server's unfinished last line) is cut back to the last line break, `\r` too since
        # progress bars use it: a half line holds a fragment of a key that no scrub can recognise.
        if cut or (raw and process_alive() and not raw.endswith((b"\n", b"\r"))):
            end = max(raw.rfind(b"\n"), raw.rfind(b"\r"))
            if end < 0:
                return {"available": False, "reason": "the server log is one unfinished or overlong line so far: it cannot be checked for the passphrase in pieces"}
            raw = raw[: end + 1]
    except OSError as exc:
        log_failure(_LOG, "could not read the vLLM server log for a failure excerpt", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the activation answer and the UI; the log keeps the detail.
        return {"available": False, "reason": "could not read the server log (see the log)"}

    # scrubbed where it is read, before any window is cut: arbitration, activation and the backend only ever pass scrubbed text along
    text = scrubbed(raw.decode("utf-8", errors="replace"))
    lines = text.splitlines()
    def _hit(kind: str, idx: int, advice: str = "") -> dict:
        out = {
            "available": True,
            "path": str(p),
            "signature": kind,
            "excerpt": _window_around(lines, idx, limit),
        }
        if advice:
            out["advice"] = advice
        return out

    for kind, needle, advice in _FATAL_SIGNATURES:
        idx = next((i for i, ln in enumerate(lines) if needle in ln), None)
        if idx is not None:
            return _hit(kind, idx, advice)

    # NO SIGNATURE MATCHED, which is the case that matters: the table is an
    # ENUMERATION of causes we have already met, and the next failure is by definition
    # one we have not. Rather than fall straight to a generic "a traceback exists"
    # match, read the shape every Python failure shares -- the terminal
    # ``SomeError: message`` line -- and window around the FIRST one that is not a
    # wrapper. First, not last: vLLM's child prints its own traceback before the parent
    # prints the one that merely says the answer is above.
    #
    # This is what would have named the missing CUDA toolkit without anyone knowing to
    # look for it, and it is the half of this fix that keeps working for whatever comes
    # next.
    idx = next(
        (
            i
            for i, ln in enumerate(lines)
            if _EXCEPTION_LINE_RE.match(ln) and not any(w in ln for w in _WRAPPER_EXCEPTIONS)
        ),
        None,
    )
    if idx is not None:
        return _hit("exception", idx)

    for kind, needle, advice in _GENERIC_SIGNATURES:
        idx = next((i for i, ln in enumerate(lines) if needle in ln), None)
        if idx is not None:
            return _hit(kind, idx, advice)

    return {
        "available": True,
        "path": str(p),
        "signature": None,
        "excerpt": text[:limit].strip(),
    }


def venv_python() -> Path:
    """The venv's own Python interpreter (POSIX layout; Windows is out of scope
    per the standing Debian-first V1 pathway ruling)."""
    return venv_dir() / "bin" / "python"


def venv_bin(name: str) -> Path:
    return venv_dir() / "bin" / name


def pip_tmpdir() -> Path:
    """Where pip unpacks wheels during the vLLM install (V1, 2026-07-29).

    Deliberately derived from ``venv_dir()`` and NOT from ``data_dir()``: with
    ``OO_VLLM_VENV_DIR`` set, the venv can live on a volume the data dir knows
    nothing about, and the property that actually matters is that the unpack
    area sits on the SAME VOLUME as the install target -- so the disk figure the
    preflight measures is the one pip will really consume.

    It is created immediately before the install subprocesses and removed in a
    ``finally`` afterwards. That DIVERGES from ``install.sh:pip_install``, which
    deliberately KEEPS its build dir -- and the divergence is safe because pip's
    resumable download cache is ``$XDG_CACHE_HOME/pip``, a different directory
    entirely, so nothing is lost by deleting this one, while a failed 10 GB
    unpack would otherwise strand 10 GB beside the venv."""
    return venv_dir().parent / ".oo-vllm-pip-build"


def is_installed() -> bool:
    """A cheap check (no subprocess) -- the marker is written ONLY after a verified
    successful ``pip install`` (see ``run_install_job``).

    The marker must be READABLE, not merely present (2026-07-29): a torn write left
    a zero-byte file that satisfied ``is_file()``, so the app reported vLLM installed
    while ``install_info()`` returned None. "Installed" is a claim; an unreadable
    record cannot support it. ``_write_marker`` is atomic, so this only matters for
    a marker written by an older build."""
    return _marker_path().is_file() and venv_python().is_file() and install_info() is not None


def install_info() -> dict | None:
    """The persisted install record ({version, installed_at}), or None."""
    p = _marker_path()
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a sibling temp + ``os.replace``.

    The project's standing convention for any file whose HALF-WRITTEN state would be
    misread (``_atomic_copy`` / the manifest swap). Since R176 it is ``file_lock.atomic_replace`` (a temp named for the process and the thread). Used here for the install marker
    (a torn one used to read as "installed") and the journal trim (a torn one used to
    destroy the whole history). The temp is cleaned if the replace itself fails, so a
    validated temp is never orphaned."""
    atomic_replace(path, text)


def _write_marker(version: str) -> None:
    venv_dir().mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        _marker_path(), json.dumps({"version": version, "installed_at": time.time()})
    )


# --------------------------------------------------------------------------- #
#  Install ATTEMPT journal (V3, 2026-07-29) -- the marker records only SUCCESS;
#  this records EVERY attempt, so a FAILED install stays diagnosable after a
#  restart.
#
#  WHY: writing the marker only on a verified-successful pip exit is correct --
#  is_installed() must never claim a half-configured backend works. But it means
#  a FAILURE leaves no durable trace at all: the error lives in in-memory
#  BackgroundJob state (truncated to 300 chars) and is gone on the next boot, so
#  a bundle taken after a restart shows install_info: null with nothing saying an
#  install was ever attempted or why it died -- exactly what the 2026-07-29
#  operator bundle showed. A backend install is long, fallible and rare: the
#  shape that most deserves a persisted record.
#
#  BOUNDED BY CONSTRUCTION, AND HONEST ABOUT IT: the newest _ATTEMPTS_CAP
#  attempts, each keeping the last _OUTPUT_TAIL_LINES lines (pip's output is far
#  larger) truncated to _OUTPUT_LINE_CHARS. Every record states how many lines it
#  KEPT and the REAL total, so a tail can never be read as a complete log.
#
#  NEVER RAISES INTO THE INSTALL PATH: a journal whose own write failure
#  propagates aborts the very operation it exists to record (the recorded house
#  lesson from the all-diagnostics crash journal). On any failure this logs ONCE,
#  DISABLES itself for the process, and install_history_bounds() reports that it
#  stopped -- an incomplete history is never presented as complete.
# --------------------------------------------------------------------------- #
_ATTEMPTS_CAP = 20

# How often an IDLE install subprocess wakes the caller so its cancel check can run.
# pip is silent for the whole of a multi-GB wheel download, so without this a Cancel
# click is not seen until the download ends (see _default_runner).
_RUNNER_POLL_S = 0.5
# How many attempts an INTERACTIVE status() carries. The full journal (bounded at
# _ATTEMPTS_CAP) is ~414 KB at worst case and rides a panel the operator refreshes;
# the diagnostics bundle asks for all of it explicitly.
_UI_HISTORY_LIMIT = 3
# Yielded while the child is silent. Consumed by run_install_job's stop check and
# NEVER counted as output: it is our own heartbeat, not something pip said.
_HEARTBEAT = "__tick__"

# Set once if the journal ever fails to write: log + disable, never raise.
_history_disabled = False
_history_disabled_reason: str | None = None

# Value-side redaction for CAPTURED OUTPUT. The recursive KEY-based scrub below
# cannot help here: pip output is a free-text VALUE, so a credential inside a
# line sails straight through a key scrub. This covers exactly two documented
# shapes and claims nothing more -- it is NOT a general credential detector:
#   * inline URL credentials (a private index: https://user:token@host/simple)
#   * key=value / key: value pairs whose KEY names a credential
# Deliberately narrow: over-redacting pip's diagnostics would destroy the very
# evidence this journal exists to keep -- verified that the
# "[Errno 28] No space left on device" line survives verbatim.
_URL_CREDENTIALS_RE = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)(?P<user>[^/\s:@]+):(?P<value>[^/\s@]+)@"
)
_INLINE_CREDENTIAL_RE = re.compile(
    r"(?P<key>(?:api[_-]?key|access[_-]?token|token|password|passwd|passphrase|secret)"
    r"\s*[=:]\s*)(?P<value>[^\s&\"']+)",
    re.IGNORECASE,
)


def _history_path() -> Path:
    """The attempt journal, beside the success marker in the managed venv dir."""
    return venv_dir() / "install_attempts.jsonl"


def _redact_secrets_in_text(text: str) -> str:
    """Redact the two documented credential shapes from one line of captured
    output. Scope is stated, not implied -- see ``_URL_CREDENTIALS_RE``."""
    out = _URL_CREDENTIALS_RE.sub(
        lambda m: f"{m.group('scheme')}{m.group('user')}:***redacted***@", text
    )
    return _INLINE_CREDENTIAL_RE.sub(lambda m: f"{m.group('key')}***redacted***", out)


def _scrub_history(obj):
    """Redact anything under a credential-shaped KEY, then redact credentials
    inside free-text VALUES.

    The key half mirrors ``src/api/diagnostics.py:_p0_scrub`` -- duplicated
    DELIBERATELY rather than imported: ``src.llm`` must not depend on
    ``src.api``, and reaching a 10-line helper through the diagnostics router
    would drag FastAPI into the install path. The value half is what a key scrub
    structurally cannot do."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = k.lower() if isinstance(k, str) else ""
            out[k] = (
                "***redacted***"
                if any(s in kl for s in ("passphrase", "password", "secret"))
                else _scrub_history(v)
            )
        return out
    if isinstance(obj, list):
        return [_scrub_history(v) for v in obj]
    if isinstance(obj, str):
        # credential shapes first (a URL's userinfo), then every passphrase the process holds, failing closed: the installer's output
        # and its error enter the journal here, whatever tool echoed them
        return scrubbed(_redact_secrets_in_text(obj))
    return obj


def record_install_attempt(
    *,
    version: str,
    phase: str,
    outcome: str,
    exit_code: int | None = None,
    error: str | None = None,
    output_tail: Sequence[str] | None = None,
    output_lines_total: int | None = None,
    preflight: dict | None = None,
    resolver: str | None = None,
    fallback_fired: bool | None = None,
    started_at: float | None = None,
    duration_s: float | None = None,
) -> None:
    """Append one attempt to the bounded journal. NEVER RAISES: on any failure it
    logs once and disables recording for this process (log + disable, never
    raise), so the journal can never abort the install it exists to record.

    VERIFIABILITY (2026-08-01): ``resolver`` / ``fallback_fired`` / ``duration_s``
    exist so an operator's exported bundle can ANSWER the questions the uv switch
    raised, instead of leaving them to inference:

    * ``resolver`` -- ``"uv"`` or ``"pip"``, recorded as its own field. The
      resolver name is also folded into ``phase``, but reading it back out of a
      phase string is parsing, and a diagnostic whose whole job is "which path
      ran?" should not answer it by string-matching its own log.
    * ``fallback_fired`` -- True when uv was wanted but pip actually ran. That is
      the single fact distinguishing "uv worked" from "uv silently failed and pip
      quietly saved us", which otherwise look identical from a successful install.
    * ``duration_s`` -- wall time for the attempt. The uv switch was justified by
      pip being slow on torch + the CUDA runtime; without a duration the journal
      cannot measure the very thing the change was made for. ``None`` when the
      caller did not time it -- never 0, which would read as an instant install.

    All four are optional so existing callers (and every already-written journal
    line) stay valid; a reader must treat a missing field as unknown, not false."""
    global _history_disabled, _history_disabled_reason
    if _history_disabled:
        return
    try:
        # each line is scrubbed BEFORE it is cut: a cut inside a key keeps its first characters
        kept = [scrubbed(str(ln))[:_OUTPUT_LINE_CHARS] for ln in (output_tail or [])][-_OUTPUT_TAIL_LINES:]
        total = int(output_lines_total) if output_lines_total is not None else len(kept)
        record = {
            "at": time.time(),
            "version": str(version),
            "phase": str(phase),
            "outcome": str(outcome),
            "exit_code": exit_code,
            "error": (scrubbed(str(error))[:500] if error else None),
            "resolver": (str(resolver) if resolver else None),
            "fallback_fired": fallback_fired,
            "started_at": (float(started_at) if started_at is not None else None),
            "duration_s": (round(float(duration_s), 3) if duration_s is not None else None),
            "output_tail": kept,
            "output_lines_kept": len(kept),
            "output_lines_total": total,
            "output_truncated": total > len(kept),
            "output_line_cap": _OUTPUT_TAIL_LINES,
            "output_line_chars": _OUTPUT_LINE_CHARS,
            "preflight": preflight,
        }
        line = json.dumps(_scrub_history(record), ensure_ascii=False, separators=(",", ":"))
        path = _history_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(path):  # the append and the trim are one section: a second server's attempt cannot fall between the trim's read and its swap (R176)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            # Bounded by construction: keep only the newest _ATTEMPTS_CAP attempts.
            # The file is <= _ATTEMPTS_CAP lines, so trimming on every append is
            # cheap -- unlike the 2000-line rolling error log, which amortises it.
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > _ATTEMPTS_CAP:
                # ATOMIC (2026-07-29): the APPEND above degrades safely by design (a torn
                # tail is one unparseable line, which install_history skips), but a
                # truncate-then-write TRIM has a window in which the file is EMPTY -- and a
                # crash there destroys the whole history. That is the one thing a journal
                # whose stated purpose is surviving a crash must not do to itself.
                _atomic_write_text(path, "\n".join(lines[-_ATTEMPTS_CAP:]) + "\n")
    except Exception as exc:  # noqa: BLE001 - must NEVER break the install it records
        _history_disabled = True
        # A fixed phrase, not the exception's words: it reaches the status answer as recording_stopped_reason; the
        # log_failure below keeps the detail.
        _history_disabled_reason = "the install-attempt journal could not be written (see the log)"
        try:
            log_failure(_LOG, "vLLM install-attempt journal write failed -- recording disabled "
                "for this process", exc, level=logging.WARNING)
        except Exception:  # noqa: BLE001, S110 - even the failure log must not raise here
            pass


def install_history() -> list[dict]:
    """Every RECORDED install attempt, oldest first (JSONL file order).

    Bounded to the newest ``_ATTEMPTS_CAP`` attempts -- read
    ``install_history_bounds()`` alongside it for the caps and for whether
    recording is still enabled, so a bounded (or write-failure-truncated) history
    is never mistaken for a complete one. Never raises: a missing file is ``[]``
    and an unparseable line is skipped (a torn final write must not hide the
    attempts recorded before it)."""
    try:
        path = _history_path()
        if not path.is_file():
            return []
        out: list[dict] = []
        for ln in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(_scrub_history(rec))  # a line an older build wrote is read through the scrub too
        return out[-_ATTEMPTS_CAP:]
    except OSError:
        return []


def install_history_bounds() -> dict:
    """What the history is bounded BY, stated beside the data so a reader can
    never take a bounded tail for the complete record."""
    try:
        kept = len(install_history())
    except Exception:  # noqa: BLE001
        kept = 0
    try:
        path: str | None = str(_history_path())
    except Exception:  # noqa: BLE001
        path = None
    recording = "enabled"
    stopped_reason = None
    if _history_disabled:
        recording = "disabled-after-a-write-failure"
        stopped_reason = _redact_secrets_in_text(_history_disabled_reason or "")[:200] or None
    return {
        "attempts_kept": kept,
        "attempts_cap": _ATTEMPTS_CAP,
        "output_line_cap": _OUTPUT_TAIL_LINES,
        "output_line_chars": _OUTPUT_LINE_CHARS,
        "path": path,
        "order": "oldest first",
        "recording": recording,
        "recording_stopped_reason": stopped_reason,
        "note": (
            "Bounded by construction: only the newest attempts are kept, and each keeps "
            "only the last lines of output (pip's real output is far larger) -- every "
            "record states how many lines it kept AND the real total, so a tail is never "
            "a complete log. Credential-shaped values in captured output are redacted. "
            "The journal lives inside the managed venv directory, so deleting that "
            "directory also deletes this history. When 'recording' is not 'enabled', "
            "attempts made since then are NOT recorded."
        ),
    }


# --------------------------------------------------------------------------- #
#  Running state (health check, never a fabricated instant green)
# --------------------------------------------------------------------------- #
_proc: subprocess.Popen | None = None


def end_children() -> None:
    """The emergency wipe: kill the server THIS process started, engine workers included, without waiting (row 1337)."""
    from src.safety.children import kill_tree

    kill_tree(_proc)


def base_url() -> str:
    """The address the app talks to vLLM at, read when asked (row 247): ``OO_VLLM_URL``, else ``default_vllm_url()`` --
    the client's own rule. The import-time ``DEFAULT_VLLM_URL`` it used froze ``OO_PORT`` / ``OO_VLLM_PORT`` as they were
    at import, so the probe and the client could be looking at two different ports."""
    from src.llm.vllm_client import default_vllm_url

    return os.getenv("OO_VLLM_URL") or default_vllm_url()


def _listen_target_or_problem(url: str) -> tuple[tuple[str, int] | None, str | None]:
    """``((host, port), None)`` a loopback ``url`` names, as the server listens on it and the status probe looks at it
    (row 247), or ``(None, sentence)`` when no server could listen there.

    ONE rule for both, so the probe can never look somewhere the server is not. The port defaults as the client's own
    URL does (``http`` 80, ``https`` 443); the host is a loopback literal or ``localhost``, the only names R767's
    loopback rule lets through (``localhost`` stays the name, as for Ollama under R771). Refused, with a sentence of our
    own words (never an exception's text): an address that cannot be read, port 0, or an IPv6 address with a zone
    (``%``), which no server binds as written. The caller has already applied the loopback rule."""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return None, (
            "OO_VLLM_URL cannot be read as an address (a port that is not a number from 0 to 65535, or a broken IPv6"
            " address), so nothing was started or contacted."
        )
    if port is None:
        port = {"http": 80, "https": 443}.get(parsed.scheme.lower(), 0)
    if port == 0:
        return None, (
            "OO_VLLM_URL has port 0 (or none the app can work out), which would start vLLM on a random port the app"
            " never finds, so nothing was started or contacted."
        )
    host = parsed.hostname or DEFAULT_HOST
    if "%" in host:
        return None, "OO_VLLM_URL names an IPv6 address with a zone (%), which vLLM cannot listen on as written; use [::1]."
    return (host, port), None


def bind_address(url: str | None = None) -> tuple[str, int]:
    """``(host, port)`` the vLLM server this app starts listens on: the configured loopback address (row 247, R771's rules).

    The server listened on the fixed 127.0.0.1 and ``default_vllm_port()`` whatever ``OO_VLLM_URL`` named, so an address
    on another port, or on ``[::1]``, started a server the client never reached. Now it listens exactly where
    ``url`` (default :func:`base_url`) points, through :func:`_listen_target_or_problem`, the rule the status probe uses too.
    Raises :class:`VllmLifecycleError`, and nothing is started, for an address not on this computer (R762), one
    :func:`_listen_target_or_problem` refuses, or whose scheme is not ``http`` (the server is started without TLS).
    """
    from urllib.parse import urlparse

    from src.llm.ollama import _loopback_refusal

    url = base_url() if url is None else url
    refused = _loopback_refusal(url, setting="OO_VLLM_URL")
    if refused is not None:
        raise VllmLifecycleError(refused)
    target, problem = _listen_target_or_problem(url)
    if target is None:
        raise VllmLifecycleError(problem)
    if urlparse(url).scheme.lower() != "http":
        raise VllmLifecycleError(
            "OO_VLLM_URL must start with http:// for a vLLM this app starts (it is started without TLS), so it was not started."
        )
    return target


def shown_address(url: str) -> str:
    """The address as an answer shows it (row 236, R734): ``src.llm.ollama.shown_address``, imported when used like the rest
    of this module's client imports. NEVER raises."""
    try:
        from src.llm.ollama import shown_address as _shown

        return _shown(url)
    except Exception:  # noqa: BLE001 - an answer is written whatever happens; an address that cannot be shown is withheld
        return "(an address that could not be shown)"


def is_running(*, timeout: float = 2.0) -> bool:
    """A live ``GET /v1/models`` health probe (bounded timeout so a dead server
    doesn't hang the caller). Honest False on any failure -- never assumed from
    the tracked subprocess handle alone (the process could be starting, or a
    server started by another means entirely)."""
    from src.llm.vllm_client import VllmClient

    try:
        return VllmClient(timeout=timeout).is_available()
    except Exception:  # noqa: BLE001 - a health probe must never raise
        return False


def port_occupant(*, timeout: float = 2.0, url: str | None = None) -> dict:
    """WHO is on vLLM's port -- ``{"state": ..., "port": int, "detail": str}``.

    ``is_running()`` collapses every failure to False, which is right for "is it
    up?" and WRONG as an explanation. In the field (2026-08-02) vLLM's port was
    the app's own, so the probe reached the APP, got a 404 for ``/v1/models``,
    and reported "vLLM is down" 270 times while the real answer was "vLLM cannot
    live here". Those need different words, because they need different actions.

    ``state`` is one of:
      ``vllm``     -- a vLLM server answered; it is up.
      ``foreign``  -- SOMETHING answered but it is not vLLM. Occupied port.
      ``free``     -- nothing is listening. vLLM is simply not started.
      ``unknown``  -- the probe itself failed; never guessed as one of the above.
      ``refused``  -- the address is not on this computer, so nothing was contacted (R762).

    THE LOOPBACK RULE COMES FIRST (R762). ``OO_VLLM_URL`` naming another computer is refused
    by the SAME rule ``VllmClient`` uses (``src.llm.ollama._loopback_refusal``, which
    ``_require_loopback`` raises), and the
    refusal is the answer, said with its reason. It used to be swallowed by the ``except``
    below, after which the raw ``connect_ex`` opened a TCP connection to that host on every
    Settings read, with no click, past the rule every other local-AI call obeys.
    """
    from urllib.parse import urlparse

    from src.llm.ollama import _loopback_refusal
    from src.llm.vllm_client import VllmClient

    url = base_url() if url is None else url
    refused = _loopback_refusal(url, setting="OO_VLLM_URL")  # first: it also fails closed on an address it cannot read
    if refused is not None:
        from src.llm.loopback import alias_literal

        try:
            port = urlparse(url).port or 0
        except ValueError:
            port = 0
        out: dict = {"state": "refused", "port": port, "detail": refused}
        literal = alias_literal(url)
        if literal is not None:  # R767: a name local only by the hosts file; say which literal to use instead
            out["use_instead"] = literal
        return out
    # Where the server this app starts listens (row 247): the same rule, so the two never look at different places.
    target, problem = _listen_target_or_problem(url)
    if target is None:  # never raise, never connect
        return {"state": "unknown", "port": 0, "detail": problem}
    host, port = target
    try:
        if VllmClient(timeout=timeout).is_available():
            return {"state": "vllm", "port": port, "detail": f"a vLLM server is answering at {shown_address(url)}."}
    except Exception:  # noqa: BLE001 - a probe must never raise
        pass
    # Nothing vLLM-shaped answered. Is ANYTHING listening?
    # R767: every answer the name resolves to is checked loopback on the socket itself (fail closed); the host is the one
    # the server listens on (row 247), so an IPv6 literal is tried with an IPv6 socket.
    from src.llm.loopback import connect_ex_loopback

    code = connect_ex_loopback(host, port, timeout=timeout)
    if code is None:
        return {"state": "unknown", "port": port, "detail": f"could not probe {shown_address(url)}."}
    connected = code == 0
    if not connected:
        # Said only when it is so: a bundle on a machine without vLLM read "installed but not started" beside
        # ``installed: false`` (field report 2026-11-14, row 74).
        try:
            installed: bool | None = bool(is_installed())
        except Exception:  # noqa: BLE001 - a probe must never raise
            installed = None
        tail = {
            True: "vLLM is installed but not started.",
            False: "vLLM is not installed here.",
            None: "vLLM is not started (whether it is installed could not be read).",
        }[installed]
        return {
            "state": "free",
            "port": port,
            "detail": f"nothing is listening on port {port} -- {tail}",
        }
    return {
        "state": "foreign",
        "port": port,
        "detail": (
            f"port {port} is already taken by another server, which is not vLLM. "
            "vLLM cannot bind it, so starting the server will fail until the port "
            "is free or OO_VLLM_PORT points somewhere else."
        ),
    }


def process_alive() -> bool:
    """True if THIS process is tracking a live subprocess (distinct from
    ``is_running()`` -- a server started by another means, or one still loading
    its model, is not reflected here)."""
    return _proc is not None and _proc.poll() is None


def start_outcome() -> dict:
    """What became of the last start THIS process spawned: a tri-state, not a boolean.

    ``start()`` returns the moment ``Popen`` succeeds, because a model load takes tens
    of seconds and blocking the request thread on it would be worse. That is correct,
    and it left a hole: if the child then DIES during engine initialisation, nothing
    said so. ``running`` stayed false and ``process_tracked`` stayed false -- exactly
    the same pair a server that is still loading shows -- so a failed start and a slow
    one were indistinguishable, and the caller's only recourse was to keep polling a
    port that would never open (field report 2026-08-02: "local model hiccup (1/10) --
    retrying in 5s", ten times, against a server that had already exited).

    The same lesson the port collision taught: a boolean up/down probe cannot separate
    "not started" from "started and gone", and it will confidently answer the wrong one.

      * ``not-started``  nothing was spawned by this process
      * ``starting``     the child is alive but not answering yet (the normal case)
      * ``ready``        the child is alive and the API answers
      * ``exited``       the child is GONE, with its returncode -- a failed start

    ``exited`` carries ``log_hint`` pointing at the log's HEAD, because for a startup
    failure that is where the reason is: EngineCore is a child of the API server, so it
    prints its traceback first and the parent's stack follows it.
    """
    proc = _proc
    if proc is None:
        return {
            "state": "not-started",
            "detail": "no vLLM server was started by this process",
        }
    code = proc.poll()
    if code is None:
        if is_running():
            return {"state": "ready", "detail": "the server is answering", "pid": proc.pid}
        return {
            "state": "starting",
            "pid": proc.pid,
            "detail": (
                "the server process is alive but not answering yet -- a model load takes "
                "tens of seconds; this is the normal path, not a failure"
            ),
        }
    out = {
        "state": "exited",
        "returncode": code,
        "detail": (
            f"the server process exited with code {code} -- the start FAILED. It is not "
            "still loading, and polling will never succeed; start it again after fixing "
            "the cause below."
        ),
        # NOT "read the head": that was this module's second guess about where a reason
        # lives, and the field refuted it (see `failure_excerpt`). The excerpt in the
        # start journal is searched to the signature, and `preserved_log_path` below is
        # the whole log of this very failure, kept before the next start truncates it.
        "log_hint": (
            "the reason is in this exit's entry in the start journal (the `excerpt` and "
            "`signature` fields), and the complete log of this attempt is preserved at "
            "`preserved_log_path` -- the live server log will be overwritten by the next "
            "start"
        ),
        "log_path": str(server_log_path()),
    }
    # JOURNAL THE EXIT, ONCE, AT THE MOMENT IT IS FIRST SEEN -- with the excerpt, because
    # the next start opens server.log in "wb" and destroys it. A probe that records a
    # TRANSITION is a journal, not a side effect; it is the only place an exit is
    # reliably observed, and the per-pid guard means calling this a hundred times writes
    # one line. Never raises (the recorder swallows), so a read stays a read.
    pid = getattr(proc, "pid", None)
    with _exit_lock:
        if pid is not None and pid not in _exits_noted:
            _exits_noted.add(pid)
            _exit_preserved[pid] = (None, _COPY_PENDING_REASON if code != 0 else None)
            excerpt = {}
            try:
                # 1200, not the 400 this used to pass: the excerpt is the ONE record that
                # survives the next start truncating the log, and a bounded window that
                # stops before the traceback is a record of everything except the answer.
                excerpt = failure_excerpt(limit=_JOURNAL_EXCERPT_CHARS)
            except Exception:  # noqa: BLE001 - a log read must never break a status probe
                excerpt = {}
            copying = code != 0
            _record_start_attempt({
                "at": time.time(),
                "event": "exited",
                "pid": pid,
                "returncode": code,
                "signature": excerpt.get("signature"),
                "advice": excerpt.get("advice"),
                "excerpt": excerpt.get("excerpt"),
                "full_log": None,
                "full_log_reason": _COPY_PENDING_REASON if copying else None,
            })
            if copying:
                _start_exit_copy(pid, code)
            else:
                _exit_preserved[pid] = (None, None)
    if pid is not None and pid in _exit_preserved:
        kept_path, kept_reason = _exit_preserved[pid]
        if kept_path:
            out["preserved_log_path"] = kept_path
        elif kept_reason:
            out["preserved_log_reason"] = kept_reason
            if kept_reason == _COPY_PENDING_REASON:
                out["preserved_log_pending"] = True
    return out


# --------------------------------------------------------------------------- #
#  Context-size auto-tune (B2.5, ruled: disclosed auto-with-override)
# --------------------------------------------------------------------------- #
#: KV-cache cost of ONE context token, in MB -- the FALLBACK the context estimate
#: divides by when the model's own shape cannot be read. Derived, not guessed:
#: 2 (K and V) x 32 layers x 32 heads x 128 head dim x 2 bytes (fp16) = 512 KB for a
#: 7B-class model with multi-head attention.
#:
#: THIS IS NO LONGER THE FIRST ANSWER (2026-08-13, maintainer: *"this is the 3B model
#: version, it's much smaller than the 7b, hence context should be increased accordingly
#: to ingest longer articles"*). It described a model class this app stopped shipping
#: when the roster collapsed to one, and the comment that used to sit here said as much:
#: "a grouped-query model (what we actually ship) costs ~4x less, so this errs toward a
#: SHORTER context". Erring short was the right call while eight models of unknown shape
#: could be loaded; with ONE model whose config is on disk, the shape is a fact we can
#: read rather than a class we have to assume, and assuming costs the operator ~4x the
#: context on the exact machine the app is designed around.
#:
#: :func:`kv_mb_per_token` computes it from the checkpoint; this stays for the model that
#: cannot be measured, where a missing reading must not become a generous guess.
_KV_MB_PER_TOKEN = 0.5

#: Bytes per element for the KV cache, by the dtype a checkpoint declares. vLLM stores
#: the cache in the model's own dtype unless told otherwise (``--kv-cache-dtype``, which
#: this app does not set), so the checkpoint's declared dtype governs -- under EITHER of
#: its two spellings: transformers renamed ``torch_dtype`` to ``dtype``, and the model
#: this app ships carries only the new one (see :func:`kv_mb_per_token`).
#:
#: NOTE ON QUANTISED WEIGHTS: an FP8 or AWQ checkpoint quantises the WEIGHTS; its KV
#: cache still runs at the compute dtype the config declares. Reading 1 byte/element off
#: an "fp8" repo name would under-reserve the cache -- the direction that fails at
#: startup -- so only an explicitly declared dtype is honoured and anything unrecognised
#: falls back to 2 bytes (fp16/bf16), the common case and the safe one.
_KV_DTYPE_BYTES = {
    "float32": 4.0, "float": 4.0, "fp32": 4.0,
    "float16": 2.0, "fp16": 2.0, "half": 2.0,
    "bfloat16": 2.0, "bf16": 2.0,
}
_KV_DTYPE_FALLBACK_BYTES = 2.0

#: Memory left FREE on the card, outside vLLM's own budget, for the CUDA-graph capture
#: pool and allocator fragmentation.
#:
#: ABSOLUTE, not a fraction, and that is the whole point (field report 2026-08-04). The
#: previous derivation set ``gpu_memory_utilization`` from weights + KV, which made the
#: reserve a SHRINKING fraction of a shrinking card -- it handed 0.95 to a 6 GB card and
#: 0.86 to an 80 GB one, the exact inverse of what the hardware wants. The graph pool
#: scales with the model and the number of captured graph sizes, NOT with the card, so a
#: small card needs at least the same absolute headroom, never less.
#:
#: THE NUMBER is anchored on one field measurement and is a judgement, not a benchmark:
#: on an 8 GiB card the old formula left 0.48 GiB free, and CUDA-graph capture died with
#: ``cudaErrorMemoryAllocation`` at 86% of 51 PIECEWISE graphs for a 3B model. 1.5 GiB is
#: ~3x that, which is margin rather than a fitted value. If it proves too generous the
#: cost is context length; if it proves too tight the cost is a failed start, and the
#: second is much worse -- the same asymmetry ``weight_footprint_gb`` already reasons from.
_GRAPH_POOL_RESERVE_GB = 1.5

#: The reserve UNDER EAGER MODE, where there is no capture pool to reserve for.
#:
#: RULED 2026-09-05 by the maintainer, on the measurement :data:`_GRAPH_POOL_RESERVE_GB`'s
#: own docstring asked for: *"If context length on small cards ever needs the room,
#: measure first."* It now has been. The field machine (RTX 4070 Laptop, 8188 MiB) ran
#: `enforce_eager` with `gpu_memory_utilization: 0.77` and peaked at **6294 MiB of 8188
#: -- 76.9%**, started cleanly and served for a day without an allocation failure. So on
#: that card the 1.5 GiB reserve left ~1.9 GB permanently unclaimed while the server was
#: refusing 4057-token prompts, and the maintainer ruled that headroom be used.
#:
#: WHY IT IS SAFE TO RECLAIM ONLY HERE. The 1.5 GiB is sized for the CUDA-graph capture
#: pool, and under `--enforce-eager` that pool is never allocated -- vLLM's own log says
#: so ("Cudagraph is disabled under eager mode"). What remains is allocator
#: fragmentation, which is real but far smaller. Capture mode keeps the full 1.5 GiB
#: unchanged: that is the number an actual capture failure produced, and nothing here
#: measured capture.
#:
#: STILL BOUNDED BY UPSTREAM. :data:`_MAX_GPU_UTILIZATION` (0.90, vLLM's own default) is
#: untouched, so this can move the request toward that ceiling and never past it -- the
#: standing rule that being bolder than upstream on the smallest hardware is the wrong
#: direction to be bold in. And the budget still tracks what is actually FREE, so a card
#: holding a display server (or another model) narrows itself rather than over-asking.
_EAGER_GRAPH_POOL_RESERVE_GB = 0.5

#: Never exceed vLLM's OWN documented default. Being more aggressive than upstream on
#: the smallest cards -- which is what shipped -- is the wrong direction to be bold in.
_MAX_GPU_UTILIZATION = 0.90

#: At or below this much VRAM, skip CUDA-graph capture entirely (``--enforce-eager``).
#:
#: This is the SECOND, independent answer to the same field failure
#: :data:`_GRAPH_POOL_RESERVE_GB` addresses, and the two are deliberately not
#: alternatives: the reserve makes capture AFFORDABLE, eager mode makes it
#: UNNECESSARY. On the 8 GiB card this app is designed around, capture died with
#: ``cudaErrorMemoryAllocation`` at 86% of 51 graphs -- and the reserve that now
#: guards it is a judgement (its own docstring says so), never a measurement that
#: capture succeeds. Where the two costs are decode speed versus a server that does
#: not start, the small card should not be asked to gamble.
#:
#: THE RESERVE IS NOT RECLAIMED when eager mode is on, and that is deliberate rather
#: than an oversight a later session should "fix": the pool disappears but allocator
#: fragmentation does not, and buying back ~0.7 GiB of KV by loosening a safety number
#: — on the exact card that has been failing to start — would be reasoning where a
#: measurement belongs. If context length on small cards ever needs the room, measure
#: first; the operator override is there in the meantime.
#:
#: NOT applied above the threshold, and that is half the point: a large card can
#: afford the graph pool, and slowing every big GPU to protect a small one would be
#: a fabricated cost. 10 GB sits above the measured failure (8 GiB) and below the
#: 12 GB class, so a card that comfortably holds weights + KV + graphs keeps them.
_EAGER_MAX_VRAM_GB = 10.0


#: How much of the card has to be spoken for before the budget is called "narrowed".
#: Small enough that a resident model (gigabytes) always trips it, large enough that
#: ordinary driver/display overhead never does.
_NARROW_MIN_GAP_GB = 0.5

#: Appended to the method when a real free-VRAM reading narrowed the budget, so the
#: numbers are never read as "what this card can do" when they are "what was left".
_NARROWED_NOTE = (
    " NARROWED BY A LIVE READING: {free} GB of {total} GB was free when this was "
    "computed, so the budget is sized for that, not for the whole card."
)


def _eager_default(vram_mb: int | None) -> bool:
    """Whether to skip CUDA-graph capture for a card of this size.

    An UNREADABLE card returns True for the same reason the no-VRAM branch of
    :func:`compute_server_args` returns conservative numbers: a card we cannot
    measure could be a small one, and the small card is the case that fails to
    start."""
    if not vram_mb or vram_mb <= 0:
        return True
    return (vram_mb / 1024.0) <= _EAGER_MAX_VRAM_GB


#: The DEFAULT model's weight footprint (Ministral 3 3B FP8, measured 4.47 GiB), kept
#: at 5.0 as a conservative margin. Named so `start()` can tell "the assumption" from
#: "a measurement" instead of comparing against a literal in another function.
_DEFAULT_WEIGHT_GB = 5.0

#: Added to a MEASURED weight footprint before it is spent as a budget.
#:
#: The measurement is file bytes on disk; a loaded model costs a little more than its
#: files (the loader's own buffers, CUDA context, non-KV activations that are not the
#: graph pool). Trusting the bytes exactly is the one way a measured footprint could be
#: less safe than the conservative default it replaces, so the reading buys context and
#: this margin keeps the start. A judgement, not a benchmark -- and a small one, because
#: `_GRAPH_POOL_RESERVE_GB` already holds the large absolute reserve.
_WEIGHT_LOAD_MARGIN_GB = 0.5

#: The longest single sequence this app will ask a server to accept.
#:
#: NOT a limit of the model -- the checkpoint's own ``max_position_embeddings`` binds
#: separately and can be far larger. This is an APP-side cap, and the reason is
#: concurrency: ``max_model_len`` bounds ONE sequence while the KV pool is shared, so a
#: window sized to swallow the largest article in the corpus in a single call would
#: leave room for barely one request in flight, and the sweeps run several. 32768 tokens
#: is ~131k characters -- six times this corpus's average article, and enough to read
#: its 412 KB outlier in four parts rather than two hundred.
_MAX_CONTEXT_TOKENS = 32768

def compute_server_args(
    vram_mb: int | None,
    *,
    vram_free_mb: int | None = None,
    weight_footprint_gb: float = _DEFAULT_WEIGHT_GB,
    kv_mb_per_token: float = _KV_MB_PER_TOKEN,
    model_max_tokens: int | None = None,
    kv_cache_reserve_frac: float = 0.15,
    max_model_len_override: int | None = None,
    gpu_memory_utilization_override: float | None = None,
    enforce_eager_override: bool | None = None,
    max_num_seqs: int | None = None,
) -> dict:
    """Compute the VRAM-dependent server flags from detected VRAM (pure, testable).
    Returns ``{"max_model_len", "gpu_memory_utilization", "enforce_eager", "method",
    "caveat"}``; an explicit override for any field is honoured verbatim.

    THE TWO VALUES ARE DERIVED SEPARATELY, and saying so is the correction here. They
    answer different questions and scale differently:

      * ``gpu_memory_utilization`` is how much of the CARD vLLM may claim, and what is
        left over has to hold the CUDA-graph capture pool plus fragmentation -- a cost
        that tracks the model and the graph count, not the card. So it is set from an
        ABSOLUTE reserve (:data:`_GRAPH_POOL_RESERVE_GB`), capped at vLLM's own 0.90.
      * ``max_model_len`` is how long one sequence may be, which the KV budget bounds --
        and that IS what is left after the weights, so it keeps the post-weights
        derivation.
      * ``enforce_eager`` is whether to capture CUDA graphs at all, which is a
        threshold question about the card rather than a budget split (see
        :data:`_EAGER_MAX_VRAM_GB`).
      * ``max_num_seqs`` is how many sequences may be in flight, which bounds the
        ACTIVATION peak during vLLM's startup memory profiling. Derived from the app's
        own concurrency, never a second independent number (see :func:`start`).

    ``vram_free_mb`` BOUNDS THE BUDGET (2026-08-05, field report). ``vram_mb`` is what
    the card HAS; on a machine where Ollama is also resident, what vLLM can claim is
    the free figure, and ``gpu_memory_utilization`` is a fraction of the TOTAL -- so
    asking for 0.81 of an 8 GB card while 4 GB is already spoken for is a request that
    cannot be met, and vLLM refuses it before the card ever saturates. Passing None
    keeps the old total-derived behaviour byte-for-byte, because a MISSING reading must
    not be treated as "nothing free"; only a real measurement narrows the budget.

    Deriving BOTH from weights + KV, as this used to, produced a utilization that ROSE
    as the card shrank (0.95 at 6 GB, 0.86 at 80 GB): the fixed weight reserve was added
    back at full value while only the remainder was discounted, so the smaller the card
    the more that undiscounted term dominated. On the 8 GB card this app is designed
    around it published 0.94, left 0.48 GiB free, and the engine died in graph capture.

    ON THE 5.0 GB WEIGHT DEFAULT (corrected 2026-07-30): ``DEFAULT_VLLM_MODEL`` is
    Ministral 3 **3B** in FP8, measured at 4.47 GiB loaded. The number stays at 5.0 as an
    explicit conservative MARGIN over the real footprint, not a match to it: over-
    reserving costs context length, under-reserving costs an OOM at startup, and on a
    small card the second failure is much worse. An operator who wants the context back
    sets ``weight_footprint_gb`` or ``max_model_len`` directly, and the override wins.
    """
    # THE METHOD IS COMPOSED IN THREE PARTS, and the middle one is built down in the
    # derivation, where the numbers it quotes are known. Written as one f-string at the
    # top it described an arithmetic the code had stopped performing: it named the
    # weights and the headroom and NOT the graph-pool reserve (subtracted since
    # 2026-08-13) nor the checkpoint's own ceiling, so a reader who did the division
    # got a different answer than the one published beside it. A derivation that shows
    # its work and gets it wrong is worse than one that shows none -- the reader can
    # check it, and checking it finds the app contradicting itself.
    # COMPOSED DOWN IN THE DERIVATION since 2026-09-05, for the reason the comment
    # above already gives about the length clause: the reserve now depends on whether
    # graphs are captured, so a clause written up here would quote a term the code did
    # not subtract for half of all machines. Set to the operator sentence only when the
    # value really is theirs.
    util_clause = "gpu_memory_utilization set by the operator. "
    eager_clause = (
        f"enforce_eager (skip CUDA-graph capture) is set at or below {_EAGER_MAX_VRAM_GB} GB of "
        f"VRAM and left off above it — capture died at 86% of 51 graphs on an 8 GiB card, and "
        f"skipping it costs decode speed rather than a server that never starts."
    )
    len_clause = "max_model_len set by the operator. "
    caveat = (
        "A conservative, DISCLOSED heuristic — not a measured fact. Override "
        "any of these in Settings if the server OOMs or under-uses the GPU."
    )
    if enforce_eager_override is not None:
        eager, eager_how = enforce_eager_override, "enforce_eager set by the operator"
    else:
        eager = _eager_default(vram_mb)
        eager_how = (
            "CUDA-graph capture skipped (an unreadable card could be a small one)"
            if not vram_mb or vram_mb <= 0
            else f"CUDA-graph capture {'skipped' if eager else 'kept'} "
            f"(VRAM {'at or below' if eager else 'above'} {_EAGER_MAX_VRAM_GB} GB)"
        )
    if max_model_len_override is not None and gpu_memory_utilization_override is not None:
        # The method must not claim "verbatim" for a value nobody overrode: with both
        # context flags set but enforce_eager left alone, that third value is still
        # derived, and saying otherwise would misreport how it was reached.
        return {
            "max_model_len": max_model_len_override,
            "gpu_memory_utilization": gpu_memory_utilization_override,
            "enforce_eager": eager,
            "method": f"operator override (verbatim); {eager_how}",
            "caveat": caveat,
        }
    if not vram_mb or vram_mb <= 0:
        # No measured VRAM to derive from. Deliberately BELOW the 0.85 this used to
        # return: an unreadable card could be a small one, and the small card is the
        # case that fails to start.
        return {
            "max_model_len": max_model_len_override or 4096,
            "gpu_memory_utilization": gpu_memory_utilization_override or 0.80,
            "enforce_eager": eager,
            "method": f"no VRAM reading available -- a conservative fixed default; {eager_how}",
            "caveat": caveat,
        }
    vram_gb = vram_mb / 1024.0
    # What vLLM can actually CLAIM, which is the free reading when we have one and the
    # whole card when we do not. Clamped to the total because a driver reading larger
    # than the card is nonsense, and floored at 0 so a full card yields a refusal
    # upstream rather than a negative budget here.
    free_gb = vram_gb
    narrowed = False
    if vram_free_mb is not None and vram_free_mb >= 0:
        free_gb = min(vram_gb, vram_free_mb / 1024.0)
        # A card is never exactly as free as it is large -- the driver and the display
        # server hold some of it -- so "narrowed" needs a gap worth reporting, not any
        # gap at all. Below this the budget still uses the real reading (a little less
        # free IS a little less budget); what the threshold governs is whether the
        # operator is told the numbers describe a shared card.
        narrowed = free_gb < vram_gb - _NARROW_MIN_GAP_GB
    # Bound OUTSIDE the branch below, because the max_model_len derivation subtracts it
    # too: leaving it inside would make an operator-set gpu_memory_utilization raise
    # NameError on the very next block -- a start that fails for a reason that has
    # nothing to do with the override.
    # EAGER MODE RECLAIMS THE CAPTURE POOL (2026-09-05, maintainer ruling on the field
    # measurement). Under --enforce-eager vLLM never allocates the graph pool, so the
    # only thing the reserve still has to cover is fragmentation; holding back the full
    # capture-sized 1.5 GiB there left ~1.9 GB unclaimed on a card whose server was
    # simultaneously refusing 4057-token prompts. The percentage floor drops with it
    # (5% rather than 10%) for the same reason -- both terms exist to size a pool that,
    # in this mode, is not created.
    if eager:
        reserve_gb = max(_EAGER_GRAPH_POOL_RESERVE_GB, vram_gb * 0.05)
    else:
        reserve_gb = max(_GRAPH_POOL_RESERVE_GB, vram_gb * 0.10)
    gpu_util = gpu_memory_utilization_override
    if gpu_util is None:
        # The RESERVE comes off the free figure, but the FRACTION is still of the total
        # -- that is vLLM's own unit, and mixing the two is how a budget that looks
        # conservative asks for memory nobody has.
        #
        # THE FLOOR IS 0.50 ONLY WHEN NOTHING NARROWED IT. That floor exists to stop an
        # unmeasured guess collapsing to an unusable budget; applying it to a MEASURED
        # free figure would do the opposite of this fix -- floor the request back up
        # above what is actually free, which is the request vLLM already refuses. When
        # a real reading says the card is mostly taken, the honest output is a small
        # number that `start()` turns into a named refusal, not a comfortable-looking one.
        floor = 0.05 if narrowed else 0.50
        gpu_util = round(min(_MAX_GPU_UTILIZATION, max(floor, (free_gb - reserve_gb) / vram_gb)), 2)
        # Quotes the terms THIS branch actually used, including which reserve and why
        # -- a reader dividing the printed numbers must reach the printed result.
        util_clause = (
            f"gpu_memory_utilization = ({round(free_gb, 1)} GB available − "
            f"{round(reserve_gb, 2)} GB reserve) ÷ {round(vram_gb, 1)} GB of VRAM, capped at "
            f"{_MAX_GPU_UTILIZATION} (vLLM's own default)"
            + (
                " — the reserve covers allocator fragmentation only, because eager mode "
                "captures no CUDA graphs and so allocates no graph pool"
                if eager
                else " — the reserve is what CUDA-graph capture and fragmentation need, "
                "which does not shrink with the card"
            )
            + ". "
        )
    max_len = max_model_len_override
    if max_len is None:
        # UNIT CORRECTED 2026-08-02. The 0.5 MB figure is per TOKEN, not per 1K
        # tokens: a 7B-class model with plain multi-head attention at fp16 costs
        # 2 (K+V) x 32 layers x 32 heads x 128 dim x 2 bytes = 512 KB per token.
        # Written as "per 1K tokens" and then multiplied by 1000, it over-counted
        # the affordable context by ~1000x, so `est_tokens` came out in the
        # MILLIONS and the 32768 cap silently decided every machine.
        #
        # ...and SUPERSEDED as the first answer 2026-08-13: `kv_mb_per_token` now
        # arrives computed from the checkpoint's own config when it can be read, so
        # the conservative class figure governs only the model we cannot measure.
        # The old note said 0.5 stays "deliberately conservative rather than being
        # lowered to match the shipped 3B model's grouped-query attention (~0.125
        # MB/token)" -- which was right while eight models of unknown shape could be
        # loaded, and is simply wrong when the one model we ship has its shape on disk.
        #
        # KEPT on the post-weights budget rather than re-derived from the new, lower
        # utilization: the field run served 5120 with 24,960 tokens of KV (4.88x
        # concurrency), so this value was demonstrably NOT the thing that failed, and
        # tightening it would regress a number the measurement says works.
        #
        # ...but off the FREE figure when we have one: the weights and the KV cache
        # both have to fit in memory that exists right now, not in memory another
        # process is holding.
        # THE RESERVE COMES OFF HERE TOO (2026-08-13). The two derivations disagreed:
        # `gpu_memory_utilization` holds `reserve_gb` back, so vLLM's whole pool is
        # `free - reserve` and the KV cache lives INSIDE it -- but this line divided
        # `free - weights`, spending memory the utilization had already refused to
        # claim. On the reference card that is 1.5 GB the cache never had, ~15,000
        # tokens of over-estimate at this model's real cost, in the direction that
        # fails at startup rather than the direction that costs context.
        #
        # Subtracted whether or not graphs are captured, because the reserve is held
        # back either way -- see `_GRAPH_POOL_RESERVE_GB`, which says so and gives the
        # reason (the pool disappears under eager; fragmentation does not).
        #
        # ...but ONLY WHERE THE KV FIGURE IS MEASURED, and that restraint is the point.
        # Applied to the fallback too, an 8 GB card drops 5120 -> 2048 -- and 5120 is a
        # number the field has SERVED (24,960 tokens of KV at 4.88x concurrency), so it
        # is demonstrably not what fails. Tightening it here would be internal
        # consistency overruling a measurement, which is the one thing the recorded
        # rule about this function forbids. The fallback is already ~5x over-stating
        # this model's real cost per token; that slack more than covers the reserve.
        measured_kv = kv_mb_per_token != _KV_MB_PER_TOKEN
        spoken_for = weight_footprint_gb + (reserve_gb if measured_kv else 0.0)
        # FLOORED AT ZERO, NOT AT HALF A GIGABYTE. The old 0.5 floor was unreachable in
        # practice -- it needed free < weights, which `_refuse_if_the_card_is_taken`
        # already refuses by name upstream -- and subtracting the reserve made it LIVE,
        # for the ordinary state of a card holding a display server. There it published
        # half a gigabyte of KV that the utilization had already declined to claim: a
        # window computed from memory nobody has. Zero lets the documented 2048 floor
        # apply and say so, which is the honest reading of "nothing is left over", and
        # vLLM refuses such a start loudly rather than on our arithmetic.
        usable_gb = max(0.0, free_gb - spoken_for)
        kv_gb = usable_gb * (1.0 - kv_cache_reserve_frac)
        est_tokens = int((kv_gb * 1024) / max(1e-6, kv_mb_per_token))
        max_len = max(2048, min(_MAX_CONTEXT_TOKENS, (est_tokens // 1024) * 1024 or 2048))
        # THE CHECKPOINT'S OWN CEILING BINDS LAST, and it can pull BELOW the 2048
        # floor: a model that only supports 1024 positions must be asked for 1024, or
        # vLLM refuses to start at all. The floor protects against an unreadable
        # budget, not against the model's published limit.
        if model_max_tokens and model_max_tokens > 0:
            max_len = min(max_len, model_max_tokens)
        # Composed HERE so it quotes the terms this branch actually subtracted --
        # including the reserve, which only comes off when the KV figure is measured,
        # and the checkpoint ceiling, which only exists when the config was read.
        len_clause = (
            f"max_model_len = ({round(free_gb, 1)} GB available − {weight_footprint_gb} GB "
            f"for weights"
            + (
                (
                    f" − {round(reserve_gb, 2)} GB held back for "
                    + ("fragmentation" if eager else "the graph pool")
                )
                if measured_kv
                else ""
            )
            + f", less {kv_cache_reserve_frac:.0%} headroom) ÷ {kv_mb_per_token} MB/token "
            + (
                "(this model's own layers x KV heads x head dim, read from its config)"
                if measured_kv
                else "(a 7B-class fp16 multi-head fallback -- this model's own shape "
                "could not be read, so the graph-pool reserve is left in the divisor "
                "rather than tightening a number the field has served)"
            )
            + ", rounded down to a multiple of 1024, floored at 2048, capped at "
            f"{_MAX_CONTEXT_TOKENS}"
            + (
                f", then capped again at the checkpoint's own {model_max_tokens}-token limit"
                if model_max_tokens and model_max_tokens > 0
                else ""
            )
            + ". "
        )
    method = util_clause + len_clause + eager_clause
    out = {
        "max_model_len": max_len,
        "gpu_memory_utilization": gpu_util,
        "enforce_eager": eager,
        "method": method if not narrowed else method + _NARROWED_NOTE.format(
            free=round(free_gb, 1), total=round(vram_gb, 1)
        ),
        "caveat": caveat,
    }
    if max_num_seqs is not None:
        out["max_num_seqs"] = max_num_seqs
    return out


# --------------------------------------------------------------------------- #
#  Start / stop the server (subprocess, bound to loopback)
# --------------------------------------------------------------------------- #
def server_argv(
    model: str,
    *,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    max_model_len: int | None = None,
    gpu_memory_utilization: float | None = None,
    enforce_eager: bool = False,
    max_num_seqs: int | None = None,
) -> list[str]:
    """Build the server command line (pure -- testable without a real venv).
    Prefers the ``vllm`` console script installed in the managed venv (the
    current documented CLI, ``vllm serve <model>``); falls back to the module
    invocation if the console script is absent (an older/differently-laid-out
    install), so a start attempt is not defeated by one missing entry point."""
    console = venv_bin("vllm")
    if console.is_file():
        argv = [str(console), "serve", model]
    else:
        argv = [str(venv_python()), "-m", "vllm.entrypoints.openai.api_server", "--model", model]
    # Resolved here, not defaulted in the signature: a signature default binds at
    # import and would freeze whatever OO_PORT was then -- the same staleness that
    # let the server and the client disagree about the address.
    if port is None:
        from src.llm.vllm_client import default_vllm_port

        port = default_vllm_port()
    argv += ["--host", host, "--port", str(port)]
    if max_model_len is not None:
        argv += ["--max-model-len", str(max_model_len)]
    if gpu_memory_utilization is not None:
        argv += ["--gpu-memory-utilization", str(gpu_memory_utilization)]
    if enforce_eager:
        # A bare switch, not a value flag. Present on both entry points above
        # (it is an EngineArgs option, which the module invocation also parses).
        argv.append("--enforce-eager")
    if max_num_seqs is not None:
        argv += ["--max-num-seqs", str(max_num_seqs)]
    return argv


_PARAM_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*[Bb](?![A-Za-z0-9])")
# Quantisation hints that appear in real repo/tag names. ~0.6 GB per billion params is
# the 4-bit ballpark (4 bits of weight + scales/zeros overhead); fp16/bf16 is 2.0.
_QUANT_HINTS = ("q4", "q5", "q8", "awq", "gptq", "int4", "int8", "4bit", "8bit", "nf4")
# FP8 is ~1 byte/param. Named separately from the 4-bit hints because it is a real,
# distinct tier -- and because assuming fp16 for anything unlabelled is what produced a
# wrong figure in the field (Ministral 3's Instruct checkpoints ship FP8 without saying
# so in the repo name).
_FP8_HINTS = ("fp8", "f8")


def estimate_weights_gb(model: str) -> dict:
    """Rough weight footprint for a model id, or an honest "unknown".

    vLLM loads fp16/bf16 by default, so an 8B model needs ~16 GB of WEIGHTS ALONE --
    it cannot start on an 8 GB card no matter how the KV cache is tuned. That is
    exactly the failure a maintainer hit with ``Ministral-3-8B-Instruct-2512`` on an
    8 GB GPU, and before this it surfaced only as a silent death.

    This is a HEURISTIC over the model NAME and says so: ``method`` states how the
    number was reached and ``confident`` is False whenever the name did not actually
    carry a parameter count. It never fabricates a figure -- an unparseable name
    returns None and the caller must not pretend to know.
    """
    name = (model or "").lower()
    m = _PARAM_RE.search(name)
    if not m:
        return {
            "params_b": None,
            "weights_gb": None,
            "quantised": None,
            "confident": False,
            "method": "no parameter count in the model name -- footprint unknown",
        }
    params = float(m.group(1))
    quantised = any(h in name for h in _QUANT_HINTS)
    fp8 = any(h in name for h in _FP8_HINTS)
    # A RANGE, not a point estimate. The earlier version reported a single fp16 figure
    # and was WRONG in the field: Ministral 3's Instruct checkpoints ship in FP8, so
    # "Ministral-3-8B-Instruct-2512" is ~8 GB of weights, not the ~16 GB that was
    # published to a maintainer. A model NAME does not carry its dtype, so claiming one
    # number was fabricated precision. The honest form states both ends and lets the
    # caller refuse only when even the OPTIMISTIC end does not fit.
    if quantised:
        low = high = params * 0.6
        basis = "4-bit quantised (from the name)"
    elif fp8:
        low = high = params * 1.0
        basis = "FP8 (from the name)"
    else:
        low, high = params * 1.0, params * 2.0
        basis = (
            "dtype NOT stated in the name -- FP8 (1 GB/B) to fp16/bf16 (2 GB/B); "
            "many recent Instruct checkpoints ship FP8"
        )
    return {
        "params_b": params,
        "weights_gb_low": round(low, 1),
        "weights_gb_high": round(high, 1),
        # Kept for callers that want one number to show: the OPTIMISTIC end, so nothing
        # downstream can overstate a model's cost.
        "weights_gb": round(low, 1),
        "quantised": quantised,
        "confident": True,
        "method": (
            f"{params:g}B parameters x {basis}, read from the model NAME -- "
            "weights only, excludes KV cache and activations"
        ),
    }


def vram_fit(model: str, vram_mb: int | None) -> dict:
    """Does this model's weight footprint plausibly fit this card?

    Verdicts: ``fits`` / ``tight`` / ``too_large`` / ``unknown``. ``unknown`` is a real
    answer, not a soft pass -- when the name carries no parameter count nothing is
    claimed either way, and the caller proceeds rather than refusing on a guess.
    """
    est = estimate_weights_gb(model)
    if not vram_mb or vram_mb <= 0 or est["weights_gb"] is None:
        return {"verdict": "unknown", "estimate": est, "vram_gb": None}
    vram_gb = round(vram_mb / 1024.0, 1)
    # Judge on the OPTIMISTIC end of the range. A refusal built on the pessimistic end
    # would block models that actually fit -- exactly the mistake that reported ~16 GB
    # for an FP8 8B. "too_large" now means "cannot fit even at the most favourable dtype
    # the name permits", which is a claim the estimate can actually support.
    low = est["weights_gb_low"]
    high = est.get("weights_gb_high", low)
    if low >= vram_gb:
        verdict = "too_large"
    elif high > vram_gb * 0.75:
        # Either genuinely close, or unknown-dtype where the pessimistic end is close.
        verdict = "tight"
    else:
        verdict = "fits"
    return {"verdict": verdict, "estimate": est, "vram_gb": vram_gb}


# --------------------------------------------------------------------------- #
#  START JOURNAL (field report 2026-08-05, and the operator's own ask: "shouldn't
#  we develop a diagnostic tool that would help identify the root cause of all
#  of this?")
#
#  Five rounds of "vLLM won't start" were each diagnosed from a DIFFERENT artifact,
#  and the one that finally named the cause was install_attempts.jsonl -- a bounded
#  append-only journal in this very module. What had no journal was the START, and
#  starts are where this fails:
#
#    * ``start_outcome()`` is process-local and holds only the LAST spawn, so a
#      restart erases every death;
#    * ``server.log`` is opened "wb" per start, so each attempt DESTROYS the
#      evidence of the one before it -- the file whose whole job is explaining a
#      failure is overwritten by the next failure;
#    * the recovery re-attempts every 30s while a load takes 60-90s, so a server
#      that dies at t+40 is respawned at t+60 and reports "starting" forever. The
#      operator sees steady progress and it is a crash loop.
#
#  So: record every spawn, and record its exit WITH the failure excerpt, at the
#  moment the exit is first observed. Bounded and atomic exactly like the install
#  journal, whose helpers this reuses.
#
#  2026-08-06 -- the journal was built and STILL did not carry a reason, because two
#  of its own bounds worked against it, and a third defect made it disposable:
#
#    * the excerpt spent its whole 400-character budget on six lines of lead, so the
#      matched signature line was truncated away every time (see `failure_excerpt`);
#    * a bounded excerpt cannot hold a whole traceback anyway, and the log it was read
#      from was gone 30 seconds later -- so a FAILED start now keeps its complete log
#      under `failed_start_log_dir()`, newest few only;
#    * the journal lived inside the venv, which "reinstall vLLM" deletes -- and
#      reinstalling is what an operator does when a server will not start, so the
#      record was destroyed by the very response the failure provokes. It now lives
#      in `data_dir()`, and the in-venv file is migrated once.
# --------------------------------------------------------------------------- #

#: Exits already journalled, keyed by pid, so a probe called many times records a
#: transition ONCE. Process-local: a restart re-reads the file, never re-writes it.
_exits_noted: set[int] = set()
#: Held while an exit is noted and its copy registered, and by `start()` from noting the old server's exit to installing the new one.
_exit_lock = threading.RLock()
#: pid -> (preserved path, reason it was not kept), so every later poll of the same exit still says where the log is or why it is not.
_exit_preserved: dict[int, tuple[str | None, str | None]] = {}

#: Characters of failure excerpt kept in the journal. Larger than the interactive
#: default because this is the copy that OUTLIVES the log it was read from.
_JOURNAL_EXCERPT_CHARS = 1200


def _start_history_path() -> Path:
    """OUTSIDE the venv, deliberately (2026-08-06).

    This journal used to live in ``venv_dir()``, which an operator destroys whenever
    they reinstall vLLM -- and reinstalling is the first thing anyone tries when a
    server will not start. The record built to diagnose repeated start failures was
    deleted by the most common response to a start failure. ``_legacy_start_history_path``
    is read once and migrated so nothing already written is lost."""
    return data_dir() / "vllm_start_attempts.jsonl"


def _legacy_start_history_path() -> Path:
    return venv_dir() / "start_attempts.jsonl"


def _migrate_start_history(path: Path) -> None:
    """One-time move of the in-venv journal to its durable home. Best-effort: a journal
    that cannot be migrated is still a journal that can be appended to."""
    if path.exists():
        return
    try:
        legacy = _legacy_start_history_path()
        if legacy.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(path, legacy.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - losing old history must not stop new history
        log_failure(_LOG, "could not migrate the vLLM start journal", exc, level=logging.INFO)


#: How many FAILED starts keep their full server log. Small on purpose: the newest few
#: answer "why does it keep dying", and each is a few hundred KB at most.
_FAILED_LOG_KEEP = 5


def failed_start_log_dir() -> Path:
    """Where a failed start's complete log is preserved, outside the venv for the same
    reason the journal is."""
    return data_dir() / "vllm_failed_starts"


#: A half-written copy younger than this may belong to a copy in flight in another thread, so the sweep leaves it alone.
_ORPHAN_COPY_MIN_AGE_S = 60.0


def _sweep_orphan_copies(dest_dir: Path) -> None:
    """Remove ``*.log.tmp`` files a killed copy left behind (nothing else globs them). Housekeeping: a failure is logged and never stops the copy."""
    try:
        now = time.time()
        for orphan in dest_dir.glob("*.log.tmp"):
            try:
                if now - orphan.stat().st_mtime > _ORPHAN_COPY_MIN_AGE_S:
                    orphan.unlink(missing_ok=True)
            except OSError as exc:
                log_failure(_LOG, "could not remove a leftover preserved-log temp file", exc, level=logging.INFO)
    except OSError as exc:
        log_failure(_LOG, "could not look for leftover preserved-log temp files", exc, level=logging.INFO)


def _preserve_failed_log_result(pid: int | None, returncode: int) -> tuple[str | None, str | None]:
    """Copy the server log of a start that just FAILED, before the next start truncates it.

    ``server.log`` is opened ``"wb"`` per start, so each failure destroys the evidence of
    the one before it -- and with the recovery loop respawning every 30 s while a load
    takes 60-90 s, that window is far too short for a human to look. The excerpt in the
    journal is the at-a-glance answer; this is the whole thing, for when the excerpt's
    bounded window is not enough.

    Best-effort and bounded: never raises, keeps only the newest few, and returns the
    path it wrote so the status payload can name it, with a reason when it kept nothing.

    THE COPY IS SCRUBBED, line by line, as it is written: a server log can echo a path, a
    URL or a config line that holds a key, and this file is carried in the Diagnostics
    bundle. It is written to a temporary name and renamed into place, so a failure part
    way leaves nothing under the preserved name -- NEVER a raw copy and never a half-clean
    one. A line the scrub cannot check is replaced whole by its withheld marker.

    ITS ONE BOUND, stated rather than left to be rediscovered: the copy happens when the
    exit is first OBSERVED, so a death nobody polled between and the next start is still
    lost. That is the same window the journal's excerpt has always had, and the field
    journal shows every one of ten exits being recorded, so it holds in practice --
    but a caller that stops polling stops preserving."""
    try:
        src_path = server_log_path()
        if not src_path.is_file() or src_path.stat().st_size == 0:
            return None, None
        dest_dir = failed_start_log_dir()
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        _sweep_orphan_copies(dest_dir)
        dest = dest_dir / f"{stamp}-pid{pid or 0}-rc{returncode}.log"
        tmp = dest_dir / (dest.name + ".tmp")
        try:
            with src_path.open("rb") as src, tmp.open("wb") as out:
                for scrubbed_line in _scrubbed_lines(src):
                    out.write(scrubbed_line)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001 - preserving evidence must never break a probe
        log_failure(_LOG, "could not preserve the failed vLLM server log", exc, level=logging.INFO)
        return None, _PRESERVE_FAILED_REASON
    # the scrubbed copy IS kept from here on: a failed cleanup of older copies must not report it as not kept
    try:
        for stale in sorted(dest_dir.glob("*.log"))[:-_FAILED_LOG_KEEP]:
            stale.unlink(missing_ok=True)
    except OSError as exc:
        log_failure(_LOG, "could not remove an older preserved vLLM server log", exc, level=logging.INFO)
    return str(dest), None


_COPY_PENDING_REASON = "the log of this exit is still being copied with the passphrase taken out"
#: pid -> the thread copying that exit's log. A start waits for these before it truncates server.log.
_exit_copies: dict[int, threading.Thread] = {}


def _start_exit_copy(pid: int, code: int) -> None:
    """Copy the failed log off the status probe: a 64 MB log takes about four seconds to check line by line, and a poll must not wait that long.

    The exit is journalled first, with the copy still pending, and the copy's outcome is journalled as a second line when it ends.
    :func:`_wait_for_exit_copies` makes the next start wait for it, because that start truncates the log being read."""

    def _run() -> None:
        try:
            preserved, reason = _preserve_failed_log_result(pid, code)
        except Exception as exc:  # noqa: BLE001 - never leave the exit saying "still copying"
            log_failure(_LOG, "could not preserve the failed vLLM server log", exc, level=logging.INFO)
            preserved, reason = None, _PRESERVE_FAILED_REASON
        _exit_preserved[pid] = (preserved, reason)
        _record_start_attempt({
            "at": time.time(),
            "event": "exit_log_preserved",
            "pid": pid,
            "returncode": code,
            "full_log": preserved,
            "full_log_reason": reason,
        })

    t = threading.Thread(target=_run, name="vllm-exit-log-copy", daemon=True)
    _exit_copies[pid] = t
    t.start()


def _wait_for_exit_copies() -> None:
    """Block until every pending failed-log copy has ended (the caller is about to truncate the log they read)."""
    for pid, t in list(_exit_copies.items()):
        t.join()
        _exit_copies.pop(pid, None)


_PRESERVE_FAILED_REASON = "the server log was not kept: copying it with the passphrase taken out failed, and a raw copy is never made instead"


def _preserve_failed_log(pid: int | None, returncode: int) -> str | None:
    """The path :func:`_preserve_failed_log_result` wrote, or ``None``."""
    return _preserve_failed_log_result(pid, returncode)[0]


def failed_start_logs() -> list[dict]:
    """The preserved failed-start logs, newest last. Names only -- a reader asks for one
    by path rather than having the bundle carry every byte."""
    try:
        return [
            {"path": str(p), "bytes": p.stat().st_size}
            for p in sorted(failed_start_log_dir().glob("*.log"))
        ]
    except OSError:
        return []


#: Bytes of the newest failed log carried IN the diagnostics bundle. A whole vLLM
#: startup log is tens of KB, so this is the complete answer in the common case, and a
#: stated head/tail split when it is not.
_BUNDLED_FAILED_LOG_BYTES = 64_000


def newest_failed_start_log(*, limit: int = _BUNDLED_FAILED_LOG_BYTES) -> dict:
    """The most recent FAILED start's complete log, for the diagnostics bundle.

    Why carry the bytes rather than just the path: five rounds of "vLLM will not start"
    were each diagnosed from an exported bundle, and every one of them ended in another
    request for a file the bundle did not contain. A start that is failing right now
    makes this the single most valuable thing in the export.

    Head-and-tail when it is too long, with the gap STATED -- never two halves a reader
    could mistake for one continuous log."""
    logs = failed_start_logs()
    if not logs:
        return {
            "available": False,
            "reason": "no failed start has been recorded since this was added",
        }
    newest = Path(logs[-1]["path"])
    half = limit // 2
    try:
        # Scrubbed on READ as well as on copy: a log kept by an older build is raw on the disk, and the passphrase may have changed since
        # a newer one was copied. Streamed line by line BEFORE any cut, so a key that straddles the cut leaves no prefix and a big log is
        # never held whole in memory.
        ends = _scrubbed_log_ends(newest, head_cap=half, keep=limit)
    except OSError as exc:
        log_failure(_LOG, "could not read the newest preserved failed-start log", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the diagnostics answer; the log keeps the detail.
        return {"available": False, "reason": "could not read the newest failed-start log (see the log)"}
    out: dict = {
        "available": True,
        "path": str(newest),
        "bytes": ends["file_size"],
        "scrubbed_bytes": ends["scrubbed_bytes"],
    }
    if ends["scrubbed_bytes"] <= limit:
        out["text"] = ends["tail"].decode("utf-8", errors="replace")
        out["truncated"] = False
        return out
    out["truncated"] = True
    out["elided_bytes"] = ends["scrubbed_bytes"] - 2 * half
    out["head"] = ends["head"][:half].decode("utf-8", errors="replace")
    out["tail"] = ends["tail"][-half:].decode("utf-8", errors="replace")
    return out


def _record_start_attempt(record: dict) -> None:
    """Append one bounded, atomic line. Never raises: a journal that can break the
    thing it records is worse than no journal (the recorded crash-recovery lesson)."""
    try:
        path = _start_history_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # the server's log excerpt and its arguments enter the journal here, so the held passphrase (and a credential shape) is taken out here
        line = json.dumps(_scrub_history(record), ensure_ascii=False, separators=(",", ":"))
        with file_lock(path):  # the one-time move, the append and the trim are one section (R176)
            _migrate_start_history(path)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > _ATTEMPTS_CAP:
                _atomic_write_text(path, "\n".join(lines[-_ATTEMPTS_CAP:]) + "\n")
    except Exception as exc:  # noqa: BLE001 - never break a start to record it
        log_failure(_LOG, "could not record a vLLM start attempt", exc, level=logging.INFO)


def start_history(limit: int | None = None) -> list[dict]:
    """Every recorded spawn and exit, oldest first. Survives restarts -- and, since
    2026-08-06, a vLLM reinstall -- which is the whole point: ``start_outcome()``
    forgets on every boot, and the venv forgets on every reinstall."""
    path = _start_history_path()
    try:
        raw = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        # Nothing at the durable path yet: an install that has not started since the
        # move still has its history in the venv, and reading it is how a reader who
        # asks BEFORE the next start still sees it.
        try:
            raw = _legacy_start_history_path().read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
    out: list[dict] = []
    for ln in raw:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue  # a torn tail line is skipped, never fatal
        if isinstance(rec, dict):
            out.append(_scrub_history(rec))  # a line an older build wrote is read through the scrub too
    return out[-limit:] if limit else out


def recent_start_failures(within_s: float = 600.0) -> dict:
    """Is this a slow load, or the same start dying over and over?

    The distinction the operator could not make and neither could the app: with a
    3s watch window and a 30s recovery interval against a 60-90s load, a crash loop
    and a healthy start both read as "starting". Counting the JOURNAL tells them
    apart -- and only ever from recorded exits, so "still loading" is never
    fabricated into a failure.
    """
    now = time.time()
    exits = [
        r for r in start_history()
        if r.get("event") == "exited" and (now - float(r.get("at") or 0)) <= within_s
    ]
    return {
        "exits": len(exits),
        "within_s": within_s,
        "last_reason": (exits[-1].get("advice") or exits[-1].get("detail")) if exits else None,
        "last_returncode": exits[-1].get("returncode") if exits else None,
    }


def cuda_toolkit_present() -> bool:
    """Whether a CUDA TOOLKIT (``nvcc``) is on this machine -- not merely a driver.

    The distinction is the whole point. ``detect_gpu()`` asks whether a card and its
    driver are present, which is all that RUNNING a model needs; this asks whether the
    machine can COMPILE CUDA, which is what any JIT path needs. A laptop with an RTX
    4070 and a stock driver install answers yes to the first and no to the second, and
    conflating them is what let a start reach the last step of engine init before dying.

    Deliberately mirrors the lookup FlashInfer itself performs (``nvcc`` on PATH, then
    ``CUDA_HOME``/``CUDA_PATH``, then ``/usr/local/cuda``) so this predicts ITS outcome
    rather than a plausible-looking approximation of it. Read-only; never raises.
    """
    if shutil.which("nvcc"):
        return True
    for var in ("CUDA_HOME", "CUDA_PATH"):
        root = (os.environ.get(var) or "").strip()
        if root and (Path(root) / "bin" / "nvcc").is_file():
            return True
    try:
        return (Path("/usr/local/cuda") / "bin" / "nvcc").is_file()
    except OSError:  # noqa: BLE001 - an unreadable path is not a toolkit
        return False


def _server_env() -> dict[str, str]:
    """The environment the SERVER is spawned with: the app's model store, plus offline.

    Field report 2026-08-05, and the fourth cause in this chain. The weights were
    cached and the server still died at startup::

        Error retrieving file list: [Errno -3] Temporary failure in name resolution
        ... thrown while requesting HEAD
        https://huggingface.co/<repo>/resolve/main/preprocessor_config.json

    huggingface_hub revalidates repo METADATA over the network even when every weight
    is in the cache, so a machine with no clearnet -- which is this app's normal state
    -- lost the start to a DNS failure over a file it did not need.

    OFFLINE IS THE HONEST SETTING HERE, not merely the working one. Activation already
    REFUSES to start on uncached weights precisely so the server never fetches several
    GB from a subprocess this app's socket guard cannot see; without these flags that
    promise held only for the weights themselves, and only because DNS happened to
    fail. Now the subprocess cannot reach out at all, and an uncached model fails fast
    and locally instead of quietly downloading.

    NOT in ``launch_env()``, deliberately: the weights DOWNLOAD shares that helper and
    must be online. Serve is offline, download is online, and they differ by exactly
    this function.

    The usage-stats opt-outs are the documented vLLM names for a reporter that is
    opt-OUT by default. This project sends no telemetry, and a bundled subprocess
    doing so on its behalf is the same thing wearing a different process id.
    """
    from src.llm.model_store import launch_env

    env = launch_env()
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    env["VLLM_NO_USAGE_STATS"] = "1"
    env["DO_NOT_TRACK"] = "1"
    env["HF_HUB_DISABLE_TELEMETRY"] = "1"

    # NO COMPILER, NO JIT SAMPLER (field report 2026-08-09, and the cause of ten
    # identical deaths this chain never named).
    #
    # vLLM 0.26 picks FlashInfer for top-k/top-p sampling when the package is present,
    # and FlashInfer COMPILES that kernel on first use. So the very last step of engine
    # init -- `warmup_kernels` -> `sample_tokens`, AFTER the weights are in VRAM and the
    # KV cache is allocated -- shells out to `nvcc`, and on a machine with the NVIDIA
    # DRIVER but no CUDA TOOLKIT it dies::
    #
    #     RuntimeError: Could not find nvcc and default cuda_home='/usr/local/cuda'
    #                   doesn't exist
    #
    # That is why the operator saw the model load into VRAM and then vanish: the death
    # is ~78 s in, with the card already full. Inference needs the driver; nvcc is a
    # BUILD dependency, and requiring a multi-gigabyte toolkit to answer one prompt
    # would break the app's whole "it just works" promise. vLLM's native PyTorch
    # sampler needs no compiler and is the path it used before FlashInfer existed.
    #
    # CONDITIONAL, not blanket: where a toolkit IS installed, FlashInfer compiles fine
    # and is faster, so this defers to it. The condition is a real machine fact rather
    # than a guess, and an operator-set value still wins.
    if not os.environ.get("VLLM_USE_FLASHINFER_SAMPLER") and not cuda_toolkit_present():
        env["VLLM_USE_FLASHINFER_SAMPLER"] = "0"

    # AND THE COMPUTE CACHES. Pointing HF_HOME at the app folder moved the WEIGHTS;
    # it did nothing about torch's Inductor cache, Triton's kernel cache or the CUDA
    # JIT cache, all of which write into $HOME on first run. They are GB-capable and
    # they are exactly what makes "everything the app downloads lives in the app
    # folder" (the standing ruling) true or a fiction.
    #
    # Set at SERVE only, and the split is deliberate: XDG_CACHE_HOME also governs
    # pip's wheel cache, and moving that would make the next reinstall re-download
    # several GB it already has. Install keeps the system cache; the server, which
    # runs no pip, gets the blanket redirect so anything else honouring XDG lands
    # here too.
    #
    # THE WHOLE BLOCK DEGRADES, including resolving the root: ``data_dir()`` creates
    # the directory it returns, so on a read-only volume this would raise BEFORE the
    # per-var guard below could catch anything -- and a start must never die because a
    # CACHE could not be placed. Failing here just leaves the backend on its own
    # defaults, which is where it wrote before this redirect existed.
    try:
        root = _cache_root()
    except OSError:  # noqa: BLE001 - see above
        return env
    for var, sub in (
        ("XDG_CACHE_HOME", ""),
        ("TRITON_CACHE_DIR", "triton"),
        ("TORCHINDUCTOR_CACHE_DIR", "inductor"),
        ("CUDA_CACHE_PATH", "nv"),
        ("VLLM_CACHE_ROOT", "vllm"),
        ("VLLM_CONFIG_ROOT", "vllm-config"),
    ):
        # An operator-set value WINS, as everywhere else in this module.
        if (os.environ.get(var) or "").strip():
            continue
        target = root / sub if sub else root
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:  # noqa: BLE001 - an unwritable cache dir must not block a start
            continue
        env[var] = str(target)
    return env


def _cache_root() -> Path:
    """Where the server's compute caches live: inside the app's own data folder."""
    from src.paths import data_dir

    return data_dir() / "cache"


#: How long to wait for the driver to report memory an unloaded model has given back.
#: An unload is asynchronous -- Ollama answers before the allocator has returned the
#: pages -- so measuring immediately reads the card we had, not the one we made.
_VRAM_SETTLE_TIMEOUT_S = 6.0
_VRAM_SETTLE_POLL_S = 0.3


def _free_vram_mb() -> int | None:
    """The card's free memory right now, or None if it cannot be read."""
    from src.llm.backend import detect_gpu

    v = detect_gpu().get("vram_free_mb")
    return v if isinstance(v, int) else None


def clear_gpu_for_vllm(*, settle: float = _VRAM_SETTLE_TIMEOUT_S) -> dict:
    """Ask the OTHER local backend to stop holding the GPU, then wait for the driver
    to agree, and report both readings.

    Returns ``{"free_mb_before", "free_mb_after", "ollama": {...}, "waited_s"}``. The
    before/after pair is the honest form: it says what was actually recovered rather
    than asserting that something was, and a run where nothing was held shows two
    equal numbers instead of a claim.

    Never raises. Failing to clear the card is a worse start, not a failed one -- and
    on a machine with no Ollama at all this is a measurement and nothing else.
    """
    before = _free_vram_mb()
    try:
        from src.llm.ollama_lifecycle import release_vram

        released = release_vram()
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log_failure(_LOG, "could not clear the GPU before starting vLLM", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the start answer and its toast; the log keeps the detail.
        released = {"released": [], "reason": "the GPU could not be cleared before the start (see the log)", "attempted": True}
    waited = 0.0
    if released.get("released") and before is not None:
        # Poll until the reading stops improving, not for a fixed nap: the release is
        # usually sub-second, and a hardcoded sleep would tax every start for the
        # worst case.
        deadline, last = time.monotonic() + settle, before
        while time.monotonic() < deadline:
            time.sleep(_VRAM_SETTLE_POLL_S)
            waited += _VRAM_SETTLE_POLL_S
            now = _free_vram_mb()
            if now is None:
                break
            if now <= last:
                break
            last = now
    return {
        "free_mb_before": before,
        "free_mb_after": _free_vram_mb(),
        "ollama": released,
        "waited_s": round(waited, 1),
    }


def _refuse_if_the_card_is_taken(
    model: str, gpu: dict, release: dict, *, allow_oversized: bool
) -> None:
    """Refuse, by name and with the numbers, when the weights cannot fit in the memory
    that is actually FREE -- even though they would fit the card.

    ``vram_fit`` already refuses a model too large for the GPU; this is the sibling
    case the field hit, where the model fits the hardware and not the moment. Silence
    here is what produced "exited immediately (code 1)" with a card that was never
    even saturated: vLLM checks free memory against its total-derived budget and
    refuses before filling anything, and that refusal reached the operator as an exit
    code. Honouring ``allow_oversized`` keeps the operator's override meaningful in
    both directions.
    """
    if allow_oversized:
        return
    free_mb = release.get("free_mb_after")
    if not isinstance(free_mb, int) or free_mb <= 0:
        return  # no reading is not a reading of zero
    fit = vram_fit(model, gpu.get("vram_mb"))
    est = fit.get("estimate") or {}
    need_gb = est.get("weights_gb_low")
    if not isinstance(need_gb, (int, float)):
        return  # an unparseable model name is a gap, never grounds to refuse
    free_gb = free_mb / 1024.0
    if free_gb >= need_gb:
        return
    held = release.get("ollama") or {}
    who = ", ".join(str(e.get("model")) for e in (held.get("released") or []))
    total_gb = fit.get("vram_gb")
    detail = (
        f"{model} needs about {need_gb} GB of weights and only {free_gb:.1f} GB of this "
        f"{total_gb} GB GPU is free"
    )
    if who:
        detail += f" even after asking Ollama to release {who}"
    elif held.get("reason"):
        detail += f" ({held['reason']})"
    raise VllmUnsupportedError(
        detail + ". Something else on this machine is holding the card -- check "
        "`nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv`, "
        "free it, and start again. Ollama can serve this model on far less memory in "
        "the meantime."
    )


def start(
    model: str,
    *,
    max_model_len: int | None = None,
    gpu_memory_utilization: float | None = None,
    weight_footprint_gb: float | None = None,
    allow_oversized: bool = False,
    popen: Callable[..., subprocess.Popen] | None = None,
) -> dict:
    """Launch the vLLM server as a subprocess bound to loopback. Refuses outright
    on a CPU-only machine (RULED, §8) -- Ollama is the CPU path, never vLLM's CPU
    mode presented as viable. ``popen`` is injectable for tests (never a real
    subprocess in the test suite).

    THE CARD IS CLEARED FIRST (2026-08-05). Ollama and vLLM want the same GPU and
    nothing sequenced them, so a start would size its budget for the whole card while
    Ollama sat on several gigabytes of it. This asks Ollama to drop model residency,
    re-measures, and only then computes the budget -- and it happens HERE rather than
    in ``activation.ensure_running`` because ``POST /api/llm/vllm/start`` reaches this
    function directly: a gate on one entry point is not a gate (the standing lesson).
    """
    global _proc
    from src.llm.backend import detect_gpu

    if not is_installed():
        raise VllmLifecycleError("vLLM is not installed. Run the install flow first.")
    # R762: an address on another computer is refused BEFORE the GPU is touched (clearing it
    # would unload Ollama's models for a server this app will never start or contact). The same
    # step reads where the server will listen (row 247): the configured address, never a fixed one.
    url = base_url()  # read ONCE: the bind, the occupancy probe and the answer all name this same address
    bind_host, bind_port = bind_address(url)
    gpu = detect_gpu()
    if not gpu.get("available"):
        raise VllmUnsupportedError(
            "No GPU detected -- vLLM's CPU mode is not a viable option on this machine. "
            "Ollama is the CPU-first backend; use it instead."
        )
    if process_alive() or is_running():
        return {"started": False, "reason": "already running", "base_url": shown_address(url)}
    # Refuse a model whose WEIGHTS alone exceed the card, with the numbers, instead of
    # letting it CUDA-OOM into a silent death (field report 2026-07-29). Acknowledgeable
    # rather than absolute -- the estimate reads the model NAME, so a quantised repo
    # that does not say so in its name must still be startable by an operator who knows
    # better. Never fires on `unknown`: refusing on a guess would be its own fabrication.
    fit = vram_fit(model, gpu.get("vram_mb"))
    if fit["verdict"] == "too_large" and not allow_oversized:
        est = fit["estimate"]
        lo, hi = est["weights_gb_low"], est.get("weights_gb_high", est["weights_gb_low"])
        span = f"{lo} GB" if lo == hi else f"{lo}-{hi} GB"
        raise VllmUnsupportedError(
            f"{model} needs about {span} of weights ({est['method']}), but this GPU has "
            f"{fit['vram_gb']} GB -- so it does not fit even at the most favourable "
            "precision, before any KV cache. Use a smaller variant (the 3B class fits "
            "8 GB), a 4-bit AWQ/GPTQ build, or Ollama, which runs quantised models on "
            "far less memory."
        )
    # Clear the card, THEN measure. Order matters: a free reading taken before the
    # release would describe the machine we are about to change.
    release = clear_gpu_for_vllm()
    free_mb = release["free_mb_after"]
    from src.llm.concurrency import concurrency_for

    # THE MODEL'S OWN WEIGHTS, when they can be measured and only when they are
    # BIGGER than the default assumption (2026-08-11 bench run). ``weight_footprint_gb``
    # defaults to 5.0 -- a margin over the DEFAULT model, measured at 4.47 GiB -- and
    # every start used it whatever was being loaded. A bench sweeping 0.8B to 3.8B
    # models therefore sized every KV budget for one model's size: SmolLM3-3B (~6 GB
    # of weights) was told 2.63 GB remained after weights, asked for a context that
    # could not fit, and the engine died on "No available memory for the cache blocks".
    #
    # THE ASYMMETRY WAS DELIBERATE AND IS NOW SUPERSEDED (2026-08-13, maintainer:
    # "this is the 3B model version, it's much smaller than the 7b, hence context
    # should be increased accordingly to ingest longer articles"). It read: applying a
    # SMALLER measurement would grow max_model_len for small models, "to buy context
    # nobody asked for". Context is now exactly what is being asked for -- a 2048-token
    # window cannot carry an article from this corpus, so the sweeps split it into
    # twenty parts or fail outright -- and the premise has changed underneath it too:
    # the bench that motivated the one-way rule swept models of unknown shape, and the
    # roster is now ONE model whose weights are on the disk in front of us.
    #
    # WHAT KEEPS IT SAFE IN THE NEW DIRECTION. `measured_weight_gb` is itself
    # conservative -- it counts every weight file under the revision, so a repo shipping
    # both a consolidated and a sharded copy (Mistral's do) reports roughly double what
    # the loader reads. On top of that the measurement is FILE BYTES, and a loaded model
    # costs a little more, so a margin is added rather than trusting the bytes exactly.
    # The graph-pool reserve and the KV headroom fraction are untouched and sit on top.
    footprint = weight_footprint_gb if weight_footprint_gb is not None else _DEFAULT_WEIGHT_GB
    if weight_footprint_gb is None:
        try:
            measured_gb = measured_weight_gb(model)
        except Exception:  # noqa: BLE001 - a start must not fail over a disk read
            measured_gb = None
        if measured_gb is not None:
            footprint = round(measured_gb + _WEIGHT_LOAD_MARGIN_GB, 2)

    # The KV cost of one token, from THIS checkpoint rather than from a model class.
    # None (unreadable config) keeps the conservative fallback exactly.
    try:
        kv = kv_mb_per_token(model)
    except Exception:  # noqa: BLE001 - a start must not fail over a disk read
        kv = None
    kv_mb = kv[0] if kv else _KV_MB_PER_TOKEN
    model_max = kv[1].get("max_position_embeddings") if kv else None

    args = compute_server_args(
        gpu.get("vram_mb"),
        vram_free_mb=free_mb,
        max_model_len_override=max_model_len,
        gpu_memory_utilization_override=gpu_memory_utilization,
        weight_footprint_gb=footprint,
        kv_mb_per_token=kv_mb,
        model_max_tokens=model_max,
        # DERIVED, not a second independent knob. The app already bounds how many
        # requests it will have in flight; telling the server the same number stops
        # vLLM's startup profiling sizing an activation peak for a concurrency no
        # caller will ever reach -- which is memory that has to come from somewhere on
        # a card with under a gigabyte of headroom. One decision, read in two places,
        # never two numbers to keep in sync.
        max_num_seqs=concurrency_for("vllm"),
    )
    _refuse_if_the_card_is_taken(model, gpu, release, allow_oversized=allow_oversized)
    # Refuse a start that CANNOT succeed, before spawning anything (field report
    # 2026-08-02). vLLM's port was the app's own, so `vllm serve` hit
    # OSError(98) Address already in use and died instantly; the only symptom
    # anywhere was "running: false". A doomed launch should be an honest,
    # actionable refusal, not a subprocess that disappears -- the same principle
    # platform_support() already applies to a doomed install.
    occupant = port_occupant(url=url)
    if occupant["state"] == "refused":
        # Not on this computer: nothing to start here, and nothing was contacted (R762).
        raise VllmLifecycleError(occupant["detail"])
    if occupant["state"] == "foreign":
        raise VllmLifecycleError(
            occupant["detail"]
            + " (If this is the Open Omniscience app itself, the two are meant to"
            " differ -- vLLM's port is derived from OO_PORT, so check whether"
            " OO_VLLM_PORT or OO_VLLM_URL has been set to the app's port.)"
        )

    argv = server_argv(
        model,
        host=bind_host,
        port=bind_port,
        max_model_len=args["max_model_len"],
        gpu_memory_utilization=args["gpu_memory_utilization"],
        enforce_eager=bool(args["enforce_eager"]),
        max_num_seqs=args.get("max_num_seqs"),
    )
    from src.safety.children import WIPED, may_start

    if not may_start():
        raise VllmLifecycleError(WIPED)
    run = popen or subprocess.Popen
    # CAPTURE the server's output instead of discarding it (field report 2026-07-29).
    # This used to be stdout=DEVNULL, stderr=DEVNULL, which made every startup failure
    # invisible: a gated/misspelled HF repo, a missing token, or a CUDA OOM all ended
    # as "not running" with no explanation anywhere in the app. Opened in "wb" so each
    # start describes the CURRENT attempt and the file cannot grow without bound.
    # ONE LOCK from noting the old server's exit to the new one being installed: a poll that noted the exit AFTER this start truncated the
    # log would copy the new server's log under the old one's name, and a copy this start did not wait for would read a log being truncated.
    with _exit_lock:
        old = _proc
        if old is not None and old.poll() is not None:
            start_outcome()  # an exit nobody polled is noted (and its copy started) now, before the log is opened "wb"
        _wait_for_exit_copies()
        log_fh = None
        try:
            server_log_path().parent.mkdir(parents=True, exist_ok=True)
            log_fh = server_log_path().open("wb")
        except OSError:  # noqa: BLE001 - losing the log must never block the start itself
            log_fh = None
        out = log_fh or subprocess.DEVNULL
        # HF_HOME points the server's weight cache at the app's own model folder
        # (2026-08-04 maintainer ask). vLLM downloads and reads weights through
        # huggingface_hub, which honours it, so this is the whole mechanism -- and it must
        # be the SAME answer ``hf_cache_dir()`` gives, or a probe and a download would
        # disagree about where the weights are.
        proc = run(argv, stdout=out, stderr=subprocess.STDOUT, env=_server_env())  # noqa: S603
        _proc = proc
        if not may_start():
            end_children()  # a wipe came in between: no job may hand it text any more (row 1337)
    _record_start_attempt({
        "at": time.time(),
        "event": "spawned",
        "pid": getattr(proc, "pid", None),
        "model": model,
        "server_args": args,
        "vram_release": release,
    })
    return {
        "started": True,
        "model": model,
        "argv": argv,
        "server_args": args,
        # What the card looked like at the moment of the attempt, and what the other
        # backend gave back to make it look that way.
        "vram_release": release,
        "base_url": shown_address(url),
        "log_path": str(server_log_path()) if log_fh is not None else None,
        "note": "starting (model load takes tens of seconds) -- poll is_running() before use",
    }


def _adoptable_server_pids() -> list[int]:
    """PIDs of vLLM servers running out of THIS app's own managed venv.

    Why this exists: ``stop()`` could only ever reach a subprocess the CURRENT process
    spawned, so a server started before the app was restarted -- the ordinary case on a
    machine that leaves the backend up -- was unstoppable, and the automated bench could
    not hand the GPU to Ollama. That is not a lifecycle this app fails to own; it is one
    it lost the handle to.

    Ownership is re-established from the command line, not from the port: a match
    requires the executable to be inside ``venv_dir()``, which this app created and
    installed vLLM into. A vLLM the operator runs from their own environment does not
    match and is left alone, so this cannot reach past what we installed. Linux-only by
    construction (``/proc``), which is also the only platform vLLM ships wheels for.
    """
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    venv = str(venv_dir().resolve())
    found: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue  # the process ended, or is not ours to read — either way, not it
        if not argv or not argv[0]:
            continue
        parts = [a.decode("utf-8", "replace") for a in argv if a]
        # The executable must live in our venv AND the command must be a vLLM server.
        # Both halves matter: the first is the ownership claim, the second stops us
        # terminating some other tool that happens to run from the same venv.
        if not parts[0].startswith(venv):
            continue
        if _looks_like_our_server(parts):
            found.append(int(entry.name))
    return found


def _looks_like_our_server(argv: list[str]) -> bool:
    """Is this command line one ``server_argv`` would have produced?

    BOTH shapes, because ``server_argv`` has two: the console script (``vllm serve
    <model>``) and the module fallback it uses when that entry point is absent. An
    earlier cut recognised only the first, so on exactly the install layout the
    fallback exists for, ``stop`` would have refused to adopt a server this app had
    started -- the gap it was written to close, half closed.

    Kept beside the builder and tested against its real output rather than against a
    hand-written command line, so a change to how the server is launched cannot leave
    this behind.
    """
    if not argv:
        return False
    head = argv[0]
    if head.endswith("/vllm") or head.endswith("\\vllm"):
        return "serve" in argv[1:2]
    return any(a.startswith("vllm.entrypoints") for a in argv)


def stop(*, timeout: float = 10.0, adopt: bool = True) -> dict:
    """Stop the vLLM server: the tracked subprocess, or one left by an earlier run.

    ``adopt`` re-establishes ownership of a server started out of this app's own
    managed venv by a previous app process (see :func:`_adoptable_server_pids`). It is
    on by default because the alternative -- reporting "not tracked by this process"
    while a server we installed sits on the card -- is a refusal the operator cannot
    act on from here.
    """
    global _proc
    if _proc is not None:
        proc = _proc
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        _proc = None
        # WAIT FOR THE PORT, not just for the parent to be reaped. The adopted path
        # below already did this ("a SIGTERM that has been *sent* is not memory that
        # has been *released*") and this one did not -- the same requirement, one
        # implementation. vLLM runs its engine in CHILD processes, so the parent can be
        # gone while the server is still answering and still holding the card; the
        # caller's very next move is to start another model, which then reads
        # "already running" and quietly keeps serving the old one. That is the shape of
        # the 2026-08-10 field run, where every model switch completed in about a
        # second and six of seven models measured nothing.
        quiet = _wait_until_quiet(timeout)
        out = {"stopped": True, "how": "tracked subprocess", "port_quiet": quiet}
        if not quiet:
            out["note"] = (
                f"the process was terminated but the server was still answering after "
                f"{timeout:.0f}s — something else may be holding vLLM's port"
            )
        return out

    if not adopt:
        return {"stopped": False, "reason": "not tracked by this process"}
    if not is_running():
        return {"stopped": False, "reason": "no vLLM server is running"}
    try:
        pids = _adoptable_server_pids()
    except Exception as exc:  # noqa: BLE001 - a scan that fails is a reason, not a crash
        log_failure(_LOG, "could not identify the vLLM server process to stop", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the stop answer and its toast; the log keeps the detail.
        return {"stopped": False, "reason": "could not identify the server (see the log)"}
    if not pids:
        return {
            "stopped": False,
            "reason": (
                "a vLLM server is answering, but it was not started from this app's "
                f"managed venv ({venv_dir()}), so it is not this app's to stop. Stop it "
                "yourself and start it from Settings → AI, and the app can then manage "
                "it — including switching models for the comparative bench."
            ),
        }
    stopped: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append(pid)
        except OSError as exc:
            log_failure(_LOG, f"could not signal vLLM pid {pid}", exc, level=logging.INFO)
    if not stopped:
        return {"stopped": False, "reason": "found the server but could not signal it"}
    # Wait for the port to actually go quiet: the caller's next move is usually to put
    # something else on the card, and a SIGTERM that has been *sent* is not memory that
    # has been *released*.
    if _wait_until_quiet(timeout):
        return {"stopped": True, "how": "adopted", "pids": stopped, "port_quiet": True}
    for pid in stopped:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return {
        "stopped": True,
        "how": "adopted",
        "pids": stopped,
        "port_quiet": _wait_until_quiet(5.0),
        "note": f"did not exit within {timeout:.0f}s and was killed",
    }


def _wait_until_quiet(timeout: float, *, poll: float = 0.25) -> bool:
    """Poll until nothing answers on vLLM's port, or time runs out.

    Shared by both stop paths so neither can drift into reporting a stop that has been
    REQUESTED as a stop that has HAPPENED.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if not is_running():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def _server_kind() -> str | None:
    """``VllmClient.server_kind()`` for the status panel, or None when the server does not answer the identity reads."""
    try:
        from src.llm.vllm_client import VllmClient

        return VllmClient(timeout=3.0).server_kind()
    except Exception:  # noqa: BLE001 - an advisory read for a caveat; the status view must not break on it
        return None


def status(*, history_limit: int | None = _UI_HISTORY_LIMIT) -> dict:
    """A full status snapshot for the Settings -> AI tab and the diagnostics
    member (B7) -- installed/running/GPU/platform facts, never a fabricated
    readiness. ``platform`` is disclosed here (not just at install-attempt
    time) so a non-Linux machine sees "not supported here" BEFORE ever
    reaching for the install button.

    ``history_limit`` bounds ``install_history`` for INTERACTIVE callers. The
    journal is bounded by construction, but its worst case is real: 20 attempts x
    50 lines x 400 chars measured 414 KB, and this payload is fetched by the
    Settings -> AI panel and by the red-pill click -- on precisely the machine
    whose installs keep failing, which is what fills it. The diagnostics member
    passes ``None`` for the COMPLETE journal, because being diagnosable after a
    restart is the whole point of V3. The truncation is never silent:
    ``install_history_bounds`` states what was kept and the real total.

    ``preflight`` (V2) carries the MEASURED install cost -- free disk on the
    volume the venv lives on, total system RAM, whether the unpack area is
    RAM-backed -- so the cost is visible BEFORE the button, and so a diagnostics
    bundle records why an install refused (the 2026-07-29 operator bundle could
    not show that). ``install_history`` (V3) records every ATTEMPT, not just the
    successes the marker records, so a failed install stays diagnosable after a
    restart. Both are ADDITIVE -- every existing consumer is unaffected."""
    from src.llm.backend import detect_gpu

    gpu = detect_gpu()
    hist = install_history()
    running = is_running()
    return {
        "installed": is_installed(),
        "install_info": install_info(),
        # `installed` reads the MARKER; this reads the venv. They disagree exactly
        # when an install is broken -- a marker written by a past success while the
        # venv was later damaged, moved, or built against a Python that is gone.
        # That is the state a restart lands in, and until now the only symptom was a
        # backend that reported installed and then failed to start, with nothing in
        # the exported bundle able to tell the two apart. `None` = unrecognised
        # layout, i.e. not measurable -- never collapsed into False.
        "package_present": _package_present(venv_dir(), "vllm"),
        "running": running,
        # WHAT the server at the vLLM address says it is (R688): "vllm", "ollama", "relay", "other", or None when
        # nothing answers. "other" (llama.cpp, LM Studio and the like) is used, with a caveat in Settings, because the
        # app cannot see whether it sends text elsewhere; "relay" is refused at every generation.
        "server_kind": _server_kind() if running else None,
        # WHO is on the port, not merely whether vLLM answered. "running: false"
        # alone sent a field report down the wrong path entirely (2026-08-02):
        # the port was the app's own, so "not running" was true and useless --
        # the actionable fact was that vLLM could never bind it.
        "port_occupant": port_occupant(),
        "process_tracked": process_alive(),
        # WHAT BECAME of the last start, as a tri-state. `process_tracked: false` is
        # shown by a server that is still loading AND by one that died during engine
        # init; conflating them is what made a failed start read as a transient hiccup
        # worth retrying ten times (field report 2026-08-02).
        "start_outcome": start_outcome(),
        "gpu": gpu,
        "platform": platform_support(),
        "base_url": shown_address(base_url()),
        "venv_dir": str(venv_dir()),
        # The last start's own output (field report 2026-07-29). Without this, a server
        # that died on a gated repo, a bad model id or a CUDA OOM was reported only as
        # "not running", with the reason discarded to DEVNULL and unrecoverable.
        # `installed and not running` is precisely when an operator needs it.
        "server_log": server_log_tail(scan_bound=_STATUS_LOG_SCAN_BYTES),
        # THE START JOURNAL, beside the install one. start_outcome() forgets on every
        # boot and server.log is overwritten by the next attempt, so this is the only
        # durable record of a start that keeps dying.
        "start_history": start_history(limit=history_limit),
        "recent_start_failures": recent_start_failures(),
        # Complete logs of the newest few FAILED starts, kept because the excerpt above
        # is a bounded window and a retry loop overwrites the log within 30 s. Paths
        # and sizes only -- the bytes are fetched on request, not carried in every poll.
        "failed_start_logs": failed_start_logs(),
        "verified_version": VLLM_VERIFIED_VERSION,
        "verified_as_of": VLLM_VERIFIED_AS_OF,
        "estimated_size_note": ESTIMATED_INSTALL_SIZE_NOTE,
        # `gpu` is passed in so the preflight never spawns a SECOND nvidia-smi
        # probe for a status call that already paid for one.
        "preflight": install_preflight(gpu=gpu),
        "install_history": (
            hist if history_limit is None else hist[-history_limit:] if history_limit > 0 else []
        ),
        "install_history_bounds": {
            **install_history_bounds(),
            "attempts_in_this_payload": (
                len(hist) if history_limit is None else min(len(hist), max(history_limit, 0))
            ),
        },
    }


# --------------------------------------------------------------------------- #
#  Install (consented, task-manager job) — pip install into the managed venv.
#
#  Trust model: unlike the Ollama BINARY installer (a root-elevating shell
#  script, needing its own GitHub-attestation checksum verification), this runs
#  `pip install` in an UNPRIVILEGED venv over HTTPS to PyPI -- pip's own
#  resolver + TLS to the index is the accepted trust boundary this project
#  ALREADY relies on for every other pip extra ([analysis], [segmentation], …).
#  No elevation, no root, no shell script -- a materially lower-risk operation,
#  so no separate attested-checksum step is added here.
# --------------------------------------------------------------------------- #
def _check_online() -> None:
    """Refuse the networked steps under airplane mode, and in protected mode (R763).

    Exempt only by an operator-consented EGRESS WINDOW, which permits the AI
    install WITHOUT starting the collector -- the kill switch stays engaged, so
    every other fetch path keeps refusing (``src.ingest.egress_window``).
    """
    from src.ingest.egress_window import PURPOSE_AI_INSTALL, egress_permitted

    if not egress_permitted(PURPOSE_AI_INSTALL):
        from src.llm.install_transport import past_deadline_or

        raise VllmLifecycleError(past_deadline_or(
            "Network is OFF (airplane mode): refusing to install vLLM. "
            "Turn airplane mode off, or allow the AI install to go online on its own."
        ))
    # R763: pip/uv and the Hugging Face snapshot run as separate processes, outside the protected-mode proxy
    from src.llm.install_transport import refuse_if_protected

    refuse_if_protected(VllmLifecycleError)


def platform_support() -> dict:
    """Describe the host OS and whether vLLM can be installed here at all.

    PyPI verified fact (2026-07-25, ``VLLM_VERIFIED_AS_OF``): every recent
    ``vllm`` release ships ONLY ``manylinux`` wheels for x86_64/aarch64 -- no
    macOS wheel, no native Windows wheel, at any version. The sdist fallback
    pip would otherwise attempt needs a full CUDA build toolchain and is not a
    realistic path either. Mirrors ``src.llm.installer.platform_support()``'s
    shape (``{os, arch, supported, reason}``) for the same class of question
    about the Ollama binary installer, but there is no graphical-installer
    alternative to point at here -- the honest answer on a non-Linux host is
    simply "use Ollama instead" (RULED A12: Ollama is never dropped).

    Checked BEFORE any subprocess/venv work in ``run_install_job`` (and by the
    ``/api/llm/vllm/install`` endpoint's own synchronous pre-check, mirroring
    how the airplane-mode and no-GPU checks are both duplicated there) --
    without this, a Windows machine with an NVIDIA GPU (``detect_gpu()`` only
    probes ``nvidia-smi``, which exists on Windows too) would sail past the
    GPU gate straight into a doomed ``pip install`` against wheels that don't
    exist for its platform, surfacing as a confusing raw pip/subprocess error
    instead of an honest, actionable refusal -- the exact "install fails"
    symptom this function exists to turn into a clear message.
    """
    system = platform.system().lower()
    arch = platform.machine().lower()
    if system == "linux":
        return {"os": "linux", "arch": arch, "supported": True}
    return {
        "os": system or "unknown",
        "arch": arch,
        "supported": False,
        "reason": (
            f"vLLM only ships Linux wheels (manylinux x86_64/aarch64) -- there is no "
            f"macOS or Windows build to install on this platform ({system or 'unknown'}). "
            "Ollama is the supported backend here."
        ),
    }


# --------------------------------------------------------------------------- #
#  Install resource preflight (V2, 2026-07-29) -- REAL measurements or an
#  honest absence. Never a guess, and never a fabricated 0.
# --------------------------------------------------------------------------- #
def _gb(n: int | None, *, down: bool = False) -> float | None:
    """Bytes -> GB for display. ``None`` stays ``None`` -- never rendered as 0.

    ``down=True`` truncates instead of rounding, and is used for AVAILABLE space: with
    round-to-nearest, one byte short of the floor renders as "Only 15.0 GB free --
    needs at least 15.0 GB", a refusal that reads as a bug. Truncating also never
    over-reports how much room the operator actually has."""
    if n is None:
        return None
    gb = n / (1024**3)
    return math.floor(gb * 100) / 100 if down else round(gb, 2)


def _nearest_existing(path: Path) -> Path | None:
    """The nearest existing ancestor of ``path`` (the venv dir does not exist
    before the first install, and ``shutil.disk_usage`` raises on a missing
    path). ``None`` if nothing on the chain exists."""
    try:
        p = path.resolve()
    except OSError:
        p = path
    for candidate in [p, *p.parents]:
        try:
            if candidate.exists():
                return candidate
        except OSError:
            continue
    return None


def _free_disk_bytes(path: Path) -> int | None:
    """Free bytes on the volume backing ``path`` (via its nearest existing
    ancestor). ``None`` when unreadable -- an honest ABSENCE, never a 0: a
    fabricated 0 would manufacture a refusal out of an unreadable statvfs."""
    target = _nearest_existing(path)
    if target is None:
        return None
    try:
        return int(shutil.disk_usage(str(target)).free)
    except OSError:
        return None


def _total_ram_bytes() -> int | None:
    """Total physical RAM from ``/proc/meminfo``'s ``MemTotal`` (Linux; this
    whole install path is Linux-only per ``platform_support()``). Read from the
    kernel, never estimated. ``None`` when unreadable -- see ``_free_disk_bytes``
    for why that is never a 0.

    ``/proc/meminfo`` rather than ``psutil`` on purpose: psutil is an optional
    extra ([analysis]) that a core install does not have, and a resource
    preflight that silently degrades to "unknown" on a core install is worth
    less than two lines of stdlib parsing."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    # "MemTotal:       16461176 kB"
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _filesystem_type_of(path: Path) -> str | None:
    """The filesystem backing ``path`` (``tmpfs``/``ramfs`` == RAM-backed), or
    None when unknowable (off Linux) -- an honest unknown, never a guess.

    REUSES the already-correct /proc/mounts parser in ``src.monitoring.forensics``
    rather than re-implementing it: duplicating that parser would be a silent
    drift risk, and forensics exposes no public single-path accessor. The private
    import is isolated to this ONE named seam (which also makes it injectable in
    tests) and guarded, so an import failure degrades rather than crashing. The
    detector resolves non-strictly, so it answers correctly for a directory that
    does not exist yet."""
    try:
        from src.monitoring.forensics import _filesystem_type

        return _filesystem_type(path)
    except Exception:  # noqa: BLE001 - an unknown filesystem is honest; a crash is not
        return None


def _filesystem_facts(path: Path) -> dict:
    """``{path, filesystem, ram_backed}`` for the volume backing ``path``.
    ``ram_backed`` is TRI-STATE -- ``None`` when the filesystem is unknowable
    (the forensics ``at_risk`` precedent), never a reassuring fabricated
    ``False``."""
    fstype = _filesystem_type_of(path)
    return {
        "path": str(path),
        "filesystem": fstype,
        "ram_backed": (fstype in _VOLATILE_FILESYSTEMS) if fstype else None,
    }


def _package_present(venv: Path, name: str) -> bool | None:
    """Is ``name`` importable from ``venv``'s site-packages?

    ``True`` / ``False`` / ``None`` -- and ``None`` (no readable site-packages, i.e.
    an unrecognised layout) is load-bearing: the caller must refuse ONLY on a
    measured absence. A file-existence check, never a subprocess: this runs on the
    install's success path, where spawning the freshly built interpreter is a slower
    and more fragile way to learn the same fact."""
    roots = sorted(venv.glob("lib/python*/site-packages")) + sorted(venv.glob("Lib/site-packages"))
    readable = [r for r in roots if r.is_dir()]
    if not readable:
        return None
    for root in readable:
        if (root / name).is_dir() or any(root.glob(f"{name}-*.dist-info")):
            return True
    return False


def _stop_probe(ctx) -> Callable[[], bool]:
    """``ctx.stopping`` as a callable, for ``_default_runner``'s cancel poll.

    The runner cannot import the job chassis, and a BackgroundJob ctx is not the only
    thing that can drive an install, so the cancel signal crosses that boundary as a
    plain predicate. A ctx without ``stopping`` never cancels rather than raising.

    R765/R769: it also stops when the transport changes under the install (protected mode switched on, or the settings no longer
    readable), through the one shared watch: the job is cancelled, so its worker returns at its next check, and the reason is
    recorded for its status. Row 1026 (R1023): and when the app goes offline (airplane mode or the Stop button with no AI-install
    window open, or that window closed): the same stop, recorded as ``"offline"``."""
    from src.llm.install_transport import install_watch

    watch = install_watch()

    def probe() -> bool:
        if getattr(ctx, "stopping", False):
            return True
        reason = watch.stop_reason()
        if reason is None:
            return False
        job = getattr(ctx, "_job", None)
        if job is not None:
            from src.llm.install_transport import record_stop

            record_stop(job.kind, reason)
            job.cancel()
        return True

    return probe


def install_preflight(*, version: str = VLLM_VERIFIED_VERSION, gpu: dict | None = None) -> dict:
    """Measure what a vLLM install would actually cost THIS machine, before any
    download. Callable on its own (``GET /api/llm/vllm/install/preflight``, and
    embedded in ``status()``) so the cost is visible before the click, and so it
    is testable without running an install.

    Every number here is READ FROM THE SYSTEM. Where a probe cannot read a value
    it reports ``None`` + ``"measured": False`` and its check is SKIPPED -- never
    estimated, and never defaulted to 0 (a fabricated 0 would turn an unreadable
    file into a refusal, which is the same class of error as a fabricated pass).

    Three deliberately distinct outcome lists:

      * ``blocking``  -- the install CANNOT succeed. Refused unconditionally;
                         ``acknowledge_low_resources`` does NOT override these.
      * ``warnings``  -- it may still work. Refused UNLESS the operator
                         acknowledges (``requires_acknowledgement``).
      * ``notes``     -- facts worth stating that gate nothing (e.g. a probe that
                         could not read its value). Surfaced, never silent.

    ``gpu`` may be passed by a caller that has ALREADY probed (``status()``,
    ``run_install_job``) so a single request never spawns two ``nvidia-smi``
    subprocesses; omitted, it is probed here.

    This is a preflight for the INSTALL. Whether vLLM then serves usefully at a
    given RAM/VRAM is a separate, unmeasured question (design doc §1.5/V5) and
    nothing here claims to answer it."""
    if gpu is None:
        try:
            from src.llm.backend import detect_gpu

            gpu = detect_gpu()
        except Exception:  # noqa: BLE001 - a GPU probe hiccup must not break the preflight
            gpu = None

    tmp = pip_tmpdir()
    free = _free_disk_bytes(tmp)
    ram = _total_ram_bytes()
    fs = _filesystem_facts(tmp)

    free_gb, ram_gb = _gb(free, down=True), _gb(ram, down=True)
    disk_floor_gb, ram_floor_gb = _gb(INSTALL_DISK_FLOOR_BYTES), _gb(LOW_RAM_WARN_BYTES)
    disk_ok: bool | None = None if free is None else free >= INSTALL_DISK_FLOOR_BYTES
    ram_ok: bool | None = None if ram is None else ram >= LOW_RAM_WARN_BYTES

    blocking: list[dict] = []
    warnings: list[dict] = []
    notes: list[dict] = []

    if disk_ok is False:
        blocking.append(
            {
                "check": "disk",
                "detail": (
                    f"Only {free_gb} GB free on {tmp} -- installing vLLM needs at least "
                    f"{disk_floor_gb} GB there. The download is {ESTIMATED_INSTALL_SIZE_NOTE} "
                    "and pip holds each wheel AND its unpacked contents at the same time. "
                    f"Check what is actually full (look at the 'Avail' column):  df -h {tmp}"
                ),
            }
        )
    elif free is None:
        notes.append(
            {
                "check": "disk",
                "detail": (
                    f"Could not read the free space for {tmp}, so the disk check was skipped "
                    "-- no figure is estimated here. The install may still fail on space."
                ),
            }
        )

    ram_caveat = (
        "That floor is a DISCLOSED heuristic, not a sourced requirement: vLLM needs host "
        "RAM for its Python process, the CUDA context and model loading, on top of GPU "
        "VRAM, and no minimum has been measured for this fleet. It warns; it never decides."
    )
    if ram_ok is False:
        warnings.append(
            {
                "check": "ram",
                "detail": (
                    f"This machine has {ram_gb} GB of total RAM, below the {ram_floor_gb} GB "
                    f"this check flags. {ram_caveat} The install itself may well complete; "
                    "whether the server then runs usefully at this RAM has not been measured."
                ),
            }
        )
    elif ram is None:
        notes.append(
            {
                "check": "ram",
                "detail": (
                    "Could not read /proc/meminfo, so no RAM figure is reported and the RAM "
                    "check was skipped -- nothing is estimated here."
                ),
            }
        )

    if fs["ram_backed"] is True:
        warnings.append(
            {
                "check": "unpack_area",
                "detail": (
                    f"{tmp} is on a {fs['filesystem']} (RAM-backed) filesystem, so the space "
                    "reported free there is RAM, not disk -- and pointing pip's TMPDIR at it "
                    "(which this install does) cannot help. Set OO_DATA_DIR (or "
                    "OO_VLLM_VENV_DIR) to a path on real disk before installing."
                ),
            }
        )
    elif fs["filesystem"] is None:
        notes.append(
            {
                "check": "unpack_area",
                "detail": (
                    f"Could not determine the filesystem backing {tmp} (unknown, not assumed)."
                ),
            }
        )

    # "We measured this machine and it is fine" and "this machine told us nothing"
    # produce IDENTICAL gate output: blocking=[] and requires_acknowledgement=False.
    # That is the absent-reads-as-passed shape. The gate itself is deliberately NOT
    # changed -- refusing on an unreadable /proc file would manufacture exactly the
    # kind of fabricated verdict this preflight exists to avoid, and an unmeasurable
    # preflight must never block (pinned by its own test). What was missing is the
    # DISTINCTION, so it is now stated: a consumer can tell a clean pass from an
    # empty one without re-deriving it from the notes list.
    checks_measured = sum(1 for v in (free, ram, fs["filesystem"]) if v is not None)
    return {
        "schema": "oo-vllm-install-preflight-1",
        "version": version,
        "checked_at": time.time(),
        "venv_dir": str(venv_dir()),
        "gpu": gpu,
        "disk": {
            "path": str(tmp),
            "measured": free is not None,
            "free_bytes": free,
            "free_gb": free_gb,
            "floor_bytes": INSTALL_DISK_FLOOR_BYTES,
            "floor_gb": disk_floor_gb,
            "sufficient": disk_ok,
            "method": (
                "shutil.disk_usage() on the volume that will hold both the vLLM venv and "
                "pip's unpack area"
            ),
        },
        "ram": {
            "measured": ram is not None,
            "total_bytes": ram,
            "total_gb": ram_gb,
            "floor_bytes": LOW_RAM_WARN_BYTES,
            "floor_gb": ram_floor_gb,
            "sufficient": ram_ok,
            "method": "MemTotal from /proc/meminfo (Linux; this install path is Linux-only)",
            "caveat": ram_caveat,
        },
        "unpack_area": {
            **fs,
            "note": (
                "pip unpacks wheels here during the install; this install points TMPDIR at "
                "it so unpacking never lands on a small RAM-backed /tmp."
            ),
        },
        "blocking": blocking,
        "warnings": warnings,
        "notes": notes,
        "requires_acknowledgement": bool(warnings),
        # How much of this preflight is a MEASUREMENT rather than a silence. An empty
        # `blocking` from `checks_measured: 0` says nothing about the machine, and a
        # reader (UI, diagnostics bundle, future gate) must be able to see that
        # without inferring it from the absence of entries.
        "checks_measured": checks_measured,
        "checks_total": 3,
        "fully_unmeasured": checks_measured == 0,
        "estimated_size_note": ESTIMATED_INSTALL_SIZE_NOTE,
    }


#: Seconds uv may spend on one HTTP read before giving up, when the operator has not
#: said otherwise. uv's default is 30, which the field proved too short twice over.
#: Deliberately generous rather than merely doubled: the failing downloads are single
#: wheels of 43-506 MiB, the transport may be Tor, and the cost of being too patient is
#: a slow install, while the cost of being too impatient is an abort that throws away
#: everything already downloaded. There is no in-between failure to trade against.
_UV_HTTP_TIMEOUT_S = 900


def _install_env(tmpdir: Path) -> dict[str, str]:
    """The environment for the install subprocesses: the ambient environment
    (PATH, proxy vars, locale -- all preserved) with ``TMPDIR`` redirected onto
    real disk. Mirrors ``install.sh:pip_install``'s ``TMPDIR="$pip_tmp" pip
    install ...``; TMPDIR only, matching that precedent (TMP/TEMP are Windows
    conventions and this path is Linux-only).

    An operator-set ``TMPDIR`` IS overridden, deliberately: same-volume-as-the-install-
    target is the property that makes the preflight's measured free-disk figure the one
    pip actually consumes, and the whole defect being fixed here is an inherited TMPDIR
    on a RAM-backed filesystem. The path used is not hidden -- ``install_preflight``
    reports it as ``disk.path`` and the ENOSPC message names it.

    ``HF_HOME`` rides along (2026-08-04) so a weights download lands in the SAME place
    the server will read from and ``hf_cache_dir()`` will probe. Three call sites have
    to agree about that directory -- probe, download, serve -- and the way they stay
    agreed is that all three resolve it through ``model_store``.

    ``UV_HTTP_TIMEOUT`` rides along too (2026-08-06), and it is the fix for a real
    field failure: two installs aborted after 22 and 76 minutes, and the journal
    captured uv naming its own cause -- *"Failed to download distribution due to
    network timeout. Try increasing UV_HTTP_TIMEOUT (current value: 30s)"* -- once
    while fetching a 187 MiB wheel and once a 43 MiB one. This module had already
    learned that lesson for pip (``_PIP_NET_FLAGS`` raises its timeout to 60 s for
    exactly this reason) and then switched the big install to uv, which reads none of
    pip's flags; the resilience did not come with it. Thirty seconds is a reasonable
    default for ordinary wheels and hopeless for a 506 MiB torch over a slow or
    Tor-routed link, which is the link this app is built for.

    An operator-set value is left ALONE, here as everywhere: someone who tuned this
    deliberately is not second-guessed."""
    from src.llm.model_store import launch_env

    env = launch_env()
    env["TMPDIR"] = str(tmpdir)
    if not env.get("UV_HTTP_TIMEOUT"):
        env["UV_HTTP_TIMEOUT"] = str(_UV_HTTP_TIMEOUT_S)
    return env


#  ------------------------------------------------------------------------- #
#  Pre-download the model WEIGHTS (field ask 2026-07-30: "there really should be
#  a simple button to download locally Ministral-3b-instruct")
#  ------------------------------------------------------------------------- #
def hf_cache_dir() -> Path:
    """Where Hugging Face keeps downloaded weights, by ITS OWN documented rules.

    Resolved the same way ``huggingface_hub`` resolves it -- ``HF_HUB_CACHE``, else
    ``HF_HOME/hub`` -- so a probe here and a download run inside the managed venv agree
    about the same directory. Read from the environment rather than by importing the
    library, because the app's own interpreter does not have ``huggingface_hub`` (it
    lives in the vLLM venv) and the answer must be available before anything is
    installed.

    THE FALLBACK IS THE APP'S OWN FOLDER (2026-08-04), not ``~/.cache``: the server is
    spawned with ``HF_HOME`` pointed there, so a probe that still answered ``~/.cache``
    would report "not downloaded" for weights that ARE present, and the activation
    guard built on this would then refuse a start that would have worked. An
    explicitly-set environment variable still wins, in HF's own precedence.
    """
    # ONE resolver (R786): this copy had drifted from model_store's (no "~" expansion, no strip).
    from src.llm.model_store import hf_hub_cache

    return hf_hub_cache()


#: What vLLM itself requires a model directory to contain, quoted from the error it
#: raises when the directory does not have it. Not our guess at completeness — the
#: loader's own stated precondition.
_LOADER_CONFIG_FILES = ("config.json", "params.json")

#: Extensions of the files that become VRAM. Everything else in a repo -- tokenizer,
#: configs, the README -- is megabytes at most and is deliberately not counted.
_WEIGHT_SUFFIXES = (".safetensors", ".bin", ".pt", ".pth", ".gguf")


def measured_weight_gb(model: str) -> float | None:
    """GB of weight files on disk for ``model``, or None when it cannot be measured.

    ``model_cache_state()["bytes"]`` cannot be used for this: it sums ``rglob("*")``
    over the whole repo, and a snapshot entry is a SYMLINK into ``blobs/`` that
    ``is_file()``/``stat()`` both follow -- so every weight is counted twice, once as
    the blob and once as the link. A doubled figure that happens to produce a safe
    answer is not a measurement.

    Counted here: files under the LOADABLE snapshot revision whose suffix is a weight
    format, deduplicated by RESOLVED path so a blob reached through a link is one file,
    and grouped by checkpoint FORMAT so the two copies of one model are not added
    together.

    THE SUM WAS DOUBLE-COUNTING THE MODEL THIS APP SHIPS (fixed 2026-09-05). The old
    note called the over-count "safe" -- a repo shipping both a consolidated checkpoint
    and its sharded equivalent "(Mistral's do)" has both on disk while the loader reads
    ONE -- and that was true right up to the point where the repo doing it became the
    only repo we ship. On the field card the doubled figure (~3.3 GB of fp8 weights
    counted twice, plus the load margin) spent essentially the whole post-weights budget
    and floored ``max_model_len`` at 2048 whatever the KV cost per token was, which is
    what the machine was running: a window too small to accept a 4057-token prompt.
    "Conservative" stops being conservative once it decides every machine.

    STILL THE SAFE DIRECTION, just not doubly so. Each format group is SUMMED (a sharded
    checkpoint really is all of its shards) and the groups are compared with MAX, never
    added: the loader reads one group, so the largest is an upper bound on what it will
    read, and the file-bytes-plus-margin reasoning above is untouched. Only the loadable
    revision is walked, so a second cached revision of the same repo no longer inflates
    the figure either.
    """
    rev = _loadable_revision(model)
    if rev is None:
        return None
    groups: dict[str, dict[Path, int]] = {}
    try:
        for f in rev.rglob("*"):
            if f.suffix.lower() not in _WEIGHT_SUFFIXES:
                continue
            try:
                real = f.resolve()
                size = real.stat().st_size
            except OSError:
                continue
            groups.setdefault(_weight_format_group(f.name), {})[real] = size
    except OSError:
        return None
    if not groups:
        return None
    total = max(sum(files.values()) for files in groups.values())
    return round(total / (1024**3), 2) if total else None


def _weight_format_group(name: str) -> str:
    """Which checkpoint FORMAT a weight file belongs to.

    The loader reads exactly one of these, so they are compared rather than summed.
    Deliberately coarse: an unrecognised name lands in ``"other"`` and is summed with
    its peers, which is the old behaviour for every repo that ships a single format.
    """
    low = name.lower()
    if low.startswith("consolidated"):
        return "consolidated"
    if low.endswith(".gguf"):
        return "gguf"
    if low.endswith(".bin") or low.startswith("pytorch_model"):
        return "torch-bin"
    return "other"


def _loadable_revision(model: str) -> Path | None:
    """The snapshot revision directory the loader would read, or None."""
    state = model_cache_state(model)
    if not state.get("cached") or not state.get("path"):
        return None
    snaps = Path(state["path"]) / "snapshots"
    try:
        for rev in snaps.iterdir() if snaps.is_dir() else []:
            if rev.is_dir() and any((rev / name).is_file() for name in _LOADER_CONFIG_FILES):
                return rev
    except OSError:
        return None
    return None


def kv_mb_per_token(model: str) -> tuple[float, dict] | None:
    """MB of KV cache ONE context token costs for ``model``, from its OWN config.

    Returns ``(mb_per_token, basis)`` or None when the checkpoint's shape cannot be
    read -- never a guess dressed as a measurement.

    THE ARITHMETIC IS EXACT, not an estimate. A transformer stores one key and one
    value vector per layer per KV head::

        bytes/token = 2 (K and V) x layers x kv_heads x head_dim x bytes/element

    Every term is published in ``config.json``. That is the whole reason to read it
    rather than assume a class: :data:`_KV_MB_PER_TOKEN` encodes a 7B-class multi-head
    model, and the ONE model this app ships is a 3B with grouped-query attention, where
    ``num_key_value_heads`` is several times smaller than ``num_attention_heads``. The
    difference is not a rounding matter -- it is the difference between a 2048-token
    window and a useful one, on the same card.

    WHY THIS IS SAFE TO APPLY DOWNWARD, unlike a smaller guess. The number is derived
    from the checkpoint that is about to be loaded, so it describes the very cache vLLM
    will allocate; there is no model class to be wrong about. What it deliberately does
    NOT model is vLLM's own per-block overhead and any non-KV allocation, which is why
    the caller keeps its separate reserve fraction and the absolute graph-pool reserve
    on top -- this replaces a wrong number with a right one, not a budget with none.

    ``head_dim`` is read explicitly when present (newer configs publish it, and it is
    NOT always ``hidden_size // num_attention_heads``) and derived otherwise.

    BOTH CHECKPOINT FORMATS SINCE 2026-09-05, and that is the field fix. This read
    ``config.json`` only, while :data:`_LOADER_CONFIG_FILES` -- the loader's own stated
    precondition, which :func:`_loadable_revision` already honours -- is
    ``("config.json", "params.json")``. Mistral publishes its repos in the second
    format, under a different vocabulary (``n_layers``/``n_heads``/``n_kv_heads``/
    ``dim``), so on such a checkpoint the revision resolved, the open failed, and the
    whole derivation fell back to the 7B-class constant. The field machine reported
    exactly that -- *"this model's own shape could not be read"* -- on the ONE model
    this app ships, and paid ~5x its real cost per token for it: a 2048-token window on
    an 8 GiB card, which failed every synthesis call outright.

    WHY THE REASON IS RETURNED AND NOT JUST THE NUMBER. A silent None is what made this
    cost a round trip: the report could say the shape was unreadable but not WHICH file
    was missing or WHICH field was absent, so the next export could not settle it
    either. :func:`kv_basis` publishes the reason, so a machine that still cannot read
    its checkpoint says so specifically.
    """
    return _kv_from_checkpoint(model)


#: The transformer-shape fields, under BOTH published vocabularies: Hugging Face's
#: ``config.json`` names and Mistral's ``params.json`` names. Same arithmetic either
#: way -- only the spelling of the terms differs.
_SHAPE_KEYS: dict[str, tuple[str, ...]] = {
    "layers": ("num_hidden_layers", "n_layers"),
    "heads": ("num_attention_heads", "n_heads"),
    "kv_heads": ("num_key_value_heads", "n_kv_heads"),
    "head_dim": ("head_dim",),
    "hidden": ("hidden_size", "dim"),
}


def _kv_from_checkpoint(model: str) -> tuple[float, dict] | None:
    """:func:`kv_mb_per_token`'s body; separated so :func:`kv_basis` can report the
    REASON a read failed without a second, drifting implementation of the read."""
    rev = _loadable_revision(model)
    if rev is None:
        return None
    cfg: dict | None = None
    read_from: str | None = None
    tried: list[str] = []
    for name in _LOADER_CONFIG_FILES:
        try:
            raw = (rev / name).read_text(encoding="utf-8")
        except OSError:
            tried.append(f"{name}: not present")
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            tried.append(f"{name}: not valid JSON")
            continue
        if not isinstance(parsed, dict):
            tried.append(f"{name}: not a JSON object")
            continue
        cfg, read_from = parsed, name
        break
    if cfg is None or read_from is None:
        return None
    # Some repos nest the transformer config (multimodal wrappers put it under
    # "text_config"); prefer the nested one when the top level lacks the fields. The
    # shipped checkpoint is exactly this shape -- the shape under `text_config`, the
    # dtype outside it, and a `vision_config` carrying its OWN num_hidden_layers, so
    # merging the wrong block would size the KV cache from the vision tower.
    for key in ("text_config", "language_config", "transformer"):
        inner = cfg.get(key)
        if isinstance(inner, dict) and any(
            k in inner for k in (*_SHAPE_KEYS["layers"], *_SHAPE_KEYS["heads"])
        ):
            cfg = {**cfg, **inner}
            break

    def _pos_int(value: object) -> int | None:
        return int(value) if isinstance(value, int) and value > 0 else None

    def _first(field: str) -> int | None:
        for name in _SHAPE_KEYS[field]:
            got = _pos_int(cfg.get(name))
            if got is not None:
                return got
        return None

    layers = _first("layers")
    heads = _first("heads")
    kv_heads = _first("kv_heads") or heads
    head_dim = _first("head_dim")
    if head_dim is None:
        hidden = _first("hidden")
        head_dim = (hidden // heads) if (hidden and heads) else None
    if not (layers and kv_heads and head_dim):
        return None

    # BOTH SPELLINGS. Transformers renamed this field, and the model this app ships
    # uses the NEW one: `Ministral-3-3B-Instruct-2512`'s config.json has no
    # `torch_dtype` at all -- it carries `"dtype": "bfloat16"` at the top level
    # (verified against the published file, 2026-08-13). Reading only the old name
    # returned None here and fell through to the 2-byte fallback, which is the right
    # answer for THAT model by luck; a checkpoint declaring `"dtype": "float32"` would
    # have been under-reserved by half, the direction that fails at startup.
    #
    # Read from the TOP level too, not just the merged shape block: the shape lives
    # under `text_config` on a multimodal checkpoint while the dtype stays outside it.
    dtype = str(cfg.get("torch_dtype") or cfg.get("dtype") or "").strip().lower()
    elem = _KV_DTYPE_BYTES.get(dtype, _KV_DTYPE_FALLBACK_BYTES)
    mb = (2 * layers * kv_heads * head_dim * elem) / (1024.0**2)
    if mb <= 0:
        return None
    # NOT ROUNDED, and the two earlier attempts to pick a number of places are why.
    # This is an integer number of BYTES over 2^20, i.e. an exact dyadic fraction that
    # a float represents exactly -- so any fixed decimal precision is a guess about how
    # many places some future checkpoint's shape will need, and both guesses so far
    # were wrong (5 places truncated 0.015625; 6 truncated the shipped model's own
    # 0.1015625). Rounding here bought nothing: the value is divided, not displayed,
    # and where it IS displayed Python prints the shortest exact repr anyway.
    return mb, {
        "layers": layers,
        "kv_heads": kv_heads,
        "attention_heads": heads,
        "head_dim": head_dim,
        "kv_dtype": dtype or None,
        "bytes_per_element": elem,
        "grouped_query": bool(heads and kv_heads and kv_heads < heads),
        # The checkpoint's OWN ceiling. vLLM refuses to start when --max-model-len
        # exceeds it, so a budget that ignores it can compute a window that turns a
        # working start into a failed one -- and on a long-context model it is the
        # number that says how much room there is to ask for.
        "max_position_embeddings": _pos_int(cfg.get("max_position_embeddings"))
        or _pos_int(cfg.get("max_seq_len")),
        # WHICH file it came from, not a generic phrase: the whole 2026-09-05 field
        # round trip was spent not knowing which of the two the checkpoint carried.
        "source": f"the model's own {read_from}",
        "config_file": read_from,
    }


def kv_basis(model: str) -> dict:
    """The KV-per-token derivation for ``model``, or a stated REASON it is unavailable.

    Read-only, no network, never raises. Exists so a diagnostics export answers "why
    is this machine on the fallback constant" ON THE MACHINE, instead of costing
    another round trip: the 2026-09-04 field report could say the shape was unreadable
    and not which file was missing, so the fix had to be inferred from a vLLM startup
    banner rather than read.
    """
    try:
        rev = _loadable_revision(model)
    except Exception as exc:  # noqa: BLE001 - a diagnostic must degrade, never raise
        log_failure(_LOG, "could not look for a loadable snapshot revision for the KV basis", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the diagnostics answer; the log keeps the detail.
        return {"measured": False, "reason": "could not look for a loadable snapshot revision (see the log)"}
    if rev is None:
        return {
            "measured": False,
            "reason": (
                "no loadable snapshot revision for this model on disk (nothing "
                f"containing {' or '.join(_LOADER_CONFIG_FILES)})"
            ),
            "fallback_mb_per_token": _KV_MB_PER_TOKEN,
        }
    present = [n for n in _LOADER_CONFIG_FILES if (rev / n).is_file()]
    try:
        got = _kv_from_checkpoint(model)
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "could not read the KV shape from the checkpoint", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the diagnostics answer; the log keeps the detail.
        return {"measured": False, "reason": "could not read the KV shape from the checkpoint (see the log)"}
    if got is None:
        return {
            "measured": False,
            "reason": (
                "the checkpoint's transformer shape could not be read from "
                + (", ".join(present) if present else "any config file")
                + " (layers / KV heads / head dim)"
            ),
            "config_files_present": present,
            "fallback_mb_per_token": _KV_MB_PER_TOKEN,
        }
    mb, basis = got
    return {"measured": True, "mb_per_token": mb, "config_files_present": present, **basis}


def _cached_revision_facts(model: str, revisions: list[Path]) -> dict:
    """Which revision(s) of ``model`` are on the disk, and how that reads against the pin.

    THREE STATES, and the third is the one a boolean would fabricate: "pinned and the
    cached revision matches", "pinned and it does not", "not pinned, so nothing here was
    checked". Reported, never enforced -- see the caller's comment for why the refusal
    lives at the download instead.

    More than one revision can legitimately sit in a cache (a re-download at a new
    revision keeps the old tree), so the list is reported rather than collapsed to one:
    saying "the pinned revision is present" while another is also on disk would answer a
    question nobody asked.
    """
    from src.llm import weights_pin as _wp

    names = sorted({r.name.strip().lower() for r in revisions if r.name})
    pin = _wp.hf_revision_pin(model)
    out: dict = {"cached_revisions": names, "pin_basis": pin.basis, "revision_pinned": pin.pinned}
    if pin.pinned:
        out["revision_matches_pin"] = pin.value in names
    return out


def _pinned_elsewhere(model: str, root: Path, head: str, index_gaps: dict[str, list[dict]]) -> str:
    """Row 618: the pin's basis when a revision pin is set, ``refs/main`` names another revision or is missing, and
    something missing lies outside the pinned revision (an entry of the restore's record, ``refs/main`` itself
    included, an unreadable record, a shard another revision's index names, or, row 728, the snapshot ``refs/main``
    names not being there or ``refs/main`` not being readable); ``""`` otherwise. Then a download, which fetches only the pinned revision and leaves
    ``refs/main`` where it is, cannot complete the model, so "download it again" would be advice that never works."""
    from src.backup import hf_layout as _hf
    from src.llm import weights_pin as _wp

    try:
        pin = _wp.hf_revision_pin(model)
    except Exception:  # noqa: BLE001 - the plain advice stays; this only refines it
        return ""
    if not pin.pinned or head == pin.value:  # no refs/main (a restore stopped part-way) is judged the same way
        return ""
    if any(rev != pin.value for rev in index_gaps):
        return pin.basis
    rec = _hf._read_record(root)
    if rec is None:
        return pin.basis
    inside = f"snapshots/{pin.value}/"
    # An entry of another revision counts when its file is not here, or is here but was not verified there: a
    # download of the pinned revision completes neither (the same rule as ``hf_record_gaps``).
    if any(
        not e["rel"].startswith(inside) and (e["why"] in _hf._KEPT_WHEN_ON_DISK or not _hf._on_disk(root, e["rel"]))
        for e in rec
    ):
        return pin.basis
    return ""


def model_cache_state(model: str) -> dict:
    """Is ``model`` already downloaded? ``{cached, path, bytes}``.

    Turns the plan's previously-honest-but-useless ``installed: None`` ("we do not
    probe") into a real answer, so the button can say "already downloaded" instead of
    inviting an operator to re-fetch several GB they already hold.

    A repo is cached when its ``snapshots/`` directory holds a revision carrying the
    config file the loader requires. That is deliberately stricter than "the directory
    exists" and than "the directory has files in it": ``huggingface_hub`` creates the
    tree as soon as a download STARTS, so an interrupted fetch leaves a populated
    directory that both weaker checks call cached -- reporting a half-downloaded model
    as ready is the fabrication to avoid here. The predicate is vLLM's OWN, quoted from
    the error it raises when it is not met: "For Hugging Face models: ensure the presence
    of a 'config.json'. For Mistral models: ensure the presence of a 'params.json'." A
    field run hit exactly this -- a model reported downloaded, then a server that exited
    during startup on a missing ``config.json`` (2026-08-10).

    A tree that exists but cannot load is reported as ``cached: False`` WITH
    ``incomplete`` naming it, because "several GB on the disk that will not load" and
    "never downloaded" call for opposite actions and must not share one answer.
    ``bytes`` is the real on-disk size, or None when it cannot be read (never a 0).

    BOTH LOCATIONS ARE PROBED, and ``location`` says which answered. Moving the cache
    into the app folder (2026-08-04) changed where new weights land; reading only there
    made every EARLIER download invisible, so a model sitting on the disk reported
    "not downloaded" and the activation guard refused a start that would have worked.
    ``location`` is ``"app"`` for the configured path and ``"legacy"`` for Hugging
    Face's own default -- a real difference, because the server is spawned pointed at
    the configured one, so a legacy-only copy is present but not yet usable.

    ``expected`` is where the server WILL look, on every answer including the legacy
    and not-cached ones. Asked for by name (2026-08-04: "tell me where should the model
    be moved precisely"): the caller previously had to re-derive it, and a message that
    names the source but not the destination is the same go-and-find-it-yourself shape
    as the advice this chain has already had to fix twice.
    """
    repo = "models--" + model.replace("/", "--")
    from src.llm.model_store import legacy_hf_home

    expected = hf_cache_dir() / repo
    candidates: list[tuple[str, Path]] = [("app", expected)]
    if (legacy := legacy_hf_home()) is not None:
        candidates.append(("legacy", legacy / "hub" / repo))

    from src.backup.hf_layout import HF_MISSING, HF_REFUSED_UNREAD, hf_record_gaps, hf_revision_gaps

    unreadable = False
    partial: tuple[str, Path] | None = None
    lacking: tuple[str, Path, list[dict]] | None = None  # row 612: a config, but files it needs are not there
    lacking_head = ""  # row 618: what refs/main names in that copy, and which revisions' index names a missing shard
    lacking_index: dict[str, list[dict]] = {}
    for where, root in candidates:
        snaps = root / "snapshots"
        try:
            revisions = [d for d in snaps.iterdir() if d.is_dir()] if snaps.is_dir() else []
            # is_file() FOLLOWS symlinks, and a snapshot entry is a symlink into blobs/ --
            # so an aborted fetch that left the link but not the blob reads as absent here,
            # which is what we want.
            with_config = [rev for rev in revisions if any((rev / name).is_file() for name in _LOADER_CONFIG_FILES)]
            # Row 612 (R903(2)): a model is loadable only when nothing it needs is missing. Two sources: the restore's
            # record in the model's folder, read for the WHOLE model (any listed file not on the disk, whatever its
            # revision -- a config the restore left out takes its revision out of ``with_config``, so a per-revision
            # look would never see it), and the shards a revision's own index names. A model with any gap is never
            # called cached or ready; it reads as incomplete, with the files and why. For the index, the revision
            # judged is the one refs/main names when it is on the disk (what the loader opens); without that, EVERY
            # revision counts, so a complete older revision never hides a newer one with a shard missing.
            record_gaps = hf_record_gaps(root)
            judged = with_config
            main_ref = root / "refs" / "main"
            # Row 728: refs/main that is there but does not give a revision's name (it cannot be read, is not a
            # file, or holds something else) is not the same as no refs/main at all.
            head, head_unread = "", False
            try:
                if main_ref.is_file():
                    with open(main_ref, "rb") as fh:
                        raw = fh.read(257)  # a revision's name is 40 or 64 characters; never read whole
                    head = raw.decode("ascii").strip()
                    head_unread = len(raw) > 256 or any(
                        c in "/\\" or c.isspace() or not c.isprintable() for c in head
                    )
                else:
                    head_unread = os.path.lexists(main_ref)
            except (OSError, UnicodeDecodeError):
                head_unread = True
            if head_unread:
                head = ""
            if head and any(rev.name == head for rev in with_config):
                judged = [rev for rev in with_config if rev.name == head]
            gaps = {rev: hf_revision_gaps(root, rev) for rev in judged}
            # Row 728: the server opens the revision refs/main names. When another revision has a config (so the
            # model could read as cached) and refs/main names a snapshot that is not there, or one with no config
            # the loader needs, or cannot be read, that is a gap of its own: the model reads incomplete. The other
            # revisions are still judged, so their gaps are listed too. With no refs/main at all nothing changes.
            head_gaps: list[dict] = []
            if with_config and head_unread:
                head_gaps = [{"file": "refs/main", "why": HF_REFUSED_UNREAD}]
            elif with_config and head and judged is with_config:
                head_gaps = [{"file": _LOADER_CONFIG_FILES[0], "why": HF_MISSING}]
            loadable = bool(with_config) and not record_gaps and not head_gaps and all(not g for g in gaps.values())
            populated = any(any(rev.iterdir()) for rev in revisions)
        except OSError:
            unreadable = True
            continue
        if not loadable:
            if (with_config or record_gaps) and lacking is None:
                merged: dict[tuple[str, str], dict] = {(g["file"], g["why"]): g for g in record_gaps}
                if not any(g["file"] == h["file"] for g in record_gaps for h in head_gaps):  # row 728: named once
                    for h in head_gaps:
                        merged[(h["file"], h["why"])] = h
                for gap in gaps.values():
                    for g in gap:
                        merged.setdefault((g["file"], g["why"]), g)
                lacking = (where, root, list(merged.values()))
                lacking_head, lacking_index = head, {rev.name: g for rev, g in gaps.items() if g}  # row 618
                if head_gaps:
                    # Row 728: a gap of the revision refs/main names (under "" when refs/main cannot be read), so a
                    # pin on another revision gets the advice that works.
                    lacking_index[head] = head_gaps
                if where == "app":
                    break  # where the server looks is incomplete: a complete legacy copy must not be offered over it
            elif populated and partial is None:
                partial = (where, root)
            continue
        try:
            size: int | None = sum(f.stat().st_size for f in root.rglob("*") if f.is_file())
        except OSError:
            size = None
        return {
            "cached": True,
            "path": str(root),
            "bytes": size,
            "location": where,
            "expected": str(expected),
            "incomplete": None,
            # D6 DISCLOSURE, not a gate. The cache lays each download down under
            # snapshots/<commit sha>, so which revision is HERE is a fact we can read
            # for free -- and reading it is how an operator notices the bytes moved
            # between two installs even before they pin anything. The REFUSAL lives at
            # the download (see run_model_download_job): refusing to SERVE a cache that
            # predates the pin would turn a working install into a failed one for
            # everyone who downloaded before pinning, which is the recorded hazard of
            # letting a new floor override a value the field has already served.
            **_cached_revision_facts(model, revisions),
        }

    if lacking is not None:
        where, root, gap = lacking
        try:
            size = sum(f.stat().st_size for f in root.rglob("*") if f.is_file())
        except OSError:
            size = None
        shown = ", ".join(g["file"] for g in gap[:5]) + (f" and {len(gap) - 5} more" if len(gap) > 5 else "")
        total = len(gap)
        why_and_way = ": a restore left them out or they are missing. Download it again to complete it."
        pin = _pinned_elsewhere(model, root, lacking_head, lacking_index)
        if pin:
            opens = (
                f"but the server opens revision {lacking_head}, the one refs/main names"
                if lacking_head
                else "and the cache does not say which revision the server opens (refs/main is missing)"
            )
            from src.llm import weights_pin as _wp

            way = (
                "Remove that setting, restart the app, then download it again."
                if _wp._HF_ENV in pin
                else "This build pins that revision, so a download here cannot complete the model."
            )
            why_and_way = (
                f". A revision pin is set ({pin}), so a download fetches only that revision, {opens}, and a download "
                f"of the pinned revision cannot complete what is missing. {way}"
            )
        return {
            "cached": False,
            "path": str(root),
            "bytes": size,
            "location": where,
            "expected": str(expected),
            "incomplete": f"the model is on the disk but {total} of its files are not ({shown})" + why_and_way,
            # Row 612: the same fact for the page to say in the reader's language, file by file with its reason code
            # (the first 50; ``incomplete_count`` is the whole number).
            "incomplete_files": gap[:50],
            "incomplete_count": total,
            # Row 618: a download of the pinned revision cannot complete this (the page says to clear the pin first).
            "pin_blocks_completion": bool(pin),
        }

    if partial is not None:
        where, root = partial
        try:
            size = sum(f.stat().st_size for f in root.rglob("*") if f.is_file())
        except OSError:
            size = None
        return {
            "cached": False,
            "path": str(root),
            "bytes": size,
            "location": where,
            "expected": str(expected),
            "incomplete": (
                "the download is on the disk but incomplete — no "
                + " or ".join(sorted(_LOADER_CONFIG_FILES))
                + " in it, which is the file the loader needs. Download it again."
            ),
        }

    # Nothing found. An unreadable candidate makes that a "cannot tell", never a "no":
    # refusing a start on a directory we could not stat is its own fabrication.
    root = candidates[0][1]
    return {
        "cached": None if unreadable else False,
        "path": str(root),
        "bytes": None,
        "location": None,
        "expected": str(expected),
        "incomplete": None,
    }


#: Run INSIDE the managed venv (which has ``huggingface_hub`` -- vLLM depends on it).
#: ``-u`` so the progress lines reach us while the download runs rather than at the end.
#:
#: ``argv[2]`` is the PINNED REVISION (D6), or "" for unpinned. A revision is passed to
#: ``snapshot_download`` rather than compared afterwards because passing it is what makes
#: the download FETCH those bytes; the comparison that follows in
#: :func:`~src.llm.weights_pin.check_downloaded_revision` is what proves it did. The
#: values are handed over as ARGV, never spliced into this source -- the recorded
#: "never build program source by interpolating values; pass data as data" rule.
_SNAPSHOT_SCRIPT = (
    "import sys\n"
    "from huggingface_hub import snapshot_download\n"
    "rev = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None\n"
    "p = snapshot_download(sys.argv[1], revision=rev)\n"
    "print('__downloaded__ ' + p)\n"
)


def run_model_download_job(
    ctx,
    *,
    model: str,
    runner: Callable[..., Iterator[str]] | None = None,
) -> dict:
    """``BackgroundJob`` worker: fetch ``model``'s weights into the HF cache NOW.

    Field ask 2026-07-30. Before this, "install the default model" on a vLLM machine
    only recorded the name and started the server, because vLLM fetches weights itself
    on first start -- technically true, and useless as a button: the operator got no
    download, no progress, and no way to know whether the several GB were on the disk.
    Running ``snapshot_download`` in the managed venv gives the real thing, populating
    exactly the cache the server reads at start, so a later start is fast rather than
    silently downloading for ten minutes.

    Requires the vLLM venv (that is where ``huggingface_hub`` lives) -- refused with
    that as the reason, not a generic failure, since the fix is one button away. Refuses
    under airplane mode: this is clearnet traffic to Hugging Face, not Tor.

    No percentage: ``snapshot_download``'s progress goes to stderr as tqdm bars, which
    are honest to SHOW and dishonest to parse into a number here. The lines are streamed
    as they come and the success sentinel is the library's own returned path -- never an
    exit code alone, which a shell would give for a script that printed a traceback."""
    _check_online()
    if not venv_python().is_file():
        raise VllmUnsupportedError(
            "The vLLM environment is not installed yet, and the downloader lives in it "
            "(huggingface_hub ships with vLLM). Install vLLM first, then download the "
            "model."
        )
    state = model_cache_state(model)
    if state["cached"]:
        return {"downloaded": True, "state": "already_cached", **state}

    # D6: the pin, if there is one. Resolved BEFORE the fetch so a malformed operator
    # override is refused as a pin here rather than silently passed to the hub as a
    # revision that still moves.
    from src.llm import weights_pin as _pin

    pinned = _pin.hf_revision_pin(model)
    run = runner or _default_runner
    stop = _stop_probe(ctx)
    ctx.set_progress(detail=f"downloading {model} from Hugging Face")
    argv = [str(venv_python()), "-u", "-c", _SNAPSHOT_SCRIPT, model, pinned.value]
    exit_code: int | None = None
    path: str | None = None
    tail: deque[str] = deque(maxlen=_OUTPUT_TAIL_LINES)
    for line in run(argv, env=_install_env(pip_tmpdir()), should_stop=stop):
        if ctx.stopping:
            return {"downloaded": False, "state": "cancelled"}
        if line == _HEARTBEAT:
            continue
        if line.startswith("__exit__ "):
            exit_code = int(line.split(" ", 1)[1].strip() or "1")
            continue
        if line.startswith("__downloaded__ "):
            path = line.split(" ", 1)[1].strip()
            continue
        tail.append(line)
        ctx.set_progress(detail=scrubbed(line)[:200])
    if exit_code != 0 or path is None:
        raise VllmLifecycleError(
            f"downloading {model} failed"
            + (f" (exit code {exit_code})" if exit_code is not None else "")
            + (": " + scrubbed(" | ".join(list(tail)[-3:])) if tail else "")
        )
    # D6: what ARRIVED against what was PINNED. Raises PinMismatch on a genuine
    # mismatch -- the bytes changed under the operator, which is the one thing the pin
    # exists to detect, and the no-fabricated-security rule says refuse rather than warn.
    # Nothing is deleted: the refusal is about trust, and destroying several GB the
    # operator may want to inspect would be a second harm.
    integrity = _pin.check_downloaded_revision(model, path)
    # Row 612: the hub has just laid the model down, so what a restore recorded as missing is no longer the answer;
    # the check below reads the disk again (a shard the index names and the hub did not send still shows).
    try:
        from src.backup.hf_layout import hf_clear_record

        hf_clear_record(Path(path).parent.parent, Path(path).name)  # row 618: only what this revision fetched
    except Exception as exc:  # noqa: BLE001 - the model is downloaded either way; the check below says what it sees
        log_failure(_LOG, "model cache record: not cleared after the download", exc, level=logging.WARNING)
    return {
        "downloaded": True,
        "state": "downloaded",
        "integrity": integrity,
        **model_cache_state(model),
    }


def run_models_download_job(
    ctx,
    *,
    models: Sequence[str],
    runner: Callable[..., Iterator[str]] | None = None,
) -> dict:
    """Download SEVERAL models, one after another, reporting each on its own.

    Maintainer ask 2026-08-02: a button that installs a chosen bench roster. Sequential
    rather than parallel because they share one network link and one disk, and because
    the per-model output is only legible when one model is talking at a time.

    ONE FAILURE DOES NOT END THE BATCH, and that is the load-bearing decision. The
    roster's own Gemma-3n row is GATED on Hugging Face -- it will fail without an
    accepted licence and a token, which is stated in the UI before the click. If a
    failure aborted the run, ticking the one model that is expected to need a token
    would silently cost the operator the other five. So each model's outcome is
    recorded and the loop continues; the job succeeds if ANY model arrived, and the
    per-model verdicts travel in the result either way.

    Cancellation is honoured BETWEEN models and inside each one (the single-model
    worker already returns ``cancelled`` when ``ctx.stopping``), so a stop during a
    multi-gigabyte fetch does not have to wait for the whole batch."""
    results: list[dict] = []
    total = len(models)
    for i, model in enumerate(models, start=1):
        if ctx.stopping:
            results.append({"model": model, "state": "cancelled"})
            continue
        ctx.set_progress(detail=f"model {i} of {total}: {model}")
        try:
            one = run_model_download_job(ctx, model=model, runner=runner)
            results.append({"model": model, **one})
        except _PinMismatch as exc:
            # Its OWN state, not folded into "error": a gated repo, a typo and a network
            # blip are the operator's to fix, while "the published weights are not the
            # bytes you pinned" is a supply-chain finding and reads as one.
            results.append({"model": model, "state": "integrity-mismatch", "error": record_text(exc)})
        except (VllmLifecycleError, VllmUnsupportedError) as exc:
            # Recorded with its own reason -- a gated repo and a typo look identical
            # from a bare "failed", and only one of them is the operator's to fix.
            results.append({"model": model, "state": "error", "error": record_text(exc)})
        except Exception as exc:  # noqa: BLE001 - one model's surprise is not the batch's
            log_failure(_LOG, "a model download failed unexpectedly", exc, level=logging.WARNING)
            # A fixed phrase, not the exception's words: the batch result reaches the jobs answer; the log keeps the detail.
            # The two branches above keep their text on purpose, and it is NOT only this module's words: a pin mismatch quotes the
            # model name, the pinned revision and the one read back from the download, and a failed download carries the last three
            # lines of the downloader's own output (huggingface_hub: an HTTP error, a gated-repo notice), scrubbed of every secret
            # the process holds. Those lines are what tell a gated repo from a typo, and the same scrubbed lines already reach the
            # task manager live as the download's progress, so they are not new exposure.
            results.append({"model": model, "state": "error", "error": "the download failed unexpectedly (see the log)"})
    downloaded = [r for r in results if r.get("state") in {"downloaded", "already_cached"}]
    failed = [r for r in results if r.get("state") == "error"]
    return {
        "requested": total,
        "downloaded": len(downloaded),
        "failed": len(failed),
        "cancelled": sum(1 for r in results if r.get("state") == "cancelled"),
        "results": results,
        # Stated rather than inferred from the counts, so a caller cannot read a
        # partial batch as a clean one.
        "partial": bool(downloaded and failed),
    }


#: pip's own flags for a very large download. ``--retries``/``--timeout`` mirror
#: ``install.sh:pip_install``: pip's 15 s default turns a dropped link into a
#: MISLEADING "ResolutionImpossible / no matching distribution", and 5-10 GB is exposed
#: to that for a long time. ``uv`` takes neither flag -- it reads ``UV_HTTP_TIMEOUT``
#: from the environment instead, which is why ``_install_env`` sets it (see there).
_PIP_NET_FLAGS = ["--retries", "5", "--timeout", "60"]


def _resolver_argv(
    pip: Path,
    version: str,
    run: Callable[..., Iterator[str]],
    env: dict[str, str],
    stop: Callable[[], bool] | None,
    ctx,
    tail: deque[str],
) -> tuple[str, list[str]]:
    """Pick the resolver for the big install: ``uv`` when it can be had, else ``pip``.

    FIELD REPORT 2026-07-30: "vLLM installation seems broken. I had to install uv ...
    then use ``uv pip install vllm``." The operator's own successful path is the
    evidence, so the built-in installer now takes it.

    WHY uv and not "pip, but harder": vLLM's dependency graph is torch plus the CUDA
    runtime, and pip's backtracking resolver on a graph that size is where installs go
    to die -- it can churn for a very long time and hold a lot of memory doing it, which
    is exactly what "seems broken" looks like from the outside (no output, no progress,
    no end). uv resolves that graph in one pass and downloads/unpacks in parallel. This
    is NOT a claim that pip is at fault in some measured way: the honest statement is
    that the operator's uv path worked where this one did not, and uv is the difference.

    ``pip install uv`` -- deliberately NOT ``curl https://astral.sh/uv/install.sh | sh``,
    which is what the operator had to do by hand. uv publishes a self-contained binary
    wheel with no dependencies, so it comes down the SAME channel (PyPI over HTTPS, into
    an unprivileged venv) that this module's trust model already rests on, with no shell
    pipe, no elevation and no second trust boundary to justify.

    FALLING BACK IS THE POINT, not a nicety: if uv cannot be installed for any reason
    the install continues on pip exactly as before, so this can make the install work
    where it did not, and cannot make it fail where it worked. Returns the resolver name
    (which becomes the journalled phase, so the field can tell the two apart) and its
    argv."""
    if os.environ.get("OO_VLLM_RESOLVER", "").lower() == "pip":
        return "pip", [str(pip), "install", *_PIP_NET_FLAGS, *_VENV_FLOORS, f"vllm=={version}"]
    ctx.set_progress(detail="installing uv (a fast resolver for vLLM's dependency graph)")
    exit_code: int | None = None
    try:
        for line in run(
            [str(pip), "install", *_PIP_NET_FLAGS, "uv"], env=env, should_stop=stop
        ):
            if ctx.stopping:
                break
            if line == _HEARTBEAT:
                continue
            if line.startswith("__exit__ "):
                exit_code = int(line.split(" ", 1)[1].strip() or "1")
                continue
            tail.append(line)
    except VllmLifecycleError:
        raise  # R1050: a step refused past the window's deadline is not a uv failure; the job stops and says why
    except Exception as exc:  # noqa: BLE001 - uv is an accelerator; pip is the floor
        log_failure(_LOG, "could not install uv; falling back to pip", exc, level=logging.WARNING)
        exit_code = None
    uv = venv_bin("uv")
    if exit_code == 0 and uv.is_file():
        # `--python` because uv defaults to ITS OWN idea of an interpreter; without it a
        # uv living in the managed venv could resolve against a different Python than
        # the one that will run the server.
        return "uv", [
            str(uv), "pip", "install", "--python", str(venv_python()), *_VENV_FLOORS, f"vllm=={version}"
        ]
    return "pip", [str(pip), "install", *_PIP_NET_FLAGS, *_VENV_FLOORS, f"vllm=={version}"]


def run_install_job(
    ctx,
    *,
    version: str = VLLM_VERIFIED_VERSION,
    runner: Callable[..., Iterator[str]] | None = None,
    acknowledge_low_resources: bool = False,
) -> dict:
    """``BackgroundJob`` worker: create the managed venv (if absent) + ``pip
    install vllm==<version>``, streaming honest PHASE text (pip gives no
    reliable percentage, so this never fakes one — B2.3). Refuses up front on a
    non-Linux host (no vLLM wheel exists there at all -- ``platform_support()``),
    a CPU-only machine, or under airplane mode. Writes the install marker ONLY
    on a verified-successful pip exit code — a failed install leaves NO
    marker, so ``is_installed()`` never claims a half-configured backend
    works.

    TMPDIR (V1, 2026-07-29 -- a RECURRENCE of a fix this project already made
    for ``install.sh:pip_install``; CLAUDE.md:519-520): pip unpacks each wheel in
    ``$TMPDIR`` before installing it, and on Qubes the ambient ``/tmp`` is a
    small RAM-backed tmpfs. vLLM drags torch + the CUDA runtime (5-10 GB), so
    inheriting that ``/tmp`` fails with ``Errno 28`` *while ``df`` reports
    hundreds of GB free* -- the exact confusing symptom the operator hit. Every
    install subprocess therefore runs with ``TMPDIR`` pointed at
    ``pip_tmpdir()``, on the same volume as the venv being built, and that
    directory is removed in a ``finally`` on every exit path (success, failure,
    cancel).

    RESOURCE PREFLIGHT (V2): measured BEFORE any subprocess, so a doomed
    multi-GB download never starts. ``acknowledge_low_resources`` carries the
    operator's explicit confirmation past a preflight WARNING (low RAM, or a
    RAM-backed install target). It never overrides a BLOCKING entry: an install
    with no room on disk cannot succeed, so no acknowledgement makes it honest
    to try.

    ATTEMPT JOURNAL (V3): every attempt -- installed, error or cancelled -- is
    appended to the bounded journal (``install_history()``) with the phase it
    reached, the REAL exit code, a bounded tail of the failing phase's output
    and the preflight it ran against. The PRE-WORK refusals below (platform /
    airplane / no GPU / blocking preflight) are deliberately NOT journalled:
    they consume nothing, the endpoint pre-checks them synchronously, and each
    is already answerable live from ``status()`` -- journalling them would evict
    real attempts from a 20-slot history."""
    from src.llm.backend import detect_gpu

    support = platform_support()
    if not support["supported"]:
        raise VllmUnsupportedError(support["reason"])
    _check_online()
    gpu = detect_gpu()
    if not gpu.get("available"):
        raise VllmUnsupportedError(
            "No GPU detected on this machine -- vLLM is GPU-first and would install "
            "into a backend that can never usefully run. Use Ollama instead."
        )

    # V2: measure BEFORE any subprocess. `gpu` is threaded through so the
    # preflight never spawns a second nvidia-smi.
    preflight = install_preflight(version=version, gpu=gpu)
    if preflight["blocking"]:
        raise VllmLifecycleError(
            "Cannot install vLLM on this machine. "
            + " ".join(b["detail"] for b in preflight["blocking"])
        )
    if preflight["requires_acknowledgement"] and not acknowledge_low_resources:
        raise VllmLifecycleError(
            "This machine is below a resource floor for a vLLM install. "
            + " ".join(w["detail"] for w in preflight["warnings"])
            + " Re-run the install with acknowledge_low_resources to proceed anyway."
        )

    phase = "venv"
    tail: deque[str] = deque(maxlen=_OUTPUT_TAIL_LINES)
    lines_total = 0
    # Wall clock for the attempt. `started_at` is epoch (a human-readable stamp for
    # the exported bundle); the elapsed figure comes from `monotonic` so an NTP step
    # mid-install cannot produce a negative or wildly wrong duration.
    started_at = time.time()
    started_mono = time.monotonic()
    # Set once the resolver is chosen; stays None if we never got that far, so an
    # attempt that died in the venv phase honestly reports "no resolver ran".
    resolver_used: str | None = None
    fallback_fired: bool | None = None

    def _journal(outcome: str, *, exit_code: int | None = None, error: str | None = None) -> None:
        record_install_attempt(
            version=version,
            phase=phase,
            outcome=outcome,
            exit_code=exit_code,
            error=error,
            output_tail=list(tail),
            output_lines_total=lines_total,
            preflight=preflight,
            resolver=resolver_used,
            fallback_fired=fallback_fired,
            started_at=started_at,
            duration_s=time.monotonic() - started_mono,
        )

    ctx.set_progress(detail="preparing the managed venv")
    d = venv_dir()
    tmp = pip_tmpdir()
    env = _install_env(tmp)
    # Sweep BEFORE creating it, not only in the finally afterwards. The finally does
    # not run when the process is killed -- SIGKILL, OOM, or the app's own SIGTERM
    # shutdown, whose worker sits on a DAEMON thread that is abandoned at interpreter
    # exit. Up to ~10 GB of half-unpacked wheels then persists (this area moved from
    # the ambient /tmp, which the OS clears, onto real disk beside the venv, which
    # nothing clears). Sweeping at the start reclaims that residue on the next attempt
    # AND means pip never unpacks into a stale tree.
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        tmp.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log_failure(_LOG, "could not create pip's unpack directory", exc, level=logging.WARNING)
        # A fixed phrase, not the exception's words: the job's error reaches the jobs answer and the UI; the log keeps the detail.
        raise VllmLifecycleError("could not create pip's unpack directory beside the vLLM install (see the log)") from None
    try:
        run = runner or _default_runner
        stop = _stop_probe(ctx)
        # `python -m venv` writes bin/python well BEFORE ensurepip finishes, so a
        # cancel/crash in that window leaves a venv with python and no pip. Keying
        # only on venv_python() then SKIPPED repair forever and blamed a missing
        # system package ("install python3-venv") for a state the previous attempt
        # created -- self-perpetuating, since bin/python exists from then on. A venv
        # missing EITHER is incomplete; `python -m venv` is idempotent, so re-running
        # it repairs in place. (Window confirmed live against a real venv creation.)
        if not venv_python().is_file() or not venv_bin("pip").is_file():
            # None, not 0: only the `__exit__` sentinel may declare success. A
            # runner that yields no sentinel must never write the marker.
            venv_exit_code: int | None = None
            for line in run([sys.executable, "-m", "venv", str(d)], env=env, should_stop=stop):
                if ctx.stopping:
                    _journal("cancelled")
                    return {"installed": False, "state": "cancelled"}
                if line == _HEARTBEAT:
                    continue
                if line.startswith("__exit__ "):
                    venv_exit_code = int(line.split(" ", 1)[1].strip() or "1")
                    continue
                lines_total += 1
                tail.append(line)
                ctx.set_progress(detail=f"venv: {scrubbed(line)[:120]}")
            if venv_exit_code is None:
                msg = (
                    "creating the vLLM venv produced no exit status -- refusing to "
                    "continue on an unconfirmed result."
                )
                _journal("error", error=msg)
                raise VllmLifecycleError(msg)
            if venv_exit_code != 0:
                msg = (
                    f"could not create the vLLM venv (python -m venv exit code {venv_exit_code})."
                )
                _journal("error", exit_code=venv_exit_code, error=msg)
                raise VllmLifecycleError(msg)
        pip = venv_bin("pip")
        if not pip.is_file():
            msg = (
                f"the managed venv at {d} has no pip ({pip}). On Debian/Tails the stdlib "
                "'ensurepip' module ships in a separate package -- install python3-venv "
                "for your interpreter and retry."
            )
            _journal("error", error=msg)
            raise VllmLifecycleError(msg)
        # A fresh tail per phase: if the resolver fails, the venv phase's output is noise.
        phase = "uv"
        tail.clear()
        lines_total = 0
        # Whether uv was WANTED, read the same way `_resolver_argv` reads it. Asking
        # here (rather than widening that function's return arity, which every caller
        # and test pins) keeps the change additive.
        uv_wanted = os.environ.get("OO_VLLM_RESOLVER", "").lower() != "pip"
        resolver, argv = _resolver_argv(pip, version, run, env, stop, ctx, tail)
        # A successful uv install and a silent uv failure rescued by pip look
        # IDENTICAL from the outside -- both end in a working vLLM. This is the one
        # bit that tells them apart, so a field report can say which path actually
        # ran instead of assuming the intended one did.
        resolver_used = resolver
        fallback_fired = uv_wanted and resolver == "pip"
        phase = resolver
        tail.clear()
        lines_total = 0
        ctx.set_progress(
            detail=(
                f"{resolver} install vllm=={version} "
                f"(this downloads {ESTIMATED_INSTALL_SIZE_NOTE})"
            )
        )
        exit_code: int | None = None
        for line in run(argv, env=env, should_stop=stop):
            if ctx.stopping:
                _journal("cancelled")
                return {"installed": False, "state": "cancelled"}
            if line == _HEARTBEAT:
                continue
            if line.startswith("__exit__ "):
                exit_code = int(line.split(" ", 1)[1].strip() or "1")
                continue
            lines_total += 1
            tail.append(line)
            ctx.set_progress(detail=scrubbed(line)[:200])
        if exit_code is None:
            msg = (
                f"{resolver} install vllm=={version} produced no exit status -- refusing "
                "to record an install that was never confirmed to succeed."
            )
            _journal("error", error=msg)
            raise VllmLifecycleError(msg)
        if exit_code != 0:
            joined = "\n".join(tail).lower()
            if any(m in joined for m in _ENOSPC_MARKERS):
                # Classify rather than echo a bare exit code (CLAUDE.md:519-520).
                msg = (
                    f"{resolver} install vllm=={version} ran out of disk space while "
                    "unpacking ('No space left on device'). This install already points "
                    f"the unpack area at {tmp}, so the volume behind that path is what "
                    f"filled up. Check it (look at the 'Avail' column):  df -h {tmp}"
                )
            elif any(m in joined for m in _NET_TIMEOUT_MARKERS):
                msg = (
                    f"{resolver} install vllm=={version} timed out DOWNLOADING a "
                    "dependency, so nothing is wrong with this machine or the install "
                    "itself -- the link was too slow for one of the very large wheels "
                    f"(torch alone is ~500 MB). This install now allows uv "
                    f"{_UV_HTTP_TIMEOUT_S}s per download; if it still times out, set "
                    "UV_HTTP_TIMEOUT higher and start it again. Already-downloaded "
                    "wheels are cached, so a retry resumes rather than starting over."
                )
            else:
                # No classification: hand back the tool's OWN last words rather than a
                # bare exit code. "Failed (exit code 1)" is what an operator reported as
                # "aborted for unknown reasons" while the reason sat in the captured
                # output -- a cause that reaches no surface is not a captured cause.
                said = [t for t in (scrubbed(ln).strip() for ln in tail) if t][-_ERROR_TAIL_LINES:]
                # scrubbed BEFORE the cut: this text becomes the job's error and the journal's, and a cut inside a key keeps its start
                detail = scrubbed("\n".join(said))[:_ERROR_TAIL_CHARS]
                msg = f"{resolver} install vllm=={version} failed (exit code {exit_code})."
                if detail:
                    msg += f"\n\nWhat {resolver} said last:\n{detail}"
            _journal("error", exit_code=exit_code, error=msg)
            raise VllmLifecycleError(msg)
        # pip exiting 0 is evidence about PIP, not about this venv: PIP_TARGET /
        # PIP_PREFIX / PIP_USER in the ambient environment (which _install_env
        # deliberately inherits, for proxy settings) all make pip install SOMEWHERE
        # ELSE and still exit 0. The marker is a claim that vLLM is installed HERE, so
        # confirm the package actually landed before writing it. Tri-state on purpose:
        # only a site-packages we could READ and that does NOT contain vllm is a
        # failure -- an unrecognised venv layout is a note, never a fabricated refusal.
        if _package_present(venv_dir(), "vllm") is False:
            msg = (
                f"pip reported success but vllm is not present in {venv_dir()}. "
                "Something redirected the install (PIP_TARGET / PIP_PREFIX / PIP_USER "
                "in the environment will do this). Refusing to record an install this "
                "venv cannot actually use."
            )
            _journal("error", exit_code=exit_code, error=msg)
            raise VllmLifecycleError(msg)
        _write_marker(version)
        phase = "done"
        _journal("installed", exit_code=0)
        return {"installed": True, "version": version, "state": "done"}
    finally:
        # Every exit path -- success, raise, and the two cancel returns.
        shutil.rmtree(tmp, ignore_errors=True)


def _terminate_child(proc: subprocess.Popen, *, timeout: float = 10.0, group: bool = False) -> None:
    """SIGTERM, then SIGKILL after ``timeout`` -- the same shape ``stop()`` already
    uses for the served process. Never raises: a child that died on its own between
    the poll and the signal is a success, not an error. ``group`` (row 1026): the
    child leads its own group or tree, and the whole of it is ended."""
    if group:
        from src.llm.install_transport import _terminate

        _terminate(proc, group=True)
        return
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    except Exception as exc:  # noqa: BLE001 - best-effort teardown; never mask the real outcome
        log_failure(_LOG, "could not terminate the install subprocess", exc, level=logging.WARNING)


def _default_runner(
    argv: list[str],
    env: dict[str, str] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Iterator[str]:
    """Run a real subprocess, yielding its output lines then a final
    ``__exit__ <code>`` sentinel (mirrors ``src.llm.installer.run_installer``'s
    streaming shape).

    ``env`` defaults to ``None``, which is ``Popen``'s inherit-the-ambient-
    environment behaviour -- i.e. byte-identical to this function before the
    TMPDIR fix, so any other caller is unaffected. The vLLM install passes an
    env whose ``TMPDIR`` is on real disk (``_install_env``).

    CANCELLABLE (2026-07-29). The output is drained on a pump thread and consumed
    through a timed queue, for one reason: the caller checks ``ctx.stopping``
    once PER YIELDED LINE, and a plain ``for line in proc.stdout`` blocks for as
    long as the child is silent. pip is silent for the whole of a wheel download
    -- 5-10 GB of torch/CUDA, hours on the operator's Tor-routed link -- so a
    Cancel click did nothing at all until the download finished on its own
    (live-reproduced: the worker sat in this loop 3s after cancel, and the job
    stayed "running", which also made the endpoint refuse every retry). Since the
    job advertises ``cancellable=True``, that was Cancel THEATER, which
    ``BackgroundJob``'s own docstring forbids.

    So: while idle this yields a ``_HEARTBEAT`` sentinel every ``_RUNNER_POLL_S``
    so the caller's stop check runs on a schedule, and when ``should_stop`` fires
    -- or the generator is closed -- the CHILD IS KILLED rather than left
    downloading. ``should_stop`` is optional; omitted, behaviour is the previous
    blocking drain."""
    import queue as _queue
    import threading as _threading

    if should_stop is not None and should_stop():
        # R765: a stop that came before this step began spawns nothing. One heartbeat wakes the caller so ITS stop check runs
        # (the uv step falls back to pip on a stop, and pip must not then be started over a connection the operator turned away from).
        yield _HEARTBEAT
        return
    # R1050 (4): an install allowed past its window's deadline finishes only the step already running; a NEW step (a new child,
    # a new download) needs the network again and stops the job, saying why
    from src.ingest.egress_window import PURPOSE_AI_INSTALL, egress_permitted

    if not egress_permitted(PURPOSE_AI_INSTALL):
        from src.llm.install_transport import past_deadline_or

        raise VllmLifecycleError(past_deadline_or(
            "Network is OFF (airplane mode): refusing the next vLLM install step. "
            "Turn airplane mode off, or allow the AI install to go online on its own."
        ))
    # Row 1026 (R1023): the child leads its own process group (POSIX) or process tree (Windows), so a stop ends what it started
    # as well (uv and pip can run helpers that download), and it is registered so going offline reaches it directly.
    group_kw: dict = (
        {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if os.name == "nt" else {"start_new_session": True}
    )
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
        **group_kw,
    )
    assert proc.stdout is not None
    from src.llm.install_transport import register_child, unregister_child

    register_child(proc, group=True, kind="vllm-child")
    q: _queue.Queue = _queue.Queue()
    eof = object()

    def _pump() -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                q.put(line.rstrip("\n"))
        except Exception:  # noqa: BLE001 - a closed pipe during teardown is expected
            pass
        finally:
            q.put(eof)

    _threading.Thread(target=_pump, name="vllm-install-pump", daemon=True).start()
    cancelled = False
    try:
        while True:
            try:
                item = q.get(timeout=_RUNNER_POLL_S)
            except _queue.Empty:
                if should_stop is not None and should_stop():
                    cancelled = True
                    break
                yield _HEARTBEAT  # wake the caller so ITS stop check runs too
                continue
            if item is eof:
                break
            yield item
            if should_stop is not None and should_stop():
                cancelled = True
                break
    except GeneratorExit:
        # The caller abandoned us (returned mid-loop). Kill the child rather than
        # blocking forever in proc.wait() on a live multi-GB download.
        cancelled = True
        raise
    finally:
        if cancelled:
            _terminate_child(proc, group=True)
        try:
            proc.stdout.close()
        except Exception:  # noqa: BLE001, S110 - teardown only
            pass
        from src.llm.install_transport import wait_child

        code = wait_child(proc)  # reaped under its lock: a stop signalling its group finishes first
        unregister_child(proc)
    if not cancelled:
        yield f"__exit__ {code}"
