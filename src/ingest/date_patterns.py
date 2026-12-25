"""
The two text patterns of htmldate 1.10 that match across a gap in the page's text, with that gap's length bounded.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

htmldate looks for author-written dates ("updated: 3.4.2026", "(c) 2019-2026") in the whole page. Its release 1.11.0 lets such a gap be at
most 9 characters (99 after a copyright sign); the range this app installs is 1.10.x (registry entry ``htmldate-dates``), so the same
bounds are put on its patterns here, once, when :mod:`src.ingest.extract` is imported: before the app reads any page. Nothing else
of htmldate is changed, and a date whose gap is within the bound is read as before.

The change is made on the patterns' own text, and only where that text is the one it was written for. A pattern with any other text is left
alone and :data:`BOUNDED` is False; ``tests/test_date_patterns.py`` is red then.
"""

from __future__ import annotations

import logging
import re
from types import ModuleType

import htmldate.core as _core
import htmldate.extractors as _extractors

_LOG = logging.getLogger(__name__)

#: module, name, how many gaps the pattern has, ((their text in 1.10, their text in 1.11), ...)
_GAPS: tuple[tuple[ModuleType, str, int, tuple[tuple[str, str], ...]], ...] = (
    (_extractors, "TEXT_PATTERNS", 6, (("(?:[ :])*?", "[ :]{0,9}?"), (" *?", " {0,9}?"), (" *(?:", " {0,9}(?:"))),
    (_core, "COPYRIGHT_PATTERN", 1, ((r"\D*", r"\D{0,99}"),)),
)


def bound_date_patterns() -> bool:
    """Put the bounds on; True when every pattern is bounded afterwards (also when it already was)."""
    done = True
    installed = {"TEXT_PATTERNS": getattr(_extractors, "TEXT_PATTERNS", None), "COPYRIGHT_PATTERN": getattr(_core, "COPYRIGHT_PATTERN", None)}
    for module, name, expected, gaps in _GAPS:
        pattern = installed[name]
        if not isinstance(pattern, re.Pattern):
            done = False
            continue
        text = pattern.pattern
        for old, new in gaps:
            text = text.replace(old, new)
        if sum(text.count(new) for _old, new in gaps) != expected:
            done = False
        elif text != pattern.pattern:
            setattr(module, name, re.compile(text, pattern.flags))
    if not done:
        _LOG.warning("not all of htmldate's date patterns are the ones this app was tested with; those are left as they are")
    return done


#: Whether the installed htmldate has every one of these gaps bounded.
BOUNDED = bound_date_patterns()
