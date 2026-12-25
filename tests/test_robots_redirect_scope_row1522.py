"""Row 1522: where a robots.txt redirect may lead. Never from https down to http; off its caller's own site, for a caller that keeps
to one, only as a refusal that is not kept as the host's answer; anywhere else public, at most five times."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

import src.ingest as ingest
from src.ingest import EthicalFetcher, RobotsDisallowed, RobotsUnavailable
from src.ingest.crawl import _kept_on_site
from src.ingest.sitemap import declared_sitemap_urls
from src.safety import fetcher as safety_fetcher

_SITE = "https://paper.example"
_ELSEWHERE = "https://cdn.other.example/robots.txt"
_RULES = "User-agent: *\nDisallow: /private\nSitemap: https://paper.example/map.xml\n"


class _Web:
    """An injected session: ``{address: text}``, or ``{address: "-> address"}`` for a redirect. Anything else is a 404."""

    def __init__(self, pages: dict[str, str]):
        self.pages, self.asked = pages, []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}

    def get(self, url, **_kwargs):
        self.asked.append(url)
        page = self.pages.get(url)
        moved = page is not None and page.startswith("-> ")
        return SimpleNamespace(
            status_code=404 if page is None else 301 if moved else 200, url=url, text=page or "", content=(page or "").encode(),
            encoding="utf-8", headers={"Location": page[3:]} if moved else {"Content-Type": "text/html"}, close=lambda: None,
        )


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_ROBOTS_CACHE_PERSIST", "1")

    def make(pages):
        session = _Web({_SITE + "/page": "hello", **pages})
        return session, EthicalFetcher(session=session, min_interval_s=0.0, max_retries=0, robots_cache_path=tmp_path / "robots.json")

    return make


def _off_site_pages() -> dict[str, str]:
    return {_SITE + "/robots.txt": f"-> {_ELSEWHERE}", _ELSEWHERE: _RULES}


_KEPT = _kept_on_site("paper.example")


def test_an_ordinary_fetch_follows_it_to_another_host_and_obeys_what_it_says(web):
    session, fetcher = web(_off_site_pages())
    assert fetcher.fetch(_SITE + "/page").content == "hello"
    assert session.asked == [_SITE + "/robots.txt", _ELSEWHERE, _SITE + "/page"]
    with pytest.raises(RobotsDisallowed):
        fetcher.fetch(_SITE + "/private/x")


def test_a_fetch_kept_to_a_site_asks_nothing_of_the_other_host_and_fetches_nothing(web):
    session, fetcher = web(_off_site_pages())
    for _ in range(2):
        with pytest.raises(RobotsUnavailable) as caught:
            fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT)
        assert caught.value.cause == "off_site"
    assert session.asked == [_SITE + "/robots.txt"], "the other host is not asked, and the site only once"


def test_that_refusal_is_not_kept_as_the_host_s_answer(web, tmp_path):
    session, fetcher = web(_off_site_pages())
    with pytest.raises(RobotsUnavailable):
        fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT)
    assert not (tmp_path / "robots.json").exists()
    assert fetcher.fetch(_SITE + "/page").content == "hello", "a caller without that limit reads the file for itself"


@pytest.mark.parametrize("restarted", [False, True])
def test_an_answer_kept_from_another_host_does_not_pass_for_the_site_s_own(web, restarted):
    session, fetcher = web(_off_site_pages())
    fetcher.fetch(_SITE + "/page")
    if restarted:
        session, fetcher = web(_off_site_pages())
        assert fetcher.fetch(_SITE + "/page").content == "hello"
        assert session.asked == [_SITE + "/page"], "the kept answer was loaded"
    session.asked.clear()
    with pytest.raises(RobotsUnavailable) as caught:
        fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT)
    assert caught.value.cause == "off_site" and session.asked == []


def test_an_answer_an_older_build_kept_is_asked_for_again_where_the_fetch_is_kept_to_the_site(web, tmp_path):
    session, fetcher = web(_off_site_pages())
    fetcher.fetch(_SITE + "/page")
    path = tmp_path / "robots.json"
    kept = json.loads(path.read_text(encoding="utf-8"))
    for entry in kept.values():
        del entry["led"]
    path.write_text(json.dumps(kept), encoding="utf-8")
    session, fetcher = web(_off_site_pages())
    with pytest.raises(RobotsUnavailable) as caught:
        fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT)
    assert caught.value.cause == "off_site" and session.asked == [_SITE + "/robots.txt"]
    assert fetcher.fetch(_SITE + "/page").content == "hello" and session.asked == [_SITE + "/robots.txt", _SITE + "/page"]


def test_a_refusal_an_older_build_kept_still_has_its_waiting_time(web, tmp_path):
    entry = {"kind": "disallow_all", "body": None, "fetched_at": time.time(), "cause": "refused", "fails": 3, "ttl": 7200.0}
    (tmp_path / "robots.json").write_text(json.dumps({_SITE: entry}), encoding="utf-8")
    session, fetcher = web(_off_site_pages())
    with pytest.raises(RobotsUnavailable) as caught:
        fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT)
    assert caught.value.cause == "refused" and session.asked == []


def test_what_is_kept_on_disk_names_the_site_and_not_the_address(web, tmp_path):
    away = "https://cdn.other.example/a/secret?token=1"
    _session, fetcher = web({_SITE + "/robots.txt": f"-> {away}", away: _RULES})
    fetcher.fetch(_SITE + "/page")
    (entry,) = json.loads((tmp_path / "robots.json").read_text(encoding="utf-8")).values()
    assert entry["led"] == ["https://cdn.other.example/"]


def test_a_redirect_within_the_site_is_followed_for_every_caller(web):
    www = "https://www.paper.example/robots.txt"
    session, fetcher = web({_SITE + "/robots.txt": f"-> {www}", www: _RULES})
    assert fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT).content == "hello"
    assert session.asked == [_SITE + "/robots.txt", www, _SITE + "/page"]


def test_a_site_scope_that_cannot_answer_refuses(web):
    def broken(url):
        raise ValueError(url)

    session, fetcher = web(_off_site_pages())
    with pytest.raises(RobotsUnavailable):
        fetcher.fetch(_SITE + "/page", redirect_scope=broken)
    assert session.asked == [_SITE + "/robots.txt"]


@pytest.mark.parametrize("scope", [None, _KEPT])
@pytest.mark.parametrize("chain", [
    ["http://paper.example/robots.txt"],
    ["https://www.paper.example/robots.txt", "http://www.paper.example/robots.txt"],
])
def test_https_never_leads_down_to_http(web, chain, scope):
    pages, at = {}, _SITE + "/robots.txt"
    for nxt in chain:
        pages[at], at = f"-> {nxt}", nxt
    session, fetcher = web({**pages, at: _RULES})
    with pytest.raises(RobotsUnavailable) as caught:
        fetcher.fetch(_SITE + "/page", redirect_scope=scope)
    assert caught.value.cause == "unreachable"
    assert not [url for url in session.asked if url.startswith("http:") or url.endswith("/page")]


def test_http_may_lead_up_to_https(web):
    plain = "http://paper.example"
    _session, fetcher = web({plain + "/robots.txt": f"-> {_SITE}/robots.txt", _SITE + "/robots.txt": _RULES, plain + "/page": "hello"})
    assert fetcher.fetch(plain + "/page", redirect_scope=_KEPT).content == "hello"


@pytest.mark.parametrize("hops", [5, 6])
def test_five_redirects_and_no_more(web, hops):
    at = [_SITE + "/robots.txt", *(f"https://h{n}.example/robots.txt" for n in range(hops))]
    session, fetcher = web({**{a: f"-> {b}" for a, b in zip(at, at[1:], strict=False)}, at[-1]: _RULES})
    if hops == 5:
        assert fetcher.fetch(_SITE + "/page").content == "hello"
    else:
        with pytest.raises(RobotsUnavailable):
            fetcher.fetch(_SITE + "/page")
        assert len(session.asked) == 6


@pytest.mark.parametrize("target", ["https://127.0.0.1/robots.txt", "https://192.168.1.1/robots.txt", "https://169.254.169.254/robots.txt"])
def test_a_private_address_is_never_asked(web, monkeypatch, target):
    session, fetcher = web({_SITE + "/robots.txt": f"-> {target}", target: _RULES})
    real = EthicalFetcher._guard_target

    def guard(self, hostname):
        if hostname != "paper.example":
            real(fetcher_real, hostname)

    fetcher_real = EthicalFetcher(min_interval_s=0.0, robots_cache_path=fetcher._robots_cache_path.with_name("other.json"))
    monkeypatch.setattr(EthicalFetcher, "_guard_target", guard)
    with pytest.raises(RobotsUnavailable):
        fetcher.fetch(_SITE + "/page")
    assert session.asked == [_SITE + "/robots.txt"]


def test_a_page_hop_within_the_site_keeps_the_robots_read_to_the_site(web):
    www = "https://www.paper.example"
    session, fetcher = web({
        _SITE + "/robots.txt": _RULES, _SITE + "/page": f"-> {www}/page", www + "/robots.txt": f"-> {_ELSEWHERE}",
        _ELSEWHERE: _RULES, www + "/page": "hello",
    })
    with pytest.raises(RobotsUnavailable) as caught:
        fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT)
    assert caught.value.cause == "off_site"
    assert session.asked == [_SITE + "/robots.txt", _SITE + "/page", www + "/robots.txt"]


def test_a_sitemap_search_takes_no_list_from_another_host(web):
    session, fetcher = web(_off_site_pages())
    assert declared_sitemap_urls(fetcher, "paper.example") == []
    assert _ELSEWHERE not in session.asked
    assert fetcher.declared_sitemaps(_SITE) == ["https://paper.example/map.xml"], "a caller that keeps to no site has it"


def test_a_check_held_to_its_hosts_leaves_no_answer_for_the_others(web, monkeypatch, tmp_path):
    session, fetcher = web(_off_site_pages())
    monkeypatch.setattr(safety_fetcher, "make_fetcher", lambda: fetcher)
    with pytest.raises(RobotsUnavailable) as caught:
        safety_fetcher.require_robots_allow(_SITE + "/page", ("paper.example",))
    assert caught.value.cause == "off_site"
    assert session.asked == [_SITE + "/robots.txt"] and not (tmp_path / "robots.json").exists()


def test_a_check_held_to_its_hosts_takes_no_other_port_and_leaves_no_answer(web, monkeypatch, tmp_path):
    away = "https://paper.example:8443/robots.txt"
    session, fetcher = web({_SITE + "/robots.txt": f"-> {away}", away: _RULES})
    monkeypatch.setattr(safety_fetcher, "make_fetcher", lambda: fetcher)
    with pytest.raises(RobotsUnavailable):
        safety_fetcher.require_robots_allow(_SITE + "/page", ("paper.example",))
    assert session.asked == [_SITE + "/robots.txt"] and not (tmp_path / "robots.json").exists()


def test_a_page_hop_up_to_https_keeps_the_robots_read_to_the_site(web):
    plain = "http://paper.example"
    session, fetcher = web({plain + "/robots.txt": _RULES, plain + "/page": f"-> {_SITE}/page", **_off_site_pages()})
    with pytest.raises(RobotsUnavailable) as caught:
        fetcher.fetch(plain + "/page", redirect_scope=_KEPT)
    assert caught.value.cause == "off_site" and _ELSEWHERE not in session.asked


@pytest.mark.parametrize("how", ["read again", "forgotten", "an hour later"])
def test_a_file_moved_back_to_the_site_is_read_there(web, how):
    session, fetcher = web(_off_site_pages())
    with pytest.raises(RobotsUnavailable):
        fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT)
    session.pages[_SITE + "/robots.txt"] = _RULES
    if how == "read again":
        fetcher.fetch(_SITE + "/page")
    elif how == "forgotten":
        fetcher.forget_robots("paper.example")
    else:
        now = fetcher._now
        fetcher._now = lambda: now() + ingest._ROBOTS_TTL + 1
    assert fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT).content == "hello"


def test_what_is_remembered_of_refused_sites_is_bounded(web, monkeypatch):
    monkeypatch.setattr(ingest, "_ROBOTS_CACHE_MAX", 5)
    pages = {f"https://s{n}.example/robots.txt": f"-> {_ELSEWHERE}" for n in range(12)}
    _session, fetcher = web(pages)
    for n in range(12):
        with pytest.raises(RobotsUnavailable):
            fetcher.fetch(f"https://s{n}.example/page", redirect_scope=_kept_on_site(f"s{n}.example"))
    fetcher._bound_host_caches()
    assert sorted(fetcher._robots_led) == sorted(f"https://s{n}.example" for n in range(7, 12))


def test_where_a_kept_answer_was_read_is_remembered_as_long_as_the_answer(web, monkeypatch):
    monkeypatch.setattr(ingest, "_ROBOTS_CACHE_MAX", 3)
    session, fetcher = web(_off_site_pages())
    fetcher.fetch(_SITE + "/page")
    for n in range(6):
        fetcher._robots_led[f"https://s{n}.example"] = ((_ELSEWHERE,), fetcher._now() + 1e6)
    fetcher._bound_host_caches()
    session.asked.clear()
    with pytest.raises(RobotsUnavailable):
        fetcher.fetch(_SITE + "/page", redirect_scope=_KEPT)
    assert session.asked == []


def test_a_host_name_no_host_can_have_is_not_followed(web, tmp_path):
    away = f"https://{'a.' * 3000}example/robots.txt"
    session, fetcher = web({_SITE + "/robots.txt": f"-> {away}"})
    with pytest.raises(RobotsUnavailable):
        fetcher.fetch(_SITE + "/page")
    assert session.asked == [_SITE + "/robots.txt"] and "a.a.a" not in (tmp_path / "robots.json").read_text(encoding="utf-8")


def test_a_stop_pressed_and_cleared_during_a_redirect_ends_the_read(web, tmp_path):
    session, fetcher = web(_off_site_pages())
    answer = session.get

    def get(url, **kwargs):
        ingest.activate_kill_switch()
        ingest.clear_kill_switch()
        return answer(url, **kwargs)

    session.get = get
    with pytest.raises(ingest.FetchFailed) as caught:
        fetcher.fetch(_SITE + "/page")
    assert str(caught.value) == ingest.KILL_SWITCH_REFUSAL
    assert session.asked == [_SITE + "/robots.txt"] and not (tmp_path / "robots.json").exists()
