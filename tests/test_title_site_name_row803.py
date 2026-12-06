"""Row 803: a site name glued to an article title is removed only when it is provably the site's name.

All titles, names and hosts here are synthetic: the shapes ("Headline | Outlet", "Outlet: Headline") come from the field
diagnostics, never their text.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.ingest.title_site_name import declared_site_names, site_names, strip_site_name


def _names(source_name=None, site_name=None, url="https://www.example-daily.test/news/a", domain=None):
    return site_names(source_name=source_name, site_name=site_name, url=url, domain=domain)


def _strip(title, source_name=None, site_name=None, url="https://www.example-daily.test/news/a"):
    return strip_site_name(
        title, _names(source_name, site_name, url),
        leading=declared_site_names(source_name=source_name, site_name=site_name),
    )


@pytest.mark.parametrize("title,source_name,site_name,expected", [
    # Latin, the usual separators, suffix and prefix
    ("Ministers agree a new budget - Example Daily", "Example Daily", None, "Ministers agree a new budget"),
    ("Ministers agree a new budget | Example Daily", "Example Daily (Freedonia)", None, "Ministers agree a new budget"),
    ("Ministers agree a new budget – EXAMPLE DAILY", "Example Daily", None, "Ministers agree a new budget"),
    ("Ministers agree a new budget • Zorblatt", None, "Zorblatt", "Ministers agree a new budget"),
    ("Example Daily: Ministers agree a new budget", "Example Daily", None, "Ministers agree a new budget"),
    ("Example Daily | Ministers agree a new budget", None, "Example Daily", "Ministers agree a new budget"),
    # accents and case ignored
    ("Le gouvernement présente son budget - Écho d'Exemplaville", "Echo d'Exemplaville", None,
     "Le gouvernement présente son budget"),
    # Cyrillic
    ("Министры договорились о бюджете - Пример Новости", None, "Пример Новости", "Министры договорились о бюджете"),
    # Arabic, an outlet name mixing scripts
    ("الوزراء يتفقون على ميزانية جديدة - Example News عربي", None, "Example News عربي", "الوزراء يتفقون على ميزانية جديدة"),
    # CJK: full-width bar, underscore without spaces, full-width colon before the headline
    ("政府が新しい予算案を発表｜例示新聞", None, "例示新聞", "政府が新しい予算案を発表"),
    ("政府公布新的预算方案_示例新闻网", "示例新闻网", None, "政府公布新的预算方案"),
    ("示例新闻网：政府公布新的预算方案", "示例新闻网", None, "政府公布新的预算方案"),
    # the host and its registrable label are the site's names too
    ("Ministers agree a new budget | example-daily.test", None, None, "Ministers agree a new budget"),
    # a section stays, only the outlet goes
    ("Ministers agree a new budget - Politics | Example Daily", "Example Daily", None, "Ministers agree a new budget - Politics"),
    # a name that itself holds a separator
    ("Ministers agree a new budget - Example - Daily", "Example - Daily", None, "Ministers agree a new budget"),
])
def test_a_provable_site_name_is_removed(title, source_name, site_name, expected):
    assert _strip(title, source_name, site_name) == expected


@pytest.mark.parametrize("title,source_name,site_name", [
    # the name inside the headline, with no separator before it
    ("Staff vote to strike at Example Daily", "Example Daily", None),
    # a partial match is not the site's name
    ("Ministers agree a new budget - Example", "Example Daily", None),
    ("Ministers agree a new budget - Example Daily Sport", "Example Daily", None),
    # a hyphen without spaces is a compound word, not a separator
    ("Talks on a Coca-Daily merger", "Daily", None),
    # cutting would leave a fragment, or nothing, or another name
    ("Example Daily | Home", "Example Daily", None),
    ("Sport - Example Daily", "Example Daily", None),
    ("Example Daily", "Example Daily", None),
    ("Example Daily | Example Daily", "Example Daily", None),
    ("新闻_示例新闻网", "示例新闻网", None),
    # a colon after the headline is a subtitle, not a separator to cut at
    ("Budget talks: Example Daily", "Example Daily", None),
])
def test_anything_else_is_left_whole(title, source_name, site_name):
    assert _strip(title, source_name, site_name, url="https://other.test/a") == title


@pytest.mark.parametrize("title,source_name,url", [
    # a leading word that is only the HOST's name is a headline's kicker, not the site's declared name
    ("Ukraine: talks resume in the capital", "Ukraine Today", "https://ukraine.test/news/a"),
    ("Breaking: ministers agree a new budget", "Breaking Wire", "https://www.breaking.test/a"),
    ("Times: the week in ten pictures", "The Daily Times", "https://times.test/a"),
    ("AB: ministers agree a new budget", "Radio AB", "https://ab.test/a"),
    ("Ukraine | talks resume in the capital", None, "https://news.ukraine.test/a"),
])
def test_a_leading_cut_needs_a_declared_name(title, source_name, url):
    assert _strip(title, source_name, None, url=url) == title


def test_a_trailing_host_name_is_still_cut():
    assert _strip("Talks resume in the capital | Ukraine", "Ukraine Today", None, url="https://ukraine.test/a") == (
        "Talks resume in the capital"
    )


def test_a_leading_declared_name_is_cut_on_any_host():
    assert _strip("Ukraine Today: talks resume in the capital", "Ukraine Today", None, url="https://ukraine.test/a") == (
        "talks resume in the capital"
    )


def test_no_title_or_no_name_changes_nothing():
    assert strip_site_name(None, {"exampledaily"}) is None
    assert strip_site_name("Ministers agree - Example Daily", set()) == "Ministers agree - Example Daily"


def test_the_registrable_label_of_a_subdomain_is_a_name():
    names = _names(url="https://news.example.co.uk/a")
    assert "example" in names and "examplecouk" in names
    assert strip_site_name("Ministers agree a new budget | Example", names) == "Ministers agree a new budget"
    assert strip_site_name("Example | Ministers agree a new budget", names) == "Example | Ministers agree a new budget"


# ---------------------------------------------------------------------------------------------- at the door
def test_the_pipeline_stores_the_title_without_the_site_name(monkeypatch):
    from src.ingest import pipeline
    from src.ingest.extract import ExtractedDoc
    from src.ingest.pipeline import IngestResult

    text = "A sentence of a real article body that runs long enough to be kept here. " * 10
    doc = ExtractedDoc(
        title="Ministers agree a new budget | Example Daily", text=text, published_at=None, language="en",
        author=None, canonical_url=None, site_name="Example Daily",
    )
    monkeypatch.setattr(pipeline, "extract_article", lambda html, url=None: doc)
    monkeypatch.setattr(pipeline, "_exists", lambda *a, **k: False)
    staged: list = []
    batch = SimpleNamespace(has_hash=lambda h: False, stage=lambda *a, **k: staged.append(a))
    source = SimpleNamespace(id=1, name="Example Daily", domain="example-daily.test", language="en", country=None)
    url = "https://example-daily.test/2026/12/budget-agreed"
    fetched = SimpleNamespace(
        content="<html></html>", final_url=url, requested_url=url, server_ip=None, server_ip_reason=None, fetched_at=None,
    )
    out = pipeline.store_fetched(None, source, fetched, batch=batch)
    assert out.result is IngestResult.STAGED and staged
    assert staged[0][1].title == "Ministers agree a new budget"


def test_extraction_carries_the_page_site_name():
    from src.ingest import extract as ex

    body = "<p>" + "A sentence of a real article body that runs long enough to be kept. " * 20 + "</p>"
    html = (
        '<html><head><title>T</title><meta property="og:site_name" content="Example Daily">'
        '<meta property="og:title" content="Example Daily: Ministers agree a new budget"></head>'
        f"<body><article>{body}</article></body></html>"
    )
    doc = ex.extract_article(html, url="https://example-daily.test/news/a-story")
    assert doc is not None and doc.site_name == "Example Daily"
