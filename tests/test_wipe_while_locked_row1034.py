"""Row 1034 (R1026, R1032): a locked app can still be wiped without its passphrase, and only from the app's own page.

The three wipe actions (declining the legal documents, the panic wipe, the uninstall) answer while an encrypted store is locked,
behind one guard: the request must carry an Origin that names this server AND the per-start token
(``src.api.action_token``), whether the store is locked or not. A client that sends no Origin, or no token, is refused before the
body is read. A wrong passphrase typed first changes nothing. Each action, run against a real locked encrypted store in a child
process (so nothing here latches or closes this process's own state), completes and leaves no data or key file behind. The
uninstall's watcher is the real one, run on the plan the request made; the app folder is a stand-in, never this checkout.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.api import action_token
from src.api.unlock import allowed_while_locked
from src.database.connect import have_driver
from tests._app_install import mark_app_install
from tests.js_source_helper import function_body, function_source
from tests.node_program import node_file

_ROOT = Path(__file__).resolve().parents[1]
_HERE = "http://127.0.0.1:8000"


# ----------------------------------------------------------------------------------------------- the gate itself


@pytest.mark.parametrize("state", ["locked", "fresh"])
def test_only_the_wipe_routes_join_the_locked_allowlist_and_only_as_exact_paths(state):
    assert allowed_while_locked("/api/safety/panic", state)
    assert allowed_while_locked("/api/safety/uninstall", state)
    assert allowed_while_locked("/api/safety/secure-erase", state)  # row 1627: the overwrite that follows a wipe
    for other in ("/api/safety/uninstall/plan", "/api/safety/secure-erase/", "/api/safety/secure-eraseX", "/api/safety/settings",
                  "/api/safety/panicX", "/api/safety/uninstall/", "/api/safety/backup/encrypted"):
        assert not allowed_while_locked(other, state), other


def test_the_token_never_goes_in_a_url_a_log_or_a_bundle():
    """R1032 (4): nothing but the token module and the two answers that hand it to the app's pages reads it."""
    readers = []
    for p in (_ROOT / "src").rglob("*.py"):
        text = p.read_text(encoding="utf-8", errors="replace")
        if p.name != "action_token.py" and re.search(r"from src\.api\.action_token import[^\n]*\btoken\b|action_token\.(_TOKEN|token)\b", text):
            readers.append(p.relative_to(_ROOT).as_posix())
    assert readers == ["src/api/legal.py"], readers
    legal = (_ROOT / "src/api/legal.py").read_text(encoding="utf-8")
    assert len(re.findall(r"(?<![\w.])token\(\)", legal)) == 2  # GET /api/legal/action-token and the documents payload, nothing else
    for js in ("src/static/unlock.js", "src/static/app-backup.js"):
        text = (_ROOT / js).read_text(encoding="utf-8")
        assert "X-OO-Action-Token" in text
        assert not re.search(r"[?&]token=|action-token\?|localStorage\.setItem\([^)]*[Tt]oken|console\.\w+\([^)]*[Tt]oken", text), js
    assert action_token.ACTION_TOKEN_HEADER == "X-OO-Action-Token"


# --------------------------------------------------------------------------------------- the real locked store

_CHILD = r"""
import json, os, sys
from pathlib import Path
data = Path(os.environ["OO_DATA_DIR"])
from src.database.connect import connect
db = data / "open_omniscience.db"
con = connect(db, key="the-right-passphrase-Wm3#", create_encrypted=True)
con.execute("CREATE TABLE t(x)")
con.executemany("INSERT INTO t VALUES (?)", [("secret-row" * 40,)] * 200)
con.commit(); con.close()
action, wrong_first = sys.argv[1], sys.argv[2] == "1"
captured = {}
import src.safety.uninstall as U
real = U.request_uninstall
def stub(**kw):
    kw.pop("src_dir", None)
    return real(src_dir=Path(os.environ["FAKE_APP"]), _spawn=lambda plan, pid: captured.update(plan=plan),
                _arm_shutdown=lambda: None, **kw)
U.request_uninstall = stub
from fastapi.testclient import TestClient
from src.api.main import app
out = {}
with TestClient(app, base_url="http://127.0.0.1:8000") as c:
    out["state"] = c.get("/api/system/lock-state").json().get("state")
    tok = c.get("/api/legal/action-token").json()["token"]
    if wrong_first:  # row 1078: with the token, so the wrong passphrase really reaches the unlock route
        w = c.post("/api/system/unlock", json={"passphrase": "not-it"}, headers={"Origin": "http://127.0.0.1:8000", "X-OO-Action-Token": tok})
        out["wrong"] = w.status_code
        out["wrong_reached_route"] = w.headers.get("X-OO-Action-Token-Refused") is None
    here = {"Origin": "http://127.0.0.1:8000"}
    path, body = {"panic": ("/api/safety/panic", {"confirm": True}),
                  "uninstall": ("/api/safety/uninstall", {"confirm": True, "mode": "secure"}),
                  "decline": ("/api/legal/decline", {"confirm": True, "word": "UNINSTALL"})}[action]
    r = c.post(path, json=body, headers={"X-OO-Action-Token": tok})
    out["no_origin"] = r.status_code
    out["no_origin_layer"] = "route" if r.headers.get("X-OO-Action-Token-Refused") is None else "middleware"
    out["no_origin_detail"] = r.json().get("detail")
    r = c.post(path, json=body, headers=here)
    out["no_token"] = r.status_code
    out["no_token_layer"] = "middleware" if r.headers.get("X-OO-Action-Token-Refused") == "1" else "route"
    out["foreign"] = c.post(path, json=body, headers={"Origin": "http://127.0.0.1:9999", "X-OO-Action-Token": tok}).status_code
    out["no_confirm"] = c.post(path, json={**body, "confirm": False}, headers={**here, "X-OO-Action-Token": tok}).status_code
    out["db_after_refusals"] = db.exists()
    r = c.post(path, json=body, headers={**here, "X-OO-Action-Token": tok})
    out["status"] = r.status_code
    out["report"] = r.json()
    if action == "panic":  # row 1627: the overwrite after it, through the real gate; nothing of this computer's disk is filled
        import src.safety.crypto_erase as ce
        ce._fill_free_space, ce._HELD_WAIT_S = (lambda path, cap: 7), 0.0
        out["gate_after"] = c.get("/api/safety/settings").status_code
        r = c.post("/api/safety/secure-erase", json={"confirm": True, "passes": 3}, headers={**here, "X-OO-Action-Token": tok})
        out["overwrite"] = [r.status_code, r.json()]
out["plan"] = captured.get("plan")
print("RESULT " + json.dumps(out, default=str))
"""


def _env(tmp_path: Path, data: Path, app: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OO_", "DATABASE_URL"))}
    env["OO_AUDIT_DIR"] = str(tmp_path / "oo-logs")  # row 1238: the child's log folder, never the real one its wipe would erase
    env["OO_AUDIT_EARLIER_DIR"] = env["OO_AUDIT_DIR"]  # and the install folder\'s own, never reached either
    env.update({"OO_DATA_DIR": str(data), "OO_NO_SCHEDULER": "1", "OO_AUTOSEED": "0", "OO_LLM_AUTOSTART": "0",
                "OO_STORAGE_GUARD": "0", "PYTHONPATH": os.getcwd(), "HOME": str(tmp_path / "home"), "FAKE_APP": str(app)})
    return env


def _run(tmp_path: Path, action: str, wrong_first: bool) -> tuple[dict, Path]:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "home").mkdir()
    app = tmp_path / "app"
    (app / ".venv").mkdir(parents=True)
    (app / "keepme.txt").write_text("x", encoding="utf-8")
    mark_app_install(app)  # row 1288: the venv goes only from the app's own install folder
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    run = subprocess.run([sys.executable, str(script), action, "1" if wrong_first else "0"], env=_env(tmp_path, data, app),
                         capture_output=True, text=True, timeout=300, cwd=os.getcwd())
    line = next((ln for ln in run.stdout.splitlines() if ln.startswith("RESULT ")), None)
    assert line is not None, run.stdout[-3000:] + run.stderr[-3000:]
    return json.loads(line.removeprefix("RESULT ")), data


def _run_watcher(tmp_path: Path, plan: dict) -> None:
    import src.safety.uninstall as U
    from tests._watcher_script import watcher_file

    plan = {k: v for k, v in plan.items() if k != "confirm_on_its_own"}
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    subprocess.run([sys.executable, watcher_file(U._WATCHER_SRC), str(dead.pid)], input=(json.dumps(plan) + "\n").encode("utf-8"),
                   timeout=120, check=True, cwd=str(tmp_path))


def _nothing_left(data: Path) -> list[str]:
    if not data.exists():
        return []
    return sorted(p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file())


@pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
@pytest.mark.parametrize("action", ["panic", "uninstall", "decline"])
@pytest.mark.parametrize("wrong_first", [False, True], ids=["", "after-a-wrong-passphrase"])
def test_each_wipe_runs_from_a_locked_encrypted_store_and_leaves_nothing(tmp_path, action, wrong_first):
    out, data = _run(tmp_path, action, wrong_first)
    assert out["state"] == "locked", out
    if wrong_first:
        assert out["wrong"] in (400, 401, 403) and out["wrong_reached_route"], out
    # refused before anything: no Origin, no token, another origin; the confirmation still required with both
    assert (out["no_origin"], out["no_token"], out["foreign"]) == (403, 403, 403), out
    # row 1078: the missing token is refused by the every-route check; the missing Origin by the wipe route's own stricter rule (row 1034)
    assert (out["no_origin_layer"], out["no_token_layer"]) == ("route", "middleware"), out
    assert out["no_origin_detail"] == action_token.REFUSED, out  # the wipe route's own words (row 1034), not the Origin middleware's
    assert out["no_confirm"] == 400, out
    assert out["db_after_refusals"] is True
    assert out["status"] == 200, out
    rep = out["report"]
    if action == "panic":
        # The same erase and verdict rules as unlocked (R815/R819): with no key opened in this process and no record of this
        # installation, the store is NOT called encrypted (no evidence), it is overwritten as one that may be plaintext, and the
        # limit says the erase cannot promise it is unreadable. Never "not encrypted" either: nothing showed that.
        assert rep.get("corpus_encryption") in ("encrypted", "unknown"), rep
        if rep["corpus_encryption"] == "unknown":
            assert rep["encrypted_corpus"] is not True
            assert "cannot promise" in rep["limit"], rep["limit"]
            assert (rep.get("plaintext_store") or {}).get("state") in ("overwritten", "first_page"), rep
        assert rep.get("drive_key_in_memory") is not True
        # Row 1627: the app is still locked after the wipe (an ordinary route answers 503), and the overwrite answers all the same.
        assert out["gate_after"] == 503, out
        assert out["overwrite"][0] == 200 and out["overwrite"][1]["bytes_written"] == 21, out["overwrite"]
    else:
        assert rep.get("scheduled") is True and rep.get("data_kept") is False, rep
        assert out["plan"] and out["plan"].get("wipe_data_dir"), out
        _run_watcher(tmp_path, out["plan"])
        assert not (tmp_path / "app" / ".venv").exists()
    assert _nothing_left(data) == [], _nothing_left(data)


# ------------------------------------------------------------------------------------- the pages that send it


def test_the_lock_screen_offers_both_wipes_with_the_apps_own_confirmations():
    html = (_ROOT / "src/static/unlock.html").read_text(encoding="utf-8")
    view = html[html.index('<div id="view-unlock"'):html.index('<div id="view-create"')]
    assert 'id="lw-panic"' in view and 'id="lw-uninstall"' in view and 'id="lw-mode"' in view
    assert 'id="lock-wipe"' in view and 'class="hidden"' not in view[view.index('id="lock-wipe"') - 40:view.index('id="lock-wipe"')]
    js = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    backup = (_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    for sentence in (
        "PANIC WIPE: irreversibly delete the corpus, the keys and the app’s logs on this machine, and the searches this page kept in the browser?",
        "This cannot be undone. Type-confirm follows.",
        "To confirm, type WIPE in capitals:",
        "UNINSTALL: remove the desktop launchers and the virtualenv if it is the app's own, then stop the server.",
        "To confirm, type UNINSTALL in capitals:",
        "Also WIPE your data and keys — IRREVERSIBLE.",
    ):
        assert sentence in js and sentence in backup, sentence
    assert '!== "WIPE"' in js and "!== want" in js
    # the "crypto-erased" pill and the key-data sentence come only from the app's own clean verdict (_eraseClean)
    lines_fn = function_source(js, "_lockPanicLines")
    assert 'clean ? "crypto-erased"' in lines_fn and 'if (clean) lines.push(t("The key data of the encrypted library was overwritten' in lines_fn
    lock_part = function_source(js, "lockPanic")
    assert "_lockOffer(box, r);" in lock_part  # row 1627: the overwrite is offered under the report
    assert "crypto-erased" not in lock_part and "key data" not in lock_part
    unin = function_source(js, "lockUninstall")
    assert "The exact folders cannot be listed while the app is locked." in unin


# every report field the app's own panel reads to call an erase clean; the lock screen must read each one too
_CLEAN_FIELDS = (
    "other_holder", "unlisted_folders", "partially_overwritten", "not_overwritten", "folder_back", "folder_kept_foreign",
    "scope", "removed", "drive_absent", "drive_lost", "not_removed", "keys_link", "keys_left", "shaped_left", "hf_token_left", "separate_stores",
    "linked_files", "encrypted_corpus", "corpus_encryption", "at_rest_record", "copies_partially_overwritten",
    "copies_not_overwritten", "corpus_segments",
)


def test_the_lock_screen_reads_every_field_the_app_reads_to_call_an_erase_clean():
    js = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    backup = (_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    mine = function_source(js, "_eraseClean")
    theirs = function_body(backup, "panicWipe")  # the app's own panel: its `clean` verdict is built from these fields
    for field in _CLEAN_FIELDS:
        assert f"r.{field}" in theirs, ("the app no longer reads", field)
        assert f"r.{field}" in mine, ("the lock screen does not read", field)


_CLEAN = {
    "other_holder": "none", "unlisted_folders": 0, "partially_overwritten": 0, "not_overwritten": 0, "scope": "data-folder",
    "removed": True, "encrypted_corpus": True, "corpus_encryption": "encrypted", "at_rest_record": "removed",
    "files_seen": 3, "files_wiped": 3,
}


def _lines_for(report: dict) -> list:
    js = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    body = function_source(js, "_eraseClean") + "\n" + function_source(js, "_lockPanicLines")
    prog = (
        "const t = (s) => s;\n"
        "const tfl = (s, v) => s.replace(/\\{(\\w+)\\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);\n"
        + body + "\nprocess.stdout.write(JSON.stringify(_lockPanicLines(JSON.parse(process.argv[1]))));\n"
    )
    out = subprocess.run(["node", node_file(prog), json.dumps(report)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
    return json.loads(out.stdout)


_NEW_INSTALL = "The wipe ran. Open the app again: it starts as a new install."
_KEY_DATA = "The key data of the encrypted library was overwritten"
_NOT_ALL = "Not everything could be confirmed erased: some data or key material may remain on this computer."


@pytest.mark.skipif(not __import__("shutil").which("node"), reason="node is not installed")
def test_a_clean_report_reads_as_the_app_says_it():
    lines = _lines_for(_CLEAN)
    assert lines[0] == "crypto-erased" and _NEW_INSTALL in lines and _NOT_ALL not in lines


@pytest.mark.skipif(not __import__("shutil").which("node"), reason="node is not installed")
@pytest.mark.parametrize("change", [
    {"drive_absent": True},
    {"folder_back": True},
    {"other_holder": "unknown"},
    {"other_holder": "held"},
    {"encrypted_corpus": None, "corpus_encryption": "unknown"},
    {"corpus_encryption": "encrypted_key_left"},
    {"at_rest_record": "left"},
    {"keys_left": 1},
    {"removed": False},
    {"corpus_segments": {"left": 1}},
    {"corpus_segments": {"corpus": "not_overwritten"}},
    {"unlisted_folders": 1},
    {"partially_overwritten": 1},
    {"not_overwritten": 1},
    {"keys_link": True},
    {"not_removed": ["x"]},
    {"shaped_left": {"models": 2}},
    {"hf_token_left": ["token"]},
    {"linked_files": {"left": 1}},
    {"linked_files": {"refused": 1}},
    {"linked_files": {"keys": 1}},
    {"drive_lost": True},
    {"copies_partially_overwritten": {"backups": 1}},
    {"copies_not_overwritten": {"backups": 1}},
])
def test_a_report_short_of_clean_never_says_crypto_erased_or_new_install(change):
    lines = _lines_for({**_CLEAN, **change})
    assert lines[0] != "crypto-erased" and _NEW_INSTALL not in lines and _NOT_ALL in lines
    assert not any(_KEY_DATA in line for line in lines) and any(_KEY_DATA in line for line in _lines_for(_CLEAN))


def test_the_lock_screen_clears_the_same_page_storage_as_the_app():
    js = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    backup = (_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    mine = re.search(r"const _PAGE_KEYS = (\[[^\]]*\])", js).group(1)
    theirs = re.search(r"function _wipePageStorage\(\) \{\s*const keys = (\[[^\]]*\])", backup).group(1)
    assert json.loads(mine.replace("\n", " ")) == json.loads(theirs.replace("\n", " "))


def test_the_new_lock_screen_sentences_ship_in_every_locale():
    keys = (
        "Wipe without unlocking",
        "A locked app can still be wiped without its passphrase: anyone at this computer can do it, which is what a panic wipe is for. Each asks for the same confirmation as inside the app.",
        "The wipe ran. Open the app again: it starts as a new install.",
        "A backup needs the passphrase: unlock first, then use Uninstall in Settings.",
        "This action is accepted only from the app's own page; reload the page and try again.",
        _NOT_ALL,
        "The free disk space has not been overwritten.",
        "Triple pass (recommended)",
        "The exact folders cannot be listed while the app is locked.",
    )
    for f in sorted((_ROOT / "src/static/locales").glob("*.json")):
        data = json.loads(f.read_text(encoding="utf-8"))
        for k in keys:
            assert data.get(k), (f.name, k)


# ------------------------------------------------------------------ row 1627: the free-space overwrite, offered after the wipe

def _offer(report: dict, answer: dict) -> dict:
    """The lock screen's offer drawn on a small stand-in for the page; the three-pass button pressed; what the page then shows and sent."""
    js = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    prog = """
const t = (s) => s, tfl = (s, v) => s.replace(/\\{(\\w+)\\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
function el(tag) {
  const e = { tag, textContent: "", children: [], parent: null, on: {}, disabled: false,
    appendChild(c) { c.parent = e; e.children.push(c); return c; }, addEventListener(n, f) { e.on[n] = f; },
    remove() { if (e.parent) e.parent.children = e.parent.children.filter((c) => c !== e); },
    querySelectorAll(x) { return e.children.filter((c) => c.tag === x); } };
  return e;
}
const document = { createElement: el }, sent = [], confirm = () => true;
const _actionHeaders = async () => ({ "X-OO-Action-Token": "tok" });
const post = async (url, body, headers) => { sent.push([url, body, headers]); return JSON.parse(process.argv[2]); };
""" + function_source(js, "_lockOffer") + "\nasync " + function_source(js, "ooOverwriteAnswer").removeprefix("async ") + "\nasync " + function_source(js, "_lockScrub").removeprefix("async ") + """
(async () => {
  const box = el("div"), text = (e) => e.children.length ? e.children.map(text).join("\\n") : e.textContent;
  _lockOffer(box, JSON.parse(process.argv[1]));
  const before = text(box), row = box.children.find((c) => c.tag === "div");
  if (row) {
    row.children[1].on.click({ isTrusted: false });
    if (sent.length) throw new Error("a click no person made started the overwrite");
    row.children[1].on.click({ isTrusted: true });
    for (let i = 0; i < 20; i++) await null;
  }
  process.stdout.write(JSON.stringify({ before, after: text(box), sent }));
})();
"""
    out = subprocess.run(["node", node_file(prog), json.dumps(report), json.dumps(answer)], capture_output=True, text=True, timeout=60, check=True)
    return json.loads(out.stdout)


_NOT_YET = "The free disk space has not been overwritten."
_STEP = "The step against this is to overwrite the free disk space now. Three passes are recommended"
_DONE = {"passes": 3, "bytes_written": 5, "limit": "the limit", "scrub_not_done": None, "files_still_open": 0, "scrub_folder_left": None}
node_only = pytest.mark.skipif(not __import__("shutil").which("node"), reason="node is not installed")


@node_only
def test_the_lock_screen_offers_the_overwrite_and_says_whether_it_ran():
    got = _offer(_CLEAN, _DONE)
    assert _NOT_YET in got["before"] and _STEP in got["before"] and "Triple pass (recommended)" in got["before"]
    assert [x[1] for x in got["sent"]] == [{"confirm": True, "result": True}, {"confirm": True, "passes": 3}], "the first asks, and starts nothing"
    assert all((url, headers) == ("/api/safety/secure-erase", {"X-OO-Action-Token": "tok"}) for url, _body, headers in got["sent"])
    assert _NOT_YET not in got["after"] and "Full overwrite complete. Restart the app. the limit" in got["after"]


@node_only
def test_an_overwrite_that_did_not_run_is_said_and_never_called_complete():
    got = _offer(_CLEAN, {**_DONE, "scrub_not_done": "nothing_written"})
    assert _NOT_YET in got["after"] and "nothing could be written" in got["after"] and "complete" not in got["after"]


@node_only
def test_files_the_app_still_held_open_are_said_beside_the_result():
    got = _offer(_CLEAN, {**_DONE, "files_still_open": 2})
    assert "The app still had some erased files open" in got["after"]


@node_only
@pytest.mark.parametrize("gone", ["drive_absent", "drive_lost"])
def test_no_overwrite_is_offered_for_a_drive_that_is_not_there(gone):
    assert _offer({**_CLEAN, gone: True}, _DONE) == {"before": "", "after": "", "sent": []}


@node_only
@pytest.mark.parametrize("state", [False, None])
def test_a_store_not_known_to_be_encrypted_is_not_offered_the_passphrase_sentence(state):
    got = _offer({**_CLEAN, "encrypted_corpus": state}, _DONE)
    assert _STEP not in got["before"] and "a full disk-overwrite is recommended before you stop." in got["before"]


_OLD_PLAINTEXT = "Plaintext left on the disk from before the corpus was encrypted in place is not covered by this"


@node_only
def test_the_offer_says_what_is_left_from_before_an_encryption_in_place():
    assert _OLD_PLAINTEXT in _offer(_CLEAN, _DONE)["before"]
    assert _OLD_PLAINTEXT not in _offer({**_CLEAN, "encrypted_corpus": False}, _DONE)["before"]


@node_only
@pytest.mark.parametrize("clean", [True, False])
def test_the_app_page_says_what_the_passphrase_still_opens_whether_the_erase_was_clean_or_not(clean):
    wipe = function_body((_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8"), "panicWipe")
    rec = re.search(r"const rec = \(\) => (.*?;)\n", wipe, re.S).group(1)
    prog = f"const t = (s) => s, r = {{ encrypted_corpus: true }}, plaintext = false, clean = {json.dumps(clean)};\nprocess.stdout.write(String({rec.rstrip(';')}));"
    said = subprocess.run(["node", node_file(prog)], capture_output=True, text=True, timeout=60, check=True).stdout
    assert _STEP in said and _OLD_PLAINTEXT in said


@node_only
def test_a_pass_that_wrote_nothing_and_a_library_elsewhere_are_said():
    got = _offer(_CLEAN, {**_DONE, "passes": 2, "library_elsewhere": True})
    assert "Passes that wrote something: 2 of 3." in got["after"] and "The library file was on another drive" in got["after"]
    assert "Passes that wrote" not in _offer(_CLEAN, _DONE)["after"]


@node_only
@pytest.mark.parametrize("page", ["unlock.js", "app-backup.js"])
def test_an_answer_that_is_cut_off_is_asked_for_until_there_is_one(page):
    """A browser gives up on an answer after some minutes; the overwrite goes on for hours."""
    js = (_ROOT / "src/static" / page).read_text(encoding="utf-8")
    prog = "const setTimeout = (f) => f();\nasync " + function_source(js, "ooOverwriteAnswer").removeprefix("async ") + """
(async () => {
  const asked = [], cut = new TypeError("network"), refused = Object.assign(new Error("409"), { status: 409 });
  // "earlier": the request never reached the server, so the answer there is an earlier overwrite's and never this one's.
  const ask = (answers) => async (body) => { asked.push(body); const a = answers.shift(); if (a instanceof Error) throw a; return a; };
  const said = [];
  const none = { running: false, run: 0, result: null }, earlier = { running: false, run: 1, result: { passes: 1 } }, on = { running: true, run: 1, result: null };
  said.push(await ooOverwriteAnswer(ask([none, { passes: 3 }]), 3));
  said.push(await ooOverwriteAnswer(ask([none, cut, on, cut, on, { running: false, run: 1, result: { passes: 2 } }]), 3));
  for (const a of [[none, refused], [none, cut, { running: false, run: 1, result: null }], [earlier, cut, earlier], [none, cut, ...Array(13).fill(cut)]]) said.push(await ooOverwriteAnswer(ask(a), 3).catch((e) => e.message));
  process.stdout.write(JSON.stringify([said, asked.length]));
})();
"""
    out = subprocess.run(["node", node_file(prog)], capture_output=True, text=True, timeout=60, check=True).stdout
    assert json.loads(out) == [[{"passes": 3}, {"passes": 2}, "409", "network", "network", "network"], 31]


@node_only
def test_a_refusal_on_the_lock_screen_is_said_in_the_readers_language():
    js = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    prog = """const el = {}, $ = () => el, t = (s) => "[" + s + "]", tfl = (k, v) => k.replace("{error}", v.error);
""" + function_source(js, "_lockWipeFailed") + """
const say = (e) => { _lockWipeFailed("Uninstall failed: {error}", e); return el.textContent; };
process.stdout.write(JSON.stringify([say(Object.assign(new Error("busy"), { status: 409 })), say(null)]));"""
    out = subprocess.run(["node", node_file(prog)], capture_output=True, text=True, timeout=60, check=True).stdout
    assert json.loads(out) == ["Uninstall failed: [busy]", "Uninstall failed: "]


def test_the_wiped_app_page_asks_for_nothing_but_the_wipes_own_routes():
    core = (_ROOT / "src/static/app-core.js").read_text(encoding="utf-8")
    body = function_body(core, "api")
    refuse = body.index("if (window._ooWiped && !/^\\/api\\/(safety\\/|legal\\/|system\\/shutdown$)/.test(path)) throw")
    assert refuse < body.index("await fetch(")
    wipe = function_body((_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8"), "panicWipe")
    assert wipe.index("_clearWipedPages()") > wipe.index('ooLiveHtml($("panic-result"), _panicPaint);')


def test_the_wiped_app_page_is_not_taken_to_the_lock_screen():
    """Row 1627: after the wipe every background request answers 503 "locked"; a redirect would take the result and its buttons away."""
    core = (_ROOT / "src/static/app-core.js").read_text(encoding="utf-8")
    assert 'if (!window._ooWiped) location.replace("/unlock");' in core
    wipe = function_body((_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8"), "panicWipe")
    assert wipe.index("window._ooWiped = true;") < wipe.index('api("/api/safety/panic"') < wipe.index("window._ooWiped = wipedBefore;")
