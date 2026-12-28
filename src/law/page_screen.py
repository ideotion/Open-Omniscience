"""Is this web page the law, or something the site put in its place? (row 1372)

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A site can answer 200 with a cookie wall, a bot check, a maintenance notice or a "page not found". The tracker's only screen was
"at least 200 characters", so such a page became the stored law on a first fetch, and on a later one a flagged amendment ("changed
(-1071 bytes)", a Home card "Law changed") that the next check took back. Two questions, asked of pages read as HTML only (an XML act
is recognised by its own root element):

* :func:`notice_kind`: does a SHORT text say, in so many words, that it is one of those pages? Wording lists, in the languages the
  tracked sites use. A text that carries the marks of an act (an article, a section, a paragraph sign) is never one, whatever else
  it says. What it does not know, it does not catch.
* :func:`lost_most_of`: did the page lose more than half of the stored text? No wording is needed for that, so it holds in any
  language; the caller waits for a second check to read the same text before it records a change.
"""

from __future__ import annotations

import re

from src.ingest.page_notices import strip_notices

#: A notice page is short. The longest notice met in the audit's runs was under 700 characters; a statute's page is far longer.
NOTICE_MAX_CHARS = 2500

_ACT_MARKS_RE = re.compile(
    r"§|\b(?:art(?:icle|icles|ikel|ículo|ículos|igo|igos|icolo|\.)|section|sec\.|chapter|abschnitt|kapitel|chapitre|capítulo|"
    r"título|titre|pasal|статья|статьи|глава)\s*\W?\s*(?:\d|[ivxlc]+\b|premier|first|1er)"
    r"|第[一二三四五六七八九十百千〇0-9０-９]+[条條章]|(?:المادة|مادة)\s|(?:धारा|अनुच्छेद|ধারা|অনুচ্ছেদ)\s*\S",
    re.IGNORECASE,
)

_KINDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bot check", (
        "just a moment", "checking your browser", "verify you are human", "verifying you are human", "are you a robot", "captcha",
        "unusual traffic", "request blocked", "access denied", "vérifiez que vous êtes humain", "vérification de votre navigateur",
        "accès refusé", "zugriff verweigert", "acceso denegado", "acesso negado", "доступ запрещ", "アクセスが拒否", "访问被拒绝",
    )),
    ("maintenance", (
        "temporarily unavailable", "service unavailable", "under maintenance", "scheduled maintenance", "down for maintenance",
        "momentanément indisponible", "temporairement indisponible", "en maintenance", "maintenance en cours", "wartungsarbeiten",
        "vorübergehend nicht", "en mantenimiento", "temporalmente no disponible", "em manutenção", "temporariamente indispon",
        "in manutenzione", "sedang dalam pemeliharaan", "メンテナンス中", "メンテナンスのため", "系统维护", "系統維護", "технические работы",
        "временно недоступ", "قيد الصيانة", "रखरखाव",
    )),
    ("page-not-found", (
        "page not found", "404 not found", "error 404", "could not be found", "page introuvable", "page non trouvée",
        "seite nicht gefunden", "seite wurde nicht gefunden", "página no encontrada", "página não encontrada", "pagina non trovata",
        "halaman tidak ditemukan", "страница не найдена", "ページが見つかりません", "页面不存在", "找不到页面", "الصفحة غير موجودة",
    )),
    ("cookie", (
        "we use cookies", "uses cookies", "accept all cookies", "accept cookies", "utilisons des cookies", "utilise des cookies",
        "accepter les cookies", "verwenden cookies", "verwendet cookies", "cookies akzeptieren", "utilizamos cookies", "usamos cookies",
        "aceptar cookies", "aceitar cookies", "utilizziamo i cookie", "используем файлы cookie", "использует файлы cookie",
        "cookieを使用", "クッキーを使用", "使用cookie", "使用 cookie",
    )),
)


def notice_kind(text: str | None) -> str | None:
    """Which kind of page this short text says it is (``"bot check"``, ``"maintenance"``, ``"page-not-found"``, ``"cookie"``,
    ``"error"``), or ``None`` for a text that may be the law."""
    body = (text or "").strip()
    if not body or len(body) > NOTICE_MAX_CHARS or _ACT_MARKS_RE.search(body):
        return None
    low = body.casefold()
    for kind, phrases in _KINDS:
        if any(p in low for p in phrases):
            return kind
    left, removed = strip_notices(body)  # a server's error dump or a "needs JavaScript" page, by the collector's own rules
    return "error" if removed and len(left) < len(body) / 2 else None


def lost_most_of(new: str, held: str) -> bool:
    """Is ``new`` shorter than half of the text held?"""
    return len(new) * 2 < len(held)
