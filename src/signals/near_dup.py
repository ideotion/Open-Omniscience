"""
Near-duplicate detection — MinHash signatures + LSH banding (pure, sub-quadratic).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The cheap, honest way to ask "is this the *same story* as that one?" without heavy
ML: represent each document by the set of its word **shingles**, estimate the
Jaccard similarity of two sets with a **MinHash** signature, and find candidate
near-duplicate pairs in roughly linear time with **Locality-Sensitive Hashing**
(banding) instead of comparing every pair.

This is a *structural* measurement — overlap of text — never a judgement of truth or
quality. The 1000th copy of a wire story is *not new*; that is simply true, and it is
all this module claims. It is the seed of the echo/syndication cards and (with timing
+ infrastructure fingerprints in :mod:`coordination`) of §6 actor-collapse.

Everything here is pure: deterministic hashing, no DB, no network, fully unit-tested.
"""

from __future__ import annotations

import hashlib
import re
import threading
from array import array
from collections import OrderedDict
from collections.abc import Collection, Hashable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from random import Random

# The hash family behind the signature: each shingle hash is mixed once (``_mix64``, a bijection on 64 bits), then slot i
# takes the smallest (a_i * mixed + b_i) mod 2^64, a_i odd. Multiplication that wraps at 64 bits is what makes each slot a
# shuffle of its own; numpy wraps in uint64 and the pure-Python path masks, so both give the same numbers and clusters
# never depend on which optional deps are installed.
#
# From 2026-06-12 to 2026-12-24 (0.2.0 to 0.6.0) the family was (a*x + b) mod (2^61 - 1) with a, b < 2^31 and x cut to 32
# bits. That product hardly ever passes the modulus, so a slot was a straight line, not a shuffle: one shingle, the
# smallest, decided about half of the 128 slots. The estimate was right on average and 6 to 7 times too spread out: at the
# 0.7 threshold it joined 30 % of the pairs that shared half their text and missed 20 % of those that shared four fifths.
# scripts/near_dup_error_table.py measures both kinds of error; tests/test_near_dup_error_rates.py pins them.
_MASK64 = (1 << 64) - 1
_MIX_1 = 0xBF58476D1CE4E5B9
_MIX_2 = 0x94D049BB133111EB
#: Elements hashed at a time on the numpy path, so a long law text never builds one matrix of 128 x all its shingles.
_BLOCK = 4096

#: The name of this way of finding near-identical text, recorded where a result outlives the process (a signed claim
#: bundle, an applied collapse). A record without it was made by the earlier family above. Change it whenever a change
#: here could join or part different texts.
NEAR_DUP_METHOD = "minhash128-mix64-2"

try:  # optional accelerator (the analysis extra); identical math either way
    import numpy as _np
except ImportError:  # pragma: no cover - exercised on core-only installs
    # The optional-accelerator idiom: the name is a module when present and None
    # when absent, which no single annotation expresses.
    _np = None  # type: ignore[assignment]

_WORD_RE = re.compile(r"\w+", re.UNICODE)

_CAVEAT = (
    "Near-duplication measures *text overlap* (shared word-shingles), not meaning, "
    "truth or quality. High overlap means the wording is shared (syndication, copy-"
    "paste, light rewrite); it never implies either copy is right or wrong. MinHash "
    "estimates Jaccard similarity: in tests, 19 estimates in 20 were within 0.09 of the "
    "true overlap, so a pair close to the threshold can fall on either side of it."
)


def shingles(text: str, k: int = 5) -> set[int]:
    """Hashed word k-shingles of ``text`` (a set of 64-bit ints).

    Word-level (not char-level) shingles are robust to whitespace/markup and cheap.
    Texts shorter than ``k`` words fall back to the bag of their words so a short
    headline still yields *some* signal rather than an empty set.
    """
    words = _WORD_RE.findall(text.lower())
    if not words:
        return set()
    if len(words) < k:
        return {_h64(w) for w in words}
    out: set[int] = set()
    for i in range(len(words) - k + 1):
        out.add(_h64(" ".join(words[i : i + k])))
    return out


def shared_word_ngrams(
    docs: dict[str, str],
    *,
    k: int = 8,
    min_docs: int = 2,
    max_phrases: int = 200,
) -> list[dict]:
    """Verbatim ``k``-word phrases that appear in at least ``min_docs`` DISTINCT documents.

    Unlike :func:`shingles` (which *hashes* word k-shingles for MinHash), this keeps the
    phrase TEXT, so a caller can SHOW the copied span — the seed of the copypasta /
    shared-talking-point card. Consecutive shared k-grams within a document are merged into
    the longest contiguous phrase, and each reported phrase carries the documents that
    contain it IN FULL (the intersection of its constituent k-grams' document sets), so a
    copied sentence is reported once as its whole text rather than as many overlapping
    windows. A phrase wholly contained (word-aligned) in a longer reported phrase over the
    same-or-fewer documents is dropped.

    Returns ``[{"phrase", "n_docs", "doc_ids"}]`` sorted by ``n_docs`` desc. Pure: no DB,
    no network; case-folded and whitespace-normalised via the shared word tokeniser. This
    is a *structural* measurement — shared text — never a judgement of intent or truth.
    """
    if k < 1 or min_docs < 2:
        return []
    toks = {d: _WORD_RE.findall(t.lower()) for d, t in docs.items()}
    gram_docs: dict[tuple[str, ...], set[str]] = {}
    for d, ws in toks.items():
        for i in range(len(ws) - k + 1):
            gram_docs.setdefault(tuple(ws[i : i + k]), set()).add(d)

    def _shared(g: tuple[str, ...]) -> bool:
        return len(gram_docs.get(g, ())) >= min_docs

    # Walk each document, merging maximal runs of consecutive shared k-grams into spans.
    spans: dict[str, set[str]] = {}
    for ws in toks.values():
        n = len(ws)
        i = 0
        while i <= n - k:
            if not _shared(tuple(ws[i : i + k])):
                i += 1
                continue
            j = i
            while j + 1 <= n - k and _shared(tuple(ws[j + 1 : j + 1 + k])):
                j += 1
            words = ws[i : j + k]
            # Documents containing the WHOLE span = intersection of its k-grams' doc sets.
            common: set[str] = set.intersection(
                *(gram_docs[tuple(words[t : t + k])] for t in range(len(words) - k + 1))
            )
            if len(common) >= min_docs:
                spans.setdefault(" ".join(words), set()).update(common)
            i = j + 1

    # Sort + dedup over (phrase, docs) TUPLES — keeping the heterogeneous result dicts
    # out of the comparison logic so the keys stay precisely typed (str / set[str]) —
    # then build the result dicts at the very end. A phrase fully contained (word-
    # aligned) in a longer one over the same-or-fewer documents is dropped.
    ordered = sorted(spans.items(), key=lambda kv: (-len(kv[0]), -len(kv[1])))
    kept: list[tuple[str, set[str]]] = []
    for phrase, ds in ordered:
        rp = f" {phrase} "
        if any(rp in f" {kp} " and ds <= kds for kp, kds in kept):
            continue
        kept.append((phrase, ds))
    kept.sort(key=lambda kv: (-len(kv[1]), -len(kv[0])))
    return [
        {"phrase": p, "n_docs": len(ds), "doc_ids": sorted(ds)} for p, ds in kept[:max_phrases]
    ]


def _h64(s: str) -> int:
    """A stable 64-bit hash of a string (blake2b, not Python's salted hash())."""
    return int.from_bytes(hashlib.blake2b(s.encode("utf-8"), digest_size=8).digest(), "big")


@lru_cache(maxsize=8)
def _hash_family(num_perm: int, seed: int = 0) -> tuple[tuple[int, int], ...]:
    """``num_perm`` deterministic (a, b) pairs, both 64-bit and a odd. Cached: the family is pure in (num_perm, seed)."""
    rng = Random(seed)
    return tuple((rng.getrandbits(64) | 1, rng.getrandbits(64)) for _ in range(num_perm))


def _mix64(x: int) -> int:
    """A bijection on 64 bits that spreads every input bit over the whole word (the splitmix64 finaliser). Shingle hashes
    are well spread already; keyword ids, which the skeleton tier hashes, are small and close together."""
    x = ((x ^ (x >> 30)) * _MIX_1) & _MASK64
    x = ((x ^ (x >> 27)) * _MIX_2) & _MASK64
    return x ^ (x >> 31)


def minhash_signature(elements: set[int], num_perm: int = 128, *, seed: int = 0) -> list[int]:
    """MinHash signature of a set of 64-bit ints: for each slot, the smallest hash of any element.

    An empty set yields a sentinel signature (every slot ``_MASK64``). Vectorised through numpy when available; the
    pure-Python fallback computes the identical numbers (parity is unit-tested), so results never depend on optional
    dependencies.
    """
    family = _hash_family(num_perm, seed)
    if not elements:
        return [_MASK64] * num_perm
    if _np is not None:
        u = _np.uint64
        x = _np.fromiter(elements, dtype=u, count=len(elements))
        x ^= x >> u(30)
        x *= u(_MIX_1)
        x ^= x >> u(27)
        x *= u(_MIX_2)
        x ^= x >> u(31)
        ab = _np.asarray(family, dtype=u)  # (num_perm, 2)
        best = _np.full(num_perm, _MASK64, dtype=u)
        for i in range(0, len(x), _BLOCK):  # array arithmetic on uint64 wraps at 2^64, which is the hash
            hashed = ab[:, 0:1] * x[_np.newaxis, i : i + _BLOCK]
            hashed += ab[:, 1:2]
            _np.minimum(best, hashed.min(axis=1), out=best)
        return best.tolist()
    mixed = [_mix64(x) for x in elements]
    return [min((a * x + b) & _MASK64 for x in mixed) for a, b in family]


#: Row 1065 (audit D5-4): the MinHash signature of a text, kept for the process so a text is shingled and hashed once.
#: Home's first load ran two passes over overlapping sets of recent articles (the coordination card and the reprint
#: collapse of the latest list), and every cache expiry paid them again; the shingling was nearly all of it. A signature
#: is a pure function of (text, num_perm, seed), so the cache can never change an answer, only skip the work. Keyed by a
#: 128-bit digest of the text (not the article id: an article whose text changes gets a new entry, never a stale one).
#: Stored as an unsigned 64-bit array, about 1 KB each at 128 permutations, so the bound below is about 8 MB.
_SIG_CACHE_MAX = 8192
_sig_cache: OrderedDict[tuple[bytes, int, int], array] = OrderedDict()
_sig_lock = threading.Lock()


def cached_signature(text: str, num_perm: int = 128, *, seed: int = 0) -> list[int]:
    """``minhash_signature(shingles(text), num_perm, seed=seed)``, computed once per distinct text in this process."""
    key = (hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest(), num_perm, seed)
    with _sig_lock:
        hit = _sig_cache.get(key)
        if hit is not None:
            _sig_cache.move_to_end(key)
            return hit.tolist()
    sig = minhash_signature(shingles(text), num_perm, seed=seed)
    with _sig_lock:
        _sig_cache[key] = array("Q", sig)
        if len(_sig_cache) > _SIG_CACHE_MAX:  # one in, at most one out: no loop under the lock (tests/test_loop_heads_reach.py)
            _sig_cache.popitem(last=False)
    return sig


def jaccard_estimate(sig_a: list[int], sig_b: list[int]) -> float:
    """Estimate Jaccard similarity as the fraction of equal signature slots."""
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 0.0
    equal = sum(1 for x, y in zip(sig_a, sig_b, strict=False) if x == y)
    return equal / len(sig_a)


@dataclass
class DuplicateCluster:
    """A set of document ids whose texts are mutually near-duplicate."""

    members: list[str]
    representative: str  # earliest/most-central member id (caller-defined)
    avg_similarity: float = 0.0
    evidence: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "members": self.members,
            "representative": self.representative,
            "size": len(self.members),
            "avg_similarity": round(self.avg_similarity, 4),
            "evidence": self.evidence,
        }


@dataclass
class NearDupResult:
    method: str
    n: int  # documents considered
    threshold: float
    clusters: list[DuplicateCluster] = field(default_factory=list)
    caveat: str = _CAVEAT

    def to_dict(self) -> dict:
        return {
            "method": self.method,
            "n": self.n,
            "threshold": self.threshold,
            "clusters": [c.to_dict() for c in self.clusters],
            "caveat": self.caveat,
        }


def _lsh_candidate_pairs(
    signatures: dict[str, list[int]], bands: int, rows: int
) -> set[tuple[str, str]]:
    """Candidate near-duplicate id pairs via LSH banding (sub-quadratic)."""
    buckets: dict[tuple, list[str]] = {}
    for doc_id, sig in signatures.items():
        for b in range(bands):
            band = tuple(sig[b * rows : (b + 1) * rows])
            buckets.setdefault((b, band), []).append(doc_id)
    pairs: set[tuple[str, str]] = set()
    for ids in buckets.values():
        if len(ids) < 2:
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                # See coordination._actors: an explicit ordered pair, because
                # tuple(sorted(...)) is tuple[str, ...] and this set holds pairs.
                # Named id_a/id_b, not a/b: `b` is the band index in the enclosing
                # loop, and reusing it would give one name two types again.
                id_a, id_b = ids[i], ids[j]
                pairs.add((id_a, id_b) if id_a <= id_b else (id_b, id_a))
    return pairs


def _connected_components(nodes: set[str], edges: set[tuple[str, str]]) -> list[set[str]]:
    """Union-find over confirmed near-dup edges → clusters."""
    parent = {n: n for n in nodes}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in edges:
        parent[find(a)] = find(b)
    comps: dict[str, set[str]] = {}
    for n in nodes:
        comps.setdefault(find(n), set()).add(n)
    return [c for c in comps.values() if len(c) > 1]


# Memo for repeat clustering of the SAME documents within a process: the Home
# briefing refresh runs the pass several times over one recent-news window
# (echo_chamber + lonely_signal + story_lineage — audit finding F-005). The
# function is pure, so identical inputs may return the cached result; the key
# fingerprints the full content + parameters, and results are copied out so a
# caller can never mutate the cache.
_MEMO_MAX = 8
#: The per-pair drop compares every pair exactly; the reader passes 13 docs.
PAIR_MODE_MAX = 64
_memo: OrderedDict[bytes, NearDupResult] = OrderedDict()


def _fingerprint(docs: dict[str, str], params: tuple) -> bytes:
    h = hashlib.blake2b(digest_size=16)
    h.update(repr(params).encode())
    for doc_id in sorted(docs):
        h.update(doc_id.encode("utf-8", "replace"))
        h.update(b"\x00")
        h.update(docs[doc_id].encode("utf-8", "replace"))
        h.update(b"\x01")
    return h.digest()


def _copy_result(r: NearDupResult) -> NearDupResult:
    return NearDupResult(
        method=r.method,
        n=r.n,
        threshold=r.threshold,
        clusters=[
            DuplicateCluster(
                members=list(c.members),
                representative=c.representative,
                avg_similarity=c.avg_similarity,
                evidence=[dict(e) for e in c.evidence],
            )
            for c in r.clusters
        ],
    )


def near_duplicate_clusters(
    docs: dict[str, str],
    *,
    threshold: float = 0.7,
    num_perm: int = 128,
    bands: int = 32,
    rows: int = 4,
    seed: int = 0,
    group_of: Mapping[str, Hashable] | None = None,
    group_drop: Mapping[Hashable, Collection[int]] | None = None,
) -> NearDupResult:
    """Cluster ``{id: text}`` into near-duplicate groups.

    LSH proposes candidate pairs (cheap); each candidate is *confirmed* only when its
    MinHash-estimated Jaccard ≥ ``threshold``. Measured (scripts/near_dup_error_table.py): the
    estimate is off by at most about 0.09 for 19 pairs in 20, so at 0.7 a pair that shares half its
    text is not joined and a pair that shares nine tenths is; a pair AT the threshold is a coin toss.
    ``bands * rows`` must equal ``num_perm``.

    ``group_of`` and ``group_drop`` leave out, PER PAIR, the text the pair's outlets repeat on their
    pages (field test 2026-11-14 row 67, see :mod:`src.analytics.outlet_furniture`): ``group_of``
    maps a doc id to its group (its source), ``group_drop`` a group to the shingles it repeats. A
    shingle only one page of the pair carries is left out when that page's own outlet repeats it (a
    template the copy elsewhere lacks); a shingle both pages carry is left out only when BOTH outlets
    repeat it. So two pages of one outlet are compared without its template, while a footer or a
    story one outlet learned never splits or hides its copy at another outlet, and two sister sites
    that BOTH learned their shared template are not copies of each other through it (when only one
    learned it, it is kept, as before this rule). A doc without a group drops nothing. Each pair has its own sets, so this mode compares every pair exactly (no MinHash, no
    LSH) and refuses more than ``PAIR_MODE_MAX`` docs. A pair where either side has nothing left is
    not compared: two emptied pages are not copies of each other.
    """
    if bands * rows != num_perm:
        raise ValueError(f"bands*rows ({bands * rows}) must equal num_perm ({num_perm})")

    pair_mode = group_of is not None or group_drop is not None
    if pair_mode and len(docs) > PAIR_MODE_MAX:
        raise ValueError(f"the per-pair drop compares every pair exactly: at most {PAIR_MODE_MAX} docs, got {len(docs)}")
    drop_key: tuple = ()
    if pair_mode:  # a call with a drop never shares a memo entry with one without
        groups = dict(group_of or {})
        drops = {g: frozenset(v) for g, v in (group_drop or {}).items() if v}
        drop_key = (
            "pair",
            tuple(sorted((d, repr(groups[d])) for d in docs if d in groups)),
            tuple(sorted((repr(g), tuple(sorted(v))) for g, v in drops.items())),
        )
    key = _fingerprint(docs, (threshold, num_perm, bands, rows, seed, drop_key))
    cached = _memo.get(key)
    if cached is not None:
        _memo.move_to_end(key)
        return _copy_result(cached)

    edges: set[tuple[str, str]] = set()
    sims: dict[tuple[str, str], float] = {}
    if pair_mode:
        sets = {doc_id: shingles(text) for doc_id, text in docs.items()}
        none: frozenset[int] = frozenset()
        both: dict[tuple[str, str], frozenset[int]] = {}
        ids = sorted(docs)
        for i, a in enumerate(ids):
            da = drops.get(groups[a], none) if a in groups else none
            for b in ids[i + 1 :]:
                db = drops.get(groups[b], none) if b in groups else none
                if da is db or da == db:
                    d2 = da
                else:
                    gk = (repr(groups.get(a)), repr(groups.get(b)))
                    if gk not in both:
                        both[gk] = da & db
                    d2 = both[gk]
                shared = len((sets[a] & sets[b]) - d2)
                only_a = len((sets[a] - sets[b]) - da)
                only_b = len((sets[b] - sets[a]) - db)
                if not (shared + only_a) or not (shared + only_b):
                    continue
                s = shared / (shared + only_a + only_b)
                if s >= threshold:
                    edges.add((a, b))
                    sims[(a, b)] = s
    else:
        signatures = {doc_id: cached_signature(text, num_perm, seed=seed) for doc_id, text in docs.items()}
        empty = [_MASK64] * num_perm  # a text with no word has nothing to share: two of them are not copies
        signatures = {d: sig for d, sig in signatures.items() if sig != empty}
        for a, b in _lsh_candidate_pairs(signatures, bands, rows):
            s = jaccard_estimate(signatures[a], signatures[b])
            if s >= threshold:
                edges.add((a, b))
                sims[(a, b)] = s

    clusters: list[DuplicateCluster] = []
    for comp in _connected_components(set(docs), edges):
        members = sorted(comp)
        member_sims = [sims[p] for p in sims if p[0] in comp and p[1] in comp]
        avg = sum(member_sims) / len(member_sims) if member_sims else 0.0
        clusters.append(
            DuplicateCluster(
                members=members,
                representative=members[0],
                avg_similarity=avg,
            )
        )
    clusters.sort(key=lambda c: (-len(c.members), -c.avg_similarity))

    result = NearDupResult(
        method=(
            f"exact Jaccard over word 5-shingles, each pair without the text its sources repeat; pairs at ≥ {threshold}"
            if pair_mode
            else f"MinHash({num_perm} hashes) + LSH({bands}×{rows} banding); pairs confirmed at estimated Jaccard ≥ "
            f"{threshold}. In tests, 19 estimates in 20 were within 0.09 of the true overlap"
        ),
        n=len(docs),
        threshold=threshold,
        clusters=clusters,
    )
    _memo[key] = _copy_result(result)
    while len(_memo) > _MEMO_MAX:
        _memo.popitem(last=False)
    return result
