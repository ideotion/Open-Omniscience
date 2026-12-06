"""
The site name glued to an article title ("Headline | Outlet", "Outlet: Headline"), removed only when it is provably the site.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 803 (field diagnostics 2026-12-06): on the instances read, about a fifth to a third of stored titles carried the outlet
name after (rarely before) a separator. The title is the library's (``trafilatura``'s metadata title: og:title, else the
``<title>`` element or the single h1), and the app kept it as given (``extract._clean`` only trims). Whether the library cuts a
site suffix depends on its version, and the versions differ: the field instances ran 2.3.1, ``requirements.lock`` pins 2.1.0,
and only 2.4.0 strips a trailing site name itself (a last segment that loosely names the site); none cuts a leading
"Outlet: ". The rule is the app's own here, so it is the same whatever version is installed.

THE RULE, precision first. A TRAILING affix is cut only when, folded (Unicode compatibility form, combining marks dropped,
case-folded, only letters and digits kept), it EQUALS one of the names the app can prove belong to the site: the catalogue's
source name (with and without its trailing "(Country)" marker), the page's own ``og:site_name``, the fetched host, the
source's domain, their registrable domain and that domain's first label (``example.co.uk`` -> ``example``). A LEADING affix
is cut only on the DECLARED names, the catalogue's source name and ``og:site_name``, never on a name derived from the host: a
leading "Word: " is the commonest headline shape there is ("Breaking: ...", "Ukraine: talks resume"), and a host label that
happens to be that word ("ukraine.test") proves nothing. Never a partial or fuzzy match: "Example" is not cut from a site
named "Example Daily". Only the very start or the very end, behind a separator, and at most one of each. What remains must
still be a headline: two words or more, or, in a script written without spaces (Chinese, Japanese, Thai, ...), four
characters or more; otherwise the title is left whole. So "Outlet | Home" stays as it is (a page title, not a headline with a
suffix), and a title that mentions the outlet inside the headline ("Staff strike at Example Daily") is never touched, having
no separator before the name.

NOT covered, said so: a headline that genuinely ends with the outlet's own name after a dash ("Ten years of - Example Daily"
on Example Daily's site) loses it; a site name the page does not declare and the catalogue spells differently (a translated
name) is not recognised, and that title keeps its affix. Applies to new articles only; stored titles are not rewritten.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from src.catalog.normalize import registrable_domain
from src.catalog.publicsuffix import registrable_domain_psl

# A separator AFTER the headline: a dash, bar, dot or arrow with spaces on both sides; a bar (also full-width) or an
# underscore (common in Chinese page titles) with or without spaces. A hyphen without spaces is a compound word.
_SUFFIX_SEP = re.compile(r"\s+[|\-–—·•~»›]{1,2}\s+|\s*[|｜︱_＿]\s*|\s+[－—]\s*|\s*[－]\s+")
# A separator BEFORE the headline: the same, plus a colon followed by a space or a full-width colon ("Outlet: Headline").
_PREFIX_SEP = re.compile(_SUFFIX_SEP.pattern + r"|\s*:\s+|\s*：\s*")
# The catalogue's human-authored origin marker, "Name (Country)".
_TRAILING_PARENS = re.compile(r"\s*\([^()]*\)\s*$")


def _fold(text: str) -> str:
    """Case, accents, punctuation and spacing ignored; letters of every script kept."""
    decomposed = unicodedata.normalize("NFKD", text)
    kept = (ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return "".join(ch for ch in "".join(kept).casefold() if ch.isalnum())


def _unspaced(ch: str) -> bool:
    """A character of a script written without spaces between words."""
    cp = ord(ch)
    return (
        0x0E00 <= cp <= 0x0EFF  # Thai, Lao
        or 0x1000 <= cp <= 0x109F  # Myanmar
        or 0x1780 <= cp <= 0x17FF  # Khmer
        or 0x3040 <= cp <= 0x30FF  # Hiragana, Katakana
        or 0x3400 <= cp <= 0x4DBF  # CJK extension A
        or 0x4E00 <= cp <= 0x9FFF  # CJK unified ideographs
        or 0xF900 <= cp <= 0xFAFF  # CJK compatibility ideographs
        or 0x20000 <= cp <= 0x3FFFF  # CJK extensions B and later
    )


def _is_headline(rest: str, names: set[str]) -> bool:
    """What is left after the cut is still a headline, not a fragment or another name."""
    words = [w for w in rest.split() if any(ch.isalnum() for ch in w)]
    if not words or _fold(rest) in names:
        return False
    if len(words) >= 2:
        return True
    return sum(1 for ch in words[0] if ch.isalnum() and _unspaced(ch)) >= 4


def declared_site_names(*, source_name: str | None, site_name: str | None) -> set[str]:
    """The folded names the catalogue or the page DECLARES for the site: the only ones a leading cut accepts."""
    raw: list[str] = []
    if source_name:
        raw += [source_name, _TRAILING_PARENS.sub("", source_name)]
    if site_name:
        raw.append(site_name)
    return {folded for folded in (_fold(name) for name in raw) if len(folded) >= 2}


def site_names(
    *, source_name: str | None, site_name: str | None, url: str | None, domain: str | None
) -> set[str]:
    """Every folded name that provably belongs to this site: the declared ones and those of its host (module docstring)."""
    raw: list[str] = []
    for where in (url, domain):
        host = registrable_domain(where)
        if not host:
            continue
        raw.append(host)
        registered = registrable_domain_psl(host, include_private=False)
        if registered:
            raw += [registered, registered.split(".")[0]]
    derived = {folded for folded in (_fold(name) for name in raw) if len(folded) >= 2}
    return derived | declared_site_names(source_name=source_name, site_name=site_name)


def strip_site_name(title: str | None, names: Iterable[str], *, leading: Iterable[str] = ()) -> str | None:
    """``title`` without a leading or trailing site name, when one is provably there; otherwise ``title`` unchanged.

    ``names`` (all of :func:`site_names`) may be cut at the end; only ``leading`` (:func:`declared_site_names`) at the start.
    All are already folded.
    """
    known = set(names)
    declared = set(leading)
    if not title or not (known or declared):
        return title
    result = title
    # The end: the LAST separator whose tail is a name (a name may itself hold a separator: "Example - Daily").
    for sep in reversed(list(_SUFFIX_SEP.finditer(result))):
        head, tail = result[: sep.start()], result[sep.end():]
        if _fold(tail) in known:
            if _is_headline(head, known):
                result = head
            break
    # The start: the FIRST separator whose head is a name.
    for sep in _PREFIX_SEP.finditer(result):
        head, rest = result[: sep.start()], result[sep.end():]
        if _fold(head) in declared:
            if _is_headline(rest, known | declared):
                result = rest
            break
    return result.strip() or title
