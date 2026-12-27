"""Whether a request's JSON body gives a field twice, for the routes that check a signed file posted inside it.

FastAPI reads the body with the standard parser, which keeps the last of two fields and says nothing, so the route only
ever sees one of them. This reads the same body again (Starlette keeps it) with the reader that notices.
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from starlette.concurrency import run_in_threadpool

from src.utils.unique_json import loads_unique


def _repeats(body: bytes) -> bool:
    try:
        loads_unique(body)
    except (ValueError, RecursionError):
        # A repeated field, or a body that is not JSON at all: FastAPI runs this dependency for such a body too, and then
        # answers its own 422, so this must not raise (it would be a 500). True, never False: what cannot be read twice
        # the same way is not vouched for.
        return True
    return False


async def body_repeats_a_field(request: Request) -> bool:
    """A route dependency: True when any object in the posted JSON gives the same field twice."""
    return await run_in_threadpool(_repeats, await request.body())


#: For a route's parameter, with ``= False`` as its default: a direct caller passes an object, which holds a field once.
BodyRepeatsAField = Annotated[bool, Depends(body_repeats_a_field)]
