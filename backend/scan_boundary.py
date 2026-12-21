"""Read scan candidates only within the selected folder's boundary."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

from backend.export_destination import _open_absolute_folder

_DESCRIPTOR_WALK = (
    hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
)


def _scan_location(filepath, roots):
    """Bind a canonical regular file to one selected root and its relative path."""
    requested = Path(filepath)
    if not requested.is_absolute() or ".." in requested.parts:
        raise ValueError("Choose a regular file inside the scanned folders")
    # Choose the innermost selected folder before touching a candidate path.
    selected = max(
        (root for root in map(Path, roots) if requested.is_relative_to(root)),
        key=lambda root: len(root.parts),
        default=None,
    )
    if selected is None:
        raise ValueError("Path is outside the scanned folders")
    if requested.is_symlink():
        raise ValueError("Choose a regular file inside the scanned folders")
    resolved = requested.resolve()
    if not resolved.is_relative_to(selected):
        raise ValueError("Path is outside the scanned folders")
    relative = resolved.relative_to(selected)
    if not relative.parts or not resolved.is_file():
        raise FileNotFoundError(filepath)
    return selected, relative


def resolved_scan_file(filepath, roots):
    """Return the canonical regular file under a selected root, without file links."""
    root, relative = _scan_location(filepath, roots)
    return root / relative


def scan_candidate(root, directory, name):
    """Omit unreadable or out-of-root candidates before scheduling a reader."""
    try:
        return str(resolved_scan_file(Path(directory) / name, (root,)))
    except (OSError, ValueError, RuntimeError):
        return None


def _open_relative_file(root_fd, relative, flags):
    """Open one file using only names relative to the selected folder handle."""
    folder_fd = os.dup(root_fd)
    folder_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        for part in relative.parts[:-1]:
            child_fd = os.open(part, folder_flags, dir_fd=folder_fd)
            os.close(folder_fd)
            folder_fd = child_fd
        return os.open(relative.name, flags | os.O_NOFOLLOW, dir_fd=folder_fd)
    finally:
        os.close(folder_fd)


@contextmanager
def open_scanned_file(filepath, roots):
    """Keep the same checked descriptor for the full metadata/integrity read."""
    root, relative = _scan_location(filepath, roots)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    expected = None
    if _DESCRIPTOR_WALK:
        with _open_absolute_folder(str(root)) as root_fd:
            fd = _open_relative_file(root_fd, relative, flags)
    else:
        # Windows does not expose directory-relative open. Check the file's
        # identity and location before passing the opened handle to a reader.
        resolved = root / relative
        expected = resolved.lstat()
        if not stat.S_ISREG(expected.st_mode) or not expected.st_ino:
            raise ValueError("Could not confirm the scanned file's identity")
        fd = os.open(resolved, flags)
    with os.fdopen(fd, "rb") as stream:
        actual = os.fstat(stream.fileno())
        if not stat.S_ISREG(actual.st_mode) or (
            expected is not None
            and (
                not os.path.samestat(expected, actual)
                or _scan_location(resolved, (root,)) != (root, relative)
            )
        ):
            raise ValueError("Could not confirm the scanned file's identity")
        yield stream
