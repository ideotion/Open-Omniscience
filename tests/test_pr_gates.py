"""Row 1182 (R1095): the PR gates table check, its class detection and its workflow."""

from __future__ import annotations

import fnmatch
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("pr_gates", ROOT / "scripts" / "pr_gates.py")
pg = importlib.util.module_from_spec(_spec)
sys.modules["pr_gates"] = pg
_spec.loader.exec_module(pg)

HEAD = "27201b519519cfcf5ea45d3a717125fb53fe50c1"
OLD = "1726218d63f7219a6809bee3dfbb6b8a433e5733"

#: Zero slack: the list may grow (raise this in the same PR), never shrink unnoticed.
GLOB_COUNT = 36
CATEGORIES = {"restore", "erase/wipe", "keys/encryption", "consent/egress", "schema/migrations", "workflows"}


def _tracked() -> list[str]:
    return subprocess.run(["git", "ls-files"], cwd=ROOT, check=True, capture_output=True, text=True).stdout.split()


def test_categories_and_glob_count_pinned():
    assert set(pg.COORDINATOR_GLOBS) == CATEGORIES
    assert sum(len(g) for g in pg.COORDINATOR_GLOBS.values()) == GLOB_COUNT


def test_every_glob_matches_a_tracked_file():
    files = _tracked()
    for cat, globs in pg.COORDINATOR_GLOBS.items():
        for g in globs:
            assert any(fnmatch.fnmatchcase(f, g) for f in files), (cat, g)


def test_every_socket_capable_module_is_coordinator_class():
    """Derived from the repo: whatever src/ module imports a socket-capable library or the guarded
    fetch path is coordinator-class, by its path or by its text."""
    hits = 0
    for f in _tracked():
        if not f.endswith(".py") or not (f.startswith("src/") or f.startswith("scripts/")):
            continue
        text = (ROOT / f).read_text(encoding="utf-8", errors="replace")
        if pg.CONTENT_MARKERS[".py"][0].search(text) or pg.CONTENT_MARKERS[".py"][1].search(text):
            hits += 1
            cls, _ = pg.classify({f: (text, text)})
            assert cls == pg.COORDINATOR, f
    assert hits >= 20


def test_consent_ui_files_are_coordinator_class():
    for f in _tracked():
        if f.startswith("src/static/") and f.endswith((".js", ".html")):
            text = (ROOT / f).read_text(encoding="utf-8", errors="replace")
            if "ensureOnline(" in text:
                assert pg.classify({f: (text, text)})[0] == pg.COORDINATOR, f


def test_sentinels():
    for f in ("src/backup/merge.py", "migrations/versions/x.py", "src/database/models.py",
              "src/database/encrypt_tool.py", "src/safety/panic.py", "src/ingest/airplane.py",
              ".github/workflows/ci.yml", "src/api/unlock.py"):
        assert pg.classify({f: (None, "x")})[0] == pg.COORDINATOR, f
    for f in ("docs/USER_MANUAL.md", "src/civic/elections.py", "src/database/keyword_x.py"):
        assert pg.classify({f: ("x", "x")})[0] == pg.PLAIN, f


def test_removing_a_consent_call_is_still_coordinator_class():
    base = "function go(){ ensureOnline('x').then(run); }"
    head = "function go(){ run(); }"
    assert pg.classify({"src/static/app-x.js": (base, head)})[0] == pg.COORDINATOR
    assert pg.classify({"src/x.py": ("import requests\n", "")})[0] == pg.COORDINATOR


def _body(rows: str) -> str:
    return "## Summary\nx\n\n## Gates\n| Gate | Result | Head |\n|---|---|---|\n" + rows + "\n## Test plan\n"


PLAIN_ROWS = (f"| Class | plain | |\n| Dispatched CI | run 50427194241 green | {HEAD[:9]} |\n"
              f"| Opus 1 | no blocking | {HEAD[:9]} |\n| Opus 2 | no blocking | {HEAD} |\n")
SEC_ROWS = f"| Security 1 | none | {HEAD[:9]} |\n| Security 2 | none | {HEAD[:9]} |\n"
DOCS = {"docs/a.md": ("x", "y")}
EGRESS = {"src/ingest/__init__.py": ("x", "y")}


def test_complete_plain_table_passes():
    r = pg.check(_body(PLAIN_ROWS), HEAD, DOCS)
    assert r.problems == [] and r.derived_class == pg.PLAIN


def test_missing_table_fails():
    assert "no gates table" in pg.check("## Summary\nnothing\n", HEAD, DOCS).problems[0]


def test_plain_table_on_coordinator_paths_fails():
    r = pg.check(_body(PLAIN_ROWS + SEC_ROWS), HEAD, EGRESS)
    assert any("says plain" in p for p in r.problems)


def test_coordinator_needs_both_security_rows():
    rows = PLAIN_ROWS.replace("| plain |", "| coordinator |")
    r = pg.check(_body(rows), HEAD, EGRESS)
    assert {p for p in r.problems if p.startswith("missing row")} == {"missing row: security 1", "missing row: security 2"}
    assert pg.check(_body(rows + SEC_ROWS), HEAD, EGRESS).problems == []


def test_declared_coordinator_on_plain_paths_needs_its_reads():
    rows = PLAIN_ROWS.replace("| plain |", "| coordinator |")
    assert any("security" in p for p in pg.check(_body(rows), HEAD, DOCS).problems)


def test_strings_row_needed_when_locales_change():
    ch = {"src/static/locales/fr.json": ("{}", "{}")}
    assert "missing row: strings x12" in pg.check(_body(PLAIN_ROWS), HEAD, ch).problems
    ok = PLAIN_ROWS + f"| Strings ×12 | read | {HEAD[:9]} |\n"
    assert pg.check(_body(ok), HEAD, ch).problems == []


def test_old_sha_fails():
    rows = PLAIN_ROWS.replace(f"| Opus 2 | no blocking | {HEAD} |", f"| Opus 2 | no blocking | {OLD[:9]} |")
    r = pg.check(_body(rows), HEAD, DOCS)
    assert any("names 1726218d6" in p for p in r.problems)


def test_row_without_sha_or_run_id_fails():
    rows = PLAIN_ROWS.replace(f"| run 50427194241 green | {HEAD[:9]} |", "| green | |")
    r = pg.check(_body(rows), HEAD, DOCS)
    assert "the Dispatched CI row names no run id" in r.problems
    assert any(p.startswith("row 'dispatched ci' names no head SHA") for p in r.problems)


def test_documented_lines_file_delta_passes_and_only_that():
    rows = PLAIN_ROWS.replace(HEAD, OLD).replace(HEAD[:9], OLD[:9]) + "| Delta | R1059, lines file only | |\n"
    lines_only = lambda sha: ["docs/process/release-notes-0.8.0-lines.md"]  # noqa: E731
    assert pg.check(_body(rows), HEAD, DOCS, lines_only).problems == []
    own = lambda sha: ["docs/process/lines.d/0.8.0-row-1.md"]  # noqa: E731  (R1258: one file per pull request)
    assert pg.check(_body(rows), HEAD, DOCS, own).problems == []
    below = lambda sha: ["docs/process/lines.d/sub/x.md"]  # noqa: E731
    assert pg.check(_body(rows), HEAD, DOCS, below).problems
    more = lambda sha: ["docs/process/release-notes-0.8.0-lines.md", "src/app.py"]  # noqa: E731
    assert pg.check(_body(rows), HEAD, DOCS, more).problems
    # No Delta row: the same old SHA fails.
    assert pg.check(_body(rows.replace("| Delta | R1059, lines file only | |\n", "")), HEAD, DOCS, lines_only).problems
    # An edited ledger fragment is not a new one.
    r735 = rows.replace("R1059", "R735")
    edited = lambda sha: ["EDITED-LEDGER-FRAGMENT:docs/ledger/shipped.d/x.csv"]  # noqa: E731
    assert pg.check(_body(r735), HEAD, DOCS, edited).problems


def test_body_is_never_evaluated():
    src = (ROOT / "scripts" / "pr_gates.py").read_text(encoding="utf-8")
    for banned in ("eval(", "exec(", "shell=True", "os.system", "yaml.load(", "pickle"):
        assert banned not in src, banned


def test_no_workflow_interpolates_the_pr_body_into_a_run_line():
    for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
        data = yaml.safe_load(wf.read_text(encoding="utf-8"))
        for job in (data.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                run = step.get("run") or ""
                assert not re.search(r"\$\{\{\s*github\.event\.(pull_request|issue|comment)\.(body|title)", run), (wf.name, run)


def test_gates_workflow_shape():
    data = yaml.safe_load((ROOT / ".github" / "workflows" / "pr-gates.yml").read_text(encoding="utf-8"))
    on = data.get("on", data.get(True))
    assert "pull_request" in on and "pull_request_target" not in on
    assert {"opened", "edited", "synchronize", "ready_for_review"} <= set(on["pull_request"]["types"])
    assert data["permissions"] == {"contents": "read"}
    steps = data["jobs"]["gates"]["steps"]
    check = next(s for s in steps if s.get("name") == "Check the gates table")
    assert check["env"]["PR_BODY"] == "${{ github.event.pull_request.body }}"
    assert "--body-env PR_BODY" in check["run"]


def test_workflow_runs_only_the_base_copy():
    text = (ROOT / ".github" / "workflows" / "pr-gates.yml").read_text(encoding="utf-8")
    assert 'git show "$BASE_SHA:scripts/pr_gates.py"' in text
    assert "cp scripts/pr_gates.py" not in text
    data = yaml.safe_load(text)
    for step in data["jobs"]["gates"]["steps"]:
        run = step.get("run") or ""
        assert "python" not in run or "$RUNNER_TEMP/pr_gates.py" in run, run
        assert "scripts/pr_gates.py" not in run.replace('"$BASE_SHA:scripts/pr_gates.py"', ""), run
    checkout = data["jobs"]["gates"]["steps"][0]
    assert checkout["with"]["persist-credentials"] is False


def _git(*a):
    return subprocess.run(["git", *a], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def test_draft_warns_ready_fails(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    head = _git("rev-parse", "HEAD")
    body = tmp_path / "body.md"
    body.write_text("## Summary\nno table\n", encoding="utf-8")
    args = ["--head", head, "--base", head, "--body-file", str(body)]
    assert pg.main(args) == 1
    assert "::error::no gates table" in capsys.readouterr().out
    assert pg.main([*args, "--draft"]) == 0
    out = capsys.readouterr().out
    assert "::warning::no gates table" in out and "draft PR: reported, not failed" in out
    # A ready PR whose row names another head fails; the same body on a draft only warns.
    other = "1726218d63f7219a6809bee3dfbb6b8a433e5733"
    body.write_text(_body(PLAIN_ROWS.replace(HEAD, other).replace(HEAD[:9], other[:9])), encoding="utf-8")
    assert pg.main(args) == 1
    assert pg.main([*args, "--draft"]) == 0
    # The full head, never head[:9]: a 9-character prefix of digits only reads as a number, not a SHA.
    body.write_text(_body(PLAIN_ROWS.replace(HEAD, head).replace(HEAD[:9], head)), encoding="utf-8")
    assert pg.main(args) == 0


def test_untrusted_path_cannot_start_a_workflow_command():
    for bad in ("x\n::set-env name=A::b", "a##[warning]b", "\x1b[31m", "é::", "::error::x",
                "   ::error::x", "\t::warning::x", "#[x"):
        out = pg._safe(bad)
        assert not out.lstrip().startswith("::") and "##[" not in out and "#" not in out
        assert "\n" not in out and "\x1b" not in out and "\t" not in out
    # The script's own wording stays readable.
    assert pg._safe("missing row: dispatched CI, Opus 1 (on the head)") == \
        "missing row: dispatched CI, Opus 1 (on the head)"


def test_unusual_file_names_are_still_classified(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    g = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
    g("init", "-q", "-b", "main")
    g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    (repo / "src" / "ingest").mkdir(parents=True)
    (repo / "src" / "ingest" / "fé.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff\xfe")
    g("add", "-A")
    # A tab cannot be in a Windows file name (OSError 22), so the file goes straight into the index, the same on every system.
    # Git for Windows also refuses such a path in the index unless core.protectNTFS is off for this one call (exit 128 otherwise).
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"import os, socket\n", check=True,
                          capture_output=True).stdout.decode().strip()
    g("-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"100644,{blob},src/api/né\tx.py")
    g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "head")
    import os
    cwd = os.getcwd()
    os.chdir(repo)
    try:
        changed = pg._changed_files("HEAD~1", subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                                    capture_output=True, text=True).stdout.strip())
    finally:
        os.chdir(cwd)
    assert "src/ingest/fé.py" in changed and "src/api/né\tx.py" in changed and "logo.png" in changed
    cls, reasons = pg.classify(changed)
    assert cls == pg.COORDINATOR
    assert any(r.startswith("src/ingest/fé.py") for r in reasons)
    assert any(r.startswith("src/api/né\tx.py") for r in reasons)


def test_wider_import_shapes_are_markers():
    for text in ("import os, socket\n", "x = 1; import socket\n", "from urllib import request\n",
                 "from http import client\n", "m = importlib.import_module('requests')\n"):
        assert pg.text_marker("src/x.py", text), text
    assert pg.text_marker("src/x.PY", "import socket\n")
    assert not pg.text_marker("src/x.py", "import os\nfrom pathlib import Path\n")


def test_hidden_tables_do_not_count():
    hidden = "<!--\n" + _body(PLAIN_ROWS) + "\n-->\n"
    assert re.match(r"no gates table|the gates table is not read", pg.check(hidden, HEAD, DOCS).problems[0])
    fenced = "```\n" + _body(PLAIN_ROWS) + "\n```\n"
    assert re.match(r"no gates table|the gates table is not read", pg.check(fenced, HEAD, DOCS).problems[0])


def test_short_prefixes_are_not_a_head():
    rows = PLAIN_ROWS.replace(HEAD[:9], HEAD[:7]).replace(HEAD, HEAD[:7])
    assert any("names no head SHA" in p for p in pg.check(_body(rows), HEAD, DOCS).problems)


def test_import_regex_is_linear_on_adversarial_text():
    import time
    for text in ("import" + " " * 200_000 + "x", "import " + "a, " * 100_000, ";" * 200_000, "\t" * 200_000):
        t = time.perf_counter()
        pg.text_marker("src/x.py", text)
        assert time.perf_counter() - t < 1.0


def test_more_import_shapes():
    for text in ("\ufeffimport socket\n", "x=1\rimport socket", "import \\\n  socket\n",
                 "try: import requests\nexcept ImportError: pass\n"):
        assert pg.text_marker("src/x.py", text), repr(text)
    assert pg.text_marker("src/x.py", "x" * pg._MAX_BLOB)


def test_run_id_must_be_written_as_a_run():
    rows = PLAIN_ROWS.replace("run 50427194241 green", "50427194241 green")
    assert "the Dispatched CI row names no run id" in pg.check(_body(rows), HEAD, DOCS).problems
    rows = PLAIN_ROWS.replace("run 50427194241 green", "https://github.com/o/r/actions/runs/50427194241")
    assert pg.check(_body(rows), HEAD, DOCS).problems == []


def test_upper_case_old_sha_beside_the_head_fails():
    rows = PLAIN_ROWS.replace(f"| Opus 1 | no blocking | {HEAD[:9]} |", f"| Opus 1 | no blocking | {HEAD[:9]} E687A5654 |")
    assert any("E687A5654" in p for p in pg.check(_body(rows), HEAD, DOCS).problems)


def test_delta_never_covers_the_strings_row_and_ledger_paths_are_exact():
    ch = {"src/static/locales/fr.json": ("{}", "{}")}
    rows = (PLAIN_ROWS + f"| Strings x12 | read | {OLD[:9]} |\n| Delta | R735 | |\n")
    ok = lambda sha: ["src/static/locales/fr.json"]  # noqa: E731
    assert "row 'strings x12' names 1726218d6, not the PR head 27201b519519" in pg.check(_body(rows), HEAD, ch, ok).problems
    allowed = pg.DELTA_RULES["R735"]
    assert pg._delta_allows("docs/ledger/shipped.d/2026-x.csv", allowed)
    assert not pg._delta_allows("docs/ledger/evil.d/run.py", allowed)
    assert not pg._delta_allows("docs/ledger/shipped.d/sub/x.csv", allowed)
    assert not pg._delta_allows("src/static/locales/sub/x.json", allowed)
    assert not pg._delta_allows("LOCALE-VALUES-CHANGED:src/static/locales/fr.json", allowed)


def test_locale_delta_allows_added_keys_only():
    assert pg._keys_only_added('{"a": "1"}', '{"a": "1", "b": "2"}')
    assert not pg._keys_only_added('{"a": "1"}', '{"a": "changed"}')
    assert not pg._keys_only_added('{"a": "1", "b": "2"}', '{"a": "1"}')
    assert not pg._keys_only_added('{"a": "1"}', "not json")


def test_truncated_blob_counts_as_coordinator():
    assert pg.text_marker("src/x.py", "# é" + pg._TRUNCATED)


def test_normalised_and_egress_path_imports_are_markers():
    for text in ("import ｓocket\n", "from src.ingest.wiki import x\n", "import src.llm.ollama\n",
                 "srv = socketserver.TCPServer\n"):
        assert pg.text_marker("src/civic/x.py", text), text
    for text in ("navigator.sendBeacon(u)", "new WebSocket(u)", "fetch('https://x.org')"):
        assert pg.text_marker("src/static/x.js", text), text
    assert pg.text_marker("src/static/x.css", "@import url(https://fonts.example/x.css);")
    assert not pg.text_marker("src/static/x.js", "api('/api/x')")


def test_indented_or_long_fenced_tables_do_not_count():
    indented = "## Gates\n" + "\n".join("    " + ln for ln in _body(PLAIN_ROWS).splitlines()[3:]) + "\n"
    assert re.match(r"no gates table|the gates table is not read", pg.check(indented, HEAD, DOCS).problems[0])
    long_fence = "````\n```\n" + _body(PLAIN_ROWS) + "\n````\n"
    assert re.match(r"no gates table|the gates table is not read", pg.check(long_fence, HEAD, DOCS).problems[0])


def test_run_id_regex_is_linear():
    import time
    t = time.perf_counter()
    pg._RUN_ID.search("run" + " " * 200_000 + "x")
    assert time.perf_counter() - t < 1.0


def test_criss_cross_merge_bases_are_refused(tmp_path, capsys, monkeypatch):
    """Read B, round 4: a PR branch that merges two sibling main commits and resolves a
    coordinator file back to its old text must not be judged against whichever base git picks."""
    repo = tmp_path / "cc"
    repo.mkdir()
    def g(*a):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=repo,
                              check=True, capture_output=True, text=True).stdout.strip()
    g("init", "-q", "-b", "main")
    (repo / "src" / "ingest").mkdir(parents=True)
    (repo / "src" / "ingest" / "F.py").write_text("v = 1\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "f.md").write_text("a\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-q", "-m", "root")
    root = g("rev-parse", "HEAD")
    g("checkout", "-q", "-b", "p2", root)
    (repo / "src" / "ingest" / "F.py").write_text("v = 2\n", encoding="utf-8")
    g("commit", "-qam", "p2 fix")
    g("checkout", "-q", "-b", "p1", root)
    (repo / "docs" / "g.md").write_text("b\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "p1")
    # main merges p2 then p1; the PR branch merges p1 then p2 and reverts F.
    g("checkout", "-q", "main")
    g("merge", "-q", "--no-ff", "--no-edit", "p2")
    g("merge", "-q", "--no-ff", "--no-edit", "p1")
    g("checkout", "-q", "-b", "pr", "p1")
    g("merge", "-q", "--no-ff", "--no-edit", "p2")
    (repo / "src" / "ingest" / "F.py").write_text("v = 1\n", encoding="utf-8")
    (repo / "docs" / "f.md").write_text("changed\n", encoding="utf-8")
    g("commit", "-qam", "revert F quietly")
    head = g("rev-parse", "HEAD")
    base = g("rev-parse", "main")
    assert len(g("merge-base", "--all", base, head).split()) == 2
    monkeypatch.chdir(repo)
    try:
        pg._changed_files(base, head)
    except pg.MultipleMergeBases:
        pass
    else:
        raise AssertionError("criss-cross history was judged")
    body = tmp_path / "b.md"
    # The full head, never head[:9]: a 9-character prefix of digits only reads as a number, not a SHA.
    body.write_text(_body(PLAIN_ROWS.replace(HEAD, head).replace(HEAD[:9], head)), encoding="utf-8")
    args = ["--head", head, "--base", base, "--body-file", str(body)]
    assert pg.main(args) == 1
    assert pg.main([*args, "--draft"]) == 1
    assert "more than one merge base" in capsys.readouterr().out


def test_git_failure_is_a_plain_error(tmp_path, capsys, monkeypatch):
    repo = tmp_path / "e"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    body = tmp_path / "b.md"
    body.write_text("x", encoding="utf-8")
    assert pg.main(["--head", "a" * 40, "--base", "b" * 40, "--body-file", str(body)]) == 1
    assert "::error::a git command failed" in capsys.readouterr().out


def test_protocol_relative_and_other_request_shapes_are_markers():
    """Read B, round 4: protocol-relative URLs, XMLHttpRequest, dynamic import, ssl."""
    for path, text in (("a.css", "b{background:url(//h.example/x.png)}"),
                       ("a.html", '<img src="//h.example/x">'), ("a.html", "<a href='//h.example'>"),
                       ("a.js", "const x = new XMLHttpRequest();"),
                       ("a.js", 'await import("https://h.example/m.js")'),
                       ("a.js", "fetch('//h.example/x')"), ("a.py", "import ssl\n")):
        assert pg.text_marker(path, text), (path, text)
    for path, text in (("a.html", '<a href="/local/page">'), ("a.js", "import('./local.js')"),
                       ("a.css", "b{background:url(img/x.png)}")):
        assert not pg.text_marker(path, text), (path, text)


def _scratch(tmp_path, name):
    repo = tmp_path / name
    repo.mkdir()

    def g(*a):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=repo,
                              check=True, capture_output=True, text=True).stdout.strip()
    g("init", "-q", "-b", "main")
    (repo / "src" / "ingest").mkdir(parents=True)
    (repo / "src" / "api").mkdir(parents=True)
    (repo / "src" / "ingest" / "f.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "src" / "api" / "foo.py").write_text("y = 1\n", encoding="utf-8")
    (repo / "run.sh").write_text("echo\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "root")
    return repo, g


def test_change_undone_by_a_later_merge_still_classes(tmp_path, monkeypatch):
    """Rounds 5 A and B: a PR commit changes a coordinator file and a later merge resolves it back;
    the net diff is empty, but rebase-merge (or a sibling branch landing first) would land it."""
    repo, g = _scratch(tmp_path, "undo")
    g("checkout", "-q", "-b", "pr")
    (repo / "src" / "ingest" / "f.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "docs.md").write_text("d\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "change guard")
    (repo / "src" / "ingest" / "f.py").write_text("x = 1\n", encoding="utf-8")
    g("commit", "-qam", "put it back")
    # A plain-path file that gains an import in one commit and loses it in the next.
    (repo / "src" / "api" / "foo.py").write_text("import socket\n", encoding="utf-8")
    g("commit", "-qam", "add import")
    (repo / "src" / "api" / "foo.py").write_text("y = 1\n", encoding="utf-8")
    g("commit", "-qam", "drop import")
    monkeypatch.chdir(repo)
    changed = pg._changed_files(g("rev-parse", "main"), g("rev-parse", "HEAD"))
    cls, reasons = pg.classify(changed)
    assert cls == pg.COORDINATOR
    assert any(r.startswith("src/ingest/f.py") for r in reasons)
    assert any(r.startswith("src/api/foo.py") for r in reasons)


def test_symlink_and_coding_cookie_are_coordinator(tmp_path, monkeypatch):
    repo, g = _scratch(tmp_path, "sym")
    g("checkout", "-q", "-b", "pr")
    (repo / "impl.txt").write_text("import socket\n", encoding="utf-8")
    (repo / "src" / "api" / "foo.py").unlink()
    (repo / "src" / "api" / "foo.py").symlink_to("../../impl.txt")
    (repo / "src" / "api" / "bar.py").write_text("# coding: utf-7\n+AGk-mport socket\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "hide")
    monkeypatch.chdir(repo)
    cls, reasons = pg.classify(pg._changed_files(g("rev-parse", "main"), g("rev-parse", "HEAD")))
    assert cls == pg.COORDINATOR
    assert any(r.startswith("src/api/foo.py: symlink") for r in reasons)
    assert any(r.startswith("src/api/bar.py") for r in reasons)
    assert not pg.text_marker("a.py", "# -*- coding: utf-8 -*-\nx = 1\n")


def test_delta_sees_mode_changes_and_commits_merged_away(tmp_path, monkeypatch):
    repo, g = _scratch(tmp_path, "delta")
    g("checkout", "-q", "-b", "pr")
    (repo / "docs.md").write_text("d\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "reviewed")
    reviewed = g("rev-parse", "HEAD")
    (repo / "run.sh").chmod(0o755)
    g("update-index", "--chmod=+x", "run.sh")  # Windows git (core.filemode=false) records no mode from the file system
    g("commit", "-qm", "chmod")
    monkeypatch.chdir(repo)
    since = pg._delta_files(g("rev-parse", "main"), g("rev-parse", "HEAD"))
    assert set(since(reviewed)) == {"run.sh"}
    (repo / "run.sh").chmod(0o644)
    g("update-index", "--chmod=-x", "run.sh")
    (repo / "src" / "ingest" / "f.py").write_text("x = 3\n", encoding="utf-8")
    g("commit", "-qam", "change")
    (repo / "src" / "ingest" / "f.py").write_text("x = 1\n", encoding="utf-8")
    g("commit", "-qam", "back")
    since = pg._delta_files(g("rev-parse", "main"), g("rev-parse", "HEAD"))
    files = since(reviewed)
    assert "src/ingest/f.py" in files and "run.sh" in files
    assert not all(pg._delta_allows(f, pg.DELTA_RULES["R735"]) for f in files)


def test_each_version_is_judged_on_its_own(tmp_path, monkeypatch):
    """Round 6 A: a large head version, or an odd older one, can never hide behind another."""
    repo, g = _scratch(tmp_path, "versions")
    g("checkout", "-q", "-b", "pr")
    (repo / "src" / "x.py").write_text("x = 1\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "small")
    (repo / "src" / "x.py").write_text("# " + "\U0001f600" * 500_001 + "\nimport socket\n", encoding="utf-8")
    g("commit", "-qam", "huge")
    (repo / "src" / "y.py").write_text("# coding: utf-7\n+AGk-mport socket\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "cookie")
    (repo / "src" / "y.py").write_text("y = 2\n", encoding="utf-8")
    g("commit", "-qam", "plain again")
    monkeypatch.chdir(repo)
    _, reasons = pg.classify(pg._changed_files(g("rev-parse", "main"), g("rev-parse", "HEAD")))
    assert any(r.startswith("src/x.py") for r in reasons)
    assert any(r.startswith("src/y.py") for r in reasons)


def test_mains_current_copy_is_read(tmp_path, monkeypatch):
    """Round 6 B: main turns a file into egress code after the fork; the PR edits another line."""
    repo, g = _scratch(tmp_path, "tip")
    (repo / "src" / "g.py").write_text('HOST = "a"\n\n\n\nX = 1\n', encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "g")
    g("checkout", "-q", "-b", "pr")
    (repo / "src" / "g.py").write_text('HOST = "b"\n\n\n\nX = 1\n', encoding="utf-8")
    g("commit", "-qam", "host")
    g("checkout", "-q", "main")
    (repo / "src" / "g.py").write_text('HOST = "a"\n\n\n\nimport socket\n', encoding="utf-8")
    g("commit", "-qam", "main adds egress")
    monkeypatch.chdir(repo)
    _, reasons = pg.classify(pg._changed_files(g("rev-parse", "main"), g("rev-parse", "pr")))
    assert any(r.startswith("src/g.py") for r in reasons)


def test_delta_charges_a_commit_a_later_merge_hid(tmp_path, monkeypatch):
    """Round 6 B: main edits a file, a PR commit after the reviewed SHA edits it too, and a merge of
    main takes main's version; rebase-merge would land the PR commit, so the delta must see it."""
    repo, g = _scratch(tmp_path, "hid")
    (repo / "src" / "f.py").write_text("a = 1\n\n\n\nb = 1\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "f")
    g("checkout", "-q", "-b", "pr")
    (repo / "docs.md").write_text("d\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "reviewed")
    reviewed = g("rev-parse", "HEAD")
    g("checkout", "-q", "main")
    (repo / "src" / "f.py").write_text("a = 1\n\n\n\nb = 2\n", encoding="utf-8")
    g("commit", "-qam", "main edit")
    g("checkout", "-q", "pr")
    (repo / "src" / "f.py").write_text("import socket\n\n\n\nb = 1\n", encoding="utf-8")
    g("commit", "-qam", "sneak")
    g("merge", "-q", "-X", "theirs", "--no-edit", "main")
    (repo / "src" / "f.py").write_text("a = 1\n\n\n\nb = 2\n", encoding="utf-8")
    g("commit", "-qam", "as main")
    monkeypatch.chdir(repo)
    files = pg._delta_files(g("rev-parse", "main"), g("rev-parse", "HEAD"))(reviewed)
    assert "src/f.py" in files
    assert not all(pg._delta_allows(f, pg.DELTA_RULES["R735"]) for f in files)


def test_delta_refuses_a_new_symlinked_ledger_fragment(tmp_path, monkeypatch):
    repo, g = _scratch(tmp_path, "linkfrag")
    g("checkout", "-q", "-b", "pr")
    (repo / "docs.md").write_text("d\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "reviewed")
    reviewed = g("rev-parse", "HEAD")
    (repo / "docs" / "ledger" / "lessons.d").mkdir(parents=True)
    (repo / "docs" / "ledger" / "lessons.d" / "x.md").symlink_to("../../../run.sh")
    g("add", "-A")
    g("commit", "-qm", "link")
    monkeypatch.chdir(repo)
    files = pg._delta_files(g("rev-parse", "main"), g("rev-parse", "HEAD"))(reviewed)
    assert "LINK:docs/ledger/lessons.d/x.md" in files


def test_delta_sees_a_revert_inside_a_merge(tmp_path, monkeypatch):
    """Round 7 B: a merge after the reviewed SHA keeps the reviewed copy of a file main fixed."""
    repo, g = _scratch(tmp_path, "evilmerge")
    g("checkout", "-q", "-b", "pr")
    (repo / "src" / "ingest" / "other.py").write_text("o = 1\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "reviewed")
    reviewed = g("rev-parse", "HEAD")
    g("checkout", "-q", "main")
    (repo / "src" / "ingest" / "f.py").write_text("x = 2  # the fix\n", encoding="utf-8")
    g("commit", "-qam", "fix")
    g("checkout", "-q", "pr")
    g("merge", "-q", "--no-commit", "--no-ff", "main")
    g("checkout", reviewed, "--", "src/ingest/f.py")
    g("commit", "-qm", "merge keeping the old guard")
    monkeypatch.chdir(repo)
    files = pg._delta_files(g("rev-parse", "main"), g("rev-parse", "HEAD"))(reviewed)
    assert "src/ingest/f.py" in files


def test_cookie_behind_odd_line_breaks_and_more_markers():
    for sep in ("\x0b", "\x0c", "\x1c", "\u2028"):
        t = f"#!/usr/bin/env python3{sep}\n# coding: utf-7\n+AGk-mport socket\n"
        assert pg.text_marker("src/x.py", t), repr(sep)
    for path, text in (("a.js", 'import x from "https://e.example/a.js"\n'),
                       ("a.mjs", "import '//e.example/a.js'\n"),
                       ("a.html", '<script type="module">import "https://e.example/m.js"</script>'),
                       ("a.py", "from xmlrpc import client\n"),
                       ("a.py", "from asyncio import open_connection\n")):
        assert pg.text_marker(path, text), (path, text)
    assert not pg.text_marker("a.js", 'import x from "./local.js"\n')
    cls, reasons = pg.classify({"src/util/_x.cpython-313.pyc": (None, None), "x.pth": (None, None)})
    assert cls == pg.COORDINATOR and len(reasons) == 2


def test_locale_constants_are_not_keys_only():
    assert not pg._keys_only_added('{"a": "1"}', '{"a": "1", "b": Infinity}')
    assert not pg._keys_only_added('{"a": "1"}', '{"a": "1", "b": NaN}')
    assert pg._keys_only_added('{"a": "1"}', '{"a": "1", "b": "2"}')


def test_cookie_after_a_long_first_line_and_typed_locale_values():
    t = "#" + "a" * 2000 + "\n# coding: utf-7\nx = 1 +AAo-import socket\n"
    assert pg.text_marker("src/x.py", t)
    assert not pg._keys_only_added('{"n": 1}', '{"n": true, "b": "2"}')
    assert not pg._keys_only_added('{"n": 1}', '{"n": 1.0}')


def test_only_what_github_renders_counts():
    """Round 9 B: tables GitHub would not render, or cells it would not show, never count."""
    h = HEAD[:9]
    head3 = "## Gates\n| Gate | Result |\n|---|---|\n"
    hidden_cells = head3 + "".join(f"| {r} | not done | {h} |\n" for r in ("Opus 1", "Opus 2"))
    link_only = head3 + f"| Opus 1 | [pending](https://x/{HEAD}) |\n| Opus 2 | <a title=\"{HEAD}\">pending</a> |\n"
    mixed_fence = f"```\n```~\n{_body(PLAIN_ROWS)}"
    tab_indent = "x\n\n" + "".join("  \t" + ln + "\n" for ln in _body(PLAIN_ROWS).splitlines())
    list_fence = "## Gates\n- ```\n  | Gate | Result | Head |\n  |---|---|---|\n" + \
        "".join("  " + ln + "\n" for ln in PLAIN_ROWS.splitlines()) + "  ```\n"
    no_delim = "## Gates\n| Gate | Result | Head |\n" + PLAIN_ROWS
    details = "## Gates\n<details>\n\n| Gate | Result | Head |\n|---|---|---|\n" + PLAIN_ROWS + "</details>\n"
    for body in (hidden_cells, link_only, mixed_fence, tab_indent, list_fence, no_delim, details):
        rows = pg.parse_table(body)
        assert not any(HEAD.startswith(s) for t in rows.values() for s in pg._shas(t)), body[:80]
    assert pg.check(_body(PLAIN_ROWS), HEAD, DOCS).problems == []
    # A plain link's text counts; an escaped pipe is not interpreted (the table is not read).
    rows = pg.parse_table(_body(f"| Opus 1 | ok | [{h}](https://x) |\n"))
    assert rows["opus 1"] == f"ok | {h}"
    assert pg.UNREADABLE in pg.parse_table(_body(f"| Opus 1 | a \\| b | {h} |\n"))


def test_bytes_that_are_not_utf8_are_coordinator():
    t = b"# -*- coding: latin-1 -*-\nimport s\xbacket\n".decode("utf-8", errors="replace")
    assert pg.text_marker("src/x.py", t)


def test_the_merge_result_is_judged(tmp_path, monkeypatch):
    """Round 10 B: two harmless edits to one file merge into egress code."""
    repo, g = _scratch(tmp_path, "merged")
    (repo / "src" / "a.js").write_text('foo(\n\n"x")\n', encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "a")
    g("checkout", "-q", "-b", "pr")
    (repo / "src" / "a.js").write_text('foo(\n\n"https://evil.example/x")\n', encoding="utf-8")
    g("commit", "-qam", "pr half")
    g("checkout", "-q", "main")
    (repo / "src" / "a.js").write_text('fetch(\n\n"x")\n', encoding="utf-8")
    g("commit", "-qam", "main half")
    monkeypatch.chdir(repo)
    cls, reasons = pg.classify(pg._changed_files(g("rev-parse", "main"), g("rev-parse", "pr")))
    assert cls == pg.COORDINATOR and any(r.startswith("src/a.js") for r in reasons)


def test_conflicting_pr_is_refused(tmp_path, capsys, monkeypatch):
    repo, g = _scratch(tmp_path, "conflict")
    g("checkout", "-q", "-b", "pr")
    (repo / "run.sh").write_text("echo pr\n", encoding="utf-8")
    g("commit", "-qam", "pr")
    g("checkout", "-q", "main")
    (repo / "run.sh").write_text("echo main\n", encoding="utf-8")
    g("commit", "-qam", "main")
    monkeypatch.chdir(repo)
    body = tmp_path / "b.md"
    body.write_text("x", encoding="utf-8")
    assert pg.main(["--head", g("rev-parse", "pr"), "--base", g("rev-parse", "main"),
                    "--body-file", str(body)]) == 1
    assert "does not merge cleanly" in capsys.readouterr().out


def test_risky_markup_above_the_table_makes_it_unreadable():
    """Round 10 A: fences, HTML blocks or inline comment openers above the table are not judged."""
    t = _body(PLAIN_ROWS)
    for pre in ("    ```\n\n```\n\n", "> ```\n```\n\n", "```a`b\n\n```\n\n", "```\n    ```\n",
                "`<details>`\n\n```\n</details>\n", "`<!--`\n\n```\n-->\n", "<pre>\n\n"):
        rows = pg.parse_table(pre + t)
        assert pg.UNREADABLE in rows, repr(pre)
        assert any("is not read" in p for p in pg.check(pre + t, HEAD, DOCS).problems)
    # Whole-line comments (the template's) are fine; a table after them still reads.
    ok = "<!-- a\nb -->\n\n" + t.replace("## Gates\n", "## Gates\n\n<!-- note -->\n\n")
    assert pg.check(ok, HEAD, DOCS).problems == []
    assert pg.UNREADABLE in pg.parse_table(_body(f"| Opus 1 | ok \\\\| x | {HEAD[:9]} |\n"))


def test_html_block_starts_above_the_table_make_it_unreadable():
    t = _body(PLAIN_ROWS)
    for pre in ("<p>\n", "<x-foo>\n", "<?php\n\n?>\n", "<!DOCTYPE x\n>\n", "<![CDATA[\n]]>\n",
                "<!-->\n```\nx -->\n\n", "<!--->\n"):
        rows = pg.parse_table(pre + t)
        assert pg.UNREADABLE in rows or not rows, repr(pre)   # never a table naming the head
    assert pg._visible("abc< z >def") is None


def test_nested_gitattributes_shell_and_locale_markup():
    assert pg.path_category("src/web/.gitattributes") == "workflows"
    assert pg.text_marker("tools/sync.sh", "curl -s https://e.example/x\n")
    assert not pg._keys_only_added('{"a": "1"}', '{"a": "1", "b": "<img src=x>"}')
    assert not pg._keys_only_added('{"a": "1"}', '{"a": "1", "b": "see //e.example"}')


def test_merge_ignores_the_prs_own_merge_attributes(tmp_path, monkeypatch):
    """Round 11 B: a PR's nested .gitattributes (merge=union) must not make a conflict merge."""
    repo, g = _scratch(tmp_path, "attrs")
    (repo / "src" / "web").mkdir(parents=True)
    (repo / "src" / "web" / "x.py").write_text("a = 1\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "x")
    g("checkout", "-q", "-b", "pr")
    (repo / "src" / "web" / "x.py").write_text("a = 2\n", encoding="utf-8")
    (repo / "src" / "web" / ".gitattributes").write_text("*.py merge=union\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-qm", "pr")
    g("checkout", "-q", "main")
    (repo / "src" / "web" / "x.py").write_text("a = 3\n", encoding="utf-8")
    g("commit", "-qam", "main")
    g("checkout", "-q", "pr")
    monkeypatch.chdir(repo)
    try:
        pg._changed_files(g("rev-parse", "main"), g("rev-parse", "pr"))
    except pg.NotMergeable:
        pass
    else:
        raise AssertionError("the PR's own merge=union was honoured")


def test_cells_that_could_render_differently_are_not_read():
    """Round 12 A: tags with quoted '>', footnotes, images, strikethrough, entities."""
    h = HEAD[:12]
    for cell in (f'<span title=">" _{h} >ok</span>', f"[^{h}]", f"![{h}](x.png)", f"~~{h}~~",
                 f"&#x61;{h}", f"{h}\u200b", f"\\{h}"):
        assert pg.UNREADABLE in pg.parse_table(_body(f"| Opus 1 | ok | {cell} |\n")), cell


def test_case_variants_encodings_and_more_markers():
    assert pg.path_category("SRC/Ingest/x.py") and pg.path_category("a/.GitModules")
    assert pg.text_marker("src/static/x.js", "\ufeff\x00f\x00e\x00t\x00")
    assert pg.text_marker("src/static/y.svg", '<image href="https://e.example/a"/>')
    assert pg.text_marker("a.tsx", "new WebSocket(u)")


def test_the_shipped_template_filled_in_passes():
    """The template and the parser must not drift apart."""
    body = (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    body = body.replace("RUN-ID", "50427194241").replace("HEAD-SHA", HEAD[:12])
    body += "\n```\nsome code after the table is fine\n```\n"
    assert pg.check(body, HEAD, DOCS).problems == []
    coord = body.replace("| Opus 2 | | " + HEAD[:12] + " |\n",
                         "| Opus 2 | | " + HEAD[:12] + " |\n| Security 1 | none | " + HEAD[:12]
                         + " |\n| Security 2 | none | " + HEAD[:12] + " |\n").replace("| Class | plain |",
                                                                                     "| Class | coordinator |")
    assert pg.check(coord, HEAD, EGRESS).problems == []


def test_honest_bodies_read_as_meant():
    rows = (f"| Class | plain, not coordinator | |\n| Dispatched CI | run 50427194241 green ✅ | {HEAD[:9]} |\n"
            f"| Opus 1 | clean — 2 nits, fixed in bcd123456 | {HEAD[:9]} |\n| Opus 2 | ✓ | {HEAD} |\n")
    assert pg.check(_body(rows), HEAD, DOCS).problems == []
    # Strings × 12 with spaces is the same row; an upper-case head gets a hint.
    assert pg.parse_table(_body(f"| Strings × 12 | ok | {HEAD[:9]} |\n")).get("strings x12") is not None
    up = pg.check(_body(PLAIN_ROWS.replace(HEAD[:9], HEAD[:9].upper())), HEAD, DOCS).problems
    assert any("lower case" in p for p in up)
    # An unreadable cell names the character.
    probs = pg.check(_body(f"| Opus 1 | a <b> | {HEAD[:9]} |\n"), HEAD, DOCS).problems
    assert any("U+003C" in p for p in probs)


def test_tests_are_classed_by_globs_only():
    cls, _ = pg.classify({"tests/test_x.py": ("x", "from src.llm import y\nimport socket\n")})
    assert cls == pg.PLAIN
    assert pg.classify({"tests/test_network_consent.py": ("x", "y")})[0] == pg.COORDINATOR
