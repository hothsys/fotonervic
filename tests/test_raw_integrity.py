"""Tests for backend/integrity/raw.py: bad TIFF/RAW headers, fotonervic #50.

Only the structural paths are covered here: those return before LibRaw
runs, so the results do not depend on whether rawpy is installed. All
fixtures are generated in code (struct-built TIFF headers); nothing from a
real photo is checked in.

Run from the repo root: python3 -m unittest discover -s tests -v
"""

import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.integrity.raw import check_raw


def _entry(endian, tag, dtype, count, value):
    body = struct.pack(f"{endian}HHI", tag, dtype, count)
    if dtype == 3:
        return body + struct.pack(f"{endian}H", value) + b"\x00\x00"
    return body + struct.pack(f"{endian}I", value)


def _ifd(endian, entries, next_offset=0):
    out = struct.pack(f"{endian}H", len(entries))
    out += b"".join(entries)
    out += struct.pack(f"{endian}I", next_offset)
    return out


def _tiff(entries, endian="<", magic=42, first_ifd=8, extra=b""):
    bo = b"II" if endian == "<" else b"MM"
    header = bo + struct.pack(f"{endian}H", magic) + struct.pack(f"{endian}I", first_ifd)
    return header + _ifd(endian, entries) + extra


class TestCheckRaw(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write(self, name, data):
        path = Path(self.tmp.name) / name
        path.write_bytes(data)
        return str(path)

    def test_empty_file(self):
        path = self._write("empty.nef", b"")
        self.assertEqual(check_raw(path), ("empty", "File is empty (0 bytes)"))

    def test_tiny_file_with_no_header(self):
        path = self._write("tiny.nef", b"garbage")
        status, reason = check_raw(path)
        self.assertEqual(status, "corrupt")
        self.assertIn("too small", reason)
        self.assertIn("NEF", reason)

    def test_large_file_with_no_header(self):
        path = self._write("big.nef", b"X" * 200)
        status, reason = check_raw(path)
        self.assertEqual(status, "corrupt")
        self.assertIn("No valid TIFF/RAW header", reason)

    def test_arw_names_the_format(self):
        path = self._write("big.arw", b"X" * 200)
        status, reason = check_raw(path)
        self.assertEqual(status, "corrupt")
        self.assertIn("No valid TIFF/RAW header", reason)

    def test_exif_only_nef(self):
        """Valid TIFF structure with EXIF but no image data references."""
        path = self._write("exif.nef", _tiff([_entry("<", 0x8769, 4, 1, 0)]))
        status, reason = check_raw(path)
        self.assertEqual(status, "exif_only")
        self.assertIn("EXIF/camera metadata", reason)
        self.assertIn("no image data references", reason)

    def test_exif_only_arw(self):
        path = self._write("exif.arw", _tiff([_entry("<", 0x8769, 4, 1, 0)]))
        status, reason = check_raw(path)
        self.assertEqual(status, "exif_only")
        self.assertIn("ARW", reason)

    def test_strip_data_past_eof_is_partial(self):
        """Strip offsets point past the end of the file: truncated."""
        entries = [
            _entry("<", 0x0111, 4, 1, 100000),
            _entry("<", 0x0117, 4, 1, 5000),
        ]
        path = self._write("trunc.nef", _tiff(entries))
        status, reason = check_raw(path)
        self.assertEqual(status, "partial")
        self.assertIn("truncated", reason)

    def test_bad_magic_is_corrupt(self):
        path = self._write("magic.nef", _tiff([], magic=43, extra=b"X" * 200))
        status, reason = check_raw(path)
        self.assertEqual(status, "corrupt")
        self.assertIn("No valid TIFF/RAW header", reason)

    def test_missing_file_is_error(self):
        status, reason = check_raw(str(Path(self.tmp.name) / "nope.nef"))
        self.assertEqual(status, "error")
        self.assertIn("Unexpected error", reason)


if __name__ == "__main__":
    unittest.main()
