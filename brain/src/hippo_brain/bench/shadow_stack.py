from __future__ import annotations

import dataclasses
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import httpx


def _toml_basic_string(value: str) -> str:
    value = value.replace("\\", "\\\\")
    value = value.replace('"', '\\"')
    value = value.replace("\n", "\\n")
    value = value.replace("\r", "\\r")
    value = value.replace("\t", "\\t")
    return f'"{value}"'


@dataclasses.dataclass
class ShadowStack:
    daemon_proc: subprocess.Popen
    brain_proc: subprocess.Popen
    run_tree: pathlib.Path
    process_group_id: int
    brain_base_url: str
    tmpdir: pathlib.Path | None = None


def _build_env(
    *,
    run_tree: pathlib.Path,
    run_id: str,
    model_id: str,
    corpus_version: str,
    embedding_model: str,
    otel_enabled: bool,
    tmpdir: pathlib.Path | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(run_tree)
    env["XDG_DATA_HOME"] = str(run_tree)
    env.pop("XDG_CONFIG_HOME", None)
    if tmpdir is not None:
        env["TMPDIR"] = str(tmpdir)
    env["OTEL_RESOURCE_ATTRIBUTES"] = (
        f"service.namespace=hippo-bench,"
        f"bench.run_id={run_id},"
        f"bench.model_id={model_id},"
        f"bench.corpus_version={corpus_version},"
        f"bench.embedding_model={embedding_model}"
    )
    if otel_enabled:
        env["HIPPO_OTEL_ENABLED"] = "1"
    else:
        env.pop("HIPPO_OTEL_ENABLED", None)
    return env


def _write_shadow_config(
    run_tree: pathlib.Path,
    brain_port: int,
    *,
    inference_base_url: str,
    enrichment_model: str,
    embedding_model: str,
) -> None:
    config_dir = run_tree / ".config" / "hippo"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "config.toml"
    config_path.write_text(
        f"[storage]\ndata_dir = {_toml_basic_string(str(run_tree))}\n\n"
        f"[brain]\nport = {brain_port}\n\n"
        f"[inference]\nbase_url = {_toml_basic_string(inference_base_url)}\n\n"
        f"[models]\n"
        f"enrichment = {_toml_basic_string(enrichment_model)}\n"
        f"embedding = {_toml_basic_string(embedding_model)}\n"
        f"query = {_toml_basic_string(enrichment_model)}\n",
        encoding="utf-8",
    )


def _spawn_pgrp_pair(
    *,
    daemon_cmd: list[str],
    brain_cmd: list[str],
    env: dict[str, str],
    daemon_log: pathlib.Path,
    brain_log: pathlib.Path,
) -> tuple[subprocess.Popen, subprocess.Popen, int]:
    """POSIX requires both children to share a session before they can join the same process group."""
    with open(daemon_log, "ab") as daemon_log_f:
        daemon_proc = subprocess.Popen(
            daemon_cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=daemon_log_f,
            preexec_fn=lambda: os.setpgid(0, 0),
        )

    # POSIX denies setpgid after the child calls exec. The child also sets its group before exec.
    try:
        os.setpgid(daemon_proc.pid, daemon_proc.pid)
    except ProcessLookupError, PermissionError:
        pass

    liveness_deadline = time.monotonic() + 0.2
    while time.monotonic() < liveness_deadline:
        if daemon_proc.poll() is not None:
            raise RuntimeError(
                f"daemon exited with code {daemon_proc.returncode} before "
                f"becoming pgrp leader; see {daemon_log} for stderr"
            )
        time.sleep(0.02)
    daemon_pgid = daemon_proc.pid

    try:
        with open(brain_log, "ab") as brain_log_f:
            brain_proc = subprocess.Popen(
                brain_cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=brain_log_f,
                preexec_fn=lambda: os.setpgid(0, daemon_pgid),
            )
    except BaseException:
        try:
            os.killpg(daemon_pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            daemon_proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        raise

    return daemon_proc, brain_proc, daemon_pgid


def spawn_shadow_stack(
    *,
    run_tree: pathlib.Path,
    run_id: str,
    model_id: str,
    corpus_version: str,
    embedding_model: str,
    inference_base_url: str,
    brain_port: int = 18923,
    otel_enabled: bool = False,
) -> ShadowStack:
    """Start the daemon and brain against the corpus database already copied to run_tree/hippo.db."""
    run_tree = pathlib.Path(run_tree)
    logs_dir = run_tree / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    _write_shadow_config(
        run_tree,
        brain_port,
        inference_base_url=inference_base_url,
        enrichment_model=model_id,
        embedding_model=embedding_model,
    )

    # The macOS temporary directory can exceed the Unix socket path limit after the socket name is added.
    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="hb-", dir="/tmp"))

    try:
        env = _build_env(
            run_tree=run_tree,
            run_id=run_id,
            model_id=model_id,
            corpus_version=corpus_version,
            embedding_model=embedding_model,
            otel_enabled=otel_enabled,
            tmpdir=tmpdir,
        )

        hippo_bin = shutil.which("hippo") or "hippo"
        uv_bin = shutil.which("uv") or "uv"

        daemon_proc, brain_proc, daemon_pgid = _spawn_pgrp_pair(
            daemon_cmd=[hippo_bin, "serve", "--bench"],
            brain_cmd=[uv_bin, "run", "--project", "brain", "hippo-brain", "serve"],
            env=env,
            daemon_log=logs_dir / "daemon.log",
            brain_log=logs_dir / "brain.log",
        )
    except BaseException:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise

    return ShadowStack(
        daemon_proc=daemon_proc,
        brain_proc=brain_proc,
        run_tree=run_tree,
        process_group_id=daemon_pgid,
        brain_base_url=f"http://127.0.0.1:{brain_port}",
        tmpdir=tmpdir,
    )


def wait_for_brain_ready(stack: ShadowStack, timeout_sec: float = 60.0) -> float:
    """Poll /health until 200. Returns elapsed seconds.

    Raises TimeoutError if the brain never responds, OR RuntimeError if the
    daemon dies during the wait — second-line check beyond _spawn_pgrp_pair's
    bounded liveness window. The brain doesn't talk to the daemon during
    startup, so brain `/health` could return 200 while the daemon is dead;
    this catcher prevents us from declaring readiness in that state.
    """
    start = time.monotonic()
    deadline = start + timeout_sec
    url = f"{stack.brain_base_url}/health"
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if stack.daemon_proc.poll() is not None:
            raise RuntimeError(
                f"daemon exited with code {stack.daemon_proc.returncode} "
                f"during brain readiness wait; see {stack.run_tree}/logs/daemon.log"
            )
        try:
            resp = httpx.get(url, timeout=2.0)
            if resp.status_code == 200:
                return time.monotonic() - start
        except Exception as e:
            last_err = e
        time.sleep(0.25)
    raise TimeoutError(f"brain not ready at {url} within {timeout_sec}s (last_err={last_err!r})")


def teardown_shadow_stack(stack: ShadowStack, sigkill_timeout_sec: float = 10.0) -> None:
    """SIGTERM the process group, wait, SIGKILL if still alive, then clean tmpdir."""
    pgid = stack.process_group_id
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        _cleanup_tmpdir(stack)
        return

    deadline = time.monotonic() + sigkill_timeout_sec
    while time.monotonic() < deadline:
        daemon_done = stack.daemon_proc.poll() is not None
        brain_done = stack.brain_proc.poll() is not None
        if daemon_done and brain_done:
            _cleanup_tmpdir(stack)
            return
        time.sleep(0.1)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        print(
            f"shadow_stack: pgrp {pgid} disappeared before SIGKILL "
            f"(likely benign race; investigate {stack.run_tree}/logs if leaks suspected)",
            file=sys.stderr,
        )
    _cleanup_tmpdir(stack)


def _cleanup_tmpdir(stack: ShadowStack) -> None:
    if stack.tmpdir is None:
        return

    def _on_rmtree_exc(_func, path, exc):
        print(
            f"shadow_stack: tmpdir cleanup leaked {path}: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )

    shutil.rmtree(stack.tmpdir, onexc=_on_rmtree_exc)
