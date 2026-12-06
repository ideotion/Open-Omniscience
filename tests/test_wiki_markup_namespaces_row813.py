"""Row 813: File and Category links are dropped by the edition's own namespace names.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Before this, ``plain_from_wikitext`` knew only ``File``, ``Image`` and ``Category``, so
outside English the image parameters (``mini|250px|caption``) and the category lines
(``Kategorie:X``) stayed in the stored text. All fixtures are synthetic, shaped like
real wikitext; the second half is legitimate text that must come through unchanged.
"""

from __future__ import annotations

import random

import pytest

from src.utils.markup_blocks import sub_anchored
from src.wiki.corpus import _MEDIA_LINK_SUB, _ns_rule_for, plain_from_wikitext

# (edition, wikitext, words that must survive, fragments that must be gone)
_DROPPED = [
    (
        "de",
        "Der Ort liegt am Fluss.\n[[Datei:Ort.jpg|mini|links|250px|Blick auf den Ort (2001)]]\n"
        "Er hat 300 Einwohner.\n\n[[Kategorie:Ort in Bayern]]\n[[Kategorie:Gemeinde|Ort]]",
        ["Der Ort liegt am Fluss.", "Er hat 300 Einwohner."],
        ["mini", "250px", "Blick auf", "Kategorie", "Bayern"],
    ),
    (
        "de",
        "Text.\n[[Bild:Alt.png|miniatur|Alte Ansicht]] Weiter.",
        ["Text.", "Weiter."],
        ["miniatur", "Alte Ansicht"],
    ),
    (
        "fr",
        "La ville est ancienne.\n[[Fichier:Vue.jpg|vignette|gauche|Vue de [[Lyon|la ville]] en 1900]]\n"
        "[[Catégorie:Ville de France]]",
        ["La ville est ancienne."],
        ["vignette", "gauche", "Vue de", "la ville", "Catégorie", "]]"],
    ),
    (
        "ru",
        "Город основан в 1200 году.\n[[Файл:Вид.jpg|thumb|left|250px|Вид города]]\n[[Категория:Города]]",
        ["Город основан в 1200 году."],
        ["thumb", "250px", "Вид города", "Категория"],
    ),
    (
        "ar",
        "تأسست المدينة قديما.\n[[ملف:منظر.jpg|تصغير|يسار|منظر المدينة]]\n[[تصنيف:مدن]]",
        ["تأسست المدينة قديما."],
        ["تصغير", "منظر المدينة", "تصنيف"],
    ),
    (
        "ja",
        "この町は古い。\n[[ファイル:町.jpg|サムネイル|町の様子]]\n[[Category:日本の町]]\n[[カテゴリ:町]]",
        ["この町は古い。"],
        ["サムネイル", "町の様子", "Category", "カテゴリ"],
    ),
    (
        "hi",
        "यह शहर पुराना है।\n[[चित्र:शहर.jpg|अंगूठाकार|पाठ=शहर का दृश्य]]\n[[श्रेणी:शहर]]",
        ["यह शहर पुराना है।"],
        ["अंगूठाकार", "पाठ=", "श्रेणी"],
    ),
    (
        "bn",
        "শহরটি পুরনো।\n[[চিত্র:শহর.jpg|থাম্ব|দৃশ্য]]\n[[বিষয়শ্রেণী:শহর]]",
        ["শহরটি পুরনো।"],
        ["থাম্ব", "দৃশ্য", "বিষয়শ্রেণী"],
    ),
    (
        "vi",
        "Thành phố cổ.\n[[Tập tin:Pho.jpg|nhỏ|Phố cổ]]\n[[Thể_loại:Thành phố]]",
        ["Thành phố cổ."],
        ["nhỏ", "Phố cổ", "loại"],
    ),
    (
        "zh",
        "这座城市很古老。\n[[文件:城市.jpg|缩略图|城市景色]]\n[[分类:城市]]",
        ["这座城市很古老。"],
        ["缩略图", "城市景色", "分类"],
    ),
    # English keeps working, and a caption with a nested link no longer leaves its tail.
    (
        "en",
        "The town is old.\n[[File:Town.jpg|thumb|View of [[Town]] in 1900]]\n[[Category:Towns]]",
        ["The town is old."],
        ["thumb", "View of", "1900", "]]", "Category"],
    ),
]


@pytest.mark.parametrize(("wiki", "text", "kept", "gone"), _DROPPED, ids=[f"{c[0]}-{i}" for i, c in enumerate(_DROPPED)])
def test_local_file_and_category_links_are_dropped(wiki, text, kept, gone) -> None:
    out = plain_from_wikitext(text, wiki=wiki)
    for word in kept:
        assert word in out, f"{word!r} lost from {out!r}"
    for frag in gone:
        assert frag not in out, f"{frag!r} left in {out!r}"


def test_an_unlisted_edition_still_loses_its_file_parameters() -> None:
    """No namespace table for the edition: a target ending in a media extension is enough."""
    text = "Teksto.\n[[Dosiero:Urbo.JPG|eta|maldekstre|Vido de [[urbo]]]]\nPli."
    out = plain_from_wikitext(text, wiki="eo")
    assert out.startswith("Teksto.") and out.endswith("Pli.")
    assert "eta" not in out and "Vido" not in out


def test_without_an_edition_only_english_names_count() -> None:
    assert plain_from_wikitext("A [[Kategorie:X]] b") == "A Kategorie:X b"
    assert plain_from_wikitext("A [[Category:X]] b") == "A b"


# Legitimate text: (edition, wikitext, exact expected plain text)
_KEPT = [
    ("en", "The meeting ended at 10:30: nothing was decided.", "The meeting ended at 10:30: nothing was decided."),
    ("en", "She starred in [[Star Wars: Episode IV]].", "She starred in Star Wars: Episode IV."),
    ("en", "See [[Mission: Impossible|the film]].", "See the film."),
    # "Category" and "File" as words, and titles that only START with a namespace word.
    ("en", "A category of things; file it under misc.", "A category of things; file it under misc."),
    ("en", "In [[Category theory]] and [[File Transfer Protocol]].", "In Category theory and File Transfer Protocol."),
    ("en", "See [[Image processing|processing]] and [[Imagine Dragons]].", "See processing and Imagine Dragons."),
    # Another edition's namespace word is an ordinary title here.
    ("en", "The film [[Imagine: John Lennon]] came out.", "The film Imagine: John Lennon came out."),
    ("de", "Die Kategorie: Sport war beliebt.", "Die Kategorie: Sport war beliebt."),
    ("de", "Ein [[Bildungsroman]] und [[Dateiformat]].", "Ein Bildungsroman und Dateiformat."),
    ("fr", "Voir [[Paris: guide|le guide]].", "Voir le guide."),
    ("ru", "Он сказал: «Файл открыт».", "Он сказал: «Файл открыт»."),
    # A link to an article whose title names a file format but is no file link.
    ("en", "The [[JPEG]] and [[PNG|png]] formats.", "The JPEG and png formats."),
    # The visible link to a category page (leading colon) is a link, not a category.
    ("en", "Listed in [[:Category:Towns]].", "Listed in :Category:Towns."),
]


@pytest.mark.parametrize(("wiki", "text", "want"), _KEPT, ids=[f"{c[0]}-{i}" for i, c in enumerate(_KEPT)])
def test_legitimate_text_survives(wiki, text, want) -> None:
    assert plain_from_wikitext(text, wiki=wiki) == want


def test_an_edition_code_is_matched_case_and_space_insensitively() -> None:
    assert _ns_rule_for(" DE ") is _ns_rule_for("de")
    assert _ns_rule_for("de") is not _ns_rule_for(None)


_ATOMS = [
    "ab", " ", "\n", "[", "]", "|", ":", "[[", "]]", "[[Datei:", "[[Kategorie:", "[[File:",
    "[[Bild :", "x.jpg", ".PNG", "[[Ab:", "[[a|b]]", "[https://x y]",
]


@pytest.mark.parametrize("rule", ["de", "media"])
def test_the_anchored_driver_is_byte_identical_to_the_regex(rule) -> None:
    """The same differential ``tests/test_markup_anchored_subs.py`` runs on the table,
    for a localised rule and the media rule, which are built outside it."""
    pattern, repl, anchor, resync = _ns_rule_for("de") if rule == "de" else _MEDIA_LINK_SUB
    rng = random.Random(813)
    changed = 0
    for _ in range(4000):
        doc = "".join(rng.choice(_ATOMS) for _ in range(rng.randint(0, 60)))
        want = pattern.sub(repl, doc)
        changed += want != doc
        assert sub_anchored(doc, pattern, repl, anchor=anchor, resync=resync) == want, doc
    assert changed > 200


@pytest.mark.parametrize(
    "unit",
    ["Lorem ipsum. [[Datei:x ", "Lorem ipsum. [[Datei:x [[a]] ", "Lorem ipsum. [[Ab:x.jpg|y [[a]] ", "Lorem [[Ab:x "],
)
def test_unclosed_local_file_links_stay_linear(unit) -> None:
    from tests.wallclock_helpers import CPU_CLOCK

    small = unit * (50_000 // len(unit))
    big = unit * (200_000 // len(unit))
    t0 = CPU_CLOCK()
    plain_from_wikitext(small, wiki="de")
    t_small = max(CPU_CLOCK() - t0, 1e-4)
    t0 = CPU_CLOCK()
    plain_from_wikitext(big, wiki="de")
    ratio = (CPU_CLOCK() - t0) / t_small
    assert ratio < 12, f"{unit!r}: 4x the input cost {ratio:.1f}x the time"


# The independent read's measured shapes: 45 s, 36 s and 20 s at 1 MB before the
# closer search in ``needs_char_resync`` remembered where it last found ``]]``.
_FAR_CLOSER = [("[[a|", 250_000, "]]"), ("[[a:b", 200_000, "]]"), ("[[File:a]", 111_111, "]]")]


@pytest.mark.parametrize(("unit", "n", "tail"), _FAR_CLOSER)
@pytest.mark.parametrize("wiki", [None, "de"])
def test_one_far_closer_behind_many_openers_is_linear(unit, n, tail, wiki) -> None:
    from tests.wallclock_helpers import CPU_CLOCK

    doc = unit * n + tail
    assert len(doc) >= 999_000
    t0 = CPU_CLOCK()
    plain_from_wikitext(doc, wiki=wiki)
    took = CPU_CLOCK() - t0
    assert took < 2.0, f"{unit!r} x {n}: {took:.1f} s"


@pytest.mark.parametrize(("unit", "_n", "tail"), _FAR_CLOSER)
def test_the_remembered_closer_changes_no_output(unit, _n, tail) -> None:
    """Small versions of the same shapes, mixed with real closers: every anchored rule
    that uses the weak resync still gives exactly what its plain regex gives."""
    rules = [_ns_rule_for("de"), _ns_rule_for(None), _MEDIA_LINK_SUB]
    rng = random.Random(8131)
    for _ in range(500):
        parts = [unit] * rng.randint(0, 30) + ["]]", "]", " [[x]] ", "[https://a b]", "x.jpg"] * rng.randint(0, 3)
        rng.shuffle(parts)
        doc = "".join(parts) + tail
        for pattern, repl, anchor, resync in rules:
            want = pattern.sub(repl, doc)
            assert sub_anchored(doc, pattern, repl, anchor=anchor, resync=resync) == want, doc
            # And again on the same text object: the remembered position must not leak.
            assert sub_anchored(doc, pattern, repl, anchor=anchor, resync=resync) == want, doc


_DE_PAGE = (
    "Der Ort liegt am Fluss.\n[[Datei:Ort.jpg|mini|250px|Blick auf [[Ort]]]]\n"
    "Er hat 300 Einwohner.\n[[Kategorie:Ort]]"
)


def test_lane_search_and_the_article_path_reduce_a_page_alike() -> None:
    """``add_wiki_version_article`` compares the lane-search text with the corpus text
    (``same_text``); both must drop the German file and category links the same way."""
    from src.wiki.lane_search import plain_text

    lane = plain_text(_DE_PAGE, "de")
    assert lane == plain_from_wikitext(_DE_PAGE, wiki="de")
    assert "mini" not in lane and "Kategorie" not in lane


def test_every_lane_search_reduction_names_the_edition() -> None:
    """Each ``plain_text`` call in the lane-search modules passes the edition."""
    import ast
    import pathlib

    calls = 0
    for path in ("src/wiki/lane_search.py", "src/api/wiki_lane_search.py"):
        tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "plain_text":
                calls += 1
                assert len(node.args) + len(node.keywords) >= 2, f"{path}:{node.lineno} has no edition"
    assert calls >= 8
