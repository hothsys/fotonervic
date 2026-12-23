"""Integrity checks: one module per format family, and the dispatcher every
scan (Scan Directory, Exif Info, Blur Check) uses."""

import logging
import os
import sys
import threading
import time
from pathlib import Path

from backend.config import WORKER_THREADS
from backend.formats import HEIC_EXTS, JPEG_EXTS, PNG_EXTS, RAW_EXTS, VIDEO_EXTS
from backend.integrity.generic import check_generic_pillow, check_generic_pillow_stream
from backend.integrity.heic import check_heic, check_heic_stream
from backend.integrity.jpeg import check_jpeg, check_jpeg_stream
from backend.integrity.png import check_png, check_png_stream
from backend.integrity.raw import check_raw, check_raw_stream
from backend.integrity.video import check_video, check_video_stream

# ─── Dispatcher ───────────────────────────────────────────────────────────────

log = logging.getLogger(__name__)

# ─── RAW checks in worker processes ───────────────────────────────────────────
# A RAW check decodes the sensor data with LibRaw (0.1-2 s per file; ~2 s for
# an iPhone ProRAW DNG) and captures LibRaw's messages by redirecting the
# process's stderr, which only one thread can do at a time. So in threads, RAW
# checks ran one by one; in worker processes, each with its own stderr, they
# run in parallel. LibRaw is C, so a crash on a badly damaged file now only
# kills a worker (replaced on the next file), not the server.
RAW_CHECK_PROCESSES = WORKER_THREADS
_POOL_START_TIMEOUT = 60  # seconds for the worker processes to answer a first ping

_raw_pool = None
_raw_pool_usable = True  # False once worker processes have failed to start
_raw_pool_lock = threading.Lock()


def _pool_ping():
    return os.getpid()


def _exit_with_parent(parent_pid):
    """Worker process start-up: exit as soon as the server that started it is
    gone, however it ended (stop, crash, kill -9), instead of lingering."""

    def watch():
        while os.getppid() == parent_pid:
            time.sleep(2)
        os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


def _spawn_pool(workers):
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    # spawn: fresh processes (macOS's default; fork is unsafe with threads)
    return ProcessPoolExecutor(
        max_workers=workers,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=_exit_with_parent,
        initargs=(os.getpid(),),
    )


def _get_raw_pool():
    """The worker process pool, started and checked on first use; None if
    worker processes don't work here (RAW checks then run in this process)."""
    global _raw_pool, _raw_pool_usable
    with _raw_pool_lock:
        if _raw_pool is None and _raw_pool_usable:
            pool = _spawn_pool(RAW_CHECK_PROCESSES)
            try:
                pool.submit(_pool_ping).result(timeout=_POOL_START_TIMEOUT)
                _raw_pool = pool
                log.info(f"RAW integrity checks: {RAW_CHECK_PROCESSES} worker processes started")
            except Exception as e:
                pool.shutdown(wait=False, cancel_futures=True)
                _raw_pool_usable = False
                log.warning(
                    f"RAW integrity checks will run one at a time: worker processes failed to start ({e!r})."
                )
        return _raw_pool


def _discard_raw_pool(pool):
    """Drop a broken pool (unless another thread already replaced it)."""
    global _raw_pool
    with _raw_pool_lock:
        if _raw_pool is pool:
            _raw_pool = None
    pool.shutdown(wait=False, cancel_futures=True)


def _check_raw_isolated(filepath: str):
    from concurrent.futures.process import BrokenProcessPool

    pool = _get_raw_pool()
    if pool is None:
        return check_raw(filepath)
    try:
        return pool.submit(check_raw, filepath).result()
    except BrokenProcessPool:
        # A worker died, which fails every file in progress, not just the one
        # that crashed it. Retry this file on its own: only a crash there
        # means this file crashes the decoder.
        _discard_raw_pool(pool)
        log.warning(f"A RAW worker process died; checking {filepath} again on its own")
        solo = _spawn_pool(1)
        try:
            return solo.submit(check_raw, filepath).result()
        except BrokenProcessPool:
            log.warning(f"The RAW decoder crashes on {filepath}: reported as corrupt")
            return "corrupt", (
                "The RAW decoder crashed reading this file, which usually means "
                "its image data is badly damaged"
            )
        finally:
            solo.shutdown(wait=False)


def check_integrity(filepath: str) -> dict:
    """The file integrity check (what Scan Directory reports), as a dict so
    scans can merge it into their results. integrity is 'ok', 'partial',
    'corrupt', 'exif_only', 'empty', 'error', or 'unsupported' (couldn't be
    checked, e.g. HEIC without pillow-heif); integrity_reason explains it.
    It fully decodes the file (including RAW sensor data), so it's the slow
    part of any scan that uses it."""
    status, reason = check_image(filepath)
    return {"integrity": status, "integrity_reason": reason}


def check_image(filepath: str):
    # Scan paths are normalized and checked under their own parent
    # component before any reader opens them; the selection route
    # never reaches here, it reads the checked handle instead.
    filepath = os.path.normpath(filepath)
    parent_name = os.path.dirname(filepath)
    parent_prefix = os.path.join(parent_name, "")
    if parent_name and not filepath.startswith(parent_prefix):
        return "error", "Invalid file path"
    ext = Path(filepath).suffix.lower()
    if ext in VIDEO_EXTS:
        return check_video(filepath)
    elif ext in JPEG_EXTS:
        return check_jpeg(filepath)
    elif ext in PNG_EXTS:
        return check_png(filepath)
    elif ext in HEIC_EXTS:
        return check_heic(filepath)
    elif ext in RAW_EXTS:
        return _check_raw_isolated(filepath)
    else:
        return check_generic_pillow(filepath)


class CheckCancelled(Exception):
    """The user cancelled the check; the checked handle is released."""


def _dup_for_worker(fd):
    """Duplicated checked handle for the RAW worker, per platform.

    DupFd exists only on Unix. On Windows the equivalent is DupHandle
    around the OS handle; pickling it duplicates the handle into the
    worker process, so decoding stays in the worker and the worker
    never reopens a path. The duplicate shares the original open, so
    the active-check sharing restriction holds until both close.
    """
    if sys.platform == "win32":
        import msvcrt
        from multiprocessing.reduction import DupHandle

        return DupHandle(msvcrt.get_osfhandle(fd))
    from multiprocessing.reduction import DupFd

    return DupFd(fd)


def _check_raw_fd(dup, file_size, ext):
    """Worker entry: detach the duplicated checked handle and read only it."""
    detached = dup.detach()
    if sys.platform == "win32":
        import msvcrt

        fd = msvcrt.open_osfhandle(detached, os.O_RDONLY | os.O_BINARY)
    else:
        fd = detached
    with os.fdopen(fd, "rb") as f:
        return check_raw_stream(f, file_size, ext)


def _raw_worker_main(conn, dup, file_size, ext):
    try:
        conn.send(_check_raw_fd(dup, file_size, ext))
    except Exception as e:  # reported to the parent, never raised there
        conn.send(("error", f"Unexpected error: {e!s}"))
    finally:
        conn.close()


def _check_raw_cancellable(fd, file_size, ext, cancel):
    """RAW check in a dedicated worker process the caller can cancel.

    A pool worker cannot be stopped mid-decode, and its duplicated
    handle would keep the file busy. A dedicated process can be
    terminated on cancel, which closes its duplicate promptly; the
    caller then closes the checked handle itself.
    """
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_raw_worker_main,
        args=(child_conn, _dup_for_worker(fd), file_size, ext),
        daemon=True,
    )
    proc.start()
    child_conn.close()
    try:
        while True:
            if parent_conn.poll(0.05):
                return parent_conn.recv()
            if cancel.is_set():
                proc.terminate()
                proc.join(2)
                if proc.is_alive():
                    proc.kill()
                    proc.join(2)
                raise CheckCancelled
            if not proc.is_alive():
                if parent_conn.poll():
                    return parent_conn.recv()
                return "corrupt", (
                    "The RAW decoder crashed reading this file, which usually means "
                    "its image data is badly damaged"
                )
    finally:
        parent_conn.close()
        if proc.is_alive():
            proc.join(2)


def _check_raw_isolated_stream(fd, file_size, ext, cancel=None):
    """RAW check in a worker process from a duplicated checked handle.

    The worker never reopens a path and never receives the whole file as
    bytes. With a cancel event the worker is a dedicated process that
    is terminated on cancel. Falls back to this process only when
    worker processes cannot start at all, matching the path route.
    """
    from concurrent.futures.process import BrokenProcessPool

    if cancel is not None:
        if cancel.is_set():
            raise CheckCancelled
        pool = _get_raw_pool()
        if pool is None:
            with os.fdopen(os.dup(fd), "rb") as f:
                return check_raw_stream(f, file_size, ext)
        return _check_raw_cancellable(fd, file_size, ext, cancel)
    pool = _get_raw_pool()
    if pool is None:
        with os.fdopen(os.dup(fd), "rb") as f:
            return check_raw_stream(f, file_size, ext)
    try:
        return pool.submit(_check_raw_fd, _dup_for_worker(fd), file_size, ext).result()
    except BrokenProcessPool:
        _discard_raw_pool(pool)
        solo = _spawn_pool(1)
        try:
            return solo.submit(_check_raw_fd, _dup_for_worker(fd), file_size, ext).result()
        except BrokenProcessPool:
            return "corrupt", (
                "The RAW decoder crashed reading this file, which usually means "
                "its image data is badly damaged"
            )
        finally:
            solo.shutdown(wait=False)


def check_integrity_stream(fd, file_size, ext, cancel=None):
    """Integrity from an already-open checked handle, streaming or seeking
    rather than loading a whole-file snapshot. Same result shape as
    check_integrity. The caller owns fd and closes it promptly. When
    cancel is set the check stops where it can (a worker-backed RAW
    decode is terminated) and raises CheckCancelled, so the caller
    releases the checked handle promptly instead of waiting out the
    decode."""
    if ext in VIDEO_EXTS:
        with os.fdopen(os.dup(fd), "rb") as f:
            status, reason = check_video_stream(f, file_size, ext)
    elif ext in RAW_EXTS:
        status, reason = _check_raw_isolated_stream(fd, file_size, ext, cancel)
    elif ext in JPEG_EXTS:
        with os.fdopen(os.dup(fd), "rb") as f:
            status, reason = check_jpeg_stream(f, file_size)
    elif ext in PNG_EXTS:
        with os.fdopen(os.dup(fd), "rb") as f:
            status, reason = check_png_stream(f, file_size)
    elif ext in HEIC_EXTS:
        with os.fdopen(os.dup(fd), "rb") as f:
            status, reason = check_heic_stream(f, file_size)
    else:
        with os.fdopen(os.dup(fd), "rb") as f:
            status, reason = check_generic_pillow_stream(f, file_size)
    if cancel is not None and cancel.is_set():
        raise CheckCancelled
    if cancel is not None and cancel.is_set():
        raise CheckCancelled
    return {"integrity": status, "integrity_reason": reason}
