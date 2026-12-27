"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Every way of installing the app gets an htmldate inside the range pyproject.toml declares (registry entry ``htmldate-dates``: htmldate decides
the date an article is stored with). Two halves: pip, asked for the app's own two requirements with newer releases on offer, takes the newest
inside the range; and the pip commands of each route (install.sh with and without the lock, install.ps1, the offline bundle's build and
install) are the known ones, which ask for the project itself, the lock or the build tools. Offline: the packages on offer are empty wheels
made here.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

_ROOT = Path(__file__).resolve().parents[1]
_CORE = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
_RANGES = {r.name: str(r) for r in map(Requirement, _CORE) if r.name in ("htmldate", "trafilatura")}
#: What an index offers: (name, version, what it needs), as the real releases state it.
_ON_OFFER = [
    ("htmldate", "1.10.0", ""), ("htmldate", "1.11.0", ""), ("htmldate", "1.12.0", ""),
    ("trafilatura", "2.1.0", "htmldate>=1.10.0"), ("trafilatura", "2.2.0", "htmldate>=1.10.0"),
    ("trafilatura", "2.3.0", "htmldate>=1.11.0"), ("trafilatura", "2.4.0", "htmldate>=1.11.0"),
]


@pytest.fixture(scope="module")
def on_offer(tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("wheels")
    for name, version, needs in _ON_OFFER:
        info = f"{name}-{version}.dist-info"
        with zipfile.ZipFile(folder / f"{name}-{version}-py3-none-any.whl", "w") as wheel:
            wheel.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n" + (f"Requires-Dist: {needs}\n" if needs else ""))
            wheel.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            wheel.writestr(f"{info}/RECORD", "")
    return folder


def _resolved(on_offer: Path, *requirements: str) -> dict[str, str]:
    """What pip would install for these, from the wheels on offer alone; nothing is installed and no index is asked."""
    run = subprocess.run(
        [sys.executable, "-m", "pip", "--isolated", "install", "--dry-run", "--quiet", "--ignore-installed", "--no-index", "--find-links",
         str(on_offer), "--disable-pip-version-check", "--report", "-", *requirements],
        capture_output=True, text=True, timeout=120, check=True,
    )
    return {i["metadata"]["name"]: i["metadata"]["version"] for i in json.loads(run.stdout)["install"]}


def test_pip_takes_the_newest_release_inside_the_range(on_offer):
    assert set(_RANGES) == {"htmldate", "trafilatura"}
    assert _resolved(on_offer, *_RANGES.values()) == {"htmldate": "1.10.0", "trafilatura": "2.1.0"}
    # Without the range the same offer gives a later one, so the line above does test the range.
    assert Version(_resolved(on_offer, "trafilatura>=2.1.0", "htmldate>=1.10.0")["htmldate"]) >= Version("1.11.0")


def _code(name: str) -> str:
    """A script with its comment lines dropped and its continued lines joined."""
    text = (_ROOT / name).read_text(encoding="utf-8")
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    return re.sub(r"[\\`]\n\s*", " ", text)


def _asked_for(name: str) -> list[str]:
    """The arguments of every pip install, download or wheel command of a shell script, however pip is called."""
    code = re.sub(r'\b(?:die|warn|echo|say|step) +"[^"\n]*"', "", _code(name))  # what the script says is not what it runs
    found = re.findall(r"""pip[0-9.]*"?((?:\s+[-$]\S+)*)\s+(?:install|download|wheel)\s((?:(?!&&)[^\n;|])*)""", code)
    return [re.split(r"\s\d?>", " ".join(f"{before} {after}".split()))[0].strip() for before, after in found]


#: What a pip command of these scripts may ask for, at its end: the project (its ranges apply), the lock, the build tools, or a pin
#: file of src/cpu_fit.py (one hashed release of duckdb or numpy for an older processor, without dependencies: no range is asked again).
_PROJECT_OR_LOCK = re.compile(
    r'^(?:(?:--?(?!constraint|requirement|require-hashes)[a-z][a-z-]*(?:=\S+)?|\$pip_opts|\$PIP_OPTS|(?<=--find-links )"[^"]*"|(?<=--dest )"[^"]*"|(?<=--wheel-dir )"[^"]*") )*'
    r'(?:-e "\$spec"|-e "\." --no-deps|"\$SPEC"|--require-hashes -r "\$lock"|--no-deps --require-hashes -r "\$SRC_DIR/\$pin" </dev/null|pip setuptools wheel)$')


@pytest.mark.parametrize("script,at_least", [("install.sh", 5), ("scripts/build_offline_bundle.sh", 3), ("install-offline.sh", 0)])
def test_the_shell_routes_ask_for_the_project_or_the_lock(script, at_least):
    commands = _asked_for(script)
    assert len(commands) >= at_least, f"{script}: the search for its pip commands found only {commands}"
    assert [c for c in commands if not _PROJECT_OR_LOCK.search(c)] == []
    assert not re.search(r"htmldate|trafilatura", _code(script)), f"{script} names a package pyproject.toml has a range for"


def test_the_shell_routes_mean_this_project_by_spec():
    assert 'spec=".[$extras]"' in _code("install.sh") and 'spec="."' in _code("install.sh")
    assert 'SPEC="$SRC_DIR"' in _code("scripts/build_offline_bundle.sh") and 'SPEC="$SRC_DIR[$EXTRAS]"' in _code("scripts/build_offline_bundle.sh")


def test_the_windows_route_asks_for_the_project():
    code = _code("install.ps1")
    asked = sorted(" ".join(re.sub(r"[',]", " ", a).split()) for a in re.findall(r"pip[^\n]{0,30}\b(?:install|download|wheel)\b([^\n]*)", code))
    options = "--disable-pip-version-check"
    assert asked == sorted([f"--upgrade pip {options} --quiet", f"-e $spec {options}", f'-e ".[$ProvenExtras]" {options}'])
    assert '$spec = ".[$requested]"' in code
    assert not re.search(r"htmldate|trafilatura", code)
