## 2026-12-24 — a window of the mentions is read by article, never by day or by word

Row 1535. Five pages each grouped the same weeks of `keyword_mentions`, through `ix_mention_date_keyword` or by word. Each took 10 to 50 s
at 100,000 to 300,000 synthetic articles, and more memory than time explained.

- The time was not in the grouping. Every column the index lacks (`article_id`, `source_id`, `count`, `country`) costs one look into the
  largest table of the library, at a place decided by when the article was stored: 1.5 million mentions of 37 days took 23 s of processor
  time by day and 3 s by article, on an encrypted library. Read the profile's `fetchall`, not the SQL, before changing the arithmetic.
- All mentions of an article carry the same day, source, country and city: `store.index_article` writes them together. So ONE mention
  per article answers for those, and `ix_mention_article_count` alone (article, count, word) gives the words. This holds as long as
  nothing writes those columns one mention at a time.
- An article's date can be filled in after it was analysed (a restore), so the articles of a window are those dated OR first stored in it,
  and the mention's own day decides.
- A count over ALL mentions minus the few left out beats asking each mention whether it is left out: 6 s instead of 45 s for the map's coverage.
- Before designing a table for "keep the answer", look for who already computes it on a schedule. Home's refresh did, four times over;
  keeping its answers in memory needed no table, no backup rule and no deletion rule.

THE RULE: a new read of a window of mentions goes through `src/analytics/window_pass.py`, or says in its docstring why it cannot.
