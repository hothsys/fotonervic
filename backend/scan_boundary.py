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
    if requested == selected:
        raise FileNotFoundError(filepath)
    # Resolve only the parent. The leaf is never resolved or followed while
    # checking its kind, even if it changed since the caller listed it.
    parent = requested.parent.resolve()
    if not parent.is_relative_to(selected):
        raise ValueError("Path is outside the scanned folders")
    relative = parent.relative_to(selected) / requested.name
    entry = (selected / relative).stat(follow_symlinks=False)
    if stat.S_ISLNK(entry.st_mode) or (
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Choose a regular file inside the scanned folders")
    if not stat.S_ISREG(entry.st_mode):
        raise FileNotFoundError(filepath)
    return selected, relative, entry


def resolved_scan_file(filepath, roots):
    """Return the canonical regular file under a selected root, without file links."""
    root, relative, _ = _scan_location(filepath, roots)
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
    root, relative, expected = _scan_location(filepath, roots)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if not _DESCRIPTOR_WALK and not expected.st_ino:
        raise ValueError("Could not confirm the scanned file's identity")
    if _DESCRIPTOR_WALK:
        with _open_absolute_folder(str(root)) as root_fd:
            fd = _open_relative_file(root_fd, relative, flags)
    else:
        # Windows does not expose directory-relative open. Confirm location
        # and identity again below before making the stream available.
        fd = os.open(root / relative, flags)
    with os.fdopen(fd, "rb") as stream:
        actual = os.fstat(stream.fileno())
        if not stat.S_ISREG(actual.st_mode) or (
            expected.st_ino and not os.path.samestat(expected, actual)
        ):
            raise ValueError("Could not confirm the scanned file's identity")
        if not _DESCRIPTOR_WALK:
            current_root, current_path, current = _scan_location(root / relative, (root,))
            if (current_root, current_path) != (root, relative) or not os.path.samestat(
                current, actual
            ):
                raise ValueError("Could not confirm the scanned file's identity")
        yield stream
