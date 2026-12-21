"""Regression tests for fotonervic #54: Content-Length validation in _read_json_body.

A malformed Content-Length used to raise ValueError outside the try block,
which do_POST does not catch, so the request was dropped with no response.
There was also no cap on body size.

Stdlib unittest only. Run from the repo root: python3 -m unittest discover -s tests -v
"""

import http.client
import json
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.server import MAX_JSON_BODY, AppServer, ScannerHandler


class ContentLengthTest(unittest.TestCase):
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

    def raw_post(self, path, content_length=None, body=None):
        """POST with an exact Content-Length header (or none), returning the
        (response, connection) so the caller can check what happened next."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", path)
        conn.putheader("Host", f"localhost:{self.port}")
        if content_length is not None:
            conn.putheader("Content-Length", content_length)
        conn.endheaders()
        if body is not None:
            conn.send(body)
        return conn.getresponse(), conn

    def test_malformed_content_length_is_400(self):
        resp, conn = self.raw_post("/api/reveal", "abc", b"{}")
        try:
            self.assertEqual(resp.status, 400)
        finally:
            conn.close()

    def test_negative_content_length_is_400(self):
        resp, conn = self.raw_post("/api/reveal", "-1", b"{}")
        try:
            self.assertEqual(resp.status, 400)
        finally:
            conn.close()

    def test_oversized_claim_is_413(self):
        # Only the headers go out, no body: the 413 must come back promptly,
        # which proves the server did not wait to read the claimed 1 MB + 1.
        resp, conn = self.raw_post("/api/reveal", str(MAX_JSON_BODY + 1))
        try:
            self.assertEqual(resp.status, 413)
            resp.read()
        finally:
            conn.close()

    def test_normal_body_is_read(self):
        # A valid body parses: /api/reveal answers 404 when no path is supplied,
        # not the 400 for a malformed body or a path outside the scanned folders.
        body = json.dumps({"path": ""}).encode()
        resp, conn = self.raw_post("/api/reveal", str(len(body)), body)
        try:
            self.assertEqual(resp.status, 404)
        finally:
            conn.close()

    def test_post_with_no_body_is_allowed(self):
        # No Content-Length header reads as 0, not a 400: the empty body
        # parses to {} and /api/reveal answers 404 for the missing path.
        resp, conn = self.raw_post("/api/reveal")
        try:
            self.assertEqual(resp.status, 404)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
