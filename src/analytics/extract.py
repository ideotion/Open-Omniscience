"""
Pluggable keyword & entity extraction (offset-aware).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Turns an article body into ``ExtractedTerm``s carrying their occurrence count and
the char offset of their first occurrence (so the surrounding sentence can be
shown later, sliced from the stored article text). Two honest backends:

  * **BaselineExtractor** (core, no deps): topical n-gram *terms* (stopword-filtered,
    lowercased) PLUS *entities* detected as stand-alone ALL-CAPS **acronyms** only
    (WHO, NATO, USA). Title-Case was dropped as an entity signal — it is anglocentric
    and wrong for a multilingual corpus (German capitalises every noun; Romance
    languages capitalise sentence starts; Arabic/CJK have no case). A person/org/
    location ``kind`` comes only from a supplied gazetteer / spaCy; an unvouched
    acronym gets the honest generic kind ``entity``. Best for space-delimited scripts;
    it does not pretend to segment CJK/Arabic.
  * **SpacyExtractor** (opt-in ``[nlp]`` extra): real PERSON/ORG/GPE/LOC entities
    from a local spaCy model, reusing the baseline for topical terms. Constructed
    only if spaCy + a model are installed; callers fall back to baseline otherwise.

Every term records which extractor produced it; an entity ``kind`` is a
"labelled-by-X" assertion, never asserted as ground truth.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from html import unescape
from pathlib import Path

import yaml

from src.analytics import lemma as _lemma_mod
from src.analytics.lemma import extraction_lemma_enabled
from src.analytics.managed import normalize_lang
from src.analytics.segmentation import segment
from src.services.stopwords import stopwords_manager
from src.utils.markup_blocks import (
    find_style_script_opener,
    has_html_comment,
    strip_html_comments,
    strip_style_script,
)
from src.utils.safe_yaml import load_safe_yaml

# A word token: starts with a (unicode) letter, may contain letters, marks,
# apostrophes and hyphens. Digits-only / punctuation tokens are ignored.
# Indic combining marks (Unicode category Mn/Mc): dependent vowel signs (matras),
# the virama, anusvara/visarga/candrabindu, nukta. Python's stdlib `\w` does NOT
# match these (they're Marks, not alphanumerics), so "सरकार" used to split at the ा
# matra into "सरक"+"र" — Hindi/Bengali keywords were mangled, not merely unstoplisted
# (field test 2026-06-22). Allowing them ONLY as word CONTINUATIONS is additive: no
# Latin/Cyrillic/Greek/Arabic token uses these codepoints, so those scripts are
# byte-unchanged. (Other Indic/Thai scripts have the same need but are out of scope —
# zh/ja stay unsegmented regardless.)
_DEVANAGARI_MARKS = "ऀ-ःऺ-ॏ॑-ॗॢॣ"
_BENGALI_MARKS = "ঁ-ঃ়া-্ৗৢৣ"
# Arabic-script combining marks (harakat/tashkeel, superscript alef, Quranic signs):
# category Mn — NOT matched by \w, so a *diacritized* Persian/Urdu/Arabic word would
# split at a mark exactly like the Devanagari matra bug. Allowed ONLY as word
# CONTINUATIONS, which is additive: undiacritized text (the common news case — the
# fa/ur samples tokenise whole with or without this) is byte-unchanged; this only
# JOINS a token a mark would otherwise split, never splits one. Defined with \u
# escapes in a NORMAL string (the literal mark glyphs are hard to embed) then
# interpolated into the raw char class, mirroring the Devanagari/Bengali ranges.
_ARABIC_MARKS = "ؐ-ًؚ-ٰٟۖ-ۜ۟-۪ۤۧۨ-ۭ"
_WORD_RE = re.compile(
    rf"[^\W\d_][\w'’\-{_DEVANAGARI_MARKS}{_BENGALI_MARKS}{_ARABIC_MARKS}]*", re.UNICODE
)

_DEFAULT_MAX_TERMS = 80
_DEFAULT_MAX_ENTITIES = 80
_MIN_TERM_LEN = 3
# A word segmenter (zh/ja/th) yields SHORT real words — 中国 (China), 政策 (policy),
# 日本 (Japan) are 2 characters — so the Latin 3-char minimum would drop most of them.
# A space-less script has no 1-char function words to protect against (the stoplist +
# per-language filtering handle 了/的/は/を), so 2 is the honest floor there.
_MIN_SEG_TERM_LEN = 2
# CJK ideographs + kana + Hangul syllables + Thai — the scripts the 2-char floor is for.
# A LATIN token in a segmented doc (a stray "vs"/"ai"/"eu") keeps the 3-char floor, so
# lowering the floor for real CJK/Thai words never leaks 2-letter Latin junk.
_CJK_THAI_RE = re.compile(r"[぀-ヿ㐀-鿿가-힣฀-๿豈-﫿]")


def _term_floor(word: str, segmented: bool) -> int:
    """Minimum length for a candidate term: 2 for a CJK/Thai word in a segmented doc,
    3 otherwise (the Latin floor). Per-TOKEN, not per-document, so a Latin token inside
    a CJK article is still held to 3."""
    return _MIN_SEG_TERM_LEN if (segmented and _CJK_THAI_RE.search(word)) else _MIN_TERM_LEN

# --------------------------------------------------------------------------- #
# Markup strip at the extraction chokepoint (field diagnostics 2026-06-21)
# --------------------------------------------------------------------------- #
# When a stored article body still carries raw HTML/CSS — a pre-2026-06-20 .eml
# import, or any fetch path that kept markup — the word tokenizer mints `div`,
# `span`, `max-width`, `font-size` … as "keywords" (the live log showed a 36.5k
# unknown-language junk bucket dominated by exactly these). The web scrape path
# is clean (trafilatura), but we defend at the ONE place every path passes
# through — keyword extraction — so a re-index cleans existing rows regardless of
# which path stored the markup, and any future leak is caught by construction.
#
# A real tag is `<`/`</` immediately followed by a tag-name letter, ending in a
# whitespace/`/`/`>`-bounded close: this matches `<div>`, `<div class="x">`,
# `<br/>`, `</p>` but NOT an angle-bracketed URL `<https://x>` or prose like
# "x < y > z", so clean text is left byte-for-byte identical (keyword offsets
# into the stored body stay exact).
# The <style>/<script> BLOCK strip is deliberately NOT one regex. The obvious
# pattern -- `<(style|script)\b[^>]*>.*?</\1\s*>` -- is QUADRATIC on an unclosed
# opener: the lazy `.*?` expands to end-of-document looking for a closer that is
# not there, and the engine then restarts that scan from the NEXT opener, so a
# document with K openers costs K*N. MEASURED at the real size of the article
# that wedged a field re-index (412,351 chars): 138.3 s worst case, 25.7 s for
# realistic unclosed-<script> spam, against 0.004 s for the same volume of
# well-formed markup -- a ~350x cliff that depends only on whether the closers
# happen to be there. It is reached by ordinary broken HTML, not by a crafted
# input, and it is unbounded work inside `index_article`.
#
# `_strip_style_script` below walks each opener forward ONCE and retires a tag
# that has no closer left, so a pathological document is one linear pass instead
# of K of them: 138.3 s -> 0.030 s (4,648x) and 25.7 s -> 0.007 s (3,988x),
# byte-identical output on 19 hand-written shapes and 20,000 randomised ones.
# HONEST COST: on WELL-FORMED style-heavy markup it is ~10 ms slower per 412 KB
# than the C-level `re.sub` (0.015 s vs 0.004 s), because it pays two Python-level
# searches per block. Trading 10 ms on the healthy path for 138 s on the broken
# one is the whole point; both numbers are stated so the trade stays visible.
# 2026-11-13 (audit recheck P2): the opener and the comment were the same class one step away,
# and still K*N -- ``<!--.*?-->`` (lazy closer) and the opener's ``[^>]*>`` searched with
# ``.search``: MEASURED 0.63 s -> 1.92 s for 80 -> 160 KB of ``<!--`` and 0.11 -> 0.48 s for
# 35 -> 70 KB of ``<style `` with no ``>``, on this path every collected page runs through. The
# whole HTML family now lives in ``src.utils.markup_blocks`` (the newsletter strip had all three).
_MARKUP_TAG_RE = re.compile(r"</?[a-zA-Z][\w-]*(\s[^<>]*?)?/?>", re.DOTALL)
_MARKUP_ENTITY_RE = re.compile(r"&[#a-zA-Z][#a-zA-Z0-9]*;")


def _strip_style_script(text: str, repl: str = " ") -> str:
    """Replace every complete ``<style>``/``<script>`` BLOCK with ``repl``.

    Linear in the length of ``text``. Two cursors, and the distinction between
    them is the whole correctness argument: ``copied`` is how far the OUTPUT has
    been written, ``scan`` is where the next search starts. An opener whose tag
    can no longer close must advance only ``scan`` -- advancing ``copied`` too
    would silently swallow the text before it, which is exactly the bug a
    randomised differential test caught in the first draft of this function.

    An unmatched opener retires its tag for the remainder of the document: if
    there is no ``</style>`` after position p there is none after any q > p, so
    every later ``<style`` can be skipped without re-scanning. That is what turns
    K scans into one.
    """
    # DELEGATED 2026-09-07. The loop this used to hold was correct and was also the
    # only copy of it, which is why the same K*N bomb was still sitting in
    # `plain_from_wikitext` a month later: a fix in one module does not propagate
    # itself to a sibling, only a shared primitive does. Behaviour is unchanged --
    # `strip_blocks` retires on the CLOSER's pattern rather than the tag name, and
    # each tag here has its own closer, so the families partition identically.
    return strip_style_script(text, repl)


def _has_markup(text: str) -> bool:
    """Cheap, precise gate: True only when an actual strip would change ``text``.

    The style/script arm tests for an OPENER, never a whole block: the block form
    carries the quadratic described above, and this is only an existence check.
    It cannot widen the gate in practice -- any opener is itself matched by
    ``_MARKUP_TAG_RE``, which is evaluated first.
    """
    return bool(
        _MARKUP_TAG_RE.search(text)
        or find_style_script_opener(text) is not None
        or has_html_comment(text)
        or _MARKUP_ENTITY_RE.search(text)
    )


def strip_markup(text: str) -> str:
    """Drop HTML/CSS markup from ``text``; return it unchanged when there is none.

    Order matters (the email ``_strip_html`` lesson): <style>/<script> BLOCKS go
    first (their CSS/JS must never survive as body text), then HTML comments
    (incl. MSO conditional comments containing '>'), then every remaining tag,
    then HTML entities are decoded (so `&nbsp;`/`&copy;` don't become `nbsp`/
    `copy` keywords). Clean text is returned byte-identical so a term's recorded
    first-offset still points at the right place in the stored article body.
    """
    if not _has_markup(text):
        return text
    out = _strip_style_script(text)
    out = strip_html_comments(out)
    out = _MARKUP_TAG_RE.sub(" ", out)
    return unescape(out)

# All-caps tokens that are NOT entities (emphasis / chrome / titles), so the
# acronym detector doesn't mistake them for organisations. Kept deliberately small
# and evidence-driven — the keyword-diagnostics logs surface new ones to add.
_ACRONYM_STOP: frozenset[str] = frozenset(
    {
        "ok", "vs", "am", "pm", "aka", "faq", "ceo", "cfo", "cto", "vip", "rip",
        "diy", "asap", "fyi", "no", "so", "yes", "etc", "via", "na",
    }
)

# CAPS PUBLISHING/HEADLINE FURNITURE that survives the acronym detector -- field
# evidence 2026-07-18 (the maintainer's live ~500k-article Families export): FOTO /
# VIDEO / LIVE / INFO / PREMIUM / PDF / RSS ranked among the top "entities". This
# operates ONLY on standalone ALL-CAPS tokens at the acronym-DETECTION layer, exactly
# like _ACRONYM_STOP -- the lowercase content words (it/es/pt "foto", en "live" the
# verb/adjective...) are UNTOUCHED terms, never removed from the index. Evidence-grown
# + tunable; ship only what the export showed, never speculative additions.
_CAPS_FURNITURE_STOP: frozenset[str] = frozenset(
    {"foto", "video", "live", "info", "premium", "pdf", "rss"}
)

# LEGISLATIVE STRUCTURAL HEADINGS -- field evidence 2026-08-07 (the maintainer's reader
# export of the UK Data Protection Act 2018): "PART" appeared 24 times and was extracted
# as an ORGANIZATION. Statute text is full of shouted structural headings, so any tracked
# legal document reliably manufactures the same false entity. Same layer and same
# collision-freedom as the block above: this demotes only the standalone ALL-CAPS token,
# so the lowercase content words -- an "article" of clothing, "part" of a whole, a
# "chapter" of a book -- are untouched terms and stay in the index. None of these is a
# real acronym, so there is no homograph to protect (unlike the Roman-numeral case
# below, which needed an allowlist). Evidence-grown: ship what the export showed plus its
# immediate structural siblings, which co-occur in the same headings of the same document.
_LEGISLATIVE_FURNITURE_STOP: frozenset[str] = frozenset(
    {"part", "schedule", "chapter", "section", "annex", "appendix", "article"}
)

# Canonical-form Roman numeral (strict subtractive notation), length >= 2. Deliberately
# STRICT: a malformed run (IIII, VX, IC) does NOT match, so this never over-reaches past
# a token that is genuinely, unambiguously a numeral shape (§0 row 4 of the 2026-07-18
# entity-families brief).
_ROMAN_NUMERAL_RE = re.compile(r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")


def _is_strict_roman_numeral(token: str) -> bool:
    """True for a canonical Roman numeral of length >= 2 (II, III, XIV, MMXXVI...)."""
    return len(token) >= 2 and bool(_ROMAN_NUMERAL_RE.fullmatch(token))


# Real acronyms that ALSO happen to be well-formed Roman numerals -- the negative space
# the Roman-numeral exclusion must not swallow (LIV Golf; DC = Washington/direct current;
# CD = Compact Disc; XL as a clothing-size/brand acronym; MC = Master of Ceremonies; DM =
# Deutsche Mark/direct message; CM as an org acronym; MD = Doctor of Medicine, an
# everyday byline acronym; CV = Curriculum Vitae). Evidence-grown allowlist, same
# discipline as _ACRONYM_STOP -- add only on real, common-knowledge-verifiable evidence,
# never speculatively widen (the brief's own seed + the two highest-confidence additions
# a skeptic pass over every 2-letter roman-valid string surfaced: "md"/"cv"; lower-
# confidence candidates like "mi"/"di"/"vi"/"li" are DELIBERATELY left out pending real
# corpus evidence, not assumed).
_ROMAN_NUMERAL_ACRONYM_ALLOWLIST: frozenset[str] = frozenset(
    {"liv", "dc", "cd", "xl", "mc", "dm", "cm", "md", "cv"}
)


def _is_caps_run_word(w: str) -> bool:
    """True for an all-caps token of length >= 2 with at least one letter.

    Covers plain acronyms (WHO) and digit/hyphen-bearing ones (G7, COVID-19); used
    both to spot an acronym candidate and to detect an all-caps headline/shout run.
    """
    return len(w) >= 2 and w.isupper() and any(c.isalpha() for c in w)


# Field 2026-07-14: an all-caps word carrying an ACCENTED LATIN letter (DÉCOUVREZ, ABONNÉ) is a
# shouted Latin word, not an acronym -- but Greek (ΕΕ) / Cyrillic (СССР) acronyms are legitimate,
# so we only exclude ACCENTED LATIN, never all non-ASCII.
_ACCENTED_LATIN_RE = re.compile(r"[À-ɏ]")
# ASCII all-caps CALL-TO-ACTION strings (share/subscribe buttons) that the acronym rule (#283)
# otherwise mis-tags as ENTITIES. Applied in the entity path only (casefolded), so a match merely
# DEMOTES the word to a plain term -- it never removes a keyword. Evidence-driven + tunable
# (stoplist-architecture rule); a real acronym homograph is not among these.
_CTA_STOP: frozenset[str] = frozenset(
    {
        "share", "shares", "subscribe", "subscribed", "follow", "followers", "signup", "login",
        "partagez", "partager", "abonner", "abonnez", "sabonner", "abonnezvous", "suivez",
        "teilen", "abonnieren", "compartir", "suscribir", "suscribete", "seguir", "condividi",
    }
)
# Field 2026-07-14: tracker/analytics URLs bleeding into the token stream mint junk keywords
# (utm_source / mc_eid / path fragments; ~889k `tracking` mentions). A URL is not prose -- strip
# the whole http(s)/www span BEFORE tokenizing so its residue never becomes a keyword or an entity.
# Prose keywords come from the article body, not from a link, so this loses no real content.
_URL_STRIP_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)


def _strip_urls(text: str) -> str:
    """Remove http(s)/www URL spans so their query-param / path residue is never tokenized."""
    return _URL_STRIP_RE.sub(" ", text)


# --------------------------------------------------------------------------- #
# Text that is not prose: script code and LaTeX (R699, causes 3 and 4)
# --------------------------------------------------------------------------- #
# The 2026-10-06 keyword triage (OPEN_QUEUE, "WHAT THE KEYWORD TRIAGE RUN EXPOSED")
# found two kinds of text that survive extraction as words and become keywords: page
# script left in the body of some ko pages (`addclass`, `attr`, `cssclip`, `pdesc`,
# `pmurl`), and LaTeX math in en articles (`mathcal`, `mathbf`, `mathbb`, `mathrm`).
# The stoplist hides the words already seen; these remove the TEXT, so a macro or a
# method name nobody listed yet is never minted either. Both replace what they remove
# with spaces of the same length, so every offset into the text stays where it was.
# Both are linear: one pass over the lines, and regexes with no nested repetition.

#: A line carries script code when it has one of these idioms (jQuery/DOM calls,
#: function literals, declarations) ...
_CODE_IDIOM_RE = re.compile(
    r"\$\(\s*(?:['\"]|this\b|document\b|window\b)|\bfunction\s*\(|\)\s*=>|=>\s*\{"
    r"|\b(?:document|window)\.[A-Za-z_]|\bvar\s+\w+\s*=|\b(?:let|const)\s+\w+\s*="
    r"|\.(?:addClass|removeClass|toggleClass|attr|css|on|click|each|ready|append|html|val|find"
    r"|getElementById|getElementsByClassName|querySelector|querySelectorAll|addEventListener)\s*\("
)
#: ... AND enough code punctuation that it is not a sentence quoting one.
_CODE_PUNCT = frozenset(";{}()=[]$<>'\"")
#: The share of a line's non-space characters that must be code punctuation.
CODE_LINE_MIN_PUNCT_SHARE = 0.12
#: A line with no idiom at all still reads as code above this share (`});`, `}else{`), but
#: only with a curly brace in it: brackets, quotes and semicolons alone are also how a
#: dateline (`(AFP)`), a tag (`[속보]`) or a legal citation (`§ 3(1)(a); Art. 5(2)`) looks.
CODE_LINE_PURE_PUNCT_SHARE = 0.30


def _is_code_line(line: str) -> bool:
    stripped = "".join(line.split())
    if len(stripped) < 2:
        return False
    punct = sum(1 for ch in stripped if ch in _CODE_PUNCT)
    share = punct / len(stripped)
    if share >= CODE_LINE_PURE_PUNCT_SHARE and ("{" in stripped or "}" in stripped):
        return True
    return share >= CODE_LINE_MIN_PUNCT_SHARE and _CODE_IDIOM_RE.search(line) is not None


def _strip_code_lines(text: str) -> str:
    """Blank every line that reads as script code (cause 3); prose lines are untouched."""
    if not any(ch in text for ch in "{};"):
        return text  # no line can qualify without code punctuation
    lines = text.splitlines(keepends=True)
    changed = False
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        if body and _is_code_line(body):
            lines[i] = " " * len(body) + line[len(body):]
            changed = True
    return "".join(lines) if changed else text


#: Macros that only occur in LaTeX. Two of them in a text are the evidence that its
#: backslash commands are LaTeX and not, say, an escaped newline (`\nWorld` in a body
#: that kept JSON escapes) or a Windows path, which must keep their words.
_LATEX_EVIDENCE_RE = re.compile(
    r"\\(?:math[a-z]{2,6}|frac|dfrac|sqrt|begin|end|left|right|sum|prod|int|oint|lim|infty"
    r"|partial|nabla|alpha|beta|gamma|delta|epsilon|varepsilon|lambda|sigma|theta|omega|cdot"
    r"|times|leq|geq|neq|approx|operatorname|text|textbf|textit|emph|label|ref|cite)"
    # followed the way LaTeX follows a macro -- never by another backslash or a letter, so a
    # path segment (C:\data\text\notes) is not evidence
    r"(?=[\s{}_^\[(0-9$]|$)"
)
#: How many macros a text must carry before its backslash commands are treated as LaTeX.
LATEX_MIN_EVIDENCE = 2
#: An environment opener/closer: its name (`equation`, `align`) is not a word of the text.
_LATEX_ENV_RE = re.compile(r"\\(?:begin|end)\{[A-Za-z*]{1,40}\}")
#: Any other command name. Its braced arguments stay (``\text{mass}`` keeps ``mass``).
_LATEX_COMMAND_RE = re.compile(r"\\[A-Za-z]+\*?")


def _blank(match: re.Match) -> str:
    return " " * len(match.group(0))


def _strip_latex(text: str) -> str:
    """Blank LaTeX command and environment names when the text carries LaTeX (cause 4)."""
    if "\\" not in text:
        return text
    for evidence, _m in enumerate(_LATEX_EVIDENCE_RE.finditer(text), start=1):
        if evidence >= LATEX_MIN_EVIDENCE:
            break
    else:
        return text
    return _LATEX_COMMAND_RE.sub(_blank, _LATEX_ENV_RE.sub(_blank, text))


def strip_non_prose(text: str) -> str:
    """Script-code lines and LaTeX markup out, same length in, same length out."""
    return _strip_latex(_strip_code_lines(text))


# --------------------------------------------------------------------------- #
# Digit-heavy "code" tokens (field diagnostics 2026-06-23)
# --------------------------------------------------------------------------- #
# The live keyword log showed a ~35k bucket of alphanumeric code tokens (A-10C,
# internal IDs, model-variant cruft, clock timecodes 1h15) minted as junk
# keywords. They cannot be separated from REAL digit-bearing terms by a digit
# RATIO — the maintainer's own keep/drop examples (a-10 keep vs a-10c drop) are
# shape-identical modulo a trailing letter. The discriminator that works is the
# number of letter<->digit transitions: a real designation keeps its digits in ONE
# run (a-10, f-18, covid-19, g7, g20, cop26, b52, mp3, web3, x86 = exactly 1
# transition), while a code / ID / variant ALTERNATES (a-10c, a1b2, x1y2z3 = >= 2).
# We drop the >= 2-transition tokens. The handful of REAL multi-transition terms
# (influenza subtypes H1N1/H5N1…, the diabetes marker A1C) are an allowlisted
# exception — exactly the _ACRONYM_STOP / _PLURAL_DENYLIST pattern, tunable from the
# diagnostics logs. This is deliberately CONSERVATIVE: a single-transition timecode
# fragment like `h15` (from `1h15`) is shape-identical to `b52`/`mp3` and so cannot
# be caught this way — instead the unigram loop drops a digit-bearing token that is
# glued immediately AFTER a digit in the source (1h15 -> h15, 3a4b -> a4b), which is
# always a tokenizer split of a larger code (real prose space-separates numbers).
# OO_CODE_TOKEN_FILTER=0 disables the whole rule.
_CODE_TOKEN_KEEP: frozenset[str] = frozenset(
    {
        # influenza A subtypes (hemagglutinin Hx / neuraminidase Nx) — real epidemic
        # terms with >= 2 transitions; never let the code rule eat them.
        "h1n1", "h1n2", "h2n2", "h3n2", "h3n8", "h5n1", "h5n6", "h5n8",
        "h7n7", "h7n9", "h9n2", "h10n8",
        "a1c",  # hemoglobin A1c (diabetes marker)
        "x86_64",  # the one common underscore-bearing real term (CPU architecture)
    }
)


def _alnum_transitions(word: str) -> int:
    """Count letter<->digit class changes across a token's alphanumerics.

    Hyphens, apostrophes and underscores are not a class and are skipped, so
    ``a-10`` and ``a10`` both count 1. ``a10`` -> 1, ``a10c`` -> 2, ``h1n1`` -> 3,
    ``covid19`` -> 1, ``mp3`` -> 1, a pure word (no digits) -> 0.
    """
    prev = ""  # "L" | "D"
    n = 0
    for ch in word:
        if ch.isdigit():
            cur = "D"
        elif ch.isalpha():
            cur = "L"
        else:
            continue
        if prev and cur != prev:
            n += 1
        prev = cur
    return n


def code_token_filter_enabled() -> bool:
    """Is the code-token rule on? Read LIVE, never cached (``OO_CODE_TOKEN_FILTER=0``).

    Split out (P2, 2026-09-10) so the hot loop can read the flag ONCE per document
    instead of once per token: ``_terms`` asks ~6x per token — once for the unigram
    and once for each token of every bigram and trigram window — which measured
    ~8,150 ``os.getenv`` calls per article, 130,497 over a 16-article profile, and
    ``os.getenv`` is not free (``os.environ.__getitem__`` -> ``encodekey``).
    Reversibility is UNCHANGED and that is the point of reading it here rather than
    caching it: an operator or a test that flips the variable is honoured on the next
    document, and ``_is_code_token`` below still consults it on every call.
    """
    return os.getenv("OO_CODE_TOKEN_FILTER", "1") != "0"


@lru_cache(maxsize=4096)
def _is_code_token_shape(word: str) -> bool:
    """The code-token predicate MINUS the flag — everything about the WORD, and pure.

    Separate from :func:`_is_code_token` so it can be memoised: the flag is process
    state and must stay live, the shape is a function of the token alone. The cache
    earns its keep on the 6x-per-token call pattern described in
    ``code_token_filter_enabled``, plus ordinary word repetition within a document.

    BOUNDED deliberately. A typical article yields ~2,000 distinct tokens, so 4,096
    holds a whole document's working set while capping the structure at a few hundred
    kilobytes — this runs inside the collector, on machines the memory guard already
    watches, and an unbounded cache on tokenised corpus text is a slow leak.
    """
    if word.casefold() in _CODE_TOKEN_KEEP:
        return False
    if "_" in word:
        return True
    return _alnum_transitions(word) >= 2


def _is_code_token(word: str) -> bool:
    """True for a CODE / identifier token that should never be a natural-language keyword.

    Two cases, both case-insensitive, both behind ``OO_CODE_TOKEN_FILTER``:
      * an UNDERSCORE inside the token (gd_combo_table, font_family, utm_source) — a CSS
        / template / code identifier; NO natural orthography in any supported language
        uses a word-internal underscore, so this is false-positive-safe for real words
        (the ~35k "?"-bucket of newsletter/CSS template artefacts, field log 2026-06-23);
      * a multi-segment alphanumeric code (>= 2 letter<->digit transitions: a-10c, a1b2).
    A pure word (no underscore, no digits) is never a code token; a real one-transition
    designation (a-10, covid-19, g7, mp3) is kept; the handful of real multi-transition /
    underscore terms (H1N1, A1C, x86_64) are allowlisted in ``_CODE_TOKEN_KEEP``.

    Signature and behaviour UNCHANGED by P2 — the external callers
    (``analytics.store``, ``analytics.engine_report``) and the existing tests keep the
    one-argument predicate that reads the flag itself. Only ``_terms``, which asks
    thousands of times per document, hoists the flag and calls the shape directly.
    """
    return code_token_filter_enabled() and _is_code_token_shape(word)


# Curated extra stoplist: very common function words / fillers that the per-language
# sets miss, plus number-words, across the major Latin-script languages. Combined
# with the per-language sets into global_stopwords(). The user can add more from
# the Settings tab (keyword filter).
#
# Migrated (Phase 4.1, PR #740/#744 remediation) from an in-Python string blob into
# configs/stopwords_extra/<lang>.yml data files -- a REPRESENTATION change only. The
# split is a readability/maintenance convenience, NOT a per-language scoping
# guarantee: global_stopwords() unions every file's words below regardless of which
# file a word lives in (unlike configs/keyword_baseline/, which IS genuinely scoped
# per language). See configs/stopwords_extra/PROVENANCE.md for the evidence trail
# (field-log dates, mention counts, collision-safety reasoning) preserved verbatim
# from the original inline comments. tests/test_analytics_extract.py pins the
# stopword SET as byte-identical to the pre-migration blob.
_STOPWORDS_EXTRA_DIR = Path(__file__).resolve().parents[2] / "configs" / "stopwords_extra"


def _load_extra_stopwords_by_language() -> dict[str, frozenset[str]]:
    """Every configs/stopwords_extra/<lang>.yml file's word list, keyed by the file's stem.

    The files are UNIONED into the global set (:func:`_load_extra_stopwords`), so a stem is
    provenance, not scoping -- except in one place: :func:`ring_member_exemptions` reads it to
    tell a word its OWN language's curated list holds (a decision about that language) from a
    word another language's list happens to hold (a collision)."""
    by_lang: dict[str, frozenset[str]] = {}
    if _STOPWORDS_EXTRA_DIR.is_dir():
        for path in sorted(_STOPWORDS_EXTRA_DIR.glob("*.yml")):
            try:
                # the shared loader (src/utils/safe_yaml.py), not ``yaml.safe_load``: a file nested past its bound raises YAMLDepthError, a
                # YAMLError, on BOTH loader paths (the pure one used here before raised an uncaught RecursionError at about 500 levels, which
                # is an import-time crash of the extractor), and the loader class is the one the rings reader and the seeder already use
                data = load_safe_yaml(path.read_text(encoding="utf-8")) or {}
            except (OSError, UnicodeDecodeError, yaml.YAMLError):  # bytes that are not UTF-8 are a malformed file, not an import-time crash
                continue
            if not isinstance(data, dict):
                continue  # a list or a scalar at the top is not a stopword file, and would fail on ``.get`` below
            words = data.get("stopwords") or []
            if not isinstance(words, list):
                continue  # ``stopwords: 42`` would raise on iteration and ``stopwords: abc`` would become the stopwords a, b and c
            by_lang[path.stem.lower()] = frozenset(str(w) for w in words)
    return by_lang


def _load_extra_stopwords() -> frozenset[str]:
    """Union of every configs/stopwords_extra/*.yml file's word list. A missing or
    empty directory is a no-op (never invents a stopword); a malformed individual
    file is skipped rather than crashing extraction."""
    words: set[str] = set()
    for group in _load_extra_stopwords_by_language().values():
        words.update(group)
    return frozenset(words)


_EXTRA_STOPWORDS: frozenset[str] = _load_extra_stopwords()
# News text often uses a curly apostrophe (’) — match those spellings of any
# contraction too, so "don't" and "don’t" are both filtered without listing each twice.
_EXTRA_STOPWORDS = _EXTRA_STOPWORDS | frozenset(
    w.replace("'", "’") for w in _EXTRA_STOPWORDS if "'" in w
)


@lru_cache(maxsize=1)
def _global_stopwords_raw() -> frozenset[str]:
    """The language-agnostic union itself, before any ring exemption (see :func:`global_stopwords`)."""
    s: set[str] = set(_EXTRA_STOPWORDS)
    s |= set(stopwords_manager.default_stopwords)
    for lang in getattr(stopwords_manager, "language_stopwords", {}):
        s |= set(stopwords_manager.get_stopwords(lang))
    return frozenset(s)


@lru_cache(maxsize=1)
def _ring_member_exemptions() -> dict[str, frozenset[str]]:
    """Per language, the ring members that the language-agnostic union would hide.

    A ring member (an entry ``lang:term`` of a translation ring, the concept in that
    language's own word) is EXEMPT when it is a single word the union hides only because
    ANOTHER language's list holds it (Danish "dette" hides French "dette", the member of the
    ``debt`` ring; German "war" hides English "war"). It is NOT exempt when its own language
    stoplists it -- the vendored list or that language's curated ``stopwords_extra`` file --
    because that is a decision about the language itself (French "tout" stays hidden).
    Ruled 2026-09-30 (R102, D24): a translated concept is signal, not grammar. Only the rings
    that SHIP are read (:func:`src.analytics.equivalence.shipped_rings`), so an index pass stays a
    function of files the engine identity hashes, never of one install's local ring file.
    """
    from src.analytics.equivalence import shipped_rings

    raw = _global_stopwords_raw()
    extra = _load_extra_stopwords_by_language()
    out: dict[str, set[str]] = {}
    for ring in shipped_rings():
        for lang, term in ring.members:
            term = (term or "").lower()
            if not term or " " in term or term not in raw:
                continue
            lang = lang.lower()
            own = stopwords_manager.get_stopwords(lang)
            if term in own or term in extra.get(lang, frozenset()):
                continue
            out.setdefault(lang, set()).add(term)
    return {lang: frozenset(words) for lang, words in out.items()}


def ring_member_exemptions() -> dict[str, frozenset[str]]:
    """Public read of :func:`_ring_member_exemptions`: ``{language: exempt terms}``."""
    return dict(_ring_member_exemptions())


@lru_cache(maxsize=1)
def global_stopwords() -> frozenset[str]:
    """Union of all built-in per-language stoplists + the curated extra set, minus the ring
    members a language uses as its own word for a concept (R102).

    Language-agnostic: a word that is a stopword in any supported language (or in
    the curated extra list) is treated as one. Used at QUERY time (so leaky terms already in
    the store are hidden retroactively). EXTRACTION is stricter about what it drops: it takes
    :func:`_stopset`, which lifts an exemption only in the language whose ring names the word.
    Here the exemption is lifted for every language, because a keyword only reaches the store
    through extraction, so the query-time layer can only ever see what a language admitted.
    """
    exempt: set[str] = set()
    for words in _ring_member_exemptions().values():
        exempt |= words
    return _global_stopwords_raw() - exempt


#: ``_stopset`` answers, kept between articles (row 533 K3). Building one is a union of about
#: 10,000 words, 0.28 ms per article, and its inputs are constant for the life of a process:
#: the shipped lists are read once at import, and the user's own keyword exclusions are
#: applied at READ time (R111) and never reach extraction (a source guard pins that). The two
#: inputs that CAN change while the app runs are the ring exemptions and the union, which a
#: restore or a Wikidata ring load refreshes through ``invalidate_ring_caches``: each kept
#: list therefore holds the exact ``_ring_member_exemptions()`` and ``_global_stopwords_raw()``
#: OBJECTS it was built from and is rebuilt the moment either is a new object. The key carries
#: the manager's custom set, so a change to it, by a test or by a future feature, builds a new
#: list too. Bounded: one entry per language and custom set, cleared past
#: :data:`_STOPSET_KEPT_MAX`.
_STOPSET_KEPT: dict[tuple[str, frozenset[str]], tuple[object, object, frozenset[str]]] = {}
_STOPSET_KEPT_MAX = 64


def _stopset(language: str) -> frozenset[str]:
    """What extraction drops in ``language``: its own list plus the union, except the ring
    members that ``language`` itself spells as content (:func:`_ring_member_exemptions`)."""
    lang = (language or "").lower()
    key = (lang, frozenset(stopwords_manager.custom_stopwords))
    exemptions, raw = _ring_member_exemptions(), _global_stopwords_raw()
    entry = _STOPSET_KEPT.get(key)
    if entry is not None and entry[0] is exemptions and entry[1] is raw:
        return entry[2]
    exempt = exemptions.get(lang, frozenset())
    kept = frozenset(stopwords_manager.get_stopwords(language)) | (raw - exempt)
    if len(_STOPSET_KEPT) >= _STOPSET_KEPT_MAX:
        _STOPSET_KEPT.clear()
    _STOPSET_KEPT[key] = (exemptions, raw, kept)
    return kept


#: ``lemma_key`` answers, kept between articles (row 533 K3). One memo per extraction
#: CONTEXT -- language, the stoplist OBJECT, segmented, code filter and the lemmatiser
#: module -- because the key is a pure function of those and the word. The context holds
#: the stoplist object itself and is matched by identity, never by equality: comparing two
#: 10,000-word sets per hit measured 50% SLOWER than no memo at all. Bounded per context at
#: :data:`_LEMMA_MEMO_MAX` words (cleared when full), since a drain meets about a million
#: never-seen words (row 416) and a worker's memory is gated (``_WORKER_MEMORY_MB``).
#: MEASURED (3,000 articles, 13 contexts): 4,096 holds about 27,000 words in about 2 MB and
#: keeps the gain (keywords 3.72 -> 2.98 ms); 32,768 holds 9.6 MB for 2.95 ms.
_LEMMA_MEMO: dict[tuple, tuple[frozenset[str], object, dict[str, str]]] = {}
_LEMMA_MEMO_MAX = 4096


def _lemma_memo(language: str, stop: frozenset[str], segmented: bool, code_filter: bool) -> dict[str, str]:
    ctx = (language, id(stop), segmented, code_filter)
    entry = _LEMMA_MEMO.get(ctx)
    if entry is None or entry[0] is not stop or entry[1] is not _lemma_mod._simplemma:
        if len(_LEMMA_MEMO) >= _STOPSET_KEPT_MAX:
            _LEMMA_MEMO.clear()
        entry = _LEMMA_MEMO[ctx] = (stop, _lemma_mod._simplemma, {})
    memo = entry[2]
    if len(memo) >= _LEMMA_MEMO_MAX:
        memo.clear()
    return memo


def lemma_key(
    word: str,
    language: str,
    *,
    stop: frozenset[str],
    segmented: bool,
    code_filter: bool,
    enabled: bool | None = None,
) -> str:
    """The key a single-token TERM is filed under once lemmatised (Q416 = a).

    ``word`` is a normalised unigram that has already survived every filter the
    extractor applies to it; ``language`` is the bare code the extractor ran under.
    The lemma is adopted only when it would itself have survived those same filters
    (length floor, stoplist, digits, code shape); otherwise the word stays its own key.
    That is the merge-only invariant described in :meth:`BaselineExtractor._terms`.

    ONE FUNCTION, TWO CALLERS, ON PURPOSE. Extraction calls it for every new article,
    and :mod:`src.analytics.keyword_fold` calls it to re-key the keywords written
    before lemmatisation existed. If the two ever computed the key differently, the
    fold job would file old mentions under one keyword and new articles would keep
    filing the same word under another, which is the split the job exists to remove.
    The opt-out (``OO_EXTRACT_LEMMA``) is read here unless the caller passes ``enabled``:
    extraction has already read it once for the article, and reading the environment
    again for every token measured -0.25 ms per article (row 533). ``enabled=False``
    returns ``word`` unchanged, exactly as the opt-out always did.

    ONE PASS IS A FIXED POINT (M10, the delegated click-through of 2026-09-26). The
    lemmatiser's own answer is not always one: pt ``cooperativas`` -> ``cooperativa`` ->
    ``cooperativo``, and measured over its dictionaries about 3% of pt entries and 20% of de
    ones take a second step. Adopting only the first step made the fold move a keyword
    again on every run, and made extraction file ``cooperativas`` under a key that
    ``cooperativa`` itself does not use. So the chain is FOLLOWED, each step through the
    same guards the first one passes, and the key is where it stops:

    * at a fixed point (the lemma of the lemma is itself);
    * at the last step that passed the guards, when the next one would be filtered
      (for the first step that is ``word``, exactly as before);
    * at the node the walk RETURNS to, when the lemmatiser loops (en ``bacteria`` <->
      ``bacterium``, ru ``актиний`` <-> ``актиния``, which are two words). That node's own
      walk comes back to it, so it keys to itself, and the two words of the loop are never
      merged with each other -- only the forms that lead into the loop are;
    * at ``word`` itself when the walk runs past :data:`_LEMMA_CHAIN_MAX` steps.

    Following rather than refusing a multi-step lemma is deliberate: refusing would keep
    ``cooperativas`` apart from ``cooperativa``, a plural split from its singular, where
    following merges them both into the one key a second pass leaves alone. Every value
    this returns is its own key, which is what makes a re-run of the fold a no-op.
    """
    if enabled is None:
        enabled = extraction_lemma_enabled()
    return _lemma_key_walk(word, language, stop=stop, segmented=segmented, code_filter=code_filter, enabled=enabled)[0]


def _lemma_key_walk(
    word: str,
    language: str,
    *,
    stop: frozenset[str],
    segmented: bool,
    code_filter: bool,
    enabled: bool,
) -> tuple[str, bool]:
    """:func:`lemma_key`'s walk, plus whether every step was a real lemmatiser answer.
    ``False`` means a step fell back after the lemmatiser raised: the key is still the one
    :func:`lemma_key` returns, but it must not be kept between articles (row 533 K3)."""
    key = word
    seen = {word}
    for _ in range(_LEMMA_CHAIN_MAX):
        if enabled:
            # Looked up on the module at call time: THE seam a test patches to reach
            # extraction's lemmatiser (src.analytics.lemma.lemmatize_reporting).
            lem, ok = _lemma_mod.lemmatize_reporting(key, language)
            if not ok:
                return key, False
        else:
            lem = key
        if lem == key:
            return key, True
        if (
            len(lem) < _term_floor(lem, segmented)
            or lem in stop
            or lem.isdigit()
            or (code_filter and _is_code_token_shape(lem))
        ):
            return key, True  # a lemma that would have been filtered is not a usable key
        if lem in seen:
            return lem, True  # the lemmatiser loops: stop where the loop closes
        seen.add(lem)
        key = lem
    return word, True  # an unusually long walk: keep the word rather than guess where it ends


#: How far :func:`lemma_key` follows a lemma chain. The longest walk measured over the
#: nine lemmatised dictionaries (simplemma 1.2.0, 2026-09-27) is six steps, in Dutch.
_LEMMA_CHAIN_MAX = 8


@dataclass
class ExtractedTerm:
    term: str  # display form (entities keep case; terms are lowercased)
    normalized: str  # dedup key (casefold)
    kind: str  # term | person | org | location | entity
    count: int
    first_offset: int | None


_ELISION = re.compile(r"\b([dlncjmst]|qu)['’](?=\w)", re.IGNORECASE)


def _deelide(word: str) -> str:
    """Strip a leading Romance elision from a single token: l'assemblée -> assemblée,
    d'euros -> euros, qu'il -> il, c'est -> est. The elided article/pronoun is
    tokenization noise, not meaning (French/Italian/Catalan/Occitan…). Cheap guard:
    only touch tokens that actually carry an apostrophe."""
    if "'" in word or "’" in word:
        return _ELISION.sub("", word)
    return word


def _display_surface(seen: Counter[str] | None, key: str) -> str:
    """The surface form to SHOW for a key several forms folded onto.

    The most frequent one, tie-broken alphabetically so the choice is deterministic
    (same corpus -> same label; a tie resolved by dict order would make the displayed
    word depend on tokenisation order, and a label that changes between two identical
    re-indexes is indistinguishable from a real corpus change). Falls back to the key
    itself, which is the pre-lemmatisation behaviour exactly."""
    if not seen:
        return key
    return min(seen.items(), key=lambda kv: (-kv[1], kv[0]))[0]


def _normalize(s: str) -> str:
    # French elisions are tokenization noise, not meaning: "d'euros" is about
    # euros, "l'ia" about ia. Strip the elided article before keying (field
    # log 2026-06-11). Contraction STOPWORDS like c'est stay listed verbatim
    # (they're filtered before this matters).
    s = _ELISION.sub("", s)
    return " ".join(s.split()).casefold()


class BaselineExtractor:
    """Dependency-free n-gram terms + Title-Case entity detection."""

    name = "baseline"

    def __init__(
        self,
        *,
        gazetteer: dict[str, str] | None = None,
        max_terms: int = _DEFAULT_MAX_TERMS,
        max_entities: int = _DEFAULT_MAX_ENTITIES,
    ):
        # gazetteer maps normalized name -> kind ("person"|"org"|"location").
        self.gazetteer = gazetteer or {}
        self.max_terms = max_terms
        self.max_entities = max_entities

    # -- entities ---------------------------------------------------------- #

    def _entities(self, text: str) -> list[ExtractedTerm]:
        """Detect entities as stand-alone ALL-CAPS acronyms only.

        Title-Case ("World", German "Behauptung") was DROPPED as an entity signal:
        it is anglocentric and wrong for a multilingual corpus — German capitalises
        every noun, Romance languages capitalise sentence starts / months /
        nationalities, and Arabic/CJK have no case at all (2026-06-16 keyword-log
        finding: ~60–75% of case "entities" per language were common words, and the
        flag carried no person/org/location semantics anyway). The ONE reliable,
        language-independent case signal is an all-caps ACRONYM standing out in
        mixed-case text (WHO, NATO, USA).

        The normalized form is kept UPPERCASE so an acronym stays distinct from a
        lowercase homograph (WHO != who, US != us) and survives the stopword filter —
        the answer to the WHO/Who problem. Real person/org/place entities come from
        the gazetteer / spaCy (language-aware), applied here and in extract().
        """
        tokens = list(_WORD_RE.finditer(text))
        n = len(tokens)
        agg: dict[str, dict] = {}
        for i, tok in enumerate(tokens):
            surface = tok.group(0)
            if not _is_caps_run_word(surface):
                continue
            if surface.casefold() in _ACRONYM_STOP:
                continue
            if surface.casefold() in _CAPS_FURNITURE_STOP:
                # Publishing/headline furniture (FOTO, VIDEO, LIVE...) -- the lowercase
                # content word is untouched, this only demotes the shouted CHROME form.
                continue
            if surface.casefold() in _LEGISLATIVE_FURNITURE_STOP:
                # Statute structure (PART, SCHEDULE, ANNEX...) -- a heading, not an org.
                continue
            # An accented-Latin all-caps word (DÉCOUVREZ) or a known CTA button word (PARTAGEZ,
            # SUBSCRIBE) is a shouted term, NOT an acronym entity — demote it to a plain term.
            if _ACCENTED_LATIN_RE.search(surface) or surface.casefold() in _CTA_STOP:
                continue
            if _is_code_token(surface):
                # A-10C-style multi-segment code, not a real acronym entity (G7 /
                # COVID-19 are one transition and survive; H1N1 is allowlisted).
                continue
            if (
                _is_strict_roman_numeral(surface)
                and surface.casefold() not in _ROMAN_NUMERAL_ACRONYM_ALLOWLIST
            ):
                # A pure Roman numeral (XIV, III) is not an organisation/entity, UNLESS
                # it is a known real acronym that also happens to be well-formed
                # (LIV Golf, DC, CD...) -- the allowlist protects that negative space.
                continue
            # A real acronym stands out against mixed-case neighbours; an all-caps
            # token ADJACENT to another all-caps word is part of a HEADLINE/shout run
            # (catches the first & last word of the run, not just the middle).
            prev = tokens[i - 1].group(0) if i > 0 else ""
            nxt = tokens[i + 1].group(0) if i + 1 < n else ""
            if _is_caps_run_word(prev) or _is_caps_run_word(nxt):
                continue
            norm = surface  # PRESERVE case: WHO != who, US != us
            a = agg.get(norm)
            if a is None:
                a = {"count": 0, "first": tok.start(), "surface": surface}
                agg[norm] = a
            a["count"] += 1

        entities = [
            ExtractedTerm(
                term=a["surface"],
                normalized=norm,
                kind=self.gazetteer.get(norm.casefold(), "entity"),
                count=a["count"],
                first_offset=a["first"],
            )
            for norm, a in agg.items()
        ]
        entities.sort(key=lambda e: (-e.count, e.first_offset or 0))
        return entities[: self.max_entities]

    # -- topical terms ----------------------------------------------------- #

    def _terms(self, text: str, language: str) -> list[ExtractedTerm]:
        # Bare ISO code: a region/script subtag (zh-CN, en-US) must reach the SAME
        # segmenter + scoped stoplist as its base language, and must agree with
        # managed.language_status() (which normalizes) — else a zh-CN article reports
        # 'functional' while extraction silently skips segmentation.
        language = normalize_lang(language)
        stop = _stopset(language)
        # A word segmenter (the optional [segmentation] extra) rescues a space-less
        # script (zh/ja/th) — real words instead of one sentence-long token / mark
        # fragments. It returns (word, offset); None means "not segmentable here" and
        # we fall back to the byte-identical whitespace tokenizer below.
        seg = segment(text, language)
        if seg is not None:
            toks = [(w.lower(), off) for w, off in seg]
            segmented = True
        else:
            # De-elide each token: the contracted article (l'/d'/qu'/c'…) is noise, so
            # "l'assemblée" is the keyword "assemblée" and "qu'il" reduces to the stopword
            # "il". Without this the whole "l'assemblée" form was kept as a keyword.
            toks = [(_deelide(m.group(0).lower()), m.start()) for m in _WORD_RE.finditer(text)]
            segmented = False
        # P2 (2026-09-10): the flag ONCE per document, not once per token. Below it is
        # asked ~6x per token (unigram + every bigram and trigram window it falls in),
        # and reading the environment there measured ~8,150 os.getenv calls per article.
        # A local bool also lets the loops short-circuit without a call at all when the
        # rule is off, which is what `OO_CODE_TOKEN_FILTER=0` should cost: nothing.
        # HOISTED above the record helpers on 2026-09-17: the lemma key-guard below
        # reuses it, and reading the environment per token is the cost this line removed.
        code_filter = code_token_filter_enabled()
        counts: Counter[str] = Counter()
        first_at: dict[str, int] = {}
        # key -> the SURFACE forms that folded onto it, with their own counts. Only ever
        # more than one entry once lemmatisation is on (studies + study -> study), and the
        # most frequent surface becomes the DISPLAY term: the reader sees the word the
        # articles actually use, while the dedup key is the lemma.
        surfaces: dict[str, Counter[str]] = {}

        def _record(term: str, offset: int, surface: str | None = None) -> None:
            counts[term] += 1
            first_at.setdefault(term, offset)
            surfaces.setdefault(term, Counter())[surface if surface is not None else term] += 1

        # LEMMATISATION AT EXTRACTION (Q416 = a, 2026-09-15, gate row M). The ONE seam is
        # src/analytics/lemma.py, shared with families.py's display-time collapse so the
        # two layers cannot disagree about what "the same keyword" is.
        #
        # THE INVARIANT, and it is the whole safety argument: this may only ever MERGE.
        # A lemma is adopted as the key ONLY when the lemma would itself have survived
        # every filter the surface form just survived (length floor, stoplist, digits,
        # code shape). Otherwise the surface form stays its own key. So the set of keys
        # after lemmatisation is a partition-MERGE of the set before it -- no input can
        # make a term that used to be extracted disappear, which is what bounds the blast
        # radius of a change that touches every article ever indexed.
        # (The tempting alternative -- drop a term whose lemma lands on a stopword,
        # reasoning that the lemma proves it was a function word -- is a RECALL
        # improvement in the cases it is right about and silent data loss in the cases it
        # is not, and "a wrong lemma is worse than none" is the rule this module already
        # follows. Merging only is the direction that cannot be wrong.)
        # ON A DEFAULTED LANGUAGE, MEASURED. `index_article` passes `known_lang or "en"`,
        # calling "en" an extraction working assumption -- which until now only picked a
        # stoplist and now also picks a lemmatiser, i.e. it reaches the STORED key. So the
        # damage was measured rather than reasoned about: simplemma applies one language's
        # morphology and declines elsewhere, so a French body read as English leaves
        # `reformes` and `donnees` UNTOUCHED (it under-lemmatises), and the two that do
        # fire -- `euros` -> `euro`, `elections` -> `election` -- are the correct French
        # lemmas reached by a coinciding rule. German `wahlen` as `en` stays `wahlen`;
        # English `studies` as `fr` stays `studies`. The failure direction is therefore
        # RECALL (terms stay separate that could have merged), never a fabricated merge,
        # which is the same direction the merge-only invariant above already guarantees.
        lemma_on = extraction_lemma_enabled()

        memo = _lemma_memo(language, stop, segmented, code_filter) if lemma_on else {}

        def _key_for(word: str) -> str:
            if not lemma_on:
                return word
            key = memo.get(word)
            if key is None:
                key, ok = _lemma_key_walk(
                    word, language, stop=stop, segmented=segmented, code_filter=code_filter, enabled=True
                )
                if ok:  # a fallback after a lemmatiser fault is used once, never kept
                    memo[word] = key
            return key

        # Unigrams (content words only). Drop digit-heavy CODE tokens (A-10C, a1b2 —
        # see _is_code_token) and glued <digits><token> fragments (1h15 -> h15), which
        # leaked ~35k junk keywords; real designations (a-10, covid-19, b52, mp3) stay.
        for word, off in toks:
            if len(word) < _term_floor(word, segmented) or word in stop or word.isdigit():
                continue
            if code_filter and _is_code_token_shape(word):
                continue
            if off > 0 and text[off - 1].isdigit() and any(c.isdigit() for c in word):
                continue  # tokenizer split of a glued code/timecode (1h15 -> h15)
            _record(_key_for(word), off, surface=word)
        # Bigrams / trigrams over the raw token stream, dropping ones bounded by
        # stopwords so phrases stay meaningful ("prime minister", not "of the").
        # Drop a phrase if ANY token is a stopword, too short/numeric, or a code token,
        # so fillers/codes don't leak inside n-grams. The test is a pure function of the
        # token, so it is taken ONCE per token here rather than once per window it falls
        # in (up to five: two bigrams, three trigrams). Row 533 measured -0.40 ms per
        # article on a 3,000-article slice, with the output digest unchanged.
        drop = [
            w in stop
            or len(w) < _term_floor(w, segmented)
            or w.isdigit()
            or (code_filter and _is_code_token_shape(w))
            for w, _ in toks
        ]
        for size in (2, 3):
            for k in range(len(toks) - size + 1):
                if True in drop[k : k + size]:
                    continue
                window = toks[k : k + size]
                words = [w for w, _ in window]
                # Drop a repeated-token n-gram ("share share", "now now now") — a chrome/CTA
                # artifact of duplicated button/label text, never a real phrase (field 2026-07-14).
                if len(set(words)) == 1:
                    continue
                phrase = " ".join(words)
                # Drop a phrase whose JOINED form is itself a stopword ENTRY. The vendored
                # scoped lists carry many MULTI-WORD stopword phrases — 379 of 645 in vi.txt
                # (e.g. "bao giờ" = when) — whose component syllables are NOT standalone
                # entries, so the per-word check above lets the whole filler phrase leak as a
                # keyword. Matching the joined phrase activates those existing entries (field
                # test 2026-07-08). NOTE: this is a PARTIAL fix for syllable-segmented
                # languages (vi/zh/ja/th) — the single-syllable fragments + multi-syllable
                # function words that fragment across token boundaries still leak; the real
                # cure is a word segmenter (ledger P4.4, ruling-gated).
                if phrase in stop:
                    continue
                _record(phrase, window[0][1])

        terms = [
            ExtractedTerm(
                term=_display_surface(surfaces.get(t), t),
                normalized=t,
                kind="term",
                count=c,
                first_offset=first_at.get(t),
            )
            for t, c in counts.items()
            if c >= 1
        ]
        terms.sort(key=lambda e: (-e.count, len(e.term)))
        return terms[: self.max_terms]

    def extract(self, text: str, *, title: str = "", language: str = "en") -> list[ExtractedTerm]:
        if not text or not text.strip():
            return []
        text = strip_markup(text)  # never mint div/span/max-width/font-size keywords
        text = _strip_urls(text)   # never mint utm_source/mc_eid/path-fragment keywords from links
        text = strip_non_prose(text)  # never mint addclass/mathcal from script code or LaTeX (R699)
        entities = self._entities(text)
        ent_norms = {e.normalized for e in entities}
        # Topical terms. A term whose normalized form is in the gazetteer is promoted
        # to its real person/org/location kind — with Title-Case dropped, NAMED
        # entities now come from the gazetteer / spaCy (language-aware), not from
        # capitalisation. Terms duplicating a detected acronym are skipped.
        terms: list[ExtractedTerm] = []
        for t in self._terms(text, language):
            if t.normalized in ent_norms:
                continue
            kind = self.gazetteer.get(t.normalized)
            if kind:
                terms.append(
                    ExtractedTerm(
                        term=t.term,
                        normalized=t.normalized,
                        kind=kind,
                        count=t.count,
                        first_offset=t.first_offset,
                    )
                )
            else:
                terms.append(t)
        return entities + terms


class SpacyExtractor:
    """Opt-in real NER (PERSON/ORG/GPE/LOC) + baseline topical terms."""

    name = "spacy"
    _LABELS = {
        "PERSON": "person",
        "PER": "person",
        "ORG": "org",
        "GPE": "location",
        "LOC": "location",
        "FAC": "location",
        "NORP": "org",
    }

    def __init__(
        self,
        model: str = "en_core_web_sm",
        *,
        max_entities: int = _DEFAULT_MAX_ENTITIES,
        baseline: BaselineExtractor | None = None,
    ):
        import spacy  # raises ImportError if the [nlp] extra is absent

        self._nlp = spacy.load(model, disable=["lemmatizer", "tagger"])
        self.model = model
        self.max_entities = max_entities
        self._baseline = baseline or BaselineExtractor()

    def extract(self, text: str, *, title: str = "", language: str = "en") -> list[ExtractedTerm]:
        if not text or not text.strip():
            return []
        text = strip_markup(text)  # never mint div/span/max-width/font-size keywords
        text = _strip_urls(text)   # never mint utm_source/mc_eid/path-fragment keywords from links
        text = strip_non_prose(text)  # never mint addclass/mathcal from script code or LaTeX (R699)
        doc = self._nlp(text[:1_000_000])  # spaCy default max length guard
        ents: dict[str, ExtractedTerm] = {}
        for ent in doc.ents:
            kind = self._LABELS.get(ent.label_)
            if kind is None:
                continue
            norm = _normalize(ent.text)
            if norm in ents:
                ents[norm].count += 1
            else:
                ents[norm] = ExtractedTerm(ent.text, norm, kind, 1, ent.start_char)
        entities = sorted(ents.values(), key=lambda e: (-e.count, e.first_offset or 0))[
            : self.max_entities
        ]
        # Topical terms from the baseline (entities here are model-labelled), minus
        # any that duplicate a detected entity.
        ent_norms = {e.normalized for e in entities}
        terms = [t for t in self._baseline._terms(text, language) if t.normalized not in ent_norms]
        return entities + terms


def get_extractor(name: str = "baseline", *, gazetteer: dict[str, str] | None = None, **kw):
    """Factory. ``name='spacy'`` falls back to baseline if the extra is missing."""
    if name == "spacy":
        try:
            return SpacyExtractor(baseline=BaselineExtractor(gazetteer=gazetteer), **kw)
        except Exception:  # noqa: BLE001 - spaCy/model absent -> honest fallback
            return BaselineExtractor(gazetteer=gazetteer)
    return BaselineExtractor(gazetteer=gazetteer)
