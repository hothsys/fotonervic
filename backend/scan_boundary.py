"""Read scan candidates only within the selected folder's boundary."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

from backend.export_destination import _open_absolute_folder

_DESCRIPTOR_WALK = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
)


def _bound_scan_path(filepath, roots):
    """Select one registered root and canonicalize only the file's parent."""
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
    return selected, parent.relative_to(selected) / requested.name


def _regular_file(entry, filepath):
    """Refuse links and special entries without following the leaf."""
    if stat.S_ISLNK(entry.st_mode) or (
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Choose a regular file inside the scanned folders")
    if not stat.S_ISREG(entry.st_mode):
        raise FileNotFoundError(filepath)
    return entry


def _scan_location(filepath, roots):
    root, relative = _bound_scan_path(filepath, roots)
    entry = _regular_file((root / relative).stat(follow_symlinks=False), filepath)
    return root, relative, entry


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


@contextmanager
def count_scan_folders(root):
    """Walk an opened scan root without following directory links when supported."""
    if _DESCRIPTOR_WALK and hasattr(os, "fwalk"):
        with _open_absolute_folder(str(root)) as root_fd:
            yield (
                (directory, files, fd)
                for directory, _, files, fd in os.fwalk(".", dir_fd=root_fd, follow_symlinks=False)
            )
    else:
        yield ((directory, files, None) for directory, _, files in os.walk(root, followlinks=False))


def count_scan_candidate(root, directory, name, folder_fd):
    """Check only the metadata of a listed leaf, never the file contents."""
    if folder_fd is None:
        return scan_candidate(root, directory, name) is not None
    try:
        _regular_file(os.stat(name, dir_fd=folder_fd, follow_symlinks=False), name)
    except (OSError, ValueError):
        return False
    return True


@contextmanager
def _open_relative_parent(root_fd, relative):
    """Keep each directory step anchored to the open selected folder."""
    folder_fd = os.dup(root_fd)
    folder_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        for part in relative.parts[:-1]:
            child_fd = os.open(part, folder_flags, dir_fd=folder_fd)
            os.close(folder_fd)
            folder_fd = child_fd
        yield folder_fd
    finally:
        os.close(folder_fd)


@contextmanager
def open_scanned_file(filepath, roots):
    """Keep the same checked descriptor for the full metadata/integrity read."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if _DESCRIPTOR_WALK:
        root, relative = _bound_scan_path(filepath, roots)
        with (
            _open_absolute_folder(str(root)) as root_fd,
            _open_relative_parent(root_fd, relative) as parent_fd,
        ):
            expected = _regular_file(
                os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False), filepath
            )
            fd = os.open(relative.name, flags | os.O_NOFOLLOW, dir_fd=parent_fd)
    else:
        # Windows lacks descriptor-relative open. Match the identity across the open
        # and recheck the location below before making any bytes available.
        root, relative, expected = _scan_location(filepath, roots)
        if not expected.st_ino:
            raise ValueError("Could not confirm the scanned file's identity")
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
