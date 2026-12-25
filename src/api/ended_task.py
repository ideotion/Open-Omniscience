"""End a task that waits for ``request.receive()``, for certain (row 1337).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``request.receive`` under the app's http middlewares is Starlette's ``receive_or_disconnect``: a task group whose own scope is cancelled when the message has come. A
``task.cancel()`` that lands in that same moment is taken for the scope's own and swallowed, and the task goes on to its next ``receive``. Whoever then awaited the
task waited for ever: a refused article export was never answered and kept its slot (seen on macOS, 5 tests of 5; reproduced on Linux with a busy event loop, 5 of 5).
So the cancel is repeated until the task has ended.
"""

from __future__ import annotations

import asyncio
from typing import Any

#: How long one cancel is given before the next, in seconds. The first is enough but for that one moment.
_AGAIN_S = 0.02


async def end(task: asyncio.Task[Any]) -> None:
    """Cancel ``task`` until it has ended. What it ended with is read and dropped. Raises only when the CALLER is cancelled; the task has then been told once."""
    while not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=_AGAIN_S)
    await asyncio.gather(task, return_exceptions=True)
