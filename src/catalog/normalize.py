"""
Normalise catalog entries: registrable domain, social-host exclusion, dedup.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Pure, network-free helpers used by the catalog generator (and unit-tested without
any live calls). They turn raw "official website" URLs into the Source-catalog
schema, drop social-network hosts (out of scope for now), and deduplicate by
domain both within a batch and against the already-shipped catalogs.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

from src.catalog.countries import normalize_country

# Hosts excluded for now: social networks / link aggregators / video & chat
# platforms. Matched by registrable domain or as a suffix (so m.facebook.com,
# x.com, fb.me etc. are all caught).
SOCIAL_HOSTS: frozenset[str] = frozenset(
    {
        "facebook.com",
        "fb.com",
        "fb.me",
        "instagram.com",
        "threads.net",
        "twitter.com",
        "x.com",
        "t.co",
        "tiktok.com",
        "youtube.com",
        "youtu.be",
        "reddit.com",
        "linkedin.com",
        "lnkd.in",
        "telegram.org",
        "t.me",
        "whatsapp.com",
        "wa.me",
        "snapchat.com",
        "pinterest.com",
        "tumblr.com",
        "mastodon.social",
        "bsky.app",
        "vk.com",
        "ok.ru",
        "weibo.com",
        "medium.com",
        "substack.com",
    }
)


def registrable_domain(url_or_host: str | None) -> str | None:
    """Reduce a URL or host to a lowercase ``host`` without scheme/path/port/www.

    Not a full Public-Suffix-List reduction (no dependency): it strips a leading
    ``www.`` and any port, which is sufficient for dedup keys and exclusion checks.
    Returns ``None`` for empty/malformed input.
    """
    if not url_or_host:
        return None
    raw = url_or_host.strip()
    if not raw:
        return None
    # Ensure urlparse sees a netloc even for a bare host.
    parsed = urlparse(raw if "//" in raw else f"//{raw}", scheme="https")
    host = (parsed.netloc or parsed.path).strip().lower()
    host = host.split("@")[-1]  # drop any userinfo
    host = host.split(":")[0]  # drop port
    host = host.rstrip(".")  # drop trailing dot
    if host.startswith("www."):
        host = host[4:]
    return host or None


# One DNS label in its ASCII form: letters, digits and inner hyphens, 1-63 characters.
_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# A top-level label: letters only, or an internationalised one in its punycode form. Never all digits, so no IPv4 address or
# numeric shorthand (``127.1``) passes.
_TLD_RE = re.compile(r"(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})")


def host_name(url_or_host: str | None) -> str | None:
    """:func:`registrable_domain`, and only when what it gives is a host name a site could be reached at (row 809).

    :func:`registrable_domain` returns whatever stands where a host would be, which suits a dedup key but not a proposal
    to the operator: a link written ``https://%20https://...``, a single word, a comma or a space in the name, or an IP
    address became a "frequently cited" domain. This keeps a name with at least one dot, every label letters, digits and
    inner hyphens (a Unicode name is checked in its punycode form and returned as given), a top-level label of letters
    (or ``xn--``), and 253 characters at most. An IP literal is refused (a site is named, never an address), as the
    discovery and catalogue funnels already treat one. The port, the login, a trailing dot and ``www.`` go exactly as
    :func:`registrable_domain` drops them. ``None`` otherwise. Pure and network-free.
    """
    host = registrable_domain(url_or_host)
    if not host:
        return None
    try:
        ipaddress.ip_address(host.strip("[]"))
        return None
    except ValueError:
        pass
    if host.isascii():
        ace = host
    else:
        try:
            ace = host.encode("idna").decode("ascii")
        except (UnicodeError, ValueError):
            return None
    if len(ace) > 253 or "." not in ace:
        return None
    labels = ace.split(".")
    if not all(_LABEL_RE.fullmatch(label) for label in labels) or not _TLD_RE.fullmatch(labels[-1]):
        return None
    return host


def is_social(domain: str | None) -> bool:
    """True if ``domain`` is (or is a subdomain of) an excluded social host."""
    if not domain:
        return False
    d = domain.lower()
    return any(d == h or d.endswith("." + h) for h in SOCIAL_HOSTS)


# The catalog uses a trailing ``(Country)`` suffix as a human-authored origin
# marker (``TASS (Russia)``, ``El País (Spain)``). Only the *last* parenthetical
# group, anchored to the end, is considered.
_TITLE_COUNTRY_RE = re.compile(r"\(([^()]+)\)\s*$")


def country_from_title(name: str | None) -> str | None:
    """Extract an ISO-2 country from a trailing ``Name (Country)`` annotation.

    Returns the lowercase 2-letter code only when the trailing parenthetical
    resolves to a real ISO country: language/edition markers (``(English)``) and
    supranational tags (``(International)`` -> ``int``, which is not a 2-letter
    country code) yield ``None`` so the caller can fall back to the ccTLD.

    Deliberately CONSERVATIVE -- it reads only this explicit, delimited
    convention and never scans the whole title for a country word or demonym.
    That breadth would be far too noisy to apply automatically: ``Kyodo News
    (English)`` is Japanese (not British), ``German Marshall Fund`` is American,
    and ``Greek History Podcast`` names a topic, not an origin. Such matches are
    curated into the catalog by hand, never inferred at seed time.
    """
    if not name:
        return None
    m = _TITLE_COUNTRY_RE.search(name)
    if not m:
        return None
    # `accept_alpha3=False`: a three-letter parenthetical in a human title is an
    # ACRONYM far more often than a country code, and the two are indistinguishable
    # by shape. `(PRI)` is the Permaculture Research Institute and Puerto Rico;
    # `(ARM)` is the Alliance for Regenerative Medicine and Armenia. This function is
    # documented as deliberately conservative, and accepting alpha-3 here is exactly
    # the breadth the paragraph above refuses. Full names and alpha-2 still resolve,
    # and so do the name index's own shorthands (`USA`, `UK`), which are curated.
    code = normalize_country(m.group(1).strip(), accept_alpha3=False)
    return code if code and len(code) == 2 else None


def to_entry(
    *,
    name: str | None,
    url: str | None,
    country: str | None = None,
    language: str | None = None,
    source_type: str = "news",
    tags: list[str] | None = None,
) -> dict | None:
    """Build one catalog entry, or ``None`` if it should be dropped.

    Dropped when there is no name, no usable domain, or the domain is a social
    host. ``country`` is normalised to a lowercase 2-letter code; ``tags`` always
    include the source_type bucket for easy filtering.
    """
    domain = registrable_domain(url)
    if not name or not name.strip() or not domain or is_social(domain):
        return None
    cc = (country or "").strip().lower() or None
    if cc is not None and len(cc) != 2:
        cc = None
    entry: dict = {
        "name": name.strip(),
        "domain": domain,
        "source_type": source_type,
    }
    if cc:
        entry["country"] = cc
    lang = (language or "").strip().lower() or None
    if lang:
        entry["language"] = lang
    base_tags = list(tags or [])
    if source_type not in base_tags:
        base_tags.append(source_type)
    entry["tags"] = base_tags
    return entry


def dedup_entries(entries: list[dict], existing_domains: set[str] | None = None) -> dict:
    """Deduplicate entries by domain, within the batch and against ``existing_domains``.

    Returns ``{"kept": [...], "skipped_existing": int, "skipped_dupes": int}``.
    The first occurrence of a domain wins.
    """
    seen = set(existing_domains or set())
    kept: list[dict] = []
    skipped_existing = 0
    skipped_dupes = 0
    for e in entries:
        d = e.get("domain")
        if not d:
            continue
        if existing_domains and d in (existing_domains or set()):
            skipped_existing += 1
            continue
        if d in seen:
            skipped_dupes += 1
            continue
        seen.add(d)
        kept.append(e)
    return {"kept": kept, "skipped_existing": skipped_existing, "skipped_dupes": skipped_dupes}
