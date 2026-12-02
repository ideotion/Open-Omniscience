# First-bump list: what lands once the user says "the import finished"

Kept by Plan; last updated 2026-11-30 20:22Z. Every item below is built (or designed) and held. Each one either rebuilds an index, adds a column that needs filling, or changes how articles are analysed. Any of those would force a corpus-wide rework while the user's import is still running (holds R725-R727, R412). When the import is done, they land together in one version bump, so the corpus is re-analysed once rather than several times.

| Row | What it is | What the user gains |
|---|---|---|
| 491 | A wider index on keyword mentions (draft PR, lane I) | The keyword Groups view opens about 8x faster on a large corpus: 4.99 s down to 0.61 s at 1M articles. Undated counts go from 1.12 s to 0.32 s. |
| 487 | A stored, accent- and case-folded sort key for titles and sources (design note lane-o/row487/, held; needs a 1M copy run and schema review) | Sorting by title or source puts accented names where a reader expects them, e.g. "Élections législatives" next to other E titles instead of after Z, the same in search and browse. It is not language-aware collation (Swedish Å still files under A). |
| 420 | The Sudachi tokenizer for Japanese instead of Janome (lane O) | Japanese articles are analysed about 11x faster: 36.9 ms down to 3.3 ms per article. Japanese keywords come out somewhat differently. |
| 540 | Greek month names in dates (patch in lane-o/row540/) | Dates written with Greek capital month names before punctuation, such as "5 ΜΑΡΤΙΟΣ.", are found instead of missed. |
| 552 | Tested library versions for every install (R880, R882, R883). Lifts the fresh-install-only gate and moves the lock to simplemma 2.0.0 and py3langid 0.4.0 | Every install, new or updated, runs the same tested text-analysis libraries. Backups then carry between computers instead of being re-analysed. simplemma 2.0.0 fixes about 33 word-form errors on the reference set. |
| 562 | A packed per-article keyword summary (design note only; lane O; needs a 1M measurement and schema review first) | Explore's keyword list over a large search result could drop from about 12 s (measured 12-01 on 100k articles of a 300k-article synthetic encrypted test corpus with all its indexes, R886) to an estimated few seconds. The estimate is unmeasured; the result is exact either way. |
| 563 | Language-detection gate recalibrated per language for py3langid 0.4.0 (R884, R885; drafted aa10c623b, lane F) | On installs made since about September, short Indonesian, Chinese and Arabic articles get a language again instead of none. Fewer neighbouring languages are mistaken for supported ones: out-of-set mistakes drop from 863 to 412 on the test set. |
| 564 | Norwegian label mapping (rides with 563) | Norwegian Bokmål articles always get the same language code (nb). Today they are split between "no" and "nb". |

All of these ride one bump, INDEXER_VERSION 3 -> 4. The cost the user sees is one re-analysis of the whole corpus after updating.
| 574 | Window totals kept beside the day counts, updated a day at a time, so Home's trending skips a per-window sort (design note lane-o/row573/NOTE-573-574.md; lane O) | Home's trending list could open in about 1-1.5 s instead of about 12 s on a large corpus (estimate from a 300k-article synthetic encrypted test corpus; unmeasured until built). Results identical. |
