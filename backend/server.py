"""HTTP handler: serves the frontend and the /api/ endpoints."""

import csv
import html
import importlib.util
import io
import json
import logging
import os
import re
import select
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from backend.blur.quality_model import (
    quality_model_status,
    start_quality_model_download,
)
from backend.blur.scan import blur_scan_gen, blur_state
from backend.config import APP_DIR, APP_NAME, APP_TITLE
from backend.exif import exif_scan_gen, exif_state
from backend.exiftool import exiftool_status, start_exiftool_download
from backend.export_destination import ExportDestinations
from backend.formats import JPEG_EXTS, RAW_EXTS
from backend.integrity import CheckCancelled, check_integrity_stream
from backend.jobs import _cancel_job, _finish_job, _start_job
from backend.metadata_export import (
    MAX_EXPORT_BYTES,
    UnsafeExport,
    scrub_snapshot,
    write_new_copy,
)
from backend.metadata_report import ReportSelections, inspect_metadata
from backend.preview import clear_preview_cache, get_preview
from backend.repair import salvage_jpeg
from backend.scan import count_media_gen, count_state, scan_directory_gen, scan_state
from backend.selection import (
    FileSelections,
    FolderSelections,
    UnsupportedSelection,
)
from backend.thumbnails import (
    _THUMBNAIL_CACHE_MAX,
    _generate_thumbnail,
    _thumbnail_cache,
    _thumbnail_lock,
)
from backend.tiff import _find_best_embedded_preview_stream

log = logging.getLogger(__name__)

# ─── Scanned folders ──────────────────────────────────────────────────────────
# The file endpoints only open files under a folder the app has scanned in this
# server run, or a saved scan's folder the page has registered again after a
# restart. Roots are stored as realpaths, so a symlink or ".." cannot step out.

SCANNED_ROOTS = set()
# Remember registered aliases for Reveal from a saved scan, not arbitrary request paths.
_REVEAL_ROOT_ALIASES = {}


def _register_root(path):
    """Remember a folder as scanned. False when it is not an existing directory."""
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        return False
    SCANNED_ROOTS.add(real)
    selected = Path(path).absolute()
    canonical = Path(real)
    if selected != canonical:
        _REVEAL_ROOT_ALIASES[selected] = canonical
    return True


def _is_under_scanned_root(path):
    real = os.path.realpath(path)
    for root in list(SCANNED_ROOTS):
        try:
            if os.path.commonpath([real, root]) == root:
                return True
        except ValueError:  # different drives or a mix of absolute and relative
            continue
    return False


def _resolve_reveal_target(target):
    """Return a canonical target with its checked kind under the selected folder."""
    requested = Path(target).absolute()
    roots = {Path(root) for root in SCANNED_ROOTS.copy()}
    registered = {root: root for root in roots}
    registered.update(
        (alias, root) for alias, root in _REVEAL_ROOT_ALIASES.copy().items() if root in roots
    )
    selected = max(
        (path for path in registered if requested.is_relative_to(path)),
        key=lambda path: len(path.parts),
        default=None,
    )
    if selected is None:
        return None
    relative = requested.relative_to(selected)
    if ".." in relative.parts:
        return None
    root = registered[selected]
    try:
        if selected != root and selected.resolve() != root:
            return None
        # Enforce a complete directory component on both sides of resolution.
        # Resolve only a name rooted at the registered directory, and never
        # inspect its type unless the resulting canonical path still qualifies.
        root_name = str(root)
        if Path(root_name).resolve() != root:
            return None
        root_prefix = os.path.join(root_name, "")
        lookup = str(root / relative)
        if lookup == root_name:
            canonical = root_name
        elif lookup.startswith(root_prefix):
            canonical = os.path.realpath(lookup)
        else:
            return None
    except (OSError, ValueError, RuntimeError):
        return None

    if not Path(canonical).is_relative_to(root):
        return None
    if canonical != root_name and not canonical.startswith(root_prefix):
        # Windows path comparisons are case-insensitive. Keep the canonical
        # spelling of the candidate but anchor its root at the registered path.
        canonical = str(root / Path(canonical).relative_to(root))
    # Classify once and do not follow a newly replaced leaf.
    try:
        if canonical == root_name:
            entry = os.lstat(root_name)
        elif canonical.startswith(root_prefix):
            entry = os.lstat(canonical)
        else:
            return None
    except OSError as exc:
        raise FileNotFoundError from exc
    if stat.S_ISLNK(entry.st_mode) or (
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return None
    if stat.S_ISREG(entry.st_mode):
        return Path(canonical), True
    if stat.S_ISDIR(entry.st_mode):
        return Path(canonical), False
    return None


def _reveal_in_file_manager(path, is_file):
    """Pass one checked absolute path as data to a fixed platform command."""
    if sys.platform == "darwin":
        if is_file:
            subprocess.Popen(["/usr/bin/open", "-R", str(path)], shell=False)
        else:
            subprocess.Popen(["/usr/bin/open", "-b", "com.apple.finder", str(path)], shell=False)
    elif sys.platform == "win32":
        if is_file:
            subprocess.Popen(["explorer", "/select,", str(path)], shell=False)
        else:
            subprocess.Popen(["explorer", str(path)], shell=False)
    else:
        subprocess.Popen(["xdg-open", str(path.parent if is_file else path)], shell=False)


# Cap on JSON request bodies, in bytes. A larger Content-Length claim is
# refused with 413 instead of being read.
MAX_JSON_BODY = 1_048_576
_EXPORT_DESTINATIONS = ExportDestinations()
_REPORT_SELECTIONS = ReportSelections()
_FOLDER_SELECTIONS = FolderSelections()
_FILE_SELECTIONS = FileSelections()
_EXPORT_LOCK = threading.Lock()

# ─── HTTP server ──────────────────────────────────────────────────────────────


class AppServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        """An error no handler caught: log it with its traceback (the default
        prints it to stderr only). A browser dropping the connection is normal."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        log.error(f"Unhandled error while serving {client_address[0]}", exc_info=True)


# ─── HTTP handler ─────────────────────────────────────────────────────────────


class ScannerHandler(SimpleHTTPRequestHandler):
    # Set per request: whether the response headers went out, and whether the
    # response is an event stream. An unexpected error needs both to answer correctly.
    _headers_sent = False
    _streaming = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=APP_DIR, **kwargs)

    def end_headers(self):
        # Without this, browsers heuristically cache index.html/js/css (they
        # only get Last-Modified) and keep running stale code after an update.
        # no-cache still allows cheap 304 revalidation.
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        elif self._route_path() in ("/api/browse", "/api/metadata-export"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()
        self._headers_sent = True

    def send_header(self, keyword, value):
        if keyword.lower() == "content-type" and "text/event-stream" in str(value):
            self._streaming = True
        super().send_header(keyword, value)

    def _fail_unexpected(self):
        """A handler raised something unexpected. Log it with the traceback and
        answer instead of dropping the connection: a 500 JSON error before the
        headers are out, one error event on an event stream after. A response
        that is half sent in any other way is closed."""
        log.error(f"{self.command} {self._route_path()} failed", exc_info=True)
        try:
            if not self._headers_sent:
                self._send_json({"error": "Internal server error"}, 500)
            elif self._streaming:
                message = json.dumps({"type": "error", "message": "Internal server error"})
                self.wfile.write(f"data: {message}\n\n".encode())
                self.wfile.flush()
        except OSError:
            pass
        self.close_connection = True

    # ── Host and Origin guard (blocks DNS rebinding and cross-site requests) ──

    def _allowed_hosts(self):
        """Host values that name this server: the three local spellings with the
        port it is actually bound to, so a non-default port works too."""
        port = self.server.server_address[1]
        return {f"localhost:{port}", f"127.0.0.1:{port}", f"[::1]:{port}"}

    def _rejection(self):
        """Why this request must be refused, or None. Every request needs a Host
        that names this server. A request that changes state (anything but GET
        or HEAD) that carries an Origin needs one that is this server's own page;
        a missing Origin is a local non-browser client, which browsers never send."""
        hosts = self._allowed_hosts()
        host = (self.headers.get("Host") or "").lower()
        if host not in hosts:
            return f"unexpected Host {host[:80]!r}"
        origin = self.headers.get("Origin")
        allowed_origins = {f"http://{h}" for h in hosts}
        if (
            self.command not in ("GET", "HEAD")
            and origin is not None
            and origin.lower() not in allowed_origins
        ):
            return f"unexpected Origin {origin[:80]!r}"
        return None

    def parse_request(self):
        """Check Host and Origin once the headers are read, before any routing,
        so the static files and every /api/ route are covered the same way."""
        if not super().parse_request():
            return False
        self._headers_sent = False
        self._streaming = False
        reason = self._rejection()
        if reason:
            log.warning(f"{self.command} {self._route_path()} -> 403: {reason}")
            self.send_error(403)
            return False
        return True

    def _send_json(self, data, status=200):
        if status >= 400:
            error = data.get("error") if isinstance(data, dict) else data
            log.warning(f"{self.command} {self._route_path()} -> {status}: {error}")
        body = json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, data, mimetype, filename):
        log.info(f"{self._route_path()}: sent {filename} ({len(data):,} bytes)")
        self.send_response(200)
        self.send_header("Content-Type", mimetype)
        # Names on disk can hold quotes, line breaks and non-ASCII text, none of
        # which may reach a header raw. filename* carries the real name (RFC 5987).
        # The line-break replaces are already covered by both lines; they are spelled
        # out so code scanning can see it.
        fallback = re.sub(r'[^\x20-\x7e]|["\\]', "_", filename).replace("\r", "").replace("\n", "")
        encoded = quote(filename, safe="", errors="replace").replace("\r", "").replace("\n", "")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}",
        )
        self.send_header("X-Filename", encoded)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self):
        """Parsed JSON body, or {} for an empty one. A missing Content-Length
        reads as 0. A malformed or negative value gets a 400, and a claim
        over the cap gets a 413 with the connection closed, without reading
        the body. Both error cases send the response here and return None,
        so the caller stops."""
        raw = self.headers.get("Content-Length")
        if raw is None:
            return {}
        try:
            length = int(raw)
        except ValueError:
            self._send_json({"error": "Invalid Content-Length"}, 400)
            return None
        if length < 0:
            self._send_json({"error": "Invalid Content-Length"}, 400)
            return None
        if length > MAX_JSON_BODY:
            self.close_connection = True
            self._send_json({"error": "Request body too large"}, 413)
            return None
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, ValueError):
            return {}

    def _query_params(self):
        return parse_qs(urlparse(self.path).query)

    def _route_path(self):
        return urlparse(self.path).path

    # ── GET routes ──

    def do_GET(self):
        path = self._route_path()
        try:
            if path == "/api/scan":
                self._handle_scan()
            elif path == "/api/export":
                self._handle_export()
            elif path == "/api/browse":
                self._handle_browse()
            elif path == "/api/libs":
                self._handle_libs()
            elif path == "/api/mount-status":
                self._handle_mount_status()
            elif path == "/api/blur-scan":
                self._handle_blur_scan()
            elif path == "/api/count":
                self._handle_count()
            elif path == "/api/integrity":
                self._handle_integrity()
            elif path == "/api/metadata-report":
                self._handle_metadata_report()
            elif path == "/api/quality-model":
                self._send_json(quality_model_status())
            elif path == "/api/exiftool":
                self._send_json(exiftool_status())
            elif path == "/api/exif-scan":
                self._handle_exif_scan()
            elif path == "/api/thumbnail":
                self._handle_thumbnail()
            elif path == "/api/preview":
                self._handle_preview()
            elif path in ("/", "/index.html"):
                self._handle_index()
            else:
                super().do_GET()
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            self._fail_unexpected()

    # ── POST routes ──

    def do_POST(self):
        path = self._route_path()
        try:
            if path == "/api/cancel":
                self._handle_cancel()
            elif path == "/api/exif-cancel":
                self._handle_exif_cancel()
            elif path == "/api/blur-cancel":
                _cancel_job(blur_state)
                self._send_json({"ok": True})
            elif path == "/api/quality-model/download":
                start_quality_model_download()
                self._send_json(quality_model_status())
            elif path == "/api/exiftool/download":
                start_exiftool_download()
                self._send_json(exiftool_status())
            elif path == "/api/reveal":
                self._handle_reveal()
            elif path == "/api/extract-preview":
                self._handle_extract_preview()
            elif path == "/api/repair-jpeg":
                self._handle_repair_jpeg()
            elif path == "/api/metadata-export":
                self._handle_metadata_export()
            elif path == "/api/salvage-image":
                self._handle_salvage_image()
            elif path == "/api/register-root":
                self._handle_register_root()
            elif path == "/api/select-folder":
                self._handle_select_folder()
            elif path == "/api/integrity-selection":
                self._handle_integrity_selection()
            elif path == "/api/clear-cache":
                self._handle_clear_cache()
            else:
                self.send_error(404)
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            self._fail_unexpected()

    # ── Handler methods ──

    def _handle_index(self):
        """Serve index.html with {{APP_NAME}} / {{APP_TITLE}} filled in from app.conf."""
        with open(os.path.join(APP_DIR, "index.html"), encoding="utf-8") as f:
            body = (
                f.read()
                .replace("{{APP_NAME}}", html.escape(APP_NAME))
                .replace("{{APP_TITLE}}", html.escape(APP_TITLE))
                .encode()
            )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_scan(self):
        params = self._query_params()
        root_dir = params.get("dir", [""])[0].strip()
        if not root_dir:
            return self._send_json({"error": "No directory specified"}, 400)
        _register_root(root_dir)

        cancel = _start_job(scan_state)
        results = scan_state["results"]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            for event in scan_directory_gen(root_dir, cancel):
                if event.get("type") == "issue":
                    results.append(event)
                line = f"data: {json.dumps(event)}\n\n"
                self.wfile.write(line.encode())
                self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            _finish_job(scan_state, cancel)

    def _handle_cancel(self):
        _cancel_job(scan_state)
        self._send_json({"ok": True})

    def _handle_exif_cancel(self):
        _cancel_job(exif_state)
        self._send_json({"ok": True})

    def _handle_thumbnail(self):
        params = self._query_params()
        filepath = params.get("path", [""])[0].strip()
        if filepath and not _is_under_scanned_root(filepath):
            return self._send_json({"error": "Path is outside the scanned folders"}, 400)

        if not filepath or not os.path.exists(filepath):
            self.send_error(404)
            return

        with _thumbnail_lock:
            data = _thumbnail_cache.get(filepath)
            if data is not None:
                _thumbnail_cache.move_to_end(filepath)
        if data is None:
            data = _generate_thumbnail(filepath)  # slow; done outside the lock
            if data is None:
                self.send_error(404)
                return
            with _thumbnail_lock:
                _thumbnail_cache[filepath] = data
                _thumbnail_cache.move_to_end(filepath)
                if len(_thumbnail_cache) > _THUMBNAIL_CACHE_MAX:
                    _thumbnail_cache.popitem(last=False)

        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    def _handle_preview(self):
        params = self._query_params()
        filepath = params.get("path", [""])[0].strip()
        full = params.get("full", ["0"])[0] == "1"
        if filepath and not _is_under_scanned_root(filepath):
            return self._send_json({"error": "Path is outside the scanned folders"}, 400)
        if not filepath or not os.path.isfile(filepath):
            self.send_error(404)
            return
        try:
            data = get_preview(filepath, full)
        except Exception as e:
            log.warning(f"Preview failed for {filepath}: {e!r}")
            self.send_error(422)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    def _handle_register_root(self):
        """POST /api/register-root {"dir": ...}: the page re-registers a saved scan's
        folder after a server restart. Only this server's own page can post here
        (the Host and Origin guard), and the folder must exist."""
        data = self._read_json_body()
        if data is None:
            return
        root_dir = str(data.get("dir", "")).strip()
        if not root_dir or not _register_root(root_dir):
            return self._send_json({"error": "Not an existing directory"}, 400)
        self._send_json({"ok": True})

    def _handle_clear_cache(self):
        """Empty the server's thumbnail and preview caches and tell the browser to drop its
        HTTP cache for this origin. Saved scans (IndexedDB) and localStorage
        are untouched: Clear-Site-Data "cache" covers only the HTTP cache."""
        with _thumbnail_lock:
            cleared = len(_thumbnail_cache)
            _thumbnail_cache.clear()
        previews = clear_preview_cache()
        log.info(f"Cache cleared: {cleared} thumbnails, {previews} previews")
        body = json.dumps(
            {"ok": True, "thumbnails_cleared": cleared, "previews_cleared": previews}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Clear-Site-Data", '"cache"')
        self.end_headers()
        self.wfile.write(body)

    def _handle_exif_scan(self):
        params = self._query_params()
        root_dir = params.get("dir", [""])[0].strip()
        if not root_dir:
            return self._send_json({"error": "No directory specified"}, 400)
        _register_root(root_dir)

        cancel = _start_job(exif_state)
        scan = _REPORT_SELECTIONS.begin_scan()
        results = exif_state["results"]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            for event in exif_scan_gen(root_dir, cancel):
                if event.get("type") == "exif_result":
                    token = _REPORT_SELECTIONS.remember(event.get("filepath", ""), scan)
                    if token:
                        event["metadata_report_token"] = token
                    results.append(event)
                line = f"data: {json.dumps(event, default=str)}\n\n"
                self.wfile.write(line.encode())
                self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            _finish_job(exif_state, cancel)

    def _handle_select_folder(self):
        """POST /api/select-folder {"dir": ...}: explicit typed/browsed
        folder selection. Selecting alone registers no scanned root and
        authorizes no later file reads; counting consumes the selection."""
        data = self._read_json_body()
        if data is None:
            return
        try:
            selected = _FOLDER_SELECTIONS.select(data.get("dir", ""))
        except ValueError:
            return self._send_json({"error": "Not an existing directory", "reason": "not_dir"}, 400)
        if selected is None:
            return self._send_json({"error": "Not an existing directory"}, 400)
        token, canonical = selected
        self._send_json({"selection": token, "dir": canonical})

    def _handle_integrity_selection(self):
        """POST /api/integrity-selection {"path": ...}: opening a saved row
        issues a fresh selection for that one file, checked under a
        registered root and bound to its identity. The stored pathname
        alone is not authorization; registration enumerates nothing."""
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("path", "")
        if not isinstance(filepath, str) or not filepath:
            return self._send_json({"error": "File not found"}, 404)
        try:
            token = _FILE_SELECTIONS.issue(filepath, list(SCANNED_ROOTS))
        except FileNotFoundError:
            return self._send_json({"error": "File not found"}, 404)
        except UnsupportedSelection as e:
            return self._send_json({"error": str(e)}, 422)
        except ValueError as e:
            return self._send_json({"error": str(e)}, 400)
        self._send_json({"selection": token})

    def _handle_integrity(self):
        """Integrity check for one selected file: GET /api/integrity with
        the server-issued selection in X-Fotonervic-Selection. No caller
        path is accepted; the reader consumes the checked handle, streaming large files."""
        token = self.headers.get("X-Fotonervic-Selection", "").strip()
        # The check runs in a worker thread while this thread watches
        # for the client going away: a user cancel (aborted request)
        # sets the cancel event, a worker-backed decode is terminated,
        # and the claim releases the checked handle promptly instead
        # of holding the file busy until the decode would have ended.
        cancel = threading.Event()
        outcome = {}

        def run_check():
            try:
                with _FILE_SELECTIONS.claim(token) as claimed:
                    if claimed is None:
                        outcome["response"] = ({"error": "Open the photo again to check it"}, 400)
                        return
                    filepath, fd, size, ext = claimed
                    outcome["response"] = (
                        {"path": filepath, **check_integrity_stream(fd, size, ext, cancel)},
                        200,
                    )
            except CheckCancelled:
                outcome["cancelled"] = True
            except BaseException as e:  # re-raised on the handler thread
                outcome["error"] = e

        worker = threading.Thread(target=run_check, daemon=True)
        worker.start()
        disconnected = False
        while worker.is_alive():
            readable, _, _ = select.select([self.connection], [], [], 0.05)
            if readable:
                try:
                    peeked = self.connection.recv(1, socket.MSG_PEEK)
                except OSError:
                    peeked = b""
                if not peeked:
                    disconnected = True
                    cancel.set()
                    break
                worker.join()
                break
        worker.join()
        if disconnected or outcome.get("cancelled"):
            return
        try:
            if "error" in outcome:
                raise outcome["error"]
            payload, status = outcome["response"]
            if status == 200:
                self._send_json(payload)
            else:
                return self._send_json(payload, status)
        except (ConnectionResetError, BrokenPipeError):
            return
        except FileNotFoundError:
            return self._send_json({"error": "File not found"}, 404)
        except UnsupportedSelection as e:
            return self._send_json({"error": str(e)}, 422)
        except ValueError as e:
            return self._send_json({"error": str(e)}, 400)

    def _handle_metadata_report(self):
        """Report-only metadata inspection for one scanned JPEG/PNG file:
        GET /api/metadata-report with the scan-issued token in the
        X-Fotonervic-Report header, never in the URL, so it cannot land
        in the request log. The token is bound to that file's identity;
        no caller path is accepted. Reads the file once, writes nothing."""
        token = self.headers.get("X-Fotonervic-Report", "").strip()
        selection = _REPORT_SELECTIONS.claim(token)
        if selection is None:
            return self._send_json({"error": "Run Exif Info again to report on this photo"}, 400)
        filepath, identity = selection
        try:
            self._send_json(inspect_metadata(filepath, [os.path.dirname(filepath)], identity))
        except FileNotFoundError:
            self._send_json({"error": "File not found"}, 404)
        except ValueError as e:
            self._send_json({"error": str(e)}, 400)
        except OSError:
            self._send_json({"error": "File not found"}, 404)

    def _handle_count(self):
        # Counting consumes an explicit folder selection; it neither takes
        # a folder path nor registers one for later file reads.
        token = self._query_params().get("token", [""])[0].strip()
        if not token:
            return self._send_json({"error": "No directory specified"}, 400)
        root_dir = _FOLDER_SELECTIONS.claim(token)
        if root_dir is None:
            return self._send_json({"error": "Choose the folder again"}, 400)

        cancel = _start_job(count_state)  # cancels a count still running for an older path
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            for event in count_media_gen(root_dir, cancel):
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            _finish_job(count_state, cancel)

    def _handle_blur_scan(self):
        params = self._query_params()
        root_dir = params.get("dir", [""])[0].strip()
        if not root_dir:
            return self._send_json({"error": "No directory specified"}, 400)
        _register_root(root_dir)

        cancel = _start_job(blur_state)
        results = blur_state["results"]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            for event in blur_scan_gen(root_dir, cancel):
                if event.get("type") == "blur_result":
                    results.append(event)
                self.wfile.write(f"data: {json.dumps(event, default=str)}\n\n".encode())
                self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            _finish_job(blur_state, cancel)

    def _handle_export(self):
        results = scan_state.get("results", [])

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Status",
                "Filename",
                "Extension",
                "Directory",
                "Full Path",
                "File Size (bytes)",
                "Corruption %",
                "Issue",
            ]
        )
        for r in results:
            writer.writerow(
                [
                    r.get("status", ""),
                    r.get("filename", ""),
                    r.get("ext", ""),
                    r.get("dir", ""),
                    r.get("filepath", ""),
                    r.get("file_size", ""),
                    r.get("corrupt_pct", ""),
                    r.get("reason", ""),
                ]
            )

        output.seek(0)
        # UTF-8 BOM so Excel interprets unicode characters (em dashes, etc.) correctly
        csv_str = "\ufeff" + output.getvalue()
        body = csv_str.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", "attachment; filename=photo_scan_results.csv")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_browse(self):
        params = self._query_params()
        raw = params.get("path", [""])[0].strip()
        target = Path(raw).expanduser().resolve() if raw else Path.home()

        if not target.exists() or not target.is_dir():
            target = Path.home()

        try:
            dirs = sorted(
                [d.name for d in target.iterdir() if d.is_dir() and not d.name.startswith(".")],
                key=str.lower,
            )
        except PermissionError:
            dirs = []

        parent = str(target.parent) if target != target.parent else None
        result = {"current": str(target), "parent": parent, "dirs": dirs}
        if self.headers.get("X-Fotonervic-Export-Browse") == "1":
            try:
                result["export_selection"] = _EXPORT_DESTINATIONS.remember(str(target))
            except (OSError, UnsafeExport):
                result["export_selection"] = None
        self._send_json(result)

    def _handle_metadata_export(self):
        """Read a browser-selected File, never a caller-supplied source path."""
        self.close_connection = True
        origin = (self.headers.get("Origin") or "").lower()
        host = (self.headers.get("Host") or "").lower()
        if origin != f"http://{host}":
            return self._send_json({"error": "Export requires the local app page."}, 403)
        if self.headers.get_content_type() != "application/octet-stream":
            return self._send_json({"error": "Choose one JPEG, PNG, or HEIC photo."}, 415)
        if urlparse(self.path).query:
            return self._send_json({"error": "The app chooses a fresh filename for the copy."}, 400)
        fields = self.headers.get_all("Content-Length") or []
        if (
            self.headers.get("Transfer-Encoding")
            or len(fields) != 1
            or not fields[0].isascii()
            or not fields[0].isdecimal()
        ):
            return self._send_json({"error": "A valid photo size is required."}, 400)
        try:
            size = int(fields[0])
        except ValueError:
            return self._send_json({"error": "A valid photo size is required."}, 400)
        if not 0 < size <= MAX_EXPORT_BYTES:
            return self._send_json({"error": "Choose a photo up to 64 MiB."}, 413)
        selection = self.headers.get("X-Fotonervic-Destination", "")
        if not _EXPORT_LOCK.acquire(blocking=False):
            return self._send_json(
                {
                    "error": "Another export is running. Try again when it finishes.",
                    "selection": selection,
                },
                409,
            )
        try:
            with _EXPORT_DESTINATIONS.claim(selection) as dest:
                old_timeout = self.connection.gettimeout()
                try:
                    self.connection.settimeout(20)
                    data = self.rfile.read(size)
                finally:
                    self.connection.settimeout(old_timeout)
                if len(data) != size:
                    body, status = {"error": "The photo upload did not finish."}, 400
                else:
                    result = scrub_snapshot(data)
                    body = {
                        "filename": write_new_copy(dest, result),
                        "format": result.format,
                        "image_data_reencoded": result.image_data_reencoded,
                    }
                    status = 201
        except TimeoutError:
            body, status = {"error": "The photo upload timed out."}, 408
        except FileExistsError:
            body, status = {"error": "The generated name already exists. Try again."}, 409
        except UnsafeExport as exc:
            body, status = {"error": str(exc)}, 422
        except OSError:
            body, status = {"error": "Could not safely write a new file in that folder."}, 422
        finally:
            # Keep the verified folder selected for the next photo
            renewed = _EXPORT_DESTINATIONS.renew(selection)
            _EXPORT_LOCK.release()
        if renewed:
            body["selection"] = renewed
        self._send_json(body, status)

    def _handle_reveal(self):
        data = self._read_json_body()
        if data is None:
            return
        target = data.get("path", "")
        if not isinstance(target, str) or not target:
            return self._send_json({"error": "Path not found"}, 404)
        try:
            checked = _resolve_reveal_target(target)
        except FileNotFoundError:
            return self._send_json({"error": "Path not found"}, 404)
        if checked is None:
            return self._send_json({"error": "Path is outside the scanned folders"}, 400)
        try:
            _reveal_in_file_manager(*checked)
            self._send_json({"ok": True})
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _handle_extract_preview(self):
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("filepath", "")
        if not isinstance(filepath, str) or not filepath:
            return self._send_json({"error": "File not found"}, 404)

        ext = Path(filepath).suffix.lower()
        if ext not in RAW_EXTS:
            return self._send_json({"error": "Not a RAW file"}, 400)

        # Same checked selection as the integrity route: the preview is
        # read from the handle checked under a registered root, and the
        # stored pathname alone is not authorization.
        try:
            token = _FILE_SELECTIONS.issue(filepath, list(SCANNED_ROOTS))
            with _FILE_SELECTIONS.claim(token) as claimed:
                if claimed is None:
                    return self._send_json({"error": "File not found"}, 404)
                checked_path, fd, size, _ext = claimed
                with os.fdopen(os.dup(fd), "rb") as f:
                    preview = _find_best_embedded_preview_stream(f, size)
                    if not preview:
                        return self._send_json({"error": "No embedded preview found"}, 404)
                    _pw, _ph, p_off, p_len = preview
                    f.seek(p_off)
                    jpeg_bytes = f.read(p_len)
        except FileNotFoundError:
            return self._send_json({"error": "File not found"}, 404)
        except UnsupportedSelection as e:
            return self._send_json({"error": str(e)}, 422)
        except ValueError as e:
            return self._send_json({"error": str(e)}, 400)
        except Exception as e:
            return self._send_json({"error": f"Read error: {e}"}, 500)

        stem = Path(checked_path).stem
        filename = f"{stem}_preview.jpg"
        self._send_file(jpeg_bytes, "image/jpeg", filename)

    def _handle_repair_jpeg(self):
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("filepath", "")

        if filepath and not _is_under_scanned_root(filepath):
            return self._send_json({"error": "Path is outside the scanned folders"}, 400)
        if not filepath or not os.path.exists(filepath):
            return self._send_json({"error": "File not found"}, 404)

        ext = Path(filepath).suffix.lower()
        if ext not in JPEG_EXTS:
            return self._send_json({"error": "Not a JPEG file"}, 400)

        # Decode the truncated image; Pillow can recover all pixel data
        # even when the compressed stream is incomplete
        try:
            from PIL import Image, ImageFile

            from backend.pilflag import truncated_images_allowed

            # truncated_images_allowed resets the flag on every path (#55),
            # and holds the shared lock so no strict check runs meanwhile (#80).
            with truncated_images_allowed():
                img = Image.open(filepath)
                img.load()
        except Exception as e:
            return self._send_json({"error": f"Cannot decode image for repair: {e}"}, 422)

        # Preserve EXIF and ICC profile
        exif_data = img.info.get("exif", b"")
        icc_profile = img.info.get("icc_profile", None)

        # Re-encode as a structurally clean JPEG
        save_kwargs = {"quality": 100, "optimize": True}
        if exif_data:
            save_kwargs["exif"] = exif_data
        if icc_profile:
            save_kwargs["icc_profile"] = icc_profile

        buf = io.BytesIO()
        img.save(buf, "JPEG", **save_kwargs)

        # Verify the result decodes cleanly in strict mode
        buf.seek(0)
        try:
            ImageFile.LOAD_TRUNCATED_IMAGES = False
            verify = Image.open(buf)
            verify.load()
        except Exception as e:
            return self._send_json({"error": f"Repair produced an invalid file: {e}"}, 422)

        buf.seek(0)
        repaired_bytes = buf.read()

        stem = Path(filepath).stem
        suffix = Path(filepath).suffix
        filename = f"{stem}_repaired{suffix}"
        self._send_file(repaired_bytes, "image/jpeg", filename)

    def _handle_salvage_image(self):
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("filepath", "")

        if filepath and not _is_under_scanned_root(filepath):
            return self._send_json({"error": "Path is outside the scanned folders"}, 400)
        if not filepath or not os.path.exists(filepath):
            return self._send_json({"error": "File not found"}, 404)

        ext = Path(filepath).suffix.lower()
        if ext not in JPEG_EXTS:
            return self._send_json({"error": "Not a JPEG file"}, 400)

        try:
            image_bytes, filename = salvage_jpeg(filepath)
        except ValueError as e:
            return self._send_json({"error": str(e)}, 422)
        except Exception as e:
            return self._send_json({"error": f"Salvage failed: {e}"}, 500)

        self._send_file(image_bytes, "image/jpeg", filename)

    def _handle_libs(self):
        def _available(name):
            try:
                return importlib.util.find_spec(name) is not None
            except (ImportError, ValueError):
                return False

        status = {
            "pillow": _available("PIL.Image"),
            "rawpy": _available("rawpy"),
            "pillow_heif": _available("pillow_heif"),
        }
        self._send_json(status)

    def _handle_mount_status(self):
        params = self._query_params()
        path = params.get("path", [""])[0].strip()
        if not path:
            return self._send_json({"error": "No path specified"}, 400)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        last_exists = None
        try:
            while True:
                # os.path.exists() can return True for empty mount-point dirs
                # that macOS leaves behind after ejecting a volume. Verify the
                # path is a non-empty accessible directory to avoid false positives.
                try:
                    exists = os.path.isdir(path) and next(os.scandir(path), None) is not None
                except OSError:
                    exists = False
                if exists != last_exists:
                    if last_exists is not None:
                        log.info(
                            f"Volume {'available' if exists else 'gone (ejected or unmounted)'}: {path}"
                        )
                    last_exists = exists
                    event = json.dumps({"exists": exists, "path": path})
                    self.wfile.write(f"data: {event}\n\n".encode())
                    self.wfile.flush()
                time.sleep(3)
        except (ConnectionResetError, BrokenPipeError):
            pass

    def log_message(self, format, *args):
        # The standard access log, and send_error's messages: DEBUG only.
        # Redact any capability that still arrives in a query string, so a
        # token can never be replayed from the log.
        message = re.sub(r"([?&]token=)[^&\s\"']+", r"\1<redacted>", format % args)
        log.debug(f"{self.address_string()} {message}")
