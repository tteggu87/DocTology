"""Bounded Studio preflight using the vault's existing OS lock files."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
import errno
import math
import os
from pathlib import Path
import stat
import threading
import time

from studio.core.gates import WriterLock

_lease = threading.local()


class WriterBusy(Exception):
    """A document writer entered after the initial preflight probe."""


def studio_write_lock(mod, root: Path):
    """Only the preflight owner can reuse the current thread's retrieval lock."""
    if getattr(_lease, "root", None) == root:
        return nullcontext()
    return mod.indexer.sqlite_write_lock(root)


@contextmanager
def _try_lock(path: Path, *, create: bool):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Unsafe lock path")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError:
        if create:
            raise
        # A writer that has never created its anchor cannot hold the lease.
        yield True
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected regular lock file")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                raise
            yield False
        else:
            if not os.path.samestat(os.fstat(fd), path.stat(follow_symlinks=False)):
                raise ValueError("Lock file changed")
            yield True
    finally:
        os.close(fd)


@contextmanager
def preflight_publish_lock(root: Path):
    """Never wait for a writer while holding retrieval.lock (opposite lock order)."""
    if getattr(_lease, "root", None) != root:
        # Ordinary refreshes can already be running inside WriterLock.
        yield
        return
    writer = WriterLock(root)
    writer.lock_dir.mkdir(exist_ok=True)
    with _try_lock(writer.lock_path, create=True) as available:
        if not available:
            raise WriterBusy
        yield


@contextmanager
def preflight_write_lock(root, timeout, cancelled):
    """Probe the writer briefly. Keep retrieval exclusively through publication."""
    if not math.isfinite(timeout):
        raise ValueError("Expected finite lock timeout")
    state = root / "state"
    if state.is_symlink():
        raise ValueError("Unsafe state directory")
    writer = WriterLock(root).lock_path
    deadline = time.monotonic() + max(0, timeout)
    while True:
        if cancelled():
            yield "cancelled"
            return
        with ExitStack() as lease:
            # Keep the writer probe only through the nonblocking handoff.
            with _try_lock(writer, create=False) as available:
                acquired = False
                if available:
                    if not state.exists():
                        state.mkdir(exist_ok=True)
                    acquired = lease.enter_context(_try_lock(state / "retrieval.lock", create=True))
            if acquired:
                _lease.root = root
                try:
                    yield None
                finally:
                    del _lease.root
                return
        reason = "retrieval_lock_contended" if available else "writer_lock_contended"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            yield reason
            return
        time.sleep(min(remaining, .025))
