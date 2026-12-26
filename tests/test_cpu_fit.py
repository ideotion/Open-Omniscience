"""A library built for a newer processor never ends the app: src/cpu_fit.py, its use in install.sh and in scripts/launch.sh.

The field case (2026-12-26): duckdb 2.0.1 on an Ivy Bridge laptop, exit 132 within two minutes of every start."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from src import cpu_fit

REPO = Path(__file__).resolve().parent.parent
IVY_BRIDGE = frozenset(["sse", "sse2", "pni", "ssse3", "cx16", "sse4_1", "sse4_2", "popcnt", "avx", "f16c", "lahf_lm"])
OLDEST = frozenset(["sse", "sse2", "pni"])
HASWELL = IVY_BRIDGE | {"abm", "avx2", "bmi1", "bmi2", "fma", "movbe"}
needs_bash = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="POSIX shell; needs bash")


def _versions(monkeypatch, **installed):
    monkeypatch.setattr(cpu_fit, "_version", installed.get)


@pytest.mark.parametrize(
    ("flags", "installed", "expected"),
    [
        (IVY_BRIDGE, {"duckdb": "2.0.1", "numpy": "2.5.5"}, ["duckdb"]),  # the field machine
        (IVY_BRIDGE, {"duckdb": "1.5.6", "numpy": "2.5.5"}, []),
        (IVY_BRIDGE, {"duckdb": "2.1.0.dev2612201304"}, ["duckdb"]),
        (OLDEST, {"duckdb": "2.0.1", "numpy": "2.4.0"}, ["duckdb", "numpy"]),
        (OLDEST, {"duckdb": "1.5.6", "numpy": "2.3.5"}, []),
        (OLDEST, {}, []),
        (OLDEST, {"duckdb": "unreadable"}, []),
        (HASWELL, {"duckdb": "2.0.1", "numpy": "2.5.5"}, []),
    ],
)
def test_what_a_processor_cannot_run(monkeypatch, flags, installed, expected):
    _versions(monkeypatch, **installed)
    assert [limit.name for limit, _, _ in cpu_fit.unfit(flags)] == expected


def test_the_missing_flags_are_named(monkeypatch):
    _versions(monkeypatch, duckdb="2.0.1")
    [(_, version, missing)] = cpu_fit.unfit(IVY_BRIDGE)
    assert version == "2.0.1" and missing == ("abm", "avx2", "bmi1", "bmi2", "fma", "movbe")
    assert "avx2" in cpu_fit.sentence("duckdb", version, missing)


def test_flags_are_read_from_the_first_processor_and_unknown_is_never_a_block(tmp_path, monkeypatch):
    info = tmp_path / "cpuinfo"
    info.write_text("processor\t: 0\nflags\t\t: sse sse2 avx\n\nprocessor\t: 1\nflags\t\t: other\n", encoding="utf-8")
    assert cpu_fit.cpu_flags(str(info)) == {"sse", "sse2", "avx"}
    info.write_text("processor\t: 0\nflags\t\t:\n", encoding="utf-8")
    assert cpu_fit.cpu_flags(str(info)) is None
    assert cpu_fit.cpu_flags(str(tmp_path / "absent")) is None
    info.write_text("flags\t\t: sse " + "x" * cpu_fit._CPUINFO_CHARS + "\n", encoding="utf-8")  # cut by the bound: unknown, never half a list
    assert cpu_fit.cpu_flags(str(info)) is None
    _versions(monkeypatch, duckdb="2.0.1", numpy="2.5.5")
    monkeypatch.setattr(cpu_fit, "cpu_flags", lambda: None)
    assert cpu_fit.unfit() == []


@pytest.mark.parametrize(("system", "machine"), [("darwin", "x86_64"), ("win32", "AMD64"), ("linux", "aarch64")])
def test_only_linux_on_x86_64_is_read(monkeypatch, system, machine):
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(cpu_fit.platform, "machine", lambda: machine)
    assert cpu_fit.cpu_flags() is None


_CHILD = """
import importlib.machinery, sys, types
# cpu_fit is loaded and told which processor this is BEFORE src runs it: src/__init__.py then does what it does on that machine
loader = importlib.machinery.SourceFileLoader("src.cpu_fit", {file!r})
fit = types.ModuleType("src.cpu_fit"); fit.__file__ = {file!r}; sys.modules["src.cpu_fit"] = fit; loader.exec_module(fit)
fit.cpu_flags = lambda path=None: frozenset({flags!r})
fit._version = {{"duckdb": "2.0.1", "numpy": "2.5.5"}}.get
import src
assert set(fit.BLOCKED) == {blocked!r}, fit.BLOCKED
for name in fit.BLOCKED:
    try:
        __import__(name)
    except ImportError:
        continue
    raise SystemExit(name + " was imported")
from src.analytics import columnar
assert columnar.duckdb_available() is False
assert "newer processor" in columnar.secure_crypto_reason()
from src.monitoring import machine_record
assert "avx2" in machine_record._duckdb_version()["unavailable"]
import src.api.main
print("app imported")
"""


@pytest.mark.parametrize(("flags", "blocked"), [(IVY_BRIDGE, {"duckdb"}), (OLDEST, {"duckdb", "numpy"})])
def test_the_app_imports_without_the_libraries_this_processor_cannot_run(tmp_path, flags, blocked):
    code = _CHILD.format(file=str(REPO / "src" / "cpu_fit.py"), flags=sorted(flags), blocked=blocked)
    env = {**os.environ, "OO_DATA_DIR": str(tmp_path), "PYTHONPATH": str(REPO)}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=REPO, env=env, timeout=300)
    assert done.returncode == 0 and "app imported" in done.stdout, done.stderr[-3000:]


def test_a_library_already_loaded_is_left_alone(monkeypatch):
    loaded = object()
    monkeypatch.setitem(sys.modules, "duckdb", loaded)
    monkeypatch.setattr(cpu_fit, "BLOCKED", {})
    monkeypatch.setattr(cpu_fit, "cpu_flags", lambda: IVY_BRIDGE)
    _versions(monkeypatch, duckdb="2.0.1")
    cpu_fit.install()
    assert sys.modules["duckdb"] is loaded and cpu_fit.BLOCKED == {}


def test_each_pin_is_one_hashed_release_below_its_limit_and_inside_the_declared_range():
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = [d for group in project["optional-dependencies"].values() for d in group]
    for limit in cpu_fit.LIMITS:
        text = (REPO / limit.pin).read_text(encoding="utf-8")
        [(name, major, minor)] = re.findall(r"^([a-z]+)==(\d+)\.(\d+)", text, re.M)
        assert name == limit.name and (int(major), int(minor)) < limit.since
        assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", text)) >= 2  # Python 3.13 and 3.14
        floors = [re.fullmatch(rf"{name}>=(\d+)\.(\d+)", d) for d in declared]
        assert [f for f in floors if f] and all((int(f[1]), int(f[2])) <= (int(major), int(minor)) for f in floors if f)


def test_probe_names_only_what_dies_of_an_illegal_instruction():
    codes = {"import pandas": 1, "import lxml.etree": -4, "import regex": -11}

    def run(cmd, **_):
        if cmd[-1] == "import uvloop":
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, codes.get(cmd[-1], 0))

    assert cpu_fit.probe(run) == ["lxml"]


def _shell_function(name: str) -> str:
    found = re.search(rf"\n{name}\(\) \{{.*?\n\}}\n", (REPO / "install.sh").read_text(encoding="utf-8"), re.S)
    assert found, name
    return found.group(0)


@needs_bash
@pytest.mark.parametrize(("pins", "pip_status"), [("", 0), ("configs/older_cpu_duckdb.txt", 0), ("configs/older_cpu_duckdb.txt", 1)])
def test_the_installer_installs_a_named_pin_and_never_fails_for_it(tmp_path, pins, pip_status):
    fake = tmp_path / "python"
    fake.write_text(f'#!/bin/sh\ncase "$*" in *--pins) [ -z "{pins}" ] || echo "{pins}" ;; *) echo "PIP $*"; exit {pip_status} ;; esac\n', encoding="utf-8")
    fake.chmod(0o755)
    script = (
        "set -euo pipefail\nstep(){ :; }; ok(){ echo OK; }; warn(){ echo WARN; }\n" + _shell_function("_fit_libraries_to_processor")
        + f'SRC_DIR="{REPO}"; _fit_libraries_to_processor "--retries 5" "{tmp_path}"; echo DONE\n'
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0 and done.stdout.endswith("DONE\n"), done.stderr
    assert ("--no-deps --require-hashes -r" in done.stdout) is bool(pins)
    assert ("WARN" in done.stdout) is bool(pip_status)


def test_both_install_routes_ask_for_the_processor():
    body = _shell_function("pip_install")
    assert body.count('_fit_libraries_to_processor "$pip_opts" "$pip_tmp"') == 2


@needs_bash
def test_the_launcher_names_the_library_after_exit_132(tmp_path):
    source = (REPO / "scripts" / "launch.sh").read_text(encoding="utf-8")
    block = re.search(r'            if \[ "\$status" = 132 \].*?\n            fi\n', source, re.S)
    assert block and source.index('case "$status" in\n                137)') < block.start() < source.index('read -r -p "Press Enter to close this window..."')
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "cpu_fit.py").write_text("", encoding="utf-8")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    for output, said in (("duckdb 2.0.1", "duckdb 2.0.1"), ("", "None of the libraries fails on its own")):
        python.write_text(f'#!/bin/sh\necho "{output}"\n', encoding="utf-8")
        python.chmod(0o755)
        script = f'set -euo pipefail\nbold=""; rst=""; status=132; DIR="{tmp_path}"\n{block.group(0)}'
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0 and said in done.stdout, done.stderr
