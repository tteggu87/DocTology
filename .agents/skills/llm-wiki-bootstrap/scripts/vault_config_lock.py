"""Coordinate vault retrieval writes and SQLite mode transitions."""

import os
from contextlib import contextmanager
from pathlib import Path


def lock_path_for(repo_root: Path) -> Path:
    return repo_root / "state" / "retrieval.lock"


@contextmanager
def retrieval_lock(repo_root: Path):
    """Use one lock file across enabled and disabled modes and Markdown edits."""
    path = lock_path_for(repo_root)
    path.parent.mkdir(exist_ok=True)
    # Keep the file when disabling retrieval so waiting processes retain the
    # same lock identity as new processes.
    with path.open("a+b") as anchor:
        if os.name == "nt":
            import msvcrt

            anchor.seek(0)
            msvcrt.locking(anchor.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(anchor.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(anchor, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(anchor, fcntl.LOCK_UN)
