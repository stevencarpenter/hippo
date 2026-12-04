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
from pathlib import Path

logger = logging.getLogger(__name__)

SOCKET_NAME = "jev-key.sock"
# A data_dir socket path over 100 bytes moves to a per-user directory under /tmp. TMPDIR is
# not used: the MCP SDK does not pass it to hippo-mcp, so the two ends would disagree.
_FALLBACK_ROOT = Path("/tmp")
_SHORT_PATH_BYTES = 100
# A brain that finds the ownership lock held tries again this often, so it takes over the
# socket once an overlapping brain exits.
_TAKEOVER_RETRY_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 1.0
_MAX_KEY_BYTES = 4096
# struct xucred from <sys/ucred.h>: u_int cr_version, then uid_t cr_uid.
_XUCRED_SIZE = 76
_SOL_LOCAL = 0
# sizeof(sun_path), including the terminating NUL.
_SUN_PATH_MAX = 104 if sys.platform == "darwin" else 108


def _fallback_dir() -> Path:
    return _FALLBACK_ROOT / f"hippo-{os.getuid()}"


def socket_path(data_dir: str | os.PathLike[str]) -> Path:
    """The socket path both the brain and MCP use; short enough for AF_UNIX when possible."""
    # Resolve first, so every alias of one data directory selects the same socket.
    directory = Path(data_dir).expanduser().resolve()
    candidate = directory / SOCKET_NAME
    if len(os.fsencode(candidate)) <= _SHORT_PATH_BYTES:
        return candidate
    digest = hashlib.sha256(os.fsencode(directory)).hexdigest()[:12]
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
    """Unlink a leftover socket. Call only while holding the ownership lock.

    The serving brain holds that lock for as long as it serves, and the kernel releases it
    when the brain exits, so a socket found under the lock has no live owner.
    """
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise FileExistsError(f"{path} exists and is not a socket")
    path.unlink(missing_ok=True)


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


def _try_lock(path: Path) -> int | None:
    """Take the ownership lock without waiting; return its descriptor, or None when it is held.

    Closing the descriptor releases the lock.
    """
    fd = os.open(_lock_path(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _bind(path: Path) -> socket.socket:
    """Replace a leftover socket with a listening one. Call only while holding the lock."""
    _remove_stale(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    try:
        sock.bind(str(path))
        bound = True
        os.chmod(path, 0o600)
        sock.listen(16)
    except BaseException:
        sock.close()
        if bound:
            path.unlink(missing_ok=True)
        raise
    return sock


def encode_payload(ref: str, key: str) -> bytes:
    """Two lines: the 1Password reference the key came from (empty when unknown), then the key.

    Raise ValueError (UnicodeEncodeError included) when either value has a line break or is
    not valid UTF-8.
    """
    if any(c in value for value in (ref, key) for c in "\r\n"):
        raise ValueError("line break in the Jev key or its reference")
    return f"{ref}\n{key}\n".encode()


class KeyServer:
    """Serves the reference and key to each same-uid client and closes the connection.

    The server holds the ownership lock for as long as it serves. Without the lock it waits
    in the background and serves once the lock comes free.
    """

    def __init__(self, path: Path, payload: bytes) -> None:
        self.path = path
        self._payload = payload
        self._uid = os.getuid()
        self._fd: int | None = None
        self._server: asyncio.Server | None = None
        self._takeover: asyncio.Task[None] | None = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            sock = writer.get_extra_info("socket")
            try:
                client = peer_uid(sock) if sock is not None else None
            except OSError, struct.error:
                client = None
            if client != self._uid:
                logger.warning("Jev key socket refused a client whose uid is not its own")
                return
            writer.write(self._payload)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    async def _serve(self, fd: int) -> None:
        """Serve under the lock held by `fd`. On failure, release the lock and raise."""
        self._fd = fd
        try:
            sock = _bind(self.path)
            try:
                # close() removes the socket under the lock; asyncio must not.
                self._server = await asyncio.start_unix_server(
                    self._handle, sock=sock, cleanup_socket=False
                )
            except BaseException:
                sock.close()
                self.path.unlink(missing_ok=True)
                raise
        except BaseException:
            self._fd = None
            os.close(fd)
            raise
        logger.info("Jev key socket serving at %s", self.path)

    async def _take_over(self) -> None:
        """Retry the lock until the brain that holds it exits, then serve."""
        try:
            while True:
                await asyncio.sleep(_TAKEOVER_RETRY_SECONDS)
                fd = _try_lock(self.path)
                if fd is not None:
                    await self._serve(fd)
                    return
        except OSError as exc:
            _log_unavailable(self.path, exc)

    async def close(self) -> None:
        """Stop serving, remove the socket while still holding the lock, then release it."""
        if self._takeover is not None:
            self._takeover.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._takeover
        if self._fd is None:
            return
        try:
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
            self.path.unlink(missing_ok=True)
        finally:
            os.close(self._fd)
            self._fd = None


def _log_unavailable(path: Path, exc: OSError) -> None:
    logger.warning(
        "Jev key socket unavailable at %s (%s: %s)", path, type(exc).__name__, _describe(exc)
    )


async def start_key_server(
    data_dir: str | os.PathLike[str], key: str, ref: str = ""
) -> KeyServer | None:
    """Serve `key`, labelled with the reference `ref` it came from, when `key` is non-empty.

    Never blocks and never raises for a bad path or payload. Without a key, remove a stale
    socket when no brain holds the lock. When another brain holds the lock, return a server
    that takes over once that brain exits.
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
    payload = None
    if key:
        try:
            payload = encode_payload(ref, key)
        except ValueError:
            # The exception text can quote part of the key, so it is not logged.
            logger.warning(
                "Jev key socket not served: the key or its reference has a line break "
                "or is not valid UTF-8"
            )
    try:
        _prepare_dir(path.parent)
        fd = _try_lock(path)
        if payload is None:
            if fd is not None:
                try:
                    _remove_stale(path)
                finally:
                    os.close(fd)
            return None
        server = KeyServer(path, payload)
        if fd is None:
            logger.warning(
                "Jev key socket not served yet: another brain serves %s; "
                "this brain takes over when it exits",
                path,
            )
            server._takeover = asyncio.create_task(server._take_over())
            return server
        await server._serve(fd)
    except OSError as exc:
        _log_unavailable(path, exc)
        return None
    return server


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
    # One deadline covers the connect and every recv.
    deadline = time.monotonic() + timeout

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Jev key socket read timed out")
        return left

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(remaining())
        sock.connect(str(path))
        try:
            server_uid = peer_uid(sock)
        except struct.error:
            server_uid = None
        if server_uid != os.getuid():
            raise PermissionError("Jev key socket is served by another user")
        data = b""
        while len(data) <= _MAX_KEY_BYTES:
            sock.settimeout(remaining())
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
