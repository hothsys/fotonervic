"""Short-lived capabilities for folders selected in the local browse dialog."""

import os
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import PurePosixPath

from backend.metadata_export import UnsafeExport

_MAX_SELECTIONS = 32
_SELECTION_SECONDS = 10 * 60


@contextmanager
def _open_absolute_folder(path):
    """Open each component relative to the previous descriptor, never a link."""
    parts = PurePosixPath(path).parts
    if not parts or parts[0] != "/" or ".." in parts:
        raise UnsafeExport("Choose an absolute output folder.")
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise UnsafeExport("Safe folder export is not available on this system.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def _identity(fd):
    stat = os.fstat(fd)
    return stat.st_dev, stat.st_ino


class ExportDestinations:
    """Bind the selected folder's displayed path and identity to one export."""

    def __init__(self):
        self._lock = threading.Lock()
        self._selections = {}
        self._claimed = {}

    def remember(self, canonical_path):
        with _open_absolute_folder(canonical_path) as fd:
            identity = _identity(fd)
        return self._issue(canonical_path, identity)

    def renew(self, token):
        """A fresh single-use selection for the folder `token` just verified,
        or None. It keeps the original identity, so a later swap is refused."""
        with self._lock:
            claimed = self._claimed.pop(token, None)
        return self._issue(*claimed) if claimed else None

    def _issue(self, canonical_path, identity):
        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self._lock:
            self._selections = {
                key: value for key, value in self._selections.items() if value[2] > now
            }
            if len(self._selections) == _MAX_SELECTIONS:
                self._selections.pop(next(iter(self._selections)))
            self._selections[token] = (
                canonical_path,
                identity,
                now + _SELECTION_SECONDS,
            )
        return token

    @contextmanager
    def claim(self, token):
        if not token or len(token) > 64:
            raise UnsafeExport("Choose an output folder first.")
        with self._lock:
            selection = self._selections.pop(token, None)
        if not selection or selection[2] <= time.monotonic():
            raise UnsafeExport("Choose the output folder again; its selection expired.")
        path, identity, _ = selection
        with _open_absolute_folder(path) as fd:
            if _identity(fd) != identity:
                raise UnsafeExport("Output folder changed. Choose it again before exporting.")
            with self._lock:
                self._claimed[token] = (path, identity)
            yield fd
