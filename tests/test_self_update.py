"""The in-app update: what counts as newer, what is refused, and the helper's git swap (real git, no network).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.maintenance import self_update as su

ROOT = Path(__file__).resolve().parents[1]
SHA_A = "a" * 40
SHA_B = "b" * 40
#: scripts/launch_stopped.cmd, which must never change (see the test that pins it).
FROZEN_STOP_SHA256 = "8ec4653d7df400296bcc0bea64accd6c7f8de6c59b61016774d7401478e35f6e"


def _helper():
    spec = importlib.util.spec_from_file_location("apply_update", ROOT / "scripts" / "apply_update.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tags(*pairs):
    return [{"name": n, "commit": {"sha": s}} for n, s in pairs]


def test_newest_tag_is_the_highest_semver_and_skips_malformed_rows():
    rows = _tags(("v0.4.0", SHA_A), ("v0.10.0", SHA_B), ("v0.9.9", SHA_A), ("nightly", SHA_A), ("v1.0.0-rc1", SHA_A)) + [
        {"name": "v9.9.9", "commit": {"sha": "not-a-sha"}},
        "junk",
        {"name": 5},
    ]
    assert su.pick_newest_tag(rows) == ("v0.10.0", SHA_B)
    assert su.pick_newest_tag([]) is None
    assert su.pick_newest_tag({"message": "rate limited"}) is None


def test_check_compares_against_the_newest_tag_and_never_moves_backwards(monkeypatch):
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    newer = su.check(lambda url: _tags(("v0.5.0", SHA_A), ("v0.6.0", SHA_B)))
    assert newer["update_available"] and newer["ref"] == "v0.6.0" and newer["sha"] == SHA_B and newer["kind"] == "tag"
    same = su.check(lambda url: _tags(("v0.5.0", SHA_A), ("v0.4.0", SHA_B)))
    assert not same["update_available"]
    older = su.check(lambda url: _tags(("v0.3.0", SHA_A)))
    assert not older["update_available"]


def test_with_no_release_tag_the_check_says_so_and_offers_nothing_else(monkeypatch):
    """Tags only (Q1136, R760): red before, when a repository with no vX.Y.Z tag fell back to main's tip and offered it as an update."""
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    monkeypatch.setattr(su, "_local_head", lambda root: SHA_A)
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    seen = []

    def fetch(url):
        seen.append(url)
        return [] if url == su.TAGS_URL else {"sha": SHA_B}

    out = su.check(fetch)
    assert seen == [su.TAGS_URL], "nothing but the tags list is read"
    assert out["no_release"] is True and out["kind"] == "none" and not out["update_available"]
    assert out["ref"] == "" and out["sha"] == "" and out["latest"] == ""
    assert not hasattr(su, "MAIN_URL")
    for ref, sha in (("main", SHA_B), ("", "")):
        with pytest.raises(su.UpdateError):
            su.validate_apply(ref, sha)
    # A tags answer that is not a list (an error body served with 200) is a read failure, never "no release" and never an offer.
    with pytest.raises(su.UpdateError, match="could not read"):
        su.check(lambda url: {"message": "rate limited"})


def test_the_tag_and_sha_rules_take_ascii_digits_and_no_trailing_newline():
    """R760 security read: ``\\d`` matched any Unicode digit and ``$`` matched before a final newline, in both files."""
    h = _helper()
    for rx in (su.TAG_RE, h.TAG_RE):
        assert rx.match("v0.6.0") and rx.match("v10.20.30")
        for bad in ("v0.6.0\n", "v\u0669.0.0", "v0.6.0-rc1", "main", "refs/tags/v0.6.0", " v0.6.0"):
            assert not rx.match(bad), (rx.pattern, bad)
    for rx in (su.SHA_RE, h.SHA_RE):
        assert rx.match(SHA_B) and not rx.match(SHA_B + "\n")
    assert su.pick_newest_tag(_tags(("v\u0669.0.0", SHA_A), ("v0.6.0", SHA_B))) == ("v0.6.0", SHA_B)


def test_a_ref_that_is_not_a_release_tag_never_reaches_the_apply(monkeypatch):
    """Red before: a remembered check whose ref was main (the old fallback) validated, since only kind "tag" answers were held to the tag rule."""
    ok = {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []}
    monkeypatch.setattr(su, "install_status", lambda root=None: ok)
    for kind, ref in (("main", "main"), ("tag", "main"), ("tag", "v0.6.0-rc1"), ("none", "v0.6.0"), ("tag", "refs/heads/main")):
        su._LAST_CHECK.clear()
        su._LAST_CHECK.update({"ref": ref, "sha": SHA_B, "kind": kind, "update_available": True, "checked_at": 1000.0})
        with pytest.raises(su.UpdateError, match="not a release tag"):
            su.validate_apply(ref, SHA_B, now=1100.0)
    su._LAST_CHECK.clear()
    spawned = []
    for kind, ref in (("main", "main"), ("tag", "main"), ("none", "v0.6.0")):
        with pytest.raises(su.UpdateError, match="not a release tag"):
            su.launch_helper(ref, SHA_B, kind, popen=lambda *a, **k: spawned.append(a))
    assert spawned == []


def test_the_helper_refuses_a_plan_that_is_not_a_release_tag_before_asking_git_anything(tmp_path):
    """Red before: the helper accepted ref "main" and fetched refs/heads/main."""
    h = _helper()
    asked = []

    def git(root, *args, **kw):
        asked.append(args)
        raise AssertionError("git was asked something")

    for plan in ({"ref": "main", "kind": "main"}, {"ref": "main", "kind": "tag"}, {"ref": "v0.6.0", "kind": "main"}, {"ref": "v0.6.0"}):
        assert h.apply({"root": str(tmp_path), "sha": SHA_B, "python": "python", **plan}, git=git) == ("bad_plan", "")
    # A plan with no ref or sha, or one that is not a string, is the same refusal (it raised before, which main() caught as helper_failed).
    for plan in ({"kind": "tag", "sha": SHA_B}, {"kind": "tag", "ref": "v0.6.0"}, {"kind": "tag", "ref": ["v0.6.0"], "sha": SHA_B},
                 {"kind": "tag", "ref": "v0.6.0", "sha": 5}):
        assert h.apply({"root": str(tmp_path), "python": "python", **plan}, git=git) == ("bad_plan", "")
    assert asked == []


def test_a_tags_page_after_the_first_that_fails_is_a_read_failure_never_no_release(monkeypatch):
    """R760 second security read: a later page that failed (or a walk cut by the page cap) read as "no release published"."""
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    full_without_release = _tags(*((f"nightly-{i}", SHA_A) for i in range(100)))
    with pytest.raises(su.UpdateError, match="could not read"):
        su.check(lambda url: full_without_release if url == su.TAGS_URL else {"message": "rate limited"})
    with pytest.raises(su.UpdateError, match="could not read"):
        su.check(lambda url: full_without_release)  # every page full: the cap ends the walk unfinished
    assert su.check(lambda url: _tags(("nightly", SHA_A)))["no_release"] is True  # a short first page with no release tag is the answer


def test_the_apply_endpoint_refuses_a_no_release_answer_and_starts_nothing(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.main import app

    started = []
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    monkeypatch.setattr(su, "launch_helper", lambda *a, **k: started.append(a))
    monkeypatch.setattr(su, "refuse_offline_or_protected", lambda: None)
    monkeypatch.setattr(su, "_APPLYING", None)
    monkeypatch.setattr(su, "_LAST_CHECK", {})
    assert su.check(lambda url: [])["no_release"] is True
    client = TestClient(app, base_url="http://127.0.0.1")
    for ref, sha in (("", ""), ("main", SHA_B)):
        r = client.post("/api/system/update/apply", json={"confirm": True, "ref": ref, "sha": sha})
        assert r.status_code == 409, r.text
    assert started == []


def test_the_manual_steps_name_a_release_tag_never_mains_tip(tmp_path):
    steps = "\n".join(su.install_status(tmp_path)["manual_steps"])
    assert "git pull" not in steps and "merge --ff-only vX.Y.Z" in steps


def test_apply_needs_the_exact_checked_ref_and_sha_and_a_fresh_check(monkeypatch):
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    ok = {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []}
    monkeypatch.setattr(su, "install_status", lambda root=None: ok)
    su._LAST_CHECK.clear()
    with pytest.raises(su.UpdateError, match="Check for an update first"):
        su.validate_apply("v0.6.0", SHA_B)
    su.check(lambda url: _tags(("v0.6.0", SHA_B)), now=1000.0)
    assert su.validate_apply("v0.6.0", SHA_B, now=1100.0)["sha"] == SHA_B
    with pytest.raises(su.UpdateError, match="not the one"):
        su.validate_apply("v0.6.0", SHA_A, now=1100.0)
    with pytest.raises(su.UpdateError, match="not the one"):
        su.validate_apply("v9.9.9", SHA_B, now=1100.0)
    with pytest.raises(su.UpdateError, match="hour old"):
        su.validate_apply("v0.6.0", SHA_B, now=1000.0 + su.CHECK_TTL_S + 1)
    monkeypatch.setattr(su, "install_status", lambda root=None: {**ok, "can_apply": False, "reason": "local_changes"})
    with pytest.raises(su.UpdateError, match="local_changes"):
        su.validate_apply("v0.6.0", SHA_B, now=1100.0)


def test_a_check_in_airplane_mode_is_named_by_the_endpoint(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.ingest import activate_kill_switch, clear_kill_switch

    activate_kill_switch()
    try:
        r = TestClient(app, base_url="http://127.0.0.1").post("/api/system/update/check")
    finally:
        clear_kill_switch()
    assert r.status_code == 409 and r.json()["detail"]["code"] == "airplane" and "Airplane mode" in r.json()["detail"]["message"]


def test_apply_endpoint_refuses_without_confirm_and_without_a_check():
    from fastapi.testclient import TestClient

    from src.api.main import app

    c = TestClient(app, base_url="http://127.0.0.1")
    assert c.post("/api/system/update/apply", json={"ref": "v1.0.0", "sha": SHA_A}).status_code == 400
    su._LAST_CHECK.clear()
    assert c.post("/api/system/update/apply", json={"confirm": True, "ref": "v1.0.0", "sha": SHA_A}).status_code == 409


# --- the helper, against real git repositories ---------------------------------------------------------------------- #


def _g(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def repos(tmp_path):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True, capture_output=True)
    for k, v in (("user.email", "t@example.org"), ("user.name", "t")):
        _g(work, "config", k, v)
    (work / "a.txt").write_text("1", encoding="utf-8")
    _g(work, "add", ".")
    _g(work, "commit", "-qm", "one")
    _g(work, "branch", "-M", "main")
    _g(work, "push", "-q", "origin", "main")
    # the checkout under test: origin NAMES the real repository, git is told where that address really is
    inst = tmp_path / "inst"
    subprocess.run(["git", "clone", "-q", str(bare), str(inst)], check=True, capture_output=True)
    _g(inst, "remote", "set-url", "origin", "https://github.com/ideotion/Open-Omniscience.git")
    _g(inst, "config", f"url.{bare}.insteadOf", "https://github.com/ideotion/Open-Omniscience.git")
    (work / "a.txt").write_text("2", encoding="utf-8")
    _g(work, "commit", "-qam", "two")
    _g(work, "tag", "v0.6.0")
    _g(work, "push", "-q", "origin", "main", "--tags")
    return inst, work, _g(work, "rev-parse", "HEAD")


def _plan(inst, sha, ref="v0.6.0"):
    return {"root": str(inst), "ref": ref, "sha": sha, "kind": "tag", "python": "python"}


def test_helper_fast_forwards_to_the_checked_commit(repos):
    inst, _work, sha = repos
    status, old = _helper().apply(_plan(inst, sha))
    assert status == "updated" and _g(inst, "rev-parse", "HEAD") == sha and old != sha
    assert _g(inst, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_helper_refuses_a_commit_that_is_not_the_one_the_check_named(repos):
    inst, _work, sha = repos
    before = _g(inst, "rev-parse", "HEAD")
    status, _ = _helper().apply(_plan(inst, "0" * 40))
    assert status == "commit_mismatch" and _g(inst, "rev-parse", "HEAD") == before


def test_helper_refuses_dirty_tree_other_branch_and_foreign_origin(repos):
    inst, _work, sha = repos
    h = _helper()
    (inst / "a.txt").write_text("local edit", encoding="utf-8")
    assert h.apply(_plan(inst, sha))[0] == "local_changes"
    _g(inst, "checkout", "-q", ".")
    _g(inst, "checkout", "-q", "-b", "side")
    assert h.apply(_plan(inst, sha))[0] == "not_on_main"
    _g(inst, "checkout", "-q", "main")
    _g(inst, "remote", "set-url", "origin", "https://github.com/someone-else/fork.git")
    assert h.apply(_plan(inst, sha))[0] == "origin_not_this_repository"
    assert h.apply({**_plan(inst, sha), "ref": "--upload-pack=x"})[0] == "bad_plan"


def test_helper_reports_a_version_the_checkout_already_has(repos):
    inst, _work, sha = repos
    h = _helper()
    assert h.apply(_plan(inst, sha))[0] == "updated"
    assert h.apply(_plan(inst, sha))[0] == "already_current"


def test_a_timeout_or_missing_program_is_a_failed_step_not_a_crash(tmp_path):
    h = _helper()
    assert h._run(tmp_path, "oo-no-such-program-xyz").returncode == 127
    assert h._run(tmp_path, sys.executable, "-c", "import time; time.sleep(5)", timeout=1).returncode == 124


def test_a_second_apply_is_refused_and_the_check_is_spent(monkeypatch):
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    monkeypatch.setattr(su, "_checkout_contains", lambda root, sha: False)
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    monkeypatch.setattr(su, "launch_helper", lambda *a, **k: None)
    monkeypatch.setattr(su, "_helper_running", lambda root=None: False)
    monkeypatch.setattr(su, "refuse_offline_or_protected", lambda: None)
    monkeypatch.setattr(su, "_APPLYING", None)
    monkeypatch.setattr(su, "_LAST_CHECK", {})
    su.check(lambda url: _tags(("v0.6.0", SHA_B)), now=1000.0)
    su.begin_apply("v0.6.0", SHA_B, now=1001.0)
    with pytest.raises(su.UpdateError, match="already starting"):
        su.begin_apply("v0.6.0", SHA_B, now=1002.0)
    assert su._LAST_CHECK == {}


def test_check_says_up_to_date_when_the_checkout_runs_the_tag_commit(monkeypatch):
    monkeypatch.setattr(su, "current_version", lambda: "0.3.0")  # stale metadata, as when v0.4.0 was cut before its version flip
    monkeypatch.setattr(su, "_local_head", lambda root: SHA_B)
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    assert su.check(lambda url: _tags(("v0.4.0", SHA_B)))["update_available"] is False


def test_helper_never_touches_the_install_when_the_app_does_not_exit():
    h = _helper()
    assert h.wait_for_exit(1, 0.0, alive=lambda pid: True, sleep=lambda s: None) is False
    assert h.wait_for_exit(1, 5.0, alive=(lambda it: (lambda pid: next(it)))(iter([True, True, False])), sleep=lambda s: None) is True


def test_install_status_reports_a_non_checkout_with_manual_steps(tmp_path):
    st = su.install_status(tmp_path)
    assert st["can_apply"] is False and st["reason"] == "not_a_git_checkout" and st["manual_steps"]


def test_a_temporary_session_is_never_updated_from_inside(repos, monkeypatch):
    """Row 1392: its folder goes when the app stops, so the helper started the app again on a session that is over, took that for a new version that does not
    start, and undid the update."""
    inst, _work, tag_sha = repos
    assert su.install_status(inst)["reason"] != "temporary_session"
    monkeypatch.setenv("OO_EPHEMERAL_ROOT", "/somewhere/oo-ephemeral-1")
    st = su.install_status(inst)
    assert st["can_apply"] is False and st["reason"] == "temporary_session"
    monkeypatch.setattr(su, "_LAST_CHECK", {"ref": "v0.6.0", "sha": tag_sha, "kind": "tag", "update_available": True, "checked_at": 100.0})
    with pytest.raises(su.UpdateError, match="temporary_session"):
        su.validate_apply("v0.6.0", tag_sha, now=101.0, root=inst)


def test_every_reason_an_install_cannot_be_updated_has_its_words_on_the_page():
    root = Path(su.__file__).resolve().parents[2]
    given = set(re.findall(r'out\["reason"\] = "(\w+)"', (root / "src/maintenance/self_update.py").read_text(encoding="utf-8")))
    page = (root / "src/static/app-settings.js").read_text(encoding="utf-8")
    assert "temporary_session" in given and not {r for r in given if f'reason === "{r}"' not in page}


def test_check_says_up_to_date_when_the_checkout_is_ahead_of_the_tag(repos, monkeypatch):
    inst, work, tag_sha = repos
    _g(inst, "pull", "-q", "--ff-only", "origin", "main")
    (inst / "a.txt").write_text("3", encoding="utf-8")
    _g(inst, "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-qam", "ahead")
    monkeypatch.setattr(su, "current_version", lambda: "0.3.0")
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    assert su.check(lambda url: _tags(("v0.6.0", tag_sha)), root=inst)["update_available"] is False
    # a commit this checkout has never seen is not "contained"
    assert su.check(lambda url: _tags(("v0.6.0", "c" * 40)), root=inst)["update_available"] is True


def test_the_helper_lock_obeys_a_live_fresh_holder_and_takes_over_a_stale_one(tmp_path):
    h = _helper()
    lock = tmp_path / "update.lock"
    lock.write_text("111 424242", encoding="utf-8")
    assert h.take_lock(lock, 111, alive=lambda pid: True) is False  # a live duplicate for this same shutdown
    assert h.take_lock(lock, 222, alive=lambda pid: True) is False  # a live helper still applying for an earlier app run
    # older than any real run: stale even if its helper pid looks alive (recycled after a reboot)
    assert h.take_lock(lock, 222, alive=lambda pid: True, now=lambda: time.time() + h.LOCK_STALE_S + 1) is True
    assert lock.read_text(encoding="utf-8") == f"222 {os.getpid()}"
    lock.write_text("222 424242", encoding="utf-8")
    assert h.take_lock(lock, 222, alive=lambda pid: False) is True  # its helper is gone
    lock.write_text("garbage", encoding="utf-8")
    assert h.take_lock(lock, 222, alive=lambda pid: True) is True
    assert sorted(p.name for p in tmp_path.iterdir()) == ["update.lock"], "no temp file is left behind"
    h.release_lock(lock)
    assert not lock.exists()
    lock.write_text("222 424242", encoding="utf-8")
    h.release_lock(lock)  # not ours: left alone
    assert lock.exists()


def test_apply_is_refused_before_the_app_stops_while_a_helper_is_still_running(monkeypatch):
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    monkeypatch.setattr(su, "_checkout_contains", lambda root, sha: False)
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    started = []
    monkeypatch.setattr(su, "launch_helper", lambda *a, **k: started.append(a))
    monkeypatch.setattr(su, "_helper_running", lambda root=None: True)
    monkeypatch.setattr(su, "refuse_offline_or_protected", lambda: None)
    monkeypatch.setattr(su, "_APPLYING", None)
    monkeypatch.setattr(su, "_LAST_CHECK", {})
    su.check(lambda url: _tags(("v0.6.0", SHA_B)), now=1000.0)
    with pytest.raises(su.UpdateError, match="still being applied"):
        su.begin_apply("v0.6.0", SHA_B, now=1001.0)
    assert started == [] and su._APPLYING is None


def test_helper_reports_already_current_when_the_checkout_is_ahead(repos):
    inst, _work, sha = repos
    _g(inst, "pull", "-q", "--ff-only", "origin", "main")
    (inst / "a.txt").write_text("3", encoding="utf-8")
    _g(inst, "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-qam", "ahead")
    assert _helper().apply(_plan(inst, sha))[0] == "already_current"


def test_the_server_reads_the_real_helper_lock(tmp_path, monkeypatch):
    import src.paths as paths

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    assert su._helper_running(ROOT) is False  # no lock
    (tmp_path / "update.lock").write_text(f"1 {os.getpid() + 0}", encoding="utf-8")
    # the lock names THIS test process as its helper, which lock_holder_alive never counts as another holder
    assert su._helper_running(ROOT) is False
    (tmp_path / "update.lock").write_text(f"1 {os.getppid()}", encoding="utf-8")
    assert su._helper_running(ROOT) is True  # a live helper (our parent stands in for it)
    assert su._helper_running(ROOT, now=lambda: time.time() + su.LOCK_STALE_S + 1) is False  # too old to be a real run
    assert su._helper_running(ROOT, alive=lambda pid: False) is False  # its helper is gone
    (tmp_path / "update.lock").write_text("garbage", encoding="utf-8")
    assert su._helper_running(ROOT) is False  # unreadable: no holder, never a 500
    # the server's reading and the helper's own agree on every case above
    h = _helper()
    lock = tmp_path / "update.lock"
    for text, alive, later in ((f"1 {os.getppid()}", True, 0), (f"1 {os.getppid()}", False, 0), (f"1 {os.getppid()}", True, h.LOCK_STALE_S + 1), ("x", True, 0)):
        lock.write_text(text, encoding="utf-8")
        clock = (lambda d: (lambda: time.time() + d))(later)
        assert su._helper_running(ROOT, alive=lambda pid, a=alive: a, now=clock) == (
            h.lock_holder_alive(lock, alive=lambda pid, a=alive: a, now=clock) is not None
        )


def test_wait_for_server_gives_up_and_reports(tmp_path):
    h = _helper()
    assert h.wait_for_server(1, 0.0, answers=lambda port: False, sleep=lambda s: None) is False
    seq = iter([False, True])
    assert h.wait_for_server(1, 5.0, answers=lambda port: next(seq), sleep=lambda s: None) is True


def test_main_refused_by_a_live_holder_touches_nothing_and_relaunches_only_for_an_earlier_run(tmp_path, monkeypatch):
    import json as _json

    h = _helper()
    plan = tmp_path / "update-plan.json"
    plan.write_text(_json.dumps({"ref": "v0.6.0", "sha": SHA_B, "kind": "tag", "pid": 111, "root": str(tmp_path), "port": "1"}), encoding="utf-8")
    relaunched, applied = [], []
    monkeypatch.setattr(h, "pid_alive", lambda pid: pid == 999)  # the holder helper is alive, the apps are gone
    monkeypatch.setattr(h, "relaunch", lambda root, **k: relaunched.append(root))
    monkeypatch.setattr(h, "apply", lambda plan, **k: applied.append(plan) or ("updated", ""))
    monkeypatch.setattr(h, "wait_for_server", lambda port, *a, **k: False)
    lock = tmp_path / "update.lock"
    lock.write_text("111 999", encoding="utf-8")  # the same shutdown's helper
    assert h.main(["x", str(plan)]) == 1 and relaunched == [] and applied == []
    lock.write_text("50 999", encoding="utf-8")  # an earlier run's helper, still alive
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: True)
    assert h.main(["x", str(plan)]) == 1 and len(relaunched) == 1 and applied == []


# --- the security read's must-fixes (2026-11-08): each guard below fails when it is removed --------------------------- #


def _checked_for_apply(monkeypatch, started):
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    monkeypatch.setattr(su, "_checkout_contains", lambda root, sha: False)
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    monkeypatch.setattr(su, "launch_helper", lambda *a, **k: started.append(a))
    monkeypatch.setattr(su, "_helper_running", lambda root=None: False)
    monkeypatch.setattr(su, "_APPLYING", None)
    monkeypatch.setattr(su, "_LAST_CHECK", {})
    su.check(lambda url: _tags(("v0.6.0", SHA_B)), now=time.time())


def _standard_settings(monkeypatch, **kw):
    import src.safety.settings as settings

    st = settings.SafetySettings(**kw)
    monkeypatch.setattr(settings, "load_settings", lambda: st)
    return st


def test_apply_is_refused_in_airplane_mode_before_any_helper_starts(monkeypatch):
    from src.ingest import activate_kill_switch, clear_kill_switch

    started: list = []
    _checked_for_apply(monkeypatch, started)
    _standard_settings(monkeypatch)
    activate_kill_switch()
    try:
        with pytest.raises(su.UpdateError) as exc:
            su.begin_apply("v0.6.0", SHA_B)
    finally:
        clear_kill_switch()
    assert str(exc.value) == su.AIRPLANE_REFUSAL and started == [] and su._APPLYING is None


def test_the_apply_endpoint_names_airplane_mode_and_never_stops_the_app(monkeypatch):
    from fastapi.testclient import TestClient

    import src.safety.shutdown as shutdown
    from src.api.main import app
    from src.ingest import activate_kill_switch, clear_kill_switch

    started: list = []
    stopped: list = []
    _checked_for_apply(monkeypatch, started)
    _standard_settings(monkeypatch)
    monkeypatch.setattr(shutdown, "request_shutdown", lambda **k: stopped.append(k) or {})
    activate_kill_switch()
    try:
        r = TestClient(app, base_url="http://127.0.0.1").post(
            "/api/system/update/apply", json={"confirm": True, "ref": "v0.6.0", "sha": SHA_B}
        )
    finally:
        clear_kill_switch()
    assert r.status_code == 409 and r.json()["detail"]["code"] == "airplane"
    assert started == [] and stopped == []


def test_apply_is_refused_in_protected_mode_and_when_settings_cannot_be_read(monkeypatch):
    started: list = []
    _checked_for_apply(monkeypatch, started)
    _standard_settings(monkeypatch, fetch_mode="protected")
    with pytest.raises(su.UpdateError) as exc:
        su.begin_apply("v0.6.0", SHA_B)
    assert str(exc.value) == su.PROTECTED_REFUSAL and started == []
    st = _standard_settings(monkeypatch)
    st.read_failed = True
    with pytest.raises(su.UpdateError):
        su.begin_apply("v0.6.0", SHA_B)
    import src.safety.settings as settings

    monkeypatch.setattr(settings, "load_settings", lambda: (_ for _ in ()).throw(RuntimeError("locked")))
    with pytest.raises(su.UpdateError):
        su.begin_apply("v0.6.0", SHA_B)
    assert started == []
    _standard_settings(monkeypatch)
    su.begin_apply("v0.6.0", SHA_B)  # standard mode, online: it starts
    assert len(started) == 1


def test_the_helper_is_started_without_the_passphrase_and_starts_nothing_with_it(monkeypatch, tmp_path):
    import src.paths as paths
    from src.monitoring.secret_scrub import HELD_ENV_VARS

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    for name in HELD_ENV_VARS:
        monkeypatch.setenv(name, "s3cret-value")
    seen: list = []
    su.launch_helper("v0.6.0", SHA_B, "tag", root=ROOT, popen=lambda argv, **k: seen.append(k))
    assert seen and all(name not in seen[0]["env"] for name in HELD_ENV_VARS)
    assert "s3cret-value" not in (tmp_path / su.PLAN_FILE).read_text(encoding="utf-8")
    h = _helper()
    assert tuple(h.SECRET_ENV) == tuple(HELD_ENV_VARS) and h.LOCK_STALE_S == su.LOCK_STALE_S
    env = h.child_env()
    assert all(name not in env for name in HELD_ENV_VARS) and env["GIT_TERMINAL_PROMPT"] == "0"
    out = h._run(tmp_path, sys.executable, "-c", "import os; print(os.environ.get('OO_DB_PASSPHRASE', 'absent'))")
    assert out.stdout.strip() == "absent"
    launched: list = []
    h.relaunch(tmp_path, popen=lambda argv, **k: launched.append(k))
    assert all(name not in launched[0]["env"] for name in HELD_ENV_VARS)


def test_a_redirect_off_the_api_host_is_refused_not_followed(monkeypatch):
    import src.safety.fetcher as fetcher

    class _Session:
        def get(self, *a, **k):
            raise fetcher.RedirectRefused("a redirect left the hosts this session may reach")

    seen: dict = {}

    def fake_session(**k):
        seen.update(k)
        return _Session()

    monkeypatch.setattr(fetcher, "guarded_session", fake_session)
    with pytest.raises(su.UpdateError, match="refused"):
        su._get_json(su.TAGS_URL)
    assert seen["allowed_hosts"] == ("api.github.com",)


def test_the_ui_asks_the_consent_popup_before_the_update_starts():
    from tests.js_source_helper import function_body, read_static

    body = function_body(read_static("app-settings.js"), "updApply")
    gate, confirm, post = body.index("await ensureOnline("), body.index("window.confirm("), body.index('"/api/system/update/apply"')
    assert gate < confirm < post
    # protected mode is read first, so the consent popup never takes the app online for an update the server will refuse
    assert body.index('st.blocked === "protected"') < gate
    assert 'code === "protected"' in body and 'code === "airplane"' in body


class _Proc:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


def test_watch_start_tells_up_from_a_failed_start_from_a_slow_one():
    h = _helper()
    nap = lambda s: None  # noqa: E731
    assert h.watch_start(_Proc(None), 1, 5.0, answers=lambda p: True, sleep=nap) == "up"
    assert h.watch_start(_Proc(1), 1, 5.0, answers=lambda p: False, sleep=nap) == "exited"
    assert h.watch_start(None, 1, 5.0, answers=lambda p: False, sleep=nap) == "exited"
    assert h.watch_start(_Proc(None), 1, 0.0, answers=lambda p: False, sleep=nap) == "unknown"
    # a window the person closed is their stop, not a failed start
    assert h.watch_start(_Proc(0xC000013A), 1, 5.0, answers=lambda p: False, sleep=nap) == "closed"
    assert h.watch_start(_Proc(-1073741510), 1, 5.0, answers=lambda p: False, sleep=nap) == "closed"


def test_a_new_version_that_does_not_start_is_undone_and_the_old_one_started(tmp_path, monkeypatch):
    import json as _json

    h = _helper()
    plan = tmp_path / "update-plan.json"
    plan.write_text(_json.dumps({"ref": "v0.6.0", "sha": SHA_B, "kind": "tag", "pid": 111, "root": str(tmp_path), "port": "1"}), encoding="utf-8")
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: True)
    monkeypatch.setattr(h, "server_answers", lambda port: False)
    monkeypatch.setattr(h, "apply", lambda plan, **k: ("updated", SHA_A))
    launched: list = []
    monkeypatch.setattr(h, "relaunch", lambda root, **k: launched.append(root) or _Proc(1))
    monkeypatch.setattr(h, "watch_start", lambda proc, port, *a, **k: "exited")
    monkeypatch.setattr(h, "changed_files", lambda root, old, new, **k: ["a.txt"])
    undone: list = []
    monkeypatch.setattr(h, "roll_back", lambda root, old, changed, py, **k: undone.append(old) or True)
    assert h.main(["x", str(plan)]) == 1
    assert undone == [SHA_A] and len(launched) == 2
    assert _json.loads((tmp_path / h.RESULT_FILE).read_text(encoding="utf-8"))["status"] == "start_failed_rolled_back"
    # a slow start is reported, never undone
    plan.write_text(_json.dumps({"ref": "v0.6.0", "sha": SHA_B, "kind": "tag", "pid": 111, "root": str(tmp_path), "port": "1"}), encoding="utf-8")
    monkeypatch.setattr(h, "watch_start", lambda proc, port, *a, **k: "unknown")
    undone.clear()
    assert h.main(["x", str(plan)]) == 0 and undone == []
    assert _json.loads((tmp_path / h.RESULT_FILE).read_text(encoding="utf-8"))["status"] == "start_unconfirmed"


def test_every_tag_page_is_read(monkeypatch):
    monkeypatch.setattr(su, "current_version", lambda: "0.5.0")
    monkeypatch.setattr(su, "_checkout_contains", lambda root, sha: False)
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    page_one = _tags(*((f"v0.0.{i}", SHA_A) for i in range(100)))
    seen: list = []

    def fetch(url):
        seen.append(url)
        return page_one if url == su.TAGS_URL else _tags(("v0.10.0", SHA_B))

    out = su.check(fetch)
    assert out["ref"] == "v0.10.0" and seen == [su.TAGS_URL, su.TAGS_URL + "&page=2"]


def _plan_file(tmp_path):
    import json as _json

    plan = tmp_path / "update-plan.json"
    plan.write_text(_json.dumps({"ref": "v0.6.0", "sha": SHA_B, "kind": "tag", "pid": 111, "root": str(tmp_path), "port": "1"}), encoding="utf-8")
    return plan


def _result(tmp_path, h):
    import json as _json

    return _json.loads((tmp_path / h.RESULT_FILE).read_text(encoding="utf-8"))["status"]


def test_an_app_already_running_again_is_never_swapped_under(tmp_path, monkeypatch):
    h = _helper()
    plan = _plan_file(tmp_path)
    applied: list = []
    launched: list = []
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: True)
    monkeypatch.setattr(h, "apply", lambda plan, **k: applied.append(1) or ("updated", SHA_A))
    monkeypatch.setattr(h, "relaunch", lambda root, **k: launched.append(k) or _Proc(None))
    monkeypatch.setattr(h, "server_answers", lambda port: True)
    assert h.main(["x", str(plan)]) == 1 and applied == [] and launched == []
    assert _result(tmp_path, h) == "app_running_again"
    # started by hand WHILE the files were swapped: said so, and no second launcher
    plan = _plan_file(tmp_path)
    answers = iter([False, True])
    monkeypatch.setattr(h, "server_answers", lambda port: next(answers))
    assert h.main(["x", str(plan)]) == 1 and applied == [1] and launched == []
    assert _result(tmp_path, h) == "app_started_during_update"


def test_a_failed_start_whose_rollback_fails_says_so(tmp_path, monkeypatch):
    h = _helper()
    plan = _plan_file(tmp_path)
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: True)
    monkeypatch.setattr(h, "server_answers", lambda port: False)
    monkeypatch.setattr(h, "apply", lambda plan, **k: ("updated", SHA_A))
    launched: list = []
    monkeypatch.setattr(h, "relaunch", lambda root, **k: launched.append(k) or _Proc(1))
    monkeypatch.setattr(h, "watch_start", lambda proc, port, *a, **k: "exited")
    monkeypatch.setattr(h, "changed_files", lambda root, old, new, **k: ["requirements.lock"])
    monkeypatch.setattr(h, "roll_back", lambda *a, **k: False)
    assert h.main(["x", str(plan)]) == 1 and _result(tmp_path, h) == "rollback_incomplete"
    assert launched[0] == {"watched": True} and launched[1] == {}  # only the start being judged is watched
    # a window the person closed is their stop: never undone
    plan = _plan_file(tmp_path)
    undone: list = []
    monkeypatch.setattr(h, "roll_back", lambda *a, **k: undone.append(1) or True)
    monkeypatch.setattr(h, "watch_start", lambda proc, port, *a, **k: "closed")
    assert h.main(["x", str(plan)]) == 0 and undone == [] and _result(tmp_path, h) == "updated"


def test_update_status_names_protected_mode_for_the_button(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.main import app

    c = TestClient(app, base_url="http://127.0.0.1")
    _standard_settings(monkeypatch, fetch_mode="protected")
    assert c.get("/api/system/update/status").json()["blocked"] == "protected"
    _standard_settings(monkeypatch)
    assert c.get("/api/system/update/status").json()["blocked"] is None


def _commit_file(work, name, text, tag):
    (work / name).write_text(text, encoding="utf-8")
    _g(work, "add", ".")
    _g(work, "commit", "-qm", name)
    _g(work, "tag", tag)
    _g(work, "push", "-q", "origin", "main", "--tags")
    return _g(work, "rev-parse", "HEAD")


_PYPROJECT = '[build-system]\nrequires = ["setuptools"]\n\n[project]\nname = "x"\nversion = "{v}"\ndependencies = [{deps}]\n'


def test_a_version_that_changes_the_dependencies_is_left_to_the_installer_untouched(repos):
    inst, work, _sha = repos
    h = _helper()
    before = _g(inst, "rev-parse", "HEAD")
    ran: list = []
    new = _commit_file(work, "requirements.lock", "x==1 --hash=sha256:00\n", "v0.7.0")
    assert h.apply(_plan(inst, new, "v0.7.0"), run=lambda *a, **k: ran.append(a))[0] == "dependencies_changed"
    assert _g(inst, "rev-parse", "HEAD") == before and ran == []  # nothing swapped, pip never run
    new = _commit_file(work, "pyproject.toml", _PYPROJECT.format(v="0.8.0", deps='"a>=2"'), "v0.8.0")
    assert h.apply(_plan(inst, new, "v0.8.0"), run=lambda *a, **k: ran.append(a))[0] == "dependencies_changed"
    assert _g(inst, "rev-parse", "HEAD") == before and ran == []


def test_a_version_flip_alone_is_applied_and_its_metadata_refreshed_offline(repos):
    inst, work, _sha = repos
    h = _helper()
    ok = subprocess.CompletedProcess([], 0, "", "")
    base = _commit_file(work, "pyproject.toml", _PYPROJECT.format(v="0.6.0", deps='"a>=1"'), "v0.6.1")
    assert h.apply(_plan(inst, base, "v0.6.1"), run=lambda *a, **k: ok)[0] == "dependencies_changed"  # pyproject appeared: a change
    _g(inst, "pull", "-q", "--ff-only", "origin", "main")
    new = _commit_file(work, "pyproject.toml", _PYPROJECT.format(v="0.7.0", deps='"a>=1"'), "v0.7.0")
    ran: list = []
    assert h.apply(_plan(inst, new, "v0.7.0"), run=lambda *a, **k: ran.append(a) or ok)[0] == "updated"
    assert _g(inst, "rev-parse", "HEAD") == new
    pip = [a for a in ran if "pip" in a]
    assert len(pip) == 1 and {"--no-index", "--no-deps", "--no-build-isolation", "-e"} <= set(pip[0])
    assert not any("--require-hashes" in a or "-r" in a for a in ran)


def test_a_failed_metadata_refresh_puts_the_checkout_back(repos):
    inst, work, _sha = repos
    h = _helper()
    _commit_file(work, "pyproject.toml", _PYPROJECT.format(v="0.6.0", deps=""), "v0.6.1")
    _g(inst, "pull", "-q", "--ff-only", "origin", "main")
    before = _g(inst, "rev-parse", "HEAD")
    new = _commit_file(work, "pyproject.toml", _PYPROJECT.format(v="0.7.0", deps=""), "v0.7.0")

    def pip_fails(root, *argv, **k):
        return subprocess.CompletedProcess([], 1 if "pip" in argv else 0, "", "")

    assert h.apply(_plan(inst, new, "v0.7.0"), run=pip_fails)[0] == "install_failed_rolled_back"
    assert _g(inst, "rev-parse", "HEAD") == before


def test_the_metadata_refresh_is_skipped_without_a_local_setuptools(tmp_path):
    h = _helper()
    calls: list = []

    def no_setuptools(root, *argv, **k):
        calls.append(argv)
        return subprocess.CompletedProcess([], 1 if any("import setuptools" in a for a in argv) else 0, "", "")

    assert h.refresh_metadata(tmp_path, "py", no_setuptools) and not any("pip" in c for c in calls)
    # the probe asks for the build system's own floor, so an older setuptools is a skip, never a failure on every release
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["setuptools>=77", "wheel"]\n', encoding="utf-8")
    assert h._setuptools_floor(tmp_path) == 77
    calls.clear()
    h.refresh_metadata(tmp_path, "py", no_setuptools)
    assert any(">= 77" in a for c in calls for a in c)


def test_a_local_commit_ahead_is_never_merged_over(repos):
    inst, _work, sha = repos
    (inst / "b.txt").write_text("mine", encoding="utf-8")
    _g(inst, "add", ".")
    _g(inst, "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-qm", "local work")
    mine = _g(inst, "rev-parse", "HEAD")
    assert _helper().apply(_plan(inst, sha))[0] == "not_a_fast_forward"
    assert _g(inst, "rev-parse", "HEAD") == mine


def test_the_apply_endpoint_names_protected_mode(monkeypatch):
    from fastapi.testclient import TestClient

    import src.safety.shutdown as shutdown
    from src.api.main import app

    started: list = []
    stopped: list = []
    _checked_for_apply(monkeypatch, started)
    _standard_settings(monkeypatch, fetch_mode="protected")
    monkeypatch.setattr(shutdown, "request_shutdown", lambda **k: stopped.append(k) or {})
    r = TestClient(app, base_url="http://127.0.0.1").post("/api/system/update/apply", json={"confirm": True, "ref": "v0.6.0", "sha": SHA_B})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "protected" and started == [] and stopped == []


def test_the_watch_flag_reaches_one_launcher_and_nothing_after_it(tmp_path, monkeypatch):
    import src.paths as paths

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    monkeypatch.setenv("OO_UPDATE_WATCH", "1")  # as inherited by an app a watched launcher started
    h = _helper()
    assert "OO_UPDATE_WATCH" not in h.child_env()
    seen: list = []
    h.relaunch(tmp_path, popen=lambda argv, **k: seen.append(k), watched=True)
    h.relaunch(tmp_path, popen=lambda argv, **k: seen.append(k))
    assert seen[0]["env"].get("OO_UPDATE_WATCH") == "1" and "OO_UPDATE_WATCH" not in seen[1]["env"]
    helper_env: list = []
    su.launch_helper("v0.6.0", SHA_B, "tag", root=ROOT, popen=lambda argv, **k: helper_env.append(k["env"]))
    assert "OO_UPDATE_WATCH" not in helper_env[0]


def test_the_windows_launcher_clears_the_watch_flag_and_waits_in_a_frozen_file():
    import hashlib

    cmd = (ROOT / "scripts" / "launch.cmd").read_text(encoding="utf-8")
    # copied to a local and cleared before the server starts, so the server never inherits it
    assert cmd.index('set "OO_UPDATE_WATCH="') < cmd.index("launch_server.ps1\" -App")
    stopped = cmd[cmd.index(":stopped"):]
    assert "pause" not in stopped and "call " not in stopped.lower()  # chained, never called: control never returns to this file
    assert stopped.rstrip().endswith('"%~dp0launch_stopped.cmd"')
    frozen = (ROOT / "scripts" / "launch_stopped.cmd").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "if defined OO_WATCHED exit /b 0" in frozen and frozen.index("OO_WATCHED exit") < frozen.index("pause >nul")
    # FROZEN: a window waits for a key inside this file while an update may rewrite the checkout, and cmd.exe resumes by byte offset.
    # Changing it breaks every launcher window open at the moment of an update; this pin makes that a decision, never an accident.
    assert hashlib.sha256(frozen.encode()).hexdigest() == FROZEN_STOP_SHA256


def test_a_helper_that_fails_unexpectedly_still_brings_the_app_back(tmp_path, monkeypatch):
    h = _helper()
    plan = _plan_file(tmp_path)
    launched: list = []
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: True)
    monkeypatch.setattr(h, "server_answers", lambda port: False)
    monkeypatch.setattr(h, "relaunch", lambda root, **k: launched.append(root))
    monkeypatch.setattr(h, "take_lock", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert h.main(["x", str(plan)]) == 1 and launched == [tmp_path]
    assert _result(tmp_path, h) == "helper_failed"
    (tmp_path / "update-plan.json").write_text("{not json", encoding="utf-8")
    assert h.main(["x", str(tmp_path / "update-plan.json")]) == 1 and len(launched) == 2  # the script's own checkout is started


@pytest.mark.parametrize(
    "change",
    [
        ("dependencies = [\"a>=1\"]", "dependencies = [\"a>=2\"]"),
        ("[project.optional-dependencies]\nx = [\"b\"]", "[project.optional-dependencies]\nx = [\"b>=3\"]"),
        ("requires-python = \">=3.13\"", "requires-python = \">=3.14\""),
        ("requires = [\"setuptools>=77\"]", "requires = [\"setuptools>=80\"]"),
    ],
)
def test_each_dependency_part_of_pyproject_counts(repos, change):
    inst, work, _sha = repos
    h = _helper()
    body = (
        '[build-system]\nrequires = ["setuptools>=77"]\n\n[project]\nname = "x"\nversion = "{v}"\nrequires-python = ">=3.13"\n'
        'dependencies = ["a>=1"]\n\n[project.optional-dependencies]\nx = ["b"]\n'
    )
    _commit_file(work, "pyproject.toml", body.format(v="0.6.0"), "v0.6.1")
    _g(inst, "pull", "-q", "--ff-only", "origin", "main")
    old = _g(inst, "rev-parse", "HEAD")
    before, after = change
    assert before in body
    flip = _commit_file(work, "pyproject.toml", body.format(v="0.7.0"), "v0.7.0")
    dep = _commit_file(work, "pyproject.toml", body.format(v="0.7.1").replace(before, after), "v0.7.1")
    _g(inst, "fetch", "-q", "origin", "main")  # as the helper's own fetch does before it compares
    assert h.dependencies_changed(inst, old, flip) is False  # the version alone is not a dependency change
    assert h.dependencies_changed(inst, flip, dep) is True


def test_the_launchers_own_malloc_default_is_not_handed_on_as_a_choice(monkeypatch, tmp_path):
    import src.paths as paths

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    monkeypatch.setenv("MALLOC_ARENA_MAX", "2")
    monkeypatch.setenv("OO_ARENA_MAX_DEFAULTED", "1")
    h = _helper()
    env = h.child_env()
    assert "MALLOC_ARENA_MAX" not in env and "OO_ARENA_MAX_DEFAULTED" not in env
    seen: list = []
    su.launch_helper("v0.6.0", SHA_B, "tag", root=ROOT, popen=lambda argv, **k: seen.append(k["env"]))
    assert "MALLOC_ARENA_MAX" not in seen[0]
    monkeypatch.delenv("OO_ARENA_MAX_DEFAULTED")  # the operator's own value is kept
    assert h.child_env()["MALLOC_ARENA_MAX"] == "2"


def test_an_app_that_stops_late_is_still_started_again_untouched(tmp_path, monkeypatch):
    h = _helper()
    plan = _plan_file(tmp_path)
    waits = iter([False, True])
    applied: list = []
    launched: list = []
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: next(waits))
    monkeypatch.setattr(h, "server_answers", lambda port: False)
    monkeypatch.setattr(h, "apply", lambda plan, **k: applied.append(1) or ("updated", SHA_A))
    monkeypatch.setattr(h, "relaunch", lambda root, **k: launched.append(root))
    assert h.main(["x", str(plan)]) == 1 and applied == [] and launched == [tmp_path]
    assert _result(tmp_path, h) == "app_did_not_stop"


def test_a_check_in_protected_mode_without_a_proxy_is_named_not_a_500(monkeypatch):
    from fastapi.testclient import TestClient

    import src.safety.fetcher as fetcher
    from src.api.main import app

    def no_proxy(url):
        raise fetcher.TransportUnavailable("no usable proxy")

    monkeypatch.setattr(su, "_get_json", no_proxy)
    r = TestClient(app, base_url="http://127.0.0.1").post("/api/system/update/check")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "protected_no_proxy"
    from tests.js_source_helper import function_body, read_static

    body = function_body(read_static("app-settings.js"), "updCheck")
    assert 'code === "protected_no_proxy"' in body and 'code === "airplane"' in body  # never named as airplane mode


def test_a_merge_that_stops_part_way_puts_the_tree_back(repos):
    inst, _work, sha = repos
    h = _helper()
    old = _g(inst, "rev-parse", "HEAD")
    calls: list = []

    def git(root, *args, **k):
        if args[:1] == ("merge",):
            (inst / "a.txt").write_text("half-written", encoding="utf-8")  # what a stopped merge leaves: a new file under the old HEAD
            return subprocess.CompletedProcess([], 1, "", "unable to unlink")
        calls.append(args)
        return h._git(root, *args, **k)

    assert h.apply(_plan(inst, sha), git=git)[0] == "not_a_fast_forward"
    assert _g(inst, "rev-parse", "HEAD") == old and _g(inst, "status", "--porcelain") == ""
    assert ("reset", "--hard", old) in calls


def test_the_last_resort_handler_never_starts_a_second_launcher(tmp_path, monkeypatch):
    h = _helper()
    plan = _plan_file(tmp_path)
    launched: list = []
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: True)
    monkeypatch.setattr(h, "server_answers", lambda port: False)
    monkeypatch.setattr(h, "apply", lambda plan, **k: ("updated", SHA_A))
    monkeypatch.setattr(h, "relaunch", lambda root, **k: launched.append(root) or _Proc(None))
    monkeypatch.setattr(h, "watch_start", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert h.main(["x", str(plan)]) == 1 and len(launched) == 1


def test_an_edit_made_during_the_fetch_stops_the_update_and_is_kept(repos):
    inst, _work, sha = repos
    h = _helper()
    old = _g(inst, "rev-parse", "HEAD")

    def git(root, *args, **k):
        out = h._git(root, *args, **k)
        if args[:1] == ("fetch",):
            (inst / "a.txt").write_text("my unsaved edit", encoding="utf-8")
        return out

    assert h.apply(_plan(inst, sha), git=git)[0] == "local_changes"
    assert (inst / "a.txt").read_text(encoding="utf-8") == "my unsaved edit" and _g(inst, "rev-parse", "HEAD") == old


def test_a_merge_killed_by_the_timeout_clears_its_stale_lock_and_puts_the_tree_back(repos):
    inst, _work, sha = repos
    h = _helper()
    old = _g(inst, "rev-parse", "HEAD")

    def git(root, *args, **k):
        if args[:1] == ("merge",):
            (inst / "a.txt").write_text("half-written", encoding="utf-8")
            (inst / ".git" / "index.lock").write_text("", encoding="utf-8")
            return subprocess.CompletedProcess([], 124, "", "timeout")
        return h._git(root, *args, **k)

    # The POSIX path on every OS (the Windows one is pinned by the R748 tests below, with its waits injected).
    assert h.apply(_plan(inst, sha), git=git, windows=False)[0] == "not_a_fast_forward"
    assert not (inst / ".git" / "index.lock").exists() and _g(inst, "status", "--porcelain") == "" and _g(inst, "rev-parse", "HEAD") == old


def _killed_merge(inst, h, *, finish=False, sha=None, lock_dir=False):
    """A merge the timeout killed on Windows: it wrote a file and the lock (a DIRECTORY with ``lock_dir``, which no unlink can remove), and
    (``finish``) the real git it left behind went on to move HEAD to the new commit, as an ff merge does last."""

    def git(root, *args, **k):
        if args[:1] == ("merge",):
            (inst / "a.txt").write_text("half-written", encoding="utf-8")
            lock = inst / ".git" / "index.lock"
            lock.mkdir() if lock_dir else lock.write_text("", encoding="utf-8")
            if finish:
                h._git(root, "update-ref", "refs/heads/main", sha)
            return subprocess.CompletedProcess([], 124, "", "timeout")
        return h._git(root, *args, **k)

    return git


def _clock():
    now = [0.0]
    return now, (lambda: now[0]), (lambda s: now.__setitem__(0, now[0] + s))


def _apply_win(h, inst, sha, git, lock_wait):
    return h.apply(_plan(inst, sha), git=git, windows=True, sleep=lambda s: None, lock_wait=lock_wait)[0]


def _put_back(h, inst, old):
    lock = inst / ".git" / "index.lock"
    if lock.is_dir():
        lock.rmdir()
    lock.unlink(missing_ok=True)
    h._git(inst, "update-ref", "refs/heads/main", old)
    h._git(inst, "reset", "--hard", old)


def test_r748_the_holder_ending_within_the_bound_is_a_full_rollback(repos):
    """The git its killed wrapper left behind ends at 40 s. It lets the lock go at 30 s and only then moves HEAD (at 35 s), the order an
    ff merge has: a reset at 30 s would have been overtaken by that ref update. The rollback waits for the process, not the lock."""
    inst, _work, sha = repos
    h = _helper()
    old = _g(inst, "rev-parse", "HEAD")
    lock = inst / ".git" / "index.lock"
    now, clock, advance = _clock()
    timeline = {30: lambda: lock.unlink(missing_ok=True), 35: lambda: h._git(inst, "update-ref", "refs/heads/main", sha)}

    def sleep(s):
        advance(s)
        step = timeline.get(int(now[0]))
        if step:
            step()

    for moves_head in (False, True):  # that git stopped mid-checkout, or it finished and moved HEAD to the new commit
        if not moves_head:
            timeline.pop(35)
        lock_wait = lambda root: h.wait_for_index_lock(root, sleep=sleep, clock=clock, git_running=lambda: now[0] < 40)  # noqa: E731
        assert _apply_win(h, inst, sha, _killed_merge(inst, h), lock_wait) == "not_a_fast_forward", moves_head
        assert now[0] == 40, "the reset waited for the process to end, not just for the lock"
        assert not lock.exists() and _g(inst, "status", "--porcelain") == "" and _g(inst, "rev-parse", "HEAD") == old
        now[0] = 0.0
        timeline[35] = lambda: h._git(inst, "update-ref", "refs/heads/main", sha)

    # and a git that had already finished (HEAD on the new commit) before the wait began
    lock_wait = lambda root: h.wait_for_index_lock(root, sleep=advance, clock=clock, git_running=lambda: False)  # noqa: E731
    assert _apply_win(h, inst, sha, _killed_merge(inst, h, finish=True, sha=sha), lock_wait) == "not_a_fast_forward"
    assert _g(inst, "rev-parse", "HEAD") == old and _g(inst, "status", "--porcelain") == ""


def test_r748_a_git_still_running_after_the_bound_leaves_everything_and_says_so(repos):
    inst, _work, sha = repos
    h = _helper()
    old = _g(inst, "rev-parse", "HEAD")
    lock = inst / ".git" / "index.lock"
    now, clock, advance = _clock()

    # a git runs, or that cannot be told: with the lock in place, and with the lock already gone (it may not have taken it yet)
    for running, lock_gone in ((True, False), (None, False), (True, True), (None, True)):
        def lock_wait(root, running=running):
            return h.wait_for_index_lock(root, sleep=advance, clock=clock, git_running=lambda: running)

        git = _killed_merge(inst, h)
        if lock_gone:
            def git(root, *args, _inner=git, **k):
                out = _inner(root, *args, **k)
                if args[:1] == ("merge",):
                    lock.unlink()
                return out

        assert _apply_win(h, inst, sha, git, lock_wait) == "rollback_incomplete", (running, lock_gone)
        assert lock.exists() != lock_gone, "a lock a live git may hold is never removed"
        assert (inst / "a.txt").read_text(encoding="utf-8") == "half-written", "no reset while a git may still write the tree"
        assert _g(inst, "rev-parse", "HEAD") == old and now[0] >= h.LOCK_RELEASE_WAIT_S
        _put_back(h, inst, old)
        now[0] = 0.0


def test_r748_no_git_at_all_is_rolled_back_at_once(repos):
    inst, _work, sha = repos
    h = _helper()
    old = _g(inst, "rev-parse", "HEAD")
    now, clock, advance = _clock()
    lock_wait = lambda root: h.wait_for_index_lock(root, sleep=advance, clock=clock, git_running=lambda: False)  # noqa: E731

    # a stale lock with no git process on the machine: the killed git died before it could remove it, so it is removed and the tree put back
    assert _apply_win(h, inst, sha, _killed_merge(inst, h), lock_wait) == "not_a_fast_forward" and now[0] == 0.0
    assert not (inst / ".git" / "index.lock").exists() and _g(inst, "status", "--porcelain") == "" and _g(inst, "rev-parse", "HEAD") == old

    def git(root, *args, **k):  # and no lock at all: the timeout came before git took one
        if args[:1] == ("merge",):
            (inst / "a.txt").write_text("half-written", encoding="utf-8")
            return subprocess.CompletedProcess([], 124, "", "timeout")
        return h._git(root, *args, **k)

    assert _apply_win(h, inst, sha, git, lock_wait) == "not_a_fast_forward" and now[0] == 0.0
    assert _g(inst, "status", "--porcelain") == "" and _g(inst, "rev-parse", "HEAD") == old


def test_r748_a_stale_lock_whose_removal_is_refused_is_held_after_all(repos):
    """The real removal in wait_for_index_lock is refused (here: the lock is a directory, which unlink cannot remove on any OS; on Windows
    an open file is refused the same way): something holds it after all, so nothing is reset and the update says so."""
    inst, _work, sha = repos
    h = _helper()
    old = _g(inst, "rev-parse", "HEAD")
    now, clock, advance = _clock()
    lock_wait = lambda root: h.wait_for_index_lock(root, sleep=advance, clock=clock, git_running=lambda: False)  # noqa: E731
    assert _apply_win(h, inst, sha, _killed_merge(inst, h, lock_dir=True), lock_wait) == "rollback_incomplete"
    assert (inst / ".git" / "index.lock").is_dir() and _g(inst, "rev-parse", "HEAD") == old
    assert (inst / "a.txt").read_text(encoding="utf-8") == "half-written"
    _put_back(h, inst, old)


def test_r748_the_process_probe_counts_any_git_and_cannot_tell_without_a_name_or_psutil(monkeypatch):
    import sys as _sys
    import types

    h = _helper()
    procs = [types.SimpleNamespace(info={"name": "python.exe"}), types.SimpleNamespace(info={"name": "Git.exe"})]
    fake = types.SimpleNamespace(process_iter=lambda attrs: iter(procs))
    monkeypatch.setitem(_sys.modules, "psutil", fake)
    assert h.git_processes_running() is True
    procs.pop()
    assert h.git_processes_running() is False
    procs.append(types.SimpleNamespace(info={"name": None}))  # AccessDenied or a zombie: psutil leaves the name unset, never raises
    assert h.git_processes_running() is None
    fake.process_iter = lambda attrs: (_ for _ in ()).throw(OSError("denied"))
    assert h.git_processes_running() is None
    monkeypatch.setitem(_sys.modules, "psutil", None)  # import fails
    assert h.git_processes_running() is None


def test_a_failure_after_the_swap_keeps_the_result_it_already_wrote(tmp_path, monkeypatch):
    h = _helper()
    plan = _plan_file(tmp_path)
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: True)
    monkeypatch.setattr(h, "server_answers", lambda port: False)
    monkeypatch.setattr(h, "apply", lambda plan, **k: ("updated", SHA_A))
    monkeypatch.setattr(h, "relaunch", lambda root, **k: _Proc(None))
    monkeypatch.setattr(h, "watch_start", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert h.main(["x", str(plan)]) == 1 and _result(tmp_path, h) == "updated"


def test_airplane_mode_switched_on_during_the_checks_still_stops_the_spawn(monkeypatch):
    from src.ingest import activate_kill_switch, clear_kill_switch

    started: list = []
    _checked_for_apply(monkeypatch, started)
    _standard_settings(monkeypatch)
    real_validate = su.validate_apply

    def validate_then_go_offline(*a, **k):
        out = real_validate(*a, **k)
        activate_kill_switch()  # the operator engages airplane mode while the git reads run
        return out

    monkeypatch.setattr(su, "validate_apply", validate_then_go_offline)
    try:
        with pytest.raises(su.AirplaneRefused):
            su.begin_apply("v0.6.0", SHA_B)
    finally:
        clear_kill_switch()
    assert started == [] and su._APPLYING is None


def test_a_rollback_never_resets_a_checkout_somebody_changed_since(repos):
    inst, _work, sha = repos
    h = _helper()
    old = _g(inst, "rev-parse", "HEAD")
    assert h.apply(_plan(inst, sha))[0] == "updated"
    (inst / "a.txt").write_text("edited while the new version ran", encoding="utf-8")
    assert h.roll_back(inst, old, ["a.txt"], "py", new=sha) is False
    assert (inst / "a.txt").read_text(encoding="utf-8") == "edited while the new version ran" and _g(inst, "rev-parse", "HEAD") == sha
    _g(inst, "checkout", "-q", "a.txt")
    _g(inst, "checkout", "-q", "-b", "side")
    assert h.roll_back(inst, old, ["a.txt"], "py", new=sha) is False and _g(inst, "rev-parse", "--abbrev-ref", "HEAD") == "side"
    _g(inst, "checkout", "-q", "main")
    assert h.roll_back(inst, old, ["a.txt"], "py", new=sha) is True and _g(inst, "rev-parse", "HEAD") == old


def test_a_failed_start_that_adds_a_migration_says_the_schema_may_have_moved(tmp_path, monkeypatch):
    h = _helper()
    plan = _plan_file(tmp_path)
    monkeypatch.setattr(h, "wait_for_exit", lambda pid, *a, **k: True)
    monkeypatch.setattr(h, "server_answers", lambda port: False)
    monkeypatch.setattr(h, "apply", lambda plan, **k: ("updated", SHA_A))
    monkeypatch.setattr(h, "relaunch", lambda root, **k: _Proc(1))
    monkeypatch.setattr(h, "watch_start", lambda *a, **k: "exited")
    monkeypatch.setattr(h, "changed_files", lambda root, old, new, **k: ["migrations/versions/abc123_add.py"])
    seen: list = []
    monkeypatch.setattr(h, "roll_back", lambda root, old, changed, py, **k: seen.append(k.get("new")) or True)
    assert h.main(["x", str(plan)]) == 1 and _result(tmp_path, h) == "start_failed_rolled_back_schema"
    assert seen == [SHA_B]
    # init_db's own schema code (FTS tables, self-heals) changes the store at boot without any migration file
    plan = _plan_file(tmp_path)
    monkeypatch.setattr(h, "changed_files", lambda root, old, new, **k: ["src/database/fts.py"])
    assert h.main(["x", str(plan)]) == 1 and _result(tmp_path, h) == "start_failed_rolled_back_schema"
    plan = _plan_file(tmp_path)
    monkeypatch.setattr(h, "changed_files", lambda root, old, new, **k: ["src/static/app.js"])
    assert h.main(["x", str(plan)]) == 1 and _result(tmp_path, h) == "start_failed_rolled_back"  # the rollback is told which commit it must find before it resets anything
    from tests.js_source_helper import function_body, read_static

    js = read_static("app-settings.js")
    # the outcome's sentence is chosen in _updLastSay, which updLoadStatus holds through ooLive (row 367)
    assert '"start_failed_rolled_back_schema"' in function_body(js, "_updLastSay")
    assert "_updLastSay(" in function_body(js, "updLoadStatus")


def test_a_timed_out_merge_lock_is_left_alone_on_windows():
    import ast

    src = (ROOT / "scripts" / "apply_update.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    guarded = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.If) and "index.lock" in ast.get_source_segment(src, n) and "not windows" in ast.get_source_segment(src, n.test)
    ]
    assert guarded, "the immediate stale-lock removal must not run on Windows"
    # R748: on Windows the only removal is inside wait_for_index_lock, and only after the process probe answered a plain False
    wait = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "wait_for_index_lock")
    gates = [n for n in ast.walk(wait) if isinstance(n, ast.If) and ast.get_source_segment(src, n.test) == "git_running() is False"]
    assert len(gates) == 1, "the one removal gate is the probe's plain False"
    in_gate = [n for n in ast.walk(gates[0]) if isinstance(n, ast.Attribute) and n.attr == "unlink"]
    in_wait = [n for n in ast.walk(wait) if isinstance(n, ast.Attribute) and n.attr == "unlink"]
    assert len(in_gate) == len(in_wait) == 1, "the Windows removal sits INSIDE the probe's False, nowhere else"
    apply_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "apply")
    unlinks = [n for f in (wait, apply_fn) for n in ast.walk(f) if isinstance(n, ast.Attribute) and n.attr == "unlink"]
    assert len(unlinks) == 2, "a new index.lock removal must be read against R748 first"


def test_the_settings_page_says_no_release_exists_before_anything_else():
    """R760: the no-release answer is said in its own words (x12), ahead of "up to date", and never shows the apply button."""
    import json as _json

    js = (ROOT / "src" / "static" / "app-settings.js").read_text(encoding="utf-8")
    say = "No release has been published yet, so there is nothing to update to."
    branch = js.index("if (_updCheck.no_release)")
    assert js.index(f't("{say}")') > branch and branch < js.index('t("You are up to date.")') < js.index('t("A newer version is available.")')
    assert "go.hidden = !(" in js[js.index('t("A newer version is available.")'):], "the apply button is shown only after a real newer release"
    for loc in sorted((ROOT / "src" / "static" / "locales").glob("*.json")):
        assert _json.loads(loc.read_text(encoding="utf-8")).get(say), loc.name


# --- row 1384: the release's own version number is not the release -------------------------------------------------- #


def _dated_install(tmp_path, *, released: str, installed: str, shallow: bool, contains: bool = False):
    """An origin whose release tag is dated ``released`` and a clone of main dated ``installed``, both at version 0.7.0."""
    work, inst = tmp_path / "w", tmp_path / "i"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)

    def commit(name, date):
        (work / "a.txt").write_text(name, encoding="utf-8")
        _g(work, "add", ".")
        env = {**__import__("os").environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
        subprocess.run(["git", "-C", str(work), "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-qm", name], check=True, env=env)
        return _g(work, "rev-parse", "HEAD")

    commit("base", "2026-12-01T00:00:00Z")
    if contains:
        sha = commit("release", released)
        commit("after", installed)
    else:
        commit("install", installed)
    subprocess.run(["git", "clone", "-q", *(["--depth", "1"] if shallow else []), work.as_uri(), str(inst)], check=True, capture_output=True)
    if not contains:
        sha = commit("release", released)
    return inst, sha


def _check_same(monkeypatch, inst, sha, commit_answer):
    monkeypatch.setattr(su, "current_version", lambda: "0.7.0")
    seen = []

    def fetch(url):
        seen.append(url)
        if url == su.TAGS_URL:
            return _tags(("v0.7.0", sha))
        assert url == su.COMMIT_URL + sha, "only the release's own commit is ever asked for"
        if isinstance(commit_answer, Exception):
            raise commit_answer
        return commit_answer

    return su.check(fetch, root=inst), seen


def _dated(sha, date):
    return {"sha": sha, "committer": {"date": date}}


@pytest.mark.parametrize("shallow", [True, False])
def test_an_install_made_before_the_release_of_its_own_number_is_offered_it(tmp_path, monkeypatch, shallow):
    """Red before: equal numbers read as "up to date", so an install made from main before the tag was never offered the release."""
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=shallow)
    out, seen = _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-24T10:00:00Z"))
    assert out["same_version"] == "older" and out["update_available"] is True
    assert len(seen) == 2
    monkeypatch.setattr(su, "install_status", lambda root=None: {"kind": "git", "can_apply": True, "reason": "", "manual_steps": []})
    su.validate_apply("v0.7.0", sha)  # the answer the install step accepts


def test_the_helper_takes_a_shallow_install_to_the_release_of_its_own_number(tmp_path):
    """The offer is one the install step can keep: the shallow clone the installers make fast-forwards to the tag."""
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=True)
    work = tmp_path / "w"
    _g(work, "tag", "v0.7.0")
    _g(inst, "remote", "set-url", "origin", "https://github.com/ideotion/Open-Omniscience.git")
    _g(inst, "config", f"url.{work.as_uri()}.insteadOf", "https://github.com/ideotion/Open-Omniscience.git")
    assert _helper().apply(_plan(inst, sha, ref="v0.7.0"))[0] == "updated"
    assert _g(inst, "rev-parse", "HEAD") == sha


def test_a_shallow_install_made_after_the_release_is_up_to_date(tmp_path, monkeypatch):
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-25T10:00:00Z", shallow=True, contains=True)
    out, seen = _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-24T10:00:00Z"))
    assert out["same_version"] == "current" and out["update_available"] is False and len(seen) == 2


def test_a_shallow_install_brought_forward_by_the_installer_is_up_to_date(tmp_path, monkeypatch):
    """The installer run again fetches the new tip at depth 1 and resets to it: the first clone's cut stays in git's list and is not this history's."""
    inst, _ = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=True)
    work = tmp_path / "w"
    sha = _g(work, "rev-parse", "HEAD")
    env = {**__import__("os").environ, "GIT_COMMITTER_DATE": "2026-12-25T10:00:00Z"}
    subprocess.run(["git", "-C", str(work), "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "after"], check=True, env=env)
    _g(inst, "fetch", "-q", "--depth", "1", "origin", "main")
    _g(inst, "reset", "-q", "--hard", "FETCH_HEAD")
    assert len((inst / ".git" / "shallow").read_text(encoding="ascii").split()) == 2, "the case this holds"
    out, _seen = _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-24T10:00:00Z"))
    assert out["same_version"] == "current" and out["update_available"] is False


def _commit_on(work, name, date):
    env = {**__import__("os").environ, "GIT_COMMITTER_DATE": date}
    subprocess.run(["git", "-C", str(work), "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", name], check=True, env=env)
    return _g(work, "rev-parse", "HEAD")


@pytest.mark.parametrize("start", ["at the release", "before it, with the release fetched"])
def test_the_installer_run_again_past_the_release_reads_as_up_to_date(tmp_path, monkeypatch, start):
    """The re-run leaves the release commit here, cut off from the new tip: "run the installer again" must not be what makes it unable to tell."""
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=True)
    work = tmp_path / "w"
    if start == "at the release":
        inst = tmp_path / "at"
        subprocess.run(["git", "clone", "-q", "--depth", "1", work.as_uri(), str(inst)], check=True, capture_output=True)
        assert _check_same(monkeypatch, inst, sha, AssertionError("never asked"))[0]["same_version"] == "current"
    else:
        _g(inst, "fetch", "-q", "origin", "main")
        assert _check_same(monkeypatch, inst, sha, AssertionError("never asked"))[0]["same_version"] == "older"
    for n in ("25", "26"):
        _commit_on(work, "after " + n, f"2026-12-{n}T10:00:00Z")
        _g(inst, "fetch", "-q", "--depth", "1", "origin", "main")
        _g(inst, "reset", "-q", "--hard", "FETCH_HEAD")
        out, _seen = _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-24T10:00:00Z"))
        assert out["same_version"] == "current" and out["update_available"] is False, n


def test_a_commit_of_the_same_second_as_the_release_is_not_placed(tmp_path, monkeypatch):
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-24T10:00:00Z", shallow=True)
    out, _seen = _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-24T10:00:00Z"))
    assert out["same_version"] == "unknown" and out["update_available"] is False


def test_the_local_git_reads_are_given_no_way_to_connect(tmp_path, monkeypatch):
    """Each of the three is held by name: which one stops a given git depends on its version."""
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, env=kw["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(su.subprocess, "run", run)
    su._git(tmp_path, "status")
    assert seen["env"]["GIT_ALLOW_PROTOCOL"] == "none" and seen["env"]["GIT_NO_LAZY_FETCH"] == "1"
    assert seen["argv"][3:6] == ["-c", "fetch.bundleURI=", "status"]


def test_a_partial_clone_is_never_made_to_fetch_the_release_by_git_itself(tmp_path, monkeypatch):
    """git fetches a missing object of a partial clone from its own process, outside airplane mode and the proxy: the reads here never let it."""
    _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=False)
    work = tmp_path / "w"
    _g(work, "config", "uploadpack.allowAnySHA1InWant", "true")
    _g(work, "config", "uploadpack.allowFilter", "true")
    _g(work, "branch", "old", "HEAD~1")
    inst = tmp_path / "partial"
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--single-branch", "--no-tags", "-b", "old", work.as_uri(), str(inst)], check=True, capture_output=True)
    _g(inst, "config", "protocol.file.allow", "always")  # as https is: without it git itself refuses the file fetch
    sha = _g(work, "rev-parse", "HEAD")
    out, seen = _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-24T10:00:00Z"))
    assert out["same_version"] == "older" and len(seen) == 2, "answered by the app's own read, not by a fetch"
    assert su._checkout_contains(inst, sha) is False
    env = {**__import__("os").environ, "GIT_ALLOW_PROTOCOL": "none"}
    held = subprocess.run(["git", "-C", str(inst), "cat-file", "-e", sha], capture_output=True, env=env, check=False)
    assert held.returncode != 0, "the release commit was not brought in"


def test_a_full_clone_that_holds_the_release_asks_nothing_more(tmp_path, monkeypatch):
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-25T10:00:00Z", shallow=False, contains=True)
    out, seen = _check_same(monkeypatch, inst, sha, AssertionError("never asked"))
    assert out["same_version"] == "current" and out["update_available"] is False and seen == [su.TAGS_URL]


def test_a_full_clone_on_another_line_of_commits_is_not_called_up_to_date(tmp_path, monkeypatch):
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-25T10:00:00Z", shallow=False)
    out, _seen = _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-24T10:00:00Z"))
    assert out["same_version"] == "unknown" and out["update_available"] is False


@pytest.mark.parametrize("answer", [
    su.UpdateError("The update check failed (x)."), {}, [], None, "x", {"sha": SHA_A, "committer": {"date": "2026-12-24T10:00:00Z"}},
    {"sha": None}, {"committer": None}, {"committer": {"date": 5}}, {"committer": {"date": "soon"}}, {"committer": {"date": "2026-12-24T10:00:00"}},
    {"committer": {"date": "9999-12-31T23:59:59Z"}}, {"committer": {"date": "1970-01-01T00:00:00Z"}}, {"committer": {"date": "0001-01-01T00:00:00Z"}},
])
def test_a_release_date_that_cannot_be_read_is_never_up_to_date(tmp_path, monkeypatch, answer):
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=True)
    if isinstance(answer, dict) and "committer" in answer and "sha" not in answer:
        answer = {**answer, "sha": sha}
    out, _seen = _check_same(monkeypatch, inst, sha, answer)
    assert out["same_version"] == "unknown" and out["update_available"] is False


def test_a_release_on_another_line_is_offered_once_and_then_not_placed(tmp_path, monkeypatch):
    """The first offer cannot be told from a good one here; the install step refuses it, and the release commit it fetched settles it."""
    inst, _ = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=True)
    work = tmp_path / "w"
    _g(work, "checkout", "-q", "--orphan", "line")
    env = {**__import__("os").environ, "GIT_COMMITTER_DATE": "2026-12-24T11:00:00Z"}
    subprocess.run(["git", "-C", str(work), "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-qm", "other"], check=True, env=env)
    _g(work, "tag", "v0.7.0")
    sha = _g(work, "rev-parse", "HEAD")
    assert _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-24T11:00:00Z"))[0]["same_version"] == "older"
    _g(inst, "remote", "set-url", "origin", "https://github.com/ideotion/Open-Omniscience.git")
    _g(inst, "config", f"url.{work.as_uri()}.insteadOf", "https://github.com/ideotion/Open-Omniscience.git")
    assert _helper().apply(_plan(inst, sha, ref="v0.7.0"))[0] == "not_a_fast_forward"
    out, seen = _check_same(monkeypatch, inst, sha, AssertionError("never asked"))
    assert out["same_version"] == "unknown" and out["update_available"] is False and seen == [su.TAGS_URL]


def test_a_shallow_install_from_before_the_release_with_a_commit_of_its_own_is_not_called_up_to_date(tmp_path, monkeypatch):
    inst, sha = _dated_install(tmp_path, released="2026-12-22T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=True)
    env = {**__import__("os").environ, "GIT_COMMITTER_DATE": "2026-12-23T10:00:00Z"}
    subprocess.run(["git", "-C", str(inst), "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "mine"], check=True, env=env)
    out, _seen = _check_same(monkeypatch, inst, sha, _dated(sha, "2026-12-22T10:00:00Z"))
    assert out["same_version"] == "unknown" and out["update_available"] is False


def test_an_install_lying_in_another_repository_is_not_judged_by_it(tmp_path, monkeypatch):
    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=True)
    (inst / "app").mkdir()
    out, seen = _check_same(monkeypatch, inst / "app", sha, AssertionError("never asked"))
    assert out["same_version"] == "unknown" and out["update_available"] is False and seen == [su.TAGS_URL]


def test_an_install_that_is_not_a_checkout_cannot_tell_and_asks_nothing_more(tmp_path, monkeypatch):
    out, seen = _check_same(monkeypatch, tmp_path, SHA_B, AssertionError("never asked"))
    assert out["same_version"] == "unknown" and out["update_available"] is False and seen == [su.TAGS_URL]


def test_airplane_mode_switched_on_between_the_two_reads_is_raised(tmp_path, monkeypatch):
    from src.safety.fetcher import NetworkBlocked

    inst, sha = _dated_install(tmp_path, released="2026-12-24T10:00:00Z", installed="2026-12-20T10:00:00Z", shallow=True)
    with pytest.raises(NetworkBlocked):
        _check_same(monkeypatch, inst, sha, NetworkBlocked("airplane"))


def test_the_settings_page_words_for_the_same_number_are_keyed_in_every_locale():
    import json as _json

    js = (ROOT / "src" / "static" / "app-settings.js").read_text(encoding="utf-8")
    html = (ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
    older = "This install was made before the newest release was published."
    unknown = "This install has the same version number as the newest release, but the app could not check"
    ask = "Check GitHub for a newer version of the app, and for that release's date when the version numbers are the same"
    hint = "Checking asks GitHub's API (api.github.com) for the newest published version. If that has the same version number as this install, it may also ask for the date"
    assert js.index(f't("{unknown}') < js.index('t("You are up to date.")') < js.index(f't("{older}')
    assert f'ensureOnline(t("{ask}"))' in js and hint in html
    for loc in sorted((ROOT / "src" / "static" / "locales").glob("??.json")):
        d = _json.loads(loc.read_text(encoding="utf-8"))
        for start in (older, unknown, ask, hint):
            keys = [k for k in d if k.startswith(start)]
            assert len(keys) == 1 and d[keys[0]] and (loc.stem == "en" or d[keys[0]] != keys[0]), (loc.name, start[:30])
