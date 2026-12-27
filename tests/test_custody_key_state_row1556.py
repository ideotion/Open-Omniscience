"""Row 1556: the custody status says which of three things keeps the custody key from signing, and an import's result names the
signing keys it placed still encrypted.

Display only: no passphrase is asked for or shown, no key is rewritten or replaced by a status read, and a record that waits is
signed once the key opens.
"""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.api import custody as api
from src.custody import pending, signing
from src.custody.log import CustodyAction, CustodyLog
from src.custody.settings import CustodySettings
from tests.js_source_helper import app_js, function_source, object_literal
from tests.node_program import node_file

_LOCALES = Path(__file__).resolve().parents[1] / "src" / "static" / "locales"
_THEIRS = "the passphrase of another installation"


@pytest.fixture()
def key_file(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OO_KEY_PASSPHRASE", raising=False)
    monkeypatch.setattr("src.database.connect.get_passphrase", lambda: None)
    monkeypatch.setattr(api, "load_settings", lambda: CustodySettings())
    (tmp_path / "keys").mkdir()
    return tmp_path / "keys" / "custody_ed25519.pem"


def _problem() -> tuple[str | None, str | None]:
    s = api._settings_status(count_late=False)
    return s["key_protection"], s["key_problem"]


def _pkcs8(key: Ed25519PrivateKey, passphrase: str) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.BestAvailableEncryption(passphrase.encode()))


def test_a_key_that_signs_has_no_problem(key_file, monkeypatch):
    assert _problem() == (None, None), "no key yet"
    key = Ed25519PrivateKey.generate()
    key_file.write_bytes(signing.seal_ed25519_key(key, None))
    assert _problem() == ("plaintext-0600", None)
    key_file.write_bytes(signing.seal_ed25519_key(key, _THEIRS.encode()))
    monkeypatch.setenv("OO_KEY_PASSPHRASE", _THEIRS)
    assert _problem() == ("aes256gcm-scrypt", None)


@pytest.mark.parametrize("form", ["wrapped", "pkcs8"])
def test_an_encrypted_key_is_locked_with_no_passphrase_and_not_opened_with_another(key_file, monkeypatch, form):
    key = Ed25519PrivateKey.generate()
    raw = signing.seal_ed25519_key(key, _THEIRS.encode()) if form == "wrapped" else _pkcs8(key, _THEIRS)
    key_file.write_bytes(raw)
    assert _problem() == ("unreadable", "locked")
    monkeypatch.setenv("OO_KEY_PASSPHRASE", "not that one")
    assert _problem() == ("unreadable", "not_opened")
    assert key_file.read_bytes() == raw, "a status read leaves the key file as it is"
    assert [p.name for p in key_file.parent.iterdir()] == [key_file.name], "and makes no other key"


@pytest.mark.parametrize("raw", [b"", b"x" * 40, b"x" * 77, b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"])
@pytest.mark.parametrize("held", [None, "a passphrase"])
def test_a_file_that_is_no_key_is_damaged_whatever_is_held(key_file, monkeypatch, raw, held):
    key_file.write_bytes(raw)
    if held:
        monkeypatch.setenv("OO_KEY_PASSPHRASE", held)
    assert _problem() == ("unreadable", "damaged")


def test_a_key_name_that_cannot_be_read_is_damaged(key_file):
    key_file.mkdir()
    assert _problem() == ("unreadable", "damaged")


def test_a_passphrase_that_cannot_be_used_blames_no_file(key_file, monkeypatch):
    key_file.write_bytes(signing.seal_ed25519_key(Ed25519PrivateKey.generate(), _THEIRS.encode()))
    monkeypatch.setattr(signing, "env_secret", lambda _n: "\udc80")
    assert _problem() == ("unreadable", None)


def test_an_mldsa_key_is_told_apart_the_same_way(monkeypatch):
    class Fake:
        PUBLIC_KEY_SIZE = 5

        @staticmethod
        def generate_keypair():
            return b"p" * 5, b"s" * 9

    monkeypatch.setattr(signing, "_mldsa", Fake)
    wrapped = signing.seal_mldsa_key(*Fake.generate_keypair(), b"one")
    for raw, held, kind in ((wrapped, None, signing.KeyLockedError), (wrapped, b"two", signing.KeyNotOpenedError),
                            (wrapped + b"x", None, signing.SigningError), (wrapped + b"x", b"two", signing.SigningError)):
        with pytest.raises(signing.SigningError) as exc:
            signing.parse_mldsa_key(Path("custody_ml_dsa_65.key"), raw, held)
        assert type(exc.value) is kind, (len(raw), held)


def test_a_waiting_record_is_counted_and_signed_late_once_the_key_opens(key_file, tmp_path, monkeypatch):
    """What the page's sentence promises: the record is in the queue file, the count is that file's, a drain with the key locked
    loses nothing, and with the passphrase set the record is signed by that key, marked late."""
    key = Ed25519PrivateKey.generate()
    key_file.write_bytes(signing.seal_ed25519_key(key, _THEIRS.encode()))
    with pytest.raises(signing.KeyLockedError):
        CustodyLog().record("article:7", "a" * 64, CustodyAction.INGEST)
    assert pending.note_failed(7, item_hash="a" * 64, url="https://example.org/7", canonical_url="https://example.org/7", source_id=1)
    assert api._settings_status(count_late=False)["late"]["pending"] == 1
    with contextlib.suppress(signing.KeyLockedError):
        pending.drain(prefs=CustodySettings())
    assert pending.pending_count() == 1

    monkeypatch.setenv("OO_KEY_PASSPHRASE", _THEIRS)
    assert pending.drain(prefs=CustodySettings())["recorded"] == 1
    assert pending.pending_count() == 0
    log = CustodyLog(create=False)
    try:
        [entry] = log.entries_for("article:7")
        assert entry.metadata["late"] is True
        assert signing._ed25519_public_bytes(key).hex() in json.dumps(entry.to_dict()), "signed by the restored key"
        assert log.verify()[0] is True
    finally:
        log.close()


def test_the_other_signing_keys_are_encrypted_with_it_at_their_next_use(key_file, tmp_path, monkeypatch):
    from src.reporting.evidence import load_or_create_signing_key

    evidence = tmp_path / "keys" / "evidence_ed25519.pem"
    load_or_create_signing_key(evidence)
    assert b"-----BEGIN" in evidence.read_bytes()
    monkeypatch.setenv("OO_KEY_PASSPHRASE", _THEIRS)
    assert b"-----BEGIN" in evidence.read_bytes(), "not before it is used"
    load_or_create_signing_key(evidence)
    assert b"-----BEGIN" not in evidence.read_bytes()


# --- the page ---------------------------------------------------------------------------------------------------------


_LINES = ("_UX_KEYS_LOCKED", "_UX_KEYS_LOCKED_EVIDENCE", "_UX_KEYS_LOCKED_CUSTODY", "_UX_KEYS_LOCKED_MIXED", "_UX_KEYS_LOCKED_HOW",
          "_UX_KEYS_LOCKED_WHO")


def _strings() -> dict[str, str]:
    js = app_js()
    joined = re.sub(r'"\s*\+\s*"', "", js)
    out = dict(re.findall(r'(\w+): "([^"]*)"', re.sub(r'"\s*\+\s*"', "", object_literal(js, "CUST_KEY_PROBLEM"))))
    out |= {f"opens {k}": v for k, v in re.findall(r'"([^"]*)": "([^"]*)"', object_literal(js, "_UX_KEY_OPENS"))}
    for name in _LINES:
        out[name] = re.search(rf'const {name} = "([^"]*)";', joined).group(1)
    return out


def test_the_sentences_are_apart_and_are_in_every_locale():
    strings = _strings()
    assert {"locked", "not_opened", "damaged", "opens backup", "opens corpus", "opens backup and corpus", "opens given"} <= set(strings)
    assert len(set(strings.values())) == 13
    files = sorted(_LOCALES.glob("*.json"))
    assert len(files) == 12
    for f in files:
        table = json.loads(f.read_text(encoding="utf-8"))
        for name, text in strings.items():
            said = table[text]
            assert f.stem == "en" or said != text, (f.name, name)
            for keep in ("{n}", "{name}", "OO_KEY_PASSPHRASE"):
                assert (keep in said) == (keep in text), (f.name, name, keep)


def test_the_words_warn_that_one_passphrase_serves_every_signing_key():
    s = _strings()
    assert "a mistyped one would lock them too" in s["locked"] and "a mistyped one would lock them too" in s["_UX_KEYS_LOCKED_HOW"]
    assert "Keep a note of the passphrase set now" in s["not_opened"] and "one passphrase for all" in s["not_opened"]


def test_the_page_knows_every_role_the_restore_records():
    from src.backup.import_reports import _OPENED_WITH

    assert {k.removeprefix("opens ") for k in _strings() if k.startswith("opens ")} == set(_OPENED_WITH)


def test_an_unread_queue_is_not_counted_as_empty(key_file, tmp_path):
    pending.note_failed(7, item_hash="a" * 64)
    assert pending.pending_or_none() == 1
    pending.pending_path().unlink()
    assert pending.pending_or_none() == 0
    pending.pending_path().mkdir()
    assert pending.pending_or_none() is None and api._settings_status(count_late=False)["late"]["pending"] is None


def _node(program: str) -> dict:
    r = subprocess.run(["node", node_file(program)], capture_output=True, text=True, timeout=60, check=False)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_the_page_draws_the_reason_and_names_the_keys():
    js = app_js()
    s = _strings()
    consts = "".join(f"const {n} = {json.dumps(s[n])};\n" for n in _LINES)
    out = _node(
        "const window = {}, esc = (x) => String(x), fmtNum = (x) => String(x), ooLabelHtml = (a, b) => a + ': ' + b;\n"
        "const _KEY_PROTECTION_TIPS = {}, _CUSTODY_NO_KEY_TIP = '', _CUSTODY_KEY_LOST_TIP = '';\n"
        "const CUST_KEY_PROBLEM = " + object_literal(js, "CUST_KEY_PROBLEM") + ";\n"
        "const _UX_KEY_OPENS = " + object_literal(js, "_UX_KEY_OPENS") + ";\n" + consts
        + function_source(js, "_custodyStatusHtml") + "\n" + function_source(js, "_uxLockedKeyLines") + "\n"
        + """
const draw = (key_problem, pending = 3) => _custodyStatusHtml({ keys_created: true, key_protection: "unreadable", key_problem, late: { pending } });
const group = (title, rows) => ({ title, entries: rows.map(([name, opened_with]) => ({ name, opened_with })) });
const keys = (...rows) => _uxLockedKeyLines([group("bk", rows)], (x) => x);
console.log(JSON.stringify({ locked: draw("locked"), not_opened: draw("not_opened"), damaged: draw("damaged"), none: draw(null),
  odd: draw("constructor"), unread: draw("locked", null), none_locked: [..._uxLockedKeyLines([{ title: "bk", entries: null }, { title: "b2" }], (x) => x), ...keys()],
  all: keys(["keys/evidence_ed25519.pem", "backup"], ["keys\\\\custody_ed25519.pem", "corpus"]),
  other: keys(["keys/annotation_ed25519.pem", "constructor"]), half: keys(["keys/custody_ml_dsa_65.key", "backup"]),
  two: _uxLockedKeyLines([group("A", [["keys/evidence_ed25519.pem", "backup"]]), group("B", [["keys/custody_ed25519.pem", "backup"]])], (x) => x) }));
""")
    for state in ("locked", "not_opened", "damaged"):
        assert s[state].replace("{n}", "3") in out[state]
        assert all(s[o].split("{n}")[0] not in out[state] for o in ("locked", "not_opened", "damaged") if o != state)
    assert "cust-key-problem" not in out["none"] + out["odd"]
    assert "waiting now: ?" in out["unread"]
    assert out["none_locked"] == []
    assert out["all"] == [s["_UX_KEYS_LOCKED"], s["opens backup"].replace("{name}", "evidence_ed25519.pem"),
                          s["opens corpus"].replace("{name}", "custody_ed25519.pem"), s["_UX_KEYS_LOCKED_EVIDENCE"],
                          s["_UX_KEYS_LOCKED_CUSTODY"], s["_UX_KEYS_LOCKED_MIXED"], s["_UX_KEYS_LOCKED_HOW"], s["_UX_KEYS_LOCKED_WHO"]]
    assert out["other"] == [s["_UX_KEYS_LOCKED"], s["opens given"].replace("{name}", "annotation_ed25519.pem"),
                            s["_UX_KEYS_LOCKED_HOW"], s["_UX_KEYS_LOCKED_WHO"]]
    assert s["_UX_KEYS_LOCKED_CUSTODY"] not in out["half"], "the post-quantum half alone does not stop every custody record"
    assert out["two"][:6] == ["A", s["_UX_KEYS_LOCKED"], s["opens backup"].replace("{name}", "evidence_ed25519.pem"),
                              "B", s["_UX_KEYS_LOCKED"], s["opens backup"].replace("{name}", "custody_ed25519.pem")]
    assert s["_UX_KEYS_LOCKED_MIXED"] in out["two"], "each backup has its own passphrase, whatever the roles say"


def test_the_late_line_does_not_call_an_unread_queue_empty():
    js = app_js()
    out = _node(
        "const el = { textContent: 'old' }, $ = () => el, fmtDateTime = null;\n"
        "const _qualTf = (x, v) => x.replace(/\\{(\\w+)\\}/g, (m, k) => String(v[k]));\n" + function_source(js, "_renderCustodyLate")
        + "\nconst say = (L) => { _renderCustodyLate(L); return el.textContent; };\n"
        "console.log(JSON.stringify({ none: say({ pending: 0, recorded_late: 0 }), unread: say({ pending: null, recorded_late: 0 }),"
        " late: say({ pending: null, recorded_late: 5 }) }));\n")
    assert out["none"] == "" and out["unread"].startswith("? ingest entries") and out["late"].startswith("? ingest entries"), out
