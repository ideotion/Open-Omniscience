"""Rows 1217 and 1181: refusals that reached the reader in English, and the methods appendix's raw notes and cells.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1217 (regression audit of the 0.7 flip, C1 F1 and C2 L2): the refusal of an action sent without the app's token
(src/api/action_token.py MISSING) and the drive-waiting server's fixed answers (src/safety/data_volume.py) were English bytes
on otherwise translated pages. MISSING is now one of ``ooServerText``'s whole sentences (pinned with the others by
tests/test_server_refusals_translated_row1127.py), and the page's API helper reads it back when the answer carries the
token-refused header; the waiting server answers in the language its page is shown in.

Row 1181: the methods appendix printed the analyst's notes raw, so a line of them could become a heading, a list item or a
table row of the appendix, and a line break in a stored title, source name or URL broke its provenance row.
"""

from __future__ import annotations

import http.client
import json
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from src.reporting.methods import build_methods_markdown
from src.safety import data_volume as dv
from tests.js_source_helper import function_source

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "src" / "static" / "locales"
LANGS = ("ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh")
WAITING = (dv._QUIT_REFUSED, dv._HOST_REFUSED, dv._BODY_REFUSED, dv._QUIT_DONE)
NONCE = "n0nce-for-this-start"


def _locale(lang: str) -> dict:
    return json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------------------------------------- 1217


@pytest.mark.parametrize("lang", LANGS)
def test_every_waiting_answer_is_a_key_in_every_locale(lang):
    loc = _locale(lang)
    for text in WAITING:
        assert loc.get(text, "").strip(), (lang, text)
        if lang != "en":
            assert loc[text] != text, (lang, text)
    # The address a reader types back, and the header names, stay as written.
    assert "http://127.0.0.1:8000" in loc[dv._HOST_REFUSED], lang
    assert "Origin" in loc[dv._QUIT_REFUSED], lang
    assert "Open Omniscience" in loc[dv._QUIT_DONE], lang


@pytest.mark.parametrize("lang", LANGS)
def test_the_token_refusal_keeps_its_names_in_every_locale(lang):
    from src.api import action_token

    said = _locale(lang)[action_token.MISSING]
    assert "X-OO-Action-Token" in said and "GET /api/legal/action-token" in said, lang


@pytest.fixture()
def server():
    flag = threading.Event()
    current = {"state": {"state": "missing"}}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dv._waiting_handler(current, flag, "127.0.0.1", 0, NONCE))
    port = srv.server_address[1]
    srv.RequestHandlerClass = dv._waiting_handler(current, flag, "127.0.0.1", port, NONCE)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield port, flag
    srv.shutdown()
    srv.server_close()


def _ask(port: int, method: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, "/" if method == "GET" else "/quit", body=body or None, headers=headers)
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def test_the_waiting_server_answers_in_the_readers_language(server):
    port, flag = server
    fr = _locale("fr")
    here = f"127.0.0.1:{port}"
    lang = {"Accept-Language": "fr-FR,fr;q=0.9,en;q=0.5"}
    assert _ask(port, "GET", {"Host": f"rebound.example:{port}", **lang}) == (403, fr[dv._HOST_REFUSED].encode("utf-8"))
    form = {"Host": here, "Origin": f"http://{here}", "Content-Type": "application/x-www-form-urlencoded", **lang}
    assert _ask(port, "POST", form, b"nonce=wrong") == (403, fr[dv._QUIT_REFUSED].encode("utf-8"))
    assert not flag.is_set()
    assert _ask(port, "POST", form, f"nonce={NONCE}".encode()) == (200, fr[dv._QUIT_DONE].encode("utf-8"))
    assert flag.is_set()


def test_the_waiting_server_answers_english_without_a_known_language(server):
    port, _flag = server
    for accept in ({}, {"Accept-Language": "xx"}, {"Accept-Language": "../../etc"}):
        assert _ask(port, "GET", {"Host": f"rebound.example:{port}", **accept}) == (403, dv._HOST_REFUSED.encode("utf-8"))


def test_every_waiting_answer_goes_through_the_language_reader():
    src = (ROOT / "src" / "safety" / "data_volume.py").read_text(encoding="utf-8")
    body = src[src.index("def _waiting_handler"):src.index("def wait_for_volume")]
    for name in ("_QUIT_REFUSED", "_HOST_REFUSED", "_BODY_REFUSED", "_QUIT_DONE"):
        assert body.count(name) == body.count(f"_said({name}, "), name  # every send of it is read in the page's language
        assert f"_said({name}, " in body, name
    assert 'b"Refused' not in src and 'b"Open Omniscience has stopped' not in src


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_api_helper_reads_the_token_refusal_back():
    from src.api import action_token

    core = (ROOT / "src" / "static" / "app-core.js").read_text(encoding="utf-8")
    fr = _locale("fr")
    script = (
        "const FR = " + json.dumps(fr, ensure_ascii=False) + ";\n"
        "globalThis.window = globalThis;\n"
        "globalThis.OOI18N = { t: (s) => FR[s] || s, tf: (s) => FR[s] || s };\n"
        "function _sizeText(b) { return String(b); }\n"
        "const _OO_SPACE_WHAT = {}; const _OO_SPACE_RES = []; const _OO_SIZE_RE = '([0-9.]+) (B|KB|MB|GB|TB)';\n"
        + function_source(core, "ooServerText") + "\n" + function_source(core, "_apiErrorMessage") + "\n"
        "const res = (h) => ({ status: 403, statusText: 'Forbidden', headers: new Map(Object.entries(h)) });\n"
        "const M = " + json.dumps(action_token.MISSING) + ";\n"
        "console.log(JSON.stringify([\n"
        "  _apiErrorMessage({ detail: M }, res({ 'X-OO-Action-Token-Refused': '1' })),\n"
        "  _apiErrorMessage({ detail: M }, res({})),\n"
        "  _apiErrorMessage({ detail: 'other words' }, res({ 'X-OO-Action-Token-Refused': '1' })),\n"
        "]));\n"
    )
    run = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    # Marked by its header: the reader's language. Without the header nothing is rewritten; other words stay as sent.
    assert json.loads(run.stdout) == [fr[action_token.MISSING], action_token.MISSING, "other words"]
    assert action_token.REFUSED_HEADER == "X-OO-Action-Token-Refused"


def test_the_language_code_names_a_locale_file_and_nothing_else(monkeypatch):
    dv._locale_strings.cache_clear()
    seen: list[str] = []
    real = dv._locale_strings.__wrapped__

    def spy(code):
        seen.append(code)
        return real(code)

    monkeypatch.setattr(dv, "_locale_strings", spy)
    assert dv._locale_map("/e, c:, ..;q=0.9, 1x") == ("en", {})
    assert seen == [], "no code that is not two letters reaches the file name"
    assert dv._locale_map(",".join(["zz"] * 5000))[0] == "en"
    assert len(seen) == dv._ACCEPT_PARTS_MAX, "only the first entries of a long header are looked at"
    seen.clear()
    assert dv._locale_map("en-GB, fr")[0] == "en" and seen == [], "English needs no file"
    assert dv._locale_map("xx, fr-CA")[0] == "fr" and seen == ["xx", "fr"]


def test_a_locale_is_read_once():
    dv._locale_strings.cache_clear()
    for _ in range(3):
        assert dv._said(dv._HOST_REFUSED, "de") == _locale("de")[dv._HOST_REFUSED].encode("utf-8")
    assert dv._locale_strings.cache_info().misses == 1


# --------------------------------------------------------------------------------------------------------------------- 1181


@dataclass
class _Src:
    name: str


@dataclass
class _Art:
    id: int
    title: str | None
    url: str
    hash: str
    source: _Src | None = None
    published_at: object = None


def _appendix(articles, notes):
    return build_methods_markdown(articles, query="harbor", case_name="case", notes=notes, corpus_total=len(articles),
                                  corpus_range=(None, None))


def test_notes_keep_their_lines_and_cannot_add_lines_of_the_appendix():
    notes = "First line\n# Fake heading\n- **Articles selected:** 999\n| 9 | fake | row |\n```\n## Articles (provenance)"
    md = _appendix([], notes)
    lines = md.splitlines()
    assert [ln for ln in lines if ln.startswith("#")] == ["# Methods appendix — case", "## Selection",
                                                          "## Articles (provenance)", "## Verification"]
    assert sum(ln.startswith("- **Articles selected:**") for ln in lines) == 1
    assert not any(ln.startswith("|") and "fake" in ln for ln in lines)
    # Inside one fence that the notes' own backticks cannot close, every line as typed.
    start = lines.index("- **Analyst notes (as written):**")
    open_fence = lines[start + 2]
    fence = open_fence.strip().removesuffix("text")
    assert set(fence) == {"`"} and len(fence) >= 4
    end = lines.index(f"  {fence}", start + 3)
    assert [ln.removeprefix("  ") for ln in lines[start + 3:end]] == notes.splitlines()


def test_blank_lines_around_the_notes_are_dropped():
    lines = _appendix([], "\n\n  \nkept\n\nalso kept\n \n\n").splitlines()
    start = lines.index("- **Analyst notes (as written):**")
    assert lines[start + 2:start + 7] == ["  ```text", "  kept", "", "  also kept", "  ```"]


def test_blank_or_empty_notes_print_nothing():
    for notes in (None, "", "\n\n  \n"):
        assert "Analyst notes" not in _appendix([], notes)


def test_a_line_break_in_a_stored_value_stays_in_its_cell():
    a = _Art(1, "Title\n| 9 | injected", "https://x.example/a\r\nb", "abc", _Src("Wire\u2028Desk"))
    rows = [ln for ln in _appendix([a], None).splitlines() if ln.startswith("| 1 |")]
    assert len(rows) == 1, rows
    cells = re.split(r"(?<!\\)\|", rows[0])[1:-1]
    assert len(cells) == 6, cells
    assert "injected" in cells[1] and "\n" not in rows[0]
    assert not any(ln.startswith("| 9 |") for ln in _appendix([a], None).splitlines())


def test_the_russian_review_step_is_not_the_signature_check():
    ru = _locale("ru")
    key = ("The library changed while this was being made, so the file would not hold what the review showed. "
           "Nothing was written; try again.")
    assert "просмотр" in ru[key] and "проверка" not in ru[key]
