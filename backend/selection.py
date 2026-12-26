"""Server-issued selections separating choice from reading (#131).

A typed or browsed folder is selected first; counting then consumes that
selection and grants no later file reads. A saved row is opened by issuing
a fresh file selection only after that one file is checked under a
registered root and bound to its checked identity; the stored pathname
alone is never authorization, and the integrity reader consumes the
checked handle, streaming or seeking, rather than reopening a request
path or loading a whole-file snapshot.

Opening a saved selection holds no handle, so it never blocks editing or
deletion. Only the active check holds the checked handle, and it is
released promptly when the check finishes or is cancelled. macOS is the
supported platform; the same checked open serves Linux, and where a
no-follow open is unavailable the selection fails closed instead of
reading through an unchecked name. Existing source launch paths on
other platforms are unchanged.
"""

import os
import secrets
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from backend.export_destination import _open_absolute_folder
from backend.formats import SUPPORTED_EXTENSIONS
from backend.metadata_export import UnsafeExport

_SELECTION_SECONDS = 2 * 60 * 60
_MAX_SELECTIONS = 4096


class UnsupportedSelection(ValueError):
    """The selection cannot be checked safely here; fail closed."""


def _identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _identity_of_fd(fd):
    return _identity(os.fstat(fd))


class _Selections:
    def __init__(self):
        self._lock = threading.Lock()
        self._items = {}

    def _put(self, value):
        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if v[-1] > now}
            while len(self._items) >= _MAX_SELECTIONS:
                self._items.pop(next(iter(self._items)))
            self._items[token] = (*value, now + _SELECTION_SECONDS)
        return token

    def _get(self, token):
        if not token or len(token) > 64:
            return None
        with self._lock:
            item = self._items.get(token)
        if item is None or item[-1] <= time.monotonic():
            return None
        return item[:-1]


class FolderSelections(_Selections):
    """Typed/browsed folder choices. Selecting registers no scanned root."""

    def select(self, typed):
        """(token, canonical folder) or None when not an existing folder.

        The typed folder is the user's own choice in this local app, the
        same choice counting accepted before selections existed. It is
        canonicalized once here and opened component by component to
        prove it is an existing folder, bound to that folder identity;
        selecting it registers no scanned root and grants no later
        file reads.
        """
        if not isinstance(typed, str) or not typed.strip():
            return None
        canonical = os.path.realpath(os.path.expanduser(typed.strip()))
        if not os.path.isabs(canonical):
            return None
        try:
            with _open_absolute_folder(canonical) as dir_fd:
                identity = _identity(os.fstat(dir_fd))[:2]
        except NotADirectoryError:
            raise ValueError("not_dir") from None
        except (OSError, UnsafeExport):
            return None
        return self._put((canonical, identity)), canonical

    def claim(self, token):
        """The selected folder, or None if unknown, expired, or replaced."""
        item = self._get(token)
        if item is None:
            return None
        canonical, identity = item
        try:
            with _open_absolute_folder(canonical) as dir_fd:
                if _identity(os.fstat(dir_fd))[:2] != identity:
                    return None
        except (OSError, UnsafeExport):
            return None
        return canonical


def _matching_root(parent, roots):
    for root in roots:
        root = Path(os.path.realpath(root))
        if parent == root or parent.is_relative_to(root):
            return root
    return None


def _checked_open(filepath, roots):
    """Open one regular file under a registered root, never following a
    link in any component below that root. Returns (fd, canonical path,
    identity). Raises FileNotFoundError, ValueError (outside/not
    regular), or UnsupportedSelection where a no-follow open is not
    available.
    """
    if not hasattr(os, "O_NOFOLLOW"):
        raise UnsupportedSelection("Checked file selections are not available on this system yet")
    if not os.path.isabs(filepath):
        raise ValueError("Path is outside the scanned folders")
    parent = Path(os.path.realpath(os.path.dirname(filepath)))
    name = os.path.basename(filepath)
    if name in ("", ".", ".."):
        raise ValueError("Path is outside the scanned folders")
    root = _matching_root(parent, roots)
    if root is None:
        raise ValueError("Path is outside the scanned folders")
    if os.sep in name or (os.altsep and os.altsep in name) or name != os.path.basename(name):
        raise ValueError("Path is outside the scanned folders")
    # Resolve only a name rooted at the registered directory, and open
    # it only while the complete-component prefix check holds, the same
    # shape the Reveal target resolution uses. The open itself is
    # relative to the checked parent descriptor and never follows the
    # final component.
    root_name = str(root)
    root_prefix = os.path.join(root_name, "")
    checked = str(parent / name)
    if checked != root_name and not checked.startswith(root_prefix):
        raise ValueError("Path is outside the scanned folders")
    try:
        with _open_absolute_folder(str(parent)) as dir_fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            if hasattr(os, "O_NONBLOCK"):
                flags |= os.O_NONBLOCK
            # Open the entry as named by the checked folder itself, not
            # the caller spelling: the name must match an entry in the
            # folder descriptor already walked component by component.
            entry = next((e for e in os.listdir(dir_fd) if e == name), None)
            if entry is None:
                raise FileNotFoundError(checked)
            fd = os.open(entry, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    except UnsafeExport as exc:
        raise UnsupportedSelection(str(exc)) from exc
    except OSError as exc:
        raise ValueError("Selections support regular files only") from exc
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise ValueError("Selections support regular files only")
    return fd, str(parent / name), _identity(info)


class FileSelections(_Selections):
    """Fresh selections for saved rows, bound to checked file identity."""

    def issue(self, filepath, roots):
        """Token for one checked file under a registered root. Checking
        opens that one file only, closes it at once, and enumerates
        nothing, so opening a saved selection never blocks editing or
        deletion. Any supported format and size may be selected."""
        ext = Path(filepath).suffix.lower() if isinstance(filepath, str) else ""
        if ext not in SUPPORTED_EXTENSIONS:
            raise UnsupportedSelection("Integrity selections do not cover this file type yet")
        fd, canonical, identity = _checked_open(filepath, roots)
        os.close(fd)
        return self._put((canonical, identity, roots_snapshot(roots)))

    @contextmanager
    def claim(self, token):
        """Yield (path, fd, size, ext) for the active check, or None for
        an unknown or expired selection. The checked handle is held only
        for this block and released promptly on finish or cancel, after
        re-verifying the file is still the selected one."""
        item = self._get(token)
        if item is None:
            yield None
            return
        canonical, identity, roots = item
        fd, checked, current = _checked_open(canonical, roots)
        try:
            if checked != canonical or current != identity:
                raise ValueError("Photo changed since it was selected; open it again")
            yield canonical, fd, identity[2], Path(canonical).suffix.lower()
            if _identity_of_fd(fd) != identity:
                raise ValueError("Photo changed while it was being read; try again")
        finally:
            os.close(fd)


def roots_snapshot(roots):
    return tuple(sorted({os.path.realpath(root) for root in roots}))
