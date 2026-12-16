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
        with open(os.open(path, flags), "rb") as stream:
            status = os.fstat(stream.fileno())
            if not stat.S_ISREG(status.st_mode) or (status.st_dev, status.st_ino) in _REFUSED.get():
                return None
            return read(stream)
    except OSError:
        return None
