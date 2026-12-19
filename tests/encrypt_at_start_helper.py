"""Row 1021 (R1062): subprocess helper for "Encrypt at next start". Each phase is its own process (the request is read once per
process, at the first look). The LAST stdout line is a JSON verdict.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import sys

PASS = "pw-at-start-test"


def _emit(o: dict) -> None:
    print(json.dumps(o))


def _short_of_three_copies(monkey_free: bool) -> None:
    """Free space between two and three copies of the largest store (the offer's case), read by stat as the app does."""
    if not monkey_free:
        return
    import os

    from src.database import encrypt_tool

    def _size(path):
        try:
            return os.stat(path).st_size
        except OSError:
            return 0

    def _free(where):
        dbs = [os.path.join(where, n) for n in os.listdir(where) if n.endswith(".db")]
        return int(2.5 * max([_size(d) + _size(d + "-wal") for d in dbs] or [1]))

    encrypt_tool._disk_free = _free


def phase_request() -> None:
    """A plaintext store with rows; the offer; the request written (no secret in it)."""
    from fastapi.testclient import TestClient

    from src.api.action_token import ACTION_TOKEN_HEADER, token
    from src.api.main import app

    # row 1078: every state-changing route asks for this start's token (a subprocess does not get conftest's default header)
    with TestClient(app, base_url="http://localhost", headers={ACTION_TOKEN_HEADER: token()}) as c:
        c.post("/api/sources", json={"name": "probe source", "url": "https://example.org/feed", "source_type": "rss"})
        _short_of_three_copies(True)
        state = c.get("/api/system/lock-state").json()["state"]
        offer = c.get("/api/system/encrypt-at-next-start").json()
        no_consent = c.post("/api/system/encrypt-at-next-start", json={}).status_code
        asked = c.post("/api/system/encrypt-at-next-start", json={"consent": True})
        after = c.get("/api/system/lock-state").json()["state"]  # this session is never locked by its own request
        n = len(c.get("/api/sources").json() or [])
    from src.database import encrypt_at_start

    m = encrypt_at_start._marker()
    marker = m.read_text(encoding="utf-8") if m.exists() else None
    _emit({"state": state, "offer": offer, "no_consent": no_consent, "asked": asked.status_code, "state_after": after,
           "marker": marker, "sources": n})


def phase_encrypt() -> None:
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.api.unlock import main_db_path
    from src.database.connect import is_encrypted_file

    _short_of_three_copies(True)
    with TestClient(app, base_url="http://localhost") as c:
        st = c.get("/api/system/lock-state").json()
        gated = c.get("/api/sources").status_code
        root = c.get("/", follow_redirects=False)
        no_token = c.post("/api/system/encrypt-at-start",
                          json={"passphrase": PASS, "confirm": PASS, "consent": True}).status_code
        tok = c.get("/api/legal/action-token").json()["token"]
        hdr = {"X-OO-Action-Token": tok, "Origin": "http://localhost"}
        mismatch = c.post("/api/system/encrypt-at-start", json={"passphrase": PASS, "confirm": "x", "consent": True},
                          headers=hdr).status_code
        done = c.post("/api/system/encrypt-at-start", json={"passphrase": PASS, "confirm": PASS, "consent": True}, headers=hdr)
        after = c.get("/api/system/lock-state").json()["state"]
        sources = c.get("/api/sources")
    from src import sqlite_opens
    from src.database import encrypt_at_start

    body = done.json() if done.status_code == 200 else {"detail": done.text}
    rep = (body.get("reports") or {}).get("corpus") or {}
    _emit({"state": st["state"], "flag": st.get("encrypt_at_start"), "gated": gated,
           "root": root.status_code == 307 and "/unlock" in root.headers.get("location", ""), "no_token": no_token,
           "mismatch": mismatch, "done": done.status_code, "detail": body.get("detail"), "read_directly": rep.get("read_directly"),
           "after": after, "file_encrypted": is_encrypted_file(main_db_path()), "marker_left": encrypt_at_start._marker().exists(),
           "sources_status": sources.status_code, "sources": len(sources.json() or []) if sources.status_code == 200 else None,
           "refused_opens": sqlite_opens.REFUSED_COUNT})


def phase_no_room() -> None:
    """The answer refused for room before anything was made (not even two copies fit)."""
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.api.unlock import main_db_path
    from src.database import encrypt_at_start, encrypt_tool
    from src.database.connect import is_encrypted_file

    encrypt_tool._disk_free = lambda _where: 1
    with TestClient(app, base_url="http://localhost") as c:
        st = c.get("/api/system/lock-state").json()["state"]
        tok = c.get("/api/legal/action-token").json()["token"]
        hdr = {"X-OO-Action-Token": tok, "Origin": "http://localhost"}
        done = c.post("/api/system/encrypt-at-start", json={"passphrase": PASS, "confirm": PASS, "consent": True}, headers=hdr)
        after = c.get("/api/system/lock-state").json()["state"]
        sources = c.get("/api/sources").status_code
    _emit({"state": st, "done": done.status_code, "after": after, "sources_status": sources,
           "file_encrypted": is_encrypted_file(main_db_path()), "marker_left": encrypt_at_start._marker().exists()})


def phase_skip() -> None:
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.api.unlock import main_db_path
    from src.database.connect import is_encrypted_file

    with TestClient(app, base_url="http://localhost") as c:
        st = c.get("/api/system/lock-state").json()["state"]
        tok = c.get("/api/legal/action-token").json()["token"]
        hdr = {"X-OO-Action-Token": tok, "Origin": "http://localhost"}
        skip = c.post("/api/system/encrypt-at-start/skip", headers=hdr)
        after = c.get("/api/system/lock-state").json()["state"]
        sources = c.get("/api/sources").status_code
    from src.database import encrypt_at_start

    _emit({"state": st, "skip": skip.status_code, "after": after, "sources": sources,
           "file_encrypted": is_encrypted_file(main_db_path()), "marker_left": encrypt_at_start._marker().exists()})


def phase_refused_held(keep_request: bool = False) -> None:
    """R1062 as amended 2026-12-19: the answer meets a library another process holds open; refused at its quiet point.

    With ``keep_request`` the request cannot be removed (its removal fails): the app still opens unencrypted and the page is told
    that the next start asks again."""
    import subprocess

    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.api.unlock import main_db_path
    from src.database import encrypt_at_start
    from src.database.connect import is_encrypted_file

    _short_of_three_copies(True)
    if keep_request:
        encrypt_at_start.withdraw = lambda: False
    with TestClient(app, base_url="http://localhost") as c:
        st = c.get("/api/system/lock-state").json()["state"]
        holder = subprocess.Popen(
            [sys.executable, "-c", "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('select 1 from sqlite_master').fetchall();"
             " print('held', flush=True); sys.stdin.readline(); c.close()", str(main_db_path())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            assert holder.stdout.readline().strip() == "held"
            tok = c.get("/api/legal/action-token").json()["token"]
            hdr = {"X-OO-Action-Token": tok, "Origin": "http://localhost"}
            done = c.post("/api/system/encrypt-at-start", json={"passphrase": PASS, "confirm": PASS, "consent": True}, headers=hdr)
        finally:
            holder.communicate("\n", timeout=30)
        after = c.get("/api/system/lock-state").json()["state"]
        sources = c.get("/api/sources").status_code
    _emit({"state": st, "done": done.status_code, "detail": done.json().get("detail"), "after": after, "sources_status": sources,
           "file_encrypted": is_encrypted_file(main_db_path()), "marker_left": encrypt_at_start._marker().exists()})


if __name__ == "__main__":
    {"request": phase_request, "encrypt": phase_encrypt, "no_room": phase_no_room, "skip": phase_skip,
     "refused_held": phase_refused_held, "refused_held_kept": lambda: phase_refused_held(keep_request=True)}[sys.argv[1]]()
