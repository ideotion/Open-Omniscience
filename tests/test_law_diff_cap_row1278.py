"""Row 1278: a tracked law's diff is bounded in time, and says when it was counted.

difflib's matcher can cost far more than linear time in the lines it compares: two
10,000-line texts whose lines each repeat just under difflib's "popular" threshold took 26 s
of CPU in row 1278's reads, holding the GIL, and a long old part against a new part under 200
lines (where difflib prunes nothing) took 23 s. Lines both texts share at the start and end are
set aside first (exact), the rest is cut at lines that occur once in each text, and only parts
within the measured bounds are aligned; otherwise the middle is diffed by counting, under notes
that say so, and the notes are translated where they are shown.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from src.law import track
from tests.js_source_helper import function_source
from tests.node_program import node_file

ROOT = Path(__file__).resolve().parents[1]
QUICK = 1.5  # seconds of CPU; the slowest shape found within the bounds took 0.44 s


def _cyclic(n: int, step: int) -> str:
    # 101 distinct lines, each repeated about n/101 times: just under difflib's autojunk
    # threshold, which is what makes aligning them slow.
    return "\n".join(f"x{(i * step + 3) % 101}" for i in range(n))


def _timed(old: str, new: str) -> tuple[float, str]:
    started = time.process_time()
    diff = track._diff(old, new)
    return time.process_time() - started, diff


def test_an_ordinary_amendment_is_diffed_exactly():
    # 10,000 lines, too many to align whole: still the exact two-line change.
    base = "\n".join(f"Article {i}. The text of article {i}." for i in range(1, 10_001))
    new = base.replace("The text of article 700.", "The amended text of article 700.")
    assert not track._aligns_quickly([(10_000, 10_000)])
    assert track._diff(base, new).splitlines() == [
        "-Article 700. The text of article 700.",
        "+Article 700. The amended text of article 700.",
    ]


def test_edits_far_apart_in_a_long_law_are_aligned_between_anchors():
    base = [f"Article {i}. The text of article {i}." for i in range(20_000)]
    new = list(base)
    new[700] = "Article 700. Amended."
    new[19_000] = "Article 19000. Amended."
    new.insert(10_000, "Article 9999a. Inserted.")
    spent, diff = _timed("\n".join(base), "\n".join(new))
    assert spent < QUICK
    assert diff.splitlines() == [
        "-Article 700. The text of article 700.",
        "+Article 700. Amended.",
        "+Article 9999a. Inserted.",
        "-Article 19000. The text of article 19000.",
        "+Article 19000. Amended.",
    ]


def test_texts_that_are_slow_to_align_are_counted_quickly():
    spent, diff = _timed(_cyclic(10_000, 1), _cyclic(10_000, 7))
    assert spent < QUICK, "aligning these took 26 s before row 1278"
    assert diff.splitlines()[0] == track.COUNTED_DIFF_NOTE


def test_a_long_text_against_a_short_one_is_counted_quickly():
    # Under the product bound (20,100 x 199 < 4,000,000) but 23 s to align: below 200 new lines
    # difflib prunes no repeated line. The second bound sends it to counting.
    old = "\n".join(["A", *(("p", "q") * 10_049), "Z"])
    new = "\n".join(["p"] * 199)
    spent, diff = _timed(old, new)
    assert spent < QUICK, "this took 23 s with a product bound alone"
    assert diff.splitlines()[0] == track.COUNTED_DIFF_NOTE


def _threshold_shape(n_old: int, n_new: int, tag: str = "") -> tuple[list[str], list[str]]:
    # The slowest shape the reads found: every new line repeats exactly at difflib's popularity
    # threshold (so none is pruned), and the old text opens with them one by one, then cycles.
    occ = n_new // 100 + 1 if n_new >= 200 else n_new
    vocab = [f"{tag}x{i}" for i in range(-(-n_new // occ))]
    new = (vocab * occ)[:n_new]
    head: list[str] = []
    for line in new[:min(n_new - 1, n_old // 4)]:
        head += [line, f"{tag}y"]
    cycle = vocab[::-1] * (n_old // len(vocab) + 1)
    return (head + cycle)[:n_old], new


@pytest.mark.parametrize(("n_old", "n_new"), [(4_900, 200), (2_800, 350), (1_400, 699), (998, 998), (80_000, 10)])
def test_the_slowest_shapes_still_aligned_are_quick(n_old, n_new):
    old, new = _threshold_shape(n_old, n_new)
    assert track._aligns_quickly([(n_old + 1, n_new + 1)])
    spent, diff = _timed("\n".join(["OLD", *old, "END"]), "\n".join(["NEW", *new, "END"]))
    assert spent < QUICK
    assert not diff.startswith("#")


def test_many_slow_parts_between_anchors_are_bounded_together():
    old, new = ["OLD"], ["NEW"]
    for part in range(10):
        o, n = _threshold_shape(316, 316, f"p{part}")
        old += [*o, f"anchor {part}"]
        new += [*n, f"anchor {part}"]
    spent, diff = _timed("\n".join(old), "\n".join(new))
    assert spent < QUICK
    assert not diff.startswith("#")  # ten parts within the summed bound: aligned


def test_counting_reports_every_added_and_removed_line_once():
    old = ["a", "b", "b", "c"] * 900
    new = ["a", "b", "c", "x"] * 900
    old[0], new[-1] = "first", "last"  # nothing shared at the ends, so all of it is compared
    assert not track._aligns_quickly([(len(old), len(new))])
    diff = track._diff("\n".join(old), "\n".join(new)).splitlines()
    assert diff[:2] == [track.COUNTED_DIFF_NOTE, track.COUNTED_ORDER_NOTE]
    body = diff[2:]
    removed = [ln for ln in body if ln.startswith("-")]
    added = [ln for ln in body if ln.startswith("+")]
    assert removed == ["-first"] + ["-b"] * 900
    assert added == ["+a"] + ["+x"] * 899 + ["+last"]
    assert body[:200] == removed[:100] + added[:100]  # groups of 100, in turn


def test_a_large_replacement_is_cut_evenly_and_says_so():
    old = [f"old {i}" for i in range(5_000)]
    new = [f"new {i}" for i in range(5_000)]
    diff = track._diff("\n".join(old), "\n".join(new)).splitlines()
    assert len(diff) == track._MAX_DIFF_LINES
    assert diff[:3] == [track.COUNTED_DIFF_NOTE, track.COUNTED_ORDER_NOTE, track.COUNTED_CUT_NOTE]
    body = diff[3:]
    assert body == [
        line for i in range(0, 1_999, 100)
        for line in [f"-old {j}" for j in range(i, min(i + 100, 1_998))] + [f"+new {j}" for j in range(i, min(i + 100, 1_999))]
    ]
    # Both kinds within the first 400 lines, which is all the Law tab and the AI prompt read.
    assert any(ln.startswith("-") for ln in diff[:400]) and any(ln.startswith("+") for ln in diff[:400])


def test_one_kind_only_gets_all_the_room():
    # Every new line is an old one, moved: nothing was added, so removals take all the room.
    # Each line occurs twice, so there is no anchor to align between.
    old = [f"old {i % 3_000}" for i in range(6_000)]
    new = old[5_000:][::-1]
    assert not track._aligns_quickly([(len(old), len(new))])
    diff = track._diff("\n".join(old), "\n".join(new)).splitlines()
    assert diff[:2] == [track.COUNTED_DIFF_NOTE, track.COUNTED_CUT_NOTE]
    assert diff[2:] == [f"-old {i % 3_000}" for i in range(track._MAX_DIFF_LINES - 2)]


def test_a_reordered_text_is_never_an_empty_diff():
    # The stated limit of the counted diff: content that moved is not a change in it. It must
    # still say something, or the revision would read as "no change" everywhere.
    lines = [f"line {i % 2_500}" for i in range(5_000)]  # no line occurs once: no anchor
    moved = lines[1:] + lines[:1]
    assert track._diff("\n".join(lines), "\n".join(moved)).splitlines() == [
        track.COUNTED_DIFF_NOTE,
        "# No line was added or removed: the text was only reordered.",
    ]


def test_the_notes_are_translated_in_the_law_tab_and_marked_english_in_the_reader():
    js = (ROOT / "src/static/app-core.js").read_text(encoding="utf-8")
    block = re.search(r"const OO_LAW_DIFF_NOTES = new Set\(\[(.*?)\]\);", js, re.S)
    assert block, "the law diff note list is gone"
    assert set(re.findall(r'"([^"]+)"', block.group(1))) == set(track.COUNTED_NOTES)
    for lang_file in sorted((ROOT / "src/static/locales").glob("*.json")):
        strings = json.loads(lang_file.read_text(encoding="utf-8"))
        for note in track.COUNTED_NOTES:
            assert strings.get(note[2:]), f"{lang_file.name} lacks {note[2:]!r}"
    from src.api.law import _diff_to_html

    html = _diff_to_html("\n".join([track.COUNTED_DIFF_NOTE, "-gone"]), lambda s: s)
    assert "class='dl note' lang='en' dir='ltr'" in html and "class='dl del'" in html


def test_the_ai_prompt_gets_the_changes_without_the_notes():
    from types import SimpleNamespace

    from src.law.summarize import _build_prompt

    doc = SimpleNamespace(title="Act", jurisdiction="gb")
    rev = SimpleNamespace(diff="\n".join([track.COUNTED_DIFF_NOTE, track.COUNTED_ORDER_NOTE, "-a", "+b"]))
    prompt = _build_prompt(doc, rev)
    assert "#" not in prompt and "found by counting lines" in prompt
    assert prompt.endswith("-a\n+b")
    plain = _build_prompt(doc, SimpleNamespace(diff="-a\n+b"))
    assert "counting" not in plain


_NODE_PRELUDE = (
    "const esc = (s) => String(s).replace(/</g, '&lt;');\n"
    "globalThis.window = globalThis;\n"
    "globalThis.OOI18N = { t: (s) => '[' + s + ']' };\n"
)


def _node_render(fn_file: str, fn_name: str, diff: str) -> str:
    core = (ROOT / "src/static/app-core.js").read_text(encoding="utf-8")
    notes = re.search(r"const OO_LAW_DIFF_NOTES = new Set\(\[.*?\]\);", core, re.S).group(0)
    js = (ROOT / "src/static" / fn_file).read_text(encoding="utf-8")
    script = (
        _NODE_PRELUDE + notes + "\n" + function_source(core, "ooLawDiffNote") + "\n"
        + function_source(js, fn_name) + "\n"
        f"console.log(JSON.stringify({fn_name}(process.argv[1])));"
    )
    out = subprocess.run(["node", node_file(script), diff], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
    return json.loads(out.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_law_tab_renders_each_note_translated():
    html = _node_render("app-gov-law.js", "renderDiff", "\n".join([*track.COUNTED_NOTES, "-gone", "+new"]))
    for note in track.COUNTED_NOTES:
        assert f'<div class="dl note">[{note[2:]}]</div>' in html
    assert '<div class="dl del">-gone</div>' in html and '<div class="dl add">+new</div>' in html


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_living_sources_renders_each_note_translated():
    html = _node_render("app-living.js", "livingDiffHtml", "\n".join([*track.COUNTED_NOTES, "-gone"]))
    for note in track.COUNTED_NOTES:
        assert f">[{note[2:]}]</div>" in html
        assert note not in html
    assert "-gone" in html


def test_a_removed_line_that_looks_like_a_header_is_kept():
    # unified_diff's headers are its first two lines; "-- note" removed is "--- note".
    assert track._diff("a\n-- note\nb", "a\nb") == "--- note"
    assert track._diff("a\nb", "a\n++x\nb") == "+++x"


def test_unchanged_repeated_blocks_between_anchors_cost_nothing():
    # A long schedule of repeated rows has no anchor of its own, but it did not change.
    table = ["| row | value |", ""] * 600
    base = [f"Article {i}." for i in range(2_500)] + table + [f"Article {i}." for i in range(2_500, 5_000)]
    new = list(base)
    new[100] = "Article 100. Amended."
    new[-100] = "Article 4900. Amended."
    assert track._diff("\n".join(base), "\n".join(new)).splitlines() == [
        "-Article 100.",
        "+Article 100. Amended.",
        "-Article 4900.",
        "+Article 4900. Amended.",
    ]


def test_the_bounds_hold_summed_over_the_parts():
    # Twenty parts that would each align alone are counted together: their sum is over the bound.
    old, new = ["OLD"], ["NEW"]
    for part in range(20):
        o, n = _threshold_shape(1_400, 699, f"p{part}")
        old += [*o, f"anchor {part}"]
        new += [*n, f"anchor {part}"]
    assert track._aligns_quickly([(1_400, 699)])
    spent, diff = _timed("\n".join(old), "\n".join(new))
    assert spent < QUICK
    assert diff.splitlines()[0] == track.COUNTED_DIFF_NOTE


def test_reorder_only_revisions_never_hold_the_auto_summary_list():
    from src.law.summarize import pending_ai_summaries
    from tests.test_law_ai_summaries import _changed_revision
    from tests.test_law_ai_summaries import _doc as law_doc

    db = _db()
    doc = law_doc(language="fr")
    db.add(doc)
    db.commit()
    for _ in range(6):
        db.add(_changed_revision(doc, diff=track.REORDER_ONLY_DIFF))
    real = _changed_revision(doc)
    db.add(real)
    db.commit()
    assert [rev.id for rev, _doc in pending_ai_summaries(db, limit=5)] == [real.id]


def test_the_ingest_report_excerpt_skips_the_notes_and_says_it_was_counted():
    from src.law.ingest_report import law_ingest_report
    from tests.test_law_ingest_report import _doc as report_doc
    from tests.test_law_ingest_report import _rev

    db = _db()
    d = report_doc(db)
    _rev(db, d, 0, track.REORDER_ONLY_DIFF, 1)
    _rev(db, d, 1, "\n".join([track.COUNTED_DIFF_NOTE, track.COUNTED_ORDER_NOTE, "-a", "+b"]), 2)
    row = law_ingest_report(db)["per_document"][0]["latest_small_revision"]
    assert row["diff_excerpt"] == "-a\n+b"
    assert row["diff_counted"] is True


def _db():
    from sqlalchemy.orm import sessionmaker

    from src.database.models import Base
    from tests._app_engine import app_sqlite_engine

    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


def test_a_reordered_text_is_not_sent_to_the_ai():
    from types import SimpleNamespace

    from src.law.summarize import summarize_revision

    class _Never:
        def is_available(self):
            raise AssertionError("the model must not be asked")

    rev = SimpleNamespace(diff="\n".join([track.COUNTED_DIFF_NOTE, "# No line was added or removed: the text was only reordered."]))
    result = summarize_revision(None, SimpleNamespace(title="Act", jurisdiction="gb"), rev, client=_Never())
    assert result["status"] == "no_diff"
