"""The one reader of cohort input files. Import starts no I/O.

A cohort runs its file reads inside `refusing`, so a file whose open descriptor is the
admitted OAuth login file or its login home is never read, whatever path reached it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import stat
from typing import BinaryIO

_REFUSED: ContextVar[frozenset[tuple[int, int]]] = ContextVar("refused", default=frozenset())


@contextmanager
def refusing(identities: Iterable[tuple[int, int]]) -> Iterator[None]:
    """Within this block, `read_regular` reads no file with one of these (device, inode)."""
    token = _REFUSED.set(_REFUSED.get() | frozenset(identities))
    try:
        yield
    finally:
        _REFUSED.reset(token)


def read_regular[T](path: Path, follow: bool, read: Callable[[BinaryIO], T]) -> T | None:
    """`read` applied to an open stream on `path` if it is a regular file, otherwise None.

    Another file type is never opened. O_NONBLOCK keeps a FIFO swapped in after the stat from
    blocking the open, and the fstat on the open descriptor refuses it. The same fstat, before
    any byte is read, refuses a descriptor whose device and inode `refusing` names.
    """
    try:
        if not stat.S_ISREG((os.stat if follow else os.lstat)(path).st_mode):
            return None
        flags = os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW)
        return _guarded(os.open(path, flags), read)
    except OSError:
        return None


def read_beneath[T](root: Path, relative: str, read: Callable[[BinaryIO], T]) -> T | None:
    """`read` applied to the regular file `relative` beneath `root`, otherwise None.

    Each component is opened with O_NOFOLLOW relative to the descriptor of its parent, so a
    directory swapped for a symbolic link at any time is not traversed. The final
    descriptor gets the checks of `read_regular` before any byte is read.
    """
    parts = relative.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    directories = []
    try:
        parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        directories.append(parent)
        for part in parts[:-1]:
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            directories.append(parent)
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        return _guarded(os.open(parts[-1], flags, dir_fd=parent), read)
    except OSError:
        return None
    finally:
        for descriptor in directories:
            os.close(descriptor)


def _guarded[T](descriptor: int, read: Callable[[BinaryIO], T]) -> T | None:
    """`read` on the open `descriptor` if it is a regular file that `refusing` does not name.

    The descriptor is checked before a stream wraps it. It is closed on every path: by this
    function until a stream owns it, then by the stream.
    """
    stream = None
    try:
        status = os.fstat(descriptor)
        if stat.S_ISREG(status.st_mode) and (status.st_dev, status.st_ino) not in _REFUSED.get():
            stream = open(descriptor, "rb")
    finally:
        if stream is None:
            os.close(descriptor)
    if stream is None:
        return None
    with stream:
        return read(stream)
