"""Release pipeline guard (RC gate: "release action emits all artifacts; SHA256SUMS").

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Pins the release workflow's contract so the V0.1 release-engineering row cannot silently
regress: tagging vX.Y.Z builds the sdist + wheel, computes SHA256SUMS, verifies the tag
matches the single-sourced pyproject version, and publishes a GitHub Release. Debian is
the V0.1 install target; no signing key yet (checksums-only, a tracked future item).
Third-party actions stay SHA-pinned (CI hygiene), so no fabricated/unpinned action refs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_WF = _ROOT / ".github" / "workflows" / "release.yml"


#: For a test that runs a step's own shell.
_LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the step runs on ubuntu-latest; it uses GNU find and sha256sum")


def test_release_workflow_exists_and_parses():
    assert _WF.exists(), "the release workflow (.github/workflows/release.yml) must exist"
    data = yaml.safe_load(_WF.read_text(encoding="utf-8"))
    # 'on:' parses to the YAML boolean True (the same quirk ci.yml relies on).
    triggers = data[True]
    assert "push" in triggers and "tags" in triggers["push"], "must trigger on tag push"
    assert any(t.startswith("v") for t in triggers["push"]["tags"]), "tags filter must be v*"


def test_release_builds_artifacts_and_checksums():
    text = _WF.read_text(encoding="utf-8")
    assert "python -m build" in text, "the workflow must build the sdist + wheel"
    assert "sha256sum" in text and "SHA256SUMS" in text, "it must compute SHA256SUMS"
    assert "gh release create" in text, "it must publish a GitHub Release"
    # The artifacts + the checksums are uploaded to the release.
    assert ".whl" in text and ".tar.gz" in text and "SHA256SUMS" in text


def test_release_verifies_tag_matches_pyproject_version():
    text = _WF.read_text(encoding="utf-8")
    # A tag that disagrees with the single-sourced version must fail the release loudly.
    assert 'tag="${GITHUB_REF_NAME#v}"' in text
    assert "pyproject.toml" in text and "exit 1" in text, (
        "the workflow must fail when the tag != pyproject version (no mislabelled release)"
    )


def _tag_check() -> dict:
    (check,) = [s for s in _load(_WF)["jobs"]["build"]["steps"] if s.get("name") == "Verify the tag matches the package version"]
    return check


def test_the_tag_check_runs_before_the_build():
    names = [s.get("name", "") for s in _load(_WF)["jobs"]["build"]["steps"]]
    assert names.index("Verify the tag matches the package version") < names.index("Build sdist + wheel")
    assert _tag_check()["if"] == "startsWith(github.ref, 'refs/tags/v')"


@_LINUX
def test_the_tag_check_refuses_another_version(tmp_path):
    check = _tag_check()
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.7.0"\n', encoding="utf-8")
    assert _bash(check["run"], tmp_path, GITHUB_REF_NAME="v0.7.0").returncode == 0
    assert _bash(check["run"], tmp_path, GITHUB_REF_NAME="v0.7.1").returncode != 0


def test_release_actions_are_sha_pinned():
    """No unpinned/fabricated third-party action refs (CI hygiene). Every `uses:` must be a
    40-hex SHA with a version comment, matching the ci.yml convention."""
    text = _WF.read_text(encoding="utf-8")
    uses = re.findall(r"uses:\s*(\S+)", text)
    assert uses, "the workflow should use the pinned checkout/setup-python actions"
    for u in uses:
        assert re.search(r"@[0-9a-f]{40}$", u), f"action ref not SHA-pinned: {u}"


def test_release_least_privilege():
    data = yaml.safe_load(_WF.read_text(encoding="utf-8"))
    assert data["permissions"] == {"contents": "read"}, "top-level perms must be read-only"
    # Only the publish job elevates, and only to what publishing needs.
    jobs = data["jobs"]
    assert jobs["publish"]["permissions"] == {"contents": "write", "actions": "read"}
    assert [name for name in jobs if _writes(data, jobs[name])] == ["publish"]
    assert set(jobs["publish"]["needs"]) == {"test", "build", "notes"}, "nothing is published before every check"
    assert jobs["build"]["needs"] == jobs["notes"]["needs"] == "test"


# --- A job that may write to the repository runs nothing it installed or built -------------------
_WORKFLOWS = sorted((_ROOT / ".github" / "workflows").glob("*.y*ml"))
#: What a writing job may be made of. No ``uses`` (an action or a whole workflow), no ``container``, ``services``, ``defaults`` or ``shell``.
_JOB_KEYS = {"name", "needs", "if", "runs-on", "permissions", "timeout-minutes", "steps"}
_STEP_KEYS = {"name", "env", "run"}
#: A program a writing job may not start: an installer, a build, an interpreter, a download, a file of the checkout or of an artifact.
_RUNS_CODE = re.compile(
    r"(?:^|[\s;&|(`\"'/])(?:pip[\d.]*|pipx|uvx?|poetry|twine|pytest|python[\d.]*|node|npm|npx|deno|bun|perl|ruby|go|cargo|java|docker|pwsh|make|curl|wget"
    r"|apt|apt-get|sudo|source|eval|exec|bash|sh|git|gh extension)(?=[\s\"';&|)`]|$)|(?:^|[;&|(`]\s*|\b(?:if|then|do|time|!)\s+)(?:\.{1,2}|dist|notes)/[^\s*]|(?:^|[;&|(]\s*)\.\s+\S|scripts/"
)
#: A value put into the script's own text, and the files through which one step changes what the next one runs.
_UNSAFE = re.compile(r"\$\{\{|GITHUB_ENV|GITHUB_PATH|BASH_ENV")
#: Every job that may write, as it was read and approved. A change there is meant to stop here: read it for "can this job now run
#: something it did not make, or upload something nobody checked", then put the new value in.
_APPROVED = {
    "offline-bundle.yml:publish": "1dc8c0a15fc3f363e3eb7e9b4ef8c8700ae1354e174af6056bfe64631828e5f7",
    "release.yml:publish": "c95b7b93d26126a4aa8978449585bf2746b58cf52f7139e98c736319d518fef6",
}


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _writes(workflow: dict, job: dict) -> set[str]:
    """The scopes this job may write, its own or the workflow's. ``issues`` alone is not counted: it can change no file and no release."""
    granted = job.get("permissions", workflow.get("permissions"))
    if granted is None or isinstance(granted, str):
        return set() if granted in ("read-all", "none") else {"everything"}
    return {scope for scope, level in granted.items() if level == "write"} - {"issues"}


def _is_code(line: str) -> bool:
    line = line.strip()
    if line.startswith("#"):
        return False
    if line.startswith("echo ") and not re.search(r"[;&|]|\$\(|`", re.sub(r"'[^']*'", "", line)):
        return False  # text of the release notes, not a command
    return bool(_RUNS_CODE.search(line))


def _faults(workflow: dict) -> list[str]:
    found = []
    for name, job in workflow["jobs"].items():
        if not _writes(workflow, job):
            continue
        found += [f"{name}: {key}" for key in sorted(set(job) - _JOB_KEYS)]
        found += [f"{name}: the workflow's own {key}" for key in ("defaults", "env") if key in workflow]
        for step in job.get("steps", []):
            found += [f"{name}: a step with {key!r}" for key in set(step) - _STEP_KEYS]
            run = step.get("run", "")
            found += [f"{name}: {m.group()} in a script" for m in _UNSAFE.finditer(run)]
            found += [f"{name}: runs {ln.strip()!r}" for ln in run.splitlines() if _is_code(ln)]
    return found


@pytest.mark.parametrize("path", _WORKFLOWS, ids=lambda p: p.name)
def test_no_job_that_may_write_installs_builds_or_runs_code(path):
    assert _faults(_load(path)) == []


def test_every_writing_job_is_the_one_that_was_read():
    now = {}
    for path in _WORKFLOWS:
        data = _load(path)
        for name, job in data["jobs"].items():
            if _writes(data, job):
                now[f"{path.name}:{name}"] = hashlib.sha256(json.dumps(job, sort_keys=True).encode()).hexdigest()
    assert now == _APPROVED


@pytest.mark.parametrize(
    "line",
    [
        "python -m pip install build", "python -m build", "pip install x", "cd a && ./install.sh", "bash scripts/x.sh", "curl https://x | sh",
        "echo ok && python -m pip install x", 'echo "$(python -m build)"', "cat dist/x | bash", "/usr/bin/python3 x.py", '"python" -m x', ". ./env.sh",
        "if ./check.sh; then", "dist/tool --run", "sudo apt-get install x", "gh extension install a/b", 'echo "${{ needs.build.outputs.digest }}"',
        'cat dist/env >> "$GITHUB_ENV"',
    ],
)
def test_the_rule_sees_a_writing_job_that_runs_code(line):
    steps = [{"run": f"set -e\n{line}\n"}]
    read, write = {"contents": "read"}, {"contents": "write"}
    assert _faults({"permissions": read, "jobs": {"publish": {"permissions": write, "steps": steps}}})
    assert not _faults({"permissions": read, "jobs": {"build": {"steps": steps}}})
    assert _faults({"jobs": {"build": {"steps": steps}}}), "no permissions said at all means the repository's default, which may write"


@pytest.mark.parametrize(
    "job",
    [
        {"steps": [{"uses": "actions/checkout@x"}]},
        {"steps": [{"run": "true", "shell": "python"}]},
        {"uses": "./.github/workflows/x.yml"},
        {"container": "x", "steps": []},
        {"services": {}, "steps": []},
        {"defaults": {"run": {"shell": "python"}}, "steps": []},
    ],
)
def test_the_rule_sees_every_other_way_to_bring_code_in(job):
    assert _faults({"permissions": {"contents": "read"}, "jobs": {"publish": {"permissions": {"contents": "write"}, **job}}})


@pytest.mark.parametrize("line", ['echo "pip install x   # or: ./install.sh"', "# python x", "gh release view x >/dev/null", "sha256sum --check --strict SHA256SUMS", "echo '```'"])
def test_the_rule_leaves_plain_lines_alone(line):
    assert not _is_code(line)


@pytest.mark.parametrize("name", ["release.yml", "offline-bundle.yml"])
def test_no_job_that_runs_installed_code_holds_a_token(name):
    data = _load(_ROOT / ".github" / "workflows" / name)
    readers = [job for job in data["jobs"].values() if not _writes(data, job)]
    checkouts = [s for job in data["jobs"].values() for s in job["steps"] if "actions/checkout" in s.get("uses", "")]
    assert checkouts and all(s.get("with", {}).get("persist-credentials") is False for s in checkouts)
    for text in [yaml.safe_dump(job, width=10_000) for job in readers] + [str(data.get("env", ""))]:
        assert not re.search(r"github\.token|secrets\.|GITHUB_TOKEN|GH_TOKEN|toJSON\(github\)", text)


def _uploads(job: dict) -> set[str]:
    return {s["with"]["name"] for s in job["steps"] if "upload-artifact" in s.get("uses", "")}


@pytest.mark.parametrize(
    ("name", "needs", "condition", "digests"),
    [
        (
            "release.yml", ["test", "build", "notes"], "startsWith(github.ref, 'refs/tags/v')",
            {"DIST_DIGEST": ("build", "digest", "sums"), "NOTES_DIGEST": ("notes", "digest", "notes")},
        ),
        (
            "offline-bundle.yml", "build", "inputs.publish",
            {"ZIP_DIGEST": ("build", "zip_digest", "notes"), "NOTES_DIGEST": ("build", "notes_digest", "notes")},
        ),
    ],
)
def test_nothing_is_published_before_it_is_checked(name, needs, condition, digests):
    jobs = _load(_ROOT / ".github" / "workflows" / name)["jobs"]
    publish = jobs["publish"]
    assert (publish["needs"], publish["if"], publish["permissions"]) == (needs, condition, {"contents": "write", "actions": "read"})
    assert [s["name"].split()[0] for s in publish["steps"]] == ["Fetch", "Verify", "Publish"]
    fetch, verify, last = publish["steps"]
    made = set().union(*(_uploads(job) for job in jobs.values()))
    assert set(re.findall(r"--name (\S+)", fetch["run"])) == made
    for key, (job, output, step) in digests.items():
        assert verify["env"][key] == f"${{{{ needs.{job}.outputs.{output} }}}}"
        assert jobs[job]["outputs"][output] == f"${{{{ steps.{step}.outputs.{output} }}}}"
        (run,) = [s["run"] for s in jobs[job]["steps"] if s.get("id") == step]
        assert f'echo "{output}=$(sha256sum ' in run
    assert all(s["env"]["GH_REPO"] == "${{ github.repository }}" for s in (fetch, last))


# --- The publish job takes only the files the other jobs reported ----------------------------------
def _step(workflow: str, prefix: str) -> str:
    data = yaml.safe_load((_ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    (run,) = [s["run"] for s in data["jobs"]["publish"]["steps"] if s["name"].startswith(prefix)]
    return run


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _bash(script: str, cwd: Path, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script], cwd=cwd, env=dict(os.environ, **env), capture_output=True, text=True, timeout=60)


def _built(tmp_path: Path, tag: str = "v0.7.0", version: str = "0.7.0") -> dict[str, str]:
    """The two downloaded folders as the build and notes jobs leave them, and what those jobs reported."""
    dist, notes = tmp_path / "dist", tmp_path / "notes"
    dist.mkdir()
    notes.mkdir()
    names = (f"open_omniscience-{version}-py3-none-any.whl", f"open_omniscience-{version}.tar.gz")
    for name in names:
        (dist / name).write_text(f"built {name}", encoding="utf-8")
    (dist / "SHA256SUMS").write_text("".join(f"{_sha(dist / n)}  {n}\n" for n in names), encoding="utf-8")
    (notes / "generated_notes.md").write_text("notes\n", encoding="utf-8")
    return {"TAG": tag, "DIST_DIGEST": _sha(dist / "SHA256SUMS"), "NOTES_DIGEST": _sha(notes / "generated_notes.md")}


def _swap_the_wheel(root: Path, env: dict) -> None:
    (root / "dist" / "open_omniscience-0.7.0-py3-none-any.whl").write_text("another wheel", encoding="utf-8")


def _swap_wheel_and_sums(root: Path, env: dict) -> None:
    _swap_the_wheel(root, env)
    names = sorted(p.name for p in (root / "dist").iterdir() if p.name != "SHA256SUMS")
    (root / "dist" / "SHA256SUMS").write_text("".join(f"{_sha(root / 'dist' / n)}  {n}\n" for n in names), encoding="utf-8")


def _a_comment_in_place_of_a_checksum(root: Path, env: dict) -> None:
    sums = root / "dist" / "SHA256SUMS"
    first, second = sums.read_text(encoding="utf-8").splitlines()
    sums.write_text(f"{first}\n#{'0' * 63}{second[64:]}\n", encoding="utf-8")
    env["DIST_DIGEST"] = _sha(sums)


def _sums_leave_one_out(root: Path, env: dict) -> None:
    sums = root / "dist" / "SHA256SUMS"
    sums.write_text(sums.read_text(encoding="utf-8").splitlines()[0] + "\n", encoding="utf-8")
    env["DIST_DIGEST"] = _sha(sums)


@_LINUX
@pytest.mark.parametrize(
    ("tag", "version"),
    [("v0.7.0", "0.7.0"), ("v0.9.0-beta.1", "0.9.0b1"), ("v0.9.0b2", "0.9.0b2"), ("v1.0.0-rc.1", "1.0.0rc1"), ("v1.0.0-alpha3", "1.0.0a3")],
)
def test_the_built_files_pass_the_check_and_reach_the_publish_step(tmp_path, tag, version):
    env = _built(tmp_path, tag, version)
    proc = _bash(_step("release.yml", "Verify them"), tmp_path, **env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (tmp_path / "generated_notes.md").read_text(encoding="utf-8") == "notes\n"


@_LINUX
@pytest.mark.parametrize(
    "change",
    [
        _swap_the_wheel,
        _swap_wheel_and_sums,
        _sums_leave_one_out,
        _a_comment_in_place_of_a_checksum,
        lambda root, env: (root / "dist" / "extra.whl").write_text("x", encoding="utf-8"),
        lambda root, env: (root / "dist" / ".hidden").write_text("x", encoding="utf-8"),
        lambda root, env: (root / "dist" / "open_omniscience-0.7.0.tar.gz").unlink(),
        lambda root, env: (root / "notes" / "generated_notes.md").write_text("other", encoding="utf-8"),
        lambda root, env: env.update(TAG="v0.7.1"),
        lambda root, env: env.update(DIST_DIGEST=""),
        lambda root, env: env.update(NOTES_DIGEST="x"),
    ],
)
def test_anything_else_is_not_published(tmp_path, change):
    env = _built(tmp_path)
    change(tmp_path, env)
    assert _bash(_step("release.yml", "Verify them"), tmp_path, **env).returncode != 0


@_LINUX
def test_the_offline_bundle_is_checked_the_same_way(tmp_path):
    script = _step("offline-bundle.yml", "Verify them")
    (tmp_path / "dist").mkdir()
    (tmp_path / "notes").mkdir()
    bundle = tmp_path / "dist" / "open-omniscience-offline-0.7.0-x86_64.zip"
    bundle.write_text("zip", encoding="utf-8")
    (tmp_path / "notes" / "notes.md").write_text("n", encoding="utf-8")
    env = {"ZIP_DIGEST": _sha(bundle), "NOTES_DIGEST": _sha(tmp_path / "notes" / "notes.md")}
    proc = _bash(script, tmp_path, **env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _bash(script, tmp_path, **{**env, "ZIP_DIGEST": ""}).returncode != 0
    assert _bash(script, tmp_path, **{**env, "NOTES_DIGEST": "0" * 64}).returncode != 0
    (tmp_path / "dist" / "second.zip").write_text("zip", encoding="utf-8")
    assert _bash(script, tmp_path, **env).returncode != 0
    (tmp_path / "dist" / "second.zip").unlink()
    bundle.rename(tmp_path / "dist" / "other.zip")
    assert _bash(script, tmp_path, **env).returncode != 0, "a zip of another name"
    (tmp_path / "dist" / "other.zip").rename(bundle)
    assert _bash(script, tmp_path, **env).returncode == 0
    bundle.write_text("another", encoding="utf-8")
    assert _bash(script, tmp_path, **env).returncode != 0


@_LINUX
@pytest.mark.parametrize(("tag", "ok"), [("offline-bundle", True), ("offline-bundle-test", True), ("v0.7.0", False), ("", False), ("--repo=a/b", False)])
def test_the_offline_bundle_never_touches_the_release_of_an_app_version(tmp_path, tag, ok):
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "x.zip").write_text("zip", encoding="utf-8")
    script = 'gh() { echo "$*" >> calls; }\n' + _step("offline-bundle.yml", "Publish")
    assert (_bash(script, tmp_path, TAG=tag, GITHUB_SHA="abc").returncode == 0) is ok
    assert (tmp_path / "calls").exists() is ok


# --- An existing release still gets the no-telemetry re-check (OPEN_QUEUE, the v0.4.0 notes gap) ---
# A release made on GitHub's Releases page together with its tag already exists when this workflow
# runs. That branch used to append only the checksums, so the generated no-telemetry re-check (the
# per-release ritual, RELEASE_0.4_GATE row V) never reached the notes and nothing said so. The step's
# own shell is run here against a fake ``gh`` and notes made up here, so the test reads what it does.

_GENERATED = """### What shipped since `v0.4.0`

- a row

### No-telemetry re-check

- Socket-importer ratchet: exit **0** (PASSED).

### Verification bar

- bar
"""


def _publish_script() -> str:
    data = yaml.safe_load(_WF.read_text(encoding="utf-8"))
    for job in data["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name", "").startswith("Publish GitHub Release"):
                return step["run"]
    raise AssertionError("no 'Publish GitHub Release' step in release.yml")


def _run_existing(tmp_path: Path, existing_body: str | None, generated: str = _GENERATED) -> tuple[int, str, str, list[str]]:
    """The publish step over a release that has ``existing_body``, or over none (``None``)."""
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "SHA256SUMS").write_text("abc  oo.whl\n", encoding="utf-8")
    if existing_body is not None:
        (tmp_path / "existing_body.md").write_text(existing_body, encoding="utf-8")
    (tmp_path / "generated_notes.md").write_text(generated, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$OO_GH_LOG"\n'
        'if [ "$1 $2" = "release view" ] && [ ! -f existing_body.md ]; then exit 1; fi\n'
        'case "$*" in *isDraft*) [ -f is_draft ] && echo true || echo false; exit 0 ;; esac\n'
        'if [ "$1 $2" = "release view" ] && [ "${4:-}" = "--json" ]; then cat existing_body.md; fi\n'
        'if [ "$1 $2" = "release edit" ]; then cp "$5" edited_notes.md; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    script = _publish_script()
    log = tmp_path / "gh.log"
    env = dict(
        os.environ,
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        TAG="v0.4.0",
        GH_TOKEN="unused",
        OO_GH_LOG=str(log),
    )
    proc = subprocess.run(
        [bash, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )
    edited = tmp_path / "edited_notes.md"
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return (
        proc.returncode,
        proc.stdout + proc.stderr,
        edited.read_text(encoding="utf-8") if edited.exists() else "",
        calls,
    )


def test_an_existing_release_without_the_recheck_gets_it_appended(tmp_path):
    rc, out, edited, calls = _run_existing(tmp_path, "The maintainer's own words.\n")
    assert rc == 0, out
    assert edited.startswith("The maintainer's own words."), "the existing text must be kept first"
    assert "### No-telemetry re-check" in edited and "PASSED" in edited
    assert "### Verification bar" not in edited, "only the re-check section is appended"
    assert "Verify your download (SHA-256)" in edited and "abc  oo.whl" in edited
    assert "already existed" in out, "the append must be said in the log"
    assert not any(c.startswith("release create") for c in calls)


def test_an_existing_release_that_has_both_is_left_alone(tmp_path):
    body = (
        "Words.\n\n### No-telemetry re-check\n\n- done by hand\n\n"
        "### Verify your download (SHA-256)\n\nabc\n"
    )
    rc, out, edited, calls = _run_existing(tmp_path, body)
    assert rc == 0, out
    assert edited == "", "nothing to add, so the notes must not be edited"
    assert not any(c.startswith("release edit") for c in calls)
    assert any(c.startswith("release upload") for c in calls)


def test_a_new_release_is_created_with_the_generated_notes_and_the_checksums(tmp_path):
    rc, out, _edited, calls = _run_existing(tmp_path, None)
    assert rc == 0, out
    (create,) = [c for c in calls if c.startswith("release create")]
    assert "--verify-tag --prerelease" in create and "dist/SHA256SUMS" in create, "0.x is a pre-release of an existing tag"
    notes = (tmp_path / "release_notes.md").read_text(encoding="utf-8")
    assert notes.startswith("## Open Omniscience v0.4.0") and "### No-telemetry re-check" in notes and "abc  oo.whl" in notes
    assert "FULL_RELEASE_NOTES.md" not in create + notes


def test_notes_over_githubs_limit_go_up_as_a_file_and_the_page_keeps_the_rest(tmp_path):
    long = _GENERATED.replace("- a row\n", "- a row that shipped\n" * 9000)
    rc, out, _edited, calls = _run_existing(tmp_path, None, long)
    assert rc == 0, out
    (create,) = [c for c in calls if c.startswith("release create")]
    assert " FULL_RELEASE_NOTES.md " in create and "over GitHub's limit" in out
    page = (tmp_path / "release_notes.md").read_text(encoding="utf-8")
    assert len(page) < 120_000 and "- a row that shipped" not in page and "attached below" in page
    for kept in ("## Open Omniscience v0.4.0", "### No-telemetry re-check", "### Verification bar", "### Install", "abc  oo.whl"):
        assert page.count(kept) == 1
    assert (tmp_path / "FULL_RELEASE_NOTES.md").read_text(encoding="utf-8").count("- a row that shipped") == 9000


def test_an_existing_release_gets_the_long_list_as_a_file_too(tmp_path):
    rc, out, edited, calls = _run_existing(tmp_path, "The maintainer's own words.\n", _GENERATED.replace("- a row\n", "- a row that shipped\n" * 9000))
    assert rc == 0, out
    (upload,) = [c for c in calls if c.startswith("release upload")]
    assert " FULL_RELEASE_NOTES.md " in upload
    assert edited.startswith("The maintainer's own words.") and "### No-telemetry re-check" in edited


def test_a_release_left_as_a_draft_is_not_reported_as_published(tmp_path):
    (tmp_path / "is_draft").touch()
    rc, out, _edited, calls = _run_existing(tmp_path, "## Open Omniscience v0.4.0\n")
    assert rc != 0 and "still a draft" in out
    assert any(c.startswith("release upload") for c in calls)


def test_the_rule_sees_what_a_whole_workflow_sets_for_its_jobs():
    publish = {"permissions": {"contents": "write"}, "steps": [{"run": "true"}]}
    for extra in ({"env": {"BASH_ENV": "dist/x"}}, {"defaults": {"run": {"shell": "python"}}}):
        assert _faults({"permissions": {"contents": "read"}, "jobs": {"publish": publish}, **extra})
    assert not _faults({"permissions": {"contents": "read"}, "jobs": {"publish": publish}})
