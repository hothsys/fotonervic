"""Selection-boundary tests for fotonervic #131.

Folder selection is separate from counting and grants no file reads.
Integrity consumes a server-issued selection bound to a checked file
identity. The deciding case is a restart with existing saved history:
register the saved folder without enumerating it, open one saved row,
and get the same integrity result from the checked snapshot.
"""

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from backend import server
from backend.integrity import check_integrity
from backend.selection import FileSelections, FolderSelections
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
        raw = self.root / "a.cr2"
        raw.write_bytes(b"x" * 64)
        status, _ = self.integrity_via_selection(raw)
        self.assertEqual(status, 422)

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
