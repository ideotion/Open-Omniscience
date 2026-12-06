"""
Row 815: a cookie consent panel or cookie declaration, and closing call lines ("Follow us on
WhatsApp and Telegram", "Subscribe to our newsletter"), kept at the END of article bodies. Field
diagnostics showed whole consent-manager dumps after the article on some sites (about a fifth of
the samples in one language) and a closing call line on a share of bodies. The ingest door now cuts
them from NEW pages before the content hash (``furniture.strip_closing_tail``).

The NEGATIVE SPACE comes first: a real article about cookies, privacy law, a cookie recipe or a
messaging app must keep every byte, in several languages. Every text here is SYNTHETIC, written for
this test in the shape of what was observed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.ingest.furniture import strip_closing_tail
from src.ingest.pipeline import MIN_BODY_CHARS, IngestResult
from src.utils.url_utils import generate_content_hash

KEEP = MIN_BODY_CHARS

# ------------------------------------------------------------------------------- articles that stay
SURVIVORS = {
    # Every paragraph names cookies or consent, but there is no consent button, table or label run.
    "en_cookie_law": (
        "The European Commission proposed on Tuesday to simplify the rules on cookies.\n\n"
        "Under the draft, websites would no longer need consent for cookies that only count visits.\n\n"
        "Consumer groups said the change weakens the consent rules that the ePrivacy law set out.\n\n"
        "Industry groups welcomed it and said cookie banners had become a nuisance for readers.\n\n"
        "The proposal now goes to the Parliament, where cookie consent has divided the groups.\n\n"
        "A first vote on the cookie rules is expected in the spring.\n\n"
        "Necessary cookies would stay exempt.\n\n"
        "Officials said consent would still be needed for advertising cookies."
    ),
    "de_cookie_ruling": (
        "Das Gericht hat am Montag entschieden, dass Cookie-Banner eine echte Wahl bieten müssen.\n\n"
        "Eine Einwilligung sei nur wirksam, wenn das Ablehnen so einfach sei wie das Zustimmen.\n\n"
        "Geklagt hatte ein Verbraucherverband gegen einen Online-Händler und dessen Cookies.\n\n"
        "Der Händler muss seine Cookie-Abfrage nun innerhalb von drei Monaten ändern.\n\n"
        "Cookies\n\nEinwilligung\n\nUrteil\n\n"
        "Gegen das Urteil ist Revision möglich."
    ),
    # A recipe that ends on a list of cookie types and ingredients: short cookie lines, no consent.
    "da_cookie_recipe": (
        "Julen nærmer sig, og mange bager småkager i weekenden. Vi har samlet tre klassikere.\n\n"
        "Bagerens bedste råd er at lade dejen hvile koldt natten over, så kagerne holder formen.\n\n"
        "Vores favoritter i år:\n\n"
        "Chocolate chip cookies\n\nHavregryns-cookies\n\nIngefær-cookies\n\nSmør-cookies\n\n"
        "200 g smør\n\n150 g sukker\n\n300 g mel\n\n1 æg"
    ),
    # An explainer whose last section is three cookie-category subheadings, with no consent line.
    "en_cookie_explainer": (
        "Most news sites now show a banner the first time a reader arrives. Here is what it means.\n\n"
        "Browsers store small files for the sites a reader visits, and the law sorts them by purpose.\n\n"
        "Necessary cookies\n\nThese keep a login or a basket working and need no permission.\n\n"
        "Analytics cookies\n\nThese count visits and pages so a site can see what is read.\n\n"
        "Marketing cookies\n\nThese follow a reader across sites to choose the adverts shown."
    ),
    # Last paragraphs that mention a messaging app or a network but do not invite the reader.
    "en_telegram_sentence": (
        "The minister resigned on Monday after weeks of pressure from her own party over the budget. "
        "Her deputy will take over until a new appointment is made next month.\n\n"
        "She announced the decision on Telegram."
    ),
    "it_whatsapp_sentence": (
        "Il garante della privacy ha aperto un'istruttoria sulle nuove condizioni d'uso del servizio, "
        "dopo le segnalazioni di numerosi utenti nelle ultime settimane.\n\n"
        "WhatsApp ha detto che risponderà entro trenta giorni."
    ),
    "es_whatsapp_sentence": (
        "La empresa confirmó el martes que dejará de dar soporte a los teléfonos con versiones antiguas "
        "del sistema operativo a partir del próximo año.\n\n"
        "Los usuarios de WhatsApp recibirán un aviso en la aplicación."
    ),
    "ru_telegram_sentence": (
        "Городской совет утвердил бюджет на следующий год после долгого обсуждения в понедельник вечером. "
        "Против проголосовали четыре депутата из оппозиции, они потребовали пересмотра.\n\n"
        "Мэр сообщил о решении в своем Telegram-канале."
    ),
    # An invitation with no channel, and a channel after a non-inviting opener.
    "en_follow_without_channel": (
        "The council will publish its full report on the flooding next week, officials said on Friday, "
        "and residents will be able to comment for a month.\n\n"
        "Follow us next week for the second part of this series."
    ),
    "en_users_can_follow": (
        "The messaging service added a feature that lets organisations broadcast updates to followers, "
        "and several newspapers have started to use it for breaking news.\n\n"
        "Users can follow channels on WhatsApp since 2023."
    ),
    "fr_quote_on_facebook": (
        "Le maire a réagi lundi soir à la fermeture de l'usine, qui emploie deux cents personnes dans la "
        "commune depuis plus de quarante ans. Les syndicats appellent à une grève mardi.\n\n"
        "« Suivez l'argent », a-t-il écrit sur Facebook."
    ),
}


@pytest.mark.parametrize("name", sorted(SURVIVORS))
def test_a_real_article_keeps_every_byte(name):
    text = SURVIVORS[name]
    assert strip_closing_tail(text, keep_min_chars=KEEP) == (text, 0)


def test_a_whole_privacy_policy_page_is_not_cut_to_nothing():
    """A page that is ONLY a cookie panel is not an article with a tail: left for the door to judge."""
    panel = "\n".join([
        "Vi bruger cookies", "Nødvendige cookies", "Statistik-cookies", "Marketing-cookies",
        "Præference-cookies", "Navn", "Udbyder", "Udløb", "Acceptér alle", "Afvis alle",
    ])
    assert strip_closing_tail(panel, keep_min_chars=KEEP) == (panel, 0)


def test_a_short_brief_with_a_call_line_is_not_cut_below_the_floor():
    text = "Brannen er slukket.\n\nFølg oss på Facebook"
    assert strip_closing_tail(text, keep_min_chars=KEEP) == (text, 0)


# ---------------------------------------------------------------------------------- what is cut
DA_ARTICLE = (
    "Vejdirektoratet lukker motorvejen ved broen i nat på grund af kraftig blæst over Storebælt.\n\n"
    "Lastbiler med påhængsvogn må ikke køre over, før vinden har lagt sig, oplyser politiet.\n\n"
    "Forbuddet ventes ophævet i morgen tidlig."
)
DA_PANEL = "\n".join([
    "Du kan altid ændre dit samtykke til cookies i bunden af siden.",
    "Vælg hvilke cookie-kategorier du vil acceptere",
    "Nødvendige", "Funktionelle", "Statistik", "Marketing",
    "Acceptér alleAcceptér nødvendigeTilpas cookies",
    "Vi bruger ikke selv markedsføringscookies, men eksterne partnere kan sætte cookies.",
    "Navn", "Udbyder", "__cf_bm", "partner.example", "consent_state", "eksempel.example",
])


def test_a_consent_panel_after_the_article_goes():
    out, removed = strip_closing_tail(DA_ARTICLE + "\n\n" + DA_PANEL, keep_min_chars=KEEP)
    assert out == DA_ARTICLE
    assert removed == len(DA_PANEL.splitlines())


NL_ARTICLE = (
    "De gemeenteraad heeft dinsdagavond ingestemd met de bouw van een nieuwe sporthal aan de rand van "
    "de stad. De bouw begint volgend voorjaar en duurt ongeveer anderhalf jaar.\n\n"
    "De oppositie vond het plan te duur."
)
NL_LABELS = "\n".join([
    "We onderscheiden volgende types cookies:",
    "Strikt noodzakelijke cookies:",
    "Deze cookies zijn nodig voor de werking van de website.",
    "» Functionele cookies:",
    "Deze cookies onthouden je voorkeuren.",
    "» Analytische cookies:",
    "Met deze cookies tellen we bezoeken.",
    "We hebben je toestemming nodig.",
])


def test_a_cookie_label_run_with_a_consent_line_goes():
    out, removed = strip_closing_tail(NL_ARTICLE + "\n" + NL_LABELS, keep_min_chars=KEEP)
    assert out == NL_ARTICLE and removed == 8


def test_the_same_labels_without_a_consent_line_stay():
    labels = NL_LABELS.rsplit("\n", 1)[0] + "\nMet deze cookies tonen we advertenties."
    text = NL_ARTICLE + "\n" + labels
    assert strip_closing_tail(text, keep_min_chars=KEEP) == (text, 0)


IT_ARTICLE = (
    "Il consiglio comunale ha approvato ieri sera il bilancio di previsione per il prossimo anno, con "
    "diciotto voti favorevoli e dodici contrari.\n\n"
    "L'opposizione ha annunciato ricorso al tribunale amministrativo."
)
CALL_TAILS = {
    "it_three_lines": (IT_ARTICLE, "\n\n- Iscriviti alla nostra newsletter quotidiana cliccando qui.\n\n"
                       "- Iscriviti al nostro canale Whatsapp cliccando qui.\n\n"
                       "- Iscriviti al nostro canale Telegram cliccando qui.", 3),
    "it_segui": (IT_ARTICLE, "\nSegui tutti gli aggiornamenti del giornale sui canali WhatsApp e Telegram", 1),
    "en_follow_us": (SURVIVORS["en_telegram_sentence"], "\n\nFollow us on X, Facebook and Google News", 1),
    "en_newsletter": (SURVIVORS["en_telegram_sentence"],
                      "\n\nSubscribe to our newsletter to get the day's top stories in your inbox.", 1),
    "es_join": (SURVIVORS["es_whatsapp_sentence"], "\n\n📲 Únete a nuestro canal de WhatsApp:", 1),
    "ru_subscribe": (SURVIVORS["ru_telegram_sentence"],
                     "\n\nПодписывайтесь на наш канал в Telegram и будьте в курсе главных новостей.", 1),
    "el_google_news": (
        "Το δημοτικό συμβούλιο ενέκρινε χθες τον προϋπολογισμό του επόμενου έτους με μεγάλη πλειοψηφία, "
        "μετά από πολύωρη συζήτηση. Ο δήμαρχος μίλησε για μια δύσκολη χρονιά για τον δήμο.\n\nΗ αντιπολίτευση καταψήφισε.",
        "\n\nΑκολουθήστε μας στο Google News και μάθετε πρώτοι όλες τις ειδήσεις", 1),
    "fr_subscribe": (SURVIVORS["fr_quote_on_facebook"],
                     "\n\nAbonnez-vous à notre chaîne WhatsApp pour suivre l'info en temps réel.", 1),
    "no_follow": ("Kommunestyret vedtok budsjettet for neste år etter en lang debatt tirsdag kveld. Opposisjonen "
                  "stemte imot og varsler nye forslag i vår. Ordføreren er fornøyd med resultatet.\n\nVedtaket gjelder fra januar.",
                  "\n\nFølg oss på Facebook og Instagram", 1),
}


@pytest.mark.parametrize("name", sorted(CALL_TAILS))
def test_closing_call_lines_go_and_the_article_stays_byte_for_byte(name):
    article, tail, n = CALL_TAILS[name]
    assert strip_closing_tail(article + tail, keep_min_chars=KEEP) == (article, n)


def test_at_most_three_call_lines_go():
    line = "\n\nFollow us on Telegram"
    out, removed = strip_closing_tail(IT_ARTICLE + line * 4, keep_min_chars=KEEP)
    assert out == IT_ARTICLE + line and removed == 3


def test_only_the_end_is_cut_a_call_line_inside_the_article_stays():
    text = IT_ARTICLE + "\n\nSeguici su Telegram\n\nIl sindaco ha detto che la decisione verrà rispettata."
    assert strip_closing_tail(text, keep_min_chars=KEEP) == (text, 0)


def test_a_call_line_before_a_consent_panel_goes_with_it():
    out, removed = strip_closing_tail(DA_ARTICLE + "\n\nFølg os på Facebook\n" + DA_PANEL, keep_min_chars=KEEP)
    assert out == DA_ARTICLE and removed == len(DA_PANEL.splitlines()) + 1


# --------------------------------------------------------------------------------- at the door
def _store(monkeypatch, text: str):
    """The real ``store_fetched`` door with extraction and the store stubbed out (offline)."""
    from src.ingest import pipeline
    from src.ingest.extract import ExtractedDoc

    doc = ExtractedDoc(title="T", text=text, published_at=None, language="da", author=None, canonical_url=None)
    monkeypatch.setattr(pipeline, "extract_article", lambda html, url=None: doc)
    monkeypatch.setattr(pipeline, "_exists", lambda *a, **k: False)
    staged: list = []
    batch = SimpleNamespace(has_hash=lambda h: False, stage=lambda *a, **k: staged.append(a))
    url = "https://example.org/nyheder/2026/12/06/blaest-over-broen-1234"
    fetched = SimpleNamespace(content="<html></html>", final_url=url, requested_url=url, server_ip=None,
                              server_ip_reason=None, fetched_at=None)
    out = pipeline.store_fetched(None, SimpleNamespace(id=1, domain="example.org", language="da"), fetched,
                                 batch=batch)
    return out, staged


def test_the_door_stores_the_article_without_its_tail_and_hashes_what_it_stores(monkeypatch):
    out, staged = _store(monkeypatch, DA_ARTICLE + "\n\nFølg os på Facebook\n" + DA_PANEL)
    assert out.result is IngestResult.STAGED and staged
    _fetched, doc, _canonical, content_hash = staged[0]
    assert doc.text == DA_ARTICLE
    assert content_hash == generate_content_hash(DA_ARTICLE)


def test_the_door_leaves_the_tail_with_the_non_article_switch_off(monkeypatch):
    monkeypatch.setenv("OO_SKIP_NON_ARTICLES", "0")
    text = DA_ARTICLE + "\n\nFølg os på Facebook\n" + DA_PANEL
    out, staged = _store(monkeypatch, text)
    assert out.result is IngestResult.STAGED and staged[0][1].text == text
