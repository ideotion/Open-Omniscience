## 2026-12-27 — a bulk insert into a table with a text index is a random walk over the disk, and the read nobody looked at was the bigger half

A 1.8M-article restore onto an external hard disk spent 41 h in ONE insert (15M words into `keywords`), at 9 % of one core. Every
speed test of that step had run on an SSD, where a random read costs what a sequential one does, so nothing showed it.

WHAT WAS FOUND, by counting disk operations on a drive throttled to 1,200 of them a second (ten times a hard
disk's rate, for a store of one tenth the size). Two costs, not one: (a) each word is filed at a
random leaf of two text indexes; (b) "is this word here already, in this language?" went through an index that does not hold the
language, so every known word cost one more random read OF THE TABLE. Measured (encrypted synthetic store at one tenth of the field's
sizes, throttled drive): 1,019 s before; sorting each window by term, ALONE, was no gain at all (1,213 s); sorted with windows three times
as wide, 546 s; and with (b) answered from a second index that already existed (`idx_keyword_language` holds the row id too, so
`language = ? AND id = ?` never opens the table), 202 s. The first guess, "sort it", was worth nothing by itself.

THE RULES. (1) For a statement that touches an index per row, ask in what ORDER the rows arrive, and whether every column its lookup reads
is IN the index (`EXPLAIN QUERY PLAN` must say COVERING). (2) `ORDER BY` in a subquery of `INSERT ... SELECT` does nothing for the lookups
unless it carries `LIMIT -1`: SQLite may fold the subquery away and sort last. (3) Row ids that SQLite
gives out follow the insert order, and something reads them: here a carried article's top word is the lowest id among equal counts, so the first
version of this change renamed the top word of 3 articles in 9. Number the rows first, in the old order, and insert them under those numbers. (4) Once a window is sorted its cost is one pass over the
index, whatever it holds, so window size becomes a speed lever; it was not one before.

HOW TO MEASURE IT WITHOUT A HARD DISK (needs root and cgroup v1): an ext4 image on `losetup --direct-io=on`, `blkio.throttle.{read,write}_iops_device`
on that loop device, `memory.limit_in_bytes` so the page cache cannot hold the store, and every size divided by the same number (rows,
windows, caches, cache limit). `/sys/block/loopN/stat` counts the operations, which do not depend on how busy the machine is. It says nothing
about real head movement, so the count is the evidence and the seconds are an illustration.

`_merge_keywords` in `src/backup/merge.py`; `tests/test_merge_keywords_sorted_filing.py` pins the plans and the identical result.
