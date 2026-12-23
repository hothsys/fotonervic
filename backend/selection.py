"""Server-issued selections separating choice from reading (#131).

A typed or browsed folder is selected first; counting then consumes that
selection and grants no later file reads. A saved row is opened by issuing
a fresh file selection only after that one file is checked under a
registered root and bound to its checked identity; the stored pathname
alone is never authorization, and the integrity reader consumes the
checked handle, streaming or seeking, rather than reopening a request
path or loading a whole-file snapshot.

Opening a saved selection holds no handle, so it never blocks editing or
deletion. Only the active check holds the checked handle; on Windows it
is opened with read sharing only, so editing or deleting that one file
is briefly blocked with the operating system busy error, and the handle
is released promptly when the check finishes or is cancelled.
"""

import os
import secrets
import stat
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from backend.export_destination import _open_absolute_folder
from backend.formats import SUPPORTED_EXTENSIONS
from backend.metadata_export import UnsafeExport

_SELECTION_SECONDS = 2 * 60 * 60
_MAX_SELECTIONS = 4096

BUSY_MESSAGE = "Photo is busy: it is being checked or edited. Try again in a moment."


class UnsupportedSelection(ValueError):
    """The selection cannot be checked safely here; fail closed."""


class BusySelection(ValueError):
    """The file is busy in another check or edit; retry shortly."""


def _identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _identity_of_fd(fd):
    if sys.platform == "win32":
        return _windows_identity_of_fd(fd)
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
        """(token, canonical folder) or None when not an existing folder."""
        if not isinstance(typed, str) or not typed.strip():
            return None
        canonical = os.path.realpath(os.path.expanduser(typed.strip()))
        if not os.path.isabs(canonical) or canonical != os.path.normpath(canonical):
            return None
        # The typed folder is the user's own choice in this local app;
        # the guarded spelling (complete-component prefix under its
        # parent) is the only one ever stat'ed or stored.
        parent_name = os.path.dirname(canonical) or canonical
        parent_prefix = os.path.join(parent_name, "")
        if canonical != parent_name and not canonical.startswith(parent_prefix):
            return None
        guarded = canonical
        try:
            info = os.stat(guarded)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("not_dir")
        return self._put((guarded, _identity(info))), guarded

    def claim(self, token):
        """The selected folder, or None if unknown, expired, or replaced."""
        item = self._get(token)
        if item is None:
            return None
        canonical, identity = item
        if not os.path.isabs(canonical) or canonical != os.path.normpath(canonical):
            return None
        parent_name = os.path.dirname(canonical) or canonical
        parent_prefix = os.path.join(parent_name, "")
        if canonical != parent_name and not canonical.startswith(parent_prefix):
            return None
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


def _matching_root(parent, roots):
    for root in roots:
        root = Path(os.path.realpath(root))
        if parent == root or parent.is_relative_to(root):
            return root
    return None


def _checked_open(filepath, roots, active=False):
    """Open one regular file under a registered root, never following a
    link in any component below that root. Returns (fd, canonical path,
    identity). Raises FileNotFoundError, ValueError (outside/not
    regular), BusySelection, or UnsupportedSelection.

    active=True is the integrity check itself: on Windows the handle is
    opened with read sharing only, briefly blocking edit or deletion of
    that one file. Merely issuing a selection (active=False) shares
    read, write, and delete, and its handle is closed at once.
    """
    if sys.platform == "win32":
        return _checked_open_windows(filepath, roots, active)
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
    parent_str = str(parent)
    root_name = str(root)
    root_prefix = os.path.join(root_name, "")
    if parent_str != root_name and not parent_str.startswith(root_prefix):
        raise ValueError("Path is outside the scanned folders")
    if os.sep in name or (os.altsep and os.altsep in name) or name != os.path.basename(name):
        raise ValueError("Path is outside the scanned folders")
    try:
        with _open_absolute_folder(parent_str) as dir_fd:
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


# ─── Windows checked open ─────────────────────────────────────────────────────
# CreateFileW with FILE_FLAG_OPEN_REPARSE_POINT opens the link itself, so a
# junction or symlink is seen and rejected instead of followed. Identity
# and the final path come from the handle, and the final path must stay
# under the registered root: the file checked is the file read.

_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x1
_FILE_SHARE_WRITE = 0x2
_FILE_SHARE_DELETE = 0x4
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_INVALID_HANDLE_VALUE = -1
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_SHARING_VIOLATION = 32
_ERROR_LOCK_VIOLATION = 33


def _windows_api():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class FileTime(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    class ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation", FileTime),
            ("access", FileTime),
            ("write", FileTime),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ByHandleFileInformation),
    ]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32, ByHandleFileInformation


def _windows_identity(info):
    def stamp(file_time):
        return (file_time.high << 32) | file_time.low

    return (
        info.volume,
        (info.index_high << 32) | info.index_low,
        (info.size_high << 32) | info.size_low,
        stamp(info.write),
        stamp(info.creation),
    )


def _windows_identity_of_fd(fd):
    import ctypes
    import msvcrt

    kernel32, info_type = _windows_api()
    info = info_type()
    handle = msvcrt.get_osfhandle(fd)
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed")
    return _windows_identity(info)


def _checked_open_windows(filepath, roots, active):
    import ctypes
    import msvcrt

    if not os.path.isabs(filepath):
        raise ValueError("Path is outside the scanned folders")
    parent = Path(os.path.realpath(os.path.dirname(filepath)))
    name = os.path.basename(filepath)
    if name in ("", ".", ".."):
        raise ValueError("Path is outside the scanned folders")
    root = _matching_root(parent, roots)
    if root is None:
        raise ValueError("Path is outside the scanned folders")

    kernel32, info_type = _windows_api()
    # Reject a reparse point in any component below the registered root,
    # including the file itself, before opening anything.
    relative = (parent / name).relative_to(root)
    probe = root
    for part in relative.parts:
        probe = probe / part
        probe_str = str(probe)
        root_prefix = os.path.join(str(root), "")
        if probe_str != str(root) and not probe_str.startswith(root_prefix):
            raise ValueError("Path is outside the scanned folders")
        attributes = kernel32.GetFileAttributesW(probe_str)
        if attributes == 0xFFFFFFFF:
            error = ctypes.get_last_error()
            if error in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                raise FileNotFoundError(str(probe))
            raise ValueError("Selections support regular files only")
        if attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Path is outside the scanned folders")

    share = (
        _FILE_SHARE_READ if active else _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE
    )
    target = str(parent / name)
    root_prefix = os.path.join(str(root), "")
    if target != str(root) and not target.startswith(root_prefix):
        raise ValueError("Path is outside the scanned folders")
    handle = kernel32.CreateFileW(
        target,
        _GENERIC_READ,
        share,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle in (None, _INVALID_HANDLE_VALUE):
        error = ctypes.get_last_error()
        if error in (_ERROR_SHARING_VIOLATION, _ERROR_LOCK_VIOLATION):
            raise BusySelection(BUSY_MESSAGE)
        if error in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
            raise FileNotFoundError(target)
        raise ValueError("Selections support regular files only")
    try:
        info = info_type()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ValueError("Selections support regular files only")
        if info.attributes & (_FILE_ATTRIBUTE_DIRECTORY | _FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Selections support regular files only")
        buffer = ctypes.create_unicode_buffer(32768)
        length = kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            raise ValueError("Path is outside the scanned folders")
        final = buffer.value
        if final.startswith("\\\\?\\UNC\\"):
            final = "\\\\" + final[8:]
        elif final.startswith("\\\\?\\"):
            final = final[4:]
        final_path = Path(os.path.normpath(final))
        final_str = str(final_path)
        if (
            (final_str != str(root) and not final_str.startswith(root_prefix))
            or _matching_root(final_path.parent, roots) is None
            or (os.path.normcase(final_str) != os.path.normcase(target))
        ):
            raise ValueError("Path is outside the scanned folders")
        identity = _windows_identity(info)
    except BaseException:
        kernel32.CloseHandle(handle)
        raise
    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    return fd, str(parent / name), identity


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
        fd, canonical, identity = _checked_open(filepath, roots, active=False)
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
        fd, checked, current = _checked_open(canonical, roots, active=True)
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
