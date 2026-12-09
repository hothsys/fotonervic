"""Regression tests for fotonervic #55.

_handle_repair_jpeg must reset ImageFile.LOAD_TRUNCATED_IMAGES on every
path. Before the fix it reset only on the success path, so a decode
failure (or a failed re-encode) left the process-wide flag on and later
scans reported truncated JPEGs as ok until restart.

Stdlib unittest only, so the tests run with no new dependency.
Run from the repo root: python3 -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image, ImageFile

from backend import server
from backend.server import ScannerHandler


def _make_handler(filepath):
    handler = ScannerHandler.__new__(ScannerHandler)
    handler._read_json_body = lambda: {"filepath": filepath}
    handler.sent_json = []
    handler.sent_file = []
    handler._send_json = lambda data, status=200: handler.sent_json.append((status, data))
    handler._send_file = lambda data, mimetype, filename: handler.sent_file.append(
        (data, mimetype, filename)
    )
    return handler


def _valid_jpeg(path):
    Image.new("RGB", (8, 8), color="red").save(path, "JPEG")


class TestRepairJpegFlagReset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        server.SCANNED_ROOTS.clear()
        self.addCleanup(server.SCANNED_ROOTS.clear)
        server._register_root(self.tmp.name)
        ImageFile.LOAD_TRUNCATED_IMAGES = False

    def tearDown(self):
        ImageFile.LOAD_TRUNCATED_IMAGES = False

    def test_decode_failure_resets_flag(self):
        bad = Path(self.tmp.name) / "bad.jpg"
        bad.write_bytes(b"not a jpeg at all")
        handler = _make_handler(str(bad))
        handler._handle_repair_jpeg()
        self.assertEqual(handler.sent_json[0][0], 422)
        self.assertFalse(ImageFile.LOAD_TRUNCATED_IMAGES)

    def test_failed_save_resets_flag(self):
        good = Path(self.tmp.name) / "good.jpg"
        _valid_jpeg(good)
        handler = _make_handler(str(good))
        with (
            mock.patch.object(Image.Image, "save", side_effect=OSError("boom")),
            self.assertRaises(OSError),
        ):
            handler._handle_repair_jpeg()
        self.assertFalse(ImageFile.LOAD_TRUNCATED_IMAGES)

    def test_success_resets_flag(self):
        good = Path(self.tmp.name) / "good.jpg"
        _valid_jpeg(good)
        handler = _make_handler(str(good))
        handler._handle_repair_jpeg()
        self.assertEqual(len(handler.sent_file), 1)
        self.assertFalse(ImageFile.LOAD_TRUNCATED_IMAGES)


if __name__ == "__main__":
    unittest.main()
