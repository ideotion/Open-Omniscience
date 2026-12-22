"""Row 1276 (R1125): read a PDF's text layer in a child process that can be stopped.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

This file is run as a SCRIPT by ``src/ingest/pdf.py`` (``python -I <this file>``),
never imported by the app. It holds only the standard library and pypdf, so the child holds
nothing of the app's: no database handle, no key material, no settings, no network client.
The parent starts it with an empty environment apart from what an interpreter needs, and it
reads the PDF from stdin rather than from a file, so a child that is killed leaves no
temporary copy of the document behind.

What it guards, in this order, before pypdf is imported:
  * no core dump (a dump would hold the document's text);
  * an address-space limit where the system enforces one (Linux; elsewhere the parent's
    wall-clock limit is the bound, and the parent says so);
  * no network: every socket call raises before reaching the system.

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
    if limit_bytes <= 0:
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
            resource.setrlimit(which, (cap, hard))
            applied = True
        except (ValueError, OSError):
            continue
    return applied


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

    from pypdf import PdfReader

    try:
        from pypdf.errors import LimitReachedError
    except ImportError:  # an older pypdf: no such class, so nothing is counted as one
        LimitReachedError = ()  # type: ignore[assignment,misc]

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
        try:
            text = pages[index].extract_text() or ""
        except LimitReachedError:  # type: ignore[misc]
            out["limited"] += 1
            continue
        except MemoryError:
            out["stopped"] = "memory"
            break
        except Exception:  # noqa: BLE001 - one bad page is counted, never hidden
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
    _no_network()
    try:
        out.update(extract(data, limits))
    except MemoryError:
        out["stopped"] = "memory"
        out["text"] = ""
    del data
    stdout.write(json.dumps(out, ensure_ascii=True).encode("ascii"))
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
