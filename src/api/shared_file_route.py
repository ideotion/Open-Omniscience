"""The route class of the diagnostics router: an answer sent as a FILE leaves out what no file made to be sent carries (row 1370).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A route here answers a page with JSON or gives a file, and says which by its ``Content-Disposition: attachment``. Reading that one
header here covers every route of the package, the ones added later too. A zip is made of members and is masked where they are
written (``bundle``, ``field_cards``, ``source_samples``, ``src/analytics/source_quality.py``); a streamed body is not read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from fastapi import Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

from src.monitoring.shared_file_mask import SharedFileMask

#: Rows end at a line feed only: ``str.splitlines`` also ends them at U+2028 and U+0085, which a JSON text may hold inside a string.
_ROWS = re.compile(r"(?<=\n)")
_TEXT_FILES = (".json", ".jsonl", ".txt", ".yml", ".yaml", ".csv")


def _dumps(value: Any, indent: int | None = None) -> str:
    """``value`` as JSON text that can always be written: a lone surrogate (a line cut by a crash) is written as its escape."""
    said = json.dumps(value, ensure_ascii=False, indent=indent)
    try:
        said.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value, indent=indent)
    return said


def _lines(text: str, mask: SharedFileMask) -> str:
    """JSON lines, each read as the value it is; a line that is not one is read as text."""
    out = []
    for line in _ROWS.split(text):
        body = line.rstrip("\r\n")
        try:
            value = json.loads(body) if body[:1] in ("{", "[") else None
        except ValueError:
            value = None
        if value is None:
            out.append(mask.text(body) + line[len(body):])
            continue
        said = mask.value(value)
        out.append(line if said is value else _dumps(said) + line[len(body):])
    return "".join(out)


def masked_text(text: str, name: str, mask: SharedFileMask) -> str:
    """The text of the file ``name`` as it is sent."""
    if name.endswith(".jsonl"):
        return _lines(text, mask)
    if name.endswith(".json"):
        try:
            value = json.loads(text)
        except ValueError:
            return mask.text(text)
        said = mask.value(value)
        return text if said is value else _dumps(said, 2)
    return "".join(mask.text(line) for line in _ROWS.split(text))


#: What a file says when the library could not be read: only then, because the zips say it in their manifest either way.
_UNCHECKED = {"newsletters_checked": False}


def _sent_text(text: str, name: str) -> str:
    """:func:`masked_text` of a whole file sent on its own, which says when the newsletters could not be looked up."""
    mask = SharedFileMask.of()
    said = masked_text(text, name, mask)
    if mask.checked:
        return said
    if name.endswith(".json"):
        try:
            value = json.loads(said)
        except ValueError:
            return said
        return _dumps({**value, **_UNCHECKED}, 2) if isinstance(value, dict) else said
    mark = "# " if name.endswith((".yaml", ".yml")) else ""   # a comment there: the file must still be read as YAML
    return said + ("" if said.endswith("\n") or not said else "\n") + mark + json.dumps(_UNCHECKED) + "\n"


def _headers(response: Response) -> dict[str, str]:
    return {k: v for k, v in response.headers.items() if k.lower() not in {"content-length", "content-type", "etag", "last-modified", "accept-ranges"}}


def masked_file(response: Any) -> Any:
    """``response`` as it is sent: itself, unless it is a text or JSON file."""
    if not isinstance(response, Response) or "attachment" not in response.headers.get("content-disposition", ""):
        return response
    if isinstance(response, FileResponse):
        path = str(response.path)
        if not path.endswith(_TEXT_FILES):
            return response
        try:
            with open(path, encoding="utf-8", errors="replace", newline="") as fh:
                text = fh.read()
        except FileNotFoundError:
            return response   # its own answer says so
        said = _sent_text(text, path)
        if said is text:
            return response
        return Response(said, media_type=response.media_type, headers=_headers(response))
    if isinstance(response, StreamingResponse):
        return response
    kind = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
    if kind == "application/json":
        text = bytes(response.body).decode("utf-8", errors="replace")
        said = _sent_text(text, ".json")
    elif kind.startswith("text/"):
        text = bytes(response.body).decode("utf-8", errors="replace")
        said = _sent_text(text, ".yaml" if "yaml" in kind else ".txt")
    else:
        return response
    if said is text:
        return response
    return Response(said, status_code=response.status_code, media_type=response.media_type, headers=_headers(response))


class SharedFileRoute(APIRoute):
    """An answer sent as a file is read once more on its way out, in the thread pool: it reads the library."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        answer = super().get_route_handler()

        async def handler(request: Request) -> Any:
            response = await answer(request)
            if isinstance(response, Response) and "attachment" in response.headers.get("content-disposition", ""):
                sent = await run_in_threadpool(masked_file, response)
                if sent is not response:
                    sent.background = response.background
                return sent
            return response

        return handler
