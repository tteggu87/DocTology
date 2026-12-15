"""Descriptor-relative workspace operations shared by intake and the OCR cache."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import stat


@contextmanager
def open_directory(root: Path, relative: Path, *, create: bool = False):
    """Pin each directory component on systems with openat; reject linked directories."""
    with ExitStack() as stack:
        directory = root
        fd = None
        flags = 0
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
            fd = os.open(directory, flags)
            stack.callback(os.close, fd)
        elif root.resolve(strict=True) != root:
            raise ValueError("Symlinked directory is forbidden")
        for part in relative.parts:
            directory = directory / part
            name = directory if fd is None else part
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    pass
            if fd is not None:
                fd = os.open(name, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            elif directory.is_symlink() or directory.resolve() != directory:
                raise ValueError("Symlinked directory is forbidden")
        yield fd


def read_regular_file(path: Path, parent: int | None, limit: int) -> bytes:
    """Bound the actual read and verify the opened file before copying bytes."""
    before = os.stat(path, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise ValueError(f"Expected a regular file of at most {limit:,} bytes")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, dir_fd=parent), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("File changed while reading")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"File exceeds {limit:,} bytes")
    return data
