"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism

Copyright (C) 2026 Ideotion

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>.

For inquiries, contact: open-omniscience@ideotion.com
"""

"""
DuckDuckGo Search Module for Open Omniscience

This module provides functionality for searching the web using DuckDuckGo
to discover new sources and identify RSS feeds. It includes:
- Web search capabilities
- RSS feed detection
- Source discovery and validation
- Rate limiting and caching

Author: Ideotion
"""

import logging
import re
import time
from urllib.parse import parse_qsl, unquote, urljoin, urlparse

from src.monitoring.secret_scrub import log_failure, record_text
from src.utils.log_typed_text import text_said
from src.utils.logging_config import setup_logging
from src.utils.security import safe_href

logger = setup_logging("duckduckgo")


def _logged(url: str) -> str:
    """``url`` as a log line here writes it: its userinfo masked by the fetcher's own ``failure_url`` (R621), so a
    ``user:pass@`` link is not written into audit/duckduckgo.log or the error log. Imported on use: a top-level import would load
    ``src.ingest`` into every keyword pass, which imports this module through the services package."""
    from src.ingest.fetch_verdict import failure_url

    return failure_url(url)  # never raises; a URL it cannot read is withheld whole


def _logged_domain(domain: object) -> str:
    """A source's ``domain`` as a log line here writes it (R621, the independent read's S1). ``_extract_domain`` fills it with a
    URL's netloc, userinfo included, and it has no ``//``, so :func:`_logged` would leave it as it is: everything up to and
    including its LAST ``@`` is masked (``***@host``), and the rest is written by the fetcher's ``failure_netloc`` (whitespace
    encoded). Imported on use, as :func:`_logged` is. Never raises."""
    try:
        from src.ingest.fetch_verdict import USERINFO_MASK, failure_netloc

        _userinfo, at, host = str(domain).rpartition("@")
        return f"{USERINFO_MASK}{failure_netloc(host)}" if at else failure_netloc(host)
    except Exception:  # noqa: BLE001 - a log label; a domain that cannot be written is withheld whole
        return "<unreadable domain>"


class SearchRefusedByRobots(Exception):
    """The search was not sent because DuckDuckGo's robots.txt does not allow it (:class:`SearchDisallowedByRobots`) or could
    not be read (:class:`SearchRobotsUnavailable`: fail closed). The search page is a page for people, not a published API, so
    the robots.txt rule applies to it (SECURITY.md, Transport); a refusal is never worked around. ``reason`` is fixed by the
    class, so a caller reads it without reading the exception's words."""

    reason = ""

    def __init__(self) -> None:
        super().__init__(f"robots.txt {self.reason}")


class SearchDisallowedByRobots(SearchRefusedByRobots):
    reason = "disallowed"


class SearchRobotsUnavailable(SearchRefusedByRobots):
    reason = "unavailable"


#: The common feed addresses probed on every site a topic search returns (row 224, R761). A module constant
#: rather than a local list so the disclosure can be tied to it: ``src/static/net-hosts.js`` (the consent
#: popup's hover) and the "Discover by topic" row of ``docs/SECURITY.md`` name exactly these, and
#: ``tests/test_topic_discovery_disclosure_r761.py`` reddens when the three drift apart.
FEED_PROBE_PATHS: tuple[str, ...] = (
    "/rss",
    "/rss.xml",
    "/rss2.xml",
    "/rss2.0.xml",
    "/feed",
    "/feed.xml",
    "/atom.xml",
    "/rdf.xml",
    "/news/rss",
    "/rss/news",
    "/rss/feed",
    "/feed/rss",
    "/index.rss",
    "/index.xml",
    "/index.atom",
    "/blog/rss",
    "/blog/feed",
    "/posts/rss",
    "/articles/rss",
)


class DuckDuckGoSearch:
    """
    A class for performing web searches using DuckDuckGo.

    DuckDuckGo provides a free, privacy-focused search API that can be used
    for source discovery. This class handles:
    - Search queries
    - Result parsing
    - RSS feed detection
    - Rate limiting

    Note: DuckDuckGo's official API is rate-limited. This implementation
    uses the HTML interface with proper User-Agent and delays.
    """

    BASE_URL = "https://html.duckduckgo.com/html/"
    #: The host the search talks to: ``html.duckduckgo.com``, exactly the host of ``BASE_URL`` and the one the consent popup's topic
    #: discovery lane names (R143), not the bare domain or any other host under it. A request or a redirect hop to any other host is
    #: refused (``src.safety.fetcher.refuse_unlisted_host``); the result links it parses are never fetched here.
    ALLOWED_HOSTS = ("html.duckduckgo.com",)
    USER_AGENT = "Mozilla/5.0 (compatible; OpenOmniscience/1.0; +https://github.com/ideotion/Open-Omniscience)"

    # Rate limiting
    MIN_DELAY_SECONDS = 2.0  # Minimum delay between requests
    last_request_time: float = 0  # set from time.time() -- seconds, not a whole number

    # Common RSS link text patterns
    RSS_LINK_PATTERNS = [
        r"RSS",
        r"Feed",
        r"Subscribe",
        r"News Feed",
        r"XML Feed",
        r"Atom",
        r"RDF",
    ]

    @classmethod
    def _enforce_rate_limit(cls):
        """Enforce rate limiting between requests."""
        elapsed = time.time() - cls.last_request_time
        if elapsed < cls.MIN_DELAY_SECONDS:
            time.sleep(cls.MIN_DELAY_SECONDS - elapsed)
        cls.last_request_time = time.time()

    @classmethod
    def _robots_allow(cls) -> None:
        """Raise :class:`SearchRefusedByRobots` unless ``html.duckduckgo.com/robots.txt`` allows ``BASE_URL``, for the app's
        own crawler agent and for ``USER_AGENT``, the one the search sends. Read through the ethical fetcher held to
        ``ALLOWED_HOSTS``. Any other failure of the read (the kill switch, which names itself; a protected mode with no proxy)
        leaves this method unchanged, never as a robots verdict; ``discover_sources_by_topic`` still folds those into ``[]``, as
        it does for the same failures of the search request itself, and its route names the kill switch on its own."""
        from src.ingest import RobotsDisallowed, RobotsUnavailable
        from src.safety.fetcher import require_robots_allow

        try:
            require_robots_allow(cls.BASE_URL, cls.ALLOWED_HOSTS, user_agents=(cls.USER_AGENT,))
        except RobotsDisallowed:
            raise SearchDisallowedByRobots() from None
        except RobotsUnavailable:
            raise SearchRobotsUnavailable() from None

    @classmethod
    def search(
        cls,
        query: str,
        max_results: int = 10,
        region: str = "wt-wt",
        safe_search: str = "1",
        time_range: str | None = None,
    ) -> list[dict]:
        """
        Perform a web search using DuckDuckGo.

        Args:
            query: The search query string
            max_results: Maximum number of results to return (default: 10)
            region: Region code (e.g., "wt-wt" for worldwide, "us-en" for US English)
            safe_search: Safe search level (0=off, 1=moderate, 2=strict)
            time_range: Time range filter (e.g., "d" for day, "w" for week, "m" for month, "y" for year)

        Returns:
            List of search result dictionaries, each containing:
            - title: The title of the result
            - url: The URL of the result
            - snippet: The description snippet
            - domain: The domain of the result

        Raises:
            SearchRefusedByRobots: robots.txt does not allow the search page, or could not be read (fail closed)
            Exception: If the search fails
        """
        cls._robots_allow()
        cls._enforce_rate_limit()

        params = {
            "q": query,
            "kl": region,
            "p": safe_search,
        }

        if time_range:
            params["df"] = time_range

        headers = {
            "User-Agent": cls.USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        }

        # Through the one guarded session: the gated discovery channel now obeys
        # the kill switch and the protected-mode proxy like every other path. The
        # HTML endpoint expects a browser-like UA (cls.USER_AGENT), set on the
        # session; per-request headers carry only Accept/Accept-Language.
        from src.safety.fetcher import guarded_session

        session = guarded_session(user_agent=cls.USER_AGENT, allowed_hosts=cls.ALLOWED_HOSTS)
        try:
            logger.info(f"Searching DuckDuckGo: query {text_said(query)}")
            response = session.post(cls.BASE_URL, data=params, headers=headers, timeout=30)
            response.raise_for_status()

            results = cls._parse_results(response.text, max_results)
            logger.info(f"Found {len(results)} results: query {text_said(query)}")
            return results

        except Exception as e:
            # Broad on purpose: catches transport errors AND NetworkBlocked (kill
            # switch) without importing requests here -- keeps this module off the
            # socket-importer allowlist. Surfaced honestly to the caller.
            log_failure(logger, "DuckDuckGo search failed", e, quotes_input=True)
            raise Exception(f"DuckDuckGo search failed: {record_text(e)}") from e

    @classmethod
    def _parse_results(cls, html: str, max_results: int) -> list[dict]:
        """
        Parse search results from DuckDuckGo HTML.

        Args:
            html: The HTML content from DuckDuckGo
            max_results: Maximum number of results to parse

        Returns:
            List of parsed result dictionaries
        """
        results = []

        # DuckDuckGo result links: <a class="result__a" href="...">title</a>
        link_pattern = re.compile(r'<a class="result__a" href="(.*?)">(.*?)</a>', re.DOTALL)

        # Find all result links
        matches = link_pattern.findall(html)

        for _i, (url, title) in enumerate(matches[:max_results]):
            # Clean up the URL
            url = cls._clean_url(url)
            if not url:
                continue

            # Extract domain
            domain = cls._extract_domain(url)

            # Try to find snippet - look for text after the title link
            snippet = ""

            # Create result
            result = {
                "title": cls._clean_text(title),
                "url": url,
                "snippet": snippet,
                "domain": domain,
            }
            results.append(result)

        return results

    # DuckDuckGo's HTML endpoint wraps every result in its OWN redirector rather
    # than linking the publisher directly:
    #     //duckduckgo.com/l/?uddg=<percent-encoded target>&rut=<signature>
    # The path is ``/l/`` (historically also ``/l``) and the host is either absent
    # (a protocol-relative or root-relative href) or a duckduckgo.com host. The
    # target we want is the ``uddg`` parameter; everything else on that URL is
    # DuckDuckGo's own bookkeeping.
    _REDIRECT_PATHS = frozenset({"/l/", "/l"})
    _REDIRECT_TARGET_PARAM = "uddg"
    _REDIRECT_HOST = "duckduckgo.com"

    @classmethod
    def _unwrap_search_redirect(cls, url: str) -> str | None:
        """Resolve a DuckDuckGo ``/l/?uddg=`` redirect to the publisher URL it names.

        Returns the URL to carry on with: the unwrapped target for a redirect,
        ``url`` UNCHANGED for anything that is not one (so every non-redirect
        result takes a byte-identical path through ``_clean_url``), and ``None``
        for a redirect whose ``uddg`` is missing or is not an absolute http(s)
        URL -- discarding it, which is exactly what ``_clean_url`` already did to
        the whole family before this existed.

        THE TWO REFUSALS ARE THIS FUNCTION'S OWN CONTRACT, not a load-bearing
        layer under ``_clean_url``: measured against the mutant that drops each of
        them, the caller's later ``scheme``/``netloc`` check and ``safe_href`` reach
        the same verdict for every relative, scheme-less and dangerous-scheme
        target -- so at the ``_clean_url`` level they are equivalent, and they are
        pinned by DIRECT tests of this helper instead. What is NOT equivalent is
        the missing-target case on an ABSOLUTE redirector URL
        (``https://duckduckgo.com/l/?rut=…``): returning that instead of ``None``
        gives ``_clean_url`` a perfectly valid https URL and registers
        **duckduckgo.com itself as a discovered source**. Keeping the refusals here
        means this classmethod answers honestly for a caller that is not
        ``_clean_url``, rather than relying on guards that live in it.

        WHY THIS IS HERE AND NOT LATER (PRH-03): ``_clean_url`` strips the query
        string *before* it validates, so the redirect arrived at the validator as
        ``//duckduckgo.com/l/`` -- scheme-less, therefore dropped. Every real
        redirect result was discarded in the one sanctioned external discovery
        channel, silently, with the search reporting an empty or short result
        list rather than an error.

        A ``ValueError`` from ``urlparse`` (an unterminated IPv6 literal) means
        this is not a redirect we can read; the raw URL is returned unchanged and
        the caller's own validation refuses it, byte-identically to before.
        """
        try:
            parts = urlparse(url.replace("&amp;", "&"))
        except ValueError as e:
            log_failure(logger, "redirect unwrap: unparseable URL, left as-is", e, level=logging.DEBUG, quotes_input=True)
            return url
        host = (parts.hostname or "").lower()
        if parts.path not in cls._REDIRECT_PATHS:
            return url
        if host and host != cls._REDIRECT_HOST and not host.endswith("." + cls._REDIRECT_HOST):
            return url
        target = ""
        for key, val in parse_qsl(parts.query, keep_blank_values=False):
            if key.lower() == cls._REDIRECT_TARGET_PARAM and val:
                target = unquote(val)
                break
        if not target:
            logger.debug(f"redirect unwrap: no {cls._REDIRECT_TARGET_PARAM} target in the URL")
            return None
        if not target.lower().startswith(("http://", "https://")):
            logger.debug("redirect unwrap: target is not an absolute http(s) URL")
            return None
        return target

    @classmethod
    def _clean_url(cls, url: str) -> str | None:
        """Clean and validate a URL from search results."""
        if not url:
            return None

        # Resolve DuckDuckGo's own redirector FIRST -- before the query strip
        # below, which would otherwise take the target with it (PRH-03).
        unwrapped = cls._unwrap_search_redirect(url)
        if unwrapped is None:
            return None
        url = unwrapped

        # Remove tracking parameters
        url = re.sub(r"\/\*[^*]+\*\/", "/", url)
        # Remove the query string. The discovery consumer keeps only the DOMAIN
        # (dedup, source identity) and uses the URL as a homepage to look for RSS
        # feeds under, so dropping the query is right for that use -- but it is
        # NOT right for a URL whose query IS the article address
        # (``/news/?articleid=2504``), and that is why the redirect above has to
        # be resolved before this line rather than after it.
        url = re.sub(r"\?.*$", "", url)

        # Decode URL encoding
        try:
            url = url.replace("&amp;", "&")
            url = unquote(url)
        except (ValueError, UnicodeError) as e:  # malformed encoding: keep the raw URL
            log_failure(logger, "URL unquote failed, keeping raw form", e, level=logging.DEBUG, quotes_input=True)

        # Validate URL
        try:
            parsed = urlparse(url)
            if not parsed.scheme or not parsed.netloc:
                return None
        except ValueError as e:  # e.g. invalid IPv6 literal in netloc
            log_failure(logger, "URL validation failed", e, level=logging.DEBUG, quotes_input=True)
            return None
        # Belt-and-braces scheme allowlist: only http(s) is a real source URL. The
        # downstream fetch re-guards (robots/SSRF/scheme), but a discovery result
        # carrying javascript:/data:/file: should never leave this function.
        if not safe_href(url):
            logger.debug("URL rejected (non-http(s) scheme)")
            return None
        return url

    @classmethod
    def _extract_domain(cls, url: str) -> str:
        """Extract the domain from a URL."""
        try:
            parsed = urlparse(url)
            domain = parsed.netloc
            # Remove www. prefix
            if domain.startswith("www."):
                domain = domain[4:]
            return domain
        except ValueError as e:  # malformed URL
            log_failure(logger, "domain extraction failed", e, level=logging.DEBUG, quotes_input=True)
            return ""

    @classmethod
    def _clean_text(cls, text: str) -> str:
        """Clean text by removing HTML tags and entities."""
        if not text:
            return ""

        # Remove HTML tags
        text = re.sub(r"<[^>]+>", "", text)

        # Decode HTML entities
        text = text.replace("&amp;", "&")
        text = text.replace("&lt;", "<")
        text = text.replace("&gt;", ">")
        text = text.replace("&quot;", '"')
        text = text.replace("&#39;", "'")

        # Normalize whitespace
        text = re.sub(r"\s+", " ", text).strip()

        return text

    @classmethod
    def discover_rss_feeds(cls, url: str, timeout: int = 10, fetcher=None) -> list[str]:
        """
        Discover RSS feeds for a given URL.

        This method:
        1. Fetches the HTML content of the URL
        2. Looks for <link> tags with RSS/Atom types
        3. Probes common RSS feed paths
        4. Validates found feeds

        All HTTP fetches go through the shared :class:`~src.ingest.EthicalFetcher`
        (finding ETH-01), so robots.txt is honoured fail-closed, internal/SSRF
        targets are refused, and per-host rate limiting applies -- discovery is
        held to the same ethical-scraping contract as ingestion. A refusal
        (robots disallow, blocked target, fetch failure) yields no feeds rather
        than a raw fallback.

        Args:
            url: The URL to search for RSS feeds
            timeout: Request timeout in seconds (informational; the fetcher owns
                the real timeout)
            fetcher: Optional EthicalFetcher (dependency-injected for tests);
                one is built from the current safety settings if omitted.

        Returns:
            List of discovered RSS feed URLs
        """
        from src.ingest import FetchError

        if fetcher is None:
            from src.safety.fetcher import make_fetcher

            fetcher = make_fetcher()

        feeds = []

        try:
            # Fetch the page through the ethical fetch path (robots/SSRF/rate-limit).
            try:
                html = fetcher.fetch(url, require_html=True).content
            except FetchError as e:
                log_failure(logger, "Ethical fetch refused or failed", e, level=logging.INFO, quotes_input=True)
                return []

            # Method 1: Look for <link> tags with RSS/Atom types
            link_pattern = re.compile(
                r'<link[^>]+(?:type=["\'](?:application\/(?:rss\+xml|atom\+xml)|text\/xml)["\']|'
                + r'rel=["\'](?:alternate|rss|atom)["\'])[^>]+href=["\']([^"\']+)["\']',
                re.IGNORECASE,
            )

            for match in link_pattern.finditer(html):
                feed_url = match.group(1)
                feed_url = cls._resolve_url(feed_url, url)
                if feed_url and feed_url not in feeds:
                    feeds.append(feed_url)

            # Method 2: Try common RSS feed paths (FEED_PROBE_PATHS, the list the disclosure names)
            for path in FEED_PROBE_PATHS:
                feed_url = cls._resolve_url(path, url)
                if feed_url and feed_url not in feeds:
                    # Probe the candidate path through the same ethical fetcher
                    # (require_html=False since feeds are XML). A refusal/miss is
                    # swallowed -- this is opportunistic discovery.
                    try:
                        probe = fetcher.fetch(feed_url, require_html=False)
                        ct = probe.content_type.lower()
                        if (
                            "xml" in ct
                            or "rss" in ct
                            or "atom" in ct
                            or cls._is_xml_content(probe.content[:1024])
                        ):
                            feeds.append(feed_url)
                    except FetchError:
                        pass

            logger.info(f"Discovered {len(feeds)} potential RSS feeds on a page")

            # Validate feeds
            valid_feeds = []
            for feed_url in feeds:
                if cls._validate_rss_feed(feed_url, fetcher=fetcher):
                    valid_feeds.append(feed_url)
                    logger.info("Valid RSS feed found")

            return valid_feeds

        except Exception as exc:  # last resort: degrade gracefully, but never opaquely
            log_failure(logger, "Unexpected error discovering RSS feeds", exc, quotes_input=True)
            return []

    @classmethod
    def _resolve_url(cls, path: str, base_url: str) -> str | None:
        """Resolve a relative URL path against a base URL."""
        try:
            if path.startswith("http://") or path.startswith("https://"):
                return path

            # Ensure base_url ends with / for proper joining
            if not base_url.endswith("/"):
                base_url += "/"

            parsed_base = urlparse(base_url)
            resolved = urljoin(
                f"{parsed_base.scheme}://{parsed_base.netloc}{parsed_base.path}", path
            )
            return resolved
        except ValueError as e:  # urlparse/urljoin on malformed input
            log_failure(logger, "URL resolve failed", e, level=logging.DEBUG, quotes_input=True)
            return None

    @classmethod
    def _validate_rss_feed(cls, url: str, timeout: int = 5, fetcher=None) -> bool:
        """
        Validate if a URL points to a valid RSS/Atom feed.

        Fetches through the EthicalFetcher (ETH-01) with ``require_html=False``
        since feeds are XML. A refusal or failure means "not a usable feed".

        Args:
            url: The URL to validate
            timeout: Request timeout in seconds (informational; fetcher owns it)
            fetcher: Optional EthicalFetcher (built from safety settings if None)

        Returns:
            True if the URL is a valid RSS/Atom feed, False otherwise
        """
        from src.ingest import FetchError

        if fetcher is None:
            from src.safety.fetcher import make_fetcher

            fetcher = make_fetcher()

        try:
            result = fetcher.fetch(url, require_html=False)
            content_type = result.content_type
            if (
                "xml" not in content_type.lower()
                and "rss" not in content_type.lower()
                and "atom" not in content_type.lower()
            ):
                if not cls._is_xml_content(result.content[:1024]):
                    return False
            return True
        except FetchError as e:
            log_failure(logger, "RSS feed validation refused/failed", e, level=logging.DEBUG, quotes_input=True)
            return False
        except Exception as e:
            log_failure(logger, "RSS feed validation error", e, level=logging.DEBUG, quotes_input=True)
            return False

    @classmethod
    def _is_xml_content(cls, content: str) -> bool:
        """Check if content appears to be XML."""
        # Look for XML declaration or RSS/Atom tags
        xml_patterns = [
            r"<\?xml",  # XML declaration ('?' must be escaped; '<?' made '<' optional)
            r"<rss\s",
            r"<rss>",
            r"<feed\s",
            r"<feed>",
            r"<rdf\s",
            r"<rdf>",
            r"xmlns=",
        ]

        for pattern in xml_patterns:
            if re.search(pattern, content, re.IGNORECASE):
                return True
        return False

    @classmethod
    def discover_sources_by_topic(
        cls, topic: str, max_sources: int = 20, region: str = "wt-wt"
    ) -> list[dict]:
        """
        Discover news sources for a specific topic.

        Args:
            topic: The topic to search for (e.g., "technology news", "financial markets")
            max_sources: Maximum number of sources to return
            region: Region code for localized results

        Returns:
            List of discovered source dictionaries, each containing:
            - name: Source name (extracted from domain or title)
            - domain: The domain of the source
            - url: The homepage URL
            - rss_urls: List of discovered RSS feed URLs
            - relevance: Relevance score (0-1)
        """
        sources: list[dict] = []
        seen_domains = set()

        # Build search query
        query = f"{topic} site:news OR site:media OR site:journal"

        try:
            from src.ingest import transport_stopped
            from src.safety.fetcher import make_fetcher

            # Perform search
            results = cls.search(query, max_results=50, region=region)
            fetcher = make_fetcher()

            for result in results:
                domain = result.get("domain", "")
                if not domain or domain in seen_domains:
                    continue

                seen_domains.add(domain)

                # Discover RSS feeds (one fetcher for the run, so a change of the fetch mode ends it: row 1349)
                rss_urls = cls.discover_rss_feeds(result.get("url", ""), fetcher=fetcher)
                if transport_stopped(fetcher):
                    break  # not asked, or cut: this site is not one "without a feed"

                # Create source info
                source_info = {
                    "name": result.get("title", domain.replace(".", " ").title()),
                    "domain": domain,
                    "url": result.get("url", ""),
                    "rss_urls": rss_urls,
                    "relevance": 1.0 - (len(sources) / max_sources) if max_sources > 0 else 1.0,
                }

                sources.append(source_info)

                if len(sources) >= max_sources:
                    break

            logger.info(f"Discovered {len(sources)} sources: topic {text_said(topic)}")
            return sources

        except SearchRefusedByRobots:
            raise  # a refusal, not an empty result: the caller says which (never "Discovered 0 sources")
        except Exception as exc:  # last resort: degrade gracefully, but never opaquely
            log_failure(logger, f"Unexpected error discovering sources: topic {text_said(topic)}", exc, quotes_input=True)
            return []

    @classmethod
    def find_missing_rss_feeds(
        cls, sources: list[dict], timeout: int = 10, fetcher=None
    ) -> list[dict]:
        """
        Find missing RSS feeds for a list of sources.

        A single EthicalFetcher is shared across the batch so per-host rate
        limiting and the robots cache carry over between sources (ETH-01).

        Args:
            sources: List of source dictionaries with 'domain' and optionally 'url' keys
            timeout: Request timeout in seconds
            fetcher: Optional shared EthicalFetcher (built once if omitted)

        Returns:
            List of sources with discovered RSS feeds added
        """
        if fetcher is None:
            from src.safety.fetcher import make_fetcher

            fetcher = make_fetcher()

        results = []
        from src.ingest import transport_stopped

        for place, source in enumerate(sources, 1):
            domain = source.get("domain", "")
            url = source.get("url", f"https://{domain}")

            if not domain:
                results.append(source)
                continue

            # Check if source already has RSS URL
            if source.get("rss_url"):
                results.append(source)
                continue

            # Try to discover RSS feeds (shared fetcher = shared rate-limit state)
            rss_urls = cls.discover_rss_feeds(url, timeout=timeout, fetcher=fetcher)
            if transport_stopped(fetcher):
                break  # row 1349: this source and the rest were not asked, so they are not in the answer

            # Update source
            updated_source = source.copy()
            if rss_urls:
                updated_source["rss_url"] = rss_urls[0]
                updated_source["rss_urls"] = rss_urls

            results.append(updated_source)

            if rss_urls:
                logger.info(f"Found an RSS feed for a source ({place} of {len(sources)})")
            else:
                logger.warning(f"No RSS feed found for a source ({place} of {len(sources)})")

        return results


# Convenience functions for module-level usage
def search(query: str, max_results: int = 10, **kwargs) -> list[dict]:
    """Perform a DuckDuckGo web search."""
    return DuckDuckGoSearch.search(query, max_results, **kwargs)


def discover_rss_feeds(url: str, **kwargs) -> list[str]:
    """Discover RSS feeds for a URL."""
    return DuckDuckGoSearch.discover_rss_feeds(url, **kwargs)


def discover_sources_by_topic(topic: str, **kwargs) -> list[dict]:
    """Discover sources for a topic."""
    return DuckDuckGoSearch.discover_sources_by_topic(topic, **kwargs)


def find_missing_rss_feeds(sources: list[dict], **kwargs) -> list[dict]:
    """Find missing RSS feeds for sources."""
    return DuckDuckGoSearch.find_missing_rss_feeds(sources, **kwargs)


if __name__ == "__main__":
    # Example usage
    print("Testing DuckDuckGo search...")

    # Test search
    try:
        results = search("technology news", max_results=5)
        print("\nSearch results for 'technology news':")
        for i, result in enumerate(results, 1):
            print(f"{i}. {result.get('title', 'No title')} - {result.get('url', 'No URL')}")

        # Test RSS discovery
        if results:
            print("\nDiscovering RSS feeds for first result...")
            feeds = discover_rss_feeds(results[0]["url"])
            print(f"Found {len(feeds)} RSS feeds:")
            for feed in feeds:
                print(f"  - {_logged(feed)}")

        # Test source discovery
        print("\nDiscovering sources for 'financial news'...")
        sources = discover_sources_by_topic("financial news", max_sources=5)
        print(f"Found {len(sources)} sources:")
        for source in sources:
            print(f"  - {source.get('name', 'Unknown')} ({source.get('domain', 'No domain')})")
            if source.get("rss_urls"):
                print(f"    RSS: {_logged(source['rss_urls'][0])}")

    except Exception as e:
        print(f"Error: {record_text(e)}")
