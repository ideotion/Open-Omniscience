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
from collections import Counter
from pathlib import Path

import pytest

from src.law import track
from src.versioned.diff_bound import aligns_quickly
from tests.js_source_helper import function_source
from tests.node_program import node_file

ROOT = Path(__file__).resolve().parents[1]
QUICK = 5  # seconds of CPU (row 1693). Within the bound the slowest shape took about 0.45 s on Linux, and a slow macOS machine needs over four times that; past it these took 23 s and more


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
    assert not aligns_quickly([(base.splitlines(), new.splitlines())])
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
    # 20,100 x 199 lines took 23 s to align: below 200 new lines difflib prunes no repeated
    # line, so every old line meets every new one. The work bound sends it to counting.
    old = "\n".join(["A", *(("p", "q") * 10_049), "Z"])
    new = "\n".join(["p"] * 199)
    spent, diff = _timed(old, new)
    assert spent < QUICK, "aligning this took 23 s"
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


def _alternating(n_old: int, n_new: int) -> tuple[list[str], list[str]]:
    # The slowest shape row 1280's reads found within the work bound: the old text alternates
    # two lines and the new one repeats one of them, so every old line meets every new one.
    return [("x0", "y1")[i % 2] for i in range(n_old)], ["x0"] * n_new


@pytest.mark.parametrize(
    ("shape", "n_old", "n_new"),
    [(_threshold_shape, 4_900, 200), (_threshold_shape, 2_800, 350), (_threshold_shape, 3_000, 300),
     (_threshold_shape, 700, 700), (_alternating, 9_000, 30), (_alternating, 3_000, 55)],
)
def test_the_slowest_shapes_still_aligned_are_quick(shape, n_old, n_new):
    old, new = shape(n_old, n_new)
    old, new = ["OLD", *old], ["NEW", *new]
    assert aligns_quickly([(old, new)])
    spent, diff = _timed("\n".join([*old, "END"]), "\n".join([*new, "END"]))
    assert spent < QUICK
    assert track.COUNTED_DIFF_NOTE not in diff.splitlines()  # aligned, not counted


def test_many_slow_parts_between_anchors_are_bounded_together():
    old, new = ["OLD"], ["NEW"]
    for part in range(10):
        o, n = _threshold_shape(316, 316, f"p{part}")
        old += [*o, f"anchor {part}"]
        new += [*n, f"anchor {part}"]
    spent, diff = _timed("\n".join(old), "\n".join(new))
    assert spent < QUICK
    assert track.COUNTED_DIFF_NOTE not in diff.splitlines()  # ten parts within the summed bound: aligned


def test_counting_reports_every_added_and_removed_line_once():
    # Lines that repeat on both sides, but not often enough for difflib to prune them: too much
    # matcher work to align, so the changes are counted.
    old, new = [], []
    for j in range(900):
        m = j % 40
        old += [f"a{m}", f"b{m}", f"b{m}", f"c{m}"]
        new += [f"a{m}", f"b{m}", f"c{m}", f"x{m}"]
    old[0], new[-1] = "first", "last"  # nothing shared at the ends, so all of it is compared
    assert not aligns_quickly([(old, new)])
    diff = track._diff("\n".join(old), "\n".join(new)).splitlines()
    assert diff[:2] == [track.COUNTED_DIFF_NOTE, track.COUNTED_ORDER_NOTE]
    body = diff[2:]
    removed = [ln for ln in body if ln.startswith("-")]
    added = [ln for ln in body if ln.startswith("+")]
    assert Counter(removed) == Counter({"-first": 1, **{f"-b{m}": 23 if m < 20 else 22 for m in range(40)}})
    assert Counter(added) == Counter(
        {"+a0": 1, "+last": 1, **{f"+x{m}": (23 if m < 20 else 22) - (m == 19) for m in range(40)}}
    )
    assert body[:200] == removed[:100] + added[:100]  # groups of 100, in turn


def test_a_wholly_replaced_text_is_cut_evenly_and_says_so():
    # Sharing no line it is cheap to align (row 1280); past the cap it is still cut evenly
    # between the two kinds, under the note, so the first 400 lines show both.
    old = [f"old {i}" for i in range(5_000)]
    new = [f"new {i}" for i in range(5_000)]
    diff = track._diff("\n".join(old), "\n".join(new)).splitlines()
    assert len(diff) == track._MAX_DIFF_LINES and diff[0] == track.COUNTED_CUT_NOTE
    assert diff[1:] == [
        line for i in range(0, 2_000, 100)
        for line in [f"-old {j}" for j in range(i, min(i + 100, 1_999))] + [f"+new {j}" for j in range(i, min(i + 100, 2_000))]
    ]


def test_a_law_of_many_one_line_changes_is_counted_quickly():
    # Each line between two unique ones changed: hundreds of thousands of tiny parts, each cheap
    # to align, but the work around them was linear and took 12 s and 1 GB at 700,000 parts.
    old, new = [], []
    for i in range(150_000):
        old += [f"{i:x}", "a"]
        new += [f"{i:x}", "b"]
    spent, diff = _timed("\n".join(old), "\n".join(new))
    # Row 1693: the note says the parts were never aligned, whatever the machine; the clock only catches counting that is itself no longer
    # linear (0.5 s of CPU on Linux, 2.2 s once on a slow macOS machine).
    assert diff.splitlines()[0] == track.COUNTED_DIFF_NOTE
    assert spent < QUICK


def test_a_block_removed_far_from_a_block_added_still_shows_both_first():
    # Separate delete and insert, not one replaced block: the first 400 lines (all the Law tab
    # and the AI prompt read) must still hold both kinds.
    shared = [f"kept {i}" for i in range(50)]
    old = [f"gone {i}" for i in range(3_000)] + shared
    new = shared + [f"added {i}" for i in range(3_000)]
    diff = track._diff("\n".join(old), "\n".join(new)).splitlines()
    assert diff[0] == track.COUNTED_CUT_NOTE and len(diff) == track._MAX_DIFF_LINES
    head = diff[1:401]
    assert any(ln.startswith("-") for ln in head) and any(ln.startswith("+") for ln in head)


def test_a_large_replacement_is_cut_evenly_and_says_so():
    # Shared filler lines on both sides make it too much work to align, so it is counted; the
    # filler is in both texts the same number of times, so only the replaced lines are listed.
    old = [line for i in range(5_000) for line in (f"old {i}", f"filler {i % 50}")]
    new = [line for i in range(5_000) for line in (f"new {i}", f"filler {i % 50}")]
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
    # Each line occurs 100 or 200 times, so there is no anchor, and the matcher runs out of
    # steps.
    old = [f"old {i % 100}" for i in range(20_000)]
    new = [f"old {i * 7 % 100}" for i in range(10_000)]
    assert not aligns_quickly([(old, new)])
    diff = track._diff("\n".join(old), "\n".join(new)).splitlines()
    assert diff[:2] == [track.COUNTED_DIFF_NOTE, track.COUNTED_CUT_NOTE]
    assert len(diff) == track._MAX_DIFF_LINES and all(line.startswith("-old ") for line in diff[2:])


def test_a_reordered_text_is_never_an_empty_diff():
    # The stated limit of the counted diff: content that moved is not a change in it. It must
    # still say something, or the revision would read as "no change" everywhere.
    lines = [f"line {i % 100}" for i in range(10_000)]  # no line occurs once: no anchor
    moved = [f"line {i * 7 % 100}" for i in range(10_000)]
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
    rev = SimpleNamespace(diff="\n".join([track.COUNTED_DIFF_NOTE, track.COUNTED_ORDER_NOTE, "-a", "+b"]),
                          flag_reasons=None)
    prompt = _build_prompt(doc, rev)
    assert "#" not in prompt and "found by counting lines" in prompt
    assert prompt.endswith("-a\n+b")
    plain = _build_prompt(doc, SimpleNamespace(diff="-a\n+b", flag_reasons=None))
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
    one_old, one_new = _threshold_shape(3_000, 300, "p")
    assert aligns_quickly([(one_old, one_new)])
    for part in range(20):
        o, n = _threshold_shape(3_000, 300, f"p{part}")
        old += [*o, f"anchor {part}"]
        new += [*n, f"anchor {part}"]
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


def test_a_long_law_in_paragraphs_between_blank_lines_stays_aligned():
    # Round 11: blank lines repeat, so they are never anchors and each paragraph is its own
    # unchanged part; the part cap counts changed parts only, or such a law with 50 amendments
    # would be counted.
    old = [line for i in range(150_000) for line in (f"Article {i}: the text of article {i}.", "")]
    new = list(old)
    for k in range(50):
        new[k * 6000] = new[k * 6000].replace("the text", "the amended text")
    d = track._diff("\n".join(old), "\n".join(new))
    assert not d.startswith("#"), d[:200]
    assert sum(1 for line in d.splitlines() if line.startswith("+")) == 50
    assert sum(1 for line in d.splitlines() if line.startswith("-")) == 50
