"""Read scan candidates only within the selected folder's boundary."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

from backend.export_destination import _open_absolute_folder

_DESCRIPTOR_WALK = (
    hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
)


def resolved_scan_file(filepath, roots):
    """Return the canonical regular file under a selected root, without file links."""
    requested = Path(filepath)
    if not requested.is_absolute() or requested.is_symlink():
        raise ValueError("Choose a regular file inside the scanned folders")
    resolved = requested.resolve()
    if not any(resolved.is_relative_to(root) for root in roots):
        raise ValueError("Path is outside the scanned folders")
    if not resolved.is_file():
        raise FileNotFoundError(filepath)
    return resolved


def scan_candidate(root, directory, name):
    """Omit unreadable or out-of-root candidates before scheduling a reader."""
    try:
        return str(resolved_scan_file(Path(directory) / name, (root,)))
    except (OSError, ValueError, RuntimeError):
        return None


@contextmanager
def open_scanned_file(filepath, roots):
    """Keep the same checked descriptor for the full metadata/integrity read."""
    resolved = resolved_scan_file(filepath, roots)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    expected = None
    if _DESCRIPTOR_WALK:
        with _open_absolute_folder(str(resolved.parent)) as folder_fd:
            fd = os.open(resolved.name, flags | os.O_NOFOLLOW, dir_fd=folder_fd)
    else:
        # Windows does not expose directory-relative open. Pin the identity of
        # the resolved regular file and verify the handle before reading bytes.
        expected = resolved.lstat()
        if not stat.S_ISREG(expected.st_mode) or not expected.st_ino:
            raise ValueError("Could not confirm the scanned file's identity")
        fd = os.open(resolved, flags)
    with os.fdopen(fd, "rb") as stream:
        actual = os.fstat(stream.fileno())
        if not stat.S_ISREG(actual.st_mode) or (
            expected is not None and not os.path.samestat(expected, actual)
        ):
            raise ValueError("Could not confirm the scanned file's identity")
        yield stream
