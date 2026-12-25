"""Row 1557: the page asks whether an article export would be made before it starts the download, and says a refusal in the person's language."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src.api import export_slots
from src.database.models import Base
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import function_source

ROOT = Path(__file__).resolve().parents[1]
SENTENCE = "An export is already being made. Try again when it has finished."
READY = "/api/articles/export/ready"

_PAGE = """
const said = [], asked = [], saved = [];
globalThis.window = globalThis;
globalThis.OOI18N = { t: (s) => "T:" + s };
window.open = () => { throw new Error("a new tab was opened"); };
globalThis.document = { body: { appendChild() {} }, createElement: () => ({ click() { saved.push([this.href, this.download]); }, remove() {} }) };
const searchParams = () => new URLSearchParams();
const _articleQuery = (p) => new URLSearchParams(p);
const _failMsg = (s, e) => s.replace("{error}", e.message);
const toast = (text, kind) => said.push([text, kind]);
const api = async (url) => { asked.push(url); if (REFUSED) throw Object.assign(new Error("why"), { status: REFUSED }); return null; };
SOURCE
exportResults("json", QUERY).then(() => console.log(JSON.stringify({ said, asked, saved })));
"""


def _press(tmp_path: Path, refused: int, query: str = "query=harbour&language=en") -> dict:
    source = function_source((ROOT / "src/static/app-analysis.js").read_text(encoding="utf-8"), "exportResults")
    source = source if source.startswith("async ") else "async " + source
    page = tmp_path / "page.js"  # a file, not an argument: Windows limits a command line
    page.write_text(f"const REFUSED = {refused}, QUERY = {json.dumps(query)};\n" + _PAGE.replace("SOURCE", source), encoding="utf-8")
    done = subprocess.run([shutil.which("node") or "node", str(page)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize(("refused", "words"), [(429, "T:" + SENTENCE), (400, "Export: why"), (0, None)])
def test_a_refusal_is_said_on_the_page_and_a_file_is_saved_only_when_it_will_be_made(tmp_path, refused, words):
    got = _press(tmp_path, refused)
    assert got["asked"] == [READY + "?query=harbour"]
    assert got["said"] == ([[words, "err"]] if words else [])
    assert got["saved"] == ([] if words else [["/api/articles/export?query=harbour&language=en&format=json", ""]])


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_set_of_articles_without_a_query_is_asked_about_too(tmp_path):
    got = _press(tmp_path, 0, "ids=1,2")
    assert got["asked"] == [READY] and got["saved"][0][0].startswith("/api/articles/export?ids=1%2C2")


@pytest.fixture()
def client(tmp_path):
    from src.api.main import app
    from src.api.ratelimit import limiter
    from src.database.country_form import stamp_new_store
    from src.database.fts import ensure_fts
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    stamp_new_store(engine, had_tables=False)
    ensure_fts(engine)

    def _db():
        with sessionmaker(bind=engine, future=True)() as db:
            yield db

    app.dependency_overrides[get_db] = _db
    export_slots._reset_for_tests()
    limiter.reset()
    yield TestClient(app, base_url="http://127.0.0.1:8000")
    app.dependency_overrides.clear()
    export_slots._reset_for_tests()
    limiter.reset()
    engine.dispose()


def test_the_server_answers_as_the_export_would_and_keeps_nothing(client):
    assert client.get(READY).status_code == 204
    slot = export_slots.claim(export_slots.ARTICLES)
    try:
        assert client.get(READY).status_code == 429 == client.get("/api/articles/export").status_code
    finally:
        slot.release()
    assert client.get(READY).status_code == 204 and not export_slots.held(export_slots.ARTICLES)
    assert client.get(READY, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


@pytest.mark.parametrize("query", [
    "(harbour", "NOT harbour", "harbour OR NOT port", "(harbour NOT port) OR NOT ship", "a" * 2_001, "(" * 33 + "a" + ")" * 33,
    'a (b OR c OR d -(' * 11 + "e" + "))" * 11,
])
def test_a_query_the_export_refuses_is_refused_here_in_the_same_words(client, query):
    here, export = (client.get(path, params={"query": query}) for path in (READY, "/api/articles/export"))
    assert (here.status_code, here.json()) == (export.status_code, export.json()) and here.status_code in (400, 422)


@pytest.mark.parametrize("query", ["harbour", "harb*", "harbour NOT port", "source:port NOT harbour", "source:port", "source:", '"the harbour"', "港口 NOT 船", " "])
def test_a_query_the_export_takes_is_taken_here(client, query):
    assert client.get("/api/articles/export", params={"query": query}).status_code == 200
    assert client.get(READY, params={"query": query}).status_code == 204


def test_the_sentence_is_in_every_language():
    texts = {p.stem: json.loads(p.read_text(encoding="utf-8"))[SENTENCE] for p in sorted((ROOT / "src/static/locales").glob("*.json"))}
    assert len(texts) == 12 and texts["en"] == SENTENCE and len(set(texts.values())) == 12
