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
Link Extractor Service for Open Omniscience

This module provides functionality for extracting links from HTML content,
including URL normalization, link text extraction, and position tracking.

Author: Open Omniscience Team
"""

import logging
import re
from bisect import bisect_left
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlparse, urlsplit, urlunparse

from bs4 import BeautifulSoup

from src.monitoring.secret_scrub import log_failure

# Configure logging
logger = logging.getLogger(__name__)


def _host_label(netloc: str) -> str:
    """A link's ``domain`` label: the host and port of ``netloc``, lower-cased, without its userinfo (R628).

    The userinfo is everything before the LAST ``@``, as ``urllib.parse`` reads it (``.hostname`` and ``.port`` read what follows),
    and a host and port hold no ``@``. Before, the label was the whole netloc lower-cased, so a link kept its credentials in the
    label, and the social, ad and tracking checks (a substring search over the label) could be steered by them:
    ``https://twitter.com:x@news.example/a`` read as social. Pure string work, so it never raises."""
    return netloc.rpartition("@")[2].lower()


def _site(netloc: str) -> str:
    """The site ``netloc`` names, for internal against external: the host after the LAST ``@``, as ``urllib.parse`` reads it
    (lower-cased, an IPv6 literal without its brackets), without its port or a leading ``www.`` (R628).

    The same reading as ``src.ingest.crawl._registrable_host`` (R624), written here so that this module does not load ``src.ingest``
    (R621); a test holds the two equal. Before, two whole netlocs were compared, so a link to the page's own host written with a
    userinfo, a port or ``www.`` read as external and was stored as an outbound link with its credentials. Never raises: a host
    ``urllib.parse`` cannot read comes back as written after the userinfo, as the crawl's does."""
    after = netloc.rpartition("@")[2]
    try:
        host = urlsplit("//" + after).hostname or ""
    except ValueError:
        host = after
    return host[4:] if host.startswith("www.") else host


_OPENING_TAG = re.compile(r"<[A-Za-z][^<>]*>")

#: The most outbound links kept for one article (a page that is only a list of links).
MAX_LINKS = 300

#: As much of a link's text as is stored.
LINK_TEXT_MAX = 500


class _Places:
    """Where a text beginning with an opening tag stands in a page: the answers of ``html.find(text, start)``, from an index of
    the page's opening tags, so a page's links are not each looked for through the whole page."""

    def __init__(self, html: str) -> None:
        self._html = html
        self._at: dict[str, list[int]] = {}
        for m in _OPENING_TAG.finditer(html):
            self._at.setdefault(m.group(), []).append(m.start())

    def find(self, text: str, start: int) -> int:
        places = self._at.get(text[: text.index(">") + 1], [])
        first = bisect_left(places, start)
        if len(places) - first > 200:  # one tag repeated over a whole page: the plain search is the faster one
            return self._html.find(text, places[first])
        for i in range(first, len(places)):
            if self._html.startswith(text, places[i]):
                return places[i]
        return -1


class LinkExtractor:
    """
    Service for extracting links from HTML content.

    This class provides methods to:
    - Extract all links from HTML content
    - Normalize URLs for duplicate detection
    - Extract link text and context
    - Track link positions
    - Filter links by type
    """

    def __init__(self):
        """Initialize the LinkExtractor."""
        # Patterns for identifying different types of links
        self.image_extensions = {".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".bmp", ".ico"}
        self.script_extensions = {".js", ".javascript"}
        self.stylesheet_extensions = {".css"}
        self.document_extensions = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"}
        self.media_extensions = {".mp3", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".mpeg"}

        # Patterns for social media URLs
        self.social_media_domains = {
            "facebook.com",
            "fb.com",
            "twitter.com",
            "x.com",
            "linkedin.com",
            "instagram.com",
            "youtube.com",
            "youtu.be",
            "tiktok.com",
            "reddit.com",
            "pinterest.com",
            "tumblr.com",
            "snapchat.com",
            "whatsapp.com",
            "telegram.org",
        }

        # Patterns for ad networks
        self.ad_network_domains = {
            "googleads.g.doubleclick.net",
            "pagead2.googlesyndication.com",
            "adservice.google.com",
            "adsystem.com",
            "adserver.com",
            "openx.net",
            "rubiconproject.com",
            "pubmatic.com",
            "indexww.com",
            "adnxs.com",
            "casalemedia.com",
            "media.net",
            "revcontent.com",
        }

        # Patterns for tracking/analytics
        self.tracking_domains = {
            "google-analytics.com",
            "googlesyndication.com",
            "doubleclick.net",
            "scorecardresearch.com",
            "comscore.com",
            "nielsen.com",
            "quantserve.com",
            "chartbeat.com",
            "newrelic.com",
        }

    def extract_links(
        self, html_content: str, base_url: str | None = None, article_id: int | None = None
    ) -> list[dict[str, Any]]:
        """
        Extract all links from HTML content.

        Args:
            html_content: HTML content to extract links from
            base_url: Base URL for resolving relative links
            article_id: ID of the article (for reference)

        Returns:
            List of dictionaries containing link information:
            - url: Original URL
            - normalized_url: Normalized URL
            - link_text: Link text (anchor text)
            - position: Character position in HTML
            - link_type: Type of link (internal, external, image, script, stylesheet, etc.)
            - html_tag: HTML tag that contained the link (a, img, script, link, etc.)
            - html_attributes: Dictionary of HTML attributes
            - domain: Domain of the URL
            - path: Path of the URL
            - query: Query string of the URL
            - fragment: Fragment identifier of the URL
            - is_absolute: Whether the URL is absolute
            - is_relative: Whether the URL is relative
            - article_id: ID of the article
            - created_at: Timestamp when the link was extracted
        """
        if not html_content or not html_content.strip():
            logger.warning("Empty HTML content provided for link extraction")
            return []

        extracted_links = []

        try:
            # Parse HTML with BeautifulSoup
            soup = BeautifulSoup(html_content, "html.parser")

            # Find all elements that can contain links
            link_elements = soup.find_all(
                ["a", "img", "script", "link", "iframe", "source", "video", "audio"]
            )

            current_position = 0

            for element in link_elements:
                # Get the position of the element in the HTML
                element_start = html_content.find(str(element), current_position)
                if element_start == -1:
                    continue

                current_position = element_start

                # Extract link information based on element type. A single malformed URL
                # (e.g. an invalid IPv6 literal like http://[::1 that raises "Invalid IPv6
                # URL" in urlparse) must not abort the WHOLE article's link extraction and
                # trigger the regex fallback — skip just that element (field 2026-07-01).
                try:
                    link_info = self._extract_link_from_element(
                        element, base_url, article_id, current_position
                    )
                except Exception as e:  # noqa: BLE001 - one bad link never breaks the rest
                    log_failure(logger, "skipping a link element", e, level=logging.DEBUG)
                    continue

                if link_info:
                    extracted_links.append(link_info)

        except Exception as e:
            log_failure(logger, "Error extracting links from HTML", e)
            # Fallback to regex-based extraction. The fallback must be MORE resilient than
            # the primary, never less: a malformed URL here must degrade to "no links",
            # never crash the caller's link indexing (field 2026-07-01).
            try:
                extracted_links = self._extract_links_with_regex(html_content, base_url, article_id)
            except Exception as e2:  # noqa: BLE001 - link extraction is best-effort, never fatal
                log_failure(logger, "regex link fallback failed", e2, level=logging.DEBUG)
                extracted_links = []

        return extracted_links

    def outbound_links(self, html_content: str | None, base_url: str, limit: int = MAX_LINKS) -> list[dict[str, Any]]:
        """The page's outbound links to keep for an article, in page order: external, each address once, at most ``limit``.

        Row 1696 (R1265). :meth:`extract_links` drops every element whose HTML, written again by the parser, is not in the page
        letter for letter, and so misses most links of most pages. This reads every element, where the parser found it. What
        COUNTS as an outbound link is unchanged (:meth:`_determine_link_type`: images, scripts, frames, social, ad, tracking,
        document and same-site links stay out).

        ``classification`` says which way finds the link (:mod:`src.analytics.link_reading`). The links the old way finds are
        exactly those it kept, with the same position and text, and they come before the others when ``limit`` cuts."""
        from src.analytics.link_reading import READ_BY_BOTH, READ_ONLY_NOW

        if not html_content or not html_content.strip():
            return []
        try:
            soup = BeautifulSoup(html_content, "html.parser")
            # Every tag the old way looked for, because it searched on from wherever the last one was found.
            elements = soup.find_all(["a", "img", "script", "link", "iframe", "source", "video", "audio"])
        except Exception as e:  # noqa: BLE001 - a page the parser cannot read: what the old way falls back to
            log_failure(logger, "Error reading a page's links", e)
            before: dict[str, dict[str, Any]] = {}
            for old in self.extract_links(html_content, base_url):
                self._keep(before, old, READ_BY_BOTH, limit)
            return list(before.values())

        places = _Places(html_content)
        line, line_start = 1, 0  # the parser gives a line and a column, in page order
        both: dict[str, dict[str, Any]] = {}
        every: dict[str, dict[str, Any]] = {}
        old_position = 0
        for element in elements:
            link: dict[str, Any] | None = None
            try:
                if element.name in ("a", "link"):  # no other tag is ever an outbound link (_determine_link_type)
                    while line < (element.sourceline or 1):
                        line, line_start = line + 1, html_content.index("\n", line_start) + 1
                    link = self._extract_link_from_element(
                        element, base_url, None, line_start + (element.sourcepos or 0))
            except Exception as e:  # noqa: BLE001 - one bad link never breaks the rest
                log_failure(logger, "skipping a link element", e, level=logging.DEBUG)
            found = places.find(str(element), old_position)
            if found != -1:
                old_position = found
                if link:
                    self._keep(both, {**link, "position": found}, READ_BY_BOTH, limit)
            # A <link> is an instruction to the browser (a font to fetch, a host to connect to), not something a reader can
            # follow; nor is an address that is no web address (a share button's ``whatsapp://send``). The few of either
            # that the old way kept stay, and no more come in.
            if link and element.name == "a" and link["normalized_url"]:
                self._keep(every, link, READ_ONLY_NOW, None)
        for address, link in every.items():
            if len(both) >= limit:
                break
            both.setdefault(address, link)
        return sorted(both.values(), key=lambda link: link["position"])

    @staticmethod
    def _keep(kept: dict[str, dict[str, Any]], link: dict[str, Any], word: str, limit: int | None) -> None:
        """Add ``link`` to ``kept`` under its address, if it is an outbound link not there yet and there is room."""
        address = link.get("normalized_url") or link.get("url")
        if link.get("link_type") == "external" and address and address not in kept and (limit is None or len(kept) < limit):
            # Cut to what is stored: the text of a link left open is the rest of the page, up to 300 times over.
            kept[address] = {**link, "link_text": link["link_text"][:LINK_TEXT_MAX], "classification": word}

    def _extract_link_from_element(
        self, element, base_url: str | None, article_id: int | None, position: int
    ) -> dict[str, Any] | None:
        """
        Extract link information from a BeautifulSoup element.

        Args:
            element: BeautifulSoup element
            base_url: Base URL for resolving relative links
            article_id: ID of the article
            position: Character position in HTML

        Returns:
            Dictionary containing link information, or None if no valid link
        """
        tag_name = element.name
        link_url = None
        link_text = ""

        # Extract URL based on element type
        if tag_name == "a":
            link_url = element.get("href")
            link_text = element.get_text(strip=True) or ""
        elif tag_name == "img":
            link_url = element.get("src")
            link_text = element.get("alt", "") or ""
        elif tag_name == "script":
            link_url = element.get("src")
            link_text = ""
        elif tag_name == "link":
            link_url = element.get("href")
            link_text = ""
        elif tag_name == "iframe":
            link_url = element.get("src")
            link_text = element.get("title", "") or ""
        elif tag_name in ["source", "video", "audio"]:
            link_url = element.get("src")
            link_text = ""

        if not link_url:
            return None

        # Resolve relative URLs
        if base_url and not link_url.startswith(
            ("http://", "https://", "ftp://", "mailto:", "tel:", "javascript:", "#")
        ):
            try:
                link_url = urljoin(base_url, link_url)
            except Exception as e:
                # imported on use: this module must not load src.ingest (R621)
                from src.ingest.fetch_verdict import failure_url

                log_failure(
                    logger,
                    f"Error resolving relative URL {failure_url(link_url)} with base {failure_url(base_url)}",
                    e,
                    level=logging.WARNING,
                )

        # Normalize URL
        normalized_url = self.normalize_url(link_url)

        # Parse URL components
        parsed_url = urlparse(link_url)

        # Determine link type (base domain enables same-site internal/external)
        base_domain = urlparse(base_url).netloc if base_url else ""
        link_type = self._determine_link_type(link_url, parsed_url, tag_name, base_domain)

        # Extract HTML attributes
        html_attributes = dict(element.attrs)

        return {
            "url": link_url,
            "normalized_url": normalized_url,
            "link_text": link_text.strip() if link_text else "",
            "position": position,
            "link_type": link_type,
            "html_tag": tag_name,
            "html_attributes": html_attributes,
            "domain": _host_label(parsed_url.netloc) if parsed_url.netloc else "",
            "path": parsed_url.path,
            "query": parsed_url.query,
            "fragment": parsed_url.fragment,
            "is_absolute": bool(parsed_url.scheme and parsed_url.netloc),
            "is_relative": not bool(parsed_url.scheme and parsed_url.netloc),
            "article_id": article_id,
            "created_at": datetime.now(UTC).isoformat(),
        }

    def _extract_links_with_regex(
        self, html_content: str, base_url: str | None, article_id: int | None
    ) -> list[dict[str, Any]]:
        """
        Fallback method to extract links using regex when BeautifulSoup fails.

        Args:
            html_content: HTML content
            base_url: Base URL for resolving relative links
            article_id: ID of the article

        Returns:
            List of dictionaries containing link information
        """
        # Regex patterns for different types of links
        patterns = {
            "a_href": r'<a\s+[^>]*href=["\']([^"\']*)["\'][^>]*>(.*?)</a>',
            "img_src": r'<img\s+[^>]*src=["\']([^"\']*)["\'][^>]*>',
            "script_src": r'<script\s+[^>]*src=["\']([^"\']*)["\'][^>]*>',
            "link_href": r'<link\s+[^>]*href=["\']([^"\']*)["\'][^>]*>',
            "iframe_src": r'<iframe\s+[^>]*src=["\']([^"\']*)["\'][^>]*>',
        }

        extracted_links = []

        for tag, pattern in patterns.items():
            matches = re.finditer(pattern, html_content, re.IGNORECASE | re.DOTALL)
            for match in matches:
                url = match.group(1)
                link_text = match.group(2) if len(match.groups()) > 1 else ""

                if url and not url.startswith(("javascript:", "mailto:", "tel:", "#")):
                    # Resolve relative URLs
                    if base_url and not url.startswith(("http://", "https://", "ftp://")):
                        try:
                            url = urljoin(base_url, url)
                        except (ValueError, TypeError) as e:
                            log_failure(logger, "Failed to resolve relative URL", e, level=logging.DEBUG)

                    # A malformed URL (e.g. an invalid IPv6 literal like ``http://[::1``)
                    # raises ValueError "Invalid IPv6 URL" inside urlparse; SKIP that ONE
                    # link, never abort the whole article's link extraction (field report
                    # 2026-07-02: 5 crashes here recurring to 07-01 — the earlier guard
                    # covered the other extraction path but not this regex fallback).
                    try:
                        normalized_url = self.normalize_url(url)
                        parsed_url = urlparse(url)
                        base_netloc = urlparse(base_url).netloc if base_url else ""
                    except (ValueError, TypeError) as e:
                        # imported on use: this module must not load src.ingest (R621)
                        from src.ingest.fetch_verdict import failure_url

                        log_failure(logger, f"Skipping malformed link URL {failure_url(url)!r}", e, level=logging.DEBUG)
                        continue

                    link_info: dict[str, Any] = {
                        "url": url,
                        "normalized_url": normalized_url,
                        "link_text": link_text.strip() if link_text else "",
                        "position": match.start(),
                        "link_type": self._determine_link_type(
                            url,
                            parsed_url,
                            tag.split("_")[0],
                            base_netloc,
                        ),
                        "html_tag": tag.split("_")[0],
                        "html_attributes": {},
                        "domain": _host_label(parsed_url.netloc) if parsed_url.netloc else "",
                        "path": parsed_url.path,
                        "query": parsed_url.query,
                        "fragment": parsed_url.fragment,
                        "is_absolute": bool(parsed_url.scheme and parsed_url.netloc),
                        "is_relative": not bool(parsed_url.scheme and parsed_url.netloc),
                        "article_id": article_id,
                        "created_at": datetime.now(UTC).isoformat(),
                    }
                    extracted_links.append(link_info)

        return extracted_links

    def normalize_url(self, url: str) -> str:
        """
        Normalize a URL for duplicate detection.

        Args:
            url: URL to normalize

        Returns:
            Normalized URL
        """
        if not url:
            return ""
        url = url.strip()
        if not url:
            return ""

        try:
            # Parse the URL
            parsed = urlparse(url)

            # Only http(s) are real outbound web links worth de-duplicating. Skip
            # about:/javascript:/data:/mailto:/tel:/fragment-only and bare title text
            # ("http://bihar : <headline>" smuggled in with spaces): these were
            # reaching the .port access below and raising "Port could not be cast to
            # integer value" — caught, but noisy and pointless. They are not links.
            if parsed.scheme not in ("http", "https"):
                return ""
            if not parsed.netloc or " " in parsed.netloc:
                return ""

            # Remove default ports. ``.port`` raises ValueError on a malformed
            # authority (e.g. "about:blank:" behind an https:// prefix) — treat that
            # as "not a usable URL" rather than crashing the normaliser.
            try:
                port = parsed.port
            except ValueError:
                return ""
            if port and (
                (parsed.scheme == "http" and port == 80)
                or (parsed.scheme == "https" and port == 443)
            ):
                netloc = parsed.netloc.replace(f":{port}", "")
            else:
                netloc = parsed.netloc

            # Lowercase scheme and netloc
            scheme = parsed.scheme.lower()
            netloc = netloc.lower()

            # Remove www. prefix
            if netloc.startswith("www."):
                netloc = netloc[4:]

            # Remove empty path
            path = parsed.path or "/"

            # Remove fragment
            fragment = ""

            # Reconstruct URL
            normalized = urlunparse((scheme, netloc, path, parsed.params, parsed.query, fragment))

            # Remove trailing slash from path (except for root)
            if len(normalized) > 1 and normalized.endswith("/") and not normalized.endswith("://"):
                normalized = normalized[:-1]

            return normalized

        except Exception as e:
            # A URL we cannot normalise is not a usable outbound link; drop it
            # quietly (debug, not warning — these are malformed hrefs in scraped
            # HTML, not an app fault) instead of storing the raw garbage.
            # imported on use: this module must not load src.ingest (R621)
            from src.ingest.fetch_verdict import failure_url

            log_failure(logger, f"Could not normalise URL {failure_url(url)!r}", e, level=logging.DEBUG)
            return ""

    def _determine_link_type(
        self, url: str, parsed_url, tag_name: str, base_domain: str = ""
    ) -> str:
        """
        Determine the type of a link based on URL and tag.

        Args:
            url: The URL (already resolved to absolute when a base was available)
            parsed_url: Parsed URL components
            tag_name: HTML tag name
            base_domain: netloc of the page being analysed, for internal/external

        Returns:
            Link type string
        """
        # Check by tag first. A <link> is read exactly as an anchor is, by its URL below (the R628 reads, independent S1): its
        # branch here asked the parsed URL for a "rel" it never has, so it answered "external" whatever the host, and a page's
        # own <link href="/rss"> was stored as an outbound ArticleLink, with the page's login when the base URL carried one.
        # A stylesheet's href still types as one by its extension, as an anchor's would.
        if tag_name == "img":
            return "image"
        elif tag_name == "script":
            return "script"
        elif tag_name == "iframe":
            return "iframe"
        elif tag_name in ["video", "audio", "source"]:
            return "media"

        # Check by URL pattern: the host, never the userinfo (R628)
        domain = _host_label(parsed_url.netloc) if parsed_url.netloc else ""
        path = parsed_url.path.lower()

        # Check for social media
        for social_domain in self.social_media_domains:
            if social_domain in domain:
                return "social"

        # Check for ad networks
        for ad_domain in self.ad_network_domains:
            if ad_domain in domain:
                return "ad"

        # Check for tracking
        for tracking_domain in self.tracking_domains:
            if tracking_domain in domain:
                return "tracking"

        # Check by file extension
        path_parts = path.split("/")
        if path_parts:
            filename = path_parts[-1]
            if "." in filename:
                extension = "." + filename.split(".")[-1].lower()
                if extension in self.image_extensions:
                    return "image"
                elif extension in self.script_extensions:
                    return "script"
                elif extension in self.stylesheet_extensions:
                    return "stylesheet"
                elif extension in self.document_extensions:
                    return "document"
                elif extension in self.media_extensions:
                    return "media"

        # Non-web schemes get their own category rather than a misleading
        # internal/external label.
        scheme = (parsed_url.scheme or "").lower()
        if scheme in ("mailto", "tel", "sms"):
            return "email" if scheme == "mailto" else "tel"
        if scheme in ("javascript", "data", "file"):
            return "other"

        # internal vs external is same-site vs cross-site, by the host after the last @
        # without its port or www. (R628). Relative links (no netloc, e.g. an
        # unresolved anchor) are treated as internal.
        if parsed_url.netloc:
            site = _site(parsed_url.netloc)
            if base_domain and site and site == _site(base_domain):
                return "internal"
            return "external"
        return "internal"

    def filter_links(
        self,
        links: list[dict[str, Any]],
        link_types: list[str] | None = None,
        domains: list[str] | None = None,
        classifications: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Filter links based on various criteria.

        Args:
            links: List of link dictionaries
            link_types: List of link types to include
            domains: List of domains to include
            classifications: List of classifications to include

        Returns:
            Filtered list of links
        """
        filtered = links

        if link_types:
            filtered = [link for link in filtered if link.get("link_type") in link_types]

        if domains:
            domain_set = set(d.lower() for d in domains)
            filtered = [link for link in filtered if link.get("domain", "").lower() in domain_set]

        if classifications:
            filtered = [link for link in filtered if link.get("classification") in classifications]

        return filtered

    def get_link_statistics(self, links: list[dict[str, Any]]) -> dict[str, Any]:
        """
        Calculate statistics for a list of links.

        Args:
            links: List of link dictionaries

        Returns:
            Dictionary containing link statistics
        """
        if not links:
            return {
                "total_links": 0,
                "unique_domains": 0,
                "internal_links": 0,
                "external_links": 0,
                "link_types": {},
                "domains": {},
            }

        total_links = len(links)
        unique_domains = set(link.get("domain", "") for link in links if link.get("domain"))
        internal_links = sum(1 for link in links if link.get("link_type") == "internal")
        external_links = total_links - internal_links

        # Count link types
        link_types: dict[str, int] = {}
        for link in links:
            link_type = link.get("link_type", "unknown")
            link_types[link_type] = link_types.get(link_type, 0) + 1

        # Count domains
        domains: dict[str, int] = {}
        for link in links:
            domain = link.get("domain", "unknown")
            domains[domain] = domains.get(domain, 0) + 1

        return {
            "total_links": total_links,
            "unique_domains": len(unique_domains),
            "internal_links": internal_links,
            "external_links": external_links,
            "link_types": link_types,
            "domains": domains,
        }
