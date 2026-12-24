"""
Persisted safety settings — fetch mode + proxy (the same small-JSON pattern as the rest).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``fetch_mode`` chooses how the ethical fetcher behaves:

  * ``transparent`` (default) — identifying User-Agent, no proxy: honest, ethical broad
    collection (announces the bot, as a good crawler should).
  * ``protected`` — route through ``http_proxy`` (e.g. Tor at ``socks5h://127.0.0.1:9050``)
    and send a generic User-Agent, so investigating a powerful target need not announce the
    journalist from their real IP. The one exception is the Wikimedia hosts the app's Wikipedia,
    Wikidata and dump clients call, which still receive the tool's own User-Agent through the proxy
    because their API policy asks for it (R657; ``DESCRIPTIVE_AGENT_HOSTS`` in ``src.safety.fetcher``). Source protection is itself a journalistic duty; it is
    opt-in and never the silent default. Site names are looked up by the PROXY, never on
    this computer, whatever proxy address was typed (row 1327): ``socks5`` is used as
    ``socks5h`` and ``socks4`` as ``socks4a`` (the curl/PySocks spelling of "the proxy
    resolves"), and an http(s) proxy is handed names already. The stored address stays as it
    was typed; the page shows the one in use beside it (``proxies_in_use`` in
    ``src.safety.fetcher``). In transparent mode the proxy is not used.

Environment overrides (for ephemeral/headless use): ``OO_FETCH_MODE``, ``OO_HTTP_PROXY``,
``OO_HTTP_PROXIES`` (comma-separated pool, see ``http_proxies`` below).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field

from src.monitoring.secret_scrub import hold_proxy_secrets, record_text
from src.safety import proxy_address
from src.safety.file_lock import atomic_replace

_LOG = logging.getLogger(__name__)
SETTINGS_VERSION = "oo-safety-settings-1"
VALID_MODES = ("transparent", "protected")
# A neutral, common User-Agent for Protected mode (does not name this tool).
GENERIC_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"


class SafetySettingsError(ValueError):
    """Raised when a safety settings update carries an invalid value."""


class ProxyAddressError(SafetySettingsError):
    """The proxy address cannot be used. Its words are one of ``proxy_address.PROBLEMS``: fixed, a key of every locale file, and
    quoting nothing, so the answer carries them as they are."""


class _DamagedSettings(SafetySettingsError):
    """The stored settings are there and cannot be parsed (as against a store that could not be opened). A save that supplies the
    whole connection choice replaces them: choosing the connection again is the remedy, and the user's own action."""


@dataclass
class SafetySettings:
    fetch_mode: str = "transparent"
    http_proxy: str = ""  # e.g. socks5h://127.0.0.1:9050 (recommended) or http://127.0.0.1:8118
    # C10 (2026-07-24 throughput brief, §6b): an OPERATOR-RUN pool of SOCKS
    # endpoints (e.g. several independent Tor instances on different ports/
    # bridges), so raising collect_parallelism (C9) doesn't hit a single Tor
    # client's own circuit ceiling. TAKES PRECEDENCE over http_proxy when
    # non-empty (see make_fetcher). ALL-TOR OR REFUSED: every entry must be a
    # SOCKS proxy -- save_settings refuses the WHOLE update if even one
    # entry is not SOCKS (never a silent per-host downgrade). The app never
    # spawns these processes; the operator runs and trusts them.
    http_proxies: list[str] = field(default_factory=list)
    # The ONE external-service call in the app (audit finding ETH-02 / RM-03):
    # topic discovery sends the user's query to DuckDuckGo. OFF by default --
    # an at-risk operator must opt in knowingly; the UI states plainly that the
    # query leaves the machine. RSS discovery of operator-added sources is NOT
    # affected (it fetches those sites via the EthicalFetcher, no third party).
    discovery_external_enabled: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def is_protected(self) -> bool:
        return self.fetch_mode == "protected"

    #: True on the settings :func:`load_settings` makes when the stored choice could not be READ (locked, keyed to another
    #: passphrase, damaged). Not a field, so it is in no saved or served dict. Such settings are protected with no proxy, which
    #: no fetcher or session turns into a direct connection (``TransportUnavailable`` / a transport refusal): offline, as the app
    #: starts (R117), until the store reads again.
    read_failed = False
    #: R769: the stored choice could not be read (even when an environment proxy keeps the transport usable): a running download stops.
    store_unreadable = False

    #: True when the stored choice could not be READ and the environment names no mode (R766): the mode is then UNKNOWN. It
    #: is refused as protected all the same, but a refusal says the settings could not be read, never "Protected mode is on".
    #: ``read_failed`` alone misses the case where the environment names a proxy: the store is just as unreadable then.
    mode_unknown = False


# The ``app_state`` kv key this preference blob lives under (DB-reliability D1).
_KV_KEY = "settings.safety"


def _path():
    from src.paths import data_dir

    return data_dir() / "safety_settings.json"


def _use_kv() -> bool:
    """Use the encrypted ``app_state`` store at the DEFAULT location; honour a redirected
    ``_path`` (test isolation) as JSON instead. See app_settings._use_kv."""
    from src.paths import data_dir

    return _path() == data_dir() / "safety_settings.json"


def _read_json_file() -> dict | None:
    """The legacy ``safety_settings.json``: ``None`` when there is no file. A file that is there and cannot be read, or is not a
    JSON object, raises ``KvReadError`` (the class only): it is the user's saved choice, damaged, and reading it as the defaults
    would be the direct connection."""
    from src.config.kv_store import KvReadError

    path = _path()
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text("utf-8"))
    except Exception as exc:  # noqa: BLE001 - failed closed, by class
        _LOG.warning("safety_settings.json unreadable (%s); the transport stays closed", type(exc).__name__)
        raise KvReadError(type(exc).__name__, damaged=isinstance(exc, ValueError)) from None
    if not isinstance(raw, dict):
        _LOG.warning("safety_settings.json is not an object; the transport stays closed")
        raise KvReadError("NotAnObject", damaged=True)
    return raw


def _read_raw() -> dict | None:
    """Safety prefs source of truth: the encrypted ``app_state`` row (D1), falling back
    to (and one-time migrating) the legacy ``safety_settings.json`` file."""
    if not _use_kv():
        return _read_json_file()
    from src.config.kv_store import kv_get_json_checked, kv_set_json

    raw = kv_get_json_checked(_KV_KEY)  # raises KvReadError on a failed read: that is not "no settings"
    if raw is not None:
        return raw
    raw = _read_json_file()
    if raw is None:
        return None
    try:
        kv_set_json(_KV_KEY, raw)
    except Exception as exc:  # noqa: BLE001 - migration is best-effort; retried next load
        _LOG.debug("safety_settings migration into app_state deferred (%s)", type(exc).__name__)
    return raw


def _clean_proxy_list(raw) -> list[str]:
    """Best-effort normalise a persisted/env proxy-pool value into a list of
    non-empty, stripped strings -- never crashes, never invents an entry."""
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list):
        return []
    return [p.strip() for p in raw if isinstance(p, str) and p.strip()]


def _read_raw_strict() -> dict | None:
    """``_read_raw`` for a caller that will REWRITE what it read: a stored blob that cannot be read raises ``SafetySettingsError``
    (the class only, never the engine's text) instead of reading as the defaults, because writing the defaults back over a saved
    protected mode and proxy list is the loss this prevents."""
    from src.config.kv_store import is_damaged, kv_get_json_strict, kv_set_json

    def refused(exc: BaseException) -> SafetySettingsError:
        damaged = is_damaged(exc)
        return (_DamagedSettings if damaged else SafetySettingsError)(
            f"the stored safety settings could not be read ({type(exc).__name__}); nothing was changed"
            + (" - choose the connection again in the safety settings to replace them" if damaged else "")
        )

    if not _use_kv():
        try:
            return _read_json_file()
        except Exception as exc:  # noqa: BLE001 - refused, by class
            raise refused(exc) from None
    try:
        raw = kv_get_json_strict(_KV_KEY)
    except Exception as exc:  # noqa: BLE001 - refused, by class
        raise refused(exc) from None
    if raw is not None:
        return raw
    try:
        raw = _read_json_file()
    except Exception as exc:  # noqa: BLE001 - refused, by class
        raise refused(exc) from None
    if raw is None:
        return None
    try:
        kv_set_json(_KV_KEY, raw)
    except Exception as exc:  # noqa: BLE001 - migration is best-effort; retried next load
        _LOG.debug("safety_settings migration into app_state deferred (%s)", type(exc).__name__)
    return raw


def load_settings() -> SafetySettings:
    """Load safety settings; env vars override the persisted value (for headless use).

    A stored choice that cannot be READ never reads as the defaults (which are the direct connection): the settings come back
    protected with no proxy and ``read_failed`` set, which every transport builder refuses. Absent is still the defaults."""
    from src.config.kv_store import KvReadError

    try:
        raw = _read_raw()
    except KvReadError:
        # The environment decides when it names a mode (the headless path never reads the store for it); otherwise the choice is
        # UNKNOWN, not absent: protected, and with nothing to route through unless the environment names a proxy.
        s = _settings_from(None)
        if os.getenv("OO_FETCH_MODE") not in VALID_MODES:
            s.fetch_mode = "protected"
            s.read_failed = not (s.http_proxy or s.http_proxies)
            s.mode_unknown = True
            s.store_unreadable = True
        return s
    return _settings_from(raw)


def _settings_from(raw: dict | None) -> SafetySettings:
    """The settings a stored blob (or none) and the environment make."""
    s = SafetySettings()
    if raw is not None:
        mode = raw.get("fetch_mode", s.fetch_mode)
        if mode in VALID_MODES:
            s.fetch_mode = mode
        if isinstance(raw.get("http_proxy"), str):
            s.http_proxy = raw["http_proxy"].strip()
        if "http_proxies" in raw:
            s.http_proxies = _clean_proxy_list(raw.get("http_proxies"))
        if isinstance(raw.get("discovery_external_enabled"), bool):
            s.discovery_external_enabled = raw["discovery_external_enabled"]
    env_mode = os.getenv("OO_FETCH_MODE")
    if env_mode in VALID_MODES:
        s.fetch_mode = env_mode
    env_proxy = os.getenv("OO_HTTP_PROXY")
    if env_proxy is not None:
        s.http_proxy = env_proxy.strip()
    env_pool = os.getenv("OO_HTTP_PROXIES")
    if env_pool is not None:
        s.http_proxies = _clean_proxy_list(env_pool)
    env_discovery = os.getenv("OO_DISCOVERY_EXTERNAL")
    if env_discovery is not None:
        s.discovery_external_enabled = env_discovery.strip().lower() in ("1", "true", "yes")
    # The system's own proxy variables too: transparent mode's requests go through them, and an address there can hold a password.
    system = (v for k, v in os.environ.items() if k.lower() in _SYSTEM_PROXY_NAMES)
    _hold_secrets(s.http_proxy, *s.http_proxies, *system)
    return s


#: The system's proxy variables, in lower case: the network library reads them in any case.
_SYSTEM_PROXY_NAMES = frozenset({"http_proxy", "https_proxy", "all_proxy"})


def _hold_secrets(*addresses: str) -> None:
    """From here on no record the app writes keeps the password of these proxy addresses, whatever shape they have."""
    hold_proxy_secrets(*(secret for address in addresses for secret in proxy_address.secrets_of(address)))


def save_settings(updates: dict) -> SafetySettings:
    """Apply a partial update and persist atomically. Validates before writing."""
    from src.safety.fetcher import validate_socks_pool

    reset: list[str]
    try:
        stored = _read_raw_strict()
    except _DamagedSettings:
        if updates.get("fetch_mode") is None or updates.get("http_proxy") is None:
            raise  # a partial update would write the defaults over what the damaged value may still say
        stored = None  # the whole choice is supplied: it replaces the damaged value
        reset = [f for f in ("http_proxies", "discovery_external_enabled") if updates.get(f) is None]
    else:
        reset = []
    current = _settings_from(stored)
    was_protected = _effective_protected()
    was_transport = _effective_transport()
    current.reset_fields = reset  # type: ignore[attr-defined]
    if "fetch_mode" in updates and updates["fetch_mode"] is not None:
        mode = str(updates["fetch_mode"])
        if mode not in VALID_MODES:
            raise SafetySettingsError(f"fetch_mode must be one of {VALID_MODES}")
        current.fetch_mode = mode
    if "http_proxy" in updates and updates["http_proxy"] is not None:
        typed = str(updates["http_proxy"]).strip()
        _hold_secrets(typed)
        why = proxy_address.problem_text(typed)
        # The page sends the field with every save: a stored address that cannot be used must not keep the mode from being left.
        # Nor does it matter while a pool is set, which is used in its place.
        if why and (typed != current.http_proxy or (current.is_protected and not current.http_proxies)):
            raise ProxyAddressError(why)
        current.http_proxy = typed
    if "http_proxies" in updates and updates["http_proxies"] is not None:
        pool_raw = updates["http_proxies"]
        if not isinstance(pool_raw, list) or not all(isinstance(p, str) for p in pool_raw):
            raise SafetySettingsError("http_proxies must be a list of proxy URL strings")
        pool = _clean_proxy_list(pool_raw)
        _hold_secrets(*pool)
        if pool:
            try:
                validate_socks_pool(pool)
            except ValueError as exc:
                # ALL-TOR OR REFUSED (C10, transport honesty): a single non-SOCKS
                # entry refuses the WHOLE update -- never partially applied, never
                # a silent per-host downgrade to clearnet.
                raise SafetySettingsError(record_text(exc)) from exc
        current.http_proxies = pool
    if "discovery_external_enabled" in updates and updates["discovery_external_enabled"] is not None:
        current.discovery_external_enabled = bool(updates["discovery_external_enabled"])
    if current.is_protected and not current.http_proxy and not current.http_proxies:
        raise SafetySettingsError(
            "protected mode requires an http_proxy (e.g. socks5h://127.0.0.1:9050)"
        )
    payload = {"version": SETTINGS_VERSION, **current.to_dict()}
    if not _use_kv():
        path = _path()
        atomic_replace(path, json.dumps(payload, indent=2, sort_keys=True), fsync=False)
    else:
        from src.config.kv_store import kv_set_json

        kv_set_json(_KV_KEY, payload)
    current.stopped_ai_installs = []  # type: ignore[attr-defined]
    turned_on = not was_protected and _effective_protected()
    if turned_on or was_transport != _effective_transport():
        # R772, row 1349: the mode or the proxy changed. Every job and download running under the old one sees it at its next boundary,
        # and none goes on over another transport without the operator's click.
        from src.safety.transport_watch import bump

        bump()
    if turned_on:  # the mode in force, which an OO_FETCH_MODE override decides
        # R765: protected mode is written first, THEN any AI install still downloading over a direct connection is stopped.
        current.stopped_ai_installs = _stop_ai_installs()  # type: ignore[attr-defined]
    return current


def _effective_protected() -> bool:
    """Whether the mode in force is protected. Settings that cannot be read count as protected, as everywhere (R117)."""
    try:
        s = load_settings()
    except Exception:  # noqa: BLE001 - unreadable settings are protected
        return True
    return bool(s.is_protected or getattr(s, "read_failed", False))


def _effective_transport() -> str:
    """The identity of the transport in force (R772): the mode plus a digest of the proxy configuration."""
    from src.safety.transport_watch import UNKNOWN, transport_id

    try:
        return transport_id(load_settings())
    except Exception:  # noqa: BLE001 - unreadable settings are their own identity
        return UNKNOWN


def _stop_ai_installs() -> list[str]:
    """Ask every running AI-install step to stop, without waiting for it. Never raises: the switch does not depend on the install."""
    try:
        from src.llm.install_transport import stop_running_installs

        return stop_running_installs()
    except Exception:  # noqa: BLE001 - the mode is already saved; an install that could not be asked is still refused at its next step
        return []
