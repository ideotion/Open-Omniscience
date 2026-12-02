"""
Tests for the vLLM lifecycle module (B2, 2026-07-24 field-feedback Session B):
detect / install / start / stop / context auto-tune. No real subprocess, GPU,
or vLLM package is ever touched -- every runner/Popen is injected, matching
this project's own precedent for the Ollama binary installer
(``tests/test_llm_installer.py``, which the app itself can only fixture-test
in a sandbox with no GPU either).
"""

from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path

import pytest

from src.llm import vllm_lifecycle as V
from src.safety import file_lock
from tests.os_scope import scope_os


class FakeCtx:
    def __init__(self, stop_after: int | None = None):
        self._stop_after = stop_after
        self._calls = 0
        self.details: list[str] = []

    @property
    def stopping(self) -> bool:
        self._calls += 1
        return self._stop_after is not None and self._calls > self._stop_after

    def set_progress(self, *, done=None, total=None, detail=None) -> None:
        if detail is not None:
            self.details.append(detail)


@pytest.fixture(autouse=True)
def _isolate_venv(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_VLLM_VENV_DIR", str(tmp_path / "vllm_venv"))
    # data_dir() too, since 2026-08-06: the start journal and the preserved
    # failed-start logs moved OUT of the venv so a vLLM reinstall cannot delete
    # them. Isolating only the venv would leave every start test writing into the
    # session-wide data dir and polluting whatever ran next.
    monkeypatch.setattr(V, "data_dir", lambda: tmp_path / "data")
    # start() asks vLLM's real port whether something holds it before it spawns. The port
    # is not this file's subject, and a test on a parallel worker (or a developer's own
    # server) can hold it, so the probe answers "free" here. The port refusal is
    # tests/test_vllm_port_collision.py's subject.
    monkeypatch.setattr(
        V, "port_occupant", lambda **kw: {"state": "free", "port": 0, "detail": "stubbed: free"}
    )
    V._proc = None
    # V3: the journal's disable flag is a MODULE GLOBAL -- reset it, or the
    # write-failure test silently disables recording for every later test.
    V._history_disabled = False
    V._history_disabled_reason = None
    yield
    V._proc = None
    V._history_disabled = False
    V._history_disabled_reason = None


def _allow_install(monkeypatch, *, ram=32 * 1024**3, free=200 * 1024**3, ram_backed=False):
    """Open every refusal gate so a test can reach the pip phase, with the V2
    resource probes stubbed at MODULE level -- production code still calls them,
    so this is not a parameter-injected double bypassing the real path."""
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)
    monkeypatch.setattr(
        "src.llm.backend.detect_gpu", lambda: {"available": True, "vram_mb": 8192}
    )
    monkeypatch.setattr(V, "_total_ram_bytes", lambda: ram)
    monkeypatch.setattr(V, "_free_disk_bytes", lambda p: free)
    monkeypatch.setattr(V, "_filesystem_type_of", lambda p: "tmpfs" if ram_backed else "ext4")


def _fake_venv(with_pip=True):
    V.venv_python().parent.mkdir(parents=True, exist_ok=True)
    V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    if with_pip:
        V.venv_bin("pip").write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")


# --------------------------------------------------------------------------- #
# install marker + is_installed()
# --------------------------------------------------------------------------- #
def test_not_installed_when_the_venv_is_absent():
    assert V.is_installed() is False
    assert V.install_info() is None


def test_is_installed_requires_both_marker_and_python():
    V.venv_dir().mkdir(parents=True)
    V._write_marker("0.25.1")
    # marker exists but no venv python -> still not installed (honest).
    assert V.is_installed() is False
    V.venv_python().parent.mkdir(parents=True, exist_ok=True)
    V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    assert V.is_installed() is True
    info = V.install_info()
    assert info["version"] == "0.25.1"
    assert isinstance(info["installed_at"], float)


# --------------------------------------------------------------------------- #
# platform_support() -- vLLM ships Linux-only wheels; a non-Linux host must be
# refused honestly rather than left to a doomed pip install (the "vllm install
# fails" symptom, root-caused: no OS check existed anywhere in this module).
# --------------------------------------------------------------------------- #
def test_platform_support_is_true_on_linux(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    support = V.platform_support()
    assert support == {"os": "linux", "arch": "x86_64", "supported": True}


def test_platform_support_is_false_on_windows(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    support = V.platform_support()
    assert support["supported"] is False
    assert support["os"] == "windows"
    assert "Linux wheels" in support["reason"]
    assert "Ollama" in support["reason"]


def test_platform_support_is_false_on_macos(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    support = V.platform_support()
    assert support["supported"] is False
    assert support["os"] == "darwin"


def test_install_job_refuses_on_a_non_linux_host_before_any_gpu_check(monkeypatch):
    """The exact real-world failure mode: a Windows machine WITH an NVIDIA GPU
    (nvidia-smi exists on Windows too) must be refused for the PLATFORM reason,
    not sail through the GPU gate into a doomed pip install."""
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)
    monkeypatch.setattr(
        "src.llm.backend.detect_gpu", lambda: {"available": True, "vram_mb": 8192}
    )
    with pytest.raises(V.VllmUnsupportedError, match="Linux wheels"):
        V.run_install_job(FakeCtx())


def test_status_discloses_platform_support(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    st = V.status()
    assert st["platform"]["supported"] is False


# --------------------------------------------------------------------------- #
# compute_server_args -- the context auto-tune math (pure, disclosed method)
# --------------------------------------------------------------------------- #
def test_compute_server_args_no_vram_reading_is_a_conservative_default():
    args = V.compute_server_args(None)
    assert args["max_model_len"] == 4096
    assert 0 < args["gpu_memory_utilization"] <= 1
    assert "method" in args and "caveat" in args


def test_compute_server_args_scales_with_vram():
    """AMENDED 2026-08-02. This asserted ``large >= small``, which a CONSTANT
    satisfies -- and the value was a constant: every card from 6 GB to 80 GB got
    max_model_len 32768, because the token estimate was ~1000x too generous and the
    cap decided every machine. The test passed for years while the function did not
    scale at all and its published method string said it did. Strict inequality is
    the whole point."""
    small = V.compute_server_args(8192)   # 8 GB
    large = V.compute_server_args(24576)  # 24 GB
    assert large["max_model_len"] > small["max_model_len"], (
        "a bigger card must buy more context -- equality means the cap is deciding"
    )
    assert 0 < small["gpu_memory_utilization"] <= 0.95
    assert 0 < large["gpu_memory_utilization"] <= 0.95


def test_compute_server_args_operator_override_is_honoured_verbatim():
    args = V.compute_server_args(8192, max_model_len_override=1234, gpu_memory_utilization_override=0.42)
    assert args["max_model_len"] == 1234
    assert args["gpu_memory_utilization"] == 0.42
    assert "override" in args["method"]


# --------------------------------------------------------------------------- #
# server_argv -- pure command-line construction
# --------------------------------------------------------------------------- #
def test_server_argv_falls_back_to_module_invocation_without_the_console_script():
    argv = V.server_argv("my-model", port=8000)
    assert str(V.venv_python()) in argv
    assert "vllm.entrypoints.openai.api_server" in argv
    assert "--model" in argv and "my-model" in argv
    assert "--host" in argv and "127.0.0.1" in argv
    assert "--port" in argv and "8000" in argv


def test_server_argv_prefers_the_console_script_when_present():
    V.venv_bin("vllm").parent.mkdir(parents=True, exist_ok=True)
    V.venv_bin("vllm").write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    argv = V.server_argv("my-model")
    assert argv[0] == str(V.venv_bin("vllm"))
    assert argv[1:3] == ["serve", "my-model"]


def test_server_argv_includes_context_flags_when_given():
    argv = V.server_argv("m", max_model_len=2048, gpu_memory_utilization=0.5)
    assert "--max-model-len" in argv and "2048" in argv
    assert "--gpu-memory-utilization" in argv and "0.5" in argv


def test_server_argv_carries_enforce_eager_only_when_asked():
    """A bare switch: present when asked, ABSENT otherwise. The negative half is the
    load-bearing one -- a flag appended unconditionally would slow every card."""
    assert "--enforce-eager" in V.server_argv("m", port=1, enforce_eager=True)
    assert "--enforce-eager" not in V.server_argv("m", port=1)


# --------------------------------------------------------------------------- #
# enforce_eager -- skip CUDA-graph capture where the card cannot spare the pool
# --------------------------------------------------------------------------- #
def test_a_small_card_skips_cuda_graph_capture_and_a_large_one_keeps_it():
    """Field report 2026-08-04: capture died with cudaErrorMemoryAllocation at 86% of
    51 graphs on an 8 GiB card. Eager mode costs decode speed; a failed capture costs
    a server that never starts, and only the small card faces that trade.

    THE NEGATIVE HALF IS THE POINT: a large card must KEEP capture. A guard that fired
    everywhere would read as conservative while quietly slowing hardware that can
    comfortably afford the pool -- a fabricated cost, the mirror of a fabricated pass."""
    assert V.compute_server_args(8188)["enforce_eager"] is True, "the measured failure"
    assert V.compute_server_args(24576)["enforce_eager"] is False
    assert V.compute_server_args(81920)["enforce_eager"] is False


def test_the_eager_threshold_is_a_real_boundary_not_an_always_on_switch():
    """Pins that the rule actually TURNS somewhere between the two cases above, so a
    future edit cannot collapse it to a constant while both assertions still pass."""
    on = [mb for mb in (4096, 8192, 10240, 12288, 16384, 24576)
          if V.compute_server_args(mb)["enforce_eager"]]
    assert on and len(on) < 6, f"eager must be applied to some cards and not others: {on}"
    # ...and it must be the SMALL ones, in one contiguous run from the bottom.
    assert on == [4096, 8192, 10240]


def test_an_unreadable_card_skips_capture_rather_than_assuming_it_fits():
    """Consistent with the same branch's conservative context numbers: a card we cannot
    measure could be a small one, and the small card is the case that fails to start.
    The method must SAY that, so the value never reads as a measurement."""
    args = V.compute_server_args(None)
    assert args["enforce_eager"] is True
    assert "unreadable" in args["method"]


def test_an_operator_can_force_cuda_graphs_on_or_off():
    """An explicit choice is never second-guessed in either direction, and the method
    stops claiming a VRAM derivation the moment the operator decides instead."""
    forced_off = V.compute_server_args(8192, enforce_eager_override=False)
    assert forced_off["enforce_eager"] is False
    forced_on = V.compute_server_args(81920, enforce_eager_override=True)
    assert forced_on["enforce_eager"] is True
    both = V.compute_server_args(
        8192, max_model_len_override=1, gpu_memory_utilization_override=0.5
    )
    assert "operator override" in both["method"]
    # ...but enforce_eager was NOT overridden there, and the method must not pretend
    # otherwise: it says how that third value was actually reached.
    assert "CUDA-graph capture skipped" in both["method"]


# --------------------------------------------------------------------------- #
# One card, two backends: the budget follows FREE memory, not the card's size
# --------------------------------------------------------------------------- #
def test_a_missing_free_reading_leaves_the_budget_exactly_as_it_was():
    """THE TWIN, and the one that protects every machine that is not the field case:
    an unread free figure must not be treated as "nothing free". Byte-identical to the
    total-derived answer, so passing None can never narrow anything."""
    assert V.compute_server_args(8188) == V.compute_server_args(8188, vram_free_mb=None)


def test_memory_another_process_holds_is_not_offered_to_vllm():
    """Field report 2026-08-05: Ollama sat on ~4 GB of an 8 GB card while vLLM sized a
    budget for the whole thing, asked for more than existed, and exited 1 -- with the
    card never saturated, because vLLM refuses that request before filling anything."""
    whole = V.compute_server_args(8188)
    shared = V.compute_server_args(8188, vram_free_mb=3700)
    assert shared["gpu_memory_utilization"] < whole["gpu_memory_utilization"]
    assert shared["max_model_len"] <= whole["max_model_len"]
    # The fraction is of the TOTAL (vLLM's own unit), so the request must fit the free
    # memory that was actually measured.
    assert shared["gpu_memory_utilization"] * 8188 <= 3700


def test_the_narrowed_numbers_say_they_describe_a_shared_card():
    """A budget computed for 3.6 GB must not read as this card's capability."""
    m = V.compute_server_args(8188, vram_free_mb=3700)["method"]
    assert "NARROWED" in m and "3.6 GB of 8.0 GB" in m


def test_ordinary_driver_overhead_is_not_reported_as_a_shared_card():
    """The other twin. A card is never exactly as free as it is large, so a threshold
    of "any gap at all" would print the shared-card warning on every healthy machine
    and teach the operator to ignore it."""
    m = V.compute_server_args(8188, vram_free_mb=8100)["method"]
    assert "NARROWED" not in m


def test_a_full_card_yields_a_small_budget_rather_than_a_comfortable_looking_one():
    """The 0.50 floor exists to stop an UNMEASURED guess collapsing; applying it to a
    real reading would floor the request back above what is free -- reinstating the
    exact ask vLLM refuses. `start()` turns the small number into a named refusal."""
    assert V.compute_server_args(8188, vram_free_mb=1000)["gpu_memory_utilization"] < 0.5
    # ...but the unmeasured path keeps its floor.
    assert V.compute_server_args(4096)["gpu_memory_utilization"] >= 0.5


def test_max_num_seqs_is_absent_unless_asked_for():
    """Derived from the app's own concurrency at the call site, never invented here."""
    assert "max_num_seqs" not in V.compute_server_args(8188)
    assert V.compute_server_args(8188, max_num_seqs=4)["max_num_seqs"] == 4
    assert "--max-num-seqs" not in V.server_argv("m", port=1)
    argv = V.server_argv("m", port=1, max_num_seqs=4)
    assert argv[argv.index("--max-num-seqs") + 1] == "4"


# --------------------------------------------------------------------------- #
# start() -- refuses on CPU-only machines, refuses when not installed
# --------------------------------------------------------------------------- #
def test_start_refuses_when_not_installed(monkeypatch):
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": True})
    with pytest.raises(V.VllmLifecycleError):
        V.start("m")


def test_start_refuses_on_a_cpu_only_machine(monkeypatch, tmp_path):
    V.venv_python().parent.mkdir(parents=True, exist_ok=True)
    V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    V._write_marker("0.25.1")
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": False})
    with pytest.raises(V.VllmUnsupportedError):
        V.start("m")


def test_start_launches_the_subprocess_when_gpu_is_present(monkeypatch):
    V.venv_python().parent.mkdir(parents=True, exist_ok=True)
    V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    V._write_marker("0.25.1")
    monkeypatch.setattr(
        "src.llm.backend.detect_gpu", lambda: {"available": True, "vram_mb": 8192}
    )
    monkeypatch.setattr(V, "is_running", lambda: False)

    calls = {}

    class _FakeProc:
        def poll(self):
            return None

    def fake_popen(argv, **kw):
        calls["argv"] = argv
        return _FakeProc()

    result = V.start("my/model", popen=fake_popen)
    assert result["started"] is True
    assert "my/model" in calls["argv"]
    assert V.process_alive() is True


@pytest.mark.parametrize("vram_mb,expect_eager", [(8192, True), (24576, False)])
def test_start_puts_the_computed_eager_decision_on_the_real_command_line(
    monkeypatch, vram_mb, expect_eager
):
    """The wiring, driven through the production path rather than asserted against the
    source: a decision computed and then never passed to the subprocess would leave
    compute_server_args' tests green while the server still captured graphs."""
    V.venv_python().parent.mkdir(parents=True, exist_ok=True)
    V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    V._write_marker("0.25.1")
    monkeypatch.setattr(
        "src.llm.backend.detect_gpu", lambda: {"available": True, "vram_mb": vram_mb}
    )
    monkeypatch.setattr(V, "is_running", lambda: False)

    seen = {}

    class _FakeProc:
        pid = 4242

        def poll(self):
            return None

    def fake_popen(argv, **kw):
        seen["argv"] = argv
        return _FakeProc()

    out = V.start("my/model", popen=fake_popen)
    assert out["server_args"]["enforce_eager"] is expect_eager
    assert ("--enforce-eager" in seen["argv"]) is expect_eager


def test_start_is_a_no_op_when_already_running(monkeypatch):
    V.venv_python().parent.mkdir(parents=True, exist_ok=True)
    V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    V._write_marker("0.25.1")
    monkeypatch.setattr(
        "src.llm.backend.detect_gpu", lambda: {"available": True, "vram_mb": 8192}
    )
    monkeypatch.setattr(V, "is_running", lambda: True)
    result = V.start("m", popen=lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not launch")))
    assert result["started"] is False


# --------------------------------------------------------------------------- #
# stop()
# --------------------------------------------------------------------------- #
def test_stop_when_nothing_is_tracked():
    assert V.stop()["stopped"] is False


def test_stop_terminates_the_tracked_process():
    class _FakeProc:
        def __init__(self):
            self.terminated = False

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

    V._proc = _FakeProc()
    result = V.stop()
    assert result["stopped"] is True
    assert V._proc is None


# --------------------------------------------------------------------------- #
# run_install_job -- consented, streamed, marker written only on success
# --------------------------------------------------------------------------- #
def test_install_job_refuses_under_airplane_mode(monkeypatch):
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: True)
    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(FakeCtx())


def test_install_job_refuses_on_a_cpu_only_machine(monkeypatch):
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": False})
    with pytest.raises(V.VllmUnsupportedError):
        V.run_install_job(FakeCtx())


def test_install_job_writes_the_marker_only_on_a_successful_exit(monkeypatch):
    _allow_install(monkeypatch)
    # Pretend the venv (with its pip) already exists -- skip the `python -m venv` phase.
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "Collecting vllm==0.25.1"
        yield "Successfully installed vllm-0.25.1"
        yield "__exit__ 0"

    result = V.run_install_job(FakeCtx(), version="0.25.1", runner=fake_runner)
    assert result["installed"] is True
    assert V.is_installed() is True
    assert V.install_info()["version"] == "0.25.1"


def test_install_job_never_writes_a_marker_on_a_failed_exit(monkeypatch):
    # Isolated from the host OS (platform_support() is tested on its own,
    # above) -- this test's own subject is the pip-exit-code -> no-marker
    # behaviour, which must be exercised regardless of the CI runner's OS.
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "ERROR: could not find a version that satisfies the requirement"
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(FakeCtx(), version="0.25.1", runner=fake_runner)
    assert V.is_installed() is False  # a failed install leaves NO marker


def test_install_job_creates_the_venv_first_when_absent(monkeypatch):
    _allow_install(monkeypatch)
    seen_argvs = []

    def fake_runner(argv, env=None, should_stop=None):
        seen_argvs.append(argv)
        if "venv" in argv:
            # Simulate venv creation actually producing a python binary, so the
            # subsequent pip-install phase's own venv_bin("pip") lookup is moot
            # here (the fake pip call below never actually touches disk).
            V.venv_python().parent.mkdir(parents=True, exist_ok=True)
            V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
            V.venv_bin("pip").write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
            yield "__exit__ 0"
            return
        yield "Successfully installed vllm-0.25.1"
        yield "__exit__ 0"

    result = V.run_install_job(FakeCtx(), version="0.25.1", runner=fake_runner)
    assert result["installed"] is True
    assert any("venv" in a for a in seen_argvs)


def test_install_job_honours_a_cancel_between_venv_and_pip(monkeypatch):
    _allow_install(monkeypatch)

    def fake_runner(argv, env=None, should_stop=None):
        yield "creating venv"
        yield "__exit__ 0"

    ctx = FakeCtx(stop_after=0)
    result = V.run_install_job(ctx, version="0.25.1", runner=fake_runner)
    assert result["state"] == "cancelled"
    assert V.is_installed() is False


# --------------------------------------------------------------------------- #
# V1 (2026-07-29): TMPDIR must point at the INSTALL VOLUME, never the ambient
# /tmp. On Qubes /tmp is a RAM-backed tmpfs, so unpacking vLLM's 5-10 GB of
# torch/CUDA wheels there dies with Errno 28 WHILE df reports hundreds of free
# GB -- a RECURRENCE of the fix already made for install.sh:pip_install.
# --------------------------------------------------------------------------- #
def test_default_runner_forwards_env_to_the_real_subprocess(monkeypatch):
    """Drives the REAL _default_runner with Popen monkeypatched -- a runner
    DOUBLE would bypass the production path this fix actually lives in."""
    seen = {}

    class _FakeProc:
        def __init__(self):
            self.stdout = io.StringIO("hello\n")

        def wait(self):
            return 0

    def _fake_popen(argv, **kw):
        seen.update(kw)
        seen["argv"] = argv
        return _FakeProc()

    monkeypatch.setattr(V.subprocess, "Popen", _fake_popen)
    out = list(V._default_runner(["/bin/true"], {"TMPDIR": "/data/x"}))
    assert out == ["hello", "__exit__ 0"]
    assert seen["env"] == {"TMPDIR": "/data/x"}


def test_default_runner_without_env_is_byte_identical_inherit_behaviour(monkeypatch):
    """env defaults to None == Popen's inherit-the-ambient-environment, i.e.
    unchanged for every other caller."""
    seen = {}

    class _FakeProc:
        def __init__(self):
            self.stdout = io.StringIO("")

        def wait(self):
            return 0

    monkeypatch.setattr(
        V.subprocess, "Popen", lambda argv, **kw: (seen.update(kw), _FakeProc())[1]
    )
    list(V._default_runner(["/bin/true"]))
    assert seen["env"] is None


def test_install_points_pip_tmpdir_at_the_install_volume_not_the_ambient_tmpdir(monkeypatch):
    # The ambient TMPDIR is the thing that kills the install on Qubes (a small
    # RAM-backed /tmp). Set it explicitly so the redirect is proven against a
    # REAL ambient value rather than whatever this runner happens to have.
    monkeypatch.setenv("TMPDIR", "/tmp")
    _allow_install(monkeypatch)
    _fake_venv()
    envs = []

    def fake_runner(argv, env=None, should_stop=None):
        envs.append(env)
        yield "__exit__ 0"

    V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    assert envs and all(e is not None for e in envs), "every install subprocess gets an env"
    for e in envs:
        tmpdir = e["TMPDIR"]
        # REDIRECTED away from the ambient TMPDIR -- the whole point of V1.
        assert tmpdir != "/tmp", tmpdir
        assert Path(tmpdir) == V.pip_tmpdir()
        # SAME VOLUME as the install target -- that, not "under the data dir",
        # is the property that makes the measured free-disk figure the real one
        # (OO_VLLM_VENV_DIR can point at a volume the data dir knows nothing about).
        assert Path(tmpdir).parent == V.venv_dir().parent
        # the ambient environment is PRESERVED, not replaced
        assert e["PATH"] == os.environ["PATH"]


def test_the_pip_unpack_dir_exists_during_the_run_and_is_cleaned_up_on_success(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()
    existed = []

    def fake_runner(argv, env=None, should_stop=None):
        existed.append(Path(env["TMPDIR"]).is_dir())
        yield "__exit__ 0"

    V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    # Every subprocess of the install (the uv bootstrap AND the big resolve) sees the
    # redirected unpack dir -- checking only the first would leave the one that
    # actually downloads 5-10 GB unverified, which is the whole point of the redirect.
    assert existed and all(existed)
    assert not V.pip_tmpdir().exists()


def test_the_pip_unpack_dir_is_cleaned_up_even_when_pip_fails(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()
    existed = []

    def fake_runner(argv, env=None, should_stop=None):
        existed.append(Path(env["TMPDIR"]).is_dir())
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    assert existed and all(existed)
    assert not V.pip_tmpdir().exists()


def test_the_pip_unpack_dir_is_cleaned_up_on_cancel(monkeypatch):
    """The finally covers the early cancel RETURN, not only the raise."""
    _allow_install(monkeypatch)

    def fake_runner(argv, env=None, should_stop=None):
        yield "creating venv"
        yield "__exit__ 0"

    result = V.run_install_job(FakeCtx(stop_after=0), version="0.26.0", runner=fake_runner)
    assert result["state"] == "cancelled"
    assert not V.pip_tmpdir().exists()


# --------------------------------------------------------------------------- #
# V2: a REAL resource preflight, before any multi-GB download starts.
# --------------------------------------------------------------------------- #
def test_a_disk_full_preflight_refuses_before_any_subprocess_runs(monkeypatch):
    _allow_install(monkeypatch, free=2 * 1024**3)
    calls = []

    def fake_runner(argv, env=None, should_stop=None):
        calls.append(argv)
        yield "__exit__ 0"

    def _explode(*a, **kw):
        raise AssertionError("no subprocess may run once the preflight blocks")

    monkeypatch.setattr(V.subprocess, "Popen", _explode)
    with pytest.raises(V.VllmLifecycleError) as exc:
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    assert calls == []
    assert "2.0 GB free" in str(exc.value)
    assert "15.0 GB" in str(exc.value)
    assert V.is_installed() is False
    assert not V.pip_tmpdir().exists()


def test_acknowledging_low_resources_never_overrides_a_disk_refusal(monkeypatch):
    _allow_install(monkeypatch, free=2 * 1024**3)
    calls = []

    def fake_runner(argv, env=None, should_stop=None):
        calls.append(argv)
        yield "__exit__ 0"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(
            FakeCtx(), version="0.26.0", runner=fake_runner, acknowledge_low_resources=True
        )
    assert calls == []


def test_low_ram_warns_with_the_real_number_and_is_never_a_hard_refusal(monkeypatch):
    """The operator's actual 2026-07-29 machine: 6.03 GB of RAM."""
    _allow_install(monkeypatch, ram=6_025_867_264)
    pre = V.install_preflight()
    assert pre["blocking"] == []
    assert pre["requires_acknowledgement"] is True
    warn = [w for w in pre["warnings"] if w["check"] == "ram"]
    assert len(warn) == 1
    assert "5.61 GB" in warn[0]["detail"]
    assert "heuristic" in warn[0]["detail"]
    assert pre["ram"]["total_bytes"] == 6_025_867_264  # never rounded away
    assert pre["ram"]["sufficient"] is False


def test_low_ram_refuses_without_acknowledgement_then_proceeds_with_it(monkeypatch):
    _allow_install(monkeypatch, ram=4 * 1024**3)
    _fake_venv()
    calls = []

    def fake_runner(argv, env=None, should_stop=None):
        calls.append(argv)
        yield "__exit__ 0"

    with pytest.raises(V.VllmLifecycleError, match="acknowledge_low_resources"):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    assert calls == []
    result = V.run_install_job(
        FakeCtx(), version="0.26.0", runner=fake_runner, acknowledge_low_resources=True
    )
    assert result["installed"] is True


def test_preflight_reports_absent_not_zero_when_a_probe_cannot_measure(monkeypatch):
    monkeypatch.setattr(V, "_total_ram_bytes", lambda: None)
    monkeypatch.setattr(V, "_free_disk_bytes", lambda p: None)
    monkeypatch.setattr(V, "_filesystem_type_of", lambda p: None)
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": False})
    pre = V.install_preflight()
    assert pre["ram"]["total_bytes"] is None and pre["ram"]["total_gb"] is None
    assert pre["disk"]["free_bytes"] is None and pre["disk"]["free_gb"] is None
    assert pre["ram"]["measured"] is False and pre["disk"]["measured"] is False
    # tri-state: unknown, never a fabricated False that would manufacture a refusal
    assert pre["ram"]["sufficient"] is None and pre["disk"]["sufficient"] is None
    assert pre["unpack_area"]["ram_backed"] is None
    assert pre["blocking"] == []
    assert pre["requires_acknowledgement"] is False
    assert {n["check"] for n in pre["notes"]} == {"disk", "ram", "unpack_area"}


def test_an_unmeasurable_preflight_never_blocks_the_install(monkeypatch):
    _allow_install(monkeypatch)
    monkeypatch.setattr(V, "_total_ram_bytes", lambda: None)
    monkeypatch.setattr(V, "_free_disk_bytes", lambda p: None)
    monkeypatch.setattr(V, "_filesystem_type_of", lambda p: None)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "__exit__ 0"

    assert V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)["installed"] is True


def test_a_ram_backed_install_target_is_an_acknowledgeable_warning_not_a_block(monkeypatch):
    """If the data dir is ITSELF tmpfs, redirecting TMPDIR there cannot help --
    surfaced honestly rather than silently useless."""
    _allow_install(monkeypatch, ram_backed=True)
    pre = V.install_preflight()
    warn = [w for w in pre["warnings"] if w["check"] == "unpack_area"]
    assert len(warn) == 1
    assert "tmpfs" in warn[0]["detail"] and "cannot help" in warn[0]["detail"]
    assert pre["blocking"] == []
    assert pre["requires_acknowledgement"] is True


def test_the_real_probes_read_real_values_or_honestly_return_none():
    """No monkeypatching -- exercises /proc/meminfo, shutil.disk_usage and the
    nearest-existing-ancestor walk for real."""
    ram = V._total_ram_bytes()
    assert ram is None or (isinstance(ram, int) and ram > 0)
    free = V._free_disk_bytes(V.pip_tmpdir())  # does not exist yet -- must still answer
    assert free is None or (isinstance(free, int) and free > 0)
    facts = V._filesystem_facts(V.pip_tmpdir())
    assert set(facts) == {"path", "filesystem", "ram_backed"}
    assert facts["ram_backed"] in (True, False, None)


def test_the_filesystem_probe_reuses_the_shared_forensics_detector():
    """A rename in forensics must redden HERE rather than silently degrading the
    preflight to 'unknown' (the stale-anchor lesson)."""
    from src.monitoring import forensics

    assert callable(forensics._filesystem_type)
    assert "tmpfs" in forensics._VOLATILE_FS


def test_the_preflight_payload_carries_no_score_looking_field_names():
    banned = ("score", "ranking", "rating", "grade")

    def walk(obj, path=""):
        bad = []
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(k, str) and any(b in k.lower() for b in banned):
                    bad.append(f"{path}.{k}")
                bad += walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                bad += walk(v, f"{path}[{i}]")
        return bad

    assert walk(V.install_preflight()) == []


# --------------------------------------------------------------------------- #
# Latent fabricated-pass + raw-error guards found while wiring V1/V2.
# --------------------------------------------------------------------------- #
def test_a_runner_that_never_reports_an_exit_status_is_not_recorded_as_installed(monkeypatch):
    """exit_code used to INITIALISE to 0 (success), and only the __exit__
    sentinel changed it -- so a runner that yields no sentinel wrote the install
    marker for an install that was never confirmed. A fabricated pass, literally."""
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "Collecting vllm"

    with pytest.raises(V.VllmLifecycleError, match="no exit status"):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    assert V.is_installed() is False


def test_a_disk_full_pip_failure_is_classified_not_reported_as_a_bare_exit_code(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "ERROR: Could not install packages due to an OSError:"
        yield "[Errno 28] No space left on device"
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError) as exc:
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    assert "ran out of disk space" in str(exc.value)
    assert str(V.pip_tmpdir()) in str(exc.value)


def test_a_venv_without_pip_is_an_actionable_refusal_not_a_raw_filenotfound(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv(with_pip=False)

    def fake_runner(argv, env=None, should_stop=None):
        yield "__exit__ 0"

    with pytest.raises(V.VllmLifecycleError, match="has no pip"):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)


# --------------------------------------------------------------------------- #
# V3: the install-ATTEMPT journal. The marker records only SUCCESS (by design),
# so without this a failed install leaves NO durable trace: install_info is null
# after a restart and the error lived only in in-memory BackgroundJob state.
# --------------------------------------------------------------------------- #
def test_a_failed_install_records_an_attempt_with_the_real_exit_code(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "Collecting vllm==0.26.0"
        yield "ERROR: [Errno 28] No space left on device"
        yield "__exit__ 2"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)

    assert V.is_installed() is False  # unchanged: still NO marker
    assert V.install_info() is None
    history = V.install_history()  # ...but the attempt is now durable
    assert len(history) == 1
    attempt = history[0]
    assert attempt["outcome"] == "error"
    assert attempt["phase"] == "pip"
    assert attempt["exit_code"] == 2  # the REAL code, never a placeholder
    assert attempt["version"] == "0.26.0"
    # the diagnostic line survives verbatim -- redaction must never eat it
    assert any("No space left on device" in ln for ln in attempt["output_tail"])
    # and the preflight it ran against rides along
    assert attempt["preflight"]["gpu"]["available"] is True
    assert attempt["preflight"]["ram"]["total_bytes"] is not None


def test_a_successful_install_records_the_attempt_and_writes_the_marker(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "Successfully installed vllm-0.26.0"
        yield "__exit__ 0"

    assert V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)["installed"] is True
    assert V.install_info()["version"] == "0.26.0"  # the marker
    history = V.install_history()  # AND the journal
    assert len(history) == 1
    assert history[0]["outcome"] == "installed"
    assert history[0]["phase"] == "done"
    assert history[0]["exit_code"] == 0


def test_a_journal_write_failure_never_breaks_the_install(monkeypatch):
    """The recorded house lesson: a crash-recovery journal whose OWN write
    failure propagates aborts the very operation it exists to record. Injected
    at the real production seam so the real record_install_attempt body runs."""
    _allow_install(monkeypatch)
    _fake_venv()

    def _boom():
        raise OSError("simulated read-only data dir")

    monkeypatch.setattr(V, "_history_path", _boom)

    def fake_runner(argv, env=None, should_stop=None):
        yield "Successfully installed vllm-0.26.0"
        yield "__exit__ 0"

    assert V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)["installed"] is True
    assert V.is_installed() is True  # the install itself is untouched
    # ...and the journal degraded HONESTLY -- it says it stopped recording, rather
    # than an empty history reading as "no attempts were ever made".
    bounds = V.install_history_bounds()
    assert bounds["recording"] != "enabled"
    # A fixed phrase reaches the status answer; the exception's own words stay in the log.
    assert bounds["recording_stopped_reason"] == "the install-attempt journal could not be written (see the log)"
    assert "simulated read-only data dir" not in (bounds["recording_stopped_reason"] or "")


def test_the_retention_cap_actually_bounds_the_journal_file():
    for i in range(V._ATTEMPTS_CAP + 5):
        V.record_install_attempt(
            version=f"0.0.{i}", phase="pip", outcome="error", exit_code=1,
            output_tail=[f"line {i}"], output_lines_total=1,
        )
    history = V.install_history()
    assert len(history) == V._ATTEMPTS_CAP
    # the NEWEST attempts survive, in order -- never an arbitrary subset
    assert history[0]["version"] == "0.0.5"
    assert history[-1]["version"] == f"0.0.{V._ATTEMPTS_CAP + 4}"
    # the FILE is bounded too, not merely the reader
    assert len(V._history_path().read_text(encoding="utf-8").splitlines()) == V._ATTEMPTS_CAP


def test_the_journal_discloses_its_own_bound(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield from (f"pip output line {i}" for i in range(500))
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)

    attempt = V.install_history()[0]
    # a TAIL is never presentable as a complete log: it states what it kept AND
    # the real total.
    assert attempt["output_lines_kept"] == V._OUTPUT_TAIL_LINES
    assert attempt["output_lines_total"] == 500
    assert attempt["output_truncated"] is True
    assert attempt["output_tail"][-1] == "pip output line 499"  # the NEWEST lines
    bounds = V.install_history_bounds()
    assert bounds["attempts_cap"] == V._ATTEMPTS_CAP
    assert bounds["output_line_cap"] == V._OUTPUT_TAIL_LINES
    assert bounds["attempts_kept"] == 1
    assert bounds["recording"] == "enabled"
    assert "Bounded by construction" in bounds["note"]


def test_a_cancelled_install_is_recorded_as_cancelled_not_absent(monkeypatch):
    """An aggregation that omits an outcome makes 'absent' read as 'never
    attempted'. A cancellation is a real event with its own outcome."""
    _allow_install(monkeypatch)

    def fake_runner(argv, env=None, should_stop=None):
        yield "creating venv"
        yield "__exit__ 0"

    result = V.run_install_job(FakeCtx(stop_after=0), version="0.26.0", runner=fake_runner)
    assert result["state"] == "cancelled"
    history = V.install_history()
    assert len(history) == 1
    assert history[0]["outcome"] == "cancelled"
    assert history[0]["phase"] == "venv"
    assert history[0]["exit_code"] is None


def test_credentials_in_captured_output_are_redacted(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "Looking in indexes: https://alice:hunter2@pypi.internal/simple"
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)

    blob = V._history_path().read_text(encoding="utf-8")
    assert "hunter2" not in blob  # never written to disk in the clear
    assert "***redacted***" in blob
    assert "pypi.internal" in blob  # the diagnostic host survives


def test_an_unparseable_journal_line_is_skipped_not_raised():
    V.record_install_attempt(version="0.26.0", phase="pip", outcome="error", exit_code=1)
    with V._history_path().open("a", encoding="utf-8") as fh:
        fh.write("{ this is not json\n")
    history = V.install_history()  # a torn final write must not hide the
    assert len(history) == 1       # attempts recorded before it
    assert history[0]["outcome"] == "error"


def test_status_carries_the_preflight_the_history_and_its_bound(monkeypatch):
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": False})
    V.record_install_attempt(version="0.26.0", phase="pip", outcome="error", exit_code=1)
    st = V.status()
    # ADDITIVE: every field existing consumers already read is still present.
    for key in ("installed", "install_info", "running", "verified_version", "estimated_size_note"):
        assert key in st
    assert st["preflight"]["schema"] == "oo-vllm-install-preflight-1"
    assert len(st["install_history"]) == 1
    assert st["install_history_bounds"]["attempts_cap"] == V._ATTEMPTS_CAP


def test_no_banned_metric_key_substrings_in_the_status_payload(monkeypatch):
    """Walk the real payload's KEYS -- never repr(), which trips on honest prose."""
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": False})
    V.record_install_attempt(
        version="0.26.0", phase="pip", outcome="error", exit_code=1,
        output_tail=["x"], output_lines_total=1, preflight=V.install_preflight(),
    )
    banned = ("score", "ranking", "rating", "grade")

    def walk(obj, path=""):
        bad = []
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(k, str) and any(b in k.lower() for b in banned):
                    bad.append(f"{path}.{k}")
                bad += walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                bad += walk(v, f"{path}[{i}]")
        return bad

    assert walk(V.status()) == []


# --------------------------------------------------------------------------- #
# Skeptic findings, 2026-07-29
# --------------------------------------------------------------------------- #
def test_cancel_kills_a_SILENT_child_instead_of_waiting_for_it(monkeypatch, tmp_path):
    """The load-bearing cancel test: it drives the REAL ``_default_runner`` against a
    REAL subprocess that goes SILENT, which is pip's actual shape while a multi-GB
    wheel downloads (no live progress on a non-TTY).

    The pre-existing tests all inject a generator that yields lines instantly, so the
    per-line ``ctx.stopping`` check always ran and the wedge was invisible: the worker
    blocked in ``for line in proc.stdout`` and the child kept downloading for as long
    as it liked, while the job stayed "running" and the endpoint refused every retry.
    Since the job advertises ``cancellable=True``, that was Cancel theater."""
    child = "import time,sys; print('Collecting vllm', flush=True); time.sleep(60)"
    real_popen = V.subprocess.Popen
    spawned = []

    def _popen(argv, **kw):
        kw.pop("env", None)
        p = real_popen([V.sys.executable, "-c", child], **kw)
        spawned.append(p)
        return p

    monkeypatch.setattr(V.subprocess, "Popen", _popen)

    stop = {"now": False}
    seen = []
    gen = V._default_runner(["pip", "install", "vllm"], env=None, should_stop=lambda: stop["now"])
    t0 = time.time()
    for line in gen:
        seen.append(line)
        if len(seen) >= 2:  # one real line, then at least one idle heartbeat
            stop["now"] = True
    elapsed = time.time() - t0

    assert V._HEARTBEAT in seen, (
        "an idle child must still wake the caller, or ctx.stopping is never re-read")
    assert elapsed < 30, f"cancel must not wait out the child ({elapsed:.1f}s of a 60s sleep)"
    assert spawned and spawned[0].poll() is not None, "the child must be KILLED, not left running"
    assert not any(s.startswith("__exit__") for s in seen), (
        "a cancelled run must not report an exit status it never legitimately observed")


def test_a_heartbeat_is_never_recorded_as_pip_output(monkeypatch):
    """The heartbeat is OUR sentinel, not something pip said. If it reached the
    journal or the progress line it would be a fabricated log entry."""
    _allow_install(monkeypatch)
    _fake_venv()
    monkeypatch.setattr(V, "_package_present", lambda venv, name: True)

    def fake_runner(argv, env=None, should_stop=None):
        yield V._HEARTBEAT
        yield "Collecting vllm"
        yield V._HEARTBEAT
        yield "__exit__ 0"

    ctx = FakeCtx()
    assert V.run_install_job(ctx, version="0.26.0", runner=fake_runner)["installed"] is True
    assert V._HEARTBEAT not in " ".join(ctx.details)
    rec = V.install_history()[-1]
    assert V._HEARTBEAT not in rec["output_tail"]
    assert rec["output_lines_total"] == 1, "only the real pip line counts as output"


def test_a_venv_with_python_but_no_pip_is_REPAIRED_not_blamed_on_the_system(monkeypatch):
    """`python -m venv` writes bin/python well before ensurepip finishes, so a cancel
    or crash in that window leaves python-without-pip. Keying only on venv_python()
    then skipped repair FOREVER and raised a message blaming a missing system package
    -- self-perpetuating, and misleading about a state the previous attempt created."""
    _allow_install(monkeypatch)
    _fake_venv(with_pip=False)  # the interrupted-venv state
    monkeypatch.setattr(V, "_package_present", lambda venv, name: True)
    calls = []

    def fake_runner(argv, env=None, should_stop=None):
        calls.append(argv)
        if "venv" in argv:
            V.venv_bin("pip").write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")  # ensurepip finishes
        yield "__exit__ 0"

    assert V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)["installed"] is True
    assert any("venv" in a for a in calls), "the incomplete venv must be re-created, not skipped"


def test_pip_exiting_zero_without_installing_vllm_never_writes_the_marker(monkeypatch):
    """pip exiting 0 is evidence about PIP, not about this venv: PIP_TARGET /
    PIP_PREFIX / PIP_USER in the inherited environment all redirect the install and
    still exit 0. The marker claims vLLM is installed HERE, so it needs a measured
    absence to be refused -- and an UNRECOGNISED layout must not fabricate one."""
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "__exit__ 0"

    monkeypatch.setattr(V, "_package_present", lambda venv, name: False)  # measured absence
    with pytest.raises(V.VllmLifecycleError, match="not present"):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    assert V.is_installed() is False, "a redirected install must leave NO marker"

    monkeypatch.setattr(V, "_package_present", lambda venv, name: None)  # unknown layout
    assert V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)["installed"] is True


def test_package_present_is_tristate_over_a_real_directory_tree(tmp_path):
    venv = tmp_path / "v"
    assert V._package_present(venv, "vllm") is None, "no site-packages -> unknown, never False"
    sp = venv / "lib" / "python3.13" / "site-packages"
    sp.mkdir(parents=True)
    assert V._package_present(venv, "vllm") is False, "a readable, empty site-packages -> absent"
    (sp / "vllm").mkdir()
    assert V._package_present(venv, "vllm") is True
    (venv / "lib" / "python3.13" / "site-packages" / "vllm").rmdir()
    (sp / "vllm-0.26.0.dist-info").mkdir()
    assert V._package_present(venv, "vllm") is True, "a dist-info alone is still evidence"


def test_the_pip_unpack_dir_is_swept_before_use_not_only_after(monkeypatch):
    """The ``finally`` cleanup does not run when the process is KILLED -- SIGKILL, OOM,
    or the app's own SIGTERM shutdown (the worker sits on a daemon thread, abandoned at
    interpreter exit). Up to ~10 GB then persists, because this area moved from the
    ambient /tmp (which the OS clears) onto real disk beside the venv (which nothing
    clears). Sweeping at the START reclaims that residue and stops pip unpacking into a
    stale tree."""
    _allow_install(monkeypatch)
    _fake_venv()
    monkeypatch.setattr(V, "_package_present", lambda venv, name: True)
    residue = V.pip_tmpdir()
    residue.mkdir(parents=True, exist_ok=True)
    (residue / "half-unpacked-torch.whl").write_text("x" * 1024, encoding="utf-8", newline="\n")
    seen = {}

    def fake_runner(argv, env=None, should_stop=None):
        seen["residue_at_run_time"] = (residue / "half-unpacked-torch.whl").exists()
        yield "__exit__ 0"

    V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    assert seen["residue_at_run_time"] is False, "stale unpack residue must be gone BEFORE pip runs"


def test_a_torn_marker_does_not_read_as_installed(monkeypatch):
    """`is_installed()` tested file EXISTENCE only, so a truncated marker made the app
    report vLLM installed while `install_info()` returned None. "Installed" is a claim;
    an unreadable record cannot support it."""
    _fake_venv()
    V._marker_path().write_text("", encoding="utf-8", newline="\n")  # a torn write
    assert V.install_info() is None
    assert V.is_installed() is False


def test_the_journal_trim_is_atomic(monkeypatch):
    """The append degrades safely by design (a torn tail is one skipped line), but the
    TRIM truncates the file first -- a crash in that window destroyed the WHOLE
    history, which is the one thing a crash journal must not do to itself."""
    for i in range(V._ATTEMPTS_CAP + 3):
        V.record_install_attempt(version=f"0.{i}", phase="pip", outcome="error", error="boom")
    assert len(V.install_history()) == V._ATTEMPTS_CAP

    calls = []
    real_replace = os.replace

    def _boom(src, dst):
        calls.append((src, dst))
        raise OSError(28, "No space left on device")

    scope_os(monkeypatch, file_lock, replace=_boom)
    V.record_install_attempt(version="9.9", phase="pip", outcome="error", error="boom")
    scope_os(monkeypatch, file_lock, replace=real_replace)
    assert calls, "the trim must go through os.replace, not a truncating write"
    # The prior history survived the failed trim, and the temp is not orphaned.
    assert len(V.install_history()) >= V._ATTEMPTS_CAP
    assert not list(V._history_path().parent.glob("*.tmp")), "a failed swap must clean its temp"


def test_the_preflight_states_how_much_of_it_is_a_measurement(monkeypatch):
    """"We measured this machine and it is fine" and "this machine told us nothing"
    produced IDENTICAL gate output. The gate is deliberately unchanged (an unmeasurable
    preflight must never block), but the DISTINCTION is now stated."""
    _allow_install(monkeypatch)
    full = V.install_preflight()
    assert full["checks_measured"] == full["checks_total"] == 3
    assert full["fully_unmeasured"] is False

    monkeypatch.setattr(V, "_total_ram_bytes", lambda: None)
    monkeypatch.setattr(V, "_free_disk_bytes", lambda p: None)
    monkeypatch.setattr(V, "_filesystem_type_of", lambda p: None)
    blind = V.install_preflight()
    assert blind["checks_measured"] == 0 and blind["fully_unmeasured"] is True
    # ...and still never a fabricated refusal.
    assert blind["blocking"] == [] and blind["requires_acknowledgement"] is False


def test_the_ui_status_payload_is_bounded_but_the_bundle_gets_the_whole_journal():
    """The journal is bounded by construction, but its worst case is REAL: 20
    attempts x 50 lines x 400 chars measured ~414 KB, and status() rides the
    Settings -> AI panel and the red-pill click -- on exactly the machine whose
    installs keep failing, which is what fills it. The interactive payload is
    trimmed; the diagnostics bundle still takes everything, because being
    diagnosable after a restart is what the journal is FOR. Neither is silent."""
    for i in range(V._ATTEMPTS_CAP + 3):
        V.record_install_attempt(
            version=f"0.{i}", phase="pip", outcome="error", error="boom",
            output_tail=["x" * V._OUTPUT_LINE_CHARS] * V._OUTPUT_TAIL_LINES,
            output_lines_total=99999,
        )
    full = V.install_history()
    assert len(full) == V._ATTEMPTS_CAP

    ui = V.status()
    assert len(ui["install_history"]) == V._UI_HISTORY_LIMIT < V._ATTEMPTS_CAP
    assert ui["install_history"] == full[-V._UI_HISTORY_LIMIT:], "keep the NEWEST attempts"
    # the truncation is DISCLOSED, never inferred from a short list
    b = ui["install_history_bounds"]
    assert b["attempts_in_this_payload"] == V._UI_HISTORY_LIMIT
    assert b["attempts_kept"] == V._ATTEMPTS_CAP
    assert len(json.dumps(ui)) < len(json.dumps(V.status(history_limit=None)))

    whole = V.status(history_limit=None)
    assert whole["install_history"] == full
    assert whole["install_history_bounds"]["attempts_in_this_payload"] == V._ATTEMPTS_CAP


def test_the_diagnostics_member_takes_the_complete_journal():
    """Source guard on the WIRING: trimming status() for the UI must not silently
    trim the diagnostics bundle, whose whole purpose is the full record."""
    src = (Path(__file__).resolve().parents[1] / "src" / "monitoring" / "ai_diagnostics.py")
    assert "status(history_limit=None)" in src.read_text(encoding="utf-8")


def test_a_refusal_message_never_reads_as_self_contradictory_at_the_floor(monkeypatch):
    """Available space is truncated for display, not rounded to nearest: one byte
    short of the floor used to render "Only 15.0 GB free -- needs at least 15.0 GB",
    a refusal that reads as a bug. Truncating also never over-reports headroom."""
    monkeypatch.setattr(V, "_free_disk_bytes", lambda p: V.INSTALL_DISK_FLOOR_BYTES - 1)
    monkeypatch.setattr(V, "_total_ram_bytes", lambda: 32 * 1024**3)
    monkeypatch.setattr(V, "_filesystem_type_of", lambda p: "ext4")
    pre = V.install_preflight(gpu={"available": True})
    assert pre["disk"]["sufficient"] is False
    assert pre["disk"]["free_gb"] < pre["disk"]["floor_gb"], (
        "the DISPLAYED free figure must stay below the displayed floor it is refused against")


# --------------------------------------------------------------------------- #
#  uv-first install (field report 2026-07-30: "I had to install uv ... then
#  use `uv pip install vllm`")
# --------------------------------------------------------------------------- #
def _record(calls, *, uv_ok=True, install_exit="0"):
    """A runner that logs every argv and can make the uv bootstrap fail."""

    def runner(argv, env=None, should_stop=None):
        calls.append(list(argv))
        if argv[-1] == "uv":
            if uv_ok:
                V.venv_bin("uv").write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
                yield "__exit__ 0"
            else:
                yield "__exit__ 1"
            return
        yield f"__exit__ {install_exit}"

    return runner


def test_the_install_uses_uv_for_the_big_resolve(monkeypatch):
    """The operator's own successful path. vLLM's graph is torch plus the CUDA
    runtime, and pip's backtracking resolver on a graph that size is where installs go
    to die -- no output, no progress, no end, which is what "seems broken" looks like."""
    _allow_install(monkeypatch)
    _fake_venv()
    calls: list[list[str]] = []
    V.run_install_job(FakeCtx(), version="0.26.0", runner=_record(calls))

    bootstrap, big = calls[0], calls[-1]
    assert bootstrap[-1] == "uv" and Path(bootstrap[0]).name == "pip", (
        "uv comes from PyPI over HTTPS into the unprivileged venv -- the SAME channel "
        "this module already trusts, never a piped shell script from a vendor site"
    )
    assert Path(big[0]).name == "uv" and big[1:3] == ["pip", "install"]
    assert "--python" in big and str(V.venv_python()) in big, (
        "uv otherwise resolves against its own idea of an interpreter, not the one "
        "that will run the server"
    )
    assert big[-1] == "vllm==0.26.0"


def test_a_uv_bootstrap_failure_falls_back_to_pip(monkeypatch):
    """Falling back IS the design: this can make the install work where it did not,
    and must not be able to make it fail where it worked."""
    _allow_install(monkeypatch)
    _fake_venv()
    calls: list[list[str]] = []
    out = V.run_install_job(FakeCtx(), version="0.26.0", runner=_record(calls, uv_ok=False))

    big = calls[-1]
    assert Path(big[0]).name == "pip" and big[-1] == "vllm==0.26.0"
    assert "--retries" in big, "the pip path keeps its own long-download flags"
    assert out["installed"] is True


def test_the_resolver_can_be_forced_back_to_pip(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()
    monkeypatch.setenv("OO_VLLM_RESOLVER", "pip")
    calls: list[list[str]] = []
    V.run_install_job(FakeCtx(), version="0.26.0", runner=_record(calls))
    assert len(calls) == 1, "no uv bootstrap at all"
    assert Path(calls[0][0]).name == "pip"


def test_a_failure_names_the_resolver_that_actually_ran(monkeypatch):
    """The journal and the error have to say WHICH resolver failed, or a field report
    describes a pip failure that was really uv's (or the reverse)."""
    _allow_install(monkeypatch)
    _fake_venv()
    calls: list[list[str]] = []
    with pytest.raises(V.VllmLifecycleError) as exc:
        V.run_install_job(FakeCtx(), version="0.26.0", runner=_record(calls, install_exit="1"))
    assert "uv install vllm==0.26.0 failed" in str(exc.value)
    assert V.install_history()[-1]["phase"] == "uv"


# --------------------------------------------------------------------------- #
#  Pre-downloading the model WEIGHTS (field ask 2026-07-30)
# --------------------------------------------------------------------------- #
def test_an_interrupted_download_is_not_reported_as_cached(monkeypatch, tmp_path):
    """huggingface_hub creates the repo tree as soon as a download STARTS, so a naive
    "does the directory exist" check calls a half-fetched model ready. Reporting an
    incomplete model as downloaded is the fabrication this probe exists to avoid."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    repo = tmp_path / "models--mistralai--Ministral-3-3B-Instruct-2512"
    (repo / "snapshots").mkdir(parents=True)
    assert V.model_cache_state("mistralai/Ministral-3-3B-Instruct-2512")["cached"] is False

    rev = repo / "snapshots" / "abc123"
    rev.mkdir()
    assert V.model_cache_state("mistralai/Ministral-3-3B-Instruct-2512")["cached"] is False, (
        "an empty revision directory is a started download, not a finished one"
    )

    # THE FIELD CASE (2026-08-10): a revision with real weight files in it and no
    # config.json. Both weaker checks -- "the directory exists", "it has files" --
    # call this downloaded, and vLLM then exits during startup on
    # "Invalid repository ID or local directory specified ... ensure the presence of
    # a 'config.json'". A file count cannot separate the two; only the loader's own
    # required file can.
    (rev / "model-00001-of-00002.safetensors").write_text("weights", encoding="utf-8", newline="\n")
    st = V.model_cache_state("mistralai/Ministral-3-3B-Instruct-2512")
    assert st["cached"] is False, "files without the loader's config file are not a model"
    assert "config.json" in (st["incomplete"] or ""), (
        "and the answer must say WHY -- GB on the disk that will not load and a model "
        "never fetched call for opposite actions"
    )
    assert st["bytes"] == 7, "the wasted bytes are reported, so the operator can see them"

    (rev / "config.json").write_text("{}", encoding="utf-8", newline="\n")
    st = V.model_cache_state("mistralai/Ministral-3-3B-Instruct-2512")
    assert st["cached"] is True and st["bytes"] == 9
    assert st["incomplete"] is None


def test_the_cache_dir_follows_hugging_faces_own_rules(monkeypatch, tmp_path):
    """A probe here and a download inside the managed venv must agree about the same
    directory, or the button reports on a cache nothing writes to."""
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    assert V.hf_cache_dir() == tmp_path / "hf" / "hub"
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "explicit"))
    assert V.hf_cache_dir() == tmp_path / "explicit"


def test_an_already_cached_model_is_not_re_downloaded(monkeypatch, tmp_path):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    rev = tmp_path / "models--org--m" / "snapshots" / "r1"
    rev.mkdir(parents=True)
    (rev / "config.json").write_text("{}", encoding="utf-8", newline="\n")
    _fake_venv()
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)

    called: list[int] = []
    out = V.run_model_download_job(
        FakeCtx(), model="org/m", runner=lambda *a, **k: called.append(1) or iter(())
    )
    assert out["state"] == "already_cached" and called == []


def test_the_download_needs_the_vllm_env_and_says_so(monkeypatch):
    """The downloader lives in the managed venv (huggingface_hub ships with vLLM), so
    the refusal names that -- the fix is one button away on the same panel."""
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)
    with pytest.raises(V.VllmUnsupportedError) as exc:
        V.run_model_download_job(FakeCtx(), model="org/m")
    assert "Install vLLM first" in str(exc.value)


def test_the_download_is_refused_under_airplane_mode(monkeypatch):
    """Hugging Face is clearnet, not Tor."""
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: True)
    with pytest.raises(V.VllmLifecycleError):
        V.run_model_download_job(FakeCtx(), model="org/m")


def test_success_needs_the_librarys_own_path_not_just_an_exit_code(monkeypatch, tmp_path):
    """A shell exits 0 for a script that printed a traceback and downloaded nothing.
    The sentinel is snapshot_download's returned path, so a silent no-op cannot be
    recorded as a completed download."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _fake_venv()
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)

    def _silent(argv, env=None, should_stop=None):
        yield "__exit__ 0"

    with pytest.raises(V.VllmLifecycleError):
        V.run_model_download_job(FakeCtx(), model="org/m", runner=_silent)


def test_a_real_download_reports_the_cache_it_produced(monkeypatch, tmp_path):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _fake_venv()
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)

    def _runner(argv, env=None, should_stop=None):
        # The MODEL is argv[4] and the (D6) revision pin argv[5]; asserting "the last
        # argument is the model" pinned a position rather than the claim, and the pin
        # legitimately took that slot. `in argv` would pass for a model appended
        # anywhere, so the index is named.
        assert argv[0] == str(V.venv_python()) and argv[4] == "org/m"
        assert argv[5] == "", "an unpinned model passes an EMPTY revision, never 'main'"
        rev = tmp_path / "models--org--m" / "snapshots" / "r1"
        rev.mkdir(parents=True)
        (rev / "config.json").write_text("{}", encoding="utf-8", newline="\n")
        yield "Fetching 3 files:  33%"
        yield f"__downloaded__ {rev}"
        yield "__exit__ 0"

    out = V.run_model_download_job(FakeCtx(), model="org/m", runner=_runner)
    assert out["downloaded"] is True and out["state"] == "downloaded"
    assert out["cached"] is True


# --------------------------------------------------------------------------- #
# Attempt-journal verifiability (2026-08-01). The uv switch was made because the
# operator's own path was uv, but a SUCCESSFUL install told us nothing about
# which resolver actually ran or how long it took -- so an exported bundle could
# not confirm the fix was doing anything. These pin the three fields that turn
# "it seems to work" into a checkable claim.
# --------------------------------------------------------------------------- #
def _last_attempt():
    hist = V.install_history()
    assert hist, "expected at least one journalled attempt"
    return hist[-1]


def test_journal_records_the_resolver_that_actually_ran(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()
    # Force pip, the one branch that needs no uv on disk.
    monkeypatch.setenv("OO_VLLM_RESOLVER", "pip")

    def fake_runner(argv, env=None, should_stop=None):
        yield "Successfully installed vllm-0.26.0"
        yield "__exit__ 0"

    V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    a = _last_attempt()
    assert a["resolver"] == "pip"
    # pip was ASKED for, so falling back to it is not a fallback.
    assert a["fallback_fired"] is False


def test_journal_flags_a_silent_uv_failure_rescued_by_pip(monkeypatch):
    """The defect this field exists for: uv was wanted, uv failed, pip quietly
    saved the install -- and the result is indistinguishable from 'uv worked'
    unless something records it."""
    _allow_install(monkeypatch)
    _fake_venv()
    monkeypatch.delenv("OO_VLLM_RESOLVER", raising=False)
    # uv install "succeeds" but never produces the binary, so _resolver_argv
    # falls back -- exactly the silent case.
    monkeypatch.setattr(V, "venv_bin", lambda name: V.venv_dir() / "bin" / name)

    def fake_runner(argv, env=None, should_stop=None):
        yield "__exit__ 0"

    V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    a = _last_attempt()
    assert a["resolver"] == "pip"
    assert a["fallback_fired"] is True, "a uv->pip fallback must be visible in the journal"


class _ScopedTime:
    """``time`` as vllm_lifecycle sees it, with some functions replaced; every other name is the real ``time``'s."""

    def __init__(self, **replaced) -> None:
        self.__dict__.update(replaced)

    def __getattr__(self, name):
        return getattr(time, name)


def test_journal_records_a_real_duration_never_a_fabricated_zero(monkeypatch):
    _allow_install(monkeypatch)
    _fake_venv()
    monkeypatch.setenv("OO_VLLM_RESOLVER", "pip")
    # First read is the start stamp; every read after it is 7.5 s later. A plain
    # iterator is fragile here -- it silently depends on how many times the code
    # under test happens to call monotonic().
    calls: list[int] = []

    def _mono() -> float:
        calls.append(1)
        return 100.0 if len(calls) == 1 else 107.5

    # Only vllm_lifecycle sees the fake clock (R351's shape, as tests/os_scope.py does for ``os``): ``V.time`` IS the ``time``
    # module, so patching its ``monotonic`` replaced the clock for the whole process, and the journal's database open
    # (src/database/connect.py) took the first read, leaving start and end both at 107.5.
    monkeypatch.setattr(V, "time", _ScopedTime(monotonic=_mono))

    def fake_runner(argv, env=None, should_stop=None):
        yield "__exit__ 0"

    V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    a = _last_attempt()
    assert a["duration_s"] == pytest.approx(7.5, abs=0.01)
    assert isinstance(a["started_at"], float)


def test_a_failed_attempt_still_carries_its_timing(monkeypatch):
    """A failure is the case an operator most needs timed -- 'it hung for an
    hour' and 'it died instantly' are different diagnoses."""
    _allow_install(monkeypatch)
    _fake_venv()
    monkeypatch.setenv("OO_VLLM_RESOLVER", "pip")

    def fake_runner(argv, env=None, should_stop=None):
        yield "ERROR: could not resolve"
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    a = _last_attempt()
    assert a["outcome"] == "error"
    assert a["duration_s"] is not None
    assert a["resolver"] == "pip"


def test_record_install_attempt_omits_unknowns_rather_than_guessing():
    """A caller that did not time the attempt must yield None, never 0.0 -- a
    zero duration reads as an instant install."""
    V.record_install_attempt(version="0.26.0", phase="pip", outcome="installed")
    a = _last_attempt()
    assert a["duration_s"] is None
    assert a["resolver"] is None
    assert a["fallback_fired"] is None


# --------------------------------------------------------------------------- #
# status().package_present -- the marker and the venv can disagree, and that is
# precisely the state a restart lands in.
# --------------------------------------------------------------------------- #
def test_status_distinguishes_a_written_marker_from_a_present_package(monkeypatch):
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": False})
    _fake_venv()
    V._write_marker("0.26.0")
    st = V.status()
    assert st["installed"] is True, "the marker was written"
    # ...but nothing ever put vllm in site-packages.
    assert st["package_present"] is not True, (
        "a marker must not be reported as a present package -- that conflation is "
        "exactly what makes a broken install look healthy after a restart"
    )


def test_package_present_is_none_when_the_layout_is_unreadable(monkeypatch):
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": False})
    # No site-packages at all -> not measurable, and must NOT collapse to False.
    assert V._package_present(V.venv_dir(), "vllm") is None


# --------------------------------------------------------------------------- #
# The failure excerpt's BUDGET (field report 2026-08-06).
#
# Ten identical deaths, and the journal recorded the six lines BEFORE each one and
# never the failure. The window was "six lead lines, then everything after,
# truncated to limit" -- but vLLM prefixes every line with
# "(EngineCore pid=NNNNNN) INFO MM-DD HH:MM:SS [file.py:NNN]", so six lead lines
# cost ~660 characters against the 400 the journal passed. The lead ate the whole
# budget and the matched line was truncated away every single time.
# --------------------------------------------------------------------------- #
_P = "(EngineCore pid=412808) "
_FIELD_LOG = [
    _P + "INFO 08-06 05:11:41 [cuda.py:482] Using FLASH_ATTN attention backend out of "
         "potential backends: ['FLASH_ATTN', 'FLASHINFER', 'TRITON_ATTN', 'FLEX_ATTENTION'].",
    _P + "INFO 08-06 05:11:41 [flash_attn.py:776] Using FlashAttention version 2",
    _P + "INFO 08-06 05:11:42 [weight_utils.py:869] Filesystem type for checkpoints: EXT4. "
         "Checkpoint size: 4.35 GiB. Available RAM: 5.84 GiB.",
    _P + "INFO 08-06 05:11:43 [default_loader.py:314] Loading weights took 1.62 seconds",
    _P + "INFO 08-06 05:11:43 [gpu_model_runner.py:2653] Model loading took 4.3524 GiB",
    _P + "INFO 08-06 05:11:43 [topk_topp_sampler.py:55] Using FlashInfer for top-p sampling.",
    _P + "INFO 08-06 05:11:50 [gpu_worker.py:560] Available KV cache memory: 1.49 GiB",
    _P + "INFO 08-06 05:11:50 [kv_cache_utils.py:2177] GPU KV cache size: 15,024 tokens",
    _P + "INFO 08-06 05:11:50 [kv_cache_utils.py:2178] Maximum concurrency: 2.93x",
    "ERROR 08-06 05:12:31 [core.py:918] EngineCore failed to start.",
    "ERROR 08-06 05:12:31 [core.py:918] Traceback (most recent call last):",
    "ERROR 08-06 05:12:31 [core.py:918]   THE ACTUAL CAUSE LIVES HERE",
]
_MATCH_AT = 9


def test_the_excerpt_reaches_the_failure_at_the_budget_the_journal_uses():
    out = V._window_around(_FIELD_LOG, _MATCH_AT, V._JOURNAL_EXCERPT_CHARS)
    assert "EngineCore failed to start" in out
    assert "THE ACTUAL CAUSE LIVES HERE" in out


def test_a_tight_budget_drops_context_rather_than_the_failure():
    """The discriminating case: at 200 characters the six lead lines cannot fit at
    all. Dropping them is right; dropping the error is the defect."""
    out = V._window_around(_FIELD_LOG, _MATCH_AT, 200)
    assert "EngineCore failed to start" in out
    assert "THE ACTUAL CAUSE LIVES HERE" in out
    assert "Available KV cache memory" not in out, "lead is the part that gives way"


def test_the_window_never_exceeds_its_budget():
    for limit in (50, 200, 400, 900, 4000):
        assert len(V._window_around(_FIELD_LOG, _MATCH_AT, limit)) <= limit


def test_context_is_still_bought_when_there_is_room_for_it():
    """The negative-space twin: a fix that simply deleted the lead would pass every
    assertion above while throwing away the call site that shows what was allocating."""
    out = V._window_around(_FIELD_LOG, _MATCH_AT, 900)
    assert "Available KV cache memory" in out
    assert out.count("\n") > 3, "several lines of context, not just the error"


def test_context_lines_are_whole_lines_never_a_truncated_fragment():
    """A half-line of context reads as a truncated MESSAGE rather than as context that
    was skipped, so lead is added whole or not at all."""
    out = V._window_around(_FIELD_LOG, _MATCH_AT, 420)
    lead_lines = out.split("ERROR 08-06 05:12:31", 1)[0].strip().splitlines()
    assert lead_lines, "this budget must actually buy some context, or the test proves nothing"
    for line in lead_lines:
        assert line in _FIELD_LOG, f"context line was cut mid-way: {line!r}"


def test_failure_excerpt_finds_the_signature_in_a_real_shaped_log():
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("\n".join(_FIELD_LOG), encoding="utf-8", newline="\n")
    out = V.failure_excerpt(limit=V._JOURNAL_EXCERPT_CHARS)
    assert out["signature"] == "engine-init"
    assert "EngineCore failed to start" in out["excerpt"]
    assert "THE ACTUAL CAUSE LIVES HERE" in out["excerpt"]


# --------------------------------------------------------------------------- #
# The journal and the failed-start logs OUTLIVE a reinstall (2026-08-06).
# --------------------------------------------------------------------------- #
def test_the_start_journal_lives_outside_the_venv():
    """Reinstalling vLLM is the first thing anyone tries when a server will not
    start, and it deletes the venv. The record built to diagnose repeated start
    failures must not be destroyed by the response the failure provokes."""
    path = V._start_history_path()
    assert V.venv_dir() not in path.parents, path


def test_an_in_venv_journal_is_migrated_once_and_not_lost():
    legacy = V._legacy_start_history_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text('{"at":1,"event":"spawned","pid":11}\n', encoding="utf-8", newline="\n")
    V._record_start_attempt({"at": 2, "event": "exited", "pid": 11, "returncode": 1})
    hist = V.start_history()
    assert [h["at"] for h in hist] == [1, 2], "the old entries survive the move"


def test_history_still_reads_a_legacy_journal_before_the_first_new_write():
    legacy = V._legacy_start_history_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text('{"at":7,"event":"spawned","pid":9}\n', encoding="utf-8", newline="\n")
    assert [h["at"] for h in V.start_history()] == [7]


def test_a_failed_start_keeps_its_whole_log_before_the_next_start_truncates_it():
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("\n".join(_FIELD_LOG), encoding="utf-8", newline="\n")
    kept = V._preserve_failed_log(4242, 1)
    assert kept is not None
    # Now the next start truncates the live log, exactly as production does.
    V.server_log_path().write_bytes(b"")
    body = Path(kept).read_text(encoding="utf-8")
    assert "THE ACTUAL CAUSE LIVES HERE" in body, "the whole log, not a window"


def test_preserved_logs_are_capped_so_they_cannot_grow_without_bound():
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("boom", encoding="utf-8", newline="\n")
    for pid in range(V._FAILED_LOG_KEEP + 4):
        V._preserve_failed_log(pid, 1)
    assert len(V.failed_start_logs()) == V._FAILED_LOG_KEEP


def test_an_empty_or_absent_server_log_preserves_nothing_rather_than_an_empty_file():
    assert V._preserve_failed_log(1, 1) is None
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_bytes(b"")
    assert V._preserve_failed_log(1, 1) is None
    assert V.failed_start_logs() == []


def test_the_bundle_carries_the_newest_failed_log_whole_when_it_is_small():
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("\n".join(_FIELD_LOG), encoding="utf-8", newline="\n")
    V._preserve_failed_log(1, 1)
    out = V.newest_failed_start_log()
    assert out["available"] is True and out["truncated"] is False
    assert "THE ACTUAL CAUSE LIVES HERE" in out["text"]


def test_a_long_failed_log_is_split_with_the_gap_stated():
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("A" * 500 + "B" * 500, encoding="utf-8", newline="\n")
    V._preserve_failed_log(1, 1)
    out = V.newest_failed_start_log(limit=100)
    assert out["truncated"] is True
    assert out["elided_bytes"] == 900, "a reader must know the halves are not contiguous"
    assert "text" not in out, "a split log must never present as one continuous run"


def test_no_failed_start_is_an_honest_absence_not_a_crash():
    out = V.newest_failed_start_log()
    assert out["available"] is False and "reason" in out


# --------------------------------------------------------------------------- #
# uv's download timeout (field report 2026-08-06: two installs aborted at 22 and
# 76 minutes, uv naming UV_HTTP_TIMEOUT in its own failure message).
# --------------------------------------------------------------------------- #
def test_the_install_environment_gives_uv_a_timeout_fit_for_a_500mb_wheel(tmp_path):
    env = V._install_env(tmp_path)
    assert int(env["UV_HTTP_TIMEOUT"]) == V._UV_HTTP_TIMEOUT_S
    assert V._UV_HTTP_TIMEOUT_S > 30, (
        "30s is uv's default and is what aborted the field installs twice"
    )


def test_an_operator_set_uv_timeout_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_HTTP_TIMEOUT", "45")
    assert V._install_env(tmp_path)["UV_HTTP_TIMEOUT"] == "45"


def test_a_download_timeout_is_classified_not_reported_as_a_bare_exit_code(monkeypatch):
    """The field failure, twice: 22 and 76 minutes in, on a 187 MiB and a 43 MiB wheel.
    The operator reported it as "aborted for unknown reasons" -- uv had named the cause
    AND its own fix, and the message that reached them was an exit code."""
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "Downloading nvidia-nccl-cu13 (187.4MiB)"
        yield "  x Failed to download `nvidia-nccl-cu13==2.28.9`"
        yield "  ╰─> Failed to download distribution due to network timeout. Try"
        yield "      increasing UV_HTTP_TIMEOUT (current value: 30s)."
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError) as exc:
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    said = str(exc.value)
    assert "timed out DOWNLOADING" in said
    assert "UV_HTTP_TIMEOUT" in said, "name the knob the operator can turn"
    assert "cached" in said, "a retry resumes; say so, or it reads as starting over"
    assert "disk space" not in said, "a slow link is not a full disk"


def test_an_unclassified_failure_still_hands_back_the_installers_own_words(monkeypatch):
    """The general case behind the two classifiers: whatever the tool said last is
    strictly more use than an exit code, and 'unknown reasons' is what an operator
    reports when a captured cause reaches no surface."""
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        yield "Resolving dependencies"
        yield "error: distribution torch==2.11.0 has no wheel for this platform"
        yield "__exit__ 2"

    with pytest.raises(V.VllmLifecycleError) as exc:
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    said = str(exc.value)
    assert "exit code 2" in said
    assert "no wheel for this platform" in said, "the tool's own last words survive"


def test_the_installers_own_words_are_bounded(monkeypatch):
    """A progress bar must not become the error text."""
    _allow_install(monkeypatch)
    _fake_venv()

    def fake_runner(argv, env=None, should_stop=None):
        for i in range(200):
            yield f"Downloading something-{i} ({'x' * 300})"
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError) as exc:
        V.run_install_job(FakeCtx(), version="0.26.0", runner=fake_runner)
    tail = str(exc.value).split("said last:", 1)[-1]
    assert len(tail) <= V._ERROR_TAIL_CHARS + 1


# --------------------------------------------------------------------------- #
#  The model's OWN weights size the KV budget (2026-08-11 bench run)
# --------------------------------------------------------------------------- #
#
# compute_server_args' weight_footprint_gb is a margin over the DEFAULT model
# (4.47 GiB measured, held at 5.0). Every start used it whatever was being loaded,
# so a bench sweeping 0.8B-3.8B models sized every KV budget for one model: SmolLM3-3B
# (~6 GB of weights) was told 2.63 GB remained after weights, asked for a context that
# could not fit, and the engine died on "No available memory for the cache blocks".


def _cached_repo(tmp_path, name: str, *, weights_mb: int, extra_mb: int = 0) -> None:
    """A loadable HF repo whose snapshot entries are SYMLINKS into blobs/ — the real
    layout, and the reason a naive rglob sum double-counts."""
    repo = tmp_path / ("models--" + name.replace("/", "--"))
    blobs, rev = repo / "blobs", repo / "snapshots" / "rev1"
    blobs.mkdir(parents=True)
    rev.mkdir(parents=True)
    (rev / "config.json").write_text("{}", encoding="utf-8", newline="\n")
    # SPARSE: st_size is the logical length, which is what the measurement reads, so
    # a 6 GB fixture costs no disk. Writing real zeros filled the sandbox volume.
    blob = blobs / "sha256-weights"
    with open(blob, "wb") as f:
        f.truncate(weights_mb * 1024 * 1024)
    (rev / "model.safetensors").symlink_to(blob)
    if extra_mb:
        big = blobs / "sha256-tokenizer"
        with open(big, "wb") as f:
            f.truncate(extra_mb * 1024 * 1024)
        (rev / "tokenizer.model").symlink_to(big)


def test_the_weight_measurement_counts_each_blob_once(monkeypatch, tmp_path):
    """model_cache_state()["bytes"] sums rglob("*") over the whole repo, and both
    is_file() and stat() FOLLOW symlinks — so every weight is counted twice, as the
    blob and as the snapshot link. This is why that field is not reused here."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _cached_repo(tmp_path, "org/model", weights_mb=64)

    doubled = V.model_cache_state("org/model")["bytes"]
    assert doubled > 100 * 1024 * 1024, "the naive sum really does double-count"

    measured = V.measured_weight_gb("org/model")
    assert measured == round(64 / 1024, 2), "each blob is counted exactly once"


def test_non_weight_files_are_not_counted(monkeypatch, tmp_path):
    """A tokenizer is megabytes and never becomes VRAM. Counting it would shrink the
    KV budget for a reason that has nothing to do with the card."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _cached_repo(tmp_path, "org/withextra", weights_mb=64, extra_mb=32)
    assert V.measured_weight_gb("org/withextra") == round(64 / 1024, 2)


def test_an_unmeasurable_model_is_none_never_zero(monkeypatch, tmp_path):
    """A missing reading is not a reading of zero — zero would hand the whole card to
    the KV cache and produce exactly the OOM this is meant to prevent."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    assert V.measured_weight_gb("org/never-downloaded") is None


def test_a_bigger_model_shrinks_the_kv_budget():
    """The direction that matters: measured 6 GB of weights on a 7.63 GB card must ask
    for a shorter context than the 5.0 GB assumption did."""
    card = 8192
    assumed = V.compute_server_args(card, vram_free_mb=7812)
    real = V.compute_server_args(card, vram_free_mb=7812, weight_footprint_gb=6.0)
    assert real["max_model_len"] < assumed["max_model_len"], (
        "a model bigger than the assumption must get a smaller KV budget, or the "
        "engine dies on 'No available memory for the cache blocks'"
    )


def test_the_measured_footprint_is_applied_in_both_directions(monkeypatch, tmp_path):
    """THE ASYMMETRY, SUPERSEDED 2026-08-13 — updated deliberately, not by reflex.

    This test used to be ``test_only_a_LARGER_measurement_is_applied``, and its reason
    was sound: applying a SMALLER measurement grows max_model_len for small models,
    "turning starts that work today into starts that might not, TO BUY CONTEXT NOBODY
    ASKED FOR". The last clause is what changed. The maintainer asked for exactly that
    context — *"this is the 3B model version, it's much smaller than the 7b, hence
    context should be increased accordingly to ingest longer articles"* — after a
    2048-token window made every sweep refuse an article from this corpus.

    The premise moved too: the bench that motivated the one-way rule swept eight models
    of unknown shape, and the roster is now ONE model whose weights are on the disk.

    WHAT STILL HOLDS, and is asserted below: the bigger model still asks for less (the
    original fix, untouched), and the smaller model's grown budget is bounded by a
    stated margin over the measurement rather than by the raw file bytes."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _cached_repo(tmp_path, "org/tiny", weights_mb=1600)          # ~1.56 GB, well under 5.0
    _cached_repo(tmp_path, "org/big", weights_mb=6144)           # 6.0 GB, over it

    tiny = V.measured_weight_gb("org/tiny")
    big = V.measured_weight_gb("org/big")
    assert tiny is not None and tiny < V._DEFAULT_WEIGHT_GB
    assert big is not None and big > V._DEFAULT_WEIGHT_GB

    # Drive the REAL start() through its own injectable popen seam, so the value
    # asserted is the one the production path computes rather than one a stub chose.
    V.venv_python().parent.mkdir(parents=True, exist_ok=True)
    V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    V._write_marker("0.25.1")
    monkeypatch.setattr(
        "src.llm.backend.detect_gpu",
        lambda: {"available": True, "vram_mb": 8192, "vram_free_mb": 7812},
    )
    monkeypatch.setattr(V, "is_running", lambda: False)

    class _FakeProc:
        def __init__(self):
            self._dead = False

        def poll(self):
            return 0 if self._dead else None

        def terminate(self):
            self._dead = True

        def wait(self, timeout=None):
            self._dead = True
            return 0

    argvs: list[list[str]] = []

    def fake_popen(argv, **kw):
        argvs.append(argv)
        return _FakeProc()

    V.start("org/tiny", popen=fake_popen)
    V.stop()
    V.start("org/big", popen=fake_popen)
    V.stop()

    def _len_of(argv):
        return int(argv[argv.index("--max-model-len") + 1])

    assert _len_of(argvs[1]) < _len_of(argvs[0]), (
        "the 6 GB model must ask for a SHORTER context than the 1.5 GB one — that is "
        "the whole fix, read off the real command line"
    )
    baseline = V.compute_server_args(8192, vram_free_mb=7812)["max_model_len"]
    assert _len_of(argvs[0]) > baseline, (
        "the small model must now GET the context its size affords — that is the "
        "2026-08-13 ruling, and the old assertion pinned the opposite"
    )
    # ...but bounded by the MEASUREMENT plus its stated margin, never by optimism: the
    # window is exactly what a 1.56 GB model + `_WEIGHT_LOAD_MARGIN_GB` affords.
    expected = V.compute_server_args(
        8192, vram_free_mb=7812, weight_footprint_gb=round(tiny + V._WEIGHT_LOAD_MARGIN_GB, 2)
    )["max_model_len"]
    assert _len_of(argvs[0]) == expected

    # And the margin is load-bearing rather than decorative: without it the budget
    # would be measurably larger, which is the direction that fails at startup.
    unmargined = V.compute_server_args(8192, vram_free_mb=7812, weight_footprint_gb=tiny)
    assert unmargined["max_model_len"] > expected


def test_a_held_passphrase_in_the_installers_error_or_output_is_taken_out_where_the_journal_is_written(monkeypatch):
    """The installer's error and its captured output enter the journal in ``_scrub_history``, so the key the process holds is taken
    out there, whichever tool echoed it (an index or proxy URL, a path, a config line)."""
    from src.database import connect
    from src.monitoring import secret_scrub as ss

    key = "hunter2-correct-horse-9f3a"
    monkeypatch.setattr(connect, "_passphrase", key)
    ss.forget_held()
    V.record_install_attempt(
        version="0.26.0", phase="pip", outcome="error", exit_code=1,
        error=f"resolver said: bad token {key} in the config",
        output_tail=[f"reading {key}", "an unrelated line"], output_lines_total=2,
    )
    blob = V._history_path().read_text(encoding="utf-8")
    assert key not in blob
    assert "an unrelated line" in blob  # only the held key is taken out


def test_a_key_that_straddles_a_cut_is_taken_out_before_the_line_or_the_error_is_cut(monkeypatch):
    """Each captured line and the error are scrubbed BEFORE their cuts, so a key that starts before the cut leaves no prefix."""
    from src.database import connect
    from src.monitoring import secret_scrub as ss

    key = "hunter2-correct-horse-9f3a"
    monkeypatch.setattr(connect, "_passphrase", key)
    ss.forget_held()
    line = "z" * (V._OUTPUT_LINE_CHARS - 10) + key
    error = "e" * (500 - 10) + key
    V.record_install_attempt(
        version="0.26.0", phase="pip", outcome="error", exit_code=1, error=error, output_tail=[line], output_lines_total=1
    )
    blob = V._history_path().read_text(encoding="utf-8")
    assert key[:10] not in blob


_KEY = "hunter2-correct-horse-9f3a"


def _hold_key(monkeypatch):
    from src.database import connect
    from src.monitoring import secret_scrub as ss

    monkeypatch.setattr(connect, "_passphrase", _KEY)
    ss.forget_held()


def _journal_text() -> str:
    path = V._history_path()
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_the_installers_last_words_are_scrubbed_before_they_are_cut_into_the_error(monkeypatch):
    """The "what uv/pip said last" text is cut to ``_ERROR_TAIL_CHARS``: a key that starts before that cut leaves no prefix in the job's
    error or in the journal."""
    _allow_install(monkeypatch)
    _fake_venv()
    _hold_key(monkeypatch)

    def runner(argv, env=None, should_stop=None):
        yield "z" * (V._ERROR_TAIL_CHARS - 10) + _KEY
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError) as raised:
        V.run_install_job(FakeCtx(), version="0.26.0", runner=runner)
    assert _KEY[:10] not in str(raised.value)
    assert _KEY[:10] not in _journal_text()


def test_the_live_install_detail_is_scrubbed_before_it_is_cut(monkeypatch):
    """The installer's lines are shown in the task manager through ``set_progress``, cut to 200 characters: scrubbed first."""
    _allow_install(monkeypatch)
    _fake_venv()
    _hold_key(monkeypatch)
    ctx = FakeCtx()

    def runner(argv, env=None, should_stop=None):
        yield "q" * 190 + _KEY
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(ctx, version="0.26.0", runner=runner)
    assert ctx.details and all(_KEY[:10] not in d for d in ctx.details)


def test_the_live_venv_detail_is_scrubbed_before_it_is_cut(monkeypatch):
    """The venv phase shows its lines the same way, cut to 120 characters."""
    _allow_install(monkeypatch)
    _hold_key(monkeypatch)
    ctx = FakeCtx()

    def runner(argv, env=None, should_stop=None):
        yield "v" * 110 + _KEY
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError):
        V.run_install_job(ctx, version="0.26.0", runner=runner)
    assert any(d.startswith("venv: ") for d in ctx.details) and all(_KEY[:10] not in d for d in ctx.details)


def test_a_failed_model_download_scrubs_its_lines_in_the_detail_and_in_the_error(monkeypatch, tmp_path):
    """The download's lines reach the live detail (cut to 200) and the ``VllmLifecycleError`` built from its last three lines."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _fake_venv()
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)
    _hold_key(monkeypatch)
    ctx = FakeCtx()

    def runner(argv, env=None, should_stop=None):
        yield "d" * 190 + _KEY
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError) as raised:
        V.run_model_download_job(ctx, model="org/m", runner=runner)
    assert ctx.details and all(_KEY[:10] not in d for d in ctx.details)
    assert _KEY not in str(raised.value)


def test_the_start_journal_takes_the_held_passphrase_out_of_the_server_log_excerpt_and_arguments(monkeypatch):
    """A server's log excerpt and its arguments enter the start journal in ``_record_start_attempt``."""
    _hold_key(monkeypatch)
    V._record_start_attempt({"event": "exited", "excerpt": "boom: " + _KEY + " in the config", "server_args": {"model": _KEY}})
    blob = V._start_history_path().read_text(encoding="utf-8")
    assert _KEY not in blob and "boom" in blob


def test_a_preserved_failed_log_is_copied_with_the_held_passphrase_taken_out(monkeypatch):
    """The copy is scrubbed line by line as it is written: the preserved file (carried in the Diagnostics bundle) never holds the key."""
    _hold_key(monkeypatch)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text(f"starting\nloading from /home/u/{_KEY}/weights\nTHE ACTUAL CAUSE\n", encoding="utf-8", newline="\n")
    kept = V._preserve_failed_log(7, 1)
    assert kept is not None
    body = Path(kept).read_text(encoding="utf-8")
    assert _KEY not in body and "THE ACTUAL CAUSE" in body and "starting" in body


def test_a_preserved_log_that_cannot_be_scrubbed_is_not_kept_and_never_copied_raw(monkeypatch):
    """Fail closed: when the scrub or the write fails, NOTHING is preserved (no raw copy, no half-clean file, no temporary file) and the
    caller is given the reason."""
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text(f"first\n{_KEY}\nlast\n", encoding="utf-8", newline="\n")

    def broken(text, *a, **k):
        raise RuntimeError("scrub unavailable")

    monkeypatch.setattr(V, "scrubbed", broken)
    path, reason = V._preserve_failed_log_result(7, 1)
    assert path is None and reason
    assert not list(V.failed_start_log_dir().glob("*")), "nothing is left behind, not even a temporary file"
    assert V.failed_start_logs() == []


def test_the_bundle_scrubs_a_failed_log_an_older_build_left_raw_on_the_disk(monkeypatch):
    """A log preserved before logs were scrubbed on copy is raw on the disk; the reader takes the key out before it cuts the text."""
    V.failed_start_log_dir().mkdir(parents=True, exist_ok=True)
    (V.failed_start_log_dir() / "20260101T000000-pid1-rc1.log").write_text("a" * 40 + _KEY + "b" * 90, encoding="utf-8", newline="\n")  # the 50-byte head cut lands inside the key
    _hold_key(monkeypatch)
    out = V.newest_failed_start_log(limit=100)
    assert out["available"] is True
    assert _KEY[:10] not in (out.get("text") or "") + (out.get("head") or "") + (out.get("tail") or "")


def test_the_live_server_log_is_scrubbed_before_its_head_and_tail_are_cut(monkeypatch):
    """``server_log_tail`` checks the log whole and THEN cuts: a key that straddles the start of the tail (or the end of the head) leaves
    no prefix in either half."""
    _hold_key(monkeypatch)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    limit, head_limit = 100, 50
    # the tail starts at size - limit: put the key across that point, and another across the head's end
    body = "h" * (head_limit - 10) + _KEY + "m" * 200 + "t" * (limit - 10) + _KEY + "e" * 10
    V.server_log_path().write_text(body, encoding="utf-8", newline="\n")
    out = V.server_log_tail(limit=limit, head_limit=head_limit)
    assert out["available"] is True
    shown = (out.get("head") or "") + (out.get("tail") or "")
    assert _KEY[:10] not in shown and _KEY[-10:] not in shown


def test_a_tail_window_that_starts_inside_a_key_leaves_no_prefix_of_it(monkeypatch):
    """The key spans exactly ``size - limit`` (where the tail starts), across lines of ordinary length: only the tail half can fail this."""
    _hold_key(monkeypatch)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    limit = 100
    before = ("a" * 60 + "\n") * 3 + "b" * 20
    key_at = len(before)
    after_key = _KEY + "c" * 20 + "\n"
    # size - limit lands 5 bytes into the key: the tail window starts inside it
    rest = limit - (len(_KEY) - 5) - 20 - 1
    body = before + after_key + "q" * (rest - 1) + "\n"
    assert len(body) - limit == key_at + 5, "the tail window must start inside the key"
    V.server_log_path().write_text(body, encoding="utf-8", newline="\n")
    out = V.server_log_tail(limit=limit, head_limit=20)
    shown = (out.get("head") or "") + (out.get("tail") or "")
    assert out["truncated"] is True
    assert _KEY[:10] not in shown and _KEY[-10:] not in shown


def test_a_big_log_is_never_withheld_and_every_byte_is_counted(monkeypatch):
    """No fixed cap: a log far above any bound still gives its head and tail, its size on disk, and the scrubbed length beside it."""
    _hold_key(monkeypatch)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    lines = [f"line {i} " + "x" * 80 + "\n" for i in range(3000)]
    lines[1500] = f"leak {_KEY} here\n"
    lines[-1] = f"final {_KEY}\n"  # the last line is shown, so the key is there to be taken out
    V.server_log_path().write_text("".join(lines), encoding="utf-8", newline="\n")
    size = V.server_log_path().stat().st_size
    out = V.server_log_tail()
    assert out["available"] is True and out["truncated"] is True
    assert out["bytes"] == size and out["scanned_whole"] is True
    assert out["scrubbed_bytes"] <= size and out["elided_bytes"] > 0
    assert out["head"].startswith("line 0 ") and out["tail"].startswith("") and "final " in out["tail"]
    assert _KEY not in json.dumps(out)
    assert out["elided_bytes"] == out["scrubbed_bytes"] - len(out["head"].encode()) - len(out["tail"].encode())


def test_a_status_poll_bounds_its_read_but_says_so_and_still_scrubs_both_ends(monkeypatch):
    """The poll cost bound belongs to status() alone: the middle is counted as not scanned, and a key at the tail's line boundary is still taken out."""
    _hold_key(monkeypatch)
    monkeypatch.setattr(V, "_TAIL_ALIGN_MARGIN", 300)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    lines = [f"line {i} " + "x" * 80 + "\n" for i in range(400)]
    lines[-3] = f"end {_KEY} end\n"
    V.server_log_path().write_text("".join(lines), encoding="utf-8", newline="\n")
    size = V.server_log_path().stat().st_size
    out = V.server_log_tail(limit=300, head_limit=100, scan_bound=1000)
    assert out["available"] is True and out["scanned_whole"] is False and out["scrubbed_bytes"] is None
    assert out["bytes"] == size and out["elided_bytes"] > 0
    assert _KEY not in json.dumps(out) and _KEY[:10] not in out["tail"]
    assert out["head"].startswith("line 0 ")


def test_failure_excerpt_does_not_cut_a_key_at_its_read_bound(monkeypatch):
    """A read that ends mid-line drops the partial line, so the scrub never sees (or leaves) a key's first characters."""
    _hold_key(monkeypatch)
    monkeypatch.setattr(V, "_EXCERPT_READ_BYTES", 120)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    text = "RuntimeError: first\n" + "m" * 80 + "\n" + "t" * 5 + _KEY + "\n"  # the 120-byte bound falls inside the key
    V.server_log_path().write_text(text, encoding="utf-8", newline="\n")
    out = V.failure_excerpt(limit=2000)
    assert out["available"] is True
    assert _KEY[:5] not in (out.get("excerpt") or "")


def test_the_newest_failed_log_is_streamed_with_its_file_size_and_scrubbed_size_apart(monkeypatch):
    _hold_key(monkeypatch)
    V.failed_start_log_dir().mkdir(parents=True, exist_ok=True)
    p = V.failed_start_log_dir() / "20260101T000000-pid1-rc1.log"
    body = "".join(f"row {i} " + "y" * 60 + "\n" for i in range(500)) + f"tail {_KEY}\n"
    p.write_text(body, encoding="utf-8", newline="\n")
    out = V.newest_failed_start_log(limit=400)
    assert out["bytes"] == p.stat().st_size and out["scrubbed_bytes"] != out["bytes"]
    assert out["truncated"] is True and out["elided_bytes"] > 0
    assert _KEY[:10] not in json.dumps(out)


def test_a_failure_to_remove_an_older_copy_does_not_turn_the_new_copy_into_not_kept(monkeypatch):
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("hello\n", encoding="utf-8", newline="\n")
    V.failed_start_log_dir().mkdir(parents=True, exist_ok=True)
    for i in range(7):
        (V.failed_start_log_dir() / f"2025010{i}T000000-pid1-rc1.log").write_text("old\n", encoding="utf-8", newline="\n")
    real_unlink = Path.unlink

    def refuse(self, *a, **k):
        if self.name.startswith("2025"):
            raise PermissionError("held open")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)
    path, reason = V._preserve_failed_log_result(9, 1)
    assert path is not None and reason is None and Path(path).read_text(encoding="utf-8") == "hello\n"


def test_a_half_written_copy_left_by_a_killed_process_is_swept_at_the_next_copy():
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("hello\n", encoding="utf-8", newline="\n")
    V.failed_start_log_dir().mkdir(parents=True, exist_ok=True)
    old = V.failed_start_log_dir() / "20250101T000000-pid1-rc1.log.tmp"
    fresh = V.failed_start_log_dir() / "20250101T000001-pid2-rc1.log.tmp"
    for f in (old, fresh):
        f.write_text("half", encoding="utf-8", newline="\n")
    long_ago = time.time() - 3600
    os.utime(old, (long_ago, long_ago))
    assert V._preserve_failed_log_result(9, 1)[0] is not None
    assert not old.exists(), "an old leftover is swept"
    assert fresh.exists(), "a temp younger than a minute may belong to a copy in flight"


def test_a_sweep_that_cannot_remove_a_leftover_does_not_stop_the_copy(monkeypatch):
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("hello\n", encoding="utf-8", newline="\n")
    V.failed_start_log_dir().mkdir(parents=True, exist_ok=True)
    old = V.failed_start_log_dir() / "20250101T000000-pid1-rc1.log.tmp"
    old.write_text("half", encoding="utf-8", newline="\n")
    long_ago = time.time() - 3600
    os.utime(old, (long_ago, long_ago))
    real_unlink = Path.unlink

    def refuse(self, *a, **k):
        if self.name == old.name:
            raise PermissionError("held open")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)
    path, reason = V._preserve_failed_log_result(9, 1)
    assert path is not None and reason is None


def test_a_line_too_long_to_hold_is_replaced_by_a_marker_and_never_shown_in_part(monkeypatch):
    """The bound protects memory: a megabyte-long progress bar is counted in a marker and no piece of it reaches either end."""
    _hold_key(monkeypatch)
    monkeypatch.setattr(V, "_MAX_LINE_BYTES", 100)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    big = "ZQ" * 400 + _KEY  # 826 bytes, no line break inside
    V.server_log_path().write_text("first\n" + big + "\nlast\n", encoding="utf-8", newline="\n")
    out = V.server_log_tail(limit=1000, head_limit=10)
    shown = json.dumps(out)
    assert "ZQZQ" not in shown and _KEY[:10] not in shown
    assert "a line of 827 bytes is not shown" in out["tail"] and "first" in out["tail"] and "last" in out["tail"]


def test_a_final_line_of_exactly_the_bound_with_no_line_break_is_shown_whole(monkeypatch):
    monkeypatch.setattr(V, "_MAX_LINE_BYTES", 100)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("ok\n" + "y" * 100, encoding="utf-8", newline="\n")
    out = V.server_log_tail(limit=1000)
    assert out["tail"] == "ok\n" + "y" * 100


def test_the_preserved_copy_of_a_huge_line_holds_a_marker_and_not_the_line(monkeypatch):
    monkeypatch.setattr(V, "_MAX_LINE_BYTES", 100)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("first\n" + "ZQ" * 400 + "\nlast\n", encoding="utf-8", newline="\n")
    kept = V._preserve_failed_log(7, 1)
    body = Path(kept).read_text(encoding="utf-8")
    assert "ZQZQ" not in body and "first" in body and "last" in body and "a line of 801 bytes is not shown" in body


def test_a_big_log_whose_end_holds_no_line_break_says_why_its_tail_is_empty(monkeypatch):
    monkeypatch.setattr(V, "_TAIL_ALIGN_MARGIN", 0)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("start\n" + "p" * 5000, encoding="utf-8", newline="\n")  # a progress bar to the end of the file
    out = V.server_log_tail(limit=200, head_limit=3, scan_bound=100)
    assert out["available"] is True and out["tail"] == "" and "no line break" in out["tail_note"]


def test_a_status_seek_that_lands_inside_a_key_drops_that_whole_line(monkeypatch):
    """The seek goes back to ``size - limit`` and lands 5 bytes into a key; the partial line is dropped whole. Without the drop the rest
    of the key is read as a line of its own, which no scrub can recognise."""
    _hold_key(monkeypatch)
    monkeypatch.setattr(V, "_TAIL_ALIGN_MARGIN", 0)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    limit = 300
    before = ("a" * 60 + "\n") * 40 + "b" * 20
    after_key = _KEY + "c" * 20 + "\n"
    k = limit - (len(_KEY) - 5) - 20 - 1 - 1
    body = before + after_key + "q" * k + "\n"
    assert len(body) - limit == len(before) + 5, "the seek must land 5 bytes into the key"
    V.server_log_path().write_text(body, encoding="utf-8", newline="\n")
    out = V.server_log_tail(limit=limit, head_limit=20, scan_bound=100)
    assert out["scanned_whole"] is False
    assert _KEY[-10:] not in out["tail"] and _KEY[:10] not in out["tail"]
    assert out["tail"].rstrip("\n").endswith("q" * k)


def test_the_installers_last_words_are_scrubbed_before_each_line_is_stripped(monkeypatch):
    """A held passphrase with edge whitespace, alone on a line, would lose that whitespace to ``strip()`` and then no longer match."""
    from src.database import connect
    from src.monitoring import secret_scrub as ss

    _allow_install(monkeypatch)
    _fake_venv()
    monkeypatch.setattr(connect, "_passphrase", "  edge-space-key-7731  ")
    ss.forget_held()

    def runner(argv, env=None, should_stop=None):
        yield "  edge-space-key-7731  "
        yield "__exit__ 1"

    with pytest.raises(V.VllmLifecycleError) as raised:
        V.run_install_job(FakeCtx(), version="0.26.0", runner=runner)
    assert "edge-space-key-7731" not in str(raised.value)


def test_the_failure_excerpt_window_is_scrubbed_where_the_log_is_read(monkeypatch):
    """Arbitration, activation and the backend only ever see the excerpt: the key is taken out of the log before the window is cut."""
    _hold_key(monkeypatch)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text(f"loading\nRuntimeError: bad config {_KEY} end\nmore\n", encoding="utf-8", newline="\n")
    out = V.failure_excerpt(limit=40)
    assert out["available"] is True
    assert _KEY[:10] not in (out.get("excerpt") or "")


def test_a_journal_line_an_older_build_wrote_raw_is_scrubbed_when_it_is_read(monkeypatch):
    """The install and start journals are served to the UI and the bundle: a line already on the disk is read through the scrub."""
    _hold_key(monkeypatch)
    V._history_path().parent.mkdir(parents=True, exist_ok=True)
    V._history_path().write_text(json.dumps({"at": 1, "error": f"old {_KEY} line"}) + "\n", encoding="utf-8", newline="\n")
    V._start_history_path().parent.mkdir(parents=True, exist_ok=True)
    V._start_history_path().write_text(json.dumps({"at": 1, "excerpt": f"old {_KEY} line"}) + "\n", encoding="utf-8", newline="\n")
    assert _KEY not in json.dumps(V.install_history()) and _KEY not in json.dumps(V.start_history())


def test_a_status_poll_shows_no_line_twice_and_counts_the_gap_between_the_halves(monkeypatch):
    """The head phase reads on to the scan bound, so the tail's seek can land before the head's end: the tail then starts where the head stopped."""
    monkeypatch.setattr(V, "_TAIL_ALIGN_MARGIN", 500)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    lines = [f"line {i:03d} " + "x" * 80 + "\n" for i in range(25)]
    V.server_log_path().write_text("".join(lines), encoding="utf-8", newline="\n")
    out = V.server_log_tail(limit=300, head_limit=10_000_000, scan_bound=2000)
    assert out["scanned_whole"] is False
    head_lines = [ln for ln in out["head"].splitlines() if ln.startswith("line ")]
    tail_lines = [ln for ln in out["tail"].splitlines() if ln.startswith("line ")]
    assert head_lines and tail_lines and not (set(head_lines) & set(tail_lines)), "no line is shown in both halves"
    assert tail_lines[-1].startswith("line 024")


def test_the_gap_between_head_and_tail_is_counted_in_file_bytes(monkeypatch):
    monkeypatch.setattr(V, "_TAIL_ALIGN_MARGIN", 0)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    lines = [f"line {i:03d} " + "x" * 80 + "\n" for i in range(400)]
    V.server_log_path().write_text("".join(lines), encoding="utf-8", newline="\n")
    size = V.server_log_path().stat().st_size
    out = V.server_log_tail(limit=300, head_limit=200, scan_bound=1000)
    shown = len(out["head"].encode()) + len(out["tail"].encode())
    assert size - 100 <= out["elided_bytes"] + shown <= size + 100, "what is shown plus the gap is the file, to within a line"


def test_a_status_poll_of_overlong_lines_stops_at_its_bound(monkeypatch):
    monkeypatch.setattr(V, "_MAX_LINE_BYTES", 100)
    monkeypatch.setattr(V, "_TAIL_ALIGN_MARGIN", 500)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text(("z" * 250 + "\n") * 400, encoding="utf-8", newline="\n")
    reads = []
    real = V._read_line

    def counting(fh):
        reads.append(1)
        return real(fh)

    monkeypatch.setattr(V, "_read_line", counting)
    out = V.server_log_tail(limit=300, head_limit=10_000_000, scan_bound=2000)
    assert out["available"] is True and out["scanned_whole"] is False
    assert len(reads) < 60, "the head phase must stop at the scan bound, not read all 400 lines"


def test_failure_excerpt_cuts_back_to_a_carriage_return_when_the_read_ends_mid_line(monkeypatch):
    """Progress output separates its updates with a carriage return only: a bound that falls inside a key there must not leave its start."""
    _hold_key(monkeypatch)
    monkeypatch.setattr(V, "_EXCERPT_READ_BYTES", 200)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    text = "OSError: gone\r" + "p" * 150 + "\r" + "t" * 12 + _KEY + "\r"
    assert text.index(_KEY) < 200 < text.index(_KEY) + len(_KEY)
    V.server_log_path().write_text(text, encoding="utf-8", newline="\n")
    out = V.failure_excerpt(limit=2000)
    assert _KEY[:8] not in json.dumps(out)
    assert out["available"] is True and "OSError: gone" in out["excerpt"], "the read is cut back to the last carriage return, not given up"


def test_failure_excerpt_keeps_a_last_line_that_ends_exactly_at_the_bound(monkeypatch):
    monkeypatch.setattr(V, "_EXCERPT_READ_BYTES", 60)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    text = "x" * 20 + "\n" + "RuntimeError: the real cause here______"  # 21 + 39 = 60 bytes, no final newline
    assert len(text) == 60
    V.server_log_path().write_text(text, encoding="utf-8", newline="\n")
    out = V.failure_excerpt(limit=2000)
    assert "the real cause" in (out.get("excerpt") or "")


def test_an_unfinished_last_line_of_a_running_servers_log_is_held_back(monkeypatch):
    """The server's output is block-buffered, so a write can stop inside a key: a half line is not shown while the server runs."""
    _hold_key(monkeypatch)
    monkeypatch.setattr(V, "process_alive", lambda: True)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("RuntimeError: boom\nloading " + _KEY[:12], encoding="utf-8", newline="\n")
    out = V.server_log_tail()
    assert _KEY[:8] not in json.dumps(out) and out["held_back_bytes"] == len("loading " + _KEY[:12]) and "held back" in out["held_back_note"]
    assert "boom" in out["tail"]
    assert _KEY[:8] not in json.dumps(V.failure_excerpt(limit=2000))
    monkeypatch.setattr(V, "process_alive", lambda: False)
    assert "loading" in V.server_log_tail()["tail"], "a finished log is shown whole"


def test_start_notes_an_unpolled_exit_and_waits_for_its_copy_before_it_truncates_the_log(monkeypatch):
    """The old server exited and nobody polled: start() itself notes it, and the copy reads the log BEFORE the new start opens it "wb"."""
    V.venv_python().parent.mkdir(parents=True, exist_ok=True)
    V.venv_python().write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    V._write_marker("0.25.1")
    monkeypatch.setattr("src.llm.backend.detect_gpu", lambda: {"available": True, "vram_mb": 8192})
    monkeypatch.setattr(V, "is_running", lambda: False)
    V.server_log_path().parent.mkdir(parents=True, exist_ok=True)
    V.server_log_path().write_text("the old server's reason\n", encoding="utf-8", newline="\n")

    class _Dead:
        pid = 31337

        def poll(self):
            return 1

    class _Live:
        pid = 31338

        def poll(self):
            return None

    seen = {}

    def slow_copy(pid, code):
        import time as _t

        _t.sleep(0.3)  # long enough that a start which did not wait would have truncated the log by now
        seen["log_at_copy"] = V.server_log_path().read_text(encoding="utf-8")
        return "/kept.log", None

    monkeypatch.setattr(V, "_proc", _Dead())
    monkeypatch.setattr(V, "_exits_noted", set())
    monkeypatch.setattr(V, "_exit_preserved", {})
    monkeypatch.setattr(V, "_exit_copies", {})
    monkeypatch.setattr(V, "_preserve_failed_log_result", slow_copy)
    V.start("my/model", popen=lambda argv, **kw: _Live())
    assert seen["log_at_copy"] == "the old server's reason\n"
    assert 31337 in V._exits_noted


def test_two_processes_appending_to_the_start_journal_lose_no_attempt_to_a_trim(tmp_path, monkeypatch):
    """R176: the append, the read and the trim are one section under the journal's lock, so a second server's attempt cannot fall between a trim's read and its swap."""
    import subprocess
    import sys
    import textwrap

    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))  # the fixture above points data_dir() here too
    root = str(Path(V.__file__).parents[2])
    script = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {root!r})
        os.environ["OO_DATA_DIR"] = {str(tmp_path / "data")!r}
        from src.llm import vllm_lifecycle as V
        V._ATTEMPTS_CAP = 20
        for i in range(150):
            V._record_start_attempt({{"probe": "child", "n": i}})
        open(os.path.join(os.environ["OO_DATA_DIR"], "child.done"), "w").close()
        """
    )
    monkeypatch.setattr(V, "_ATTEMPTS_CAP", 20)
    child = subprocess.Popen([sys.executable, "-c", script])
    n = 0
    done = tmp_path / "data" / "child.done"
    # Stop when the child has written its last attempt, not when its process has exited: the exit lags by milliseconds, and a parent this fast writes
    # more than the whole cap in that time, so the child's rows were all trimmed away by the PARENT and the test failed for a reason it does not test.
    while not done.exists() and child.poll() is None:
        V._record_start_attempt({"probe": "parent", "n": n})
        n += 1
    child.wait()
    rows = [json.loads(ln) for ln in V._start_history_path().read_text(encoding="utf-8").splitlines() if ln.strip()]
    kids = [r["n"] for r in rows if r.get("probe") == "child"]
    assert kids == list(range(150 - len(kids), 150)), "an attempt written by the other process was lost by a trim"
    assert kids and len(rows) <= 20


def test_the_jinja2_security_floor_rides_in_every_install_resolve(monkeypatch):
    """Row 620: vLLM renders a model's chat template through Jinja's sandbox, so the venv's Jinja2 is held at or above the
    version that fixed its known escapes, in the SAME resolve as vLLM, on both resolvers."""
    from src.maintenance.registry import load_registry

    assert V.JINJA2_FLOOR == "3.1.6"
    entry = next(a for a in load_registry() if a["id"] == "vllm-jinja2-floor")
    assert entry["pin"] == {"file": "src/llm/vllm_lifecycle.py", "const": "JINJA2_FLOOR_AS_OF"}
    for uv_ok, env in ((True, None), (False, None), (True, "pip")):
        _allow_install(monkeypatch)
        _fake_venv()
        if env:
            monkeypatch.setenv("OO_VLLM_RESOLVER", env)
        else:
            monkeypatch.delenv("OO_VLLM_RESOLVER", raising=False)
        calls: list[list[str]] = []
        V.run_install_job(FakeCtx(), version="0.26.0", runner=_record(calls, uv_ok=uv_ok))
        big = calls[-1]
        assert big[-1] == "vllm==0.26.0" and big[-2] == "jinja2>=3.1.6", big
