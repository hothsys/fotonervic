"""Server-issued selections separating choice from reading (#131).

A typed or browsed folder is selected first; counting then consumes that
selection and grants no later file reads. A saved row is opened by issuing
a fresh file selection only after that one file is checked under a
registered root and bound to its checked identity; the stored pathname
alone is never authorization, and the integrity reader consumes the
checked snapshot rather than reopening a request path. Unsupported
selections (no checked-open support on this platform, a format with no
snapshot reader yet, an oversized file) fail closed.
"""

import io
import os
import secrets
import stat
import threading
import time
from pathlib import Path

from backend.export_destination import _open_absolute_folder
from backend.formats import JPEG_EXTS, PNG_EXTS
from backend.metadata_export import UnsafeExport
from backend.metadata_report import MAX_REPORT_BYTES, _snapshot_integrity

_SELECTION_SECONDS = 2 * 60 * 60
_MAX_SELECTIONS = 4096
# Formats the snapshot integrity reader covers today. HEIC, RAW, and video
# readers still take a path, so their selections fail closed until they
# can consume a checked handle.
_SNAPSHOT_EXTS = JPEG_EXTS | PNG_EXTS | {".tif", ".tiff", ".webp", ".bmp", ".gif"}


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
        """(token, canonical folder) or None when not an existing folder."""
        if not isinstance(typed, str) or not typed.strip():
            return None
        canonical = os.path.realpath(os.path.expanduser(typed.strip()))
        try:
            info = os.stat(canonical)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("not_dir")
        return self._put((canonical, _identity(info))), canonical

    def claim(self, token):
        """The selected folder, or None if unknown, expired, or replaced."""
        item = self._get(token)
        if item is None:
            return None
        canonical, identity = item
        try:
            info = os.stat(canonical)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        # st_ino is not meaningful on every platform; compare it only
        # where the selection recorded a real one.
        if identity[1] and _identity(info)[:2] != identity[:2]:
            return None
        return canonical


def _checked_open(filepath, roots):
    """Open one regular file under a registered root, never following a
    link in any component. Returns (fd, canonical path, identity).
    Raises FileNotFoundError, ValueError (outside/not regular), or
    UnsupportedSelection (no checked-open support here)."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise UnsupportedSelection("Checked file selections are not available on this system yet")
    if not os.path.isabs(filepath):
        raise ValueError("Path is outside the scanned folders")
    parent = Path(os.path.realpath(os.path.dirname(filepath)))
    name = os.path.basename(filepath)
    if name in ("", ".", ".."):
        raise ValueError("Path is outside the scanned folders")
    for root in roots:
        root = Path(os.path.realpath(root))
        if parent == root or parent.is_relative_to(root):
            break
    else:
        raise ValueError("Path is outside the scanned folders")
    try:
        with _open_absolute_folder(str(parent)) as dir_fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            if hasattr(os, "O_NONBLOCK"):
                flags |= os.O_NONBLOCK
            fd = os.open(name, flags, dir_fd=dir_fd)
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
        opens that one file only; nothing is enumerated."""
        ext = Path(filepath).suffix.lower() if isinstance(filepath, str) else ""
        if ext not in _SNAPSHOT_EXTS:
            raise UnsupportedSelection("Integrity selections do not cover this file type yet")
        fd, canonical, identity = _checked_open(filepath, roots)
        try:
            if identity[2] > MAX_REPORT_BYTES:
                raise UnsupportedSelection("Photo is too large for a checked selection")
        finally:
            os.close(fd)
        return self._put((canonical, identity, roots_snapshot(roots)))

    def claim_snapshot(self, token):
        """(path, snapshot bytes) read from the checked handle, verifying
        the file is still the one the selection was bound to."""
        item = self._get(token)
        if item is None:
            return None
        canonical, identity, roots = item
        fd, checked, current = _checked_open(canonical, roots)
        try:
            if checked != canonical or current != identity:
                raise ValueError("Photo changed since it was selected; open it again")
            chunks = []
            remaining = identity[2] + 1
            while remaining > 0:
                chunk = os.read(fd, min(1024 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if len(data) != identity[2] or _identity(os.fstat(fd)) != identity:
                raise ValueError("Photo changed while it was being read; try again")
            return canonical, data
        finally:
            os.close(fd)


def roots_snapshot(roots):
    return tuple(sorted({os.path.realpath(root) for root in roots}))


def check_snapshot_integrity(filepath, data):
    """Integrity result from checked snapshot bytes, never a reopened path."""
    ext = Path(filepath).suffix.lower()
    if ext in JPEG_EXTS or ext in PNG_EXTS:
        return _snapshot_integrity(data, ext in JPEG_EXTS)
    if ext not in _SNAPSHOT_EXTS:
        raise UnsupportedSelection("Integrity selections do not cover this file type yet")
    if not data:
        return {"integrity": "empty", "integrity_reason": "File is empty (0 bytes)"}
    try:
        from PIL import Image

        from backend.pilflag import flag_lock

        with flag_lock, Image.open(io.BytesIO(data)) as img:
            img.load()
        return {"integrity": "ok", "integrity_reason": None}
    except Exception as e:
        err = str(e)
        if "truncated" in err.lower() or "incomplete" in err.lower():
            return {
                "integrity": "partial",
                "integrity_reason": f"Image data truncated: {err}",
            }
        return {"integrity": "corrupt", "integrity_reason": f"Decode error: {err}"}
