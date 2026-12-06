from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import time
import tomllib
from unittest.mock import MagicMock, patch

import httpx
import pytest

from hippo_brain.bench import shadow_stack
from hippo_brain.bench.shadow_stack import (
    ShadowStack,
    _spawn_pgrp_pair,
    spawn_shadow_stack,
    teardown_shadow_stack,
    wait_for_brain_ready,
)


def _spawn_kwargs(tmp_path: pathlib.Path, **overrides):
    return {
        "run_tree": tmp_path / "run-tree",
        "run_id": "run-2026-04-27-abc",
        "model_id": "qwen3.5-35b-a3b",
        "corpus_version": "corpus-v2",
        "embedding_model": "embedding-test",
        "inference_base_url": "http://localhost:8000/v1",
        **overrides,
    }


def test_spawn_threads_inference_base_url_into_config(tmp_path, monkeypatch):
    _capture_popen_calls(monkeypatch, tmp_path)
    model = 'model"quoted\\path\nwith\ttabs'
    run_tree = tmp_path / "run-tree"
    spawn_shadow_stack(
        **_spawn_kwargs(
            tmp_path,
            run_tree=run_tree,
            model_id=model,
            brain_port=18922,
            inference_base_url="http://inference.invalid:8100/v1",
        )
    )

    config = tomllib.loads((run_tree / ".config" / "hippo" / "config.toml").read_text())
    assert "lmstudio" not in config
    assert config["inference"]["base_url"] == "http://inference.invalid:8100/v1"
    assert config["models"]["enrichment"] == config["models"]["query"] == model
    assert config["models"]["embedding"] == "embedding-test"
    assert config["brain"]["port"] == 18922


def _capture_popen_calls(monkeypatch, tmp_path: pathlib.Path):
    calls: list[tuple[tuple, dict]] = []

    def fake_popen(*args, **kwargs):
        calls.append((args, kwargs))
        proc = MagicMock()
        proc.pid = 99999
        proc.poll.return_value = None
        proc.returncode = None
        return proc

    def fake_mkdtemp(prefix: str = "tmp", **_kwargs) -> str:
        d = tmp_path / f"{prefix}fake-mkdtemp"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    monkeypatch.setattr(shadow_stack.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(shadow_stack.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(shadow_stack.os, "getpgid", lambda _pid: 88888)
    monkeypatch.setattr(shadow_stack.os, "setpgid", lambda _pid, _pgid: None)
    return calls


def test_env_injection_otel_resource_attributes(tmp_path, monkeypatch):
    from opentelemetry.sdk.resources import Resource

    calls = _capture_popen_calls(monkeypatch, tmp_path)
    with patch.dict(os.environ, {}, clear=True):
        spawn_shadow_stack(**_spawn_kwargs(tmp_path))

    assert len(calls) == 2
    for _args, kwargs in calls:
        env = kwargs["env"]
        attrs = env["OTEL_RESOURCE_ATTRIBUTES"]
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", attrs)
        resource = Resource.create({"service.name": "test"}).attributes
        assert resource["service.name"] == "test"
        assert resource["service.namespace"] == "hippo-bench"
        assert resource["bench.run_id"] == "run-2026-04-27-abc"
        assert resource["bench.model_id"] == "qwen3.5-35b-a3b"
        assert resource["bench.corpus_version"] == "corpus-v2"


def test_env_injection_xdg_data_home(tmp_path, monkeypatch):
    calls = _capture_popen_calls(monkeypatch, tmp_path)
    run_tree = tmp_path / "run-tree"
    with patch.dict(os.environ, {}, clear=True):
        spawn_shadow_stack(**_spawn_kwargs(tmp_path, run_tree=run_tree))

    assert len(calls) == 2
    for _args, kwargs in calls:
        env = kwargs["env"]
        assert env["XDG_DATA_HOME"] == str(run_tree)
        assert env["HOME"] == str(run_tree)
        assert "XDG_CONFIG_HOME" not in env


def test_env_injection_isolates_tmpdir(tmp_path, monkeypatch):
    spawn = MagicMock(return_value=(MagicMock(), MagicMock(), 1234))
    monkeypatch.setattr(shadow_stack, "_spawn_pgrp_pair", spawn)
    monkeypatch.setenv("TMPDIR", "/var/folders/should-not-leak")
    stack = spawn_shadow_stack(**_spawn_kwargs(tmp_path))
    try:
        env = spawn.call_args.kwargs["env"]
        assert pathlib.Path(env["TMPDIR"]) == stack.tmpdir
        assert stack.tmpdir.parent == pathlib.Path("/tmp")
        assert stack.tmpdir.is_dir()
        assert len(os.fsencode(stack.tmpdir / "hippo-daemon.sock")) < 104
    finally:
        stack.tmpdir.rmdir()


def test_pgrp_setup_uses_preexec_fn_in_same_session(tmp_path, monkeypatch):
    """POSIX rejects setpgid when the target process group is in a different session."""
    calls = _capture_popen_calls(monkeypatch, tmp_path)
    with patch.dict(os.environ, {}, clear=True):
        spawn_shadow_stack(**_spawn_kwargs(tmp_path))

    assert len(calls) == 2
    daemon_kwargs = calls[0][1]
    brain_kwargs = calls[1][1]
    assert daemon_kwargs.get("start_new_session") is not True
    assert callable(daemon_kwargs.get("preexec_fn"))
    assert brain_kwargs.get("start_new_session") is not True
    assert callable(brain_kwargs.get("preexec_fn"))


def test_otel_disabled_by_default(tmp_path, monkeypatch):
    calls = _capture_popen_calls(monkeypatch, tmp_path)
    with patch.dict(os.environ, {"HIPPO_OTEL_ENABLED": "1"}, clear=True):
        spawn_shadow_stack(**_spawn_kwargs(tmp_path))

    assert len(calls) == 2
    for _args, kwargs in calls:
        env = kwargs["env"]
        assert env.get("HIPPO_OTEL_ENABLED", "0") in ("", "0")


def test_otel_enabled_when_requested(tmp_path, monkeypatch):
    calls = _capture_popen_calls(monkeypatch, tmp_path)
    with patch.dict(os.environ, {}, clear=True):
        spawn_shadow_stack(**_spawn_kwargs(tmp_path, otel_enabled=True))

    assert len(calls) == 2
    for _args, kwargs in calls:
        env = kwargs["env"]
        assert env["HIPPO_OTEL_ENABLED"] == "1"


def test_daemon_dead_after_spawn_raises_with_log_path(tmp_path, monkeypatch):
    popen_calls: list = []

    def fake_popen(*args, **kwargs):
        popen_calls.append((args, kwargs))
        proc = MagicMock()
        proc.pid = 99999
        proc.poll.return_value = 1 if len(popen_calls) == 1 else None
        proc.returncode = 1 if len(popen_calls) == 1 else None
        return proc

    def fake_mkdtemp(prefix: str = "tmp", **_kwargs) -> str:
        d = tmp_path / f"{prefix}mkdtemp"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    monkeypatch.setattr(shadow_stack.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(shadow_stack.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(shadow_stack.os, "setpgid", lambda _pid, _pgid: None)

    with patch.dict(os.environ, {}, clear=True), pytest.raises(RuntimeError) as exc_info:
        spawn_shadow_stack(**_spawn_kwargs(tmp_path))

    msg = str(exc_info.value)
    assert "daemon exited with code 1" in msg
    assert "daemon.log" in msg
    assert len(popen_calls) == 1


def test_brain_spawn_failure_kills_daemon_pgrp(tmp_path, monkeypatch):
    killpg_calls: list[tuple[int, int]] = []
    popen_calls: list = []

    def fake_popen(*_args, **_kwargs):
        if len(popen_calls) == 0:
            popen_calls.append("daemon")
            proc = MagicMock()
            proc.pid = 99999
            proc.poll.return_value = None
            return proc
        popen_calls.append("brain")
        raise OSError("ENFILE: too many open files")

    def fake_mkdtemp(prefix: str = "tmp", **_kwargs) -> str:
        d = tmp_path / f"{prefix}mkdtemp"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    monkeypatch.setattr(shadow_stack.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(shadow_stack.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(shadow_stack.os, "setpgid", lambda _pid, _pgid: None)
    monkeypatch.setattr(
        shadow_stack.os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig))
    )

    with patch.dict(os.environ, {}, clear=True), pytest.raises(OSError, match="ENFILE"):
        spawn_shadow_stack(**_spawn_kwargs(tmp_path))

    assert killpg_calls == [(99999, signal.SIGKILL)]
    assert popen_calls == ["daemon", "brain"]


def test_spawn_failure_cleans_tmpdir(tmp_path, monkeypatch):
    captured_tmpdir: list[str] = []

    def fake_mkdtemp(prefix: str = "tmp", **_kwargs) -> str:
        d = tmp_path / f"{prefix}mkdtemp"
        d.mkdir(parents=True, exist_ok=True)
        captured_tmpdir.append(str(d))
        return str(d)

    def fake_popen(*_args, **_kwargs):
        raise OSError("simulated spawn failure")

    monkeypatch.setattr(shadow_stack.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(shadow_stack.tempfile, "mkdtemp", fake_mkdtemp)

    with patch.dict(os.environ, {}, clear=True), pytest.raises(OSError):
        spawn_shadow_stack(**_spawn_kwargs(tmp_path))

    assert len(captured_tmpdir) == 1
    assert not pathlib.Path(captured_tmpdir[0]).exists(), "tmpdir must be cleaned on spawn failure"


def test_teardown_sigterm_then_sigkill(monkeypatch, tmp_path):
    daemon_proc = MagicMock()
    daemon_proc.poll.return_value = None
    brain_proc = MagicMock()
    brain_proc.poll.return_value = None

    stack = ShadowStack(
        daemon_proc=daemon_proc,
        brain_proc=brain_proc,
        run_tree=pathlib.Path("/tmp/x"),
        process_group_id=12345,
        brain_base_url="http://127.0.0.1:18923",
        tmpdir=tmp_path / "leftover-tmpdir",
    )
    (tmp_path / "leftover-tmpdir").mkdir()

    killpg_calls: list[tuple[int, int]] = []

    def fake_killpg(pgid, sig):
        killpg_calls.append((pgid, sig))

    monkeypatch.setattr(shadow_stack.os, "killpg", fake_killpg)

    teardown_shadow_stack(stack, sigkill_timeout_sec=0.05)

    assert len(killpg_calls) == 2
    assert killpg_calls[0] == (12345, signal.SIGTERM)
    assert killpg_calls[1] == (12345, signal.SIGKILL)
    assert not (tmp_path / "leftover-tmpdir").exists()


def test_teardown_tolerates_process_lookup_error(monkeypatch, tmp_path):
    daemon_proc = MagicMock()
    daemon_proc.poll.return_value = 0
    brain_proc = MagicMock()
    brain_proc.poll.return_value = 0

    stack = ShadowStack(
        daemon_proc=daemon_proc,
        brain_proc=brain_proc,
        run_tree=pathlib.Path("/tmp/x"),
        process_group_id=12345,
        brain_base_url="http://127.0.0.1:18923",
        tmpdir=tmp_path / "early-exit-tmpdir",
    )
    (tmp_path / "early-exit-tmpdir").mkdir()

    def fake_killpg(_pgid, _sig):
        raise ProcessLookupError("no such process group")

    monkeypatch.setattr(shadow_stack.os, "killpg", fake_killpg)

    teardown_shadow_stack(stack, sigkill_timeout_sec=0.05)
    assert not (tmp_path / "early-exit-tmpdir").exists()


def test_teardown_sigkill_pgrp_disappeared_logs_to_stderr(monkeypatch, tmp_path, capsys):
    daemon_proc = MagicMock()
    daemon_proc.poll.return_value = None
    brain_proc = MagicMock()
    brain_proc.poll.return_value = None

    stack = ShadowStack(
        daemon_proc=daemon_proc,
        brain_proc=brain_proc,
        run_tree=tmp_path / "fake-run-tree",
        process_group_id=99999,
        brain_base_url="http://127.0.0.1:18923",
        tmpdir=tmp_path / "tmpdir",
    )
    (tmp_path / "tmpdir").mkdir()

    killpg_calls: list[tuple[int, int]] = []

    def fake_killpg(pgid, sig):
        killpg_calls.append((pgid, sig))
        if sig == signal.SIGKILL:
            raise ProcessLookupError("pgrp gone between SIGTERM and SIGKILL")

    monkeypatch.setattr(shadow_stack.os, "killpg", fake_killpg)

    teardown_shadow_stack(stack, sigkill_timeout_sec=0.05)

    assert killpg_calls == [(99999, signal.SIGTERM), (99999, signal.SIGKILL)]
    err = capsys.readouterr().err
    assert "pgrp 99999 disappeared before SIGKILL" in err


def test_cleanup_tmpdir_logs_leaks_via_onexc(monkeypatch, tmp_path, capsys):
    daemon_proc = MagicMock()
    daemon_proc.poll.return_value = 0
    brain_proc = MagicMock()
    brain_proc.poll.return_value = 0

    stuck_tmpdir = tmp_path / "stuck-tmpdir"
    stuck_tmpdir.mkdir()

    stack = ShadowStack(
        daemon_proc=daemon_proc,
        brain_proc=brain_proc,
        run_tree=tmp_path / "fake-run-tree",
        process_group_id=12345,
        brain_base_url="http://127.0.0.1:18923",
        tmpdir=stuck_tmpdir,
    )

    monkeypatch.setattr(shadow_stack.os, "killpg", lambda _pgid, _sig: None)

    def fake_rmtree(_path, **kwargs):
        cb = kwargs.get("onexc")
        assert cb is not None, "_cleanup_tmpdir must pass onexc, not ignore_errors"
        cb(os.unlink, str(stuck_tmpdir / "leaked-socket"), PermissionError("EPERM"))

    monkeypatch.setattr(shadow_stack.shutil, "rmtree", fake_rmtree)

    teardown_shadow_stack(stack, sigkill_timeout_sec=0.05)

    err = capsys.readouterr().err
    assert "tmpdir cleanup leaked" in err
    assert "leaked-socket" in err
    assert "PermissionError" in err


def test_wait_for_brain_ready_timeout(monkeypatch):
    daemon_proc = MagicMock()
    daemon_proc.poll.return_value = None
    stack = ShadowStack(
        daemon_proc=daemon_proc,
        brain_proc=MagicMock(),
        run_tree=pathlib.Path("/tmp/x"),
        process_group_id=12345,
        brain_base_url="http://127.0.0.1:18923",
    )

    def fake_get(*_args, **_kwargs):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(shadow_stack.httpx, "get", fake_get)
    monkeypatch.setattr(shadow_stack.time, "sleep", lambda _s: None)

    with pytest.raises(TimeoutError):
        wait_for_brain_ready(stack, timeout_sec=0.05)


def test_wait_for_brain_ready_raises_when_daemon_dies_during_wait(monkeypatch):
    daemon_proc = MagicMock()
    daemon_proc.poll.return_value = 42
    daemon_proc.returncode = 42
    stack = ShadowStack(
        daemon_proc=daemon_proc,
        brain_proc=MagicMock(),
        run_tree=pathlib.Path("/tmp/x"),
        process_group_id=12345,
        brain_base_url="http://127.0.0.1:18923",
    )

    def fake_get(*_args, **_kwargs):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(shadow_stack.httpx, "get", fake_get)
    monkeypatch.setattr(shadow_stack.time, "sleep", lambda _s: None)

    with pytest.raises(RuntimeError, match="daemon exited with code 42"):
        wait_for_brain_ready(stack, timeout_sec=10.0)


@pytest.mark.skipif(
    sys.platform == "win32" or not hasattr(os, "setpgid"),
    reason="POSIX setpgid required",
)
def test_spawn_pgrp_pair_with_real_subprocesses(tmp_path):
    daemon_proc, brain_proc, daemon_pgid = _spawn_pgrp_pair(
        daemon_cmd=["/bin/sh", "-c", "sleep 30"],
        brain_cmd=["/bin/sh", "-c", "sleep 30"],
        env=os.environ.copy(),
        daemon_log=tmp_path / "daemon.log",
        brain_log=tmp_path / "brain.log",
    )
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                if (
                    os.getpgid(daemon_proc.pid) == daemon_pgid
                    and os.getpgid(brain_proc.pid) == daemon_pgid
                ):
                    break
            except ProcessLookupError:
                pytest.fail("a child exited before joining pgrp — likely EPERM")
            time.sleep(0.005)
        else:
            pytest.fail(
                f"children never converged on pgrp {daemon_pgid}: "
                f"daemon={os.getpgid(daemon_proc.pid)}, "
                f"brain={os.getpgid(brain_proc.pid)}"
            )

        assert os.getpgid(daemon_proc.pid) == daemon_pgid
        assert os.getpgid(brain_proc.pid) == daemon_pgid
        assert daemon_pgid == daemon_proc.pid
    finally:
        for proc in (brain_proc, daemon_proc):
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)


@pytest.mark.skipif(
    sys.platform == "win32" or not hasattr(os, "setpgid"),
    reason="POSIX setpgid required",
)
def test_spawn_pgrp_pair_raises_with_log_path_when_daemon_dies(tmp_path):
    daemon_log = tmp_path / "daemon.log"
    brain_log = tmp_path / "brain.log"

    with pytest.raises(RuntimeError) as exc_info:
        _spawn_pgrp_pair(
            daemon_cmd=["/bin/sh", "-c", "exit 17"],
            brain_cmd=["/bin/sh", "-c", "sleep 30"],
            env=os.environ.copy(),
            daemon_log=daemon_log,
            brain_log=brain_log,
        )

    msg = str(exc_info.value)
    assert "daemon exited with code 17" in msg
    assert str(daemon_log) in msg
    assert not brain_log.exists()
