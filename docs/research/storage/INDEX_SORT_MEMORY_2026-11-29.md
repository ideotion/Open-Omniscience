# Memory an index build over keyword_mentions holds (row 495, 2026-11-29)

**What this answers.** `src/analytics/bulk_build.py` asks `RAM_BYTES_PER_MENTION = 96` bytes of free memory per mention row
before it rebuilds the dropped mention indexes (the row 407 window and its heal). Its comment said the sort itself needs about
41 bytes a row. This page measures that figure again, because the comment was the evidence for the gate.

**Method.** `CREATE INDEX ix_mention_covering ON keyword_mentions (keyword_id, article_id, count, observed_on)`. The covering
index is the widest the window drops, and it is the peak, because each index is built on its own. Each build ran in a
FRESH child process, so the resident high-water mark (`VmHWM`) starts at that process's baseline. The table shows the
child's `VmHWM` after the build minus its value before. The setup:

- the app's connection settings: WAL, `synchronous=NORMAL`, `cache_size` 64 MiB and `temp_store=MEMORY` (R825: a FILE sort
  spills the keys in plaintext);
- SQLCipher 4 (`sqlcipher3`); the key is handed to the child over a pipe, never on the command line;
- synthetic rows, 98 mentions per article, keyword ids uniform over 300,000 unless noted;
- a cloud container with 4 CPUs and 15 GB RAM.

| store | rows | build s | added MB | bytes a row, cache included |
|---|---|---|---|---|
| encrypted, 16 KiB pages | 2,000,000 | 3.1 | 187 | 98.0 |
| encrypted, 16 KiB pages | 5,000,000 | 9.7 | 370 | 77.6 |
| encrypted, 16 KiB pages | 10,000,000 | 22.3 | 675 | 70.8 |
| encrypted, 16 KiB pages | 20,000,000 | 49.4 | 1,285 | 67.4 |
| plaintext, 16 KiB pages | 10,000,000 | 18.9 | 675 | 70.8 |
| encrypted, 4 KiB pages | 10,000,000 | 23.6 | 677 | 71.0 |
| encrypted, 16 KiB pages, Zipf keyword skew | 10,000,000 | 14.9 | 675 | 70.8 |

**Reading.** The added memory is a fixed part plus a part per row. The fixed part is about the connection's 64 MiB page
cache. The per-row part is about 64 bytes, and it is flat across page size, encryption and keyword skew. The slope between
10M and 20M rows is (1,285 - 675) MB / 10M = 61 bytes a row. The earlier figure of about 41 bytes was read at 2 to 3M rows,
where the fixed part is most of the total. How its baseline was taken is not recorded, so this page does not explain the
difference; it replaces the figure.

**What the gate keeps.** 96 bytes a row is 1.5 times the measured 64. The page cache is not in that per-row figure: it is
bounded and already inside the running app's resident set, the same reasoning `src/database/article_indexes.py` gives for
its own gates. So the gate stays 96 (ruled with Plan, row 495). `tests/test_bulk_rebuild_memory_gate_row495.py` pins that
96 stays at least 1.4 times the measured sort.

**What it does not cover.** Memory another program takes while the sort runs. Rows far wider than these, such as a
mention row carrying a long `extractor` string: the covering index holds four small columns, so a row's width does not
reach the sort.
