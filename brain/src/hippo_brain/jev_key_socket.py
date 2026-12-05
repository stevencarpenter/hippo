"""Hand the brain's Jev key to local MCP processes over a private Unix socket.

The brain LaunchAgent resolves the key once at start. Each `hippo-mcp` process
reads it here instead of asking 1Password itself, so there is one credential
prompt per brain start, not one per MCP process. The key never touches disk.
"""

import contextlib
import errno
import fcntl
import hashlib
import logging
import os
import pwd
import socket
import stat
import struct
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# The socket lives in a per-user cache directory under the home directory from the password
# database. TMPDIR and HOME are not used: the MCP SDK does not pass TMPDIR to hippo-mcp, and an
# MCP client can set HOME, so the two ends could disagree. A path too long for AF_UNIX falls
# back to a per-user directory under /tmp.
_FALLBACK_ROOT = Path("/tmp")
# sun_path size, including the terminating NUL.
_SUN_PATH_MAX = 108 if sys.platform.startswith("linux") else 104
# A brain that finds the ownership lock held tries again this often, so it takes over the
# socket once an overlapping brain exits.
_TAKEOVER_RETRY_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 1.0
_ACCEPT_POLL_SECONDS = 0.25
_ACCEPT_LOG_INTERVAL_SECONDS = 60.0
_CLIENT_TIMEOUT_SECONDS = 1.0
_CLOSE_TIMEOUT_SECONDS = 2.0
_MAX_KEY_BYTES = 4096
# struct xucred from <sys/ucred.h>: u_int cr_version, then uid_t cr_uid.
_XUCRED_SIZE = 76
_SOL_LOCAL = 0


def _user_home() -> Path | None:
    """This user's home directory from the password database.

    None without an entry, or when the entry is empty or not an absolute path, so the caller uses
    the /tmp fallback instead of a path relative to the working directory. The directory is not
    checked with stat: a sandbox that denies stat on the home directory must not make hippo-mcp
    pick a different path than the brain.
    """
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return None
    if not home or not os.path.isabs(home):
        return None
    return Path(home)


def _socket_dir() -> Path:
    """The per-user cache directory for the socket, or the /tmp fallback without a home."""
    home = _user_home()
    if home is None:
        return _fallback_dir()
    cache = "Library/Caches" if sys.platform == "darwin" else ".cache"
    return home / cache / "hippo"


def _fallback_dir() -> Path:
    return _FALLBACK_ROOT / f"hippo-{os.getuid()}"


def socket_path(data_dir: str | os.PathLike[str]) -> Path:
    """The socket path both the brain and MCP use for `data_dir`.

    The name hashes the identity (device and inode) of the resolved data directory, not its
    spelling, so every alias of one directory selects one socket. Raise FileNotFoundError when
    the data directory does not exist: no brain can be serving it.
    """
    info = Path(data_dir).expanduser().stat()
    digest = hashlib.sha256(f"{info.st_dev}:{info.st_ino}".encode()).hexdigest()[:12]
    path = _socket_dir() / f"jev-{digest}.sock"
    if len(os.fsencode(path)) >= _SUN_PATH_MAX:
        path = _fallback_dir() / path.name
    return path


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
    """Accept only a real directory, not a symlink, that this user owns and no other user can enter.

    Other users can create entries in the /tmp fallback, so a symlink is refused.
    """
    info = directory.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise PermissionError(f"{directory} is a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise PermissionError(f"{directory} is not a directory")
    if info.st_uid != os.getuid():
        raise PermissionError(f"{directory} is owned by another user")
    if info.st_mode & 0o077:
        raise PermissionError(f"{directory} is accessible to other users")


def _prepare_dir(directory: Path) -> None:
    """Create the socket directory with mode 0700 when it is missing, then check it.

    A missing parent, such as ~/.cache, is created first with mode 0700.
    """
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(directory, 0o700)
    _check_private_dir(directory)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _try_lock(path: Path) -> int | None:
    """Take the ownership lock without waiting; return its descriptor, or None when it is held.

    A lock on a file that is no longer at the lock path does not count. Closing the descriptor
    releases the lock.
    """
    lock = _lock_path(path)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = _identity(os.lstat(lock))
    except BlockingIOError, FileNotFoundError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    if _identity(os.fstat(fd)) != current:
        os.close(fd)
        return None
    return fd


# The lock descriptor and the listening socket.
type _Claim = tuple[int, socket.socket]


def _claim(path: Path) -> _Claim | None:
    """Take the lock and bind a listening socket; None when another brain holds the lock."""
    fd = _try_lock(path)
    if fd is None:
        return None
    try:
        _remove_stale(path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            identity = _identity(path.lstat())
            try:
                os.chmod(path, 0o600)
                sock.listen(16)
                # accept() wakes this often to notice a stop request.
                sock.settimeout(_ACCEPT_POLL_SECONDS)
            except BaseException:
                _unlink_if_same(path, identity)
                raise
        except BaseException:
            sock.close()
            raise
    except BaseException:
        os.close(fd)
        raise
    return fd, sock


def _unlink_if_same(path: Path, identity: tuple[int, int]) -> None:
    """Remove the socket file only when it is still the one this brain bound."""
    try:
        if _identity(path.lstat()) != identity:
            return
    except FileNotFoundError:
        return
    path.unlink(missing_ok=True)


def encode_payload(ref: str, key: str) -> bytes:
    """Two lines: the 1Password reference the key came from (empty when unknown), then the key.

    Raise ValueError (UnicodeEncodeError included) when either value has a line break or is
    not valid UTF-8.
    """
    if any(c in value for value in (ref, key) for c in "\r\n"):
        raise ValueError("line break in the Jev key or its reference")
    return f"{ref}\n{key}\n".encode()


class KeyServer:
    """Serves the reference and key to each same-uid client from a dedicated daemon thread.

    The thread does not run on the brain's asyncio loop, so a loop blocked by a synchronous
    SQLite write cannot delay a read. The thread holds the ownership lock for as long as it
    serves. Without the lock it retries until the lock comes free, then serves.
    """

    def __init__(self, path: Path, payload: bytes) -> None:
        self.path = path
        self._payload = payload
        self._uid = os.getuid()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._accept_log_at = 0.0

    def _start(self, claim: _Claim | None) -> None:
        self._thread = threading.Thread(
            target=self._run, args=(claim,), name="jev-key-socket", daemon=True
        )
        self._thread.start()

    def _run(self, claim: _Claim | None) -> None:
        try:
            while claim is None:
                if self._stop.wait(_TAKEOVER_RETRY_SECONDS):
                    return
                claim = _claim(self.path)
            fd, listener = claim
            try:
                logger.info("Jev key socket serving at %s", self.path)
                with listener:
                    while not self._stop.is_set():
                        try:
                            conn, _ = listener.accept()
                        except TimeoutError:
                            continue
                        except OSError as exc:
                            # EMFILE, ECONNABORTED and similar are per-connection: keep serving.
                            if exc.errno in (errno.EBADF, errno.EINVAL):
                                raise
                            self._log_accept_error(exc)
                            self._stop.wait(_ACCEPT_POLL_SECONDS)
                            continue
                        with conn:
                            self._handle(conn)
            finally:
                # The socket file stays: removing it after the lock is released could remove a
                # newer brain's socket. The next claimant removes it under the lock.
                os.close(fd)
        except OSError as exc:
            _log_unavailable(self.path, exc)

    def _log_accept_error(self, exc: OSError) -> None:
        now = time.monotonic()
        if now >= self._accept_log_at:
            self._accept_log_at = now + _ACCEPT_LOG_INTERVAL_SECONDS
            logger.warning("Jev key socket accept failed (%s); still serving", _describe(exc))

    def _handle(self, conn: socket.socket) -> None:
        try:
            client = peer_uid(conn)
        except OSError, struct.error:
            client = None
        if client != self._uid:
            logger.warning("Jev key socket refused a client whose uid is not its own")
            return
        try:
            conn.settimeout(_CLIENT_TIMEOUT_SECONDS)
            conn.sendall(self._payload)
        except OSError:
            pass

    def close(self) -> None:
        """Stop the thread and wait a bounded time for it to close the listener and release the lock.

        A thread that has not ended by then is a daemon, so it never delays process exit, and
        the kernel releases its lock when the process exits.
        """
        self._stop.set()
        if self._thread is not None:
            self._thread.join(_CLOSE_TIMEOUT_SECONDS)
            if self._thread.is_alive():
                logger.warning(
                    "Jev key socket thread did not stop within %.0f s", _CLOSE_TIMEOUT_SECONDS
                )


def _log_unavailable(path: Path, exc: OSError) -> None:
    logger.warning(
        "Jev key socket unavailable at %s (%s: %s)", path, type(exc).__name__, _describe(exc)
    )


def start_key_server(data_dir: str | os.PathLike[str], key: str, ref: str = "") -> KeyServer | None:
    """Serve `key`, labelled with the reference `ref` it came from, when `key` is non-empty.

    Returns at once and never raises for a bad path or payload. Without a key, remove a stale
    socket when no brain holds the lock. When another brain holds the lock, return a server
    whose thread takes over once that brain exits.
    """
    # The socket name hashes the data directory's identity, so create it first.
    try:
        Path(data_dir).expanduser().mkdir(parents=True, exist_ok=True, mode=0o700)
        path = socket_path(data_dir)
    except OSError as exc:
        _log_unavailable(Path(data_dir), exc)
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
        if payload is None:
            fd = _try_lock(path)
            if fd is not None:
                try:
                    _remove_stale(path)
                finally:
                    os.close(fd)
            return None
        claim = _claim(path)
    except OSError as exc:
        _log_unavailable(path, exc)
        return None
    if claim is None:
        logger.warning(
            "Jev key socket not served yet: another brain serves %s; "
            "this brain takes over when it exits",
            path,
        )
    server = KeyServer(path, payload)
    try:
        server._start(claim)
    except Exception as exc:
        # Leave the socket file for the next claimant to remove under the lock.
        if claim is not None:
            fd, listener = claim
            listener.close()
            os.close(fd)
        logger.warning(
            "Jev key socket not served: its thread did not start (%s)", type(exc).__name__
        )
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
    from hippo_brain.jev import valid_api_key

    # Remove only the protocol's line delimiters: the caller compares the reference exactly.
    # A reply without the final newline was cut short, so its last line is no key.
    ref, newline, rest = data.decode().partition("\n")
    if not newline or not rest.endswith("\n"):
        raise ValueError("Jev key socket sent a truncated reply")
    key = rest[:-1]
    if not valid_api_key(key):
        raise ValueError("Jev key socket sent no valid key")
    return ref, key
