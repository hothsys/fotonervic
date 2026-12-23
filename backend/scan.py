"""Scan Directory (integrity scan of a folder tree) and the pre-scan media count."""

import contextlib
import os
import re
import threading
import time
from pathlib import Path

from backend.formats import RAW_EXTS, SUPPORTED_EXTENSIONS, VIDEO_EXTS
from backend.integrity import check_integrity
from backend.jobs import log_scan, run_in_threads
from backend.scan_boundary import count_scan_candidate, count_scan_folders, scan_candidate
from backend.tiff import _has_usable_preview

scan_state = {
    "running": False,
    "cancel": None,
    "results": [],
}


# ─── Directory scanner (generator) ────────────────────────────────────────────


@log_scan("Scan Directory", "issue")
def scan_directory_gen(root_dir: str, cancel: threading.Event):
    root = Path(root_dir).expanduser().resolve()

    if not root.exists():
        yield {"type": "error", "message": f"Path not found: {root_dir}"}
        return
    if not root.is_dir():
        yield {"type": "error", "message": f"Not a directory: {root_dir}"}
        return

    # Count total files first
    yield {"type": "status", "message": "Counting image files…"}
    all_files = []
    for dp, dirs, files in os.walk(root, followlinks=False):
        if cancel.is_set():
            yield {"type": "cancelled", "scanned": 0, "issues": 0}
            return
        dirs.sort()
        for f in sorted(files):
            if Path(f).suffix.lower() in SUPPORTED_EXTENSIONS and scan_candidate(root, dp, f):
                all_files.append((dp, f))

    total = len(all_files)
    yield {"type": "total", "total": total}

    scanned = 0
    issues = 0
    start = time.time()

    def _check_worker(dp, fname):
        """Run check_image in a worker thread."""
        filepath = scan_candidate(root, dp, fname)
        if filepath is None:
            return None
        file_size = 0
        with contextlib.suppress(OSError):
            file_size = os.path.getsize(filepath)
        result = check_integrity(filepath, allowed_roots=(root,))
        status, reason = result["integrity"], result["integrity_reason"]
        # For damaged RAW files, whether Export Preview has anything to export
        has_preview = None
        if status != "ok" and Path(fname).suffix.lower() in RAW_EXTS:
            has_preview = _has_usable_preview(filepath)
        return dp, fname, filepath, file_size, status, reason, has_preview

    # Check files on a pool of worker threads, kept busy (backend/jobs.py)
    for result in run_in_threads(_check_worker, all_files, cancel):
        if result is None:
            continue
        dp, fname, filepath, file_size, status, reason, has_preview = result
        if cancel.is_set():
            yield {"type": "cancelled", "scanned": scanned, "issues": issues}
            return
        scanned += 1

        yield {
            "type": "scanning",
            "file": fname,
            "dir": dp,
            "scanned": scanned,
            "total": total,
            "issues": issues,
        }

        if status != "ok":
            issues += 1
            # Extract corruption percentage from reason if present
            corrupt_pct = None
            if reason:
                pct_m = re.search(r"~([\d.]+)% of file corrupted", reason)
                if pct_m:
                    corrupt_pct = float(pct_m.group(1))
            event = {
                "type": "issue",
                "filepath": filepath,
                "filename": fname,
                "dir": dp,
                "ext": Path(fname).suffix.lower(),
                "file_size": file_size,
                "status": status,
                "reason": reason,
                "scanned": scanned,
                "issues": issues,
            }
            if corrupt_pct is not None:
                event["corrupt_pct"] = corrupt_pct
            if has_preview is not None:
                event["has_preview"] = has_preview
            yield event

    elapsed = time.time() - start
    yield {
        "type": "complete",
        "scanned": scanned,
        "issues": issues,
        "elapsed": round(elapsed, 1),
    }


# ─── Pre-scan file count ──────────────────────────────────────────────────────
# Counts what a scan would process when a directory is chosen or typed. Only
# lists files and checks extensions (no file is opened), so it's fast on local
# disks; on slow network volumes it streams running totals. A new count cancels
# the previous one (typing changes the path every few keystrokes).

count_state = {"running": False, "cancel": None, "results": []}
COUNT_PROGRESS_INTERVAL = 0.25  # seconds between running-total events


def count_media_gen(root_dir: str, cancel: threading.Event):
    root = Path(root_dir).expanduser().resolve()
    if not root.exists():
        yield {"type": "error", "reason": "not_found"}
        return
    if not root.is_dir():
        yield {"type": "error", "reason": "not_dir"}
        return

    photos = videos = folders = 0
    start = last = time.time()
    try:
        with count_scan_folders(root) as walked:
            for directory, files, folder_fd in walked:
                if cancel.is_set():
                    return
                folders += 1
                for name in files:
                    ext = Path(name).suffix.lower()
                    if ext not in SUPPORTED_EXTENSIONS or not count_scan_candidate(
                        root, directory, name, folder_fd
                    ):
                        continue
                    if ext in VIDEO_EXTS:
                        videos += 1
                    else:
                        photos += 1
                now = time.time()
                if now - last >= COUNT_PROGRESS_INTERVAL:
                    last = now
                    yield {
                        "type": "progress",
                        "photos": photos,
                        "videos": videos,
                        "folders": folders,
                    }
    except OSError:
        yield {"type": "error", "reason": "not_found"}
        return
    yield {
        "type": "complete",
        "photos": photos,
        "videos": videos,
        "folders": folders,
        "elapsed": round(time.time() - start, 2),
    }
