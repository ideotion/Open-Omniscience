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

# The independent read's probes (row 815 FIX FIRST): each was cut by the first version and must keep every byte.
_LEAD = ("The city council met on Tuesday to discuss the new budget for the coming year. "
         "Members argued for hours about road repairs and school funding before a final vote.\n\n"
         "The mayor said the plan would be revised in the spring after public hearings.\n\n")
PROBE_TAILS = {
    "newsletter_launch": "The paper launched its first newsletter this week.\n\n"
                         "Subscribe to the new newsletter at the paper's website, the editor urged readers.",
    "newsletter_launch_said": "Subscribe to the Morning Brief newsletter, the company said in its announcement on Monday, "
                              "adding it would be free for a year.",
    "quoted_telegram_call": "\"Join our Telegram channel and stand with us,\" the protest leader told the crowd.",
    "telegram_call_reported": "Join our Telegram channel, the group wrote in a statement read by thousands.",
    "ru_quoted_call": "«Подписывайтесь на наш канал», — призвал он сторонников.",
    # Arguably furniture, but no channel is named specifically: kept (precision first).
    "app_store_links": "Get our top picks below.\nGet our app for iPhone\nGet our app for Android",
    "launch_event_email": "Join us at the launch event on 12 May; register by email at the address on the company site.",
    "recall_email_alerts": "Stay informed about product recalls by signing up for email alerts from the agency.",
    "app_policy_lines": "The new rules take effect next month.\nFollow our live channel coverage\nJoin our app community\n"
                        "Subscribe to updates on the app",
    "es_panama_canal": "Sigue a la espera el canal de Panamá tras la sequía.",
    "es_tv_channel": "Recibe el canal de televisión la licencia por cinco años más, según el regulador.",
    "pt_channel_crossing": "Acompanhe o canal da Mancha: a travessia de migrantes continua a crescer, diz o governo.",
    "it_suez": "Segui il canale di Suez: il traffico è calato del 40 per cento nel 2024.",
    "pt_follow_the_money": "Siga o dinheiro: o canal de financiamento da campanha foi revelado pela polícia.",
    "fr_town_app": "Téléchargez l'app de la mairie pour signaler un problème.",
    "union_email_campaign": "Join us in the email campaign, the union leader told members on Friday.",
    "discussion_threads": "Join our threads of discussion below.",
    "de_channel_said": "Abonnieren Sie den Kanal, sagte er.",
    "cookie_types_and_quoted_buttons": (
        "Regulators said the new cookie rules would apply to all websites from January.\n"
        "Sites must ask for consent before setting any non-essential cookie.\n"
        "The guidance lists four types:\n"
        "Necessary cookies\nPreference cookies\nStatistics cookies\nMarketing cookies\n"
        "\"Accept all\" buttons must sit next to \"Reject all\", the regulator said.\n"),
    "cookie_types_then_consent_accept_all": (
        "Regulators said the new cookie rules would apply to all websites from January.\n"
        "The guidance lists the types:\n"
        "Necessary cookies\nPreference cookies\nStatistics cookies\nMarketing cookies\n"
        "Consent\nAccept all\n"),
    "cookie_explainer_short_subheads": (
        "Regulators said the new cookie rules would apply to all websites from January.\n"
        "What the categories mean\nNecessary cookies\nThese keep the site working\nStatistics cookies\n"
        "They count visits\nMarketing cookies\nThey follow you\nYour consent\nYou can withdraw it any time\n"),
}
SURVIVORS.update({f"probe_{k}": _LEAD + v for k, v in PROBE_TAILS.items()})
SURVIVORS["cookie_sentences_with_a_quoted_button"] = (
    "The data protection authority fined three news sites on Thursday over the way they ask readers for permission.\n\n"
    + "\n\n".join([
        "Necessary cookies were set before any choice was made, the authority found.",
        "On two sites the button reading \"Accept all\" was twice the size of the one reading \"Reject all\".",
        "Marketing cookies from partners were stored for up to two years.",
        "Statistics cookies were sent to a provider outside the union without notice.",
        "Preference cookies are allowed without consent, the authority said.",
        "The sites have a month to change how they set cookies.",
        "One publisher said it would appeal the cookie decision.",
        "Readers can delete stored cookies in their browser settings.",
    ]) + "\n"
)
SURVIVORS["eu_cookie_policy_article"] = (
    "Brussels has argued about online tracking for most of the last decade, with little to show for it so far.\n\n"
    "Officials say this time will be different, because the large platforms have agreed to the main points.\n\n"
    "The European Commission published its digital package on Wednesday, after two years of talks "
    "with member states and industry groups about how websites should treat their visitors.\n\n" + "\n\n".join([
        "Under the proposal, websites would have to remember a visitor's cookie choice for at least six months, "
        "instead of asking again on every visit as many do today.",
        "Why 'accept all' became the default",
        "Consumer groups say most people click the first button they see, and that the cookie banners were "
        "designed that way by the industry itself.",
        "The commission wants browsers to send a consent signal automatically, so that a person who refuses "
        "tracking once never sees a cookie banner again.",
        "Publishers warned that advertising revenue depends on cookie consent, and that a browser signal would "
        "cut their income by a third.",
        "What changes for readers",
        "Readers would see fewer banners, and a refusal would carry the same weight as an acceptance under the "
        "consent rules.",
        "The cookie rules still need the approval of parliament, which is expected to vote next spring.",
        "A spokesperson for the publishers' association said it would study the text before commenting on the "
        "consent proposals.",
    ]) + "\n"
)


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
    "Cookie-indstillinger",
    "Nødvendige cookies", "Funktionelle cookies", "Statistik-cookies", "Marketing-cookies",
    "Acceptér alleAcceptér nødvendigeTilpas cookies",
    "Navn", "Udbyder", "__cf_bm", "partner.example", "consent_state", "eksempel.example",
])


def test_a_consent_panel_after_the_article_goes():
    out, removed = strip_closing_tail(DA_ARTICLE + "\n\n" + DA_PANEL, keep_min_chars=KEEP)
    assert out == DA_ARTICLE
    assert removed == len(DA_PANEL.splitlines())


def test_a_panel_ending_in_a_table_column_goes_without_a_button():
    panel = DA_PANEL.replace("Acceptér alleAcceptér nødvendigeTilpas cookies\n", "")
    assert strip_closing_tail(DA_ARTICLE + "\n" + panel, keep_min_chars=KEEP) == (DA_ARTICLE, 11)


NL_ARTICLE = (
    "De gemeenteraad heeft dinsdagavond ingestemd met de bouw van een nieuwe sporthal aan de rand van "
    "de stad. De bouw begint volgend voorjaar en duurt ongeveer anderhalf jaar.\n\n"
    "De oppositie vond het plan te duur."
)
NL_SENTENCE_PANEL = "\n".join([
    "We onderscheiden volgende types cookies:",
    "Strikt noodzakelijke cookies:",
    "Deze cookies zijn nodig voor de werking van de website.",
    "» Functionele cookies:",
    "Deze cookies onthouden je voorkeuren.",
    "» Analytische cookies:",
    "Met deze cookies tellen we bezoeken.",
    "Naam", "Duur", "_ga", "1 jaar", "_fbp", "3 maanden",
    "Alles accepteren",
])


def test_a_panel_of_cookie_sentences_with_a_button_line_goes():
    out, removed = strip_closing_tail(NL_ARTICLE + "\n" + NL_SENTENCE_PANEL, keep_min_chars=KEEP)
    assert out == NL_ARTICLE and removed == 14


def test_the_same_panel_without_a_button_or_table_line_stays():
    text = NL_ARTICLE + "\n" + NL_SENTENCE_PANEL.rsplit("\n", 1)[0]
    assert strip_closing_tail(text, keep_min_chars=KEEP) == (text, 0)


def test_a_non_cookie_sentence_ends_the_block():
    panel = NL_SENTENCE_PANEL.replace("Deze cookies onthouden je voorkeuren.", "De website wordt elke week bijgewerkt.")
    text = NL_ARTICLE + "\n" + panel
    assert strip_closing_tail(text, keep_min_chars=KEEP) == (text, 0)


def test_a_button_word_inside_other_text_is_not_a_button():
    panel = DA_PANEL.replace("Acceptér alleAcceptér nødvendigeTilpas cookies", "Acceptér alle hvis du vil").replace(
        "Udbyder\n", "")
    text = DA_ARTICLE + "\n" + panel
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
                      "\n\nSubscribe to our newsletter for the day's top stories.", 1),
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
def _store(monkeypatch, text: str, url: str = "https://example.org/nyheder/2026/12/06/blaest-over-broen-1234"):
    """The real ``store_fetched`` door with extraction and the store stubbed out (offline)."""
    from src.ingest import pipeline
    from src.ingest.extract import ExtractedDoc

    doc = ExtractedDoc(title="T", text=text, published_at=None, language="da", author=None, canonical_url=None)
    monkeypatch.setattr(pipeline, "extract_article", lambda html, url=None: doc)
    monkeypatch.setattr(pipeline, "_exists", lambda *a, **k: False)
    staged: list = []
    batch = SimpleNamespace(has_hash=lambda h: False, stage=lambda *a, **k: staged.append(a))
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


def test_the_door_switch_of_its_own_turns_only_the_trim_off(monkeypatch):
    monkeypatch.setenv("OO_TRIM_CLOSING_TAIL", "0")
    text = DA_ARTICLE + "\n\nFølg os på Facebook\n" + DA_PANEL
    out, staged = _store(monkeypatch, text)
    assert out.result is IngestResult.STAGED and staged[0][1].text == text


def test_the_door_judges_the_body_before_the_trim(monkeypatch):
    """A brief of 70-99 words with a panel after it, at a section-shaped URL: the verdict sees the extracted body (over
    100 words with the panel), so the brief is stored, and the stored text is the trimmed brief."""
    from src.ingest.non_article import effective_word_count

    brief = " ".join(["Vejdirektoratet lukker motorvejen ved broen i nat på grund af kraftig blæst."] * 7)
    brief += "\n\nForbuddet ventes ophævet i morgen tidlig, oplyser politiet."
    panel = DA_PANEL + "\n" + "\n".join(["Udløb", "1 år", "Type", "HTTP Cookie", "Session", "Formål"])
    assert 70 <= effective_word_count(brief) < 100 <= effective_word_count(brief + "\n" + panel)
    out, staged = _store(monkeypatch, brief + "\n" + panel, url="https://example.org/news/")
    assert out.result is IngestResult.STAGED and staged, out
    assert staged[0][1].text == brief
