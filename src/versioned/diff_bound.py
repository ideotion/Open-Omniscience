"""Line diffs bounded in time (rows 1278 and 1280).

difflib's matcher can cost time far beyond linear in the lines it compares: on crafted text,
two 10,000-line versions whose lines each repeat just under difflib's "popular" threshold took
26 s of CPU, holding the GIL, and 19,000 lines took 197 s. A tracked law and a watched
Wikipedia page are both fetched with no click, and anyone can edit a Wikipedia page, so every
diff of fetched text goes through :func:`bounded_opcodes`, which either returns an exact edit
script in difflib's opcode form or ``None`` when aligning the texts would take too long. Each caller
says what it shows instead: the law tracker counts the changed lines, the version views say the
texts are too large to compare.

Three steps keep the work bounded. Lines both texts share at the start and at the end are set
aside (exact). What is left is cut at ANCHORS, lines that occur exactly once in each text, in
the longest order the two texts share, so edits far apart in a long text are aligned as separate
small parts; a part that did not change costs nothing. When :func:`align_work`, an estimate
of the matcher's line steps summed over them, is at most :data:`ALIGN_MAX_WORK`, the changed
parts are aligned directly. The estimate follows the matcher's own loops, so two texts that
share few lines are cheap however long they are (a replaced annex, a re-wrapped text). It
assumes every search walks its whole range, which ordinary rewrites with many blank lines
never do, so past it the matcher still runs, charged before each search with
that search's own upper bound and stopped at :data:`COUNTED_MAX_STEPS`. Lines autojunk leaves
out are judged once for the whole text (:func:`popular_lines`).

Trimming and anchors change where difflib would have aligned some lines, so the opcodes are an
exact edit script but not always the one plain difflib gives for the whole texts.

The bound is measured, not proven: steps cost different times, and the figures are the slowest
shapes the reads of row 1280 found, in process time on one core: under about 1 s for the
matcher (0.45 s idle, up to 0.9 s on a loaded machine; about 0.65 s for a 10 MB law in very
long lines, since comparing two equal lines costs more the longer they are), about 2 s for a
counted 10 MB law, and up to about twice the matcher's time for :func:`refined_opcodes`,
which aligns twice. A slower shape is possible. The work around the matcher (trimming, anchors in O(n log n), the estimate) is not
free, so a text of a million lines still takes seconds; the law tracker caps the parts
(``max_parts``).
"""

from __future__ import annotations

import difflib
from bisect import bisect_left
from collections import Counter

ALIGN_MAX_WORK = 10_000_000
COUNTED_MAX_STEPS = 3_000_000  # a counted step (a real inner-loop pass) costs about 3x an estimated one
AUTOJUNK_MIN_LINES = 200  # difflib's own threshold: below it, autojunk prunes nothing

Opcode = tuple[str, int, int, int, int]


def align_work(old: list[str], new: list[str], *, autojunk: bool = True,
               popular: frozenset[str] = frozenset()) -> int:
    """An estimate of difflib's matcher work on these two texts, in line steps (not a strict
    upper bound: extensions through popular lines can add about a fifth on small parts).

    One ``find_longest_match`` over a range walks every old line once plus every place in the
    new text where that line also occurs: at most ``len(old) + pairs``, where ``pairs`` counts
    equal (old, new) line pairs, leaving out the lines autojunk prunes (a line in more than 1% of
    a new text of 200 lines or more). The matcher calls it at most once per matching block and
    once per gap, and there are at most ``min(len(old), len(new), pairs + 1)`` blocks. Texts that
    share few lines are cheap however long they are; the slow shapes repeat lines on both sides.
    ``popular`` names lines already left out for the whole text (:func:`popular_lines`).
    """
    if len(old) <= 1 or len(new) <= 1:
        # One line on a side: at most one pass, and at most one block. Spares a Counter per
        # tiny part between anchors, which dominated on texts of a million lines.
        return len(new) + 3 * (2 * len(old) + len(new))
    c_new = Counter(new)
    if popular:
        c_new = Counter({line: c for line, c in c_new.items() if line not in popular})
    if autojunk and len(new) >= AUTOJUNK_MIN_LINES:
        most = len(new) // 100 + 1
        c_new = Counter({line: c for line, c in c_new.items() if c <= most})
    pairs = sum(c_new.get(line, 0) for line in old)
    blocks = min(len(old), len(new), pairs + 1)
    return len(new) + (len(old) + pairs) * (2 * blocks + 1)


def aligns_quickly(parts: list[tuple[list[str], list[str]]], *, autojunk: bool = True,
                   popular: frozenset[str] = frozenset()) -> bool:
    """Whether difflib can align these (old, new) parts within the bound, summed over them."""
    return sum(align_work(o, n, autojunk=autojunk, popular=popular) for o, n in parts) <= ALIGN_MAX_WORK


def popular_lines(new: list[str], *, autojunk: bool = True, counts: Counter[str] | None = None,
                  length: int | None = None) -> frozenset[str]:
    """The lines difflib's autojunk leaves out for this whole new text: those in more than 1% of
    it, once it has 200 lines. Judged once for the whole text and applied to every part between
    anchors, or a line repeated on every row of a table would be popular in no part (each is
    under 200 lines) and every part would pay for it. ``counts`` and ``length`` let a caller
    that already counted the lines that will be aligned reuse that count, with the whole text's
    length for the threshold."""
    length = len(new) if length is None else length
    if not autojunk or length < AUTOJUNK_MIN_LINES:
        return frozenset()
    most = length // 100 + 1
    return frozenset(line for line, c in (counts or Counter(new)).items() if c > most)


def trimmed_ends(old: list[str], new: list[str]) -> tuple[int, int]:
    """How many lines the two texts share at the start, and then at the end (never overlapping)."""
    start = 0
    limit = min(len(old), len(new))
    while start < limit and old[start] == new[start]:
        start += 1
    end = 0
    while end < limit - start and old[-1 - end] == new[-1 - end]:
        end += 1
    return start, end


def anchored_parts(
    old: list[str], new: list[str], c_old: Counter[str], c_new: Counter[str]
) -> list[tuple[int, int, int, int]]:
    """The two texts cut at anchors, as ``(i1, i2, j1, j2)`` slices between them.

    Anchors are lines that occur once in each text, kept in the order of the longest run that
    is increasing in both (patience sorting, O(n log n)). They pair with each other, so only the
    slices between them need aligning; an anchor itself is unchanged and is in no slice.
    """
    where_new = {line: j for j, line in enumerate(new) if c_new[line] == 1}
    pairs = [(i, where_new[line]) for i, line in enumerate(old) if c_old[line] == 1 and line in where_new]
    # Longest run of pairs whose new positions increase (they already increase in old).
    tails: list[int] = []
    tail_at: list[int] = []
    back = [-1] * len(pairs)
    for k, (_, j) in enumerate(pairs):
        pos = bisect_left(tails, j)
        if pos == len(tails):
            tails.append(j)
            tail_at.append(k)
        else:
            tails[pos] = j
            tail_at[pos] = k
        back[k] = tail_at[pos - 1] if pos else -1
    anchors: list[tuple[int, int]] = []
    k = tail_at[-1] if tail_at else -1
    while k >= 0:
        anchors.append(pairs[k])
        k = back[k]
    anchors.reverse()
    slices = []
    prev_i = prev_j = -1
    for i, j in [*anchors, (len(old), len(new))]:
        if i - prev_i > 1 or j - prev_j > 1:  # adjacent anchors leave nothing between them
            slices.append((prev_i + 1, i, prev_j + 1, j))
        prev_i, prev_j = i, j
    return slices


def bounded_opcodes(old: list[str], new: list[str], *, autojunk: bool = True,
                    max_parts: int | None = None) -> list[Opcode] | None:
    """Opcodes turning ``old`` into ``new``, or ``None`` when aligning the changed part would
    take too long (see the module docstring), or when it has more than ``max_parts`` changed parts
    between anchors, or more than a fifth of that needing the matcher (each costs fixed work
    around the matcher). Equal runs are merged and
    indices are over the whole texts, as :meth:`difflib.SequenceMatcher.get_opcodes` gives them,
    though the alignment can differ from plain difflib's."""
    start, end = trimmed_ends(old, new)
    old_mid, new_mid = old[start:len(old) - end], new[start:len(new) - end]
    c_new_mid = Counter(new_mid)
    popular = popular_lines(new_mid, autojunk=autojunk, counts=c_new_mid, length=len(new))
    # Always cut at anchors first: exact, O(n log n), and a moved section then stays a small
    # part instead of a long one where blank lines, popular and so never starting a match,
    # leave the matcher nothing to hold on to.
    slices = anchored_parts(old_mid, new_mid, Counter(old_mid), c_new_mid)
    # A slice that did not change needs no aligning and costs nothing, nor does one that is a
    # single replacement (see _plain). Past the estimate, the matcher still runs, counting its
    # real steps and stopping at the bound: the estimate assumes every call walks the whole
    # range, which ordinary rewrites with many blank lines never do.
    # An unchanged slice costs a slice and a comparison, nothing more (a law in paragraphs between
    # blank lines, which are never anchors, has one per paragraph); a changed one costs ops and
    # lines below, and one that needs the matcher about 20 us more.
    heavy = []
    changed = 0
    for i1, i2, j1, j2 in slices:
        o, n = old_mid[i1:i2], new_mid[j1:j2]
        if o == n:
            continue
        changed += 1
        if max_parts is not None and changed > max_parts:
            return None
        if _plain(o, n):
            continue
        heavy.append((o, n))
        if max_parts is not None and len(heavy) > max_parts // 5:
            return None
    counted = not aligns_quickly(heavy, autojunk=autojunk, popular=popular)
    budget = _Budget(COUNTED_MAX_STEPS) if counted else None
    ops: list[Opcode] = []

    def add(tag: str, i1: int, i2: int, j1: int, j2: int) -> None:
        if i1 == i2 and j1 == j2:
            return
        if tag == "equal" and ops and ops[-1][0] == "equal":
            ops[-1] = ("equal", ops[-1][1], i2, ops[-1][3], j2)
        else:
            ops.append((tag, i1, i2, j1, j2))

    add("equal", 0, start, 0, start)
    prev_i = prev_j = 0
    for i1, i2, j1, j2 in slices:
        add("equal", start + prev_i, start + i1, start + prev_j, start + j1)  # the anchor between
        prev_i, prev_j = i2, j2
        a, b = old_mid[i1:i2], new_mid[j1:j2]
        if a == b:
            add("equal", start + i1, start + i2, start + j1, start + j2)
            continue
        if _plain(a, b):
            tag = "replace" if a and b else "delete" if a else "insert"
            add(tag, start + i1, start + i2, start + j1, start + j2)
            continue
        try:
            part = _opcodes(a, b, autojunk=autojunk, popular=popular, budget=budget)
        except _OutOfSteps:
            return None
        for tag, x1, x2, y1, y2 in part:
            add(tag, start + i1 + x1, start + i1 + x2, start + j1 + y1, start + j1 + y2)
    add("equal", start + prev_i, start + len(old_mid), start + prev_j, start + len(new_mid))  # anchors after
    add("equal", len(old) - end, len(old), len(new) - end, len(new))
    return ops


def _plain(a: list[str], b: list[str]) -> bool:
    """Whether a changed part needs no matcher: one side is empty, or each side is one line.
    Between anchors most parts of a text edited line by line are, and a matcher for each cost
    about 20 us, seconds over a long law."""
    return not a or not b or (len(a) == 1 and len(b) == 1)


def _opcodes(a: list[str], b: list[str], *, autojunk: bool, popular: frozenset[str],
             budget: _Budget | None) -> list[Opcode]:
    """difflib's opcodes for one part, with the page-wide popular lines left out as difflib
    leaves out its own; counted against ``budget`` when one is given.

    The part's own shared start and end are set aside first: a popular line cannot start a
    match, so a blank line beside an edited paragraph in a part of its own would otherwise be
    removed and added again (difflib keeps it by extending a match through it)."""
    head, tail = trimmed_ends(a, b)
    if head or tail:
        if autojunk and len(b) >= AUTOJUNK_MIN_LINES:
            # The estimate judged this part with its own autojunk; trimmed below 200 lines, the
            # matcher would judge none popular and could do quadratic work the estimate never saw.
            popular = popular | popular_lines(b, autojunk=True)
        inner = _opcodes(a[head:len(a) - tail], b[head:len(b) - tail], autojunk=autojunk,
                         popular=popular, budget=budget)
        shifted = [(t, x1 + head, x2 + head, y1 + head, y2 + head) for t, x1, x2, y1, y2 in inner]
        return _merged([("equal", 0, head, 0, head), *shifted,
                        ("equal", len(a) - tail, len(a), len(b) - tail, len(b))])
    if not a or not b:
        return [("delete" if a else "insert", 0, len(a), 0, len(b))] if a or b else []
    matcher = (difflib.SequenceMatcher(None, a, b, autojunk=autojunk) if budget is None
               else _CountedMatcher(a, b, autojunk, budget))
    if popular:
        b2j: dict[str, list[int]] = getattr(matcher, "b2j")  # noqa: B009 - untyped in typeshed
        bpopular: set[str] = getattr(matcher, "bpopular")  # noqa: B009
        for line in popular.intersection(b2j):
            del b2j[line]
            bpopular.add(line)
    return list(matcher.get_opcodes())


def refined_opcodes(old: list[str], new: list[str], unaligned: list[int] | None = None) -> list[Opcode] | None:
    """Opcodes for a view that shows lines side by side, or ``None`` past the bound.

    Aligned first as the stored diffs are (:func:`bounded_opcodes` with autojunk), which a page
    of blank lines or table rows cannot slow down; then each replaced block is aligned again
    matching every line, as difflib's ``ndiff`` refines its blocks, from one shared budget. A
    block left when the budget is spent is paired line by line only when both sides have the
    same length and blank lines in the same places (a rewrite in place); otherwise it is shown
    removed and then added, since pairing by position would set a blank line against a
    paragraph once one side shifts. Equal pairs inside a paired block are shown as equal.
    Such a block was NOT aligned line by line: when ``unaligned`` is given, the number of rows
    it shows as changed (paired lines that differ, or every removed and added line) is appended
    to it -- the same rows the view's changed/added/removed tally counts -- so the view can say
    so rather than present the pairing as an alignment.
    """
    ops = bounded_opcodes(old, new, autojunk=True)
    if ops is None:
        return None
    budget = _Budget(COUNTED_MAX_STEPS)
    out: list[Opcode] = []
    for tag, i1, i2, j1, j2 in ops:
        if tag != "replace":
            out.append((tag, i1, i2, j1, j2))
            continue
        a, b = old[i1:i2], new[j1:j2]
        try:
            sub = _opcodes(a, b, autojunk=False, popular=frozenset(), budget=budget)
        except _OutOfSteps:
            same_shape = len(a) == len(b) and all(
                bool(x.strip()) == bool(y.strip()) for x, y in zip(a, b, strict=True))
            if same_shape:
                # Blank where blank, text where text: a rewrite in place, paired line by line,
                # its unchanged lines kept as equal runs.
                sub = [("equal" if x == y else "replace", k, k + 1, k, k + 1)
                       for k, (x, y) in enumerate(zip(a, b, strict=True))]
                sub = [(t, k1, k2, k1, k2) for t, k1, k2, _, _ in _runs(sub)]
                if unaligned is not None:
                    unaligned.append(sum(x != y for x, y in zip(a, b, strict=True)))
            else:
                sub = [("delete", 0, len(a), 0, 0), ("insert", len(a), len(a), 0, len(b))]
                if unaligned is not None:
                    unaligned.append(len(a) + len(b))
        out += [(t, i1 + x1, i1 + x2, j1 + y1, j1 + y2) for t, x1, x2, y1, y2 in sub]
    return _merged(out)


def _runs(ops: list[Opcode]) -> list[Opcode]:
    """Adjacent opcodes of the same tag joined."""
    out: list[Opcode] = []
    for op in ops:
        if out and out[-1][0] == op[0]:
            out[-1] = (op[0], out[-1][1], op[2], out[-1][3], op[4])
        else:
            out.append(op)
    return out


def _merged(ops: list[Opcode]) -> list[Opcode]:
    """Opcodes with empty ones dropped and adjacent equal runs joined."""
    out: list[Opcode] = []
    for tag, i1, i2, j1, j2 in ops:
        if i1 == i2 and j1 == j2:
            continue
        if tag == "equal" and out and out[-1][0] == "equal":
            out[-1] = ("equal", out[-1][1], i2, out[-1][3], j2)
        else:
            out.append((tag, i1, i2, j1, j2))
    return out


class _OutOfSteps(Exception):
    """The matcher reached the bound; the caller shows something else instead."""


class _Budget:
    def __init__(self, steps: int) -> None:
        self.left = steps


class _CountedMatcher(difflib.SequenceMatcher):
    """difflib's matcher, charged before each ``find_longest_match`` with an upper bound of the
    steps that call can take, and stopped once the shared budget is spent.

    A call walks every old line of its range, every place in the new text where that line
    occurs (``b2j``, after autojunk), and extends the match it found within both ranges, so it
    costs at most ``(ahi - alo) + hits(alo, ahi) + (bhi - blo)``. Prefix sums of the hits make
    the charge constant-time.
    """

    def __init__(self, a: list[str], b: list[str], autojunk: bool, budget: _Budget) -> None:
        if len(a) + len(b) > budget.left:  # the first search alone would cost more
            raise _OutOfSteps
        self._budget = budget
        self._old, self._new = a, b
        self._hits: list[int] | None = None
        super().__init__(None, a, b, autojunk=autojunk)

    def find_longest_match(self, alo: int = 0, ahi: int | None = None,  # type: ignore[override]
                           blo: int = 0, bhi: int | None = None) -> difflib.Match:
        ahi = len(self._old) if ahi is None else ahi
        bhi = len(self._new) if bhi is None else bhi
        if self._hits is None:
            b2j: dict[str, list[int]] = getattr(self, "b2j")  # noqa: B009 - untyped in typeshed
            hits = [0]
            for line in self._old:
                hits.append(hits[-1] + len(b2j.get(line, ())))
            self._hits = hits
        self._budget.left -= (ahi - alo) + (self._hits[ahi] - self._hits[alo]) + (bhi - blo)
        if self._budget.left < 0:
            raise _OutOfSteps
        return super().find_longest_match(alo, ahi, blo, bhi)


def unified_lines(old: list[str], new: list[str], opcodes: list[Opcode], *, n: int = 3,
                  fromfile: str = "", tofile: str = "", lineterm: str = "\n") -> list[str]:
    """:func:`difflib.unified_diff`'s output for these opcodes (its own grouping and format),
    so a bounded alignment prints exactly as an unbounded one would."""
    matcher = _GivenOpcodes(opcodes)
    out: list[str] = []
    for group in matcher.get_grouped_opcodes(n):
        if not out:
            out += [f"--- {fromfile}{lineterm}", f"+++ {tofile}{lineterm}"]
        first, last = group[0], group[-1]
        out.append(f"@@ -{_range(first[1], last[2])} +{_range(first[3], last[4])} @@{lineterm}")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                out += [" " + line for line in old[i1:i2]]
                continue
            if tag in {"replace", "delete"}:
                out += ["-" + line for line in old[i1:i2]]
            if tag in {"replace", "insert"}:
                out += ["+" + line for line in new[j1:j2]]
    return out


def _range(start: int, stop: int) -> str:
    # difflib's _format_range_unified: 1-based start, and the length when it is not 1.
    beginning = start + 1
    length = stop - start
    if length == 1:
        return f"{beginning}"
    if not length:
        beginning -= 1
    return f"{beginning},{length}"


class _GivenOpcodes(difflib.SequenceMatcher):
    """A matcher whose opcodes are already known, for difflib's own hunk grouping."""

    def __init__(self, opcodes: list[Opcode]) -> None:
        super().__init__(None, [], [])
        self._given = opcodes

    def get_opcodes(self) -> list[Opcode]:  # type: ignore[override]
        return list(self._given)
