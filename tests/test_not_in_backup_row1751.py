"""Rows 1751 and 1756 (R1271, R1272): the app says, before anything is lost, the eight things no backup holds and where their files are.

The same list stands in five places (the page, the export dialog, the Settings and lock screen questions of an uninstall that wipes,
``BACKUP_SUMMARY.md``); these tests hold them together, and against what the backup really stages.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from src.backup.export_summary import NOT_IN_BACKUP, render_summary_markdown
from tests.js_source_helper import array_literal, function_source, read_static
from tests.node_program import node_file

ROOT = Path(__file__).resolve().parents[1]
FILES = [f for _what, files in NOT_IN_BACKUP for f in files.split(", ")]
MANUALS = [ROOT / "docs" / "USER_MANUAL.md", *sorted((ROOT / "docs" / "i18n").glob("*/USER_MANUAL.md"))]


def _js_list(name: str) -> str:
    return "const _NOT_IN_BACKUP = " + array_literal(read_static(name), "_NOT_IN_BACKUP") + ";"


def _pairs(source: str) -> list[tuple[str, str]]:
    return re.findall(r'\["([^"]+)", "([^"]+)"\]', source)


def _html_block(ident: str) -> str:
    html = (ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
    i = html.index(f'id="{ident}"')
    return html[html.rindex("<div", 0, i):html.index("</div>", i)]


def test_the_five_lists_are_one_list():
    want = list(NOT_IN_BACKUP)
    assert len(want) == 8
    assert _pairs(_js_list("app-backup.js")) == want
    assert _pairs(_js_list("unlock.js")) == want
    for ident in ("backup-not-held", "ux-backup-not-held"):
        block = _html_block(ident)
        assert re.findall(r'<li><span>([^<]+)</span> — <code dir="ltr" translate="no">([^<]+)</code></li>', block) == want, ident
        assert "hidden" not in block and "card-caveat" in block, ident


def test_no_backup_stages_any_of_them(tmp_path, monkeypatch):
    """The list is true: with all eight in the data folder, the volume backup stages none of them, and does stage a file it holds."""
    from src.backup import stream_backup
    from src.backup.artifact import _STATE_FILES

    monkeypatch.setattr(stream_backup, "data_dir", lambda: tmp_path)
    for rel in FILES:
        p = tmp_path / rel
        if not p.suffix:
            p = p / "one.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}", encoding="utf-8")
    (tmp_path / _STATE_FILES[0]).write_text("{}", encoding="utf-8")
    stage = tmp_path / "stage"
    stage.mkdir()
    names = [m.name for m in stream_backup._collect_side_members(stage)]
    assert _STATE_FILES[0] in names
    assert not [n for n in names if any(n == f or n.startswith(f + "/") for f in FILES)], names


def test_the_names_are_the_ones_the_app_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    from src.analytics import equivalence, filters
    from src.backup import import_reports
    from src.briefing import dismiss_reasons, draft, service
    from src.bulletin import store
    from src.custody import anchor, pending

    real = [store.editions_dir(), import_reports._reports_dir(), equivalence.local_rings_path(), filters._path(),
            draft._draft_path(), service._dismissed_path(), dismiss_reasons._path(),
            tmp_path / "anchors.db", pending.pending_path(), pending.pending_path().with_name(pending.UNREADABLE_FILE)]
    book = anchor.LocalAnchorProvider()
    book.close()
    assert Path(book.db_path) == tmp_path / "anchors.db"
    assert [Path(p).relative_to(tmp_path).as_posix() for p in real] == FILES


def test_the_summary_says_it_only_where_the_folder_holds_a_library():
    head = "## What this backup does not hold"
    with_library = render_summary_markdown({"corpus_included": True})
    assert head in with_library
    for what, files in NOT_IN_BACKUP:
        assert f"- {what}: `{files}`" in with_library
    assert head not in render_summary_markdown({"corpus_included": False})


def _node(program: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    out = subprocess.run([node, node_file(program)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout)


def _wipe_line(name: str) -> str:
    return re.search(r"const _WIPE_NOT_IN_BACKUP = .*;", read_static(name)).group(0)


def test_the_question_names_them_before_the_wipe_is_agreed_to():
    """Both uninstalls that wipe: the FIRST question asked carries all eight with their files, and nothing was sent before it."""
    app, lock = read_static("app-backup.js"), read_static("unlock.js")
    fns = function_source(app, "_notInBackupText") + "\nasync " + function_source(app, "uninstallApp")   # the helper drops "async"
    settings = f"""
      const log = [];
      const window = {{}}; const $ = () => ({{}});
      const confirm = (m) => {{ log.push(["confirm", m]); return true; }};
      const openUnifiedExport = () => log.push(["export"]);
      const api = async (u) => {{ log.push(["read", u]); return {{ wipe_data_dir: "/d" }}; }};
      const _uninstallSel = () => ({{ wipe_data: true }}), _uninstallPlanUrl = () => "plan", _uninstallLibraryLeft = () => false;
      {_js_list("app-backup.js")}
      {_wipe_line("app-backup.js")}
      {fns}
      uninstallApp().then(() => console.log(JSON.stringify({{ log }})));
    """
    locked = f"""
      const log = [];
      const t = (s) => s; const $ = () => ({{ value: "secure" }});
      const confirm = (m) => {{ log.push(["confirm", m]); return true; }};
      {_js_list("unlock.js")}
      {_wipe_line("unlock.js")}
      async {function_source(lock, "lockUninstall")}
      lockUninstall({{}}).then(() => console.log(JSON.stringify({{ log }})));
    """
    for name, program in (("settings", settings), ("locked", locked)):
        log = [x for x in _node(program)["log"] if x[0] != "read"]
        assert log[0][0] == "confirm", (name, log)
        asked = log[0][1]
        for what, files in NOT_IN_BACKUP:
            assert f"- {what}: {files}" in asked, (name, what)
        assert asked.index("A backup does not hold these eight things") < asked.index("Create an encrypted backup first?"), name
    assert _wipe_line("app-backup.js") == _wipe_line("unlock.js")


def test_the_preview_shows_them_only_where_the_data_goes():
    body = function_source(read_static("app-backup.js"), "_uninstallPreviewHtml")
    assert "if (p.wipe_data_dir && !window._ooWiped) html += _notInBackupHtml(_WIPE_NOT_IN_BACKUP, t);" in body


def test_every_sentence_is_translated():
    keys = [w for w, _f in NOT_IN_BACKUP] + [
        "A backup does not hold these eight things. They stay in the app’s data folder:",
        "To keep them, close the app and copy them from there yourself. Apart from the anchor book of an encrypted library, the copies are not encrypted.",
        "An import does not bring these eight things, because a backup does not hold them. They are in the data folder of the app that made the backup:",
        re.search(r'"(.*)"', _wipe_line("app-backup.js")).group(1)]
    for p in sorted((ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert d.get(k), (p.name, k)
            assert p.name == "en.json" or d[k] != k, (p.name, k)
        assert not any(k.startswith("One place to back up everything") for k in d), p.name


def test_every_manual_names_the_files_and_the_readme_promises_no_everything():
    assert len(MANUALS) == 12
    for p in MANUALS:
        text = p.read_text(encoding="utf-8")
        for f in FILES:
            assert f"`{f}`" in text, (str(p), f)
    assert "one place to back up everything" not in MANUALS[0].read_text(encoding="utf-8")
    assert "**streams** everything" not in (ROOT / "README.md").read_text(encoding="utf-8")


def test_no_older_sentence_says_the_opposite():
    """What the first reads found: three sentences elsewhere that still said a backup holds them, or that nothing else matters."""
    en = json.loads((ROOT / "src" / "static" / "locales" / "en.json").read_text(encoding="utf-8"))
    html = (ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
    api = (ROOT / "src" / "api" / "bulletin.py").read_text(encoding="utf-8")
    for old in ("rings restored from a backup", "the rest is re-downloadable"):
        assert old not in " ".join(html.split()) and not [k for k in en if old in k], old
    assert "ride the encrypted backup" not in api
