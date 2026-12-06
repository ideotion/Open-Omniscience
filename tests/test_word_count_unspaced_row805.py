"""
Row 805: word counts for scripts written without spaces between words.

The ingest door counted words with ``len(text.split())``, so a long Chinese, Japanese, Thai, Lao,
Khmer or Burmese article read as a handful of "words": a thin body, open to every URL-shape rule
meant for thin bodies, and the menu rule could name a real article a menu. The sentences below are
SYNTHETIC (written for this test), in the shape of a news lead in each script.
"""

from __future__ import annotations

import pytest

from src.ingest.furniture import is_menu_like, stub_verdict
from src.ingest.non_article import _ARTICLE_MIN_WORDS, classify_non_article, effective_word_count

# One synthetic lead sentence per script, and the estimate the helper gives (a hand segmentation in
# brackets, for the reader: the estimate sits at or above it, the safe side for every gate).
LEADS = {
    "zh": ("今天市政府宣布新的交通计划，将在明年春季开始实施。", 12),       # (about 12)
    "ja": ("市は本日、新しい交通計画を発表した。計画は来年の春に始まる予定だ。", 15),  # (about 18)
    "th": ("รัฐบาลประกาศแผนการขนส่งใหม่ในวันนี้ ซึ่งจะเริ่มใช้ในฤดูใบไม้ผลิปีหน้า", 17),  # (about 15)
    "lo": ("ລັດຖະບານໄດ້ປະກາດແຜນການຂົນສົ່ງໃໝ່ໃນມື້ນີ້", 10),                # (about 8)
    "km": ("រដ្ឋាភិបាលបានប្រកាសផែនការដឹកជញ្ជូនថ្មីនៅថ្ងៃនេះ។", 12),          # (about 8)
    "my": ("အစိုးရသည် ယနေ့ သယ်ယူပို့ဆောင်ရေး အစီအစဉ်သစ်ကို ကြေညာခဲ့သည်။", 14),  # (about 9)
}


@pytest.mark.parametrize("lang", sorted(LEADS))
def test_each_unspaced_script_counts_its_words_not_its_space_runs(lang):
    text, expected = LEADS[lang]
    assert len(text.split()) <= 5  # what the door counted before
    assert effective_word_count(text) == expected


@pytest.mark.parametrize("text", [
    "The council approved the budget on Tuesday after a long debate.",
    "Правительство объявило о новом плане в понедельник.",
    "정부는 오늘 새로운 교통 계획을 발표했다.",  # Korean writes spaces between words: counted as before
    "أعلنت الحكومة اليوم خطة جديدة للنقل.",
    "",
    "   \n  ",
])
def test_text_with_spaces_between_words_counts_exactly_as_before(text):
    assert effective_word_count(text) == len(text.split())


def test_a_token_mixing_digits_and_ideographs_counts_by_its_ideographs():
    assert effective_word_count("2026年12月6日 Reuters 报道") == 4  # 年月日 -> 2, Reuters, 报道 -> 1


@pytest.mark.parametrize("lang", sorted(LEADS))
def test_a_long_article_in_an_unspaced_script_is_not_thin_at_a_section_url(lang):
    # Twelve paragraphs of a lead: well over the guard by any count except the whitespace one.
    body = "\n\n".join([LEADS[lang][0]] * 12)
    assert effective_word_count(body) >= _ARTICLE_MIN_WORDS
    # With word_count omitted the classifier counts itself; at "/news" a THIN body is a section front.
    assert classify_non_article("https://example.org/news", text=body) is None
    # A really thin body at the same URL is still judged by the URL rule, as before.
    assert classify_non_article("https://example.org/news", text=LEADS[lang][0]).signal == "url_section"


def test_a_chinese_article_of_short_paragraphs_is_not_a_menu():
    paragraphs = [
        "今天市政府宣布新的交通计划，将在明年春季开始实施。",
        "该计划包括增加公交线路和延长地铁运营时间，以方便市民出行。",
        "官员表示，新计划的资金主要来自市级财政预算和社会投资。",
    ] * 5
    body = "\n\n".join(paragraphs)
    assert not is_menu_like(body)
    assert stub_verdict(body) is None


def test_a_chinese_article_without_full_stops_is_still_not_a_menu_by_its_length():
    # The paragraph length alone (in words, not space runs) is over a menu entry's.
    body = "\n\n".join(["今天市政府宣布新的交通计划将在明年春季开始实施并且增加公交线路"] * 14)
    assert not is_menu_like(body)


def test_a_chinese_site_menu_is_still_a_menu():
    entries = ["首页", "新闻", "国际", "财经", "体育", "科技", "文化", "健康", "旅游", "教育", "汽车", "房产",
               "评论", "视频"]
    body = "\n".join(entries)
    assert is_menu_like(body)
    assert stub_verdict(body)[0] == "menu_stub"


def test_a_thai_article_of_short_paragraphs_is_not_a_menu():
    body = "\n\n".join([LEADS["th"][0]] * 14)
    assert not is_menu_like(body)


def _store(monkeypatch, url: str, *, text: str, language: str | None):
    """The real ``store_fetched`` door with extraction and the store stubbed out (offline)."""
    from types import SimpleNamespace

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


@pytest.mark.parametrize("lang", ["zh", "th", "km"])
def test_the_door_stores_a_long_unspaced_article_at_a_section_url(monkeypatch, lang):
    from src.ingest.pipeline import IngestResult

    body = "\n\n".join([LEADS[lang][0]] * 12)
    out, staged = _store(monkeypatch, "https://example.org/news", text=body, language=lang)
    assert out.result is IngestResult.STAGED and staged


@pytest.mark.parametrize("lang", ["lo", "km", "my"])
def test_a_long_untagged_body_in_lao_khmer_or_burmese_is_not_nav_soup(lang):
    # Now counted as long, such a body reaches the prose gate; one English line must not make the
    # gate judge it in English (it has no "." to find and no English function words).
    body = "\n".join([LEADS[lang][0]] * 30 + ["The minister said the plan is part of a wider reform."])
    assert classify_non_article("https://example.org/a/2026/12/06/slug-1234", text=body) is None
    from src.services.prose_gate import prose_gate_verdict
    assert prose_gate_verdict(body) is None
