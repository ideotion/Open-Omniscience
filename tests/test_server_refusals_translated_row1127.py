"""Row 1127 (regression audit G-7): fixed server refusals are shown in the reader's language.

The AI install refusals (the install window past its deadline, R1050; the airplane-mode refusals of each install step), the
refusals for encrypting a library stored in parts (src/database/encrypt_segments.py) and the per-start token refusal
(src/api/action_token.py REFUSED, whose words did not match the page's locale key) reached every page in English. The page now
reads each one back through ``ooServerText`` (app-core.js), whole sentences only, and every one is a key in all 12 locales.

This test pins the page's copies to the Python texts (a change to either side fails here), runs ``ooServerText`` in node with the
French locale, and checks that the pages showing an install failure go through it.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from src.api import action_token, selection_cut
from src.backup.merge import OPEN_ELSEWHERE_REFUSAL
from src.custody import wrap_keys
from src.database import encrypt_segments, encrypt_tool
from src.database.shut_out import OPEN_ELSEWHERE
from src.llm import install_transport, installer
from src.reporting.signed_read import ANOTHER_READ, READ_TIMEOUT
from tests.js_source_helper import function_source

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "src" / "static" / "locales"
LANGS = ("ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh")
CORE = (ROOT / "src" / "static" / "app-core.js").read_text(encoding="utf-8")

ENCRYPT_WHOLE = (
    encrypt_segments.SPLIT_NEEDS_WRITES,
    encrypt_segments.SPLIT_LOADING,
    encrypt_segments.PARTS_BUSY,
    encrypt_segments.REGISTRY_UNREAD,
    encrypt_segments.PINS_NOT_WRITTEN,
)
TEMPLATES = (
    encrypt_segments.PART_UNAVAILABLE,
    encrypt_segments.EARLIER_COPY_LEFT,
    "Part {n} of your library was not encrypted yet; the same encrypt finishes it.",
)
#: The modules whose install steps refuse through ``past_deadline_or`` (each refusal is the call's one string argument).
INSTALL_MODULES = ("src/llm/ollama.py", "src/llm/installer.py", "src/llm/vllm_lifecycle.py")


def _locale(lang: str) -> dict:
    return json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))


def _install_refusals() -> list[str]:
    """Every airplane-mode text handed to ``past_deadline_or``, read from the parser (implicit concatenation joined)."""
    found: list[str] = []
    for rel in INSTALL_MODULES:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "past_deadline_or":
                (arg,) = node.args
                assert isinstance(arg, ast.Constant) and isinstance(arg.value, str), rel
                found.append(arg.value)
    return found


def _page_list() -> list[str]:
    body = function_source(CORE, "ooServerText")
    block = re.search(r"const _OO_WHOLE_REFUSALS = \[(.*?)\];", body, re.S)
    assert block, "the page's list of whole refusals"
    return [json.loads(m) for m in re.findall(r'^\s*("(?:[^"\\]|\\.)*"),\s*$', block.group(1), re.M)]


def _whole() -> list[str]:
    return [action_token.REFUSED, action_token.MISSING, install_transport.PAST_DEADLINE_REFUSAL, installer.MISSING_TOOLS_REFUSAL, installer.ALREADY_RUNNING_REFUSAL,
            installer.STOPPED_LATER,
            *_install_refusals(), *ENCRYPT_WHOLE,
            selection_cut.CUT_EMPTY, selection_cut.CUT_EMPTY_UNCOUNTED, ANOTHER_READ, READ_TIMEOUT,
            *encrypt_tool._SAID_TO_THE_PERSON, wrap_keys.KEYS_LEFT, OPEN_ELSEWHERE, OPEN_ELSEWHERE_REFUSAL]


def test_the_install_refusals_are_all_found():
    # Four install steps refuse through past_deadline_or today; a fifth is found and must be listed too (the list below fails).
    assert len(_install_refusals()) == 4, _install_refusals()
    assert any("next vLLM install step" in s for s in _install_refusals())


def test_the_page_lists_exactly_the_python_texts():
    assert sorted(_page_list()) == sorted(_whole())


def test_the_token_refusal_is_the_pages_own_key():
    # The wipe screen (unlock.js) shows this key for a 403; the server's words are now that key, so any page translates them.
    assert action_token.REFUSED == "This action is accepted only from the app's own page; reload the page and try again."
    assert json.dumps(action_token.REFUSED) in (ROOT / "src" / "static" / "unlock.js").read_text(encoding="utf-8")


def test_the_part_not_yet_template_is_the_modules_own():
    src = (ROOT / "src" / "database" / "encrypt_segments.py").read_text(encoding="utf-8")
    assert 'f"Part {part.seg.seg_no} of your library was not encrypted yet; the same encrypt finishes it."' in src


@pytest.mark.parametrize("lang", LANGS)
def test_every_refusal_is_a_key_in_every_locale(lang):
    loc = _locale(lang)
    for text in [*_whole(), *TEMPLATES]:
        assert text in loc, (lang, text)
        assert loc[text].strip(), (lang, text)
        assert set(re.findall(r"\{\w+\}", loc[text])) == set(re.findall(r"\{\w+\}", text)), (lang, text)


def _run(messages: list[str]) -> list[str]:
    fr = _locale("fr")
    script = (
        "const FR = " + json.dumps(fr, ensure_ascii=False) + ";\n"
        "globalThis.OOI18N = { t: (s) => FR[s] || s, tf: (s, v) => (FR[s] || s).replace(/\\{(\\w+)\\}/g, (m, k) => v[k] != null ? String(v[k]) : m) };\n"
        "globalThis.window = globalThis;\n"
        "function _sizeText(b) { return String(b); }\n"
        "const _OO_SPACE_WHAT = {}; const _OO_SPACE_RES = []; const _OO_SIZE_RE = '([0-9.]+) (B|KB|MB|GB|TB)';\n"
        + function_source(CORE, "ooServerText")
        + "\nconsole.log(JSON.stringify(" + json.dumps(messages) + ".map(ooServerText)));\n"
    )
    run = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_shows_each_refusal_in_french():
    fr = _locale("fr")
    whole = _whole()
    said = _run(whole)
    for text, out in zip(whole, said, strict=True):
        assert out == fr[text], (text, out)
    # A background job writes the class in front (src/jobs/background.py, typed): the refusal is still read back, without it.
    typed = ["VllmLifecycleError: " + install_transport.PAST_DEADLINE_REFUSAL, "VllmLifecycleError: " + _install_refusals()[0]]
    assert _run(typed) == [fr[install_transport.PAST_DEADLINE_REFUSAL], fr[_install_refusals()[0]]]
    assert _run(["OtherError: " + encrypt_segments.PARTS_BUSY]) == ["OtherError: " + encrypt_segments.PARTS_BUSY]
    # A part that cannot be opened: the number and the reason code stay as the server wrote them.
    unavailable = encrypt_segments.PART_UNAVAILABLE.format(n=3, reason="files_busy")
    (out,) = _run([unavailable])
    assert out == fr[encrypt_segments.PART_UNAVAILABLE].replace("{n}", "3").replace("{reason}", "files_busy"), out
    # Pending parts, after the partial words (app-backup.js translates those and hands the rest here): every sentence translated.
    rest = " ".join([encrypt_segments.EARLIER_COPY_LEFT.format(n=2), TEMPLATES[2].format(n=5)])
    (out,) = _run([rest])
    assert fr[encrypt_segments.EARLIER_COPY_LEFT].replace("{n}", "2") in out, out
    assert fr[TEMPLATES[2]].replace("{n}", "5") in out, out
    assert "of your library" not in out, out
    # A sentence that only starts like one of them is left alone (whole sentences only).
    near = encrypt_segments.PARTS_BUSY + " And more."
    assert _run([near]) == [near]
    # The partial words themselves are the caller's (unchanged here).
    assert encrypt_tool.PARTIAL in app_backup_text()


def app_backup_text() -> str:
    return (ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")


def test_the_install_failures_are_shown_through_the_page_reader():
    settings = (ROOT / "src" / "static" / "app-settings.js").read_text(encoding="utf-8")
    tools = (ROOT / "src" / "static" / "app-ai-tools.js").read_text(encoding="utf-8")
    guarded = 'typeof ooServerText === "function" ? ooServerText('
    for name in ("prepareOllamaInstall", "runOllamaInstall", "_installDefaultModel", "pullModel"):
        assert guarded in function_source(settings, name), name
    run_setup = function_source(tools, "runAiSetup")
    assert run_setup.count(guarded) == 2, "the vLLM install and the model download failures"


def test_the_reasons_of_two_stores_are_each_translated():
    # Rows 793 and 1505: a partial encryption says each store's reason, one whole sentence after the other
    fr = _locale("fr")
    a, b = encrypt_tool.LINK_NOT_FOLLOWED, encrypt_tool.STORE_MOVED
    c = encrypt_segments.PINS_NOT_WRITTEN
    assert _run([f"{a} {b}", f"{b} {a}", f"{b} {a} {c}"]) == [f"{fr[a]} {fr[b]}", f"{fr[b]} {fr[a]}", f"{fr[b]} {fr[a]} {fr[c]}"]
    assert _run([f"{b} {a} Something else."]) == [f"{b} {a} Something else."]  # never half a message


def test_the_start_page_says_the_same_reasons():
    page = (ROOT / "src" / "static" / "unlock.js").read_text(encoding="utf-8")
    assert all(json.dumps(s, ensure_ascii=False) in page for s in encrypt_tool._SAID_TO_THE_PERSON)
