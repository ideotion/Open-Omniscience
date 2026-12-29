"""Row 1668: a restore of Ollama models beside an Ollama that runs as a service of the computer, whose model folder this app can
read and not write. The models go to the app's own folder and the result says so; a model that cannot be written never stops the
rest of the restore.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from src.backup import folder_backup as fb
from src.backup import ollama_models as om
from src.llm import model_store
from tests.test_ollama_manifests_v2 import OLD, V2, _model, _tree, only  # noqa: F401 - ``only`` is a fixture

ordinary_user = pytest.mark.skipif(
    sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a folder this user cannot write"
)
HF = "hub/models--o--n/snapshots/r1/config.json"


@pytest.fixture()
def closing():
    """``closing(folder)`` takes the write permission from everything under it, as a folder of another owner; undone at the end."""
    shut: list[Path] = []

    def _close(root: Path, mode: int = 0o555) -> None:
        for p in sorted((root, *(q for q in root.rglob("*") if q.is_dir() and not q.is_symlink())), reverse=True):
            os.chmod(p, mode)
        shut.append(root)

    yield _close
    for root in shut:
        os.chmod(root, 0o755)
        for d, _dirs, _files in os.walk(root):
            for n in (*_dirs, "."):
                if not os.path.islink(os.path.join(d, n)):
                    os.chmod(os.path.join(d, n), 0o755)


def _backups(at: Path, *names: tuple[str, bytes]):
    """A folder backup of these models and one Hugging Face file, and the same as the members of an artifact, in the order a
    backup collects them (a name first, then its files)."""
    src, bk, stage = at / "src", at / "bk", at / "stage"
    for rel, weights in names:
        _model(src, rel, weights)
    items = fb.collect_model_items(src)
    hf = at / "config.json"
    hf.write_text("{}", encoding="utf-8")
    items.append(fb.BackupItem("hf_models", HF, hf, 2))
    fb.write_folder_backup(bk, items)
    stage.mkdir()
    members = []
    for n, it in enumerate(items):
        shutil.copyfile(it.src, stage / f"m{n}")
        members.append({"category": it.category, "rel": it.rel, "name": f"m{n}"})
    return bk, stage, members


def _restore(how: str, made, **kw) -> dict:
    bk, stage, members = made
    if how == "folder":
        return fb.restore_folder_backup(bk, **kw)
    return fb.place_artifact_file_members(stage, members, place_hf=True, **kw)


def _hf_here() -> bool:
    return (fb.live_targets()["hf_models"] / HF.removeprefix("hub/")).is_file()


both = pytest.mark.parametrize("how", ["folder", "artifact"])


@ordinary_user
@both
@pytest.mark.parametrize("theirs", [V2, OLD])
@pytest.mark.parametrize("ours", [V2, OLD])
def test_models_go_to_the_apps_own_folder_when_the_services_cannot_be_written(only, closing, how, theirs, ours):  # noqa: F811
    service, own = only / "service", model_store.ollama_store()
    _model(service, f"{theirs}/served/1b", b"served")
    made, before = _backups(only, (f"{ours}/mine/1b", b"mine")), _tree(service)
    closing(service)
    assert om.default_store() == service  # what a backup reads is unchanged
    res = _restore(how, made)
    assert [m.ref for m in om.named_models(own)] == ["registry.ollama.ai/library/mine:1b"]
    assert not any(m.missing for m in om.named_models(own))
    assert res["models_beside_another"] is True and not res["refused_targets"] and not res["incomplete"]
    assert _hf_here() and _tree(service) == before
    again = _restore(how, made)
    assert again["models_beside_another"] is False and again["skipped"] and not again["incomplete"]  # nothing was put there


@ordinary_user
@both
def test_a_service_folder_that_cannot_even_be_read_is_said_too(only, closing, how):  # noqa: F811
    _model(only / "service", f"{V2}/served/1b", b"served")
    made = _backups(only, (f"{OLD}/mine/1b", b"mine"))
    closing(only / "service", 0o000)
    res = _restore(how, made)
    assert res["models_beside_another"] is True and om.named_models(model_store.ollama_store()) and not res["incomplete"]


@ordinary_user
@both
@pytest.mark.parametrize("theirs", [V2, OLD])
@pytest.mark.parametrize("ours", [V2, OLD])
def test_no_second_copy_of_models_the_service_holds_already(only, closing, how, theirs, ours):  # noqa: F811
    service = only / "service"
    _model(service, f"{theirs}/mine/1b", b"mine")
    made = _backups(only, (f"{ours}/mine/1b", b"mine"))
    closing(service)
    res = _restore(how, made)
    assert not model_store.ollama_store().exists() and res["skipped"] and not res["incomplete"]
    assert res["models_beside_another"] is False and _hf_here()


@ordinary_user
@both
@pytest.mark.parametrize("before", [False, True])  # also when the app's folder holds models already
@pytest.mark.parametrize("linked", [False, True])  # Ollama reads through a linked folder of its store
def test_another_model_of_the_same_name_in_the_services_folder_is_said(only, closing, how, before, linked):  # noqa: F811
    """Both are kept, each in its folder: which one is opened depends on the folder the Ollama of the moment reads."""
    service, own = only / "service", model_store.ollama_store()
    _model(service, f"{V2}/other/1b", b"theirs", link=False if linked else None)
    _model(service, f"{V2}/same/1b", b"same")
    _model(service, f"{OLD}/spaced/1b", b"spaced")
    at = service / OLD / "spaced" / "1b"
    at.write_bytes(at.read_bytes() + b"\n")  # the same files, in a manifest of other bytes
    _model(service, f"{OLD}/same/1b", b"hidden by the newer one")
    if linked:
        (service / V2 / "other").rename(only / "moved")
        os.symlink(only / "moved", service / V2 / "other")
    if before:
        _model(own, f"{V2}/before/1b", b"before")
    made = _backups(only, (f"{OLD}/Other/1b", b"mine"), (f"{OLD}/same/1b", b"same"), (f"{V2}/new/1b", b"new"), (f"{V2}/spaced/1b", b"spaced"))
    seen = _tree(service)
    closing(service)
    res = _restore(how, made)
    assert {m.ref.rsplit("/", 1)[1] for m in om.named_models(own)} - {"before:1b"} == {"Other:1b", "same:1b", "new:1b", "spaced:1b"}
    assert (res["models_same_name"], res["models_same_name_list"]) == (1, [{"category": "models", "rel": f"{OLD}/Other/1b"}])
    assert res["models_beside_another"] is True and not res["incomplete"] and _tree(service) == seen


@ordinary_user
@both
@pytest.mark.parametrize("theirs", [V2, OLD])
def test_a_tag_the_service_moved_to_another_model_comes_back_and_is_said(only, closing, how, theirs):  # noqa: F811
    """The service has the backup's model, under another tag: every name and every file of the backup is there, the model is not."""
    service = only / "service"
    _model(service, f"{theirs}/m/latest", b"newer")
    _model(service, f"{theirs}/m/old", b"older")
    made = _backups(only, (f"{V2}/m/latest", b"older"))
    closing(service)
    res = _restore(how, made)
    assert [m.ref.rsplit("/", 1)[1] for m in om.named_models(model_store.ollama_store()) if not m.missing] == ["m:latest"]
    assert res["models_same_name"] == 1 and not res["incomplete"]


@pytest.mark.parametrize("crafted", ["other case", "padded", "other types", "no manifest"])
def test_a_manifest_made_to_look_the_same_is_a_different_model(tmp_path, crafted):
    """Ollama reads ``Config`` as ``config``; this app does not, and never reads a manifest whole that is far too large."""
    theirs, ours = tmp_path / "theirs", tmp_path / "ours"
    good = {"config": {"digest": "sha256:aa"}, "layers": [{"digest": "sha256:bb", "mediaType": "x"}]}
    theirs.write_text(json.dumps(good), encoding="utf-8")
    ours.write_text(json.dumps(good, indent=3) + "\n", encoding="utf-8")
    assert not om.differs(ours, theirs) and not om.differs(theirs, ours)
    text = {"other case": json.dumps({**good, "Layers": [{"digest": "sha256:cc"}]}),
            "padded": json.dumps(good) + " " * (om._MANIFEST_MAX_BYTES + 1),
            "other types": json.dumps({**good, "layers": [{"digest": "sha256:bb", "mediaType": "y"}]}),
            "no manifest": "x"}[crafted]
    ours.write_text(text, encoding="utf-8")
    assert om.differs(ours, theirs)


@ordinary_user
@both
def test_a_folder_that_can_be_written_is_not_one_the_app_cannot_write_to(only, closing, how):  # noqa: F811
    _model(only / "service", f"{V2}/mine/1b", b"theirs")
    _model(model_store.ollama_store(), f"{V2}/before/1b", b"before")
    res = _restore(how, _backups(only, (f"{V2}/mine/1b", b"mine")))
    assert res["models_beside_another"] is False and res["models_same_name"] == 0


@ordinary_user
@both
@pytest.mark.parametrize("damage", ["empty", "text", "to nothing", "closed", "no files"])
def test_a_damaged_entry_in_the_services_folder_keeps_no_model_away(only, closing, how, damage):  # noqa: F811
    service = only / "service"
    _model(service, f"{V2}/served/1b", b"served")
    at = service / V2 / "mine" / "1b"
    if damage in ("closed", "no files"):
        _model(service, f"{V2}/mine/1b", b"mine")
        for p in (service / "blobs").iterdir():
            if damage == "no files" and p.read_bytes() == b"mine":
                p.unlink()
        if damage == "closed":
            os.chmod(at.parent, 0o000)
    else:
        at.parent.mkdir()
        if damage == "to nothing":
            os.symlink("../nowhere", at)
        else:
            at.write_text("" if damage == "empty" else "no manifest", encoding="utf-8")
    made = _backups(only, (f"{V2}/mine/1b", b"mine"))
    closing(service)
    if damage == "closed":
        os.chmod(at.parent, 0o000)
    res = _restore(how, made)
    [m] = om.named_models(model_store.ollama_store())
    assert m.ref.endswith("mine:1b") and not m.missing and not res["incomplete"] and not res["models_same_name"]


@ordinary_user
@both
def test_a_damaged_model_of_the_service_is_not_one_it_holds_already(only, closing, how):  # noqa: F811
    service = only / "service"
    _model(service, f"{V2}/served/1b", b"served")
    _model(service, f"{V2}/mine/1b", b"mine")
    (service / V2 / "mine" / "1b").unlink()
    (service / V2 / "mine" / "1b").write_bytes(b"")
    made = _backups(only, (f"{V2}/mine/1b", b"mine"))
    closing(service)
    assert not _restore(how, made)["incomplete"] and om.named_models(model_store.ollama_store())


@ordinary_user
@both
def test_where_the_models_went_is_said_each_time_and_only_of_the_apps_own_folder(only, closing, how, monkeypatch):  # noqa: F811
    _model(only / "service", f"{V2}/served/1b", b"served")
    made = _backups(only, (f"{V2}/mine/1b", b"mine"))
    closing(only / "service")
    monkeypatch.setenv("OLLAMA_MODELS", str(only / "named"))
    assert _restore(how, made)["models_beside_another"] is False and om.named_models(only / "named")
    monkeypatch.delenv("OLLAMA_MODELS")
    _model(model_store.ollama_store(), f"{V2}/before/1b", b"before")
    assert _restore(how, made)["models_beside_another"] is True and len(om.named_models(model_store.ollama_store())) == 2


@ordinary_user
@pytest.mark.parametrize("shut, why", [(("blobs",), True), (("manifests",), False), (("manifests", "manifests-v2"), True)])
def test_what_makes_a_folder_unfit_for_a_restore(only, closing, shut, why):  # noqa: F811
    store = only / "live"
    _model(store, f"{V2}/a/1b", b"a")
    _model(store, f"{OLD}/b/1b", b"b")
    for name in shut:
        closing(store / name)
    assert fb.models_target_refusal(store) == (fb.HF_TARGET_NOT_WRITABLE if why else None)
    assert fb.models_target_refusal(only / "not" / "there") is None


@ordinary_user
@both
def test_a_target_that_is_given_is_looked_at_and_never_exchanged(only, closing, how):  # noqa: F811
    made, given = _backups(only, (f"{V2}/mine/1b", b"mine")), only / "given"
    _model(given, f"{V2}/kept/1b", b"kept")
    closing(given)
    res = _restore(how, made, targets={"models": given})
    assert res["refused_targets"] == {"models": fb.HF_TARGET_NOT_WRITABLE} and not model_store.ollama_store().exists()


@ordinary_user
def test_every_caller_is_told_the_same_folder(only, closing):  # noqa: F811
    _model(only / "service", f"{V2}/served/1b", b"served")
    assert fb.live_targets()["models"] == only / "service"
    closing(only / "service")
    assert fb.live_targets()["models"] == model_store.ollama_store()


@ordinary_user
@both
def test_a_folder_the_person_named_is_never_exchanged(only, closing, how, monkeypatch):  # noqa: F811
    """OLLAMA_MODELS: nothing would read the app's own folder. The models are left out and said, what is there counts as there."""
    named = only / "named"
    _model(named, f"{V2}/mine/1b", b"mine")
    monkeypatch.setenv("OLLAMA_MODELS", str(named))
    made, before = _backups(only, (f"{V2}/mine/1b", b"mine"), (f"{V2}/more/1b", b"more")), _tree(named)
    closing(named)
    res = _restore(how, made)
    assert res["refused_targets"] == {"models": fb.HF_TARGET_NOT_WRITABLE} and res["incomplete"]
    assert res["skipped"] == 4 and _tree(named) == before  # the model there: its name, its two files, its manifest's blob
    assert _hf_here() and not (only / "models" / "ollama").exists()


@ordinary_user
@both
def test_one_name_in_a_folder_of_another_owner_leaves_the_other_models(only, closing, how):  # noqa: F811
    own = model_store.ollama_store()
    _model(own, f"{V2}/kept/1b", b"kept")
    made = _backups(only, (f"{V2}/kept/2b", b"second"), (f"{V2}/other/1b", b"other"))
    closing(own / V2 / "kept")
    res = _restore(how, made)
    assert res["refused_targets"] == {"models": fb.HF_TARGET_NOT_WRITABLE} and res["incomplete"] and _hf_here()
    assert {m.ref.rsplit("/", 1)[1] for m in om.named_models(own)} == {"kept:1b", "other:1b"}


@ordinary_user
@both
def test_only_the_folder_that_names_the_models_must_be_writable(only, closing, how):  # noqa: F811
    """``manifests`` and ``blobs`` are the person's, the folder above them is not: Ollama's older layout restored there before."""
    own = model_store.ollama_store()
    _model(own, f"{OLD}/kept/1b", b"kept")
    made = _backups(only, (f"{OLD}/mine/1b", b"mine"))
    os.chmod(own, 0o555)
    try:
        res = _restore(how, made)
    finally:
        os.chmod(own, 0o755)
    assert len(om.named_models(own)) == 2 and not res["incomplete"]


@both
@pytest.mark.parametrize("code, why", [(errno.ENOSPC, fb.MODELS_NO_SPACE), (errno.EIO, fb.MODELS_WRITE_FAILED),
                                       (errno.EACCES, fb.HF_TARGET_NOT_WRITABLE), (errno.EPERM, fb.HF_TARGET_NOT_WRITABLE),
                                       (errno.EROFS, fb.HF_TARGET_NOT_WRITABLE)])
def test_a_failure_among_the_models_leaves_no_name_without_its_files_and_the_rest_goes_on(only, monkeypatch, how, code, why):  # noqa: F811
    made, copy = _backups(only, (f"{V2}/mine/1b", b"mine"), (f"{OLD}/more/1b", b"more")), fb._atomic_copy
    seen = {"n": 0}

    def _fails(src, dst, **kw):
        if dst.parent.name == "blobs":
            seen["n"] += 1
            if seen["n"] == 2:
                raise OSError(code, "no", str(dst))
        return copy(src, dst, **kw)

    monkeypatch.setattr(fb, "_atomic_copy", _fails)
    res = _restore(how, made)
    assert res["refused_targets"] == {"models": why} and res["incomplete"] and not res["stopped"]
    assert om.list_models(model_store.ollama_store()) == [] and seen["n"] == 2 and _hf_here()


@both
def test_a_disk_that_fills_up_leaves_the_models_already_whole_usable(only, monkeypatch, how):  # noqa: F811
    """The second model's weights do not fit: the first model, whose files are there, still gets its name."""
    made, copy = _backups(only, (f"{V2}/a/1b", b"a"), (f"{V2}/b/1b", b"b")), fb._atomic_copy
    full = next(p for p in (made[0] / "models" / "blobs").iterdir() if p.read_bytes() == b"b")

    def _fails(src, dst, **kw):
        if dst.name == full.name:
            raise OSError(errno.ENOSPC, "no", str(dst))
        return copy(src, dst, **kw)

    # The weights that do not fit come last, as in a backup of both models.
    if how == "artifact":
        made[2].sort(key=lambda m: m["rel"].endswith(full.name))
    else:
        members = fb._category_members
        monkeypatch.setattr(fb, "_category_members", lambda *a, **kw: (
            sorted((got := members(*a, **kw))[0], key=lambda m: (m[0].parent.name != "blobs", m[0].name == full.name)), got[1]))
    monkeypatch.setattr(fb, "_atomic_copy", _fails)
    res = _restore(how, made)
    [m] = om.list_models(model_store.ollama_store())
    assert (m.ref.rsplit("/", 1)[1], m.missing) == ("a:1b", 0)
    assert res["refused_targets"] == {"models": fb.MODELS_NO_SPACE} and res["incomplete"]
    assert not (model_store.ollama_store() / V2 / "b").exists()


def test_a_disk_that_fills_up_after_the_models_leaves_them_their_names(only, monkeypatch):  # noqa: F811
    """An artifact's Hugging Face files come after its Ollama models, names included."""
    made, copy = _backups(only, (f"{V2}/mine/1b", b"mine")), fb._atomic_copy

    def _fails(src, dst, **kw):
        if dst.name == "config.json":
            raise OSError(errno.ENOSPC, "no", str(dst))
        return copy(src, dst, **kw)

    monkeypatch.setattr(fb, "_atomic_copy", _fails)
    with pytest.raises(OSError, match="no"):
        _restore("artifact", made)
    assert len(om.named_models(model_store.ollama_store())) == 1


@both
@pytest.mark.parametrize("code, opens", [(errno.EMFILE, True), (errno.EIO, False)])
def test_a_process_out_of_file_handles_still_stops_the_restore(only, monkeypatch, how, code, opens):  # noqa: F811
    made, copy = _backups(only, (f"{V2}/mine/1b", b"mine")), fb._atomic_copy

    def _fails(src, dst, **kw):
        if dst.parent.name == "blobs":
            raise OSError(code, "no", str(dst))
        return copy(src, dst, **kw)

    monkeypatch.setattr(fb, "_atomic_copy", _fails)
    monkeypatch.setattr(fb, "_process_can_open", lambda: opens)
    with pytest.raises(OSError, match="no"):
        _restore(how, made)


@both
def test_a_folder_made_for_a_name_that_was_not_written_goes_again(only, monkeypatch, how):  # noqa: F811
    made, link = _backups(only, (f"{V2}/mine/1b", b"mine")), fb._place_new

    def _fails(tmp, dst):
        if dst.name == "1b":
            raise OSError(errno.EIO, "no", str(dst))
        link(tmp, dst)

    monkeypatch.setattr(fb, "_place_new", _fails)
    res = _restore(how, made)
    assert res["refused_targets"] == {"models": fb.MODELS_WRITE_FAILED}
    assert not (model_store.ollama_store() / "manifests-v2").exists() and _hf_here()


@both
def test_a_failure_to_write_anything_else_still_stops_the_restore(only, monkeypatch, how):  # noqa: F811
    made, copy = _backups(only, (f"{V2}/mine/1b", b"mine")), fb._atomic_copy

    def _fails(src, dst, **kw):
        if dst.name == "config.json":
            raise OSError(errno.ENOSPC, "no", str(dst))
        return copy(src, dst, **kw)

    monkeypatch.setattr(fb, "_atomic_copy", _fails)
    with pytest.raises(OSError, match="no"):
        _restore(how, made)


def test_an_app_folder_that_is_a_file_is_refused_before_anything_is_written(only):  # noqa: F811
    made = _backups(only, (f"{V2}/mine/1b", b"mine"))
    own = model_store.ollama_store()
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("x", encoding="utf-8")
    for how in ("folder", "artifact"):
        res = _restore(how, made)
        assert res["refused_targets"] == {"models": fb.HF_TARGET_NOT_FOLDER} and res["incomplete"]
    assert _hf_here() and stat.S_ISREG(own.stat().st_mode)


def test_the_queue_passes_on_where_the_models_went():
    src = (Path(__file__).parents[1] / "src" / "backup" / "import_queue.py").read_text(encoding="utf-8")
    for key in ("models_beside_another", "models_same_name", "models_same_name_list"):
        assert f'"{key}": ' in src


def test_the_page_says_where_the_models_went_or_why_not():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    js = Path(__file__).with_name("restore_models_target_node_test.js")
    r = subprocess.run([node, str(js)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
