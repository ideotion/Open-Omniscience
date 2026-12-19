"""Row 1036 (audit D1-5, the A-019 shape): the source CSV import and the qualification merge read at most their cap + 1
bytes of an upload, so an oversized file is refused without being held whole in memory.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile


class _Recorder(io.BytesIO):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.sizes: list[int] = []

    def read(self, size: int | None = -1) -> bytes:  # type: ignore[override]
        self.sizes.append(-1 if size is None else size)
        return super().read(size)


def test_the_source_csv_import_reads_at_most_its_cap_plus_one(monkeypatch):
    import src.api.source_io as sio

    monkeypatch.setattr(sio, "_MAX_IMPORT_BYTES", 100)
    body = _Recorder(b"domain\n" + b"x" * 1000)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(sio.import_csv(UploadFile(body, filename="big.csv"), db=None))  # type: ignore[arg-type]
    assert exc.value.status_code == 413
    assert body.sizes and all(0 <= s <= 101 for s in body.sizes), body.sizes


def test_the_qualification_merge_reads_at_most_its_cap_plus_one_and_names_the_real_size(monkeypatch):
    import src.api.diagnostics.qualification_merge as qm
    import src.catalog.qualification_merge as core

    monkeypatch.setattr(core, "MAX_MEMBER_BYTES", 100)  # imported by the route when it runs
    body = _Recorder(b"{" + b" " * 1000 + b"}")
    out = qm.source_qualification_merge(
        files=[UploadFile(body, filename="export.json")], accept_newest=False, include_this_instance=False, db=None,  # type: ignore[arg-type]
    )
    assert out.status_code == 400
    payload = json.loads(out.body)
    assert payload["detail_vars"]["size"] == 1002 and payload["detail_vars"]["limit"] == 100, payload
    assert body.sizes and all(0 <= s <= 101 for s in body.sizes), body.sizes
