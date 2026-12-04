"""Hand the brain's Jev key to local MCP processes over a private Unix socket.

The brain LaunchAgent resolves the key once at start. Each `hippo-mcp` process
reads it here instead of asking 1Password itself, so there is one credential
prompt per brain start, not one per MCP process. The key never touches disk.
"""

import asyncio
import contextlib
import fcntl
import hashlib
import logging
import os
import socket
import stat
import struct
import sys
import time
from collections.abc import Iterator
from pathlib import Path

logger = logging.getLogger(__name__)

SOCKET_NAME = "jev-key.sock"
# A data_dir socket path over 100 bytes moves to a per-user directory under /tmp. TMPDIR is
# not used: the MCP SDK does not pass it to hippo-mcp, so the two ends would disagree.
_FALLBACK_ROOT = Path("/tmp")
_SHORT_PATH_BYTES = 100
# Brain startup waits at most this long for the claim lock, then runs without the socket.
_LOCK_WAIT_SECONDS = 2.0
_LOCK_RETRY_SECONDS = 0.05
READ_TIMEOUT_SECONDS = 1.0
_MAX_KEY_BYTES = 4096
# struct xucred from <sys/ucred.h>: u_int cr_version, then uid_t cr_uid.
_XUCRED_SIZE = 76
_SOL_LOCAL = 0
# sizeof(sun_path), including the terminating NUL.
_SUN_PATH_MAX = 104 if sys.platform == "darwin" else 108


class SocketInUse(OSError):
    """Another live process already serves the socket path."""


class LockBusy(OSError):
    """Another process held the claim lock for the whole wait budget."""


def _fallback_dir() -> Path:
    return _FALLBACK_ROOT / f"hippo-{os.getuid()}"


def socket_path(data_dir: str | os.PathLike[str]) -> Path:
    """The socket path both the brain and MCP use; short enough for AF_UNIX when possible."""
    directory = Path(data_dir).expanduser()
    candidate = directory / SOCKET_NAME
    if len(os.fsencode(candidate)) <= _SHORT_PATH_BYTES:
        return candidate
    digest = hashlib.sha256(os.fsencode(directory.resolve())).hexdigest()[:12]
    return _fallback_dir() / f"jev-{digest}.sock"


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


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


def _check_private_dir(directory: Path) -> None:
    """Accept only a directory this user owns that no other user can enter.

    The /tmp fallback directory must also not be a symlink, because other users can create
    entries in /tmp.
    """
    if directory == _fallback_dir():
        info = directory.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise PermissionError(f"{directory} is a symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError(f"{directory} is not a directory")
    else:
        info = directory.stat()
    if info.st_uid != os.getuid():
        raise PermissionError(f"{directory} is owned by another user")
    if info.st_mode & 0o077:
        raise PermissionError(f"{directory} is accessible to other users")


def _prepare_dir(directory: Path) -> None:
    """Create the socket directory with mode 0700 when it is missing, then check it."""
    if directory == _fallback_dir():
        with contextlib.suppress(FileExistsError):
            os.mkdir(directory, 0o700)
    else:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_private_dir(directory)


def _acquire_lock(path: Path) -> int:
    """Lock the sibling lock file and return its descriptor; closing it releases the lock.

    Retry a nonblocking lock for at most _LOCK_WAIT_SECONDS, so a stuck process cannot
    stop brain startup or shutdown. Raise LockBusy when the budget runs out.
    """
    lock = _lock_path(path)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusy(f"{lock} stayed locked for {_LOCK_WAIT_SECONDS:g} s") from None
                time.sleep(_LOCK_RETRY_SECONDS)
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def _claim_lock(path: Path) -> Iterator[None]:
    fd = _acquire_lock(path)
    try:
        yield
    finally:
        os.close(fd)


def _claim(path: Path) -> tuple[socket.socket, int]:
    """Remove a stale socket, then bind and listen, under an exclusive lock on a sibling file.

    The lock keeps two brains from both seeing a free path: without it, one can unlink a
    socket the other has bound but not yet put into listen mode.
    """
    with _claim_lock(path):
        _remove_stale(path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        inode = None
        try:
            sock.bind(str(path))
            inode = path.lstat().st_ino
            os.chmod(path, 0o600)
            sock.listen(16)
        except BaseException:
            sock.close()
            # Remove only the file this call bound; a failed bind leaves another server's socket.
            try:
                if inode is not None and path.lstat().st_ino == inode:
                    path.unlink()
            except FileNotFoundError:
                pass
            raise
        return sock, inode


def encode_payload(ref: str, key: str) -> bytes:
    """Two lines: the 1Password reference the key came from (empty when unknown), then the key."""
    if "\n" in ref or "\r" in ref:
        ref = ""
    return f"{ref}\n{key}\n".encode()


class KeyServer:
    """Serves the reference and key to each same-uid client and closes the connection."""

    def __init__(self, path: Path, server: asyncio.Server, inode: int) -> None:
        self.path = path
        self._server = server
        self._inode = inode

    async def close(self) -> None:
        """Stop serving, then remove the socket only while holding the claim lock.

        The lock is taken before the server stops, so no other brain can remove this socket
        and bind its own between the stop and the removal. Without the lock the socket stays;
        the next brain start removes it as stale.
        """
        try:
            fd = await asyncio.to_thread(_acquire_lock, self.path)
        except OSError as exc:
            fd = None
            logger.warning(
                "Jev key socket %s left in place (%s: %s)",
                self.path,
                type(exc).__name__,
                _describe(exc),
            )
        try:
            self._server.close()
            await self._server.wait_closed()
            if fd is not None:
                try:
                    if self.path.lstat().st_ino == self._inode:
                        self.path.unlink()
                except FileNotFoundError:
                    pass
        finally:
            if fd is not None:
                os.close(fd)


async def start_key_server(
    data_dir: str | os.PathLike[str], key: str, ref: str = ""
) -> KeyServer | None:
    """Serve `key`, labelled with the reference `ref` it came from, when `key` is non-empty.

    A stale socket is removed even without a key. Never raises for a bad path.
    """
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
        _prepare_dir(path.parent)
        if not key:
            with _claim_lock(path):
                _remove_stale(path)
            return None
        sock, inode = _claim(path)
    except SocketInUse:
        logger.warning("Jev key socket not served: another brain already serves %s", path)
        return None
    except LockBusy as exc:
        logger.warning("Jev key socket not served: %s; continuing without it", exc)
        return None
    except OSError as exc:
        logger.warning(
            "Jev key socket unavailable at %s (%s: %s)", path, type(exc).__name__, _describe(exc)
        )
        return None

    payload = encode_payload(ref, key)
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

    try:
        # KeyServer.close removes the socket under the claim lock; asyncio must not.
        server = await asyncio.start_unix_server(handle, sock=sock, cleanup_socket=False)
    except OSError as exc:
        sock.close()
        try:
            if path.lstat().st_ino == inode:
                path.unlink()
        except FileNotFoundError:
            pass
        logger.warning(
            "Jev key socket unavailable at %s (%s: %s)", path, type(exc).__name__, _describe(exc)
        )
        return None
    logger.info("Jev key socket serving at %s", path)
    return KeyServer(path, server, inode)


def read_key(
    data_dir: str | os.PathLike[str], timeout: float = READ_TIMEOUT_SECONDS
) -> tuple[str, str]:
    """Fetch (reference, key) from a running brain. Raises OSError or ValueError without a key.

    The reference is empty when the brain does not know where its key came from.
    """
    path = socket_path(data_dir)
    # Trust only a socket this user owns, in a private directory, served by this user.
    _check_private_dir(path.parent)
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"{path} is not a socket owned by this user")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        try:
            server_uid = peer_uid(sock)
        except struct.error:
            server_uid = None
        if server_uid != os.getuid():
            raise PermissionError("Jev key socket is served by another user")
        data = b""
        while len(data) <= _MAX_KEY_BYTES:
            chunk = sock.recv(_MAX_KEY_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
    if len(data) > _MAX_KEY_BYTES:
        raise ValueError("Jev key socket sent an oversized reply")
    ref, newline, rest = data.decode().partition("\n")
    key = rest.strip()
    if not newline or not key:
        raise ValueError("Jev key socket sent no key")
    return ref.strip(), key
