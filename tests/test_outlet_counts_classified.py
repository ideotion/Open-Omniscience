"""Every place the code counts distinct sources is classified, and a new one fails until it is (row J, R146 (b)).

Once a source is keyed on (domain, feed) one outlet can hold several sources, so "N distinct sources" has two honest
readings: N feeds (a registry fact, the size of the sources list) or N outlets (the number of voices). A gate that
STATES independence reads outlets (``src.database.outlet``); a count that is only the size of the list says it counts
feeds wherever a user can read it.

SCOPE, stated because absence is weaker evidence than presence: the scan finds ``distinct(<x>.source_id)`` calls,
``<query over x.source_id>.distinct()`` method calls and ``len()`` of a set/set-comprehension built from ``source_id``.
It also finds ``len()`` of a set built from an evidence entry's ``"source"`` LABEL (a briefing lead's count read that way until
the chips moved to outlets). A distinct count keyed on a source NAME written some other way, is invisible to it; the per-gate sibling tests in ``tests/test_outlet_independence.py`` are what pin the gates themselves.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Raw SQL distinct on source_id that is mapped to outlets in Python before any threshold or finding reads it.
OUTLET_MAPPED = {
    ("src/analytics/supergroup_rising.py", "_distinct_sources_windowed"): "the distinct source ids are mapped to outlets in Python before they are counted",
    ("src/analytics/supergroup_stats.py", "_distinct_source_count"): "the breadth every galaxy and group is ranked by (the Observatory radius): source ids mapped to outlets before the count",
    ("src/analytics/emergence.py", "find_manufactured_emergence"): "the per-keyword distinct source ids are mapped to outlets before the born-wide gate reads them",
    ("src/analytics/copypasta.py", "find_copypasta"):
        "the ``source`` it counts is ``OutletMap.label`` (the outlet's oldest source's name), one label per outlet",
    ("src/signals/coordination.py", "detect_coordination"):
        "its only caller (src/integrity/actors.py) hands it documents labelled by ``OutletMap.label``, so a label is an outlet",
    ("src/analytics/recycled_claim.py", "find_recycled_claims"):
        "the ``source`` it counts is ``OutletMap.label``, one label per outlet (the recycled-claim gate reads outlets)",
    ("src/briefing/producers.py", "_recent_spread"):
        "R732's rising floor: the mentions' source ids are mapped to outlets (``OutletMap.key``) before the >=2 outlets gate reads them",
    ("src/analytics/story_propagation.py", "find_story_propagation"):
        "the active-source list is mapped to each outlet's oldest source before the language ubiquity ratio reads it",
}

# Feed-level counts, each with why a feed is the right unit. "caveat" = a user-visible count that carries
# FEEDS_NOT_OUTLETS (pinned per surface below); "registry" = a count of rows of the sources list, never a voice claim;
# "per_feed" = a per-feed behaviour measure whose numerator and denominator are both feed counts;
# "named_limit" = a count that reads feeds where it states independence, a KNOWN limit recorded in OPEN_QUEUE, not a verdict.
FEED_LEVEL = {
    ("src/analytics/passport.py", "corpus_passport"): ("caveat", "a descriptive size of the selection"),
    ("src/api/reporting.py", "_count_articles_and_sources"): ("caveat", "what the bundle holds (the review plan, row 1135 chunked count): one item per article, its source named"),
    ("src/timemap/datestore.py", "upcoming_deduced"): ("caveat", "breadth of a mentioned date, descriptive"),
    ("src/analytics/queries.py", "corpus_sources"): ("caveat", "how many feed rows the matched set spans, beside a table of those same rows cut to its biggest (row 395); a size, never a voice count"),
    ("src/analytics/claim_workspace.py", "_corpus_source_facets"): ("registry", "which countries, languages and source types the sources list holds, a presence test against the trail, never a voice count"),
    ("src/catalog/qualification.py", "admission_audit"): ("registry", "sources collection can reach vs sources the audit accounts for"),
    ("src/analytics/concentration.py", "find_flooded_topics"): ("per_feed", "a flood is one feed's share; the ubiquity ratio compares feeds with feeds"),
    ("src/analytics/concentration.py", "find_buried_topics"): ("per_feed", "breadth gate on per-feed shares, feeds on both sides"),
}

# A ``.distinct()`` over a query that mentions ``source_id`` which COUNTS NO SOURCES at all (a list of ids to act on, a
# presence test, distinct article ids or verdicts); each says what it is, so a real count cannot hide among them.
NOT_A_SOURCE_COUNT = {
    ("src/analytics/queries.py", "ring_country_article_ids"): "distinct ARTICLE ids; source_id appears only in the join",
    ("src/analytics/store.py", "catch_up_source_counters"): "the ids whose counters a pass end recounts",
    ("src/analytics/store.py", "_sources_created_since"): "the ids whose counters a pass end recounts (its created_at half, row 1117)",
    ("src/backup/merge.py", "_touched_source_ids"): "the ids whose counters a restore recounts",
    ("src/bulletin/evidence.py", "period_source_rows"): "distinct (source type, domain) rows listed for licence review, one per domain already",
    ("src/reporting/dossier_evidence.py", "_signals"): "distinct (domain, source type) pairs of the bundled articles, turned into licence signals; nothing is counted",
    ("src/catalog/off_site.py", "sweep"): "the ids of the sources new articles belong to, which the off-site rule then checks",
    ("src/catalog/qualification.py", "qualification_queue"): "ids that have an attempt, an anti-join for the queue",
    ("src/catalog/qualification.py", "stamp_curated_catalog"): "ids already judged, an anti-join for the stamp",
    ("src/catalog/qualification_export.py", "_curated_stamp_ids"): "ids carrying the curated stamp, the export's selector",
    ("src/catalog/qualification_integrity.py", "_inversion_candidates"): "rows whose newest verdict disagrees with their status, a repair list",
    ("src/catalog/qualification_integrity.py", "qualification_integrity_report"): "ids with a judging attempt, the report's own registry count",
    ("src/discovery/source_trail.py", "_qualification_basis"): "the distinct VERDICTS one source has, not a count of sources",
}

# Modules whose gates state independence, coordination or convergence: each reads the outlet key.
OUTLET_GATES = [
    "src/analytics/laundering.py", "src/integrity/actors.py", "src/integrity/collapse.py", "src/bulletin/stories.py",
    "src/analytics/copypasta.py", "src/analytics/recycled_claim.py", "src/analytics/convergence.py",
    "src/analytics/story_propagation.py", "src/api/link_analysis.py", "src/analytics/emergence.py",
    "src/analytics/supergroup_rising.py", "src/discovery/cited_sources.py", "src/analytics/supply_chain_ripple.py",
    "src/analytics/claim_workspace.py", "src/analytics/source_quality.py", "src/analytics/source_audit.py",
]


class _Sites(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path, self.stack, self.found = path, [], set()
        self.tracked: dict[str, set[str]] = {}    # scope -> names bound to a set of source ids or feed labels

    def _scope(self, node) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

    @staticmethod
    def _mentions_source_id(node: ast.AST) -> bool:
        return any(isinstance(n, ast.Attribute) and n.attr == "source_id" for n in ast.walk(node))

    @staticmethod
    def _unwrap(node: ast.AST) -> ast.AST:
        """``sorted({...})``, ``list({...})`` and ``tuple({...})`` count what the set inside them holds."""
        while (isinstance(node, ast.Call) and getattr(node.func, "id", None) in {"sorted", "list", "tuple"}
               and node.args):
            node = node.args[0]
        return node

    @classmethod
    def _is_built_set(cls, node: ast.AST) -> bool:
        node = cls._unwrap(node)
        return isinstance(node, (ast.Set, ast.SetComp)) or (
            isinstance(node, ast.Call) and getattr(node.func, "id", None) == "set")

    @classmethod
    def _elements(cls, node: ast.AST) -> list[ast.AST]:
        """The ELEMENT expressions of a built set (``{d["source"] for d in docs if d["source"]}`` is a set of ``d["source"]``;
        its filter is not what it counts), or the node itself when the shape is not one of those."""
        node = cls._unwrap(node)
        if isinstance(node, ast.SetComp):
            return [node.elt]
        if isinstance(node, ast.Set):
            return list(node.elts)
        if isinstance(node, ast.Call) and node.args:
            inner = node.args[0]
            if isinstance(inner, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
                return [inner.elt]
            if isinstance(inner, (ast.List, ast.Tuple, ast.Set)):
                return list(inner.elts)
        return [node]

    def _counts_sources(self, node: ast.AST) -> bool:
        return any(self._mentions_source_id(e) or self._mentions_feed_label(e) for e in self._elements(node))

    def _track(self, target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            self.tracked.setdefault(".".join(self.stack), set()).add(target.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        # ``names = {d["source"] for d in docs}`` and, later, ``len(names)``: the same count, written in two statements.
        if self._is_built_set(node.value) and self._counts_sources(node.value):
            for target in node.targets:
                self._track(target)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None and self._is_built_set(node.value) and self._counts_sources(node.value):
            self._track(node.target)
        self.generic_visit(node)

    @staticmethod
    def _mentions_feed_label(node: ast.AST) -> bool:
        """``x.get("source")`` or ``x["source"]``: the display LABEL of a feed, which a briefing card's evidence carries
        (a count of those is a count of feeds, however it reads)."""
        for n in ast.walk(node):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and n.args
                    and isinstance(n.args[0], ast.Constant) and n.args[0].value == "source"):
                return True
            if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and n.slice.value == "source":
                return True
        return False

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
        scope = ".".join(self.stack)
        if name == "distinct" and any(isinstance(a, ast.Attribute) and a.attr == "source_id" for a in node.args):
            self.found.add((self.path, scope))
        if name == "distinct" and not node.args and isinstance(f, ast.Attribute) and self._mentions_source_id(f.value):
            # ``session.query(X.source_id).filter(...).distinct()`` -- the same count written as a method call (Opus read,
            # finding 3: the argument-only shape missed it, and with it the Observatory's breadth).
            self.found.add((self.path, scope))
        if name == "add" and isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and node.args:
            # ``seen = set()`` ... ``seen.add(d["source"])`` ... ``len(seen)``
            if self._mentions_source_id(node.args[0]) or self._mentions_feed_label(node.args[0]):
                self._track(f.value)
        if name == "len" and node.args:
            arg = node.args[0]
            if self._is_built_set(arg) and self._counts_sources(arg):
                self.found.add((self.path, scope))
            elif isinstance(arg, ast.Name) and arg.id in self.tracked.get(scope, set()):
                self.found.add((self.path, scope))
        self.generic_visit(node)


def _sites() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for p in sorted((ROOT / "src").rglob("*.py")):
        v = _Sites(p.relative_to(ROOT).as_posix())
        v.visit(ast.parse(p.read_text(encoding="utf-8")))
        found |= v.found
    return found


def test_every_distinct_source_count_is_classified_and_nothing_stale_is_listed():
    classified = set(OUTLET_MAPPED) | set(FEED_LEVEL) | set(NOT_A_SOURCE_COUNT)
    found = _sites()
    assert not found - classified, (
        f"a distinct-source count the classification does not know: {sorted(found - classified)} -- count outlets "
        "(src.database.outlet.outlet_expr / OutletMap) if it states independence, else add it to FEED_LEVEL with a "
        "reason and, where a user can read it, the FEEDS_NOT_OUTLETS sentence")
    assert not classified - found, f"classified but no longer in the code (stale): {sorted(classified - found)}"
    assert all(reason.strip() for reason in OUTLET_MAPPED.values())
    assert all(reason.strip() for reason in NOT_A_SOURCE_COUNT.values())
    assert all(kind in {"caveat", "registry", "per_feed", "named_limit"} and why.strip() for kind, why in FEED_LEVEL.values())


@pytest.mark.parametrize("path", OUTLET_GATES)
def test_a_gate_that_states_independence_reads_the_outlet_key(path):
    assert "src.database.outlet" in (ROOT / path).read_text(encoding="utf-8"), path


def test_the_scan_sees_a_raw_count_and_a_set_count(tmp_path):
    """The guard fails when the guard goes: both detectable shapes are found in a synthetic module."""
    tree = ast.parse(
        "def a(q, func, Article):\n    return func.count(func.distinct(Article.source_id))\n"
        "def b(rows):\n    return len({r.source_id for r in rows})\n")
    v = _Sites("x.py")
    v.visit(tree)
    assert v.found == {("x.py", "a"), ("x.py", "b")}
    label = ast.parse("def d(card):\n    return len({e.get('source') for e in card.evidence})\n"
                      "def e(card):\n    return len(set(x['source'] for x in card.evidence))\n"
                      "def f(card):\n    return len({x.get('outlet') for x in card.evidence})\n")
    v = _Sites("w.py")
    v.visit(label)
    assert v.found == {("w.py", "d"), ("w.py", "e")}   # a feed-label count goes red; an outlet count does not
    method = ast.parse("def c(db, M):\n    return db.query(M.source_id).filter(M.x).distinct()\n")
    v = _Sites("y.py")
    v.visit(method)
    assert v.found == {("y.py", "c")}


def test_the_scan_sees_a_name_then_len_and_a_sorted_set_and_an_add_but_not_an_outlet_set():
    """The shapes a count hides in once it is not one expression: bound to a name first, wrapped in sorted(), built by .add."""
    tree = ast.parse(
        "def a(docs):\n    names = {d['source'] for d in docs}\n    return len(names)\n"
        "def b(docs):\n    return len(sorted({d['source'] for d in docs}))\n"
        "def c(docs):\n    seen = set()\n    for d in docs:\n        seen.add(d['source'])\n    return len(seen)\n"
        "def d(docs):\n    names = {d['outlet'] for d in docs}\n    return len(names)\n"
        "def e(docs):\n    names = {d['source'] for d in docs}\n    return len(docs)\n")
    v = _Sites("z.py")
    v.visit(tree)
    assert v.found == {("z.py", "a"), ("z.py", "b"), ("z.py", "c")}


def test_every_caveat_classified_count_carries_the_sentence_on_its_surface():
    """Static half: the module that builds the count names the sentence. The runtime half is per surface, below."""
    from src.database.outlet import FEEDS_NOT_OUTLETS

    assert "not outlets" in FEEDS_NOT_OUTLETS and "several" in FEEDS_NOT_OUTLETS
    for (path, _fn), (kind, _why) in FEED_LEVEL.items():
        if kind == "caveat":
            assert "FEEDS_NOT_OUTLETS" in (ROOT / path).read_text(encoding="utf-8"), path
