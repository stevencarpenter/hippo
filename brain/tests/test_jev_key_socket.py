"""The brain serves its Jev key to MCP processes over a private Unix socket."""

import asyncio
import logging
import os
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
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


async def _read(data_dir):
    return await asyncio.to_thread(read_key, data_dir)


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
    monkeypatch.setattr(jev_key_socket, "peer_uid", lambda _sock: os.getuid() + 1)
    server = await start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises(ValueError):
            await _read(data_dir)
    finally:
        await server.close()


async def test_refuses_a_client_whose_uid_is_unknown(data_dir, monkeypatch):
    monkeypatch.setattr(jev_key_socket, "peer_uid", lambda _sock: None)
    server = await start_key_server(data_dir, "brain-key")
    try:
        with pytest.raises(ValueError):
            await _read(data_dir)
    finally:
        await server.close()


async def test_refuses_a_client_whose_credentials_do_not_parse(data_dir, monkeypatch):
    def bad_credentials(_sock):
        raise struct.error("short buffer")

    monkeypatch.setattr(jev_key_socket, "peer_uid", bad_credentials)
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


async def test_a_path_over_the_unix_socket_limit_is_reported(data_dir, caplog):
    deep = data_dir / ("d" * 120)
    with caplog.at_level(logging.WARNING, logger=jev_key_socket.__name__):
        assert await start_key_server(deep, "brain-key") is None
    assert "AF_UNIX path limit" in caplog.text
    assert not deep.exists()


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
    server = await start_key_server(data_dir, "brain-key")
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


async def _retry_against_brain(data_dir, key="brain-key"):
    """Serve `key`, run one background lookup to its end, then stop serving."""
    server = await start_key_server(data_dir, key)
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
