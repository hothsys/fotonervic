"""Tests for backend/integrity/jpeg.py: truncated and header-only JPEGs,
fotonervic #50.

All fixtures are generated in code (Pillow-built JPEGs cut or stripped at
chosen points); nothing from a real photo is checked in.

Run from the repo root: python3 -m unittest discover -s tests -v
"""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from backend.integrity import check_integrity
from backend.integrity.jpeg import check_jpeg
from backend.pilflag import truncated_images_allowed


def _valid_jpeg(path, size=(200, 200), with_exif=False):
    img = Image.new("RGB", size, color="red")
    if with_exif:
        exif = Image.Exif()
        exif[271] = "Canon"
        exif[272] = "EOS R5"
        img.save(path, "JPEG", exif=exif)
    else:
        img.save(path, "JPEG")
    return path


class TestCheckJpeg(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write(self, name, data):
        path = Path(self.tmp.name) / name
        path.write_bytes(data)
        return str(path)

    def test_valid_jpeg_is_ok(self):
        path = _valid_jpeg(Path(self.tmp.name) / "good.jpg")
        status, reason = check_jpeg(str(path))
        self.assertEqual(status, "ok")
        self.assertIsNone(reason)

    def test_empty_file(self):
        path = self._write("empty.jpg", b"")
        self.assertEqual(check_jpeg(path)[0], "empty")

    def test_file_too_small(self):
        path = self._write("tiny.jpg", b"\xff\xd8")
        status, reason = check_jpeg(path)
        self.assertEqual(status, "corrupt")
        self.assertIn("too small", reason)

    def test_missing_soi_marker(self):
        path = self._write("notjpeg.jpg", b"this is not a jpeg file at all")
        status, reason = check_jpeg(path)
        self.assertEqual(status, "corrupt")
        self.assertIn("SOI", reason)

    def test_truncated_after_sos_is_partial(self):
        """Cut inside the scan data: SOS is present, the decode fails."""
        good = _valid_jpeg(Path(self.tmp.name) / "good.jpg")
        data = good.read_bytes()
        self.assertIn(b"\xff\xda", data)  # SOS present in the source file
        for fraction in (0.95, 0.75):
            cut = self._write(f"cut{int(fraction * 100)}.jpg", data[: int(len(data) * fraction)])
            status, reason = check_jpeg(cut)
            self.assertEqual(status, "partial")
            self.assertIn("truncated", reason.lower())

    def test_cut_before_sos_is_partial(self):
        """Cut before the SOS marker: a bare header, no scan data."""
        good = _valid_jpeg(Path(self.tmp.name) / "good.jpg")
        data = good.read_bytes()
        sos = data.find(b"\xff\xda")
        cut = self._write("nosos.jpg", data[:sos])
        status, reason = check_jpeg(cut)
        self.assertEqual(status, "partial")
        self.assertIn("SOS", reason)

    def test_header_only_is_partial(self):
        """SOI plus a JFIF APP0 segment and EOI, no SOS at all."""
        path = self._write(
            "hdr.jpg",
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9",
        )
        status, reason = check_jpeg(path)
        self.assertEqual(status, "partial")
        self.assertIn("SOS", reason)

    def test_exif_without_scan_data_is_exif_only(self):
        """EXIF APP1 present but the file ends before SOS."""
        good = _valid_jpeg(Path(self.tmp.name) / "ex.jpg", with_exif=True)
        data = good.read_bytes()
        self.assertIn(b"Exif\x00\x00", data)
        sos = data.find(b"\xff\xda")
        cut = self._write("exonly.jpg", data[:sos])
        status, _reason = check_jpeg(cut)
        self.assertEqual(status, "exif_only")

    def test_dispatcher_routes_jpeg(self):
        good = _valid_jpeg(Path(self.tmp.name) / "good.jpg")
        result = check_integrity(str(good))
        self.assertEqual(result, {"integrity": "ok", "integrity_reason": None})
        bad = self._write("bad.jpg", b"not a jpeg")
        self.assertEqual(check_integrity(bad)["integrity"], "corrupt")


class TestConcurrentFlag(unittest.TestCase):
    """#80: a strict check must never run while another thread holds
    LOAD_TRUNCATED_IMAGES True (process-wide flag)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_check_jpeg_blocks_until_flag_holder_releases(self):
        good = _valid_jpeg(Path(self.tmp.name) / "good.jpg")
        data = good.read_bytes()
        cut = Path(self.tmp.name) / "cut.jpg"
        cut.write_bytes(data[: int(len(data) * 0.75)])  # SOS present, decode fails

        results = []

        def run_check():
            results.append(check_jpeg(str(cut))[0])

        # Hold the lock with the flag True, as a preview or repair decode does.
        # The checker must wait for release; a non-locking checker would read
        # the flag True and wrongly report "ok".
        with truncated_images_allowed():
            t = threading.Thread(target=run_check)
            t.start()
            time.sleep(0.5)
            self.assertTrue(t.is_alive(), "check_jpeg did not wait for the flag holder")
            self.assertEqual(results, [])
        t.join(timeout=10)
        self.assertEqual(results, ["partial"])


if __name__ == "__main__":
    unittest.main()
