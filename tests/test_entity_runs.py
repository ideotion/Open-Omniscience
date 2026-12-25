"""The person and organization readers of ``src/timemap/entextract.py`` give the answers of the patterns that describe them.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import random
import re

import pytest

from src.timemap import entextract as E

_PERSON = re.compile(r"\b[a-zà-þ][\w'’-]*[,;:]?\s+([A-ZÀ-Þ][a-zà-þ'’-]{2,})\s+([A-ZÀ-Þ][a-zà-þ'’-]{2,})\b")
_ORG = re.compile(rf"\b((?:[A-ZÀ-Þ][\w'’&.-]+\s+){{0,3}}{E._ORG_TAIL})(?![\w-])")

_TEXTS = (
    "Yesterday the well-known writer Anna Müller met Jean-Paul Sartre-Dupont at the European Central Bank and Smith & Sons Group.",
    "Hier, l'ancien ministre Pierre Dupont a quitté la Banque de France; d'après Élise Marchand, le Conseil d'État décidera.",
    "Gestern sprach die Kanzlerin mit Karl-Heinz Weber von der Müller-Lüdenscheidt GmbH.",
    "Вчера писатель Иван Петров встретился с Anna Petrova в Газпром Bank.",
    "昨日 the envoy Kenji Tanaka visited 東京 University.",
    "قال the lawyer Omar Haddad إن Cairo University أعلنت",
    "कल the minister Asha Rao ने Delhi Police से बात की।",
)


def _agree(text: str) -> None:
    assert list(E._org_phrases(text)) == [(m.start(), m.end()) for m in _ORG.finditer(text)], text
    assert list(E._person_shapes(text)) == [(m.start(), m.end(), m[1], m[2]) for m in _PERSON.finditer(text)], text


@pytest.mark.parametrize("text", _TEXTS)
def test_written_texts(text):
    _agree(text)


def test_random_texts():
    pieces = ("a", "A", "B", "Bank", "Corp", "Corporation", "SA", "-", "'", "’", " ", " ", "\n", ".", "&", ",", ";", "é", "É", "×", "÷",
              "Aaa", "Bbb ", "Union ", "the ", "_", "1", "Ж", "ж", "Mr ")
    rng = random.Random(20261224)
    for _ in range(6000):
        _agree("".join(rng.choice(pieces) for _ in range(rng.randint(1, 16))))


def test_what_the_extractor_returns():
    out = E.extract_entities(_TEXTS[0])
    assert [p["name"] for p in out["people"]] == ["Anna Müller"]
    assert [o["name"] for o in out["organizations"]] == ["European Central Bank", "Sons Group"]
