"""The Field data route for the keyword fan-out line (row 531, R870); the line itself is :mod:`src.monitoring.keyword_fanout`.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy.orm import Session

from src.api.country_wire import CountryWireResponse as JSONResponse
from src.database.read_snapshot import read_only_db
from src.monitoring.keyword_fanout import keyword_fanout

from ._base import router


@router.get("/field-keyword-fanout")
def field_keyword_fanout(db: Session = Depends(read_only_db)) -> JSONResponse:
    """How many keyword rows share one normalized term: counts and percentiles only, never a term (row 531, R870).

    The route sets its own 120 s statement deadline; inside the archive, the archive's member deadline governs."""
    return JSONResponse(keyword_fanout(db, deadline_s=120.0))
