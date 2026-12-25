"""Row 1280: version diffs and comparisons are bounded in time.

``compute_diff`` runs on every watched Wikipedia page change in the scheduler pass, with no
click, and anyone can edit a Wikipedia page; on crafted text its unified diff took 197 s of CPU
at 19,000 lines a side. ``side_by_side`` (the law and wiki compare view) took 166 s, and it
aligns with autojunk off, which no repeated line escapes. Both now go through
``src/versioned/diff_bound.py``: exact opcodes within measured bounds, else the "too-large"
state both already had.
"""

from __future__ import annotations

import difflib
import random
import time

import pytest

from src.law import track
from src.versioned import diff_bound
from src.versioned.compare import side_by_side
from src.versioned.revisions import DIFF_TOO_LARGE, DIFF_UNIFIED, compute_diff

QUICK = 1.5  # seconds of CPU; the slowest shape found within the bound took about 0.45 s


def _cyclic(n: int, step: int, k: int = 101) -> str:
    return "\n".join(f"x{(i * step + 3) % k}" for i in range(n))


def _timed(fn, *args):
    started = time.process_time()
    out = fn(*args)
    return time.process_time() - started, out


def test_a_slow_page_change_is_recorded_as_too_large_quickly():
    spent, result = _timed(compute_diff, _cyclic(10_000, 1), _cyclic(10_000, 7))
    assert spent < QUICK, "this took 22 s before row 1280"
    assert result.method == DIFF_TOO_LARGE and result.text is None and result.added is None


def test_a_slow_comparison_is_too_large_quickly():
    # Each line occurs 100 times on both sides, just under autojunk's threshold: both passes
    # of the compare view run out of steps.
    spent, result = _timed(side_by_side, _cyclic(10_000, 1, 100), _cyclic(10_000, 7, 100))
    assert spent < QUICK
    assert result["method"] == "too-large" and result["rows"] == [] and result["cause"] == "time"


def test_a_comparison_past_the_size_limits_says_so():
    result = side_by_side("a\n" * 30_000, "b\n" * 30_000)
    assert result["method"] == "too-large" and result["cause"] == "size"


@pytest.mark.parametrize(("n_old", "n_new"), [(10_000, 30), (3_000, 55), (30, 10_000)])
def test_the_slowest_comparisons_within_the_bound_are_quick(n_old, n_new):
    # The slowest shape the reads found: one side alternates two lines, the other repeats one.
    old = ["A", *(("x0", "y1")[i % 2] for i in range(n_old)), "Z"]
    new = ["x0"] * n_new
    if n_old < n_new:
        old, new = ["A", *(["x0"] * n_old), "Z"], [("x0", "y1")[i % 2] for i in range(n_new)]
    assert diff_bound.aligns_quickly([(old, new)], autojunk=False)
    spent, result = _timed(side_by_side, "\n".join(old), "\n".join(new))
    assert spent < QUICK
    assert result["method"] != "too-large"


def test_a_rewrite_that_shares_no_line_is_compared():
    # A replaced annex: thousands of new lines, none shared with the old. Cheap to align.
    old = ["Head"] + [f"Old clause {i}." for i in range(3_000)] + ["Tail"]
    new = ["Head"] + [f"New clause {i}." for i in range(3_000)] + ["Tail"]
    result = side_by_side("\n".join(old), "\n".join(new))
    assert result["method"] != "too-large" and result["changed"] == 3_000
    assert compute_diff("\n".join(old), "\n".join(new)).method == DIFF_UNIFIED


def test_an_ordinary_page_edit_prints_exactly_as_before():
    old = "".join(f"Paragraph {i} of the article.\n" for i in range(3_000))
    new = old.replace("Paragraph 10 of", "Paragraph ten of").replace("Paragraph 2900 of", "Para 2900 of")
    result = compute_diff(old, new)
    assert result.method == DIFF_UNIFIED and (result.added, result.removed) == (2, 2)
    expected = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), "previous", "current", n=3))
    assert result.text == expected


def test_lines_that_look_like_headers_are_counted():
    result = compute_diff("a\n-- note\nb\n", "a\nb\n++x\n")
    assert (result.added, result.removed) == (1, 1)


def test_unified_lines_matches_difflib_for_its_own_opcodes():
    rng = random.Random(1280)
    for _ in range(300):
        old = [rng.choice("abcde-+#") + "\n" for _ in range(rng.randint(0, 40))]
        new = list(old)
        for _ in range(rng.randint(0, 6)):
            pos = rng.randint(0, len(new))
            if new and rng.random() < 0.5:
                del new[min(pos, len(new) - 1)]
            else:
                new.insert(pos, rng.choice("abxyz") + "\n")
        ops = difflib.SequenceMatcher(None, old, new).get_opcodes()
        n = rng.randint(0, 3)
        assert diff_bound.unified_lines(old, new, ops, n=n, fromfile="p", tofile="c") == list(
            difflib.unified_diff(old, new, "p", "c", n=n)
        )


def test_bounded_opcodes_always_rebuild_the_new_text():
    rng = random.Random(1281)
    for _ in range(400):
        vocab = [f"l{i}" for i in range(rng.randint(1, 30))]
        old = [rng.choice(vocab) for _ in range(rng.randint(0, 120))]
        new = list(old)
        for _ in range(rng.randint(0, 8)):
            pos = rng.randint(0, len(new))
            r = rng.random()
            if new and r < 0.4:
                del new[min(pos, len(new) - 1)]
            elif new and r < 0.6:
                a, b = rng.randrange(len(new)), rng.randrange(len(new))
                new[a], new[b] = new[b], new[a]
            else:
                new.insert(pos, rng.choice(vocab + ["new"]))
        for autojunk in (True, False):
            ops = diff_bound.bounded_opcodes(old, new, autojunk=autojunk)
            assert ops is not None
            rebuilt: list[str] = []
            i_seen = j_seen = 0
            for tag, i1, i2, j1, j2 in ops:
                assert (i1, j1) == (i_seen, j_seen)
                if tag == "equal":
                    assert old[i1:i2] == new[j1:j2]
                rebuilt += new[j1:j2]
                i_seen, j_seen = i2, j2
            assert (i_seen, j_seen) == (len(old), len(new)) and rebuilt == new


def test_a_rewrite_of_paragraphs_between_blank_lines_is_still_diffed():
    # A real rewrite shares its blank lines: they repeat in thousands, and difflib's autojunk
    # prunes them, so the change is still diffed rather than refused.
    old = "\n\n".join(["Head", *(f"Old paragraph {i}." for i in range(3_000)), "Tail"])
    new = "\n\n".join(["Head", *(f"New paragraph {i}." for i in range(3_000)), "Tail"])
    result = compute_diff(old, new)
    assert result.method == DIFF_UNIFIED and result.added == result.removed >= 3_000


def test_an_unchanged_repeated_block_does_not_stop_a_comparison():
    # A long schedule of repeated rows has no anchor of its own and the compare view aligns with
    # autojunk off; it did not change, so it costs nothing.
    table = ["| row | value |", ""] * 600
    old = [f"Article {i}." for i in range(2_500)] + table + [f"Article {i}." for i in range(2_500, 5_000)]
    new = list(old)
    new[100] = "Article 100. Amended."
    new[-100] = "Article 4900. Amended."
    result = side_by_side("\n".join(old), "\n".join(new))
    assert result["method"] != "too-large" and result["changed"] == 2


def _prose(paragraphs: int = 2_000) -> list[str]:
    out: list[str] = []
    for i in range(paragraphs):
        out += [f"Paragraph {i}.", ""]
    return out


def _rewritten(old: list[str], first: int, count: int) -> list[str]:
    return [("Rewritten " + line if line and first <= k < first + count else line) for k, line in enumerate(old)]


@pytest.mark.parametrize("inserted", [False, True])
@pytest.mark.parametrize("rewritten", [300, 800, 2_000])
def test_a_section_rewritten_between_blank_lines_is_drawn_and_never_mispaired(rewritten, inserted):
    # Blank lines between paragraphs repeat thousands of times: matching them all against each
    # other ran past the bound, so the compare view refused a 4,000-line page it drew before.
    # A block the budget cannot refine is shown removed then added: paired by position, one
    # inserted line would set every later blank line against a paragraph.
    old = _prose()
    new = _rewritten(old, 1_000, rewritten)
    if inserted:
        new.insert(1_100, "Inserted.")
    spent, result = _timed(side_by_side, "\n".join(old), "\n".join(new))
    assert spent < QUICK
    assert result["method"] == "line"
    for row in result["rows"]:
        if row["op"] == "chg":
            assert bool(row["l"].strip()) == bool(row["r"].strip()), row
    assert result["added"] - result["removed"] == int(inserted)
    if not inserted:  # refined, or a rewrite in place: exactly the rewritten paragraphs
        assert (result["changed"], result["added"], result["removed"]) == (rewritten // 2, 0, 0)


def test_a_part_trimmed_below_200_lines_keeps_its_popular_lines():
    # The estimate judged the part (200 new lines, "x" popular in it) with autojunk; trimmed to
    # 199 lines the matcher judged nothing popular and did the quadratic work: 7 s here.
    part_new = [("x" if k % 2 == 0 else f"y{k}") for k in range(200)]
    old = ["o0", "A0", *["x"] * 15_000, "A1", *[f"v{k}" for k in range(100)], "T"]
    new = ["n0", "A0", *part_new, "A1", *[f"w{k}" for k in range(10_000)], "T"]  # "x" not popular page-wide
    spent, result = _timed(compute_diff, "\n".join(old), "\n".join(new))
    assert spent < QUICK and result.method == DIFF_UNIFIED


def test_scattered_edits_beside_blank_lines_are_counted_once():
    # Blank lines are popular in the whole page, so a part between anchors holding one edited
    # paragraph and its blank lines found no match: the blank lines came out removed and added.
    old = _prose()
    new = list(old)
    for k in range(30):
        new[k * 130] = f"Edited {k}."
    result = compute_diff("\n".join(old), "\n".join(new))
    assert (result.added, result.removed) == (30, 30)
    diff = track._diff("\n".join(old), "\n".join(new)).splitlines()
    assert len(diff) == 60 and "-" not in diff and "+" not in diff
    view = side_by_side("\n".join(old), "\n".join(new))
    assert (view["changed"], view["added"], view["removed"]) == (30, 0, 0)


def test_a_table_refreshed_by_a_bot_is_still_diffed():
    # Every row repeats "|-": popular in the whole page, but in none of the parts between
    # anchors (each under 200 lines), so it must be judged once for the whole page.
    def page(seed: int) -> list[str]:
        values = random.Random(seed)
        out: list[str] = []
        for s in range(80):
            out += [f"== Section {s} ==", "", '{| class="wikitable"', "! Name !! Value"]
            for k in range(50):
                out += ["|-", f"| item {s}-{k} || {values.randrange(1000)}"]
            out += ["|}", ""]
        return out

    spent, result = _timed(compute_diff, "\n".join(page(1)), "\n".join(page(2)))
    assert spent < QUICK and result.method == DIFF_UNIFIED
    spent, view = _timed(side_by_side, "\n".join(page(1)), "\n".join(page(2)))
    assert spent < QUICK and view["method"] == "line"


def test_far_apart_edits_in_a_long_page_are_still_compared():
    old = [f"Paragraph {i}." for i in range(20_000)]
    new = list(old)
    new[5], new[19_990] = "Paragraph five.", "Paragraph 19990, amended."
    spent, result = _timed(side_by_side, "\n".join(old), "\n".join(new))
    assert spent < QUICK
    assert result["method"] != "too-large" and result["changed"] == 2
