"""R1046 (docket row 1090): a signed or exported artefact built from the library never leaves part of it out in silence.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Once a library is split into the main file and segment files (row 409, written only by the opt-in fast import, R1040),
every reader that queries ``articles`` or its satellite tables directly sees the main file alone. For a figure on screen the
page says so ("N articles not included yet", row 1082). For a file that LEAVES the app -- a signed evidence bundle, a claim
trail, a bulletin edition or archive, an encrypted backup, a graph export -- a gap is not acceptable (R1046): such an
artefact covers every file or is refused with the reason. Surfaces that cover every file (the article export through
``_query_articles``, the volume backup with its segment members) do not call this gate.

WITH NO SEGMENT FILE NOTHING CHANGES: :func:`library_is_split` is False for every library today (segment writing is off),
so every gated surface behaves exactly as before.
"""

from __future__ import annotations

import logging

from fastapi import HTTPException

_LOG = logging.getLogger(__name__)

#: The refusal texts, translation keys (the page translates them through the ``i18n`` flag; an API client reads the
#: English). Plain words, never "segment" (invariant #8).
REFUSAL = (
    "Your library is now stored in several parts, and this export can read only the main part so far. "
    "It is not made, so that it never leaves articles out without saying so."
)
REFUSAL_BACKUP = (
    "Your library is now stored in several parts, and this backup can copy only the main part. "
    "It is not made: use Export / Backup, which copies every part it can read and lists in its summary any part it could not."
)


def library_is_split() -> bool:
    """True when segment files exist (open, or known to exist while closed). False for every library with one file."""
    from src.analytics.corpus_files import segments_closed_with_files
    from src.database import segment_open, segment_search

    # Fails closed: what this process last read of the registry can be older than the files (a segment sealed by an import
    # that has not reopened the set yet), so a segment file in the corpus folder decides alone. One directory listing.
    # Any error while looking counts as split: the artefact is then refused with the reason, never made with a gap.
    try:
        return bool(
            segment_search.active() is not None
            or segments_closed_with_files()
            or segment_open.segment_files_present()
        )
    except Exception as exc:  # noqa: BLE001 - fail closed, whatever the reason
        # The class name only: an error's text can carry a path.
        _LOG.warning("split check failed (%s): treated as split, so exports refuse", type(exc).__name__)
        return True


#: What an article-derived file covers, said in the file itself (R1046, row 1082). Plain words, never "segment" (#8).
COVERS_WHOLE = "whole library"
COVERS_MAIN = "main part only: the library is stored in several parts and this file does not count the others"


def covers() -> str:
    """The ``library_covers`` value for a file built from the main part's articles: :data:`COVERS_MAIN` when the library
    is split (or the check fails: fails closed, as :func:`library_is_split`), :data:`COVERS_WHOLE` otherwise."""
    return COVERS_MAIN if library_is_split() else COVERS_WHOLE


def refuse_when_split(*, backup: bool = False) -> None:
    """Raise a 409 carrying :data:`REFUSAL` (or :data:`REFUSAL_BACKUP`) when the library is split; return otherwise."""
    if library_is_split():
        raise HTTPException(status_code=409, detail={"error": REFUSAL_BACKUP if backup else REFUSAL, "i18n": True,
                                                     "reason": "library_split"})
