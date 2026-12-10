"""Shared lock around Pillow's process-wide LOAD_TRUNCATED_IMAGES (#80).

The flag is process-wide: while any thread holds it True, a concurrent
integrity check decodes truncated files without raising and reports them
"ok". Every flagged decode takes the lock through
truncated_images_allowed(), and check_jpeg takes the same lock around its
strict decode, so a check never runs while another thread holds the flag
True. RLock, not Lock: a flagged section that reaches check_jpeg would
deadlock on a plain lock.
"""

import contextlib
import threading

# Also taken directly by backend.integrity.jpeg.check_jpeg.
flag_lock = threading.RLock()


@contextlib.contextmanager
def truncated_images_allowed():
    """Hold the shared lock with LOAD_TRUNCATED_IMAGES True; reset on exit."""
    from PIL import ImageFile

    with flag_lock:
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        try:
            yield
        finally:
            ImageFile.LOAD_TRUNCATED_IMAGES = False
