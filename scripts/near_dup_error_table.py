#!/usr/bin/env python3
"""
How often the near-identical-text detector is wrong, measured against the true overlap.

Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

For each level of true overlap it builds pairs of invented 600-word texts (four shared blocks between text of their own,
words drawn from a made-up vocabulary of 50,000), runs them through the app's own shingling, signature and banding, and
counts the pairs the app would join at each threshold it uses (0.5, 0.6, 0.7). The true overlap is the exact Jaccard index
of the two texts' word 5-shingle sets. The first pairs of each level also go through ``near_duplicate_clusters`` itself, and
the script stops if the two ever disagree. No database, no network; the same seed gives the same table.

    python scripts/near_dup_error_table.py [--pairs 3000] [--seed 0] [--jobs 4]

The table in docs/USER_MANUAL.md ("How near-identical text is found, and how often it is wrong") is this script's output.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from random import Random
from statistics import fmean, pstdev

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.signals.near_dup import (  # noqa: E402
    _lsh_candidate_pairs,
    jaccard_estimate,
    minhash_signature,
    near_duplicate_clusters,
    shingles,
)

LEVELS = (0.0, 0.1, 0.3, 0.5, 0.7, 0.8, 0.9, 1.0)
THRESHOLDS = (0.5, 0.6, 0.7)
WORDS = 600
BLOCKS = 4
_CHECKED = 25  # pairs per level that also go through near_duplicate_clusters


def make_pair(rng: Random, overlap: float) -> tuple[str, str]:
    """Two texts of ``WORDS`` words whose shingle sets overlap by about ``overlap`` (the caller measures how much)."""
    # A shared run of w words shares w - 4 shingles, and each text has WORDS - 4 of them.
    shared = 2 * (WORDS - 4) * overlap / (1 + overlap)
    if overlap >= 1:
        own = [f"w{rng.randrange(50_000)}" for _ in range(WORDS)]
        return " ".join(own), " ".join(own)
    block = round(shared / BLOCKS) + 4 if shared else 0
    rest = WORDS - BLOCKS * block
    runs = [[f"w{rng.randrange(50_000)}" for _ in range(block)] for _ in range(BLOCKS)]

    def text() -> str:
        out: list[str] = []
        for i in range(BLOCKS + 1):
            gap = rest // (BLOCKS + 1) + (1 if i < rest % (BLOCKS + 1) else 0)
            out += [f"w{rng.randrange(50_000)}" for _ in range(gap)]
            if i < BLOCKS:
                out += runs[i]
        return " ".join(out)

    return text(), text()


def measure(level: float, pairs: int, seed: int) -> dict:
    """``pairs`` pairs at one level: the true overlap, the estimate's spread, and the share joined at each threshold."""
    rng = Random(f"{seed}-{level}")
    true: list[float] = []
    est: list[float] = []
    joined = dict.fromkeys(THRESHOLDS, 0)
    for n in range(pairs):
        a, b = make_pair(rng, level)
        sa, sb = shingles(a), shingles(b)
        true.append(len(sa & sb) / len(sa | sb))
        sigs = {"a": minhash_signature(sa), "b": minhash_signature(sb)}
        e = jaccard_estimate(sigs["a"], sigs["b"])
        est.append(e)
        candidate = bool(_lsh_candidate_pairs(sigs, 32, 4))
        for th in THRESHOLDS:
            hit = candidate and e >= th
            joined[th] += hit
            if n < _CHECKED and hit != bool(near_duplicate_clusters({"a": a, "b": b}, threshold=th).clusters):
                raise SystemExit(f"the pair test and near_duplicate_clusters disagree at overlap {level}, threshold {th}")
    off = sorted(abs(e - t) for e, t in zip(est, true, strict=True))
    return {
        "level": level, "pairs": pairs, "true": fmean(true), "mean": fmean(est), "sd": pstdev(est),
        "min": min(est), "max": max(est), "off95": off[int(0.95 * (len(off) - 1))],
        "joined": {th: joined[th] / pairs for th in THRESHOLDS},
    }


def table(rows: list[dict]) -> str:
    out = ["| True overlap | Estimate: mean (spread) | Lowest to highest | 19 in 20 within | Joined at 0.5 | at 0.6 | at 0.7 |",
           "|---|---|---|---|---|---|---|"]
    for r in rows:
        out.append(
            f"| {100 * r['true']:.0f} % | {r['mean']:.3f} ({r['sd']:.3f}) | {r['min']:.2f} to {r['max']:.2f} | "
            f"{r['off95']:.3f} | " + " | ".join(f"{100 * r['joined'][th]:.1f} %" for th in THRESHOLDS) + " |")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="Measure the near-identical-text detector's wrong joins and missed copies.")
    ap.add_argument("--pairs", type=int, default=3000, help="pairs per level of overlap")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args()
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        rows = list(pool.map(measure, LEVELS, [args.pairs] * len(LEVELS), [args.seed] * len(LEVELS)))
    print(f"{args.pairs} pairs per level, {WORDS}-word invented texts, seed {args.seed}\n")
    print(table(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
