"""Row 1276 (R1125): read a PDF's text layer in a child process that can be stopped.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

This file is run as a SCRIPT by ``src/ingest/pdf.py`` (``python -I -S <this file>``),
never imported by the app. Its path is the standard library and the site-packages directory
the parent names (where the app's pypdf is; nothing else there is imported but pypdf's own
dependencies), so the child holds
nothing of the app's: no database handle, no key material, no settings, no network client.
The parent starts it with an empty environment apart from what an interpreter needs, and it
reads the PDF from stdin rather than from a file, so a child that is killed leaves no
temporary copy of the document behind.

What it guards, in this order, before pypdf is imported:
  * no core dump (a dump would hold the document's text);
  * an address-space limit where the system enforces one (Linux; Windows uses the parent's
    job object; on macOS the parent's wall-clock kill is the bound), and a CPU-time limit;
  * no network: the ``socket`` module's constructors, lookups and connects raise (a guard
    against accidental egress, not a sandbox: pypdf has no network code);
  * no programs: ``subprocess`` and ``os.system`` raise, and pypdf is told it has no
    ``jbig2dec``, so no decoder outlives a kill or writes the document to a temporary file.

Then it reads every page, stopping between pages once the document's time budget, its page
budget or its character budget is spent, and reports what happened as one JSON object on
stdout: the text, how many pages there were, how many it could not read, how many pypdf
refused under one of its own safety limits, and which budget (if any) stopped it. The parent
decides what that means; this file never decides that a document is good.
"""

import io
import json
import socket
import struct
import sys
import time


def _no_core_dump() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:  # noqa: BLE001,S110 - not every system has it; the parent states what holds
        pass


def _limit_memory(limit_bytes: int) -> bool:
    """Cap the address space where the system enforces it. True when a limit was set."""
    if limit_bytes <= 0 or sys.platform == "darwin":
        # macOS accepts RLIMIT_AS without enforcing it: never report a cap that does not hold.
        return False
    try:
        import resource
    except ImportError:  # Windows: the parent puts the child in a job object instead
        return False
    applied = False
    for name in ("RLIMIT_AS", "RLIMIT_DATA"):
        which = getattr(resource, name, None)
        if which is None:
            continue
        try:
            _soft, hard = resource.getrlimit(which)
            cap = limit_bytes if hard in (resource.RLIM_INFINITY, -1) else min(limit_bytes, hard)
            resource.setrlimit(which, (cap, cap))  # the hard limit too: it cannot be raised back
            applied = True
        except (ValueError, OSError):
            continue
    return applied


def _limit_cpu(seconds: int) -> None:
    # A second bound beside the parent's kill: if the parent dies, the child still stops.
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds + 5))  # SIGXCPU, then SIGKILL
    except Exception:  # noqa: BLE001,S110 - Windows has no resource module; the job closes it
        pass


class _NoNetwork(OSError):
    pass


def _refuse(*_args, **_kwargs):
    raise _NoNetwork("network refused in the PDF reader")


def _no_network() -> None:
    # The child reads a PDF and nothing else: refuse every socket, name lookup and connection.
    socket.socket = _refuse  # type: ignore[assignment,misc]
    socket.create_connection = _refuse  # type: ignore[assignment]
    socket.getaddrinfo = _refuse  # type: ignore[assignment]
    socket.gethostbyname = _refuse  # type: ignore[assignment]
    socket.socketpair = _refuse  # type: ignore[assignment]


def _refuse_program(*_args, **_kwargs):
    raise OSError("programs refused in the PDF reader")


def _no_programs() -> None:
    import os
    import subprocess

    subprocess.Popen = _refuse_program  # type: ignore[assignment,misc]
    os.system = _refuse_program  # type: ignore[assignment]


def _read_request(stream) -> tuple[dict, bytes]:
    head = stream.read(4)
    if len(head) != 4:
        raise ValueError("no request")
    (size,) = struct.unpack(">I", head)
    limits = json.loads(stream.read(size).decode("utf-8"))
    data = stream.read()
    return limits, data


def extract(data: bytes, limits: dict) -> dict:
    deadline = time.monotonic() + float(limits.get("seconds", 60))
    max_pages = int(limits.get("max_pages", 5000))
    max_chars = int(limits.get("max_chars", 10_000_000))
    out: dict = {"pages": 0, "read": 0, "failed": 0, "limited": 0, "stopped": None, "text": ""}

    import logging

    path = limits.get("pypdf_path")
    if isinstance(path, str) and path and path not in sys.path:
        # Run with ``-I -S``, the child has no site-packages: the parent says where the app's
        # pypdf is. Appended, so the standard library always wins over that directory.
        sys.path.append(path)
    try:
        import pypdf
        from pypdf import PdfReader
    except ImportError:
        out["error"] = "pypdf could not be loaded by the reader process"
        return out
    except MemoryError:  # a document near the memory budget leaves no room to import pypdf
        out["stopped"] = "memory"
        return out
    import os

    if isinstance(path, str) and path:
        here = os.path.dirname(os.path.dirname(os.path.abspath(pypdf.__file__ or "")))
        if os.path.normcase(here) != os.path.normcase(os.path.abspath(path)):
            # Another pypdf than the app's (a base install's on Windows): not the pinned one.
            out["error"] = "the reader process loaded another pypdf than the app's"
            return out
    try:
        from pypdf import overwrite_configuration

        overwrite_configuration(jbig2dec_binary=None)
    except Exception:  # noqa: BLE001,S110 - an older pypdf; _no_programs still refuses the call
        pass
    try:
        from pypdf.errors import LimitReachedError
    except ImportError:  # an older pypdf: no such class, so nothing is counted as one
        LimitReachedError = ()  # type: ignore[assignment,misc]

    # pypdf catches some failures inside a page (a form XObject it could not decode, the form
    # invocation limit) and only logs them, returning the rest of the page. Those pages lost
    # text, so they are counted exactly like a page that raised.
    lost = {"limited": 0, "failed": 0}

    class _Lost(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            template = str(record.msg)
            values = record.args if isinstance(record.args, dict) else {}
            if isinstance(values.get("exception"), LimitReachedError) or template.startswith("Exceeded"):
                lost["limited"] += 1
            elif template.startswith("Impossible to decode"):
                lost["failed"] += 1

    pypdf_log = logging.getLogger("pypdf")
    pypdf_log.setLevel(logging.WARNING)
    pypdf_log.addHandler(_Lost())

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                unlocked = bool(reader.decrypt(""))
            except Exception:  # noqa: BLE001 - undecryptable: an honest gap
                unlocked = False
            if not unlocked:
                out["encrypted"] = True
                return out
        pages = reader.pages
        total = len(pages)
    except LimitReachedError:  # type: ignore[misc]
        out["stopped"] = "pdf"
        return out
    except MemoryError:
        out["stopped"] = "memory"
        return out
    except Exception as exc:  # noqa: BLE001 - corrupt / unsupported: an honest gap
        out["error"] = type(exc).__name__
        return out

    out["pages"] = total
    parts: list[str] = []
    chars = 0
    for index in range(total):
        if index >= max_pages:
            out["stopped"] = "pages"
            break
        if time.monotonic() > deadline:
            out["stopped"] = "time"
            break
        lost["limited"] = lost["failed"] = 0
        try:
            text = pages[index].extract_text() or ""
            if not isinstance(text, str):
                text = ""
        except LimitReachedError:  # type: ignore[misc]
            out["limited"] += 1
            continue
        except MemoryError:
            out["stopped"] = "memory"
            break
        except Exception:  # noqa: BLE001 - one bad page is counted, never hidden
            out["failed"] += 1
            continue
        if lost["limited"]:
            out["limited"] += 1
            continue
        if lost["failed"]:
            out["failed"] += 1
            continue
        out["read"] += 1
        chars += len(text)
        if chars > max_chars:
            out["stopped"] = "chars"
            break
        parts.append(text)
    out["text"] = "\n".join(parts)
    return out


def main() -> int:
    _no_core_dump()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    try:
        limits, data = _read_request(stdin)
    except Exception:  # noqa: BLE001 - a malformed request is the parent's bug: say so and stop
        stdout.write(b'{"error": "bad request"}')
        return 2
    out: dict = {"memory_limited": _limit_memory(int(limits.get("memory_bytes", 0)))}
    try:
        _limit_cpu(int(limits.get("seconds", 60)) + 5)
        _no_network()
        _no_programs()
    except MemoryError:
        # The document leaves no room to set the reader up under its cap: a memory stop. Exit
        # now, never read the document without the guards.
        stdout.write(b'{"stopped": "memory", "text": ""}')
        stdout.flush()
        return 0
    try:
        out.update(extract(data, limits))
    except MemoryError:
        out["stopped"] = "memory"
        out["text"] = ""
    del data
    try:
        payload = json.dumps(out, ensure_ascii=True).encode("ascii")
    except MemoryError:
        out = {"stopped": "memory", "text": ""}
        payload = json.dumps(out).encode("ascii")
    stdout.write(payload)
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
