## 2026-12-24 — near-identical text: the estimate corrected, its error measured, and what the earlier method made is marked (PR #2800)

Measured on 3,000 pairs of invented 600-word texts per level (`scripts/near_dup_error_table.py`), before and after:

| True overlap | Joined at 0.7, before | after | Spread (sd) before | after |
|---|---|---|---|---|
| 10 % | 3.1 % | 0 % | 0.174 | 0.026 |
| 30 % | 10.0 % | 0 % | 0.252 | 0.041 |
| 50 % | 31.6 % | 0 % | 0.283 | 0.044 |
| 70 % | 69.5 % | 53.7 % | 0.259 | 0.040 |
| 80 % | 79.6 % | 99.6 % | 0.234 | 0.036 |
| 90 % | 89.0 % | 100 % | 0.176 | 0.027 |

A signature also costs less with numpy: 0.3 ms against 1.5 ms for 600 shingles, about 35 to 45 ms against 170 to 210 ms for 60,000
(4 vCPU cloud VM). Nothing stored holds a signature, so nothing is recomputed. What outlives the process says which method
made it: the signed claim bundle's manifest, the applied collapse, and the card (`near_identical_method`), so a pinned draft
card and a saved bulletin edition made earlier are kept as saved and marked when shown.
