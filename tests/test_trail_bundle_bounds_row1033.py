"""Row 1033: the trail-bundle verifier bounds what it inflates and what it reads.

A ZIP of a few hundred KiB can claim gigabytes once inflated, a manifest can list one file twice so it is checked once and
counted twice, and the verify endpoint read the whole request body into memory before it compared it with its 256 MiB cap.
Each bound is checked here with crafted archives; the honest round trip stays covered by tests/test_claim_trail_bundle.py.
"""

from __future__ import annotations

import hashlib
import io
import json
import warnings
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.analytics import claim_bundle as cb
from src.api import claims


def _bundle(members: dict[str, bytes], *, listed: list[dict] | None = None, extra_entries: list[tuple[str, bytes]] = ()) -> bytes:
    """A ZIP shaped like a trail bundle (unsigned: these tests stop before the signature or check other codes)."""
    if listed is None:
        listed = [{"name": n, "sha256": hashlib.sha256(b).hexdigest()} for n, b in members.items()]
    manifest = {"schema": cb.SCHEMA, "members": listed, "merkle_root": ""}
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns on a duplicate name, which one test writes on purpose
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(cb.MANIFEST, json.dumps(manifest))
            zf.writestr(cb.SIGNATURE, json.dumps({"identity": {}, "signature": {}}))
            for name, body in members.items():
                zf.writestr(name, body)
            for name, body in extra_entries:
                zf.writestr(name, body)
    return buf.getvalue()


def _codes(res: dict) -> list[str]:
    return [p["code"] for p in res["problems"]]


def test_a_member_past_its_bound_is_refused_before_it_is_read(monkeypatch):
    monkeypatch.setattr(cb, "MAX_MEMBER_INFLATED", 1024 * 1024)
    opened: list[str] = []
    real_open = zipfile.ZipFile.open

    def spy(self, name, *a, **kw):
        opened.append(name if isinstance(name, str) else name.filename)
        return real_open(self, name, *a, **kw)

    data = _bundle({"articles/1.json": b"\0" * (2 * 1024 * 1024)})
    assert len(data) < 64 * 1024  # a small file that inflates past the bound
    monkeypatch.setattr(zipfile.ZipFile, "open", spy)
    res = cb.verify_trail_bundle(data)
    assert res["verified"] is False and _codes(res) == ["too_large"]
    assert res["problems"][0]["member"] == "articles/1.json"
    assert opened == []  # refused on the declared size, nothing inflated


def test_the_manifest_has_its_own_smaller_bound(monkeypatch):
    monkeypatch.setattr(cb, "MAX_JSON_INFLATED", 64)
    res = cb.verify_trail_bundle(_bundle({"a.json": b"{}"}))
    assert _codes(res) == ["too_large"] and res["problems"][0]["member"] == cb.MANIFEST


def test_the_files_together_are_bounded(monkeypatch):
    monkeypatch.setattr(cb, "MAX_TOTAL_INFLATED", 3 * 1024)
    res = cb.verify_trail_bundle(_bundle({f"a{i}.json": b"x" * 1024 for i in range(4)}))
    assert _codes(res) == ["too_large_total"]


def test_the_read_stops_at_its_bound_whatever_the_archive_declared():
    """The second layer: the bounded reader stops at the cap and at the shared budget even if the declared size let it in."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big", b"y" * (3 * 1024 * 1024))
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        with pytest.raises(cb._TooLarge):
            cb._read_bounded(zf, "big", 2 * 1024 * 1024, [10**9], None)
        with pytest.raises(cb._TooLarge):
            cb._read_bounded(zf, "big", 10**9, [1024 * 1024], hashlib.sha256())
        budget = [10**9]
        digest = hashlib.sha256()
        assert cb._read_bounded(zf, "big", 10**9, budget, digest) == b""  # hashed, not kept
        assert digest.hexdigest() == hashlib.sha256(b"y" * (3 * 1024 * 1024)).hexdigest()
        assert budget[0] == 10**9 - 3 * 1024 * 1024


def test_a_member_listed_twice_is_refused():
    body = b'{"id": 1}'
    entry = {"name": "articles/1.json", "sha256": hashlib.sha256(body).hexdigest()}
    res = cb.verify_trail_bundle(_bundle({"articles/1.json": body}, listed=[entry, dict(entry)]))
    assert _codes(res) == ["listed_twice"] and res["problems"][0]["member"] == "articles/1.json"


def test_an_archive_that_holds_one_name_twice_is_refused():
    res = cb.verify_trail_bundle(_bundle({"articles/1.json": b"{}"}, extra_entries=[("articles/1.json", b"[]")]))
    assert _codes(res) == ["duplicate_entry"] and res["problems"][0]["member"] == "articles/1.json"


@pytest.mark.parametrize("listed", [["a.json"], [{"name": 3}], [{"sha256": "x"}], {"a": 1}, "abc"])
def test_a_malformed_member_list_is_a_plain_refusal_not_a_crash(listed):
    res = cb.verify_trail_bundle(_bundle({"a.json": b"{}"}, listed=listed))
    assert _codes(res) == ["unreadable_manifest"]


def test_every_new_code_has_a_line_for_the_command_line_and_the_page():
    js = (Path(__file__).resolve().parents[1] / "src/static/app-claim.js").read_text(encoding="utf-8")
    for code in ("too_large", "too_large_total", "listed_twice", "duplicate_entry", "member_unreadable", "too_many_files"):
        assert code in cb._ISSUE_LINES
        assert f"{code}: (t, tf, p)" in js, code


def test_an_archive_listing_more_files_than_any_bundle_is_refused_before_it_is_parsed(monkeypatch):
    """The security reads' case: a few MB listing a million empty entries filled memory in the ZIP reader itself."""
    built: list[int] = []
    real = zipfile.ZipFile.__init__

    def spy(self, *a, **kw):
        built.append(1)
        return real(self, *a, **kw)

    data = _bundle({f"e{i}": b"" for i in range(cb.MAX_ENTRIES + 5)})
    monkeypatch.setattr(zipfile.ZipFile, "__init__", spy)
    res = cb.verify_trail_bundle(data)
    assert _codes(res) == ["too_many_files"] and built == []


def test_an_honest_bundle_with_an_archive_comment_passes_the_directory_check():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.json", b"{}")
        zf.comment = b"an archive comment, as some tools add"
    assert cb._directory_too_large(buf.getvalue()) is False
    assert cb._directory_too_large(_bundle({f"e{i}": b"{}" for i in range(250)})) is False


def test_an_archive_in_zip64_form_is_refused_before_it_is_parsed():
    import struct

    data = _bundle({"a.json": b"{}"})
    eocd = len(data) - 22
    locator = b"PK\x06\x07" + struct.pack("<IQI", 0, 0, 1)  # placed just before the end record, as the reader looks for it
    forged = data[:eocd] + locator + data[eocd:]
    assert cb._directory_too_large(forged) is True
    assert _codes(cb.verify_trail_bundle(forged)) == ["too_many_files"]


def test_a_signature_inside_the_end_record_does_not_hide_its_counts():
    """The reader takes the record in the last 22 bytes first; a signature inside that record's own fields must not
    make the check look elsewhere and miss the count."""
    import struct

    data = bytearray(_bundle({"a.json": b"{}"}))
    eocd = len(data) - 22
    # total entries 60000 and a directory size whose bytes spell the signature
    data[eocd + 10:eocd + 12] = struct.pack("<H", 60000)
    data[eocd + 12:eocd + 16] = b"PK\x05\x06"
    assert cb._directory_too_large(bytes(data)) is True


def test_a_directory_whose_end_record_understates_it_is_still_refused(monkeypatch):
    monkeypatch.setattr(cb, "_directory_too_large", lambda data: False)
    res = cb.verify_trail_bundle(_bundle({f"e{i}": b"" for i in range(cb.MAX_ENTRIES + 5)}))
    assert _codes(res) == ["too_many_files"]


def _corrupt_deflate(name: str) -> bytes:
    data = bytearray(_bundle({"a.json": b"{" + b"x" * 5000 + b"}"}))
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
        info = zf.getinfo(name)
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    data[start:start + 4] = b"\xff\xff\xff\xff"  # an invalid deflate block
    return bytes(data)


def test_a_broken_compressed_stream_is_a_refusal_not_a_crash():
    assert "member_unreadable" in _codes(cb.verify_trail_bundle(_corrupt_deflate("a.json")))


def test_a_broken_manifest_stream_is_a_refusal_not_a_crash():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(cb.MANIFEST, json.dumps({"schema": cb.SCHEMA, "members": [], "pad": "x" * 5000}))
        zf.writestr(cb.SIGNATURE, "{}")
    data = bytearray(buf.getvalue())
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
        info = zf.getinfo(cb.MANIFEST)
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    data[start:start + 4] = b"\xff\xff\xff\xff"
    assert _codes(cb.verify_trail_bundle(bytes(data))) == ["unreadable_manifest"]


@pytest.mark.parametrize("sig", [{"signature": [1]}, {"signature": "x"}, {"signature": {"algorithm": "ed25519", "ed25519": [1]}},
                                 {"identity": {"ed25519_pub": 5}, "signature": {}}])
def test_a_signature_of_the_wrong_shape_is_a_refusal_not_a_crash(sig):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(cb.MANIFEST, json.dumps({"schema": cb.SCHEMA, "members": [], "merkle_root": ""}))
        zf.writestr(cb.SIGNATURE, json.dumps(sig))
    res = cb.verify_trail_bundle(buf.getvalue())
    assert res["verified"] is False and "signature" in _codes(res)


def test_text_that_cannot_be_written_as_utf8_is_a_refusal_not_a_crash():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(cb.MANIFEST, '{"schema": "\\ud800", "members": []}')
        zf.writestr(cb.SIGNATURE, "{}")
    res = cb.verify_trail_bundle(buf.getvalue())
    assert res["verified"] is False


def _verify_client(monkeypatch, cap: int) -> TestClient:
    monkeypatch.setattr(claims, "MAX_VERIFY_BYTES", cap)
    app = FastAPI()
    app.include_router(claims.router)
    return TestClient(app)


def test_the_endpoint_refuses_a_declared_length_past_the_cap(monkeypatch):
    c = _verify_client(monkeypatch, 1000)
    r = c.post("/api/claims/trail-bundle/verify", content=b"z" * 1001, headers={"content-type": "application/zip"})
    assert r.status_code == 413


def test_the_endpoint_stops_reading_a_stream_at_the_cap(monkeypatch):
    """No Content-Length (a chunked upload): the read stops at the chunk that crosses the cap and the rest is never received.
    Driven at the ASGI level, because the test client gathers a body before it sends it."""
    import asyncio

    monkeypatch.setattr(claims, "MAX_VERIFY_BYTES", 1000)
    app = FastAPI()
    app.include_router(claims.router)
    received: list[int] = []
    sent: list[dict] = []

    async def receive():
        received.append(1)
        return {"type": "http.request", "body": b"z" * 400, "more_body": len(received) < 50}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/api/claims/trail-bundle/verify", "raw_path": b"/api/claims/trail-bundle/verify", "query_string": b"",
        "headers": [(b"host", b"127.0.0.1"), (b"content-type", b"application/zip"), (b"transfer-encoding", b"chunked")],
        "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80), "root_path": "",
    }
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 413
    assert len(received) == 3  # 400 + 400 + 400 crosses 1000 at the third chunk; 47 never pulled


def test_the_endpoint_still_reads_a_body_under_the_cap(monkeypatch):
    c = _verify_client(monkeypatch, 1000)
    r = c.post("/api/claims/trail-bundle/verify", content=b"not a zip", headers={"content-type": "application/zip"})
    assert r.status_code == 200 and r.json()["verified"] is False
