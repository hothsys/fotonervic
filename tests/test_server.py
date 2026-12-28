"""Handler tests for fotonervic #79: the HTTP routes were only exercised by hand.

#50 covered the backend parsers; the #51, #54, #78 and #84 fixes each landed
their own regression tests (Host/Origin guard, Content-Length validation,
unexpected handler errors, scanned-folder guard). This file covers the rest of
the route surface: a malformed JSON body, every POST route's input validation,
the GET routes' error paths, the repair and salvage endpoints end to end, and
a real scan and count over SSE.

All fixtures are generated in code. Stdlib unittest only.
Run from the repo root: python3 -m unittest discover -s tests -v
"""

import http.client
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from backend import server
from backend.server import AppServer, ScannerHandler


def _valid_jpeg(path, size=(200, 200)):
    Image.new("RGB", size, color="red").save(path, "JPEG")
    return path


class ServerTestCase(unittest.TestCase):
    """One in-process server per test class, driven with http.client."""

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

    def request(self, method, path, payload=None, raw_body=None):
        """One request, answered as (status, headers, body). payload is sent as
        JSON; raw_body goes out verbatim (for malformed-body tests)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {"Host": f"localhost:{self.port}"}
            if raw_body is not None:
                headers["Content-Type"] = "application/json"
                body = raw_body
            else:
                body = json.dumps(payload).encode() if payload is not None else None
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def make_scanned_root(self):
        """A temp folder registered as scanned, cleaned up with the test."""
        server.SCANNED_ROOTS.clear()
        self.addCleanup(server.SCANNED_ROOTS.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve() / "scanned"
        root.mkdir()
        status, _, _ = self.request("POST", "/api/register-root", {"dir": str(root)})
        self.assertEqual(status, 200)
        return root


class MalformedJsonBodyTest(ServerTestCase):
    def test_malformed_json_reads_as_an_empty_body(self):
        # _read_json_body cannot parse it and returns {}, so the route answers
        # its missing-input response instead of hanging or 500ing.
        status, _, body = self.request("POST", "/api/reveal", raw_body=b"this is not json")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "Path not found"})

    def test_malformed_json_on_repair_route(self):
        status, _, body = self.request("POST", "/api/repair-jpeg", raw_body=b"{not json")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "File not found"})

    def test_malformed_json_on_register_root(self):
        status, _, body = self.request("POST", "/api/register-root", raw_body=b"[1, 2")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "Not an existing directory"})


class PostRouteValidationTest(ServerTestCase):
    def setUp(self):
        self.root = self.make_scanned_root()
        self.png = self.root / "real.png"
        Image.new("RGB", (20, 20), color="blue").save(self.png, "PNG")
        self.garbage_jpg = self.root / "garbage.jpg"
        self.garbage_jpg.write_bytes(b"not a jpeg at all " * 100)
        self.tiny_jpg = self.root / "tiny.jpg"
        self.tiny_jpg.write_bytes(b"\x01" * 100)
        self.photo = _valid_jpeg(self.root / "photo.jpg")

    def test_reveal_requires_an_existing_path(self):
        status, _, body = self.request("POST", "/api/reveal", {})
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "Path not found"})

    def test_reveal_opens_the_file_manager(self):
        with mock.patch("backend.server.subprocess.Popen") as popen:
            status, _, body = self.request("POST", "/api/reveal", {"path": str(self.photo)})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})
        popen.assert_called_once()

    def test_extract_preview_requires_a_filepath(self):
        status, _, body = self.request("POST", "/api/extract-preview", {})
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "File not found"})

    def test_extract_preview_rejects_a_non_raw_file(self):
        status, _, body = self.request("POST", "/api/extract-preview", {"filepath": str(self.png)})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "Not a RAW file"})

    def test_repair_jpeg_requires_a_filepath(self):
        status, _, body = self.request("POST", "/api/repair-jpeg", {})
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "File not found"})

    def test_repair_jpeg_rejects_a_non_jpeg_file(self):
        status, _, body = self.request("POST", "/api/repair-jpeg", {"filepath": str(self.png)})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "Not a JPEG file"})

    def test_repair_jpeg_reports_an_undecodable_file(self):
        status, _, body = self.request(
            "POST", "/api/repair-jpeg", {"filepath": str(self.garbage_jpg)}
        )
        self.assertEqual(status, 422)
        self.assertIn("Cannot decode image for repair", json.loads(body)["error"])

    def test_salvage_image_requires_a_filepath(self):
        status, _, body = self.request("POST", "/api/salvage-image", {})
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "File not found"})

    def test_salvage_image_rejects_a_non_jpeg_file(self):
        status, _, body = self.request("POST", "/api/salvage-image", {"filepath": str(self.png)})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "Not a JPEG file"})

    def test_salvage_image_reports_a_file_it_cannot_salvage(self):
        status, _, body = self.request(
            "POST", "/api/salvage-image", {"filepath": str(self.tiny_jpg)}
        )
        self.assertEqual(status, 422)
        self.assertIn("too small", json.loads(body)["error"])

    def test_cancel_routes_answer_ok(self):
        for route in ("/api/cancel", "/api/exif-cancel", "/api/blur-cancel"):
            with self.subTest(route=route):
                status, _, body = self.request("POST", route, {})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), {"ok": True})

    def test_unknown_post_route_is_404(self):
        status, _, _ = self.request("POST", "/api/no-such-route", {})
        self.assertEqual(status, 404)

    def test_clear_cache_answers_and_tells_the_browser_to_drop_its_cache(self):
        status, headers, body = self.request("POST", "/api/clear-cache", {})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Clear-Site-Data"), '"cache"')
        self.assertTrue(json.loads(body)["ok"])


class GetRouteValidationTest(ServerTestCase):
    def test_the_scan_routes_require_a_dir(self):
        for route in ("/api/scan", "/api/exif-scan", "/api/count", "/api/blur-scan"):
            with self.subTest(route=route):
                status, _, body = self.request("GET", route)
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body), {"error": "No directory specified"})

    def test_mount_status_requires_a_path(self):
        status, _, body = self.request("GET", "/api/mount-status")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "No path specified"})

    def test_thumbnail_and_preview_require_a_path(self):
        for route in ("/api/thumbnail", "/api/preview"):
            with self.subTest(route=route):
                status, _, _ = self.request("GET", route)
                self.assertEqual(status, 404)

    def test_integrity_reports_a_missing_file(self):
        root = self.make_scanned_root()
        status, _, body = self.request(
            "POST", "/api/integrity-selection", {"path": str(root / "gone.jpg")}
        )
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "File not found"})

    def test_libs_reports_pillow(self):
        status, _, body = self.request("GET", "/api/libs")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["pillow"])

    def test_export_answers_a_csv(self):
        status, headers, body = self.request("GET", "/api/export")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers.get("Content-Type", ""))
        self.assertTrue(body.decode().startswith("\ufeffStatus,"))


class RepairAndSalvageEndpointTest(ServerTestCase):
    def setUp(self):
        self.root = self.make_scanned_root()
        good = _valid_jpeg(self.root / "good.jpg", size=(600, 600))
        data = good.read_bytes()
        self.cut = self.root / "cut.jpg"
        self.cut.write_bytes(data[: int(len(data) * 0.6)])  # truncated mid scan data
        self.damaged = self.root / "damaged.jpg"
        self.damaged.write_bytes(b"\x00" * 256 + data)  # zeroed SOI, own tables survive

    def test_repair_jpeg_returns_a_clean_jpeg(self):
        status, headers, body = self.request(
            "POST", "/api/repair-jpeg", {"filepath": str(self.cut)}
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(headers.get("X-Filename"), "cut_repaired.jpg")
        repaired = Image.open(io.BytesIO(body))  # strict decode: no truncated flag
        repaired.load()
        self.assertEqual(repaired.size, (600, 600))

    def test_salvage_image_returns_a_decodable_jpeg(self):
        status, headers, body = self.request(
            "POST", "/api/salvage-image", {"filepath": str(self.damaged)}
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(headers.get("X-Filename"), "damaged_salvaged.jpg")
        salvaged = Image.open(io.BytesIO(body))
        salvaged.load()
        self.assertEqual(salvaged.size, (600, 600))


class DownloadNameHeaderTest(ServerTestCase):
    def test_quoted_and_non_ascii_names_are_encoded(self):
        root = self.make_scanned_root()
        name = 'été "a"\r\nX-Bad: 1.jpg'
        try:
            good = _valid_jpeg(root / name, size=(600, 600))
        except OSError:
            self.skipTest("this filesystem cannot hold the name")
        good.write_bytes(good.read_bytes()[: int(good.stat().st_size * 0.6)])
        status, headers, _ = self.request("POST", "/api/repair-jpeg", {"filepath": str(good)})
        self.assertEqual(status, 200)
        self.assertIsNone(headers.get("X-Bad"))
        real = 'été "a"\r\nX-Bad: 1_repaired.jpg'
        self.assertEqual(unquote(headers.get("X-Filename")), real)
        disposition = headers.get("Content-Disposition")
        self.assertIn('filename="_t_ _a___X-Bad: 1_repaired.jpg"', disposition)
        self.assertEqual(unquote(disposition.split("filename*=UTF-8''")[1]), real)


class ScanStreamTest(ServerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _valid_jpeg(self.root / "a.jpg")

    def stream_events(self, path):
        """Read an event stream until its terminal event, as an EventSource
        would: the server keeps the connection open after the last event."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path, headers={"Host": f"localhost:{self.port}"})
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
            return resp.status, dict(resp.getheaders()), events
        finally:
            conn.close()

    def test_a_scan_streams_to_completion(self):
        status, headers, events = self.stream_events(f"/api/scan?dir={quote(str(self.root))}")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/event-stream")
        types = [e["type"] for e in events]
        self.assertEqual(types[0], "status")
        self.assertIn("total", types)
        self.assertEqual(events[types.index("total")]["total"], 1)
        self.assertEqual(types[-1], "complete")
        self.assertEqual(events[-1]["scanned"], 1)
        self.assertEqual(events[-1]["issues"], 0)

    def test_a_count_streams_to_completion(self):
        status, _, body = self.request("POST", "/api/select-folder", {"dir": str(self.root)})
        self.assertEqual(status, 200)
        token = json.loads(body)["selection"]
        status, _, events = self.stream_events(f"/api/count?token={quote(token)}")
        self.assertEqual(status, 200)
        self.assertEqual(events[-1]["type"], "complete")
        self.assertEqual(events[-1]["photos"], 1)


if __name__ == "__main__":
    unittest.main()
