"""Hand the brain's Jev key to local MCP processes over a private Unix socket.

The brain LaunchAgent resolves the key once at start. Each `hippo-mcp` process
reads it here instead of asking 1Password itself, so there is one credential
prompt per brain start, not one per MCP process. The key never touches disk.
"""

import asyncio
import logging
import os
import socket
import stat
import struct
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

SOCKET_NAME = "jev-key.sock"
READ_TIMEOUT_SECONDS = 1.0
_MAX_KEY_BYTES = 4096
# struct xucred from <sys/ucred.h>: u_int cr_version, then uid_t cr_uid.
_XUCRED_SIZE = 76
_SOL_LOCAL = 0
# sizeof(sun_path), including the terminating NUL.
_SUN_PATH_MAX = 104 if sys.platform == "darwin" else 108


class SocketInUse(OSError):
    """Another live process already serves the socket path."""


def socket_path(data_dir: str | os.PathLike[str]) -> Path:
    return Path(data_dir).expanduser() / SOCKET_NAME


def peer_uid(sock: socket.socket) -> int | None:
    """The connecting process's uid, or None when the platform exposes no peer credentials.

    The key server refuses a client whose uid is None, so an unknown platform fails closed.
    """
    if sys.platform == "darwin" and hasattr(socket, "LOCAL_PEERCRED"):
        raw = sock.getsockopt(_SOL_LOCAL, socket.LOCAL_PEERCRED, _XUCRED_SIZE)
        return struct.unpack_from("=II", raw)[1]
    if hasattr(socket, "SO_PEERCRED"):
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", raw)[1]
    return None


def _remove_stale(path: Path) -> None:
    """Unlink a socket nobody listens on. Raise SocketInUse when a live server owns it."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise FileExistsError(f"{path} exists and is not a socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(READ_TIMEOUT_SECONDS)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            path.unlink(missing_ok=True)
            return
        except FileNotFoundError:
            return
    raise SocketInUse(f"{path} is served by another live process")


def _describe(exc: OSError) -> str:
    return exc.strerror or str(exc) or type(exc).__name__


class KeyServer:
    """Serves one key, then a newline, to each same-uid client and closes the connection."""

    def __init__(self, path: Path, server: asyncio.Server, inode: int) -> None:
        self.path = path
        self._server = server
        self._inode = inode

    async def close(self) -> None:
        self._server.close()
        await self._server.wait_closed()
        try:
            if self.path.lstat().st_ino == self._inode:
                self.path.unlink()
        except FileNotFoundError:
            pass


async def start_key_server(data_dir: str | os.PathLike[str], key: str) -> KeyServer | None:
    """Remove a stale socket; serve `key` when it is non-empty. Never raises for a bad path."""
    path = socket_path(data_dir)
    length = len(os.fsencode(path))
    if length >= _SUN_PATH_MAX:
        logger.warning(
            "Jev key socket unavailable: %s is %d bytes, over the %d-byte AF_UNIX path limit",
            path,
            length,
            _SUN_PATH_MAX - 1,
        )
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.stat().st_mode & 0o077:
            raise PermissionError(f"{path.parent} is accessible to other users")
        _remove_stale(path)
    except SocketInUse:
        logger.warning("Jev key socket not served: another brain already serves %s", path)
        return None
    except OSError as exc:
        logger.warning(
            "Jev key socket unavailable at %s (%s: %s)", path, type(exc).__name__, _describe(exc)
        )
        return None
    if not key:
        return None

    payload = key.encode() + b"\n"
    uid = os.getuid()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            sock = writer.get_extra_info("socket")
            try:
                client = peer_uid(sock) if sock is not None else None
            except OSError, struct.error:
                client = None
            if client != uid:
                logger.warning("Jev key socket refused a client whose uid is not its own")
                return
            writer.write(payload)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    inode = None
    try:
        sock.bind(str(path))
        inode = path.lstat().st_ino
        os.chmod(path, 0o600)
        server = await asyncio.start_unix_server(handle, sock=sock)
    except OSError as exc:
        sock.close()
        # Remove only the file this call bound; a failed bind leaves another server's socket.
        try:
            if inode is not None and path.lstat().st_ino == inode:
                path.unlink()
        except FileNotFoundError:
            pass
        logger.warning(
            "Jev key socket unavailable at %s (%s: %s)", path, type(exc).__name__, _describe(exc)
        )
        return None
    logger.info("Jev key socket serving at %s", path)
    return KeyServer(path, server, inode)


def read_key(data_dir: str | os.PathLike[str], timeout: float = READ_TIMEOUT_SECONDS) -> str:
    """Fetch the key from a running brain. Raises OSError or ValueError when none is served."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(socket_path(data_dir)))
        data = b""
        while len(data) <= _MAX_KEY_BYTES:
            chunk = sock.recv(_MAX_KEY_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
    if len(data) > _MAX_KEY_BYTES:
        raise ValueError("Jev key socket sent an oversized reply")
    key = data.decode().strip()
    if not key:
        raise ValueError("Jev key socket sent no key")
    return key
