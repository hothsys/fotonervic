"""Selection-boundary tests for fotonervic #131.

Folder selection is separate from counting and grants no file reads.
Integrity consumes a server-issued selection bound to a checked file
identity. The deciding case is a restart with existing saved history:
register the saved folder without enumerating it, open one saved row,
and get the same integrity result from the checked handle.
"""

import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from backend import server
from backend.integrity import CheckCancelled, check_integrity, check_integrity_stream
from backend.selection import BusySelection, FileSelections, FolderSelections
from backend.server import AppServer, ScannerHandler


class SelectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = AppServer(("127.0.0.1", 0), ScannerHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        # A fresh process would start with no roots and no selections.
        server.SCANNED_ROOTS.clear()
        server._REVEAL_ROOT_ALIASES.clear()
        server._FOLDER_SELECTIONS = FolderSelections()
        server._FILE_SELECTIONS = FileSelections()
        self.addCleanup(server.SCANNED_ROOTS.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / "saved"
        self.other = base / "other"
        self.root.mkdir()
        self.other.mkdir()
        self.photo = self.root / "a.jpg"
        Image.new("RGB", (40, 40), color="red").save(self.photo, "JPEG")
        self.outside = self.other / "b.jpg"
        Image.new("RGB", (40, 40), color="blue").save(self.outside, "JPEG")

    def request(self, method, path, payload=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            hdrs = {"Host": f"localhost:{self.port}", **(headers or {})}
            body = json.dumps(payload).encode() if payload is not None else None
            if body is not None:
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def count_events(self, token):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "GET",
                f"/api/count?token={quote(token)}",
                headers={"Host": f"localhost:{self.port}"},
            )
            resp = conn.getresponse()
            events = []
            while True:
                line = resp.fp.readline().decode()
                if not line:
                    break
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
                    if events[-1].get("type") in ("complete", "error"):
                        break
            return resp.status, events
        finally:
            conn.close()

    def integrity_via_selection(self, path):
        status, body = self.request("POST", "/api/integrity-selection", {"path": str(path)})
        if status != 200:
            return status, json.loads(body)
        token = json.loads(body)["selection"]
        status, body = self.request(
            "GET", "/api/integrity", headers={"X-Fotonervic-Selection": token}
        )
        return status, json.loads(body)

    def test_restart_with_saved_history_same_integrity_result(self):
        expected = check_integrity(str(self.photo))
        # Restart: roots and selections are gone; saved history holds only
        # the folder and row pathnames. Registration must not enumerate.
        with (
            mock.patch("os.walk", side_effect=AssertionError("enumerated")),
            mock.patch("os.scandir", side_effect=AssertionError("enumerated")),
        ):
            status, _ = self.request("POST", "/api/register-root", {"dir": str(self.root)})
        self.assertEqual(status, 200)
        status, result = self.integrity_via_selection(self.photo)
        self.assertEqual(status, 200)
        self.assertEqual(result["path"], str(self.photo))
        self.assertEqual(result["integrity"], expected["integrity"])
        self.assertEqual(result["integrity_reason"], expected["integrity_reason"])

    def test_stored_pathname_alone_is_not_authorization(self):
        # No registration after restart: the saved pathname opens nothing.
        status, _ = self.integrity_via_selection(self.photo)
        self.assertEqual(status, 400)
        # And the integrity route accepts no caller path at all.
        status, _ = self.request("GET", f"/api/integrity?path={quote(str(self.photo))}")
        self.assertEqual(status, 400)

    def test_outside_and_symlinked_rows_fail_closed(self):
        self.request("POST", "/api/register-root", {"dir": str(self.root)})
        status, _ = self.integrity_via_selection(self.outside)
        self.assertEqual(status, 400)
        link = self.root / "link.jpg"
        os.symlink(self.outside, link)
        status, _ = self.integrity_via_selection(link)
        self.assertEqual(status, 400)

    def test_changed_file_fails_closed(self):
        self.request("POST", "/api/register-root", {"dir": str(self.root)})
        status, body = self.request("POST", "/api/integrity-selection", {"path": str(self.photo)})
        self.assertEqual(status, 200)
        token = json.loads(body)["selection"]
        Image.new("RGB", (41, 41), color="green").save(self.photo, "JPEG")
        status, _ = self.request("GET", "/api/integrity", headers={"X-Fotonervic-Selection": token})
        self.assertEqual(status, 400)

    def test_unsupported_format_fails_closed(self):
        self.request("POST", "/api/register-root", {"dir": str(self.root)})
        note = self.root / "a.txt"
        note.write_bytes(b"x" * 64)
        status, _ = self.integrity_via_selection(note)
        self.assertEqual(status, 422)

    def test_heic_raw_and_video_selections_are_checked(self):
        self.request("POST", "/api/register-root", {"dir": str(self.root)})
        # Minimal HEIF container: ftyp plus an empty meta box. Without a
        # HEIF decoder the result is unsupported, but the selection is
        # accepted and checked from the handle, never refused by format.
        heic = self.root / "a.heic"
        heic.write_bytes(
            (24).to_bytes(4, "big")
            + b"ftyp"
            + b"heic"
            + b"\0\0\0\0"
            + b"heic"
            + b"mif1"
            + (12).to_bytes(4, "big")
            + b"meta"
            + b"\0\0\0\0"
        )
        status, result = self.integrity_via_selection(heic)
        self.assertEqual(status, 200)
        self.assertIn(result["integrity"], ("ok", "unsupported", "corrupt"))
        # RAW goes through the worker from a duplicated handle.
        raw = self.root / "a.cr2"
        raw.write_bytes(b"x" * 64)
        status, result = self.integrity_via_selection(raw)
        self.assertEqual(status, 200)
        self.assertNotEqual(result["integrity"], "ok")
        # Video structure is walked by seeking, not by loading the file.
        video = self.root / "a.mp4"
        video.write_bytes(
            (16).to_bytes(4, "big")
            + b"ftyp"
            + b"isom"
            + b"\0\0\0\0"
            + (8).to_bytes(4, "big")
            + b"mdat"
            + (8).to_bytes(4, "big")
            + b"moov"
        )
        status, result = self.integrity_via_selection(video)
        self.assertEqual(status, 200)
        self.assertEqual(result["integrity"], "ok")

    def test_large_file_streams_without_snapshot_cap(self):
        self.request("POST", "/api/register-root", {"dir": str(self.root)})
        video = self.root / "big.mp4"
        size = 300 * 1024 * 1024
        with open(video, "wb") as f:
            f.write((16).to_bytes(4, "big") + b"ftyp" + b"isom" + b"\0\0\0\0")
            f.write((size - 24).to_bytes(4, "big") + b"mdat")
            f.seek(size - 8)
            f.write((8).to_bytes(4, "big") + b"moov")
        status, result = self.integrity_via_selection(video)
        self.assertEqual(status, 200)
        self.assertEqual(result["integrity"], "ok")

    def test_open_selection_never_blocks_and_claim_releases(self):
        selections = FileSelections()
        token = selections.issue(str(self.photo), [str(self.root)])
        # Merely opening the saved selection holds no handle: the file
        # can be renamed and renamed back.
        moved = self.root / "moved.jpg"
        os.rename(self.photo, moved)
        os.rename(moved, self.photo)
        # The rename was not blocked; identity binding still notices it
        # where the platform records it, so reissue before claiming.
        token = selections.issue(str(self.photo), [str(self.root)])
        with selections.claim(token) as claimed:
            self.assertIsNotNone(claimed)
            _path, fd, size, ext = claimed
            self.assertEqual(ext, ".jpg")
            self.assertGreater(size, 0)
            self.assertTrue(os.read(fd, 2))
        # After the active check the handle is released promptly, even
        # when the check is cancelled by an exception.
        token = selections.issue(str(self.photo), [str(self.root)])
        with self.assertRaises(RuntimeError), selections.claim(token):
            raise RuntimeError("cancelled")
        os.rename(self.photo, moved)
        os.rename(moved, self.photo)

    def test_raw_worker_cancel_releases_checked_file(self):
        # Actual cancel during a worker-backed RAW check: the dedicated
        # worker is terminated and the claim releases the handle, so
        # the file can be renamed at once (on Windows the active check
        # would otherwise block the rename).
        raw = self.root / "a.cr2"
        raw.write_bytes(b"x" * 4096)
        selections = FileSelections()
        token = selections.issue(str(raw), [str(self.root)])
        cancel = threading.Event()
        outcome = {}

        def run():
            try:
                with selections.claim(token) as claimed:
                    _path, fd, size, ext = claimed
                    outcome["result"] = check_integrity_stream(fd, size, ext, cancel)
            except CheckCancelled:
                outcome["cancelled"] = True

        worker = threading.Thread(target=run)
        worker.start()
        time.sleep(0.05)  # worker process is starting/decoding
        cancel.set()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertTrue(outcome.get("cancelled"))
        moved = self.root / "moved.cr2"
        os.rename(raw, moved)
        os.rename(moved, raw)

    def test_client_disconnect_cancels_check_and_releases(self):
        # User cancel end to end at the HTTP layer: aborting the
        # integrity request sets the cancel event the handler passes
        # to the check, and the claim is released promptly.
        self.request("POST", "/api/register-root", {"dir": str(self.root)})
        status, body = self.request("POST", "/api/integrity-selection", {"path": str(self.photo)})
        self.assertEqual(status, 200)
        token = json.loads(body)["selection"]
        started = threading.Event()
        released = threading.Event()

        def slow_check(fd, size, ext, cancel=None):
            started.set()
            cancel.wait(10)
            released.set()
            raise CheckCancelled

        with mock.patch.object(server, "check_integrity_stream", slow_check):
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            sock.sendall(
                (
                    "GET /api/integrity HTTP/1.1\r\n"
                    f"Host: localhost:{self.port}\r\n"
                    f"X-Fotonervic-Selection: {token}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            self.assertTrue(started.wait(10))
            sock.close()  # the user cancels: request aborted
            self.assertTrue(released.wait(10))
        moved = self.root / "moved.jpg"
        os.rename(self.photo, moved)
        os.rename(moved, self.photo)

    @unittest.skipUnless(sys.platform == "win32", "Windows sharing semantics")
    def test_windows_active_check_blocks_edit_but_open_selection_does_not(self):
        selections = FileSelections()
        token = selections.issue(str(self.photo), [str(self.root)])
        moved = self.root / "moved.jpg"
        os.rename(self.photo, moved)  # open selection: no block
        os.rename(moved, self.photo)
        with selections.claim(token):
            with self.assertRaises(OSError):
                os.rename(self.photo, moved)
            with self.assertRaises(OSError):
                os.unlink(self.photo)
        os.rename(self.photo, moved)  # released promptly
        os.rename(moved, self.photo)
        # A second active check on a busy file gets the clear busy error
        # only when sharing denies it; the same selection re-claimed
        # after release works.
        with selections.claim(token) as claimed:
            self.assertIsNotNone(claimed)

    @unittest.skipUnless(sys.platform == "win32", "Windows junction semantics")
    def test_windows_junction_escape_fails_closed(self):
        import subprocess

        outside_dir = self.other
        junction = self.root / "junction"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside_dir)],
            check=True,
            capture_output=True,
        )
        selections = FileSelections()
        with self.assertRaises((ValueError, BusySelection)):
            selections.issue(str(junction / "b.jpg"), [str(self.root)])

    def test_typed_folder_count_preserved_and_grants_no_reads(self):
        status, body = self.request("POST", "/api/select-folder", {"dir": str(self.root)})
        self.assertEqual(status, 200)
        token = json.loads(body)["selection"]
        status, events = self.count_events(token)
        self.assertEqual(status, 200)
        self.assertEqual(events[-1]["type"], "complete")
        self.assertEqual(events[-1]["photos"], 1)
        # Counting registered nothing: file reads stay refused.
        self.assertNotIn(str(self.root), server.SCANNED_ROOTS)
        status, _ = self.integrity_via_selection(self.photo)
        self.assertEqual(status, 400)

    def test_count_without_selection_and_bad_selection_refused(self):
        status, _ = self.request("GET", "/api/count")
        self.assertEqual(status, 400)
        status, _ = self.request("GET", "/api/count?token=nope")
        self.assertEqual(status, 400)
        status, body = self.request("POST", "/api/select-folder", {"dir": str(self.photo)})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["reason"], "not_dir")


if __name__ == "__main__":
    unittest.main()
