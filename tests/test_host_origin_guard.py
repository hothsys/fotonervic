"""Regression tests for fotonervic #51: the server refuses a foreign Host or Origin.

A hostile page open in the same browser can reach a localhost server by DNS
rebinding (a foreign Host) or by a cross-site POST (a foreign Origin). The
allowlist is built from the port the server is bound to.

Stdlib unittest only. Run from the repo root: python3 -m unittest discover -s tests -v
"""

import http.client
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.server import AppServer, ScannerHandler


class HostOriginGuardTest(unittest.TestCase):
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

    def request(self, method, path, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            hdrs["Host"] = host if host is not None else f"localhost:{self.port}"
            conn.request(method, path, body=b"{}" if method == "POST" else None, headers=hdrs)
            return conn.getresponse().status
        finally:
            conn.close()

    def test_foreign_host_on_get_is_403(self):
        self.assertEqual(self.request("GET", "/api/libs", host="evil.example"), 403)

    def test_foreign_host_with_the_right_port_is_403(self):
        self.assertEqual(self.request("GET", "/", host=f"evil.example:{self.port}"), 403)

    def test_foreign_host_on_a_static_file_is_403(self):
        self.assertEqual(self.request("GET", "/index.html", host="evil.example"), 403)

    def test_host_without_the_port_is_403(self):
        self.assertEqual(self.request("GET", "/", host="localhost"), 403)

    def test_foreign_origin_on_post_is_403(self):
        status = self.request("POST", "/api/clear-cache", {"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_null_origin_on_post_is_403(self):
        self.assertEqual(self.request("POST", "/api/cancel", {"Origin": "null"}), 403)

    def test_origin_with_another_port_on_post_is_403(self):
        origin = f"http://localhost:{self.port + 1}"
        self.assertEqual(self.request("POST", "/api/cancel", {"Origin": origin}), 403)

    def test_all_three_local_spellings_are_allowed(self):
        for name in ("localhost", "127.0.0.1", "[::1]"):
            host = f"{name}:{self.port}"
            self.assertEqual(self.request("GET", "/", host=host), 200, host)
            origin = {"Origin": f"http://{host}"}
            self.assertEqual(self.request("POST", "/api/cancel", origin, host=host), 200, host)

    def test_own_page_origin_on_post_is_allowed(self):
        origin = {"Origin": f"http://localhost:{self.port}"}
        self.assertEqual(self.request("POST", "/api/cancel", origin), 200)

    def test_post_without_origin_is_allowed(self):
        self.assertEqual(self.request("POST", "/api/cancel"), 200)

    def test_foreign_origin_on_get_is_not_checked(self):
        # Browsers send Origin on cross-origin fetches, but a GET changes nothing
        # and the Host check already covers rebinding.
        self.assertEqual(self.request("GET", "/", {"Origin": "http://evil.example"}), 200)

    def test_host_check_is_case_insensitive(self):
        self.assertEqual(self.request("GET", "/", host=f"LOCALHOST:{self.port}"), 200)


if __name__ == "__main__":
    unittest.main()
