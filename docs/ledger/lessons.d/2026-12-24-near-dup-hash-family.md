## 2026-12-24 — a hash family shrunk for speed kept the right average and lost its spread, and every test looked at one pair

On 2026-06-12 the MinHash family of `src/signals/near_dup.py` was cut from 61-bit to 31-bit multipliers so numpy could do
the arithmetic in 64 bits. (a·x + b) mod (2^61 − 1) with a, b < 2^31 and x < 2^32 passes the modulus at most three times, so each "permutation"
was nearly a straight line and one shingle decided about half of the 128 slots. The estimate stayed right ON AVERAGE and
became 6 to 7 times too spread out: at 0.7 it joined 32 % of the pairs that share half their text and missed 11 % of those that
share nine tenths. It shipped from 0.2.0 on. The tests passed throughout: they checked numpy against pure Python (both ran the
same bad family) and one pair against a range of 0.35 to 0.9.

THE RULE: an estimator is tested for its SPREAD, over a few hundred pairs at several true values, against the
theoretical spread, not for one value. A speed change to a hash, a sample or a sketch is measured the same way before and
after. Parity between two implementations proves that they agree, never that either is right.
`tests/test_near_dup_error_rates.py` pins it; `scripts/near_dup_error_table.py` prints the table.

(PR #2800.)
