"""Audit 0.7, round 2, the language rows (1039, 1040, 1045, 1069, 1070).

- 1039: every count /api/database/stats sends has a label in the one shared map, keyed x12 (the two R773
  counts printed as their raw keys in every language).
- 1040: simple mode's Lead titles read the producer's translatable title, as the full view does.
- 1045: simple mode names countries in the page language and its own strings may carry plural forms, which it
  chooses by the count, digits written in the page's own script included.
- 1069: the one sentence every locale held in English is translated.
- 1070: no time of day follows the browser's locale rather than the app language.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from src.api.database import _COUNTED_TABLES
from tests.js_source_helper import function_body, object_literal, read_static
from tests.test_i18n_plural_forms import _CATEGORIES

_ROOT = Path(__file__).resolve().parent.parent
_LOCALES = _ROOT / "src" / "static" / "locales"
_SIMPLE = _ROOT / "src" / "static" / "simple" / "locales"
_MARK = re.compile(r"\[(zero|one|two|few|many|other)\]")
_HOLE = re.compile(r"\{(\w+)\}")


def test_every_count_the_stats_endpoint_sends_has_a_label():
    src = (_ROOT / "src" / "api" / "database.py").read_text(encoding="utf-8")
    sent = set(_COUNTED_TABLES) | set(re.findall(r'counts\["(\w+)"\]\s*=', src))
    labels = set(re.findall(r"(\w+):\s*\"", object_literal(read_static("app-home.js"), "HOME_STAT_LABELS")))
    assert {"candidates_not_checked", "sources_counted"} <= sent
    assert sent <= labels, f"no label for {sorted(sent - labels)}"


def test_the_two_r773_labels_are_keyed_in_every_locale():
    for path in sorted(_LOCALES.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for key in ("Candidates not yet checked", "Sources counted"):
            assert data.get(key), f"{path.name} has no {key!r}"


def test_the_disqualified_sentence_is_translated_everywhere():
    key = "{d} disqualified (re-checks of qualified sources are switched off)"
    for path in sorted(_LOCALES.glob("*.json")):
        if path.stem == "en":
            continue
        value = json.loads(path.read_text(encoding="utf-8"))[key]
        assert value != key and "{d}" in value, path.name


def test_no_time_of_day_reads_the_browser_locale():
    for path in sorted((_ROOT / "src" / "static").glob("*.js")):
        assert "toLocaleTimeString()" not in path.read_text(encoding="utf-8"), path.name
    body = function_body(read_static("app-shell.js"), "fmtClock")
    assert "OOI18N.current()" in body


def test_simple_lead_titles_read_the_translatable_title():
    simple = (_ROOT / "src" / "static" / "simple" / "simple.js").read_text(encoding="utf-8")
    body = function_body(simple, "cardTitleText")
    assert "window.cardTitle" in body and "c.title_i18n" in body
    assert "var title = cardTitleText(c);" in simple


def test_simple_world_names_countries_in_the_page_language():
    simple = (_ROOT / "src" / "static" / "simple" / "simple.js").read_text(encoding="utf-8")
    world = function_body(simple, "World")
    assert "countryName(c.country, c.name)" in world
    assert "title=${c.name" not in world and "c.name +" not in world
    assert "aria-label" not in world  # the button's own text names it, so the name contains what is seen


def test_simple_plural_values_are_well_formed():
    bad = []
    for path in sorted(_SIMPLE.glob("*.json")):
        lang = path.stem
        for key, value in json.loads(path.read_text(encoding="utf-8"))["strings"].items():
            if not (isinstance(value, str) and value.startswith("[") and _MARK.match(value)):
                continue
            parts = _MARK.split(value)
            cats, forms = parts[1::2], parts[2::2]
            if parts[0] != "" or "other" not in cats or not set(cats) <= _CATEGORIES[lang]:
                bad.append((lang, key, cats))
            for form in forms:
                if set(_HOLE.findall(form)) != set(_HOLE.findall(key)):
                    bad.append((lang, key, form))
    assert not bad, bad


def test_simple_count_strings_carry_forms_where_the_language_inflects():
    keys = ["{n} articles", "{n} values", "{n} values stored", "{n} more countries have sources but no articles yet."]
    for lang in ("en", "es", "fr", "pt", "ru", "ar"):
        strings = json.loads((_SIMPLE / f"{lang}.json").read_text(encoding="utf-8"))["strings"]
        for key in keys:
            assert strings[key].startswith("["), (lang, key)


_NODE = r"""
const src = require("fs").readFileSync(process.argv[2], "utf8");
const start = src.indexOf("  var PLURAL_MARK");
const end = src.indexOf("  // A server-provided template");
const block = src.slice(start, end);
function run(lang, STR, key, vars) {
  const fn = new Function("STR", "curLang", "window", block + "; return t;");
  return fn(STR, () => lang, {})(key, vars);
}
const ar = {"{n} articles": "[zero]{n} z[one]{n} o[two]{n} t[few]{n} f[many]{n} m[other]{n} x"};
const ru = {"{n} values": "[one]{n} значение[few]{n} значения[many]{n} значений[other]{n} значения"};
const out = [
  run("ar", ar, "{n} articles", {n: "٣"}),
  run("ar", ar, "{n} articles", {n: "١٢"}),
  run("ar", ar, "{n} articles", {n: "2"}),
  run("ru", ru, "{n} values", {n: "1"}),
  run("ru", ru, "{n} values", {n: "21"}),
  run("ru", ru, "{n} values", {n: "12 345"}),
  run("ru", ru, "{n} values", null),
  run("en", {}, "{n} plain", {n: "3"}),
  run("en", {"{n} articles": "[one]{n} article[other]{n} articles"}, "{n} articles", {n: "1"}),
];
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_simple_t_chooses_the_plural_form_by_the_count(tmp_path):
    script = tmp_path / "plural.js"
    script.write_text(_NODE, encoding="utf-8")
    simple = _ROOT / "src" / "static" / "simple" / "simple.js"
    proc = subprocess.run(["node", str(script), str(simple)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert got == [
        "٣ f",  # 3 in Arabic-Indic digits: few
        "١٢ m",  # 12: many
        "2 t",
        "1 значение",
        "21 значение",
        "12 345 значений",  # 12345: many, the grouping mark is not part of the number
        "{n} значений",  # no number: the form for 5
        "3 plain",
        "1 article",
    ], got


def test_simple_english_keeps_its_plural_forms():
    """English is its own key, so simple mode used no English file at all and wrote "1 articles"; it now keeps the
    English file's plural values (the Opus read of #2689)."""
    simple = (_ROOT / "src" / "static" / "simple" / "simple.js").read_text(encoding="utf-8")
    body = function_body(simple, "loadStrings")
    assert 'if (l === "en") { STR = {}' not in body
    assert "pluralForms(all[k])" in body
