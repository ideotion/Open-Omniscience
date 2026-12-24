## 2026-12-24 — a query plan says what SQLite would do today, not what the file holds

Row 1552. A check that asked `EXPLAIN QUERY PLAN` whether a table is in key order refused sound libraries: the plan also follows
`sqlite_stat1`, and `PRAGMA optimize` measures a table again only at a growth of 10 times, while `ANALYZE <index>` measures one
index alone. Two indexes of one table about 5 times apart made SQLite read a third index whole and sort it.

THE RULE: to ask about the structure, take the choice away: `NOT INDEXED` for the row id's order, `INDEXED BY` for one index. Then
ask for that statement's plan all the same: `INDEXED BY` forces the index, not its order (a column under another collation, or the
word `unordered` in the stored sizes, still sorts). A statement whose cost rests on an order names it too, or the same sizes make
it sort the whole table at every call.
