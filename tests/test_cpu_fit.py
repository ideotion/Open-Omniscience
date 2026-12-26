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
        (HASWELL - {"fma", "f16c", "movbe", "abm"}, {"duckdb": "2.0.1", "numpy": "2.5.5"}, []),  # hidden by a virtual machine, and they still run
    ],
)
def test_what_a_processor_cannot_run(monkeypatch, flags, installed, expected):
    _versions(monkeypatch, **installed)
    assert [limit.name for limit, _, _ in cpu_fit.unfit(flags)] == expected


def test_the_missing_flags_are_named(monkeypatch):
    _versions(monkeypatch, duckdb="2.0.1")
    [(_, version, missing)] = cpu_fit.unfit(IVY_BRIDGE)
    assert version == "2.0.1" and missing == ("avx2", "bmi1", "bmi2")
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
assert "not used" in columnar.secure_crypto_reason()
from src.monitoring import machine_record
versions = machine_record._versions()
assert "avx2" in versions["duckdb"]["unavailable"]
assert set(versions.get("kept_off_by_processor", {{}})) == fit.BLOCKED.keys() - {{"duckdb"}}
from src.maintenance import registry
[row] = [r for r in registry.evaluate() if r["id"] == "duckdb-crypto-extension"]
assert "not used" in row["detail"], row
from src import diagnostics
report = diagnostics._Report(); diagnostics._check_components(report)
import asyncio
from src.api import _wiring
wired = []
_wiring._LOG.warning = lambda text, *args: wired.append(text % args)
import src.api.main as main
assert any("numpy cannot run on this processor" in line for line in wired) is ("numpy" in fit.BLOCKED), wired
said = []
main.logger.warning = lambda text, *args: said.append(text % args)
main._event_loop_is_stdlib = lambda loop: True
class Enough(BaseException): pass
def stop(): raise Enough
import src.database.after_shutdown as after_shutdown
after_shutdown.clear = stop  # the next step of every start, right after the line under test
async def start():
    async with main.lifespan(main.app): pass
try:
    asyncio.run(start())
except Enough:
    pass
for name in fit.BLOCKED:
    assert any(line.startswith(name + " ") and "not used" in line for line in said), said
print("app imported")
"""


@pytest.mark.parametrize(("flags", "blocked"), [(IVY_BRIDGE, {"duckdb"}), (OLDEST, {"duckdb", "numpy"})])
def test_the_app_imports_without_the_libraries_this_processor_cannot_run(tmp_path, flags, blocked):
    code = _CHILD.format(file=str(REPO / "src" / "cpu_fit.py"), flags=sorted(flags), blocked=blocked)
    env = {**os.environ, "OO_DATA_DIR": str(tmp_path), "PYTHONPATH": str(REPO)}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=REPO, env=env, timeout=300)
    assert done.returncode == 0 and "app imported" in done.stdout, done.stderr[-3000:]
    doctor = [line for line in done.stdout.splitlines() if "Processor" in line]
    assert len(doctor) == len(blocked) and all(any(name in line for line in doctor) for name in blocked)
    assert ("Analysis tools" in done.stdout) is ("numpy" not in blocked)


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


def test_the_flags_of_this_machine_are_read():
    """The path and the machine names are the real ones: a wrong one blocks nothing, anywhere, in silence."""
    if not (sys.platform.startswith("linux") and cpu_fit.platform.machine() == "x86_64"):
        pytest.skip("Linux on x86-64 only")
    assert {"sse", "sse2"} <= cpu_fit.cpu_flags()


def test_pins_prints_the_file_of_each_library_and_the_installer_asks_with_that_word(monkeypatch, capsys):
    monkeypatch.setattr(cpu_fit, "cpu_flags", lambda: OLDEST)
    _versions(monkeypatch, duckdb="2.0.1", numpy="2.5.5")
    assert cpu_fit.main(["--pins"]) == 0
    printed = capsys.readouterr().out.split()
    assert printed == ["configs/older_cpu_duckdb.txt", "configs/older_cpu_numpy.txt"] and all((REPO / p).is_file() for p in printed)
    asked = re.findall(r'python -I "\$SRC_DIR/(\S+)" (--\w+)', (REPO / "install.sh").read_text(encoding="utf-8"))
    assert asked == [("src/cpu_fit.py", "--pins")] * 2  # the online step, and the offline route's warning
    asked = re.findall(r'-I "\$DIR/(\S+)" (--\w+)', (REPO / "scripts" / "launch.sh").read_text(encoding="utf-8"))
    assert asked == [("src/cpu_fit.py", "--probe")]


def _probe(monkeypatch, codes, blocked=()):
    seen = []

    def run(cmd, **kw):
        seen.append(kw["env"])
        name = next(n for n, code in cpu_fit._PROBES.items() if code == cmd[-1])
        if name == "uvloop":
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, codes.get(name, 0))

    monkeypatch.setattr(cpu_fit.subprocess, "run", run)
    monkeypatch.setattr(cpu_fit, "_no_core_dumps", lambda: seen.append("guarded"))
    monkeypatch.setattr(cpu_fit, "unfit", lambda: [(limit, "", ()) for limit in cpu_fit.LIMITS if limit.name in blocked])
    died = cpu_fit.probe()
    assert seen[0] == "guarded"  # before the first child
    return died, seen[1:]


@pytest.mark.skipif(sys.platform == "win32", reason="the launcher that runs it is POSIX")
def test_the_probe_turns_core_dumps_off_with_the_apps_own_guard():
    code = (
        "import resource, runpy\n"
        "hard = resource.getrlimit(resource.RLIMIT_CORE)[1]\n"
        f"runpy.run_path({str(REPO / 'src' / 'cpu_fit.py')!r})['_no_core_dumps']()\n"
        "print(resource.getrlimit(resource.RLIMIT_CORE) == ((1, 1) if hard else (0, 0)))\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert done.stdout == "True\n", done.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="the launcher that runs it is POSIX")
def test_probe_names_only_what_dies_of_an_illegal_instruction(monkeypatch, capsys):
    from src.monitoring.secret_scrub import HELD_ENV_VARS

    assert cpu_fit.HELD_ENV_VARS == HELD_ENV_VARS
    for name in HELD_ENV_VARS:
        monkeypatch.setenv(name, "a made-up passphrase")
    monkeypatch.setenv("OO_TEST_KEEP", "kept")
    died, seen = _probe(monkeypatch, {"pandas": 1, "lxml": -4, "regex": -11, "PIL": 132})
    assert died == ["lxml", "PIL"]
    assert len(seen) == len(cpu_fit._PROBES) and all("OO_TEST_KEEP" in env and not set(HELD_ENV_VARS) & env.keys() for env in seen)
    _versions(monkeypatch, pillow="13.0.0")
    monkeypatch.setattr(cpu_fit, "probe", lambda: died)
    assert cpu_fit.main(["--probe"]) == 0 and capsys.readouterr().out == "lxml\nPIL 13.0.0\n"


@pytest.mark.skipif(sys.platform == "win32", reason="the launcher that runs it is POSIX")
def test_probe_leaves_out_what_the_app_keeps_off_and_what_only_falls_with_numpy(monkeypatch):
    every = {**dict.fromkeys(("numpy", "duckdb", *cpu_fit._NEED_NUMPY, "regex"), -4)}
    assert _probe(monkeypatch, every)[0] == ["numpy", "duckdb", "regex"]
    assert _probe(monkeypatch, every, blocked=("numpy", "duckdb"))[0] == ["regex"]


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
    assert (f"--no-deps --require-hashes -r {REPO}/{pins}\n" in done.stdout) is bool(pins)
    assert ("WARN" in done.stdout) is bool(pip_status)


@needs_bash
@pytest.mark.parametrize("pins", ["", "configs/older_cpu_duckdb.txt"])
def test_the_offline_route_says_when_the_bundle_holds_a_library_this_processor_cannot_run(tmp_path, pins):
    fake = tmp_path / "python"
    fake.write_text(f'#!/bin/sh\ncase "$*" in *--pins) [ -z "{pins}" ] || echo "{pins}" ;; esac\n', encoding="utf-8")
    fake.chmod(0o755)
    script = (
        "set -euo pipefail\nBOLD=''; RST=''; DIM=''; say(){ :; }; step(){ :; }; ok(){ :; }; warn(){ echo \"WARN $*\"; }\n"
        + _shell_function("_pip_install_offline") + f'SRC_DIR="{REPO}"; OFFLINE_BUNDLE="{tmp_path}"; _pip_install_offline "."; echo DONE\n'
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "XDG_CACHE_HOME": str(tmp_path), "OO_SKIP_PIP": "0"}
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0 and done.stdout.endswith("DONE\n"), done.stderr
    assert ("cannot run a library in the bundle" in done.stdout) is bool(pins)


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
    for output, said in (("duckdb 2.0.1", "duckdb 2.0.1"), ("", "None of the libraries tried here ended that way")):
        python.write_text(f'#!/bin/sh\n[ -z "$OO_DB_PASSPHRASE$OO_KEY_PASSPHRASE" ] || echo LEAKED\necho "{output}"\n', encoding="utf-8")
        python.chmod(0o755)
        script = f'set -euo pipefail\nbold=""; rst=""; status=132; DIR="{tmp_path}"\n{block.group(0)}'
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "OO_DB_PASSPHRASE": "made-up", "OO_KEY_PASSPHRASE": "made-up"})
        assert done.returncode == 0 and said in done.stdout and "LEAKED" not in done.stdout, done.stderr
