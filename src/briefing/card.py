"""
The Card — the single unit of surfaced intelligence in the Home briefing.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A card is **one measurable signal + the evidence links + a caveat**, pre-sorted
into an editorial bucket. A card *surfaces a signal; it never renders a verdict*
(no "biased", no "propaganda", no "true/fake", no "trust score"). This is the
GUI spine of 0.06: every later capability appears as one more card in the *same*
feed, so it is seen the day it ships.

Honesty guard (in code, not just docs)
---------------------------------------
FUTURE_DEVELOPMENTS §6 forbids a single automated trust/quality score. That ban is
enforced here mechanically: :func:`assert_no_score_fields` rejects any dataclass
field whose name implies a composite quality/trust score, and a test asserts it
holds for :class:`Card`. The numeric ``signal`` a card carries is a *single measured
quantity with a stated method* (e.g. a growth ratio, a Gini value) — never a
blended score over incommensurable dimensions.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from src.signals.near_dup import NEAR_DUP_METHOD

# Editorial buckets a card can be sorted into. The triad behind them
# (convergence → overtold, divergence → investigate/debunk, absence → undertold)
# is the engine; these are its surfaced labels. Order = display order on Home.
BUCKETS: tuple[str, ...] = (
    "rising",  # something is moving / new
    "overtold",  # sources agree too fast / too uniformly (echo, synchrony)
    "undertold",  # something moved but little/nobody covered it
    "investigate",  # sources or data disagree — a question to dig into
    "debunk",  # same event framed in opposing ways — a claim to check
    "watch",  # a change worth keeping an eye on (e.g. a reshaped record)
    "context",  # background / self-audit / standing facts
    "trust",  # data-integrity / hygiene signals about the corpus itself
)

BUCKET_LABELS: dict[str, str] = {
    "rising": "Rising now",
    "overtold": "Overtold",
    "undertold": "Undertold",
    "investigate": "Worth investigating",
    "debunk": "Check the framing",
    "watch": "Keep watching",
    "context": "Context",
    "trust": "Data integrity",
}

# Field-name fragments that would imply a composite quality/trust score. Banned on
# Card (and intended for Source profiles too) — see §6 "B is forbidden".
_BANNED_FIELD_FRAGMENTS: tuple[str, ...] = (
    "trust_score",
    "credibility",
    "quality_score",
    "veracity",
    "reliability_score",
    "bias_score",
    "verdict",
)
# Bare "score"/"rating"/"rank" are banned as *standalone* field names; we keep the
# check name-based so a legitimate measured quantity can still live in ``signal``.
# "confidence"/"probability"/"likelihood" join the same bare-word set: an unstated-
# method single number under one of these names reads as a measured trust level to a
# journalist reading a card at a glance, which is exactly the fabricated-certainty
# shape §6 bans -- dressed in more academic language than "score" but carrying the
# same risk. This does not reach the (legitimate, categorical, method-stated)
# "confidence" tiers other modules emit outside a Card -- the ban is scoped to
# Card.signal/Card.trigger by construction, since that is all this function ever
# walks.
_BANNED_FIELD_NAMES: frozenset[str] = frozenset(
    {"score", "rating", "rank", "trust", "confidence", "probability", "likelihood"}
)


#: The card types built on near-identical text (``src.signals.near_dup``).
NEAR_IDENTICAL_CARD_TYPES: frozenset[str] = frozenset({
    "echo_chamber", "lonely_signal", "model_legislation", "story_lineage", "recycled_claim", "copypasta",
    "disputed_chronology",
})
#: Said beside a STORED card (a pinned draft item, a saved bulletin edition) made before the method was corrected. The
#: stored text is the person's record: it is kept as it was saved and marked, never rewritten.
EARLIER_NEAR_IDENTICAL_CARD = (
    "Built with the earlier near-identical text method, which could join articles that share only a passage and miss real "
    "copies. The text is kept as it was saved: check the sources."
)
EARLIER_SHARED_HOST = "The host it names as shared was one source's own website."


def earlier_method_notes(card_type: object, card: dict) -> list[str]:
    """What to say beside a stored card that the earlier near-identical method made; empty for every other card.

    A card records its method since the correction (``Card.near_identical_method``), so one of these types without it is
    older. Both notes are whole fixed sentences, translated by exact key. A stored file can hold any JSON: whatever is
    not such a card gets no note, and never an error."""
    if not isinstance(card, dict) or not isinstance(card_type, str) or card_type not in NEAR_IDENTICAL_CARD_TYPES:
        return []
    if card.get("near_identical_method"):
        return []
    named_host = card_type == "echo_chamber" and "sharing host" in str(card.get("summary") or "")
    return [EARLIER_NEAR_IDENTICAL_CARD, *([EARLIER_SHARED_HOST] if named_host else [])]


class CardSchemaError(TypeError):
    """Raised when a dataclass declares a field that implies a forbidden score."""


# --------------------------------------------------------------------------- #
#  Keyed text frames (click-through re-walk L-1/L-2/N-8, 2026-09-27)
#
#  ``title_i18n`` made five producers' TITLES translatable; everything else a Lead
#  says -- its summary, its method and, above all, its CAVEAT -- was English prose
#  with the data welded in, so no locale key could ever match it. A frame is the
#  same idea generalised: a fixed keyable TEMPLATE with ``{named}`` holes, plus the
#  language-neutral DATA that fills them. The UI renders ``OOI18N.tf(t, v)`` per
#  frame and joins the sentences with a space; the English field beside it stays
#  the fallback, and is BUILT from the frames so the two cannot drift apart.
#
#  A frame is ``{"t": template, "v": {name: scalar}}`` plus two optional lists:
#  ``tr`` names vars whose VALUE is itself a keyed word (a tone label, a severity
#  tier) and ``md`` names vars holding a ``MM-DD`` month-day the UI writes in its
#  own language. Numbers travel as numbers (the UI formats them); a value that must
#  keep its exact spelling (a signed delta, a p-value, a year) travels as a string.
# --------------------------------------------------------------------------- #
I18N_FIELDS: frozenset[str] = frozenset({"title", "summary", "method", "caveat"})

_MONTHS_EN = (
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
)

# A NUMBER inside a method or caveat sentence. Those sentences are technical and
# constant except for their parameters (a threshold, a window, a cap), so the numbers
# become the frame's data and the words become one key. Digits glued to a word
# ("B_top", "v2") are not parameters and stay in the template.
_NUM_RE = re.compile(r"(?<![\w.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


def frame(template: str, *, tr: Any = (), md: Any = (), **variables: Any) -> dict:
    """One keyed sentence: ``template`` with ``{name}`` holes, and the data that fills them.

    ``tr`` and ``md`` are sequences of VAR NAMES. They are typed ``Any`` only because a
    caller spreading its data (``**facts``) could in principle supply a key of either
    name, which a precise annotation would make mypy flag at every such call site."""
    out: dict = {"t": template, "v": dict(variables)}
    if tr:
        out["tr"] = list(tr)
    if md:
        out["md"] = list(md)
    return out


def _en_value(fr: dict, name: str) -> str | None:
    value = (fr.get("v") or {}).get(name)
    if value is None:
        return None
    if name in (fr.get("md") or ()):
        try:
            month, day = (int(x) for x in str(value).split("-"))
            return f"{_MONTHS_EN[month - 1]} {day}"
        except (ValueError, IndexError):
            return str(value)
    return str(value)


def frames_text(frames: list[dict]) -> str:
    """The English sentence(s) a list of frames renders to -- what the plain field holds.

    A hole with no value is left verbatim, the same rule as the UI's ``tf``: a
    mismatch between a template and its data stays visible instead of vanishing."""
    parts = []
    for fr in frames or []:

        def _fill(m: re.Match[str], fr: dict = fr) -> str:
            value = _en_value(fr, m.group(1))
            return value if value is not None else m.group(0)

        text = re.sub(r"\{(\w+)\}", _fill, fr["t"])
        if text:
            parts.append(text)
    return " ".join(parts)


def numeric_frames(text: str) -> list[dict]:
    """A method/caveat sentence as ONE frame whose numbers are data.

    Numbers keep their exact spelling (strings), so the English rebuilds byte for byte
    and a tuned threshold never breaks the key. Empty text gives no frame, and so does
    text with a literal brace, which a template would read as a hole: that field keeps
    its plain English (the UI then looks the whole sentence up as a key)."""
    if not text or "{" in text or "}" in text:
        return []
    variables: dict[str, str] = {}

    def _hole(m: re.Match[str]) -> str:
        name = f"v{len(variables) + 1}"
        variables[name] = m.group(0)
        return "{" + name + "}"

    return [frame(_NUM_RE.sub(_hole, text), **variables)]


def _validate_frame(where: str, fr: object) -> None:
    if not isinstance(fr, dict) or not isinstance(fr.get("t"), str):
        raise CardSchemaError(f"{where} must be a frame {{'t': str, 'v': dict}}")
    variables = fr.get("v") or {}
    if not isinstance(variables, dict):
        raise CardSchemaError(f"{where}['v'] must be a dict")
    for k, v in variables.items():
        if v is not None and not isinstance(v, (str, int, float, bool)):
            raise CardSchemaError(f"{where}['v'][{k!r}] must be a JSON scalar (got {type(v).__name__})")
    missing = set(re.findall(r"\{(\w+)\}", fr["t"])) - set(variables)
    if missing:
        raise CardSchemaError(f"{where} has placeholders with no matching vars: {sorted(missing)}")
    for extra in ("tr", "md"):
        names = fr.get(extra) or []
        if not isinstance(names, list) or set(names) - set(variables):
            raise CardSchemaError(f"{where}[{extra!r}] must list names of its own vars")


def _is_banned_name(name: str) -> bool:
    low = name.lower()
    return low in _BANNED_FIELD_NAMES or any(frag in low for frag in _BANNED_FIELD_FRAGMENTS)


def assert_no_score_fields(cls: type) -> None:
    """Fail loudly if ``cls`` declares any composite-score field (§6 honesty guard).

    Called at import time on :class:`Card`; also reusable for the future Source
    profile so the ban is enforced everywhere a contributor might add one by reflex.

    NOTE ON REACH: this checks DECLARED field names only. It cannot see what a
    producer puts INSIDE ``signal`` at runtime -- that is
    :func:`assert_no_score_keys`, called from ``Card.__post_init__``. The pair is
    what makes "no composite scores" a property of the object rather than a
    convention plus a scatter of per-module test walkers.
    """
    for f in dataclasses.fields(cls):
        if _is_banned_name(f.name):
            raise CardSchemaError(
                f"{cls.__name__}.{f.name}: a composite trust/quality 'score' field is "
                f"forbidden (FUTURE_DEVELOPMENTS §6 — B is banned in code, not just prose). "
                f"Surface a single measured quantity in `signal` with its method instead."
            )


def assert_no_score_keys(payload: object, *, where: str) -> None:
    """Fail loudly if a nested mapping KEY implies a composite score.

    ``signal`` is a free-form dict, so until this existed the ban was enforced on
    the container's name and never on its contents: ``signal={"trust_score": 0.87}``
    passed the declared-field check and reached the user. The docstring above said
    "fail loudly if cls declares any composite-score field", which was true and
    much narrower than "honesty by construction" implies.

    Deliberately KEY-based, matching the sibling check: a legitimate measured
    quantity still lives in ``signal`` under its own name (``metric``/``value``),
    and the values are never inspected. Measured against every producer before
    landing: 108 distinct signal keys ship today and none is rejected here, so
    this tightens the guarantee without narrowing what producers may say.
    """
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(key, str) and _is_banned_name(key):
                raise CardSchemaError(
                    f"{where}[{key!r}]: a composite trust/quality 'score' key is forbidden "
                    f"(FUTURE_DEVELOPMENTS §6). Name the measured quantity and state its "
                    f"method instead — a blend presented as a measurement is the one thing "
                    f"this schema exists to prevent."
                )
            assert_no_score_keys(value, where=f"{where}[{key!r}]")
    elif isinstance(payload, (list, tuple)):
        for i, item in enumerate(payload):
            assert_no_score_keys(item, where=f"{where}[{i}]")


@dataclass
class Card:
    """One surfaced signal for the Home briefing.

    Fields:
      * ``type``    — card-type id (stable across runs, e.g. ``"rising"``).
      * ``title``   — short headline of the signal.
      * ``summary`` — one honest sentence a journalist can read at a glance.
      * ``bucket``  — one of :data:`BUCKETS`.
      * ``signal``  — the measured quantity/quantities (``{metric, value, ...}``);
                      a *single* measurement with a method, never a blended score.
      * ``method``  — how the number was computed (always present).
      * ``caveat``  — what it does *not* mean / its limits (always present).
      * ``evidence``— links back to the corpus (``[{title, url, source, ...}]``).
      * ``n``       — sample size behind the signal, when defined.
      * ``key``     — a within-type identity (e.g. the keyword) used to build ``id``.
      * ``id``      — stable id for pin/dismiss (hash of type+key).
      * ``dismissible`` — whether the user can dismiss it (default True).
      * ``recipe``  — optional one-click investigation (0.0.8 WP8 / RM-20):
                      ``{"view": "<recipe-id>", "params": {...}}``, rendered by
                      the Home UI as an "Open investigation" button that opens
                      ``/investigate`` in a NEW browser tab, pre-filled. A recipe
                      carries *parameters the user could have typed themselves* —
                      never embedded conclusions, never score-shaped keys
                      (enforced in ``__post_init__``).
      * ``trigger`` — optional "Why am I seeing this?" audit trail (evidence-
                      tiered cards, maintainer-ruled 2026-06-10):
                      ``{"plain": str, "math": [{"label": str, "value": str}]}``;
                      a row may add ``"hint"``, a constant sentence shown as
                      the label's hover (row 1248).
                      ``plain`` is ONE constant plain-language sentence per card
                      type (no jargon, no embedded data — so the i18n engine can
                      translate it exactly); each ``math`` row is a constant
                      ``label`` (translated the same way) plus a ``value`` of
                      numbers/symbols only (language-neutral). The exact
                      arithmetic that fired the card, reproducible by hand.
    """

    type: str
    title: str
    summary: str
    bucket: str
    method: str
    caveat: str
    # Optional TRANSLATABLE title (S4.5): a fixed keyable TEMPLATE with {named}
    # placeholders whose values are language-neutral DATA (the keyword term, a count,
    # a place) left untranslated. The English ``title`` above stays the fallback (a
    # card without ``title_i18n``, or a browser without OOI18N.tf, shows it), so this
    # is purely additive. The frame translates ×12, the data does not — the same rule
    # that lets ``trigger.plain`` translate. Both are validated in ``__post_init__``.
    title_i18n: str = ""
    title_vars: dict = field(default_factory=dict)
    # Keyed text frames for the other fields (see ``frame`` above):
    # ``{"title"|"summary"|"method"|"caveat": [frame, ...]}``. A producer frames its
    # title and summary itself, because only it knows which words are data; a
    # method or caveat it leaves unframed is framed here from its numbers. The
    # plain fields stay the English fallback, so an older card still reads.
    i18n: dict = field(default_factory=dict)
    signal: dict = field(default_factory=dict)
    evidence: list[dict] = field(default_factory=list)
    # The FULL article set the card is built from (set-based cards only — convergence,
    # echo-chamber). The UI seeds the analysis window with this exact set so the
    # corpus IS the articles the card identified (maintainer-ruled 2026-06-16), not a
    # re-run search that only approximates a set-based selection. Empty for cards whose
    # selection is a keyword/topic (the query reproduces those) or a whole-corpus
    # distribution (e.g. reading-diet). A list of ids, never a score.
    article_ids: list[int] = field(default_factory=list)
    n: int | None = None
    key: str = ""
    id: str = ""
    created_at: str = ""
    dismissible: bool = True
    recipe: dict | None = None
    trigger: dict | None = None
    # WHICH PRODUCER MADE THIS CARD. Set by the registry as it collects, never by a
    # producer -- a card cannot know its own registration name, and asking each one
    # to repeat it is a second place for the two to disagree. It exists so a document
    # can say per card whether that card's figures were anchored to a period or
    # computed against now: a section-wide verdict is true of only part of a mixed
    # section, which is the honesty problem the Bulletin's card section states about
    # itself. Empty for a card built outside the registry (a test, a direct call).
    produced_by: str = ""
    # How near-identical text was found, for the card types built on it (set below, never by a producer). It is what
    # tells a stored copy of a card made before the method was corrected from one made since.
    near_identical_method: str = ""

    def __post_init__(self) -> None:
        if self.type in NEAR_IDENTICAL_CARD_TYPES and not self.near_identical_method:
            self.near_identical_method = NEAR_DUP_METHOD
        if self.bucket not in BUCKETS:
            raise ValueError(f"unknown bucket {self.bucket!r}; use one of {BUCKETS}")
        # The runtime half of the no-score ban. assert_no_score_fields (import time)
        # covers the DECLARED fields; these are the free-form payloads a producer
        # fills, which is where a blended number would actually arrive.
        assert_no_score_keys(self.signal, where="signal")
        assert_no_score_keys(self.trigger, where="trigger")
        if self.recipe is not None:
            self._validate_recipe(self.recipe)
        if self.title_i18n:
            self._validate_title_i18n(self.title_i18n, self.title_vars)
        self._frame_text_fields()
        if not self.created_at:
            self.created_at = datetime.now(UTC).isoformat()
        if not self.id:
            basis = f"{self.type}|{self.key or self.title}".encode()
            self.id = hashlib.sha256(basis).hexdigest()[:16]

    def _frame_text_fields(self) -> None:
        """Validate the producer's frames and frame the method/caveat it left plain."""
        if not isinstance(self.i18n, dict) or set(self.i18n) - I18N_FIELDS:
            raise CardSchemaError(f"i18n must map some of {sorted(I18N_FIELDS)} to frames")
        for name in ("method", "caveat"):
            if name not in self.i18n and getattr(self, name):
                self.i18n[name] = numeric_frames(getattr(self, name))
        for name, frames in self.i18n.items():
            if not isinstance(frames, list):
                raise CardSchemaError(f"i18n[{name!r}] must be a list of frames")
            for i, fr in enumerate(frames):
                _validate_frame(f"i18n[{name!r}][{i}]", fr)

    @staticmethod
    def _validate_title_i18n(template: str, variables: dict) -> None:
        """A translatable title is a fixed TEMPLATE + language-neutral scalar VARS.

        Every ``{name}`` placeholder in the template MUST have a matching var (else the
        UI would render a literal ``{name}`` — a broken frame, never acceptable), and
        every var value must be a JSON scalar (the data the frame carries; a dict/list
        could smuggle structure the translator can't see). Fails loudly — the same
        honesty-by-construction bar as ``_validate_recipe``."""
        if not isinstance(template, str):
            raise CardSchemaError("title_i18n must be a string template")
        if not isinstance(variables, dict):
            raise CardSchemaError("title_vars must be a dict")
        for k, v in variables.items():
            if v is not None and not isinstance(v, (str, int, float, bool)):
                raise CardSchemaError(
                    f"title_vars[{k!r}] must be a JSON scalar (got {type(v).__name__})"
                )
        placeholders = set(re.findall(r"\{(\w+)\}", template))
        missing = placeholders - set(variables)
        if missing:
            raise CardSchemaError(
                f"title_i18n template has placeholders with no matching title_vars: "
                f"{sorted(missing)}"
            )

    @staticmethod
    def _validate_recipe(recipe: dict) -> None:
        """A recipe is {view, params} with flat JSON-scalar params; the same
        no-composite-score ban as card fields applies to param names (a recipe
        parameterises a view the user could open themselves — it must never
        smuggle a conclusion)."""
        if "view" not in recipe or set(recipe.keys()) - {"view", "params"}:
            raise CardSchemaError("recipe must be {'view': str, 'params': dict}")
        if not isinstance(recipe["view"], str) or not recipe["view"]:
            raise CardSchemaError("recipe.view must be a non-empty string")
        params = recipe.get("params", {})
        if not isinstance(params, dict):
            raise CardSchemaError("recipe.params must be a dict")
        for k, v in params.items():
            name = str(k).lower()
            if name in _BANNED_FIELD_NAMES or any(
                frag in name for frag in _BANNED_FIELD_FRAGMENTS
            ):
                raise CardSchemaError(
                    f"recipe param {k!r}: score/verdict-shaped names are forbidden"
                )
            if v is not None and not isinstance(v, (str, int, float, bool)):
                raise CardSchemaError(
                    f"recipe param {k!r} must be a JSON scalar (got {type(v).__name__})"
                )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            # Optional translatable title (S4.5): the fixed template + its data vars.
            # The UI renders OOI18N.tf(title_i18n, title_vars) when present, else the
            # English ``title`` above (additive; absent for cards without one).
            "title_i18n": self.title_i18n,
            "title_vars": self.title_vars,
            # Keyed frames for title/summary/method/caveat; the UI renders these
            # and falls back to the English fields beside them.
            "i18n": self.i18n,
            "summary": self.summary,
            "bucket": self.bucket,
            "signal": self.signal,
            "method": self.method,
            "caveat": self.caveat,
            "evidence": self.evidence,
            # The full article set behind a set-based card (exact analysis-window
            # corpus). Empty for keyword/topic/whole-corpus cards. Never a score.
            "article_ids": self.article_ids,
            "n": self.n,
            # The within-type identity (often the keyword/term the card is about);
            # the UI uses it as a fallback seed when a card is clicked to open the
            # analysis window over the card's article selection. Never a score.
            "key": self.key,
            "created_at": self.created_at,
            "dismissible": self.dismissible,
            "recipe": self.recipe,
            "trigger": self.trigger,
            **({"near_identical_method": self.near_identical_method} if self.near_identical_method else {}),
        }


# Enforce the §6 ban the moment this module is imported — not only under test.
assert_no_score_fields(Card)
