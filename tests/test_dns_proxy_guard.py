"""
No local name lookup through a configured proxy, whatever its spelling (C8, 2026-07-24
throughput brief; row 1327), plus a short-TTL DNS cache for the path that
resolves locally.

The SSRF guard (and therefore this whole feature) only runs on a REAL
requests.Session (an injected fake/stub is defined to skip it entirely -- see
_guard_target's own "not self._real_session" early return) -- so, exactly like
tests/test_fetcher_limits.py's own TEST-03, every test here constructs a real
EthicalFetcher (no session= override) with socket.getaddrinfo monkeypatched,
and monkeypatches f.session.get directly for any HTTP response needed. No real
DNS/HTTP ever happens.
"""

from __future__ import annotations

import socket

import pytest

import src.ingest as ingest_mod
from src.ingest import BlockedTarget, EthicalFetcher, FetchFailed
from src.ingest.ssrf_guard import names_at_proxy


@pytest.fixture(autouse=True)
def _connect_guard_installed_before_any_patch():
    """Install the connect guard BEFORE a test's ``monkeypatch`` records ``socket.getaddrinfo``. The first fetch of a process installs it, and
    when that happens after the record the undo writes the REAL call back over the guard: ``airplane._installed`` stays True with DNS unguarded
    for every later test of the worker (``tests/test_egress_window.py`` reached the real resolver after this file). A production fetch has
    installed it long before any resolver is swapped, which is the order this reproduces."""
    from src.ingest import airplane

    airplane.ensure_connect_guard_installed()


class _Resp:
    def __init__(self, status_code=200, text="", content_type="text/html", location=None, url=None):
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")
        self.headers = {"Content-Type": content_type}
        if location is not None:
            self.headers["Location"] = location
        self.url = url


def _fake_get(routes):
    def get(url, timeout=None, allow_redirects=True, **kwargs):
        if url in routes:
            return routes[url]
        return _Resp(status_code=404, text="not found", url=url)

    return get


# --------------------------------------------------------------------------- #
# Pure scheme check.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("typed, used", [
    ("socks5://127.0.0.1:9050", "socks5h://127.0.0.1:9050"),
    ("SOCKS5://u:p@127.0.0.1:9050", "socks5h://u:p@127.0.0.1:9050"),
    ("socks4://127.0.0.1:9050", "socks4a://127.0.0.1:9050"),
    ("socks5h://127.0.0.1:9050", "socks5h://127.0.0.1:9050"),
    ("socks4a://127.0.0.1:9050", "socks4a://127.0.0.1:9050"),
    ("http://127.0.0.1:8118", "http://127.0.0.1:8118"),
    ("https://127.0.0.1:8118", "https://127.0.0.1:8118"),
    ("127.0.0.1:8118", "127.0.0.1:8118"),
    ("", ""),
])
def test_a_proxy_address_is_spelled_so_the_proxy_looks_names_up(typed, used):
    assert names_at_proxy(typed) == used


# --------------------------------------------------------------------------- #
# NEGATIVE-SPACE (mandatory): the non-proxied path keeps the FULL SSRF guard,
# byte-identical -- a hostname resolving to a private/loopback address is
# STILL refused, exactly as before C8.
# --------------------------------------------------------------------------- #


def test_no_proxy_still_blocks_a_hostname_resolving_to_an_internal_ip(monkeypatch):
    def fake_getaddrinfo(host, *a, **k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0)  # real session, no proxy => full guard
    with pytest.raises(BlockedTarget, match="non-public"):
        f.fetch("https://totally-public.example/")


# --------------------------------------------------------------------------- #
# The proxied-skip: a configured proxy, however its address is spelled, skips
# local resolution ENTIRELY -- proven by asserting getaddrinfo is never even
# called, not merely that its result is ignored.
# --------------------------------------------------------------------------- #

_SPELLINGS = ["socks5h", "socks4a", "socks5", "socks4", "SOCKS5", "http", "https"]


@pytest.mark.parametrize("scheme", _SPELLINGS)
def test_a_configured_proxy_skips_local_dns_resolution_entirely(monkeypatch, scheme):
    calls = {"n": 0}

    def fake_getaddrinfo(host, *a, **k):
        calls["n"] += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0, proxy=f"{scheme}://127.0.0.1:9050")
    routes = {
        "https://public.example/robots.txt": _Resp(status_code=404, text=""),
        "https://public.example/x": _Resp(text="<html><body>hi</body></html>"),
    }
    monkeypatch.setattr(f.session, "get", _fake_get(routes))

    f.fetch("https://public.example/x")
    assert calls["n"] == 0, "a configured proxy must never trigger a local resolve"


@pytest.mark.parametrize("where", ["http_proxy", "http_proxies"])
@pytest.mark.parametrize("scheme", _SPELLINGS)
def test_both_factories_and_the_settings_page_use_the_address_the_proxy_resolves_under(monkeypatch, tmp_path, scheme, where):
    """The stored address stays as typed; what is sent through, and what the page shows as in use, is ``names_at_proxy`` of it.
    Two spellings of one proxy are one transport, so saving the page again holds no download."""
    if where == "http_proxies" and scheme.startswith("http"):
        pytest.skip("a pool holds SOCKS proxies only")
    from src.safety import fetcher as sf
    from src.safety import settings as sset
    from src.safety.transport_watch import transport_id

    monkeypatch.setattr(sset, "_path", lambda: tmp_path / "safety_settings.json")
    for var in ("OO_FETCH_MODE", "OO_HTTP_PROXY", "OO_HTTP_PROXIES"):
        monkeypatch.delenv(var, raising=False)
    typed = f"{scheme}://u:p@127.0.0.1:9050"
    used = names_at_proxy(typed)
    value = [typed] if where == "http_proxies" else typed
    stored = sset.save_settings({"fetch_mode": "protected", where: value})
    assert getattr(stored, where) == getattr(sset.load_settings(), where) == value
    assert sf.proxies_in_use(stored) == [used.replace("u:p@", "")]
    f, s = sf.make_fetcher(), sf.guarded_session()
    assert (f.proxy, f._proxy_pool) == ((used, None) if where == "http_proxy" else (None, [used]))
    assert (s.transport_proxy, s.proxy_pool) == ((used, ()) if where == "http_proxy" else (None, (used,)))
    again = sset.save_settings({"fetch_mode": "protected", where: [used] if where == "http_proxies" else used})
    assert transport_id(stored) == transport_id(again)
    off = sset.save_settings({"fetch_mode": "transparent"})
    assert sf.proxies_in_use(off) == [] and sf.guarded_session().transport_proxy is None


def test_a_proxied_session_judges_the_host_before_it_sends(monkeypatch, tmp_path):
    """The same text check ``_guard_target`` makes, on every request and redirect hop of a guarded session."""
    from src.ingest.ssrf_guard import BlockedConnectTarget
    from src.safety import fetcher as sf

    judged = []

    def refuse(host):
        judged.append(host)
        raise BlockedConnectTarget("refused by the test")

    monkeypatch.setenv("OO_FETCH_MODE", "protected")
    monkeypatch.setenv("OO_HTTP_PROXY", "socks5://127.0.0.1:9")
    monkeypatch.setattr(sf, "refuse_local_through_proxy", refuse)
    with pytest.raises(sf.ConnectTargetRefused):
        sf.guarded_session().get("https://public.example/x", timeout=5)
    assert judged == ["public.example"]


def test_a_proxied_fetcher_judges_the_host_before_it_sends(monkeypatch):
    """``_guard_target``'s half of the same check, for the host asked for and for every redirect hop."""
    judged = []
    monkeypatch.setattr(ingest_mod, "refuse_local_through_proxy", judged.append)
    f = EthicalFetcher(min_interval_s=0.0, proxy="socks5://127.0.0.1:9050")
    assert f.proxy == "socks5h://127.0.0.1:9050"
    monkeypatch.setattr(f.session, "get", _fake_get({
        "https://public.example/robots.txt": _Resp(status_code=404),
        "https://public.example/x": _Resp(status_code=301, location="https://hop.example/y"),
        "https://hop.example/y": _Resp(text="<html><body>hi</body></html>"),
    }))
    f.fetch("https://public.example/x")
    assert judged[0] == "public.example" and "hop.example" in judged


def test_a_remote_resolving_proxy_never_blocks_even_a_would_be_internal_target(monkeypatch):
    """A hostname that WOULD resolve to an internal IP is never even checked --
    we genuinely cannot check it (there is no IP to look at), and that is the
    point: the exit resolves it, not us."""

    def fake_getaddrinfo(host, *a, **k):
        raise AssertionError("must never be called under a remote-resolving proxy")

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0, proxy="socks4a://127.0.0.1:9050")
    routes = {
        "https://would-be-internal.example/robots.txt": _Resp(status_code=404, text=""),
        "https://would-be-internal.example/x": _Resp(text="<html><body>hi</body></html>"),
    }
    monkeypatch.setattr(f.session, "get", _fake_get(routes))

    f.fetch("https://would-be-internal.example/x")  # must not raise, must not resolve


# --------------------------------------------------------------------------- #
# NEGATIVE-SPACE (mandatory): a redirect hop obeys the SAME rule as the
# initial fetch, in both directions (looked up and checked with no proxy,
# never looked up through one).
# --------------------------------------------------------------------------- #


def test_a_redirect_hop_is_guarded_exactly_like_the_initial_fetch_when_not_proxied(
    monkeypatch,
):
    def fake_getaddrinfo(host, *a, **k):
        if host == "evil-internal.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0)

    def fake_get(url, timeout=None, allow_redirects=True, **kwargs):
        if url == "https://news.example/robots.txt":
            return _Resp(status_code=404, text="")
        if url == "https://news.example/x":
            return _Resp(status_code=301, text="", location="https://evil-internal.example/x")
        return _Resp(text="<html><body>hi</body></html>")

    monkeypatch.setattr(f.session, "get", fake_get)
    with pytest.raises(BlockedTarget):
        f.fetch("https://news.example/x")


def test_a_redirect_hop_also_skips_local_resolution_under_a_remote_resolving_proxy(
    monkeypatch,
):
    def fake_getaddrinfo(host, *a, **k):
        raise AssertionError("must never be called for a redirect hop either")

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0, proxy="socks5h://127.0.0.1:9050")

    def fake_get(url, timeout=None, allow_redirects=True, **kwargs):
        if url == "https://news.example/robots.txt":
            return _Resp(status_code=404, text="")
        if url == "https://news.example/x":
            return _Resp(
                status_code=301, text="", location="https://would-be-internal.example/x"
            )
        return _Resp(text="<html><body>hi</body></html>")

    monkeypatch.setattr(f.session, "get", fake_get)
    f.fetch("https://news.example/x")  # must not raise, must not resolve either hop


# --------------------------------------------------------------------------- #
# A6: the short-TTL cache for the still-locally-resolving path.
# --------------------------------------------------------------------------- #


def test_repeat_fetches_to_the_same_host_reuse_the_cached_resolution(monkeypatch):
    calls = {"n": 0}

    def fake_getaddrinfo(host, *a, **k):
        calls["n"] += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0)
    routes = {
        "https://repeat.example/robots.txt": _Resp(status_code=404, text=""),
        "https://repeat.example/a": _Resp(text="<html><body>hi</body></html>"),
        "https://repeat.example/b": _Resp(text="<html><body>hi again</body></html>"),
    }
    monkeypatch.setattr(f.session, "get", _fake_get(routes))

    f.fetch("https://repeat.example/a")
    f.fetch("https://repeat.example/b")
    assert calls["n"] == 1, "the second fetch to the same host must reuse the cached resolution"


def test_an_expired_cache_entry_is_re_resolved_not_trusted_stale(monkeypatch):
    calls = {"n": 0}

    def fake_getaddrinfo(host, *a, **k):
        calls["n"] += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0)
    routes = {
        "https://ttl.example/robots.txt": _Resp(status_code=404, text=""),
        "https://ttl.example/a": _Resp(text="<html><body>hi</body></html>"),
    }
    monkeypatch.setattr(f.session, "get", _fake_get(routes))

    fake_time = [1000.0]
    monkeypatch.setattr(f, "_now", lambda: fake_time[0])
    f.fetch("https://ttl.example/a")
    assert calls["n"] == 1
    fake_time[0] += 3600.0  # far past the (default 60s) TTL
    f.fetch("https://ttl.example/a")
    assert calls["n"] == 2, "an expired entry must be re-resolved, never trusted stale"


def test_dns_cache_is_reported_in_cache_stats(monkeypatch):
    def fake_getaddrinfo(host, *a, **k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0)
    routes = {
        "https://stats2.example/robots.txt": _Resp(status_code=404, text=""),
        "https://stats2.example/a": _Resp(text="<html><body>hi</body></html>"),
    }
    monkeypatch.setattr(f.session, "get", _fake_get(routes))

    f.fetch("https://stats2.example/a")
    assert f.cache_stats()["dns"] == 1


def test_a_getaddrinfo_failure_is_still_a_clean_fetchfailed_not_a_crash(monkeypatch):
    def fake_getaddrinfo(host, *a, **k):
        raise OSError("simulated DNS failure")

    monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fake_getaddrinfo)
    f = EthicalFetcher(min_interval_s=0.0)
    with pytest.raises(FetchFailed, match="cannot resolve"):
        f.fetch("https://unresolvable.example/")
