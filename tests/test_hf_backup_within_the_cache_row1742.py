"""Row 1742: a backup of the Hugging Face models takes what lies in the cache folder; a link that leads out of it, or to nothing, is
named and not taken, in the folder copy and in the encrypted backup alike."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from src.backup import export_summary as es
from src.backup import folder_backup as fb
from src.backup import stream_backup as sb
from src.backup.volumes import MANIFEST_NAME
from tests.os_scope import scope_os
from tests.test_artifact_file_members import _corpus
from tests.test_hf_models_backup import _REV, _hf_cache

REPO = "models--org--tiny"
SNAP = f"hub/{REPO}/snapshots/{_REV}"


def _links() -> bool:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink("x", Path(d, "y"))
        except OSError:
            return False
    return True


def _handles() -> int:
    """How many files this process holds open."""
    return sum(1 for n in range(256) if _open(n))


def _open(n: int) -> bool:
    try:
        os.fstat(n)
    except OSError:
        return False
    return True


links = pytest.mark.skipif(not _links(), reason="this system lets no test make a link")


def _cache(tmp_path: Path) -> tuple[Path, Path]:
    return _hf_cache(tmp_path / "hf"), tmp_path / "other"


def _out(tmp_path: Path, where: str) -> tuple[Path, dict]:
    """A cache with one link that leads out of it, or to nothing, and what a backup must say of it."""
    root, other = _cache(tmp_path)
    repo = root / "hub" / REPO
    snap = repo / "snapshots" / _REV
    other.mkdir()
    (other / "a.json").write_text("{}", encoding="utf-8")
    rel, why = f"{SNAP}/a.json", "outside"
    if where == "file":
        (snap / "a.json").symlink_to(other / "a.json")
    elif where == "nothing":
        (snap / "a.json").symlink_to(other / "gone")
        why = "missing"
    elif where == "folder":
        (snap / "sub").symlink_to(other)
        rel = f"{SNAP}/sub"
    elif where == "blob":
        (repo / "blobs" / "ab").symlink_to(other / "a.json")
        (snap / "a.json").symlink_to(Path("../../blobs/ab"))  # a Path: a link with "/" in it leads nowhere on Windows
    else:
        at = {"model": root / "hub" / "models--org--b", "snapshots": root / "hub" / "models--org--b" / "snapshots"}[where]
        at.parent.mkdir(exist_ok=True)
        (other / "snapshots").mkdir()
        (other / "snapshots" / "b.json").write_text("{}", encoding="utf-8")
        at.symlink_to(other if where == "model" else other / "snapshots")
        rel = "hub/" + at.relative_to(root / "hub").as_posix()
    return root, {"rel": rel, "why": why}


def _encrypted(tmp_path: Path) -> dict:
    """The list of an encrypted backup that carries the Hugging Face models."""
    sb.write_stream_backup(
        tmp_path / "bk", "pw", corpus_source=sb.CorpusSource(_corpus(tmp_path / "c.db"), "corpus.db", False, sb._no_freeze),
        side_members=[], include_blobs=["hf_models"], volume_size=65536)
    return json.loads((tmp_path / "bk" / MANIFEST_NAME).read_text(encoding="utf-8"))


@links
@pytest.mark.parametrize("where", ["file", "nothing", "folder", "blob", "model", "snapshots"])
def test_what_leads_out_of_the_cache_is_named_and_not_taken(tmp_path, where):
    root, said = _out(tmp_path, where)
    left: list[dict] = []
    items = fb.collect_hf_model_items(root, left_out=left)
    assert {i.rel for i in items} == {f"{SNAP}/model.safetensors", f"{SNAP}/config.json", f"hub/{REPO}/refs/main"}
    assert [{k: e[k] for k in ("rel", "why")} for e in left] == [said]
    fb.write_folder_backup(tmp_path / "bk", items, left_out=left)
    listed = json.loads((tmp_path / "bk" / fb.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert listed["left_out"] == left and listed["files"] == 3
    facts = es.export_facts(tmp_path / "bk")
    assert facts["left_out"] == {"count": 1, "names": [left[0]["name"]]}
    assert f"**INCOMPLETE — left out of the models:** `{left[0]['name']}`. {es.LEFT_OUT_WHY}" in es.render_summary_markdown(facts)


@links
def test_a_cache_folder_that_is_a_link_itself_is_taken_whole(tmp_path):
    root, _other = _cache(tmp_path)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "hub").symlink_to(root / "hub")
    left: list[dict] = []
    items = fb.collect_hf_model_items(tmp_path / "home", left_out=left)
    assert len(items) == 3 and left == []
    res = fb.write_folder_backup(tmp_path / "bk", items)
    assert (res["copied"], res["left_out"]) == (3, 0)
    assert "left_out" not in json.loads((tmp_path / "bk" / fb.MANIFEST_NAME).read_text(encoding="utf-8"))


def test_plain_files_as_on_a_system_without_links_are_taken(tmp_path):
    snap = tmp_path / "hf" / SNAP
    snap.mkdir(parents=True)
    (snap / "config.json").write_text("{}", encoding="utf-8")
    left: list[dict] = []
    items = fb.collect_hf_model_items(tmp_path / "hf", left_out=left)
    assert [i.rel for i in items] == [f"{SNAP}/config.json"] and left == []
    fb.write_folder_backup(tmp_path / "bk", items)
    assert (tmp_path / "bk" / "hf_models" / SNAP / "config.json").read_text(encoding="utf-8") == "{}"


def test_the_encrypted_backup_collects_by_the_same_rule(tmp_path, monkeypatch):
    seen: list[dict] = [{"name": "x"}]
    item = fb.BackupItem("hf_models", "hub/a", tmp_path / "a", 1, within=fb.OneFolder(tmp_path))

    def collect(**kw):
        kw["left_out"] += seen
        return [item]

    monkeypatch.setattr(fb, "collect_items", collect)
    left: list[dict] = []
    [(member, _where)] = sb.collect_blob_members(["hf_models"], left_out=left)
    assert member.within == item.within and member.size == 1 and left == seen


@links
def test_the_encrypted_backup_names_them_in_its_list(tmp_path, monkeypatch):
    root, said = _out(tmp_path, "file")

    def collect(**kw):
        return fb.collect_hf_model_items(root, left_out=kw["left_out"])

    monkeypatch.setattr(fb, "collect_items", collect)
    listed = _encrypted(tmp_path)
    assert [e["rel"] for e in listed["file_members"]] == [f"hub/{REPO}/refs/main", f"{SNAP}/config.json", f"{SNAP}/model.safetensors"]
    assert [e["rel"] for e in listed["files_left_out"]] == [said["rel"]]
    assert es.export_facts(tmp_path / "bk")["left_out"]["count"] == 1


@pytest.mark.parametrize("lists", [None, "x", {"name": "a"}, [None, 1, {}, {"name": 5}]])
def test_a_list_of_another_shape_says_nothing(lists):
    assert es.left_out_names(lists) == {"count": 0, "names": []}


def test_the_names_are_few_and_print():
    said = es.left_out_names([{"name": "a\nb" + "c" * 500}] * 30)
    assert said["count"] == 30 and len(said["names"]) == 20 and said["names"][0] == "a\ufffdb" + "c" * 197


@links
def test_an_only_model_that_is_a_link_can_be_ticked_and_the_backup_names_it(tmp_path, monkeypatch):
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub" / REPO).symlink_to(_hf_cache(tmp_path / "moved") / "hub" / REPO)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "none"))
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    from src.backup import inventory

    [row] = [m for m in inventory._members(inventory._blob_totals()) if m["key"] == "models"]
    assert (row["count"], row["links_left_out"]) == (0, 1)
    manager = fb.FolderBackupManager()
    (tmp_path / "bk").mkdir()
    manager.start(str(tmp_path / "bk"), {"hf_models": True})
    manager._thread.join(20)
    assert manager.status()["state"] == "done"
    assert es.export_facts(tmp_path / "bk")["left_out"] == {"count": 1, "names": ["org/tiny"]}


@links
def test_a_link_that_cannot_be_followed_hides_no_other_model(tmp_path, monkeypatch):
    root, _other = _cache(tmp_path)
    (root / "hub" / "models--a--closed").symlink_to(tmp_path / "x")
    real = Path.is_dir

    def is_dir(self, **kw):
        if self.name == "models--a--closed":
            raise PermissionError(13, "closed")
        return real(self, **kw)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    left: list[dict] = []
    assert len(fb.collect_hf_model_items(root, left_out=left)) == 3
    assert [e["name"] for e in left] == ["a/closed"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a user whom a folder's mode can keep out")
@pytest.mark.parametrize("closed", [REPO, f"{REPO}/refs", f"{REPO}/snapshots", f"{REPO}/snapshots/{_REV}"])
@pytest.mark.parametrize("mode", [0, 0o444])
def test_a_folder_that_cannot_be_opened_is_named(tmp_path, closed, mode):
    root, _other = _cache(tmp_path)
    (_hf_cache(tmp_path / "b") / "hub" / REPO).rename(root / "hub" / "models--org--b")
    folder = root / "hub" / closed
    folder.chmod(mode)
    try:
        left: list[dict] = []
        items = fb.collect_hf_model_items(root, left_out=left)
    finally:
        folder.chmod(0o755)
    assert sum("models--org--b" in i.rel for i in items) == 3
    assert left and {(e["rel"], e["why"]) for e in left} <= {(f"hub/{closed}{rest}", "read-failed") for rest in ("", "/refs", "/snapshots")}


def test_a_cache_that_goes_away_stops_the_backup_and_names_nothing_as_missing(tmp_path):
    root, _other = _cache(tmp_path)
    items = fb.collect_hf_model_items(root)
    (root / "hub").rename(root / "gone")
    with pytest.raises(OSError):
        fb.write_folder_backup(tmp_path / "bk", items)
    assert not (tmp_path / "bk" / fb.MANIFEST_NAME).exists()


@pytest.mark.parametrize("handles", [True, False])
def test_an_empty_folder_in_place_of_the_cache_stops_the_backup(tmp_path, monkeypatch, handles):
    monkeypatch.setattr(fb, "_FD_RELATIVE", handles and fb._FD_RELATIVE)
    root, _other = _cache(tmp_path)
    items = fb.collect_hf_model_items(root)
    (root / "hub").rename(root / "gone")
    (root / "hub").mkdir()
    with pytest.raises(OSError, match="changed while the backup ran"):
        fb.write_folder_backup(tmp_path / "bk", items)


@links
def test_a_linked_cache_is_known_again_where_a_link_tells_another_number(tmp_path, monkeypatch):
    """Without handles for folders (Windows), some drives give a folder another number by its link than by its own name."""
    root, _other = _cache(tmp_path)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "hub").symlink_to(root / "hub", target_is_directory=True)
    real = os.stat

    def by_link(p, **kw):
        st = real(p, **kw)
        return os.stat_result((st[0], st[1] + 1, *st[2:10])) if not isinstance(p, int) and os.path.islink(p) else st

    monkeypatch.setattr(fb, "_FD_RELATIVE", False)
    scope_os(monkeypatch, fb, stat=by_link)
    items = fb.collect_hf_model_items(tmp_path / "home")
    assert len(items) == 3 and fb.write_folder_backup(tmp_path / "bk", items)["copied"] == 3


@pytest.mark.skipif(not fb._FD_RELATIVE, reason="folders have no handles here")
def test_the_cache_folder_is_held_while_its_list_is_kept_and_no_longer(tmp_path):
    root, _other = _cache(tmp_path)
    before = _handles()
    items = fb.collect_hf_model_items(root)
    held = items[0].within
    assert fb._ident(os.fstat(held.fd)) == held.ident and _handles() == before + 1
    fb.write_folder_backup(tmp_path / "bk", items)
    del items, held
    assert _handles() == before


def test_the_progress_counts_a_file_that_is_left_out_while_copying(tmp_path):
    root, _other = _cache(tmp_path)
    items = fb.collect_hf_model_items(root)
    items[-1].src.unlink()
    seen: list[dict] = []
    fb.write_folder_backup(tmp_path / "bk", items, progress_cb=seen.append)
    assert (seen[-1]["files_total"], seen[-1]["files_done"]) == (2, 2) and seen[-1]["bytes_total"] == seen[-1]["bytes_copied"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no pipes here")
def test_a_pipe_in_place_of_a_file_is_named(tmp_path):
    root, _other = _cache(tmp_path)
    os.mkfifo(root / "hub" / SNAP.removeprefix("hub/") / "p.json")
    left: list[dict] = []
    assert len(fb.collect_hf_model_items(root, left_out=left)) == 3 and [e["name"] for e in left] == ["org/tiny: p.json"]


@pytest.mark.skipif(not hasattr(os, "O_PATH") or os.geteuid() == 0, reason="needs a folder one may pass through and not list")
def test_a_blobs_folder_that_may_not_be_listed_is_passed_through(tmp_path):
    root, _other = _cache(tmp_path)
    blobs = root / "hub" / REPO / "blobs"
    blobs.chmod(0o311)
    try:
        assert fb.write_folder_backup(tmp_path / "bk", fb.collect_hf_model_items(root))["copied"] == 3
    finally:
        blobs.chmod(0o755)


@links
@pytest.mark.parametrize("where", ["model", "snapshots", "revision"])
def test_a_folder_link_to_another_folder_of_the_cache_is_followed(tmp_path, where):
    root, _other = _cache(tmp_path)
    hub = root / "hub"
    new = hub / "models--new--tiny"
    if where == "model":
        new.symlink_to(REPO)
    else:
        new.mkdir()
        (new / "refs").symlink_to(Path("..", REPO, "refs"))
        (new / "snapshots").symlink_to(Path("..", REPO, "snapshots"))
    if where == "revision":
        (hub / SNAP.removeprefix("hub/") / "gone.json").symlink_to(Path("../../blobs/gone"))
    left: list[dict] = []
    items = fb.collect_hf_model_items(root, left_out=left)
    assert len(items) == 6 and fb.write_folder_backup(tmp_path / "bk", items)["copied"] == 6
    assert [e["name"] for e in left] == (["new/tiny: gone.json", "org/tiny: gone.json"] if where == "revision" else [])
