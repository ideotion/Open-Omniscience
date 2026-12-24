## 2026-12-24 — an article's day is not always the day something was published: a tracked law's is the day it was read

Every tracked law is also a corpus article, and an article with no publication date takes the day it was collected. With 23
laws nobody saw it. Collecting a country's laws (row 1367) reads thousands within days, so every legal word would have
"surged" on the collection days: trending, timelines, the map over a period, rising groups, all of them figures about days.
The fix (R1179, ruling 4) leaves law texts out when those figures are READ, and says how many under each view; nothing
stored changes, so no rebuild was needed.

THE RULE: before a new source can add articles in number, ask what its articles' day means, and look at every figure
about days with that in mind. A small trial hides it; the bulk load is when it lies.

ALSO, from the same change: a button drawn by a renderer does nothing until its function's name is in BOTH lists of
`src/static/oo-on.js` (names, and names per event). The node tests of the renderer were green while every button on the
real page was dead; one walk in a real browser found it in a minute.
