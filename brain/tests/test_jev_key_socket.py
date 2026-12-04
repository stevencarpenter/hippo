"""The brain serves its Jev key to MCP processes over a private Unix socket."""

import asyncio
import fcntl
import hashlib
import logging
import os
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import hippo_brain.mcp as mcp_module
from hippo_brain import jev_key_socket
from hippo_brain.jev_key_socket import peer_uid, read_key, socket_path, start_key_server


@pytest.fixture
def data_dir():
    """A private directory with a path short enough for a Unix socket (104 bytes on macOS)."""
    path = Path(tempfile.mkdtemp(prefix="hk-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def no_op_subprocess(monkeypatch):
    """Fail any attempt to run a subprocess, which would be the 1Password CLI."""
    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise AssertionError(f"unexpected subprocess: {args!r}")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    return calls


REF = "op://vault/item/field"


def _patch_server_peer_uid(monkeypatch, fake):
    """Replace peer_uid for the server's accepted socket only; the client check stays real."""
    real = jev_key_socket.peer_uid
    monkeypatch.setattr(
        jev_key_socket, "peer_uid", lambda sock: fake(sock) if sock.getsockname() else real(sock)
    )


async def _read(data_dir):
    return (await asyncio.to_thread(read_key, data_dir))[1]


async def test_serves_the_key_on_a_private_socket(data_dir):
    server = await start_key_server(data_dir, "brain-key")
    try:
        path = socket_path(data_dir)
        mode = path.lstat().st_mode
        assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600
        assert await _read(data_dir) == "brain-key"
        assert await _read(data_dir) == "brain-key"
    finally:
        await server.close()
    assert not path.exists()


async def test_no_socket_without_a_key(data_dir):
    assert await start_key_server(data_dir, "") is None
    assert not socket_path(data_dir).exists()
    with pytest.raises(OSError):
        read_key(data_dir)


async def test_stale_socket_is_removed_at_startup(data_dir):
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(socket_path(data_dir)))
    stale.close()
    assert socket_path(data_dir).exists()

    assert await start_key_server(data_dir, "") is None
    assert not socket_path(data_dir).exists()

    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(socket_path(data_dir)))
    stale.close()
    server = await start_key_server(data_dir, "fresh-key")
    try:
        assert await _read(data_dir) == "fresh-key"
    finally:
        await server.close()


async def test_a_regular_file_at_the_socket_path_is_left_alone(data_dir):
    socket_path(data_dir).write_text("not a socket")
    assert await start_key_server(data_dir, "brain-key") is None
    assert socket_path(data_dir).read_text() == "not a socket"


async def test_refuses_a_parent_other_users_can_read(data_dir):
    os.chmod(data_dir, 0o755)
    assert await start_key_server(data_dir, "brain-key") is None
    assert not socket_path(data_dir).exists()


async def test_creates_a_missing_parent_private(data_dir):
    child = data_dir / "hippo"
    server = await start_key_server(child, "brain-key")
    try:
        assert stat.S_IMODE(child.stat().st_mode) == 0o700
        assert await _read(child) == "brain-key"
    finally:
        await server.close()


async def test_refuses_a_client_with_another_uid(data_dir, monkeypatch):
    _patch_server_peer_uid(monkeypatch, lambda _sock: os.getuid() + 1)
    server = await start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises(ValueError):
            await _read(data_dir)
    finally:
        await server.close()


async def test_refuses_a_client_whose_uid_is_unknown(data_dir, monkeypatch):
    _patch_server_peer_uid(monkeypatch, lambda _sock: None)
    server = await start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises(ValueError):
            await _read(data_dir)
    finally:
        await server.close()


async def test_refuses_a_client_whose_credentials_do_not_parse(data_dir, monkeypatch):
    def bad_credentials(_sock):
        raise struct.error("short buffer")

    _patch_server_peer_uid(monkeypatch, bad_credentials)
    server = await start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises(ValueError):
            await _read(data_dir)
    finally:
        await server.close()


async def test_a_second_brain_leaves_a_live_socket_alone(data_dir, caplog):
    first = await start_key_server(data_dir, "first-key")
    try:
        with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
            assert await start_key_server(data_dir, "second-key") is None
            assert await start_key_server(data_dir, "") is None
        assert "another brain already serves" in caplog.text
        assert await _read(data_dir) == "first-key"
    finally:
        await first.close()
    assert not socket_path(data_dir).exists()


async def test_serves_the_reference_with_the_key(data_dir):
    server = await start_key_server(data_dir, "brain-key", REF)
    try:
        assert await asyncio.to_thread(read_key, data_dir) == (REF, "brain-key")
    finally:
        await server.close()


@pytest.fixture
def fallback_root(data_dir, monkeypatch):
    """Point the /tmp fallback at a private test directory."""
    root = data_dir / "tmp"
    root.mkdir()
    monkeypatch.setattr(jev_key_socket, "_FALLBACK_ROOT", root)
    return root


def _fallback(root, data_dir):
    digest = hashlib.sha256(os.fsencode(Path(data_dir).resolve())).hexdigest()[:12]
    return Path(root) / f"hippo-{os.getuid()}" / f"jev-{digest}.sock"


def test_a_long_data_dir_falls_back_to_tmp_whatever_tmpdir_says(monkeypatch):
    deep = Path("/Users/someone") / ("d" * 120)
    monkeypatch.setenv("TMPDIR", "/var/folders/xy/T")
    path = socket_path(deep)
    assert path == _fallback("/tmp", deep)
    monkeypatch.delenv("TMPDIR")
    assert socket_path(deep) == path
    assert socket_path("/x/hippo") == Path("/x/hippo/jev-key.sock")


def test_the_fallback_name_follows_the_resolved_data_dir(data_dir):
    real = data_dir / "real"
    real.mkdir()
    (data_dir / "link").symlink_to(real)
    name = "d" * 120
    assert socket_path(data_dir / "link" / name) == socket_path(real / name)
    assert socket_path(real / name) != socket_path(real / ("e" * 120))


async def test_a_long_data_dir_is_served_from_the_private_fallback(data_dir, fallback_root):
    deep = data_dir / ("d" * 120)
    path = socket_path(deep)
    assert path == _fallback(fallback_root, deep)
    server = await start_key_server(deep, "brain-key")
    try:
        assert stat.S_IMODE(path.parent.lstat().st_mode) == 0o700
        assert await _read(deep) == "brain-key"
    finally:
        await server.close()
    assert not path.exists()
    assert not deep.exists()


def _symlink_to_a_private_dir(directory):
    target = directory.parent / "elsewhere"
    target.mkdir(mode=0o700)
    directory.symlink_to(target)


def _a_regular_file(directory):
    directory.write_text("")


def _group_readable(directory):
    directory.mkdir()
    os.chmod(directory, 0o750)


@pytest.mark.parametrize(
    ("make", "cause"),
    [
        (_symlink_to_a_private_dir, "is a symlink"),
        (_a_regular_file, "is not a directory"),
        (_group_readable, "accessible to other users"),
    ],
)
async def test_an_unsafe_fallback_dir_is_refused_by_both_ends(
    data_dir, fallback_root, caplog, make, cause
):
    deep = data_dir / ("d" * 120)
    make(socket_path(deep).parent)
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        assert await start_key_server(deep, "brain-key") is None
    assert cause in caplog.text
    with pytest.raises(PermissionError, match=cause):
        read_key(deep)


async def test_a_fallback_dir_owned_by_another_user_is_refused(
    data_dir, fallback_root, monkeypatch, caplog
):
    deep = data_dir / ("d" * 120)
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        assert await start_key_server(deep, "brain-key") is None
    assert "owned by another user" in caplog.text
    with pytest.raises(PermissionError, match="owned by another user"):
        read_key(deep)


async def test_a_path_over_the_unix_socket_limit_is_reported(data_dir, monkeypatch, caplog):
    root = data_dir / ("t" * 120)
    monkeypatch.setattr(jev_key_socket, "_FALLBACK_ROOT", root)
    deep = data_dir / ("d" * 120)
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        assert await start_key_server(deep, "brain-key") is None
    assert "AF_UNIX path limit" in caplog.text
    assert not root.exists()
    assert not deep.exists()


@pytest.fixture
def short_lock_wait(monkeypatch):
    monkeypatch.setattr(jev_key_socket, "_LOCK_WAIT_SECONDS", 0.2)


def _hold_claim_lock(data_dir):
    """Lock the claim file through a separate open file description; close the fd to release."""
    path = socket_path(data_dir)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


@pytest.mark.parametrize("key", ["brain-key", ""])
async def test_a_held_claim_lock_delays_startup_only_briefly(
    data_dir, short_lock_wait, caplog, key
):
    fd = _hold_claim_lock(data_dir)
    try:
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
            assert await start_key_server(data_dir, key) is None
        assert time.monotonic() - started < 1.5
    finally:
        os.close(fd)
    assert "stayed locked" in caplog.text and "continuing without it" in caplog.text
    assert not socket_path(data_dir).exists()


async def test_close_removes_the_socket_only_under_the_claim_lock(
    data_dir, short_lock_wait, caplog
):
    server = await start_key_server(data_dir, "brain-key")
    path = socket_path(data_dir)
    fd = _hold_claim_lock(data_dir)
    try:
        with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
            await server.close()
    finally:
        os.close(fd)
    # Neither KeyServer nor asyncio removed the socket without the lock.
    assert stat.S_ISSOCK(path.lstat().st_mode)
    assert "left in place" in caplog.text
    with pytest.raises(ConnectionRefusedError):
        read_key(data_dir)
    assert await start_key_server(data_dir, "") is None
    assert not path.exists()


async def test_read_refuses_a_socket_in_a_shared_directory(data_dir, monkeypatch):
    server = await start_key_server(data_dir, "brain-key")
    try:
        os.chmod(data_dir, 0o777)
        with pytest.raises(PermissionError):
            read_key(data_dir)
    finally:
        os.chmod(data_dir, 0o700)
        await server.close()


async def test_read_refuses_a_server_with_another_uid(data_dir, monkeypatch):
    server = await start_key_server(data_dir, "brain-key")
    try:
        real = jev_key_socket.peer_uid
        monkeypatch.setattr(
            jev_key_socket,
            "peer_uid",
            lambda sock: None if sock.getsockname() == "" else real(sock),
        )
        with pytest.raises(PermissionError):
            read_key(data_dir)
    finally:
        await server.close()


def test_read_refuses_a_path_that_is_not_a_socket(data_dir):
    socket_path(data_dir).write_text("ref\nkey\n")
    with pytest.raises(PermissionError):
        read_key(data_dir)


def test_concurrent_claims_never_both_win(data_dir):
    import threading

    path = socket_path(data_dir)
    for _ in range(30):
        barrier = threading.Barrier(2)
        won, lost = [], []

        def claim():
            barrier.wait()
            try:
                won.append(jev_key_socket._claim(path)[0])
            except jev_key_socket.SocketInUse:
                lost.append(True)

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert (len(won), len(lost)) == (1, 1)
        won[0].close()
        path.unlink()
    lock = path.with_name(path.name + ".lock")
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


async def test_the_unavailable_warning_names_the_cause(data_dir, caplog):
    os.chmod(data_dir, 0o755)
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        assert await start_key_server(data_dir, "brain-key") is None
    assert "accessible to other users" in caplog.text


def test_peer_uid_reports_the_connecting_user(data_dir):
    path = str(socket_path(data_dir))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(path)
        listener.listen(1)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(path)
            conn, _ = listener.accept()
            with conn:
                assert peer_uid(conn) == os.getuid()


def _mcp_config(tmp_path, monkeypatch, data_dir, ref='"op://vault/item/field"'):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "stale-inherited-key")
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[retrieval]\nrerank=true\nrerank_backend="jev"\n'
        f"[brain]\ntypesafe_api_key_op_ref={ref}\n"
        f'[storage]\ndata_dir="{data_dir}"\n'
    )
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)


async def test_mcp_reads_the_key_from_the_brain_and_never_runs_op(
    tmp_path, data_dir, monkeypatch, no_op_subprocess
):
    _mcp_config(tmp_path, monkeypatch, data_dir)
    server = await start_key_server(data_dir, "brain-key", REF)
    try:
        await asyncio.to_thread(mcp_module._init_state)
    finally:
        await server.close()

    try:
        assert mcp_module._state.jev_client._api_key == "brain-key"
        assert "TYPESAFE_API_KEY" not in os.environ
        assert no_op_subprocess == []
    finally:
        await mcp_module._close_jev_client()


async def _retry_against_brain(data_dir, key="brain-key", ref=REF):
    """Serve `key` labelled with `ref`, run one background lookup to its end, then stop serving."""
    server = await start_key_server(data_dir, key, ref)
    try:
        mcp_module._state.jev_retry_at = 0.0
        thread = mcp_module._retry_jev_lookup()
        assert thread is not None
        await asyncio.to_thread(thread.join, 5)
        assert not thread.is_alive()
    finally:
        await server.close()


async def test_mcp_runs_without_jev_when_the_brain_socket_is_missing(
    tmp_path, data_dir, monkeypatch, no_op_subprocess
):
    _mcp_config(tmp_path, monkeypatch, data_dir)
    mcp_module._init_state()
    assert mcp_module._state.jev_client is None
    assert "TYPESAFE_API_KEY" not in os.environ
    assert mcp_module._state.jev_retry_at > 0

    await _retry_against_brain(data_dir)

    try:
        assert mcp_module._state.jev_client._api_key == "brain-key"
        assert no_op_subprocess == []
    finally:
        await mcp_module._close_jev_client()


async def test_mcp_with_a_reference_ignores_a_brain_key_from_a_shell(
    tmp_path, data_dir, monkeypatch, no_op_subprocess
):
    _mcp_config(tmp_path, monkeypatch, data_dir)
    mcp_module._init_state()

    await _retry_against_brain(data_dir, key="shell-key", ref="")
    assert mcp_module._state.jev_client is None

    await _retry_against_brain(data_dir)
    try:
        assert mcp_module._state.jev_client._api_key == "brain-key"
    finally:
        await mcp_module._close_jev_client()


async def test_mcp_without_a_reference_retries_until_the_brain_serves(
    tmp_path, data_dir, monkeypatch, no_op_subprocess
):
    _mcp_config(tmp_path, monkeypatch, data_dir, ref='""')
    monkeypatch.delenv("TYPESAFE_API_KEY")
    mcp_module._init_state()
    assert mcp_module._state.jev_client is None

    await _retry_against_brain(data_dir)

    try:
        assert mcp_module._state.jev_client._api_key == "brain-key"
        assert mcp_module._state.jev_key_source == "brain"
        assert no_op_subprocess == []
    finally:
        await mcp_module._close_jev_client()


async def test_mcp_replaces_an_inherited_key_once_the_brain_serves(
    tmp_path, data_dir, monkeypatch, no_op_subprocess
):
    _mcp_config(tmp_path, monkeypatch, data_dir, ref='""')
    mcp_module._init_state()
    inherited = mcp_module._state.jev_client
    assert (inherited._api_key, mcp_module._state.jev_key_source) == ("stale-inherited-key", "env")

    mcp_module._state.jev_retry_at = 0.0
    thread = mcp_module._retry_jev_lookup()
    await asyncio.to_thread(thread.join, 5)
    assert mcp_module._state.jev_client is inherited, "no brain yet: keep the inherited client"

    await _retry_against_brain(data_dir)

    try:
        assert mcp_module._state.jev_client._api_key == "brain-key"
        assert mcp_module._state.jev_key_source == "brain"
        assert mcp_module._retry_jev_lookup() is None
    finally:
        await mcp_module._close_jev_client()


def test_mcp_uses_the_inherited_key_when_no_reference_is_configured(
    tmp_path, data_dir, monkeypatch, no_op_subprocess
):
    _mcp_config(tmp_path, monkeypatch, data_dir, ref='""')
    mcp_module._init_state()
    try:
        assert mcp_module._state.jev_client._api_key == "stale-inherited-key"
        assert no_op_subprocess == []
    finally:
        asyncio.run(mcp_module._close_jev_client())
