"""
Row 806 (docket row 453, the maintainer's decision of 2026-12-06): a page whose thin body is a
subscriber prompt (a paywall stub) is refused AT THE DOOR, counted as a non-article, never stored.
Menu pages are NOT refused at the door: the menu rule names real short articles a menu (the probes
below), so it stays with the opt-in quarantine job until measured on field data.

Field diagnostics showed such pages stored as articles in large shares for some Nordic sources. The
NEGATIVE SPACE matters most: a false refusal loses a real article, so most tests below are short real
articles (briefs, wire items) in several languages and scripts that must still be stored. Every text
here is SYNTHETIC, written for this test in the shape of what was observed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.ingest.furniture import stub_verdict
from src.ingest.pipeline import IngestResult


def _store(monkeypatch, text: str, *, language: str | None, url: str = "https://example.org/a/2026/12/06/slug-1234"):
    """The real ``store_fetched`` door with extraction and the store stubbed out (offline)."""
    from src.ingest import pipeline
    from src.ingest.extract import ExtractedDoc

    doc = ExtractedDoc(title="T", text=text, published_at=None, language=language, author=None, canonical_url=None)
    monkeypatch.setattr(pipeline, "extract_article", lambda html, url=None: doc)
    monkeypatch.setattr(pipeline, "_exists", lambda *a, **k: False)
    staged: list = []
    batch = SimpleNamespace(has_hash=lambda h: False, stage=lambda *a, **k: staged.append(a))
    fetched = SimpleNamespace(content="<html></html>", final_url=url, requested_url=url, server_ip=None,
                              server_ip_reason=None, fetched_at=None)
    out = pipeline.store_fetched(None, SimpleNamespace(id=1, domain="example.org", language=language), fetched,
                                 batch=batch)
    return out, staged


# ------------------------------------------------------------------------------------------ refused
NO_MENU_PAGE = "\n\n".join([
    "Hopp til hovedinnhold", "Nyheter", "Sport", "Kultur", "Meninger", "Næringsliv", "Bolig", "eAvis",
    "Tips oss", "Kundeservice", "Annonsere", "Personvern", "Kontakt oss",
    "Kommunen vurderer ny skolestruktur i nord", "Allerede abonnent?", "Logg inn",
])
FI_TEASER_STUB = "Kaupunki harkitsee uutta liikennesuunnitelmaa\n\nVain tilaajille\n\nKirjaudu sisään"
SV_PROMPT_STUB = "Kommunen utreder ny skolstruktur\n\nRedan prenumerant?\n\nLogga in"


NO_ONE_LINE_PROMPT = "Kommunen vurderer ny skolestruktur i nord\n\nAllerede abonnent? Logg inn"


@pytest.mark.parametrize(("text", "language", "signal_words"), [
    (NO_MENU_PAGE, "no", "allerede abonnent"),  # a menu that ends on the prompt: refused as a paywall stub
    (FI_TEASER_STUB, "fi", "vain tilaajille"),
    (SV_PROMPT_STUB, "sv", "redan prenumerant"),
    (NO_ONE_LINE_PROMPT, "no", "allerede abonnent"),
])
def test_a_menu_page_or_a_subscriber_prompt_stub_is_refused_and_counted(monkeypatch, text, language, signal_words):
    out, staged = _store(monkeypatch, text, language=language)
    assert out.result is IngestResult.NON_ARTICLE and not staged
    assert signal_words in out.detail


def test_a_paywall_phrase_inside_an_ordinary_line_is_not_a_prompt_at_the_door(monkeypatch):
    text = "Kaupunki avaa uuden uimahallin\n\nvain tilaajille ei ole tarjolla alennusta"
    out, staged = _store(monkeypatch, text, language="fi")
    assert out.result is IngestResult.STAGED and staged


# Real short articles the menu rule names a menu: the door must store every one of them.
MENU_SHAPED_ARTICLES = {
    "poem": ("\n".join([
        "Vinden går over sjøen", "lyset ligg lågt", "båtane søv i hamna", "og ingen ropar",
        "eg står ved vindauget", "ser snøen kome", "kvit over taka", "kvit over vegen",
        "det er stilt no", "berre klokka", "slår over bygda", "som ho alltid har gjort",
        "og natta tek oss"]), "nn"),
    "election_winners": ("\n".join(["Desse vart valde", "Kari Nordmann", "Ola Hansen", "Ingrid Berg",
                                     "Per Olsen", "Anne Lie", "Lars Moe", "Siri Dahl", "Jon Bakke",
                                     "Marit Strand", "Nils Haugen", "Eva Lund", "Tor Vik"]), "no"),
    "obituary_list": ("\n".join(["Dødsfall i distriktet", "Astrid Johansen", "Bjarne Pettersen",
                                  "Gunvor Eide", "Halvor Sande", "Ingeborg Rød", "Johannes Aas",
                                  "Kristine Foss", "Leif Myhre", "Magnhild Ruud", "Odd Sæther",
                                  "Ragnhild Tveit", "Sverre Ulvik"]), "no"),
    "what_we_know": ("\n".join(["What we know so far", "Fire broke out overnight", "Three buildings damaged",
                                 "No one was injured", "Road closed until noon", "Residents evacuated",
                                 "Cause under investigation", "Power restored in most homes",
                                 "Shelter opened at the school", "Police ask for witnesses",
                                 "Insurance claims expected", "Council to meet tomorrow",
                                 "Updates to follow"]), "en"),
    "ja_winners": ("\n".join(["受賞者一覧", "山田花子", "佐藤太郎", "鈴木一郎", "高橋美咲", "田中健",
                               "伊藤明美", "渡辺誠", "中村優子", "小林大輔", "加藤直美", "吉田翔",
                               "山本彩"]), "ja"),
}


@pytest.mark.parametrize("name", sorted(MENU_SHAPED_ARTICLES))
def test_a_real_article_the_menu_rule_names_a_menu_is_stored_at_the_door(monkeypatch, name):
    text, language = MENU_SHAPED_ARTICLES[name]
    assert stub_verdict(text)[0] == "menu_stub"  # the quarantine job's rule still names it
    out, staged = _store(monkeypatch, text, language=language)
    assert out.result is IngestResult.STAGED and staged, (name, out)


def test_a_menu_page_without_a_prompt_is_not_refused_at_the_door(monkeypatch):
    text = NO_MENU_PAGE.rsplit("\n\nAllerede abonnent?", 1)[0]
    assert stub_verdict(text)[0] == "menu_stub"
    out, staged = _store(monkeypatch, text, language="no")
    assert out.result is IngestResult.STAGED and staged


def test_the_refusal_is_off_with_the_non_article_switch_off(monkeypatch):
    monkeypatch.setenv("OO_SKIP_NON_ARTICLES", "0")
    out, staged = _store(monkeypatch, NO_MENU_PAGE, language="no")
    assert out.result is IngestResult.STAGED and staged


# ------------------------------------------------------------------- short real articles: stored
KEPT = {
    "en_wire_item": (
        "LONDON, Dec 6 - The central bank held its main rate at 4.25 percent on Thursday, as expected. "
        "Policymakers voted seven to two. The next decision is due in February.", "en"),
    "en_brief_ending_on_a_prompt": (
        "The bridge on the coast road will close for repairs from Monday. Drivers are asked to use the "
        "inland route.\n\nAlready a subscriber?\n\nLog in", "en"),
    "no_brief_ending_on_the_login_prompt": (
        "Brannvesenet rykket ut til en bolig i sentrum natt til lørdag.\n\nIngen personer ble skadet.\n\n"
        "Allerede abonnent?\n\nLogg inn", "no"),
    "fi_brief_with_the_label": (
        "Kaupunginvaltuusto hyväksyi ensi vuoden talousarvion maanantaina.\n\nPäätös syntyi äänin 41-18.\n\n"
        "Vain tilaajille", "fi"),
    "sv_brief": ("Polisen utreder en inbrottsserie i centrum. Tre butiker har drabbats sedan i fredags.", "sv"),
    "de_brief": ("Der Stadtrat hat am Montag den Haushalt für das kommende Jahr beschlossen. "
                 "Die Opposition stimmte dagegen.", "de"),
    "fr_brief_with_a_prompt": ("Le conseil municipal a adopté le budget lundi soir. Le vote a été serré."
                               "\n\nDéjà abonné ?", "fr"),
    "zh_brief": (
        "今天市政府宣布新的交通计划，将在明年春季开始实施。\n\n"
        "该计划包括增加公交线路和延长地铁运营时间，以方便市民出行。\n\n"
        "官员表示，新计划的资金主要来自市级财政预算。", "zh"),
    # Fourteen one-sentence lines: a menu by space-split words and the old full-stop set; not a menu now.
    "zh_brief_of_short_lines": ("\n".join([
        "市政府今天发布通知。", "明年起公交票价不变。", "地铁延长运营时间。", "新增三条公交线路。",
        "部分道路将封闭施工。", "市民可在网上查询。", "学校寒假提前一周。", "医院增加夜间门诊。",
        "图书馆周末开放。", "公园免费开放。", "天气预报有小雨。", "气温将明显下降。", "请注意出行安全。",
        "详情请见官方网站。"]), "zh"),
    "ja_brief": ("市は本日、新しい交通計画を発表した。\n\n計画は来年の春に始まる予定だ。\n\n"
                 "費用は市の予算でまかなわれる。", "ja"),
    "th_brief": (
        "รัฐบาลประกาศแผนการขนส่งใหม่ในวันนี้ ซึ่งจะเริ่มใช้ในฤดูใบไม้ผลิปีหน้า\n\n"
        "แผนนี้รวมถึงการเพิ่มเส้นทางรถประจำทางและขยายเวลาให้บริการรถไฟฟ้า", "th"),
    # Thai writes no full stop: fourteen short paragraphs of a real brief are still not menu entries.
    "th_brief_of_short_paragraphs": ("\n\n".join(
        ["รัฐบาลประกาศแผนการขนส่งใหม่ในวันนี้ ซึ่งจะเริ่มใช้ในฤดูใบไม้ผลิปีหน้า"] * 14), "th"),
    "km_brief": ("រដ្ឋាភិបាលបានប្រកាសផែនការដឹកជញ្ជូនថ្មីនៅថ្ងៃនេះ។\n\nផែនការនេះនឹងចាប់ផ្តើមនៅឆ្នាំក្រោយ។", "km"),
    "results_table": ("\n".join(["Valgresultat", "Ap 25,3", "H 20,1", "Sp 15,2", "FrP 12,0", "SV 6,1",
                                 "KrF 5,9", "V 4,2", "MDG 3,1", "R 2,8", "Andre 3,8", "Oppmøte 71,2"]), "no"),
}


@pytest.mark.parametrize("name", sorted(KEPT))
def test_a_short_real_article_is_still_stored(monkeypatch, name):
    text, language = KEPT[name]
    out, staged = _store(monkeypatch, text, language=language)
    assert out.result is IngestResult.STAGED and staged, (name, out)


def test_a_long_article_that_ends_on_a_prompt_is_never_judged_as_a_stub(monkeypatch):
    # 100+ words: the stub rule does not run at all, whatever the lines look like.
    text = "\n\n".join(["Kommunen vurderer en ny skolestruktur for alle elevene i nord."] * 12
                       + ["Allerede abonnent?", "Logg inn"])
    out, staged = _store(monkeypatch, text, language="no")
    assert out.result is IngestResult.STAGED and staged
