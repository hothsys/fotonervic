"""Regression tests for fotonervic #78: an unexpected handler error gets an answer.

do_GET and do_POST used to catch only connection errors, so any other exception
dropped the connection with no response. Before the headers are out the client now
gets a 500 JSON error. On an event stream it gets one error event.

Stdlib unittest only. Run from the repo root: python3 -m unittest discover -s tests -v
"""

import http.client
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.server import AppServer, ScannerHandler


class HandlerErrorTest(unittest.TestCase):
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

    def request(self, method, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                method,
                path,
                body=b"{}" if method == "POST" else None,
                headers={"Host": f"localhost:{self.port}"},
            )
            resp = conn.getresponse()
            return resp.status, resp.getheader("Content-Type"), resp.read()
        finally:
            conn.close()

    def test_get_handler_error_is_a_500_json_error(self):
        with mock.patch.object(ScannerHandler, "_handle_count", side_effect=RuntimeError("boom")):
            status, ctype, body = self.request("GET", "/api/count")
        self.assertEqual(status, 500)
        self.assertEqual(ctype, "application/json")
        self.assertEqual(json.loads(body), {"error": "Internal server error"})

    def test_post_handler_error_is_a_500_json_error(self):
        with mock.patch.object(ScannerHandler, "_handle_reveal", side_effect=OSError("boom")):
            status, _, body = self.request("POST", "/api/reveal")
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {"error": "Internal server error"})

    def test_error_text_does_not_reach_the_client(self):
        with mock.patch.object(ScannerHandler, "_handle_count", side_effect=RuntimeError("secret")):
            _, _, body = self.request("GET", "/api/count")
        self.assertNotIn(b"secret", body)

    def test_error_after_stream_headers_is_one_error_event(self):
        def failing_scan(root_dir, cancel):
            yield {"type": "total", "total": 1}
            raise RuntimeError("boom")

        with mock.patch("backend.server.scan_directory_gen", failing_scan):
            status, ctype, body = self.request("GET", "/api/scan?dir=/tmp")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "text/event-stream")
        events = [
            json.loads(line[6:]) for line in body.decode().splitlines() if line.startswith("data: ")
        ]
        self.assertEqual([e["type"] for e in events], ["total", "error"])

    def test_server_still_answers_after_an_error(self):
        with mock.patch.object(ScannerHandler, "_handle_count", side_effect=RuntimeError("boom")):
            self.request("GET", "/api/count")
        status, _, _ = self.request("GET", "/api/libs")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
