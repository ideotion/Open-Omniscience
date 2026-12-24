"""Row 1407: one robots.txt is read within a size and a time, and only when it is a 200; past either the host is not fetched."""

from __future__ import annotations

import ast
import gzip
import hashlib
import json
import socket
import threading
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

import src.ingest as ingest
from src.ingest import EthicalFetcher, RobotsUnavailable, activate_kill_switch

_ROOT = Path(__file__).resolve().parents[1]
_RULES = b"User-agent: *\nDisallow: /private\nCrawl-delay: 1\n"


class _Site:
    """A loopback server: ``answer(path)`` gives the raw bytes to send, or an iterator of pieces."""

    def __init__(self, answer):
        self.answer, self.asked, self.sent = answer, [], 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.base = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.closing = False
        threading.Thread(target=self._serve, name="oo-test-site", daemon=True).start()

    def _serve(self):
        while not self.closing:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), name="oo-test-site-one", daemon=True).start()

    def _one(self, conn):
        with conn:
            try:
                path = conn.recv(65536).split(b" ")[1].decode()
                self.asked.append(path)
                out = self.answer(path)
                for piece in [out] if isinstance(out, bytes) else out:
                    conn.sendall(piece)
                    self.sent += len(piece)
            except (OSError, IndexError):
                pass

    def close(self):
        self.closing = True
        self.sock.close()


def _http(body: bytes = b"", status: str = "200 OK", **headers) -> bytes:
    lines = {"Content-Length": str(len(body)), "Connection": "close", "Content-Type": "text/plain", **{k.replace("_", "-"): v for k, v in headers.items()}}
    return f"HTTP/1.1 {status}\r\n".encode() + "".join(f"{k}: {v}\r\n" for k, v in lines.items() if v is not None).encode() + b"\r\n" + body


@pytest.fixture
def site(monkeypatch, tmp_path):
    made = []
    # The stand-in host is on this machine, which the fetcher refuses by design; only that refusal is lifted.
    monkeypatch.setattr(EthicalFetcher, "_guard_target", lambda self, hostname: None)
    monkeypatch.setenv("OO_SSRF_CONNECT_GUARD", "0")
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)

    def _make(answer):
        served = _Site(answer)
        made.append(served)
        fetcher = EthicalFetcher(min_interval_s=0.0, max_retries=0, timeout=5, robots_cache_path=tmp_path / "robots_cache.json")
        return served, fetcher

    yield _make
    for served in made:
        served.close()


def _refused(fetcher, served) -> RobotsUnavailable:
    with pytest.raises(RobotsUnavailable) as caught:
        fetcher.fetch(served.base + "/page", require_html=False)
    assert "/page" not in served.asked, "nothing is fetched from a host whose rules are not known"
    return caught.value


@pytest.mark.parametrize("encoding", [None, "gzip"])
def test_ordinary_rules_are_read_as_before(site, encoding):
    body = gzip.compress(_RULES) if encoding else _RULES
    served, fetcher = site(lambda path: _http(body, Content_Encoding=encoding) if path == "/robots.txt" else _http(b"hello"))
    assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"
    with pytest.raises(ingest.RobotsDisallowed):
        fetcher.fetch(served.base + "/private/x", require_html=False)


@pytest.mark.parametrize("sent", [
    ("deflate", zlib.compress(_RULES)),
    ("deflate", zlib.compress(_RULES, wbits=-15)),
    ("x-gzip", gzip.compress(_RULES)),
    ("gzip", gzip.compress(_RULES[:20]) + gzip.compress(_RULES[20:])),
    ("gzip", gzip.compress(_RULES) + b"trailing"),
    ("identity", _RULES),
    (None, b"\xef\xbb\xbf" + _RULES),
    (None, _RULES.replace(b"\n", b"\r\n") + b"# " + b"x" * 10_000),
    ("UTF-8", _RULES),
    ("none", _RULES),
    ("aws-chunked", _RULES),
    (None, _RULES + b"\x1a"),
    (None, _RULES + b"Sitemap: https://example.org/" + b"x" * 10_000 + b"\n"),
    (None, _RULES + b"\0"),
    (None, _RULES + b"".join(b"User-agent: a%d\n" % i + b"Disallow: /a\n" * 60 for i in range(500))),
])
def test_the_forms_ordinary_rules_come_in(site, sent):
    encoding, body = sent
    served, fetcher = site(lambda path: _http(body, Content_Encoding=encoding) if path == "/robots.txt" else _http(b"hello"))
    assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"
    with pytest.raises(ingest.RobotsDisallowed):
        fetcher.fetch(served.base + "/private/x", require_html=False)


@pytest.mark.parametrize("sent", [
    ("gzip", gzip.compress(_RULES * 50)[:-20]),
    ("gzip", _RULES),
    ("br", _RULES),
    ("gzip, gzip", gzip.compress(gzip.compress(_RULES))),
    (None, gzip.compress(_RULES)),
    (None, bytes(b % 255 + 1 for b in hashlib.sha512(b"compressed, and not said to be").digest() * 4)),
    (None, b"".join(b"User-agent: a%d\n" % i for i in range(1001)) + b"Disallow:\n"),
    (None, _RULES + b"Allow: /" + b"a" * 5000 + b"\n"),
    (None, _RULES + b"Allow: /a\n" * 50_001),
    (None, _RULES + b"Allow: /*a*\n" * 25_001),
    (None, b"".join(b"User-agent: a%d\n" % i for i in range(900)) + b"Allow: /a\n" * 3000),
    (None, b"".join(b"User-agent: %03d" % i + b"a" * 700 + b"\n" for i in range(100)) + b"Allow: /\n"),
    (None, _RULES + ("Allow: /" + "é" * 1900 + "\n").encode() * 200),
    (None, _RULES + b" " * 5000 + b"Allow: /a\n"),
])
def test_what_cannot_be_read_whole_as_rules_is_never_taken_as_permission(site, sent):
    encoding, body = sent
    served, fetcher = site(lambda path: _http(body, Content_Encoding=encoding))
    assert _refused(fetcher, served).cause == "unreadable"


def test_a_page_of_html_in_place_of_the_rules_is_no_rules_whatever_its_line_length(site):
    """Many sites answer an address they do not have with a page and a 200, minified or not."""
    page = b"<!doctype html><html><script>" + b"a:b;" * 5000 + b"</script></html>"
    served, fetcher = site(lambda path: _http(page, Content_Type="text/html") if path == "/robots.txt" else _http(b"hello"))
    assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"


@pytest.mark.parametrize("between", ["", "Disallow\n", "\n", "Sitemap: /s\n"])
def test_a_name_said_many_times_of_one_group_counts_once(between):
    """Python's parser may join a group to itself for each repeat, which made one check of one address take a minute."""
    rules = ingest.robots_rules(f"User-agent: *\n{between}USER-AGENT: *  # again\n{between}" * 400 + "Disallow: /a\n" * 900 + "\nUser-agent: *\nDisallow: /b\n")
    held = [*getattr(rules, "groups", {}).values(), *rules.entries]
    assert held and max(len(entry.rulelines) for entry in held) <= 901
    assert [rules.can_fetch("x", p) for p in ("/a", "/b", "/c")] == [False, False, True]


@pytest.mark.parametrize("sent", [
    "User-agent: OpenOmniscience\nAllow: /b\nDisallow: /a\nUser-agent: openomniscience\nUser-agent: OpenOmniscience\n",
    "User-agent: *\n\nUser-agent: *\n\n# a comment\nDisallow: /a\n",
])
def test_repeats_and_blank_lines_lose_no_rule(sent, monkeypatch):
    """An older parser ends a group at a blank line, so none reaches it."""
    given: list[str] = []
    real = ingest.RobotFileParser.parse
    monkeypatch.setattr(ingest.RobotFileParser, "parse", lambda self, lines: (given.extend(lines), real(self, lines))[1])
    assert not ingest.robots_rules(sent).can_fetch("OpenOmniscience/1.0", "https://example.org/a")
    assert given and all(line.partition("#")[0].strip() for line in given)


def test_long_rules_with_awildcard_and_long_addresses_are_both_held(site):
    """One check costs up to the one length times the other, and nothing can interrupt it."""
    rule = b"Disallow: *" + b"a" * 3900 + b"b\n"
    served, fetcher = site(lambda path: _http(b"User-agent: *\n" + rule * 32) if path == "/robots.txt" else _http(b"hello"))
    began = time.monotonic()
    assert fetcher.fetch(served.base + "/" + "a" * 8000, require_html=False).content == "hello"
    assert time.monotonic() - began < 20
    with pytest.raises(ingest.FetchFailed, match="longer than the app checks"):
        fetcher.fetch(served.base + "/" + "a" * 8200, require_html=False)
    for letter in "é:?":  # what the parser writes out as six and as three characters
        with pytest.raises(ingest.FetchFailed, match="longer than the app checks"):
            fetcher.fetch(served.base + "/" + letter * 2800, require_html=False)
    assert len(served.asked) == 2
    held = ingest.robots_rules("User-agent: *\nDisallow: /*a")
    wild = getattr(held, "default_entry", None) or held.entries[-1]
    if any(getattr(r, "matcher", None) for r in wild.rulelines):
        with pytest.raises(ingest.RobotsUnreadable):
            ingest.robots_rules("User-agent: *\n" + rule.decode() * 40)
        with pytest.raises(ingest.RobotsUnreadable):  # short ones cost more for their length
            ingest.robots_rules("User-agent: *\n" + "Disallow: *b*\n" * 10_000)


def test_rules_in_another_byte_order_than_declared_are_not_no_rules(site):
    served, fetcher = site(lambda path: _http(_RULES.decode().encode("utf-16-le"), Content_Type="text/plain; charset=utf-16be"))
    assert _refused(fetcher, served).cause == "unreadable"
    blank, fetcher = site(lambda path: _http("\n\n".encode("utf-16-le"), Content_Type="text/plain; charset=utf-16le") if path == "/robots.txt" else _http(b"hello"))
    assert fetcher.fetch(blank.base + "/page", require_html=False).content == "hello", "blank lines only: no rules"


@pytest.mark.parametrize("charset", ["punycode", "idna", "undefined", "no-such-thing", "utf-16", "utf-32-le"])
def test_a_character_set_that_is_not_one_of_text_is_not_used(site, charset):
    """Taken as declared, the first is slow without end and the next two raise what no caller expects."""
    served, fetcher = site(lambda path: _http(_RULES, Content_Type=f"text/plain; charset={charset}") if path == "/robots.txt" else _http(b"hello"))
    assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"
    with pytest.raises(ingest.RobotsDisallowed):
        fetcher.fetch(served.base + "/private/x", require_html=False)


def test_a_transfer_that_breaks_off_is_not_an_answer(site):
    served, fetcher = site(lambda path: _http(_RULES, Content_Length="500"))
    assert _refused(fetcher, served).cause == "unreachable"


@pytest.mark.parametrize("path", ["/robots.txt", "/page"])
def test_a_length_of_thousands_of_digits_is_a_refusal_like_any_other(site, path):
    served, fetcher = site(lambda asked: _http(b"x", Content_Length="9" * 5000) if asked == path else _http(_RULES))
    with pytest.raises(ingest.FetchError):
        fetcher.fetch(served.base + "/page", require_html=False)


def test_a_delay_no_clock_holds_is_still_a_number(site):
    rules = ingest.robots_rules("User-agent: *\nCrawl-delay: " + "9" * 4000)
    assert float(rules.crawl_delay("x")) == ingest._ROBOTS_MAX_DELAY_S


def test_a_small_unwanted_body_keeps_the_connection(site):
    """A 404 for robots.txt is common: the page after it goes over the same connection."""
    served, fetcher = site(lambda path: b"")
    conns = []

    def _one(conn):
        conns.append(conn)
        with conn:
            while asked := conn.recv(65536):
                robots = b"/robots.txt" in asked
                conn.sendall(_http(b"no such file" if robots else b"hello", status="404 Not Found" if robots else "200 OK", Connection="keep-alive"))

    served._one = _one
    assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"
    assert len(conns) == 1


def test_the_largest_accepted_size_is_accepted(site):
    body = _RULES + b"#" * (ingest._ROBOTS_MAX_BYTES - len(_RULES))
    served, fetcher = site(lambda path: _http(body) if path == "/robots.txt" else _http(b"hello"))
    assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"


@pytest.mark.parametrize("shape", ["declared", "undeclared", "inflated"])
def test_one_past_the_size_is_not_read_and_nothing_is_fetched(site, tmp_path, shape):
    big = _RULES + b"#" * ingest._ROBOTS_MAX_BYTES

    def _pieces():
        yield _http(Content_Length=None)
        for _ in range(400):
            yield b"#" * 65536

    answers = {
        "declared": lambda: _http(big),
        "undeclared": _pieces,
        "inflated": lambda: _http(gzip.compress(big), Content_Encoding="gzip"),
    }
    served, fetcher = site(lambda path: answers[shape]())
    error = _refused(fetcher, served)
    assert error.cause == "unreadable" and "(unreadable)" in str(error)
    assert served.sent < 20 * 1024 * 1024, "reading stops at the limit, not at the end"
    (entry,) = json.loads((tmp_path / "robots_cache.json").read_text(encoding="utf-8")).values()
    assert (entry["kind"], entry["body"], entry["cause"], entry["fails"]) == ("disallow_all", None, "unreadable", 1)
    _refused(fetcher, served)
    assert served.asked == ["/robots.txt"], "the answer is kept, not asked for again on every page"


def test_one_that_comes_too_slowly_is_given_up(site, monkeypatch):
    monkeypatch.setattr(ingest, "_ROBOTS_DEADLINE_S", 1.0)

    def _drip():
        yield _http(Content_Length=None)
        for _ in range(200):
            time.sleep(0.1)
            yield b"#"

    served, fetcher = site(lambda path: _drip())
    began = time.monotonic()
    assert _refused(fetcher, served).cause == "unreadable"
    assert time.monotonic() - began < 10


def test_a_length_line_that_never_ends_is_given_up_too(site, monkeypatch):
    monkeypatch.setattr(ingest, "_ROBOTS_DEADLINE_S", 1.0)

    def _drip():
        yield _http(Content_Length=None, Transfer_Encoding="chunked")
        for _ in range(200):
            time.sleep(0.1)
            yield b"0"

    served, fetcher = site(lambda path: _drip())
    began = time.monotonic()
    assert _refused(fetcher, served).cause == "unreadable"
    assert time.monotonic() - began < 5


def test_a_stop_ends_the_read_and_is_not_held_against_the_host(site):
    def _drip():
        yield _http(Content_Length=None)
        for _ in range(200):
            time.sleep(0.1)
            yield b"#"

    served, fetcher = site(lambda path: _drip())
    threading.Timer(0.5, activate_kill_switch).start()
    began = time.monotonic()
    with pytest.raises(ingest.FetchFailed) as caught:
        fetcher.fetch(served.base + "/page", require_html=False)
    assert ingest.KILL_SWITCH_REFUSAL in str(caught.value) and time.monotonic() - began < 10
    assert fetcher._robots == {} and fetcher._robots_fails == {}


def test_a_stop_cleared_again_during_the_read_is_still_a_stop(site):
    """What came before it is part of a file: "User-agent: *" without the "Disallow: /" on its way."""
    def _halves():
        yield _http(b"User-agent: *\n", Content_Length=None)
        time.sleep(0.3)  # until the body is being read
        activate_kill_switch()
        ingest.clear_kill_switch()
        time.sleep(0.2)

    served, fetcher = site(lambda path: _halves())
    with pytest.raises(ingest.FetchFailed) as caught:
        fetcher.fetch(served.base + "/page", require_html=False)
    assert ingest.KILL_SWITCH_REFUSAL in str(caught.value)
    assert fetcher._robots == {} and fetcher._robots_fails == {}


@pytest.mark.parametrize(("status", "allowed"), [("404 Not Found", True), ("403 Forbidden", False), ("500 Oops", False)])
def test_the_body_of_any_other_answer_is_not_read(site, status, allowed):
    def _pieces():
        yield _http(status=status, Content_Length=None)
        for _ in range(400):
            yield b"#" * 65536

    served, fetcher = site(lambda path: _pieces() if path == "/robots.txt" else _http(b"hello"))
    if allowed:
        assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"
    else:
        assert _refused(fetcher, served).cause in ("refused", "server_error")
    assert served.sent < 20 * 1024 * 1024


@pytest.mark.parametrize("where", ["/robots.txt", "/page"])
def test_the_body_of_a_redirect_is_not_read(site, where):
    def _pieces():
        yield _http(status="302 Found", Content_Length=None, Location=where + "-moved")
        for _ in range(400):
            yield b"#" * 65536

    def _answer(path):
        if path == where:
            return _pieces()
        return _http(_RULES) if path.startswith("/robots.txt") else _http(b"hello")

    served, fetcher = site(_answer)
    assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"
    assert where + "-moved" in served.asked
    assert served.sent < 20 * 1024 * 1024


@pytest.mark.parametrize("to", ["/page-moved", "ftp://example.org/x"])
def test_a_small_redirect_body_keeps_the_connection_followed_or_refused(site, to):
    served, fetcher = site(lambda path: b"")
    conns = []

    def _one(conn):
        conns.append(conn)
        with conn:
            while asked := conn.recv(65536):
                moved = asked.startswith(b"GET /page ")
                extra = {"status": "302 Found", "Location": to} if moved else {}
                conn.sendall(_http(_RULES if b"/robots.txt" in asked else b"hello", Connection="keep-alive", **extra))

    served._one = _one
    if to.startswith("/"):
        assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"
    else:
        with pytest.raises(ingest.FetchError):
            fetcher.fetch(served.base + "/page", require_html=False)
    assert fetcher.fetch(served.base + "/other", require_html=False).content == "hello"
    assert len(conns) == 1


def test_a_kept_answer_with_too_many_rules_is_not_applied(tmp_path):
    """The rule limits hold for an answer an older version kept on disk too: that host is asked again."""
    path, now = tmp_path / "robots_cache.json", time.time()
    kept = {"kind": "parsed", "fetched_at": now}
    path.write_text(json.dumps({
        "https://a.example.org": {**kept, "body": _RULES.decode() + "Allow: /a\n" * 50_001},
        "https://b.example.org": {**kept, "body": _RULES.decode()},
    }), encoding="utf-8")
    assert set(EthicalFetcher(robots_cache_path=path)._robots) == {"https://b.example.org"}


def test_a_kept_answer_over_the_size_is_dropped():
    key = "https://example.org"
    kept = {"kind": "parsed", "fetched_at": 0}
    assert ingest._drop_unkeyed_robots({key: {**kept, "body": "#" * (ingest._ROBOTS_MAX_BYTES + 1)}}) == {}
    small = {key: {**kept, "body": "#"}, "https://b.example.org": {**kept, "body": None}}
    assert ingest._drop_unkeyed_robots(small) == small


def test_the_two_checks_of_a_source_have_the_same_limits(site, monkeypatch):
    from src.monitoring import feed_preflight, preflight

    big = _http(_RULES + b"#" * ingest._ROBOTS_MAX_BYTES)
    served, fetcher = site(lambda path: big)
    real = EthicalFetcher._guarded_redirect_get
    monkeypatch.setattr(EthicalFetcher, "_guarded_redirect_get",
                        lambda self, url, **kwargs: real(self, url.replace("https://site.example", served.base), **kwargs))
    rec = preflight._check_one(fetcher, SimpleNamespace(id=1, domain="site.example"))
    assert (rec["robots"], rec["reachable"], rec["verdict"]) == ("unreadable", None, "unreachable") and "limit" in rec["robots_error"]
    rec = feed_preflight._check_host_robots(fetcher, "site.example")
    assert rec["robots"] == "unreadable" and "limit" in rec["error"]
    assert set(served.asked) == {"/robots.txt"}


def test_the_homepage_check_does_not_read_the_page(site, monkeypatch):
    from src.monitoring import preflight

    def _pieces():
        yield _http(Content_Length=None)
        for _ in range(400):
            yield b"#" * 65536

    served, fetcher = site(lambda path: _http(_RULES) if path == "/robots.txt" else _pieces())
    real = EthicalFetcher._guarded_redirect_get
    monkeypatch.setattr(EthicalFetcher, "_guarded_redirect_get",
                        lambda self, url, **kwargs: real(self, url.replace("https://site.example", served.base), **kwargs))
    rec = preflight._check_one(fetcher, SimpleNamespace(id=1, domain="site.example"))
    assert (rec["robots"], rec["homepage_status"], rec["reachable"]) == ("allowed", 200, True)
    assert served.sent < 20 * 1024 * 1024


def test_a_redirect_body_that_drips_is_let_go_in_time(site, monkeypatch):
    def _drip():
        yield _http(status="302 Found", Content_Length=None, Location="/page-moved")
        for _ in range(100):
            time.sleep(0.1)
            yield b"#"

    monkeypatch.setattr(ingest, "_LET_GO_DEADLINE_S", 0.5)
    served, fetcher = site(lambda path: {"/robots.txt": _http(_RULES), "/page": _drip()}.get(path) or _http(b"hello"))
    began = time.monotonic()
    assert fetcher.fetch(served.base + "/page", require_html=False).content == "hello"
    assert time.monotonic() - began < 5


def test_every_read_of_a_robots_txt_goes_through_the_limited_one():
    """A request written out for a robots.txt anywhere in ``src/`` is a call of ``robots_get``."""
    seen = []
    for path in sorted((_ROOT / "src").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and (name := getattr(node.func, "attr", getattr(node.func, "id", "")))
                in ("get", "request", "_guarded_redirect_get", "_http_get", "robots_get")
                and any("robots.txt" in ast.unparse(a) or "robots_url" in ast.unparse(a) for a in node.args)
            ):
                seen.append((path.relative_to(_ROOT).as_posix(), name))
    inner = ("src/ingest/__init__.py", "_guarded_redirect_get")  # robots_get's own
    assert seen.count(inner) == 1
    assert {(p, a) for p, a in seen if (p, a) != inner} == {
        ("src/ingest/__init__.py", "robots_get"),
        ("src/monitoring/preflight.py", "robots_get"),
        ("src/monitoring/feed_preflight.py", "robots_get"),
    }


def test_a_session_that_is_not_real_is_held_to_the_size_too(tmp_path):
    class _Session:
        headers: dict = {}

        def get(self, url, **kwargs):
            return SimpleNamespace(status_code=200, headers={}, url=url, text="#" * (ingest._ROBOTS_MAX_BYTES + 1), content=b"")

    fetcher = EthicalFetcher(session=_Session(), robots_cache_path=tmp_path / "r.json")
    with pytest.raises(RobotsUnavailable):
        fetcher._enforce_robots("https://example.org/x", "https://example.org", urlsplit("https://example.org/x"))
    assert isinstance(EthicalFetcher(robots_cache_path=tmp_path / "r.json").session, requests.Session)
