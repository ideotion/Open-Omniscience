"""
Row 815: closing call lines ("Follow us on WhatsApp and Telegram", "Subscribe to our newsletter")
kept at the END of article bodies, seen on a share of bodies in the field diagnostics. The ingest
door now cuts them from NEW pages after its verdict and before the content hash
(``furniture.strip_closing_tail``). A cookie-panel rule was tried and left out (every rule narrow
enough to spare the articles below cut almost no field panel), so cookie panels stay as extracted.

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
# The delta read's probes (row 815, second FIX FIRST): each must keep every byte.
_INTRO = ("The regulator published new guidance on Tuesday about how websites must ask visitors before storing data. "
          "Officials said hundreds of complaints had been filed in the past year by readers across the country.\n\n")
PROBE3 = {
    "howto_cookies_click_accept_all": _INTRO + "Here is what the banner looks like on most sites.\nCookie banner layout\n"
    "Necessary cookies\nPreference cookies\nStatistics cookies\nMarketing cookies\nShow details\nCustomize\n"
    "Save settings\nDeny\nClick:\nAccept all\n",
    "howto_cookie_sentences_then_steps": _INTRO + "Most cookies are set the moment you open a page, the expert explained "
    "in the interview.\nTracking cookies follow you from site to site and build a profile of your interests.\n"
    "To stop them, follow these steps:\nOpen the menu\nGo to Settings\nChoose Privacy\nSelect Cookies\n"
    "Turn off third-party cookies\nClear stored data\nRestart the browser\nCheck the site again\nLook for the banner\n"
    "Avoid the button\nReject all\n",
    "law_table_cookie_durations": _INTRO + "The authority listed the cookies it found on the ministry's site:\n"
    "Cookie name\nProvider\nDuration\n_ga\nGoogle\n2 years\n_gid\nGoogle\n24 hours\n_fbp cookie\nMeta\n3 months\n"
    "session cookie\nministry\nsession\n",
    "translated_button_sentence": _INTRO + "Users in Germany see a different wording on the same cookie banner.\n"
    "The German cookie banner shows \"Alle akzeptieren\" where English pages show Accept all.\n"
    "Some cookie walls give no reject option at all.\nTracking\nAnalytics\nAds\nSocial\nVideo\nMaps\nFonts\nChat\n"
    "Forms\nAccept all / Reject all\n",
    "cookie_recipe_enjoy": _INTRO.replace("regulator", "bakery") + "Chocolate chip cookies\n200 g butter\n150 g sugar\n"
    "2 eggs\n300 g flour\n1 tsp baking soda\n200 g chocolate chips\npinch of salt\nBake the cookies for 12 minutes\n"
    "Let the cookies cool\nStore cookies in a tin\nEnjoy!\nAccept all\n",
    "museum_follow_instagram_quoted_slogan": _INTRO.replace("regulator", "museum") + "The campaign asks visitors to post "
    "photos of their favourite painting.\nIts slogan, printed on banners across the city, reads simply:\n"
    "Follow us on Instagram\n",
    "museum_follow_trailing_clause": _INTRO.replace("regulator", "museum") + "The museum's new campaign is plastered on "
    "every tram in the city this month.\nFollow us on Instagram and win a ticket, the posters promise.\n",
    "apps_list": _INTRO + "Which messaging apps encrypt by default? We compared the three most popular ones.\n"
    "Install one of these:\nWhatsApp\nTelegram\nSignal\n",
    "apps_join_our_list": _INTRO + "Readers asked how to reach the newsroom securely, so we set up three channels.\n"
    "Join our Signal group\nJoin our WhatsApp channel\nFollow us on Telegram\n",
    "cookie_article_end_provider": _INTRO + "Each cookie in a declaration has a name, a purpose and a provider.\n"
    "A cookie declaration lists every cookie, the expert said, and who sets it.\nThe fields are:\nName\nPurpose\n"
    "Expiry\nType\nCategory\nDomain\nPath\nSecure\nHttpOnly\nSameSite\nProvider\n",
    "accept_all_conditions_how_to": _INTRO + "When a cookie popup appears, you will usually see four choices.\n"
    "The cookie popup buttons, from left to right:\nSettings\nMore info\nNecessary only\nPartners\nPurposes\n"
    "Vendors\nLegitimate interest\nSave\nClose\nAccept all cookies\n",
}
SURVIVORS.update({f"probe3_{k}": v for k, v in PROBE3.items()})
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
DA_CALLS = "Følg os på Facebook og Instagram\nFølg os på TikTok"
DA_PANEL = "\n".join([
    "Cookie-indstillinger",
    "Nødvendige cookies", "Funktionelle cookies", "Statistik-cookies", "Marketing-cookies",
    "Acceptér alleAcceptér nødvendigeTilpas cookies",
    "Navn", "Udbyder", "__cf_bm", "partner.example", "consent_state", "eksempel.example",
])


def test_a_consent_panel_after_the_article_is_left_as_extracted():
    """The cookie-panel rule is not part of this change: a panel stays, and so does a call line above it."""
    text = DA_ARTICLE + "\n\nFølg os på Facebook\n" + DA_PANEL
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
    calls = "\n\nFollow us on Telegram\n\nFollow us on Facebook\n\nFollow us on Instagram"
    assert strip_closing_tail(IT_ARTICLE + calls, keep_min_chars=KEEP) == (IT_ARTICLE, 3)


def test_a_fourth_invitation_above_makes_it_a_list_the_article_gives_and_nothing_goes():
    text = IT_ARTICLE + "\n\nFollow us on Telegram" * 4
    assert strip_closing_tail(text, keep_min_chars=KEEP) == (text, 0)


def test_only_the_end_is_cut_a_call_line_inside_the_article_stays():
    text = IT_ARTICLE + "\n\nSeguici su Telegram\n\nIl sindaco ha detto che la decisione verrà rispettata."
    assert strip_closing_tail(text, keep_min_chars=KEEP) == (text, 0)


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
    out, staged = _store(monkeypatch, DA_ARTICLE + "\n\n" + DA_CALLS)
    assert out.result is IngestResult.STAGED and staged
    _fetched, doc, _canonical, content_hash = staged[0]
    assert doc.text == DA_ARTICLE
    assert content_hash == generate_content_hash(DA_ARTICLE)


def test_the_door_leaves_the_tail_with_the_non_article_switch_off(monkeypatch):
    monkeypatch.setenv("OO_SKIP_NON_ARTICLES", "0")
    text = DA_ARTICLE + "\n\n" + DA_CALLS
    out, staged = _store(monkeypatch, text)
    assert out.result is IngestResult.STAGED and staged[0][1].text == text


def test_the_door_switch_of_its_own_turns_only_the_trim_off(monkeypatch):
    monkeypatch.setenv("OO_TRIM_CLOSING_TAIL", "0")
    text = DA_ARTICLE + "\n\n" + DA_CALLS
    out, staged = _store(monkeypatch, text)
    assert out.result is IngestResult.STAGED and staged[0][1].text == text


def test_the_door_judges_the_body_before_the_trim(monkeypatch):
    """A brief of 70-99 words with call lines after it, at a section-shaped URL: the verdict sees the extracted body
    (100 words or more with the calls), so the brief is stored, and the stored text is the trimmed brief."""
    from src.ingest.non_article import effective_word_count

    brief = " ".join(["Vejdirektoratet lukker motorvejen ved broen i nat på grund af kraftig blæst."] * 7)
    brief += "\n\nForbuddet ventes ophævet i morgen tidlig, oplyser politiet."
    panel = DA_CALLS
    assert 70 <= effective_word_count(brief) < 100 <= effective_word_count(brief + "\n" + panel)
    out, staged = _store(monkeypatch, brief + "\n" + panel, url="https://example.org/news/")
    assert out.result is IngestResult.STAGED and staged, out
    assert staged[0][1].text == brief
