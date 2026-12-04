"""Coordinate SQLite configuration and scaffold transitions across processes."""

from contextlib import contextmanager
import os
from pathlib import Path


@contextmanager
def config_admission(repo_root: Path):
    """Lock an existing vault file whose inode survives SQLite on/off switches.

    Only admission to the SQLite writer lock and its retirement use this lock.
    The far byte on Windows leaves the Markdown text readable while it is held.
    """
    with (repo_root / "AGENTS.md").open("rb") as anchor:
        if os.name == "nt":
            import msvcrt

            anchor.seek(2**30)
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
