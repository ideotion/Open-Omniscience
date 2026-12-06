"""
Non-article classifier — stop nav / index / tag / tool / wall pages at the ingest door.

The source-quality diagnostic's recall gap (2026-07-13) showed the corpus contains items that are
NOT articles but have perfectly normal keyword stats, so the repetition-based detector can't see
them: section pages (``irishexaminer.com/world/``), taxonomy listings (``.../news/tag/depression``),
utility/tool pages (a WHOIS lookup, a downloads index, a login/search page), a site homepage, and
consent/paywall/404 WALLS whose body is chrome. This classifier catches those at INGEST, before the
item is stored, so they never enter the corpus.

Design — HIGH PRECISION over recall (a false positive would DROP A REAL ARTICLE = data loss). The
LOAD-BEARING guard is the EXTRACTED BODY LENGTH: by the time this runs, ``extract_article``
(trafilatura) has already pulled a real article body (it returns ``None`` below a char floor, so
the pipeline never reaches here otherwise). A nav / index / tag / section / wall page yields only a
THIN extracted body; a real article yields a SUBSTANTIAL one. So:
  * A body at or above ``_ARTICLE_MIN_WORDS`` is a real article — KEPT regardless of URL shape. A
    genuine article at ``/business``, ``/category/politics`` or ``/tag/gaza`` is never dropped...
    UNLESS the PROSE GATE fires (below): word-RICH nav soup can clear this word-count guard too.
  * Only for a THIN body do the URL-shape / wall rules fire — the drop condition is (thin body) AND
    (a non-article URL shape OR a definitive wall phrase), which is what makes it high-precision.
  * Every rule is EXPLICIT; the classifier returns the first matching rule with a disclosed REASON +
    signal, never a fuzzy score.

THE PROSE GATE (NAV-SOUP SPECIMEN ruling, maintainer field specimen 2026-07-20: the Irish Mirror
``newsletter-preference-centre`` page stored as an Article) closes the recall gap the load-bearing
guard above otherwise leaves open: a body can be WORD-RICH (>= ``_ARTICLE_MIN_WORDS``) and still be
pure nav/menu chrome, not prose — the specimen was ~135 words of nothing but menu items. For a
body at/above the guard, :func:`src.services.prose_gate.prose_gate_verdict` runs an AND-gated check
(low function-word density of the asserted/best-matching language AND near-zero sentence-ending
punctuation — either alone is not enough, precision-serving exactly like the rest of this module)
and returns a ``nav_soup`` verdict only when BOTH are true. Script-aware (an unsegmented zh/ja/th
body is never judged — unmeasurable text is never dropped on a gap) and conservative by
construction (a headline-list page deliberately escapes; that undercount is the source-level
auditor's territory, not this gate's job — see ``src/analytics/source_audit.py``).

This is not-exclusion of a SOURCE (the source's real articles still ingest) — it is not-storing a
non-article. The caller SKIPS with a distinct, counted, reversible outcome; nothing is silently
dropped (``OO_SKIP_NON_ARTICLES=0`` disables the whole filter).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlparse

from src.services.prose_gate import prose_gate_verdict

# Utility / tool / listing path segments that are (almost) never an article slug on their own.
_UTILITY_SEGMENTS = frozenset({
    "search", "login", "signin", "sign-in", "register", "signup", "sign-up", "subscribe",
    "account", "accounts", "glossary", "sitemap", "sitemaps", "rss", "feed", "feeds", "print",
    "cart", "checkout", "download", "downloads", "wp-login", "wp-admin", "admin",
})
# A whole path that is a feed page (the door-only rule in classify_non_article).
_FEED_PATHS = frozenset({"rss", "feed", "feeds"})
# Taxonomy segments — a LISTING when followed by a short taxonomy value, not an article slug.
_TAXONOMY_SEGMENTS = frozenset({
    "tag", "tags", "category", "categories", "topic", "topics", "author", "authors",
})
# Single-segment section LANDINGS (a section front, not an article).
_SECTION_WORDS = frozenset({
    "world", "news", "sport", "sports", "business", "politics", "opinion", "opinions",
    "technology", "tech", "science", "sciences", "health", "culture", "entertainment",
    "lifestyle", "life", "travel", "money", "markets", "economy", "weather", "video", "videos",
    "photos", "gallery", "galleries", "podcast", "podcasts", "newsletters", "events", "about",
    "contact", "index", "home",
})
# Definitive consent / paywall / error WALL phrases (matched only on a SHORT body).
_WALL_PHRASES = (
    "enable javascript", "please enable javascript", "javascript is disabled",
    "javascript to continue", "subscribe to continue", "subscribe to read",
    "sign in to continue", "sign in to read", "log in to continue", "create an account to",
    "register to read", "register to continue", "for full access", "404 not found",
    "page not found", "access denied", "you don't have permission",
    "this content is not available", "content is no longer available",
    "you have reached your", "to continue reading", "your free articles",
    # WordPress's untouched default post, stored as an article on four sites in the 8-instance field
    # test (2026-11-14, report 5.2). The PHP, JavaScript and Flash notices of the same report are
    # handled at the door (src/ingest/page_notices.py, PR #2056).
    # The stock text, not just its first sentence: "this is your first post" alone matched real briefs
    # ("This is your first posting abroad", "your first post-season win").
    "this is your first post. edit or delete it",
)
# The load-bearing guard: a body at/above this many words is a real article, KEPT regardless of
# URL. The recall-gap non-article pages had ~30-50 extracted words; real articles run far longer.
# So a THIN body below this is the precondition for any URL/wall drop rule to fire.
_ARTICLE_MIN_WORDS = 100
_WALL_MAX_WORDS = 40       # a wall's body is chrome-tiny; gate the phrase match below this so a
                           # 40-99-word real brief that merely quotes a wall phrase is kept
_TAXONOMY_MAX_LEN = 40     # a taxonomy value is short; an article slug is long
_TAXONOMY_MAX_HYPHENS = 3  # "middle-east" is a tag; "us-court-upholds-birthright-citizenship" isn't

# Row 805: scripts written WITHOUT spaces between words. ``len(text.split())`` counts a whole run of
# them as one "word", so a long Chinese, Japanese or Thai article read as a thin body and met every
# rule meant for thin bodies (field diagnostics: most bodies in these scripts were under 100 such
# "words" while their text was long). Han ideographs and kana are counted at 2 characters a word;
# Thai, Lao, Khmer and Myanmar letters and their vowel and tone signs at 4 code points a word. Both
# are ESTIMATES (no segmenter is installed), set on the short side of the usual averages (about 1.5
# to 2 characters for a Chinese word, 4 to 6 code points for a Thai or Burmese one), so a body reads
# as MORE words rather than fewer: every gate that uses this count keeps a body that reads long.
# Hangul is not here: Korean puts spaces between words. Digits and punctuation of these scripts are
# not counted.
_CJK_RANGES = (
    "぀-ゟ゠-ヿㇰ-ㇿ㐀-䶿一-鿿豈-﫿ｦ-ﾟ"
    "\U00020000-\U0002fa1f"
)
# Thai, Lao, Myanmar (and its extensions), Khmer (and its symbols): letters and signs, not digits.
_SEA_RANGES = (
    "ก-๎ກ-໎က-ဿၐ-ႏꧠ-ꧾꩠ-ꩿ"
    "ក-៓៝᧠-᧿"
)
_CJK_WORD_RE = re.compile(f"[{_CJK_RANGES}]")
_SEA_WORD_RE = re.compile(f"[{_SEA_RANGES}]")
_UNSPACED_RE = re.compile(f"[{_CJK_RANGES}{_SEA_RANGES}]")
_CJK_CHARS_PER_WORD = 2
_SEA_CHARS_PER_WORD = 4


def effective_word_count(text: str | None) -> int:
    """Words in ``text``, also for scripts written without spaces (row 805).

    Text with no character of those scripts gets exactly ``len(text.split())``, as before. Otherwise
    each whitespace token with none of them counts as one word, and the characters of those scripts
    count at the rates above (a token mixing both, "2026年", counts by its characters only)."""
    if not text:
        return 0
    if not _UNSPACED_RE.search(text):
        return len(text.split())
    spaced = sum(1 for token in text.split() if not _UNSPACED_RE.search(token))
    cjk = len(_CJK_WORD_RE.findall(text))
    sea = len(_SEA_WORD_RE.findall(text))
    return spaced + -(-cjk // _CJK_CHARS_PER_WORD) + -(-sea // _SEA_CHARS_PER_WORD)


@dataclass(frozen=True)
class NonArticleVerdict:
    """Why an item was judged not an article. ``signal`` is the machine tag, ``reason`` the human
    sentence — a DEDUCED candidate, disclosed and reversible, never a verdict on the SOURCE."""

    signal: str
    reason: str


def _is_short_taxonomy(seg: str) -> bool:
    return len(seg) <= _TAXONOMY_MAX_LEN and seg.count("-") <= _TAXONOMY_MAX_HYPHENS


# A query parameter that ADDRESSES ONE ITEM: an older CMS puts the article id in the query
# string and leaves the path a bare section (``/news/?articleid=2504``) or empty
# (WordPress ``/?p=12345``). ``urlparse().path`` discards the query, so those URLs reach the
# homepage / section-landing rules below looking exactly like a section front.
#
# FIELD EVIDENCE (criteria-calibration bundle, 2026-08-23, a 5,010-article instance): the
# whole base scan flagged FOUR articles, all four ``url_section`` "section landing '/news'",
# all four Antiwar.com ``/news/?articleid=NNNN`` — real pages with per-item addresses, and
# with function-word densities of 0.28-0.37, i.e. prose, not the ~0.05 of nav soup. So the
# only thing this corpus's drop path proposed to quarantine was four false positives, each
# under a REASON that was not true of it. The disposition is arguable for a 46-word page;
# the stated reason is not.
#
# Deliberately narrow, because the direction of a mistake here is a quarantined real
# article: the parameter NAME must read as a record id, and its VALUE must contain a digit.
# ``?page=2`` (pagination), ``?tag=gaza`` and ``?s=query`` are all left to fall through.
_ITEM_ID_PARAM = re.compile(
    r"^(?:(?:article|story|post|item|entry|content|doc|news|obj|page|thread|topic)_?)?id$|^p$|^[ans]id$"
)

# A BARE SLUG as the whole query string (``/?Benin-le-gouvernement-annonce-...``): some CMSes put the
# article's slug there with no name and no ``=``. FIELD EVIDENCE (8-instance field test, 2026-11-14,
# report 5.2): 24haubenin.info stored 899 real articles at such URLs and every one read as the site
# homepage (listing_url_rate 1.0). Narrow on purpose, like the id rule: the query must be ONE token
# with no ``=`` or ``&``, at least 12 characters and three hyphens, the shape of a title, not
# starting with a tracking or view word.
_QUERY_SLUG = re.compile(r"^[^\W_][\w-]{11,}$")
#: First words of query tokens that are tracking or view switches, never a title.
_NOT_A_SLUG_HEAD = frozenset({"utm", "fbclid", "gclid", "amp", "lang", "ref", "source", "view", "print",
                              "sort", "preview", "mc", "filter"})


def _has_item_identifier(url: str) -> bool:
    """True if ``url``'s QUERY STRING addresses one specific item (see ``_ITEM_ID_PARAM``).

    Used only to VETO the two rules whose whole premise is that the URL names no item --
    the homepage and section-landing rules. The taxonomy and utility rules key on explicit
    path segments and are unaffected.
    """
    try:
        query = urlparse(url).query
        params = parse_qsl(query, keep_blank_values=False)
    except (ValueError, UnicodeDecodeError):  # a malformed URL is not an item address
        return False
    from urllib.parse import unquote

    bare = unquote(query).strip()
    if ("=" not in bare and "&" not in bare and bare.count("-") >= 3 and _QUERY_SLUG.match(bare)
            and re.split(r"[-_]", bare, maxsplit=1)[0].lower() not in _NOT_A_SLUG_HEAD):
        return True
    return any(
        _ITEM_ID_PARAM.match(name.strip().lower()) and any(ch.isdigit() for ch in value)
        for name, value in params
    )


def classify_non_article(
    url: str, *, title: str | None = None, text: str | None = None, word_count: int | None = None,
    language: str | None = None, door: bool = False,
) -> NonArticleVerdict | None:
    """Return a verdict if ``url``/``text`` is CLEARLY a non-article, else ``None`` (keep it).

    A SUBSTANTIAL extracted body (``>= _ARTICLE_MIN_WORDS``) is a real article — kept regardless of
    URL, UNLESS the PROSE GATE fires on it (word-rich nav soup; see the module docstring). Only a
    THIN body proceeds to the wall / URL rules (order: boilerplate wall → utility path → pagination
    → taxonomy listing → homepage → section landing). Conservative — when in doubt, keep.
    ``language`` is the asserted/detected article language, if known (passed through to the prose
    gate's best-matching-language search; optional, additive).

    ``door=True`` (the ingest door only) adds the two URL shapes no article can have, whatever the body
    length: a bare homepage (no path AND no query string) and a feed page (the whole path is ``rss``,
    ``feed`` or ``feeds``). Field report 2026-11-14 (row 66): rnz.co.nz ``/rss``, the thediplomat.com and
    vietnamnews.vn homepages were stored as articles because their long bodies cleared the guard. The
    retroactive scans and the quarantine job leave ``door`` off, so stored articles are judged as before."""
    wc: int | None = word_count if word_count is not None else (effective_word_count(text) if text else None)

    if door:
        parsed = urlparse(url)
        door_path = parsed.path.strip("/").lower()
        # a single-page site routes its story in the fragment ("#/story/12", "#!/a"); "#main" is the homepage
        if not door_path and not parsed.query and not parsed.fragment.startswith(("/", "!")):
            return NonArticleVerdict("url_homepage", "site homepage / front page — no article path")
        if door_path in _FEED_PATHS:
            return NonArticleVerdict("url_utility", f"feed page '/{door_path}', not an article")

    # THE guard: a real article has a substantial extracted body — keep it whatever the URL shape,
    # UNLESS the PROSE GATE (below) catches word-rich nav soup that cleared this word-count floor.
    # A nav/index/tag/section/wall page normally yields only a thin body; only THAT then proceeds
    # to the URL/wall rules below. The prose gate needs the actual body text — with text=None (the
    # retroactive URL-shape-only scan) it never fires, so that scan's behavior is unchanged.
    if wc is not None and wc >= _ARTICLE_MIN_WORDS:
        if text:
            prose_verdict = prose_gate_verdict(text, language=language)
            if prose_verdict is not None:
                return NonArticleVerdict(prose_verdict.signal, prose_verdict.reason)
        return None

    # 1. Boilerplate WALL — a chrome-TINY body dominated by a definitive consent/paywall/error
    #    phrase. The extra-tight word gate keeps a short real brief that merely quotes the phrase.
    if text and wc is not None and wc < _WALL_MAX_WORDS:
        low = text.lower()
        for phrase in _WALL_PHRASES:
            if phrase in low:
                return NonArticleVerdict("boilerplate_wall", f"consent/paywall/error wall: '{phrase}'")

    path = urlparse(url).path.strip("/").lower()
    segments = [s for s in path.split("/") if s]

    if not segments and not _has_item_identifier(url):
        return NonArticleVerdict("url_homepage", "site homepage / front page — no article path")

    # 2. Utility / tool path anywhere in the URL.
    for i, seg in enumerate(segments):
        if seg in _UTILITY_SEGMENTS:
            return NonArticleVerdict("url_utility", f"utility/tool path segment '/{seg}'")
        if seg == "page" and i + 1 < len(segments) and segments[i + 1].isdigit():
            return NonArticleVerdict("url_pagination", "pagination listing page")

    # 3. Taxonomy LISTING — a tag/category/author segment followed by at most a short value.
    for i, seg in enumerate(segments):
        if seg in _TAXONOMY_SEGMENTS:
            rest = segments[i + 1:]
            if len(rest) <= 1 and all(_is_short_taxonomy(r) for r in rest):
                return NonArticleVerdict("url_taxonomy", f"taxonomy listing under '/{seg}'")

    # 4. Single-segment SECTION landing (a section front, not an article).
    if len(segments) == 1 and segments[0] in _SECTION_WORDS and not _has_item_identifier(url):
        return NonArticleVerdict("url_section", f"section landing '/{segments[0]}'")

    return None  # looks like a real article — keep it


# --------------------------------------------------------------------------- #
# Index pages ABOVE the body guard (source-quality export 2026-08-11)
# --------------------------------------------------------------------------- #
# The ``_ARTICLE_MIN_WORDS`` guard above exists so a genuine article at ``/business`` or
# ``/tag/gaza`` is never dropped. The 2026-08-11 export measured what it actually admits on
# a 1,047,146-article corpus: in an unbiased 2,247-article random control, 10.95% carry a URL
# this module's OWN rules call a non-article, and 8.10% of the corpus sits ABOVE the guard --
# so the rule is vetoed on three quarters of the population it was written for. 36 of those
# above-guard items were read by hand (20 drawn across all shapes, 16 from the riskier Tier 2)
# and 36/36 were listings: section fronts, tag/author/topic archives, homepages, a sitemap, a
# search-results page. Zero were the real article the guard protects.
#
# The prose gate cannot reach them either: a category front's body is several REAL teaser
# paragraphs concatenated, so it has ordinary punctuation and ordinary function-word density
# -- precisely what the gate is built not to fire on.
#
# Two corroborating signals were measured on the same export and BOTH REFUTED, recorded so
# they are not re-chased: line structure (unterminated-line fraction + median line length)
# gave 20-43% recall at 10-21% collateral, and "the title reads as a section label" gave a
# 22.9% false-positive rate on normal URLs -- backwards, because for a real article the slug
# IS the title. So no corroborator is proposed. The asymmetry (a false positive is data loss)
# is handled by REVERSIBILITY instead: these feed the quarantine STAMP, never a delete, and
# never this module's ingest-time drop, whose contract is byte-unchanged by this addition.
#
# TIERS express how much review the shape needs, not how confident the reading was:
#   TIER 1 -- a real article is STRUCTURALLY impossible. A homepage has no path segment to
#             put a slug in; a ``/page/4`` is a pagination cursor; ``/tag/`` with no value
#             names no subject; an auth/cart/feed/sitemap/search path serves no article body.
#   TIER 2 -- a listing by convention, where an article COULD in principle live: a taxonomy
#             segment WITH a value (``/topic/subsea-systems``), a single section word
#             (``/business``), and the utility words that can front real content (a print
#             view, a download page, a glossary entry).
_TIER2_UTILITY = frozenset({"print", "download", "downloads", "glossary"})


@dataclass(frozen=True)
class IndexPageVerdict:
    """A listing-shaped URL, whatever the body length. ``tier`` is 1 when a real article is
    structurally impossible at that URL and 2 when one could in principle live there — a
    review-effort split, never a confidence score."""

    signal: str
    tier: int
    reason: str


def classify_index_page(url: str) -> IndexPageVerdict | None:
    """Return a verdict if ``url`` is listing-SHAPED, ignoring the body-length guard entirely.

    Deliberately URL-only: the body is what makes these invisible to every other detector, so
    consulting it would reintroduce the blind spot. Returns ``None`` for anything
    :func:`classify_non_article` does not already recognise, so this can never widen the set
    of shapes the project treats as non-articles — it only reports the ones the guard hides.
    """
    verdict = classify_non_article(url)  # word_count/text omitted => pure URL-shape rules
    if verdict is None:
        return None

    segments = [s for s in urlparse(url).path.strip("/").lower().split("/") if s]
    tier = 1
    if verdict.signal == "url_section":
        tier = 2
    elif verdict.signal == "url_taxonomy":
        # a taxonomy segment with a VALUE could front a real article; a bare '/tag/' cannot.
        for i, seg in enumerate(segments):
            if seg in _TAXONOMY_SEGMENTS:
                tier = 2 if segments[i + 1:] else 1
                break
    elif verdict.signal == "url_utility":
        if any(seg in _TIER2_UTILITY for seg in segments):
            tier = 2
    return IndexPageVerdict(verdict.signal, tier, verdict.reason)


def skip_non_articles_enabled() -> bool:
    """Whether the ingest path drops non-articles (``OO_SKIP_NON_ARTICLES``, default ON). Set it to
    ``0``/``false`` to keep everything (the filter is fully reversible)."""
    return os.getenv("OO_SKIP_NON_ARTICLES", "1").strip().lower() not in ("0", "false", "no", "off")


def run_non_article_selftest() -> dict:
    """Prove the classifier on hand-picked fixtures incl. the recall-gap misses — and, crucially,
    that REAL articles are NOT dropped (the negative space). Deterministic, no I/O, no score."""
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "passed": bool(ok), "detail": detail})

    # SHOULD be caught (the recall-gap kinds)
    caught = {
        "homepage": "https://deswater.com",
        "utility_downloads": "https://lngjournal.com/index.php/downloads",
        "utility_glossary": "https://www.bmv.com.mx/en/bmv/glossary",
        "taxonomy_tag": "https://nano-magazine.com/news/tag/depression",
        "events_section": "https://nano-magazine.com/events",
        "section_world": "https://www.irishexaminer.com/world/",
        "login": "https://example.com/account/login",
    }
    for name, u in caught.items():
        v = classify_non_article(u, text="short nav text")
        check(f"catches_{name}", v is not None, u)
    check("catches_cookie_wall", classify_non_article(
        "https://site.com/x", text="We use cookies. Please enable JavaScript to continue.",
        word_count=9) is not None)

    # MUST be kept (real articles — the negative space; a false positive drops real content). The
    # body-gate cases (a real article at a bare section / short taxonomy / utility URL) are the
    # load-bearing ones: the SUBSTANTIAL body keeps them despite the non-article URL shape.
    kept = {
        "real_article_slug": "https://www.sydsvenskan.se/varlden/uppgift-ukrainare-atalas-for-nord-stream-sabotage/",
        "article_under_section": "https://www.irishexaminer.com/world/arid-41234567.html",
        "article_under_category": "https://site.com/category/politics/us-supreme-court-upholds-birthright-citizenship",
        "body_gate_bare_section": "https://blog.example.com/business",   # bare section word + full body
        "body_gate_bare_tag": "https://news.com/tag/gaza",               # short taxonomy value + full body
        "body_gate_utility_word": "https://site.com/print",             # utility word + full body
    }
    for name, u in kept.items():
        v = classify_non_article(u, text="A full genuine article body " * 40, word_count=240)
        check(f"keeps_{name}", v is None, f"{u} -> {v}")
    # a long real article that merely MENTIONS a wall phrase is kept (word gate)
    check("keeps_long_article_mentioning_subscribe", classify_non_article(
        "https://site.com/news/real-story-slug",
        text="Long real article. " * 300 + " subscribe to continue was in a quoted banner.",
        word_count=903) is None)
    # but the same bare-section URL with a THIN body (a listing front) is still dropped
    check("drops_thin_bare_section", classify_non_article(
        "https://blog.example.com/business", text="Headline one. Headline two.", word_count=4) is not None)

    # THE PROSE GATE (NAV-SOUP SPECIMEN ruling 2026-07-20): a body that CLEARS the word-count
    # guard above can still be pure nav/menu chrome (the Irish Mirror newsletter-preference-centre
    # specimen, ~135 words of nothing but menu items). This is the recall gap the gate closes.
    nav_soup_body = (
        "News Latest Irish News Mirror Bingo Soccer Golf Rugby Union Sport Business Politics "
        "World News Travel Money Markets Weather Video Photos Gallery Podcast Newsletters Events "
        "About Contact Home Search Login Sign Up Subscribe Cookies Advertisement Privacy Terms "
        "Follow Facebook Twitter Instagram Newsletter Preference Centre Manage Subscriptions "
        "Menu Toggle Navigation Skip Content Latest News Sport GAA Rugby Soccer Racing Golf Boxing "
        "Motors Showbiz TV Fashion Beauty Food Recipes Property Travel Family Voucher Codes Bingo "
        "Dating Contact Advertise Cookie Policy Privacy Policy Terms Conditions Modern Slavery "
        "Statement Complaints Regulation Archive Sitemap Jobs Shop Weddings Announcements Obituaries "
        "Horoscopes Puzzles Crosswords Competitions Vouchers Discounts Deals Reviews Betting Casino "
        "Lottery Results Traffic Cameras Roadworks Bus Times Train Times Flight Tracker Currency "
        "Converter Recipes Wine Beer Cocktails Restaurants Bars Nightlife Theatre Cinema Music Books"
    )
    v = classify_non_article(
        "https://www.irishmirror.ie/all-about/newsletter-preference-centre",
        text=nav_soup_body, word_count=len(nav_soup_body.split()), language="en",
    )
    check("catches_word_rich_nav_soup_specimen", v is not None and v.signal == "nav_soup", str(v))
    # the real-article negative space is NOT newly caught by the gate (real prose has both a
    # healthy function-word density and real sentence punctuation) -- re-run the SAME "kept" URLs
    # above, this time with text= so the prose gate actually runs (the loop above uses a body with
    # no periods; ARTICLE_TEXT-shaped real prose with periods is the load-bearing negative space).
    real_prose_body = "A full genuine article body with real sentences, written like a person. " * 30
    for name, u in kept.items():
        v = classify_non_article(u, text=real_prose_body, word_count=len(real_prose_body.split()))
        check(f"prose_gate_keeps_{name}", v is None, f"{u} -> {v}")
    # a headline-list page deliberately escapes the gate (undercount by design, not this gate's job)
    headlines_body = (
        "Storm warning issued for the coast. Markets fall on rate fears. Council votes on new "
        "budget plan. Local team wins the regional final. Weather turns colder into the weekend. "
    ) * 3
    check("prose_gate_headline_list_escapes", classify_non_article(
        "https://site.com/news/roundup", text=headlines_body,
        word_count=len(headlines_body.split())) is None)
    # an unsegmented script (zh) is never dropped on a measurement gap, even word-rich
    zh_nav = "中国新闻体育财经" * 20
    check("prose_gate_skips_unsegmented_script", classify_non_article(
        "https://site.cn/x", text=zh_nav, word_count=len(zh_nav), language="zh") is None)
    # a MANAGED language with NO grammar vocabulary (sr -- keyword extraction works, sources are
    # enabled, but get_grammar_stopwords('sr') is empty) must never be dropped either: a sparse-
    # punctuation results/listicle article in that language is a REAL ARTICLE shape, and scoring
    # it as density 0.0 would silently degrade the AND-gate to punctuation-only.
    sr_article = ("Rezultati Utakmica Fudbal Kosarka Odbojka Tenis Rukomet Vaterpolo Atletika "
                 "Plivanje ") * 12
    check("prose_gate_skips_uncovered_managed_language", classify_non_article(
        "https://example.rs/sport/rezultati", text=sr_article,
        word_count=len(sr_article.split()), language="sr") is None)
    # Code-review finding (2026-07-20 re-review): the same sr article, but with NO language
    # asserted at all -- the shape the real ingest call site (src/ingest/pipeline.py) actually
    # exercises, since doc.language is only populated when trafilatura's detector fires. Must be
    # kept for the same reason (unmeasurable, not nav-soup evidence), not just when sr is asserted.
    check("prose_gate_skips_uncovered_managed_language_untagged", classify_non_article(
        "https://example.rs/sport/rezultati", text=sr_article,
        word_count=len(sr_article.split()), language=None) is None)

    passed = all(c["passed"] for c in checks)
    return {
        "schema": "oo-non-article-selftest-1",
        "passed": passed,
        "checks": checks,
        "total": len(checks),
        "passed_count": sum(1 for c in checks if c["passed"]),
        "failed_count": sum(1 for c in checks if not c["passed"]),
        "method": "Hand-picked URLs/bodies through classify_non_article, both should-catch and "
        "should-KEEP (the negative space), incl. the body-gate cases (a real article at a "
        "non-article-shaped URL is kept because its extracted body is substantial) and the PROSE "
        "GATE cases (word-rich nav soup clearing that same body-length guard is still caught, "
        "while real prose at the SAME non-article-shaped URLs is not newly caught).",
        "caveat": "High-precision by design (a substantial extracted body is kept unless the prose "
        "gate's AND-gate both fires) — it will miss some non-articles (a long consent wall, a "
        "headline-list page, non-English nav without a matching stoplist) rather than risk dropping "
        "a real article. Fully reversible via OO_SKIP_NON_ARTICLES.",
    }
