## 2026-12-24 — A library option named like the fix can store a worse fact than the fault

- **A library's option that is named like the fix can store a worse fact than the fault (audit A13a-15, 2026-12-24).** The
  finding asked for htmldate's `deferred_url_extractor=True`, so that a date in the web address no longer wins over the
  page. Measured on a small table of page shapes, it left JSON-LD and `<time>` dates at midnight (htmldate reads only their
  day), and it stored the MODIFIED time as the publication time where a dated address stood beside only
  `article:modified_time`: a wrong moment that looks exact, in place of a right day. Run the proposed one-line fix over every
  shape the library branches on before taking it, including the shape where the current behaviour is right.
