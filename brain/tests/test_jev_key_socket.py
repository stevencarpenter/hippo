"""The brain serves its Jev key to MCP processes over a private Unix socket."""

import asyncio
import errno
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
import threading
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

import hippo_brain.mcp as mcp_module
from hippo_brain import jev_key_socket, retrieval
from hippo_brain.jev_key_socket import peer_uid, read_key, socket_path, start_key_server


@pytest.fixture
def data_dir():
    """A private directory with a path short enough for a Unix socket (104 bytes on macOS).

    It lives in /tmp, not the caller's TMPDIR, which can be too long for AF_UNIX.
    """
    path = Path(tempfile.mkdtemp(prefix="hk-", dir="/tmp"))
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


def _assert_not_serving(data_dir):
    """A stopped brain leaves its socket file; no process answers on it."""
    with pytest.raises(OSError):
        read_key(data_dir)


async def test_serves_the_key_on_a_private_socket(data_dir):
    server = start_key_server(data_dir, "brain-key")
    try:
        path = socket_path(data_dir)
        mode = path.lstat().st_mode
        assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600
        assert await _read(data_dir) == "brain-key"
        assert await _read(data_dir) == "brain-key"
    finally:
        server.close()
    assert stat.S_ISSOCK(path.lstat().st_mode), "the next claimant removes the socket"
    _assert_not_serving(data_dir)
    server = start_key_server(data_dir, "next-key")
    try:
        assert await _read(data_dir) == "next-key"
    finally:
        server.close()


async def test_no_socket_without_a_key(data_dir):
    assert start_key_server(data_dir, "") is None
    assert not socket_path(data_dir).exists()
    with pytest.raises(OSError):
        read_key(data_dir)


async def test_stale_socket_is_removed_at_startup(data_dir):
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(socket_path(data_dir)))
    stale.close()
    assert socket_path(data_dir).exists()

    assert start_key_server(data_dir, "") is None
    assert not socket_path(data_dir).exists()

    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(socket_path(data_dir)))
    stale.close()
    server = start_key_server(data_dir, "fresh-key")
    try:
        assert await _read(data_dir) == "fresh-key"
    finally:
        server.close()


async def test_a_regular_file_at_the_socket_path_is_left_alone(data_dir):
    socket_path(data_dir).write_text("not a socket")
    assert start_key_server(data_dir, "brain-key") is None
    assert socket_path(data_dir).read_text() == "not a socket"


async def test_refuses_a_parent_other_users_can_read(data_dir):
    os.chmod(data_dir, 0o755)
    assert start_key_server(data_dir, "brain-key") is None
    assert not socket_path(data_dir).exists()


async def test_creates_a_missing_parent_private(data_dir):
    child = data_dir / "hippo"
    server = start_key_server(child, "brain-key")
    try:
        assert stat.S_IMODE(child.stat().st_mode) == 0o700
        assert await _read(child) == "brain-key"
    finally:
        server.close()


async def test_refuses_a_client_with_another_uid(data_dir, monkeypatch):
    _patch_server_peer_uid(monkeypatch, lambda _sock: os.getuid() + 1)
    server = start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises(ValueError):
            await _read(data_dir)
    finally:
        server.close()


async def test_refuses_a_client_whose_uid_is_unknown(data_dir, monkeypatch):
    _patch_server_peer_uid(monkeypatch, lambda _sock: None)
    server = start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises(ValueError):
            await _read(data_dir)
    finally:
        server.close()


async def test_refuses_a_client_whose_credentials_do_not_parse(data_dir, monkeypatch):
    def bad_credentials(_sock):
        raise struct.error("short buffer")

    _patch_server_peer_uid(monkeypatch, bad_credentials)
    server = start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises(ValueError):
            await _read(data_dir)
    finally:
        server.close()


@pytest.fixture
def fast_takeover(monkeypatch):
    monkeypatch.setattr(jev_key_socket, "_TAKEOVER_RETRY_SECONDS", 0.05)


async def _wait_for_key(data_dir, key):
    for _ in range(100):
        try:
            if await _read(data_dir) == key:
                return
        except OSError, ValueError:
            pass
        await asyncio.sleep(0.02)
    raise AssertionError(f"{key} was never served")


async def test_an_overlapping_brain_takes_over_when_the_first_closes(
    data_dir, fast_takeover, caplog
):
    first = start_key_server(data_dir, "first-key")
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        second = start_key_server(data_dir, "second-key")
        assert start_key_server(data_dir, "") is None
    try:
        assert "takes over when it exits" in caplog.text
        await asyncio.sleep(0.2)
        assert await _read(data_dir) == "first-key"
        first.close()
        await _wait_for_key(data_dir, "second-key")
    finally:
        first.close()
        second.close()
    _assert_not_serving(data_dir)


async def test_a_waiting_brain_that_closes_leaves_the_live_socket(data_dir, fast_takeover):
    first = start_key_server(data_dir, "first-key")
    try:
        second = start_key_server(data_dir, "second-key")
        second.close()
        assert await _read(data_dir) == "first-key"
    finally:
        first.close()


async def test_serves_the_reference_with_the_key(data_dir):
    server = start_key_server(data_dir, "brain-key", REF)
    try:
        assert await asyncio.to_thread(read_key, data_dir) == (REF, "brain-key")
    finally:
        server.close()


@pytest.fixture
def fallback_root(data_dir, monkeypatch):
    """Point the /tmp fallback at a private test directory."""
    root = data_dir / "tmp"
    root.mkdir()
    monkeypatch.setattr(jev_key_socket, "_FALLBACK_ROOT", root)
    return root


def _fallback(root, data_dir):
    directory = Path(data_dir).resolve()
    try:
        info = directory.stat()
        identity = f"{info.st_dev}:{info.st_ino}".encode()
    except FileNotFoundError:
        identity = os.fsencode(directory)
    digest = hashlib.sha256(identity).hexdigest()[:12]
    return Path(root) / f"hippo-{os.getuid()}" / f"jev-{digest}.sock"


def test_a_long_data_dir_falls_back_to_tmp_whatever_tmpdir_says(monkeypatch):
    deep = Path("/Users/someone") / ("d" * 120)
    monkeypatch.setenv("TMPDIR", "/var/folders/xy/T")
    path = socket_path(deep)
    assert path == _fallback("/tmp", deep)
    monkeypatch.delenv("TMPDIR")
    assert socket_path(deep) == path
    assert socket_path("/x/hippo") == Path("/x/hippo/jev-key.sock")


async def test_aliases_of_one_data_dir_select_one_socket(data_dir):
    real = data_dir / "real"
    real.mkdir(mode=0o700)
    (data_dir / "link").symlink_to(real)
    assert socket_path(data_dir / "link") == socket_path(real) == real.resolve() / "jev-key.sock"
    server = start_key_server(data_dir / "link", "brain-key")
    try:
        assert await _read(real) == "brain-key"
    finally:
        server.close()


def test_the_fallback_name_follows_the_resolved_data_dir(data_dir):
    real = data_dir / "real"
    real.mkdir()
    (data_dir / "link").symlink_to(real)
    name = "d" * 120
    assert socket_path(data_dir / "link" / name) == socket_path(real / name)
    assert socket_path(real / name) != socket_path(real / ("e" * 120))


async def test_a_long_data_dir_is_served_from_the_private_fallback(data_dir, fallback_root):
    deep = data_dir / ("d" * 120)
    server = start_key_server(deep, "brain-key")
    path = socket_path(deep)
    try:
        assert stat.S_IMODE(deep.stat().st_mode) == 0o700, "the brain creates its data dir"
        assert path == _fallback(fallback_root, deep)
        assert stat.S_IMODE(path.parent.lstat().st_mode) == 0o700
        assert await _read(deep) == "brain-key"
    finally:
        server.close()
    _assert_not_serving(deep)


def test_the_fallback_name_follows_the_data_dir_identity_not_its_spelling(data_dir):
    deep = data_dir / ("d" * 120)
    deep.mkdir()
    other = data_dir / ("D" * 120)
    if not other.exists():
        pytest.skip("case-sensitive file system")
    assert socket_path(other) == socket_path(deep)
    assert str(other) != str(deep)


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
        assert start_key_server(deep, "brain-key") is None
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
        assert start_key_server(deep, "brain-key") is None
    assert "owned by another user" in caplog.text
    with pytest.raises(PermissionError, match="owned by another user"):
        read_key(deep)


async def test_a_path_over_the_unix_socket_limit_is_reported(data_dir, monkeypatch, caplog):
    root = data_dir / ("t" * 120)
    monkeypatch.setattr(jev_key_socket, "_FALLBACK_ROOT", root)
    deep = data_dir / ("d" * 120)
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        assert start_key_server(deep, "brain-key") is None
    assert "AF_UNIX path limit" in caplog.text
    assert not root.exists()


def _hold_claim_lock(data_dir):
    """Lock the ownership file through a separate open file description; close the fd to release."""
    path = socket_path(data_dir)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


async def test_a_held_lock_leaves_the_path_alone_without_blocking(data_dir, caplog):
    path = socket_path(data_dir)
    leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    leftover.bind(str(path))
    leftover.close()
    inode = path.lstat().st_ino
    fd = _hold_claim_lock(data_dir)
    try:
        started = time.monotonic()
        assert start_key_server(data_dir, "") is None
        waiting = start_key_server(data_dir, "brain-key")
        assert time.monotonic() - started < 0.5
        assert path.lstat().st_ino == inode
        waiting.close()
        assert path.lstat().st_ino == inode
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    ("key", "ref"), [("secret-\udc80-value", REF), ("secret-value", "op://vault/item\nfield")]
)
async def test_a_payload_that_cannot_be_served_is_logged_without_the_key(
    data_dir, caplog, key, ref
):
    with caplog.at_level(logging.DEBUG, logger=jev_key_socket.__name__):
        assert start_key_server(data_dir, key, ref) is None
    assert "not valid UTF-8" in caplog.text
    assert "secret" not in caplog.text
    assert not socket_path(data_dir).exists()


def test_read_key_has_one_deadline_for_all_reads(data_dir):
    path = str(socket_path(data_dir))
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)
    stop = threading.Event()

    def trickle():
        conn, _ = listener.accept()
        with conn:
            while not stop.wait(0.1):
                conn.sendall(b"x")

    thread = threading.Thread(target=trickle)
    thread.start()
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            read_key(data_dir, timeout=0.3)
        assert time.monotonic() - started < 0.6
    finally:
        stop.set()
        thread.join(5)
        listener.close()


async def test_read_refuses_a_socket_in_a_shared_directory(data_dir, monkeypatch):
    server = start_key_server(data_dir, "brain-key")
    try:
        os.chmod(data_dir, 0o777)
        with pytest.raises(PermissionError):
            read_key(data_dir)
    finally:
        os.chmod(data_dir, 0o700)
        server.close()


async def test_read_refuses_a_server_with_another_uid(data_dir, monkeypatch):
    server = start_key_server(data_dir, "brain-key")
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
        server.close()


def test_read_refuses_a_path_that_is_not_a_socket(data_dir):
    socket_path(data_dir).write_text("ref\nkey\n")
    with pytest.raises(PermissionError):
        read_key(data_dir)


def test_only_one_process_holds_the_ownership_lock(data_dir):
    path = socket_path(data_dir)
    first = jev_key_socket._try_lock(path)
    try:
        assert first is not None
        assert jev_key_socket._try_lock(path) is None
    finally:
        os.close(first)
    second = jev_key_socket._try_lock(path)
    assert second is not None
    os.close(second)
    lock = path.with_name(path.name + ".lock")
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


async def test_the_unavailable_warning_names_the_cause(data_dir, caplog):
    os.chmod(data_dir, 0o755)
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        assert start_key_server(data_dir, "brain-key") is None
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


async def test_a_read_succeeds_while_the_event_loop_is_blocked(data_dir):
    server = start_key_server(data_dir, "brain-key", REF)
    result = {}

    def client():
        try:
            result["value"] = read_key(data_dir, timeout=1.0)
        except Exception as exc:
            result["value"] = exc

    try:
        thread = threading.Thread(target=client)
        thread.start()
        # Block this test's event loop past the client's deadline, as a slow SQLite write does.
        time.sleep(1.5)
        thread.join(5)
        assert result["value"] == (REF, "brain-key")
    finally:
        server.close()


async def test_close_is_bounded_and_stops_serving(data_dir, fast_takeover):
    serving = start_key_server(data_dir, "first-key")
    waiting = start_key_server(data_dir, "second-key")
    for server in (waiting, serving):
        started = time.monotonic()
        server.close()
        assert time.monotonic() - started < 1.0
        assert not server._thread.is_alive()
    _assert_not_serving(data_dir)


async def test_a_replaced_lock_file_keeps_the_new_owners_socket(data_dir):
    first = start_key_server(data_dir, "first-key")
    path = socket_path(data_dir)
    lock = path.with_name(path.name + ".lock")
    lock.unlink()
    second = start_key_server(data_dir, "second-key")
    try:
        assert await _read(data_dir) == "second-key"
        first.close()
        assert await _read(data_dir) == "second-key"
    finally:
        first.close()
        second.close()
    _assert_not_serving(data_dir)


def test_a_lock_on_a_replaced_lock_file_is_not_acquired(data_dir, monkeypatch):
    path = socket_path(data_dir)
    lock = path.with_name(path.name + ".lock")
    real_flock = fcntl.flock

    def replace_then_lock(fd, operation):
        lock.unlink()
        lock.write_text("")
        real_flock(fd, operation)

    monkeypatch.setattr(jev_key_socket.fcntl, "flock", replace_then_lock)
    assert jev_key_socket._try_lock(path) is None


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
    # _init_state configures process-wide retrieval tuning; restore it after the test.
    monkeypatch.setattr(retrieval, "_active_tuning", retrieval.get_tuning())

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)


async def test_mcp_reads_the_key_from_the_brain_and_never_runs_op(
    tmp_path, data_dir, monkeypatch, no_op_subprocess
):
    _mcp_config(tmp_path, monkeypatch, data_dir)
    server = start_key_server(data_dir, "brain-key", REF)
    try:
        await asyncio.to_thread(mcp_module._init_state)
    finally:
        server.close()

    try:
        assert mcp_module._state.jev_client._api_key == "brain-key"
        assert "TYPESAFE_API_KEY" not in os.environ
        assert no_op_subprocess == []
    finally:
        await mcp_module._close_jev_client()


async def _retry_against_brain(data_dir, key="brain-key", ref=REF):
    """Serve `key` labelled with `ref`, run one background lookup to its end, then stop serving."""
    server = start_key_server(data_dir, key, ref)
    try:
        mcp_module._state.jev_retry_at = 0.0
        thread = mcp_module._retry_jev_lookup()
        assert thread is not None
        await asyncio.to_thread(thread.join, 5)
        assert not thread.is_alive()
    finally:
        server.close()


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


def test_server_keeps_serving_after_an_accept_error(data_dir, monkeypatch):
    real_claim = jev_key_socket._claim

    class FlakyListener:
        def __init__(self, sock):
            self._sock = sock
            self._failed = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._sock.close()

        def accept(self):
            conn, addr = self._sock.accept()
            if not self._failed:
                self._failed = True
                conn.close()
                raise OSError(errno.EMFILE, "Too many open files")
            return conn, addr

    def flaky_claim(path):
        claim = real_claim(path)
        if claim is None:
            return None
        fd, listener = claim
        return fd, FlakyListener(listener)

    monkeypatch.setattr(jev_key_socket, "_claim", flaky_claim)
    server = start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises((OSError, ValueError)):
            read_key(data_dir)
        assert read_key(data_dir) == ("", "brain-key")
    finally:
        server.close()
    _assert_not_serving(data_dir)


class _RejectedClient:
    auth_rejected = True
    _api_key = "rejected-key"

    def __init__(self):
        self.closed = threading.Event()

    async def aclose(self):
        self.closed.set()


@pytest.mark.parametrize("brain", ["missing", "another reference"])
async def test_mcp_retires_a_rejected_key_when_the_lookup_fails(
    tmp_path, data_dir, monkeypatch, no_op_subprocess, brain
):
    _mcp_config(tmp_path, monkeypatch, data_dir)
    mcp_module._init_state()
    rejected = _RejectedClient()
    mcp_module._state.jev_client, mcp_module._state.jev_key_source = rejected, "brain"

    if brain == "missing":
        mcp_module._state.jev_retry_at = 0.0
        thread = mcp_module._retry_jev_lookup()
        await asyncio.to_thread(thread.join, 5)
    else:
        await _retry_against_brain(data_dir, key="shell-key", ref="")

    assert mcp_module._state.jev_client is None, "no request goes out with the rejected key"
    with mcp_module._leased_jev_client() as client:
        assert client is None
    assert await asyncio.to_thread(rejected.closed.wait, 5)


async def test_mcp_keeps_a_client_that_replaced_the_rejected_one(
    tmp_path, data_dir, monkeypatch, no_op_subprocess
):
    _mcp_config(tmp_path, monkeypatch, data_dir)
    mcp_module._init_state()
    rejected, newer = _RejectedClient(), _RejectedClient()
    mcp_module._state.jev_client = newer
    generation = mcp_module._state.jev_generation
    mcp_module._drop_rejected_client(mcp_module._state, generation, rejected)
    assert mcp_module._state.jev_client is newer
    newer.auth_rejected = False
    mcp_module._drop_rejected_client(mcp_module._state, generation, newer)
    assert mcp_module._state.jev_client is newer


def test_a_thread_that_does_not_start_releases_the_claim(data_dir, monkeypatch, caplog):
    class NoThread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(
        jev_key_socket, "threading", SimpleNamespace(Thread=NoThread, Event=threading.Event)
    )
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        assert start_key_server(data_dir, "brain-key") is None
    assert "thread did not start" in caplog.text
    assert "brain-key" not in caplog.text
    _assert_not_serving(data_dir)
    fd = jev_key_socket._try_lock(socket_path(data_dir))
    assert fd is not None, "the lock is released"
    os.close(fd)

    monkeypatch.undo()
    server = start_key_server(data_dir, "brain-key")
    try:
        assert read_key(data_dir) == ("", "brain-key")
    finally:
        server.close()


def test_nfc_and_nfd_spellings_select_one_socket(data_dir):
    base = data_dir.resolve()
    accents = "\u00e9" * 5  # five composed e-acute: 10 bytes in NFC, 15 in NFD.
    # Make the NFC socket path exactly the 100-byte limit, so the NFD spelling exceeds it.
    pad = 100 - len(os.fsencode(base / accents / "jev-key.sock"))
    assert pad > 0
    nfc = base / ("a" * pad + accents)
    nfd = Path(unicodedata.normalize("NFD", str(nfc)))
    assert str(nfc) != str(nfd)
    assert len(os.fsencode(nfd / "jev-key.sock")) > 100
    assert socket_path(nfd) == socket_path(nfc) == nfc / "jev-key.sock"

    # Past the threshold, a missing directory hashes its NFC spelling.
    longer_nfc = base / ("a" * (pad + 10) + accents)
    longer_nfd = Path(unicodedata.normalize("NFD", str(longer_nfc)))
    assert socket_path(longer_nfd) == socket_path(longer_nfc) != longer_nfc / "jev-key.sock"
