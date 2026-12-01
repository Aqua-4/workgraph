"""Process-lifetime locks shared by WorkGraph service entry points."""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

ALREADY_RUNNING = 73
LOGGER = logging.getLogger(__name__)


def acquire_service_lock(service: str, resource: str) -> int:
    identity = f"{service}:{resource}".encode()
    digest = hashlib.sha256(identity).hexdigest()[:20]
    user = str(os.getuid()) if hasattr(os, "getuid") else "user"
    lock_directory = (
        Path("/tmp") if sys.platform == "darwin" else Path(tempfile.gettempdir())
    )
    path = lock_directory / f"workgraph-{user}-{digest}.lock"
    flags = os.O_CREAT | os.O_RDWR
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or (
            hasattr(os, "getuid") and info.st_uid != os.getuid()
        ):
            raise RuntimeError("service lock is not owned by the current user")
        if os.name == "nt":
            import msvcrt

            if info.st_size == 0:
                os.write(descriptor, b"0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as error:
                if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise BlockingIOError(str(error)) from error
                raise
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


@contextmanager
def service_lock(service: str, resource: str) -> Iterator[None]:
    try:
        descriptor = acquire_service_lock(service, resource)
    except BlockingIOError:
        LOGGER.info("%s is already running for %s; reusing it", service, resource)
        raise SystemExit(ALREADY_RUNNING) from None
    try:
        yield
    finally:
        os.close(descriptor)
