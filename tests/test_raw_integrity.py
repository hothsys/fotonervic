"""Tests for backend/integrity/raw.py: bad TIFF/RAW headers, fotonervic #50,
and what the rawpy decode is handed (#131).

The structural paths return before LibRaw runs, and the decode tests inject
a fake rawpy module, so the results do not depend on whether rawpy is
installed. All fixtures are generated in code (struct-built TIFF headers);
nothing from a real photo is checked in.

Run from the repo root: python3 -m unittest discover -s tests -v
"""

import io
import os
import struct
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.integrity import raw as raw_module
from backend.integrity.raw import _rawpy_source, check_raw, check_raw_stream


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


def _fake_rawpy(record):
    """A rawpy stand-in recording what imread was handed and the bytes
    readable through it, the way LibRaw would read a path or rawpy would
    read a file object whole."""
    module = types.ModuleType("rawpy")

    class _Raw:
        raw_image = object()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def imread(source):
        record["source"] = source
        if isinstance(source, str):
            with open(source, "rb") as fh:
                record["data"] = fh.read()
        else:
            record["data"] = source.read()
        return _Raw()

    module.imread = imread
    return module


class TestRawpySource(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    @unittest.skipUnless(
        os.name == "posix" and os.path.isdir("/dev/fd"),
        "descriptor-bound /dev/fd path is POSIX only",
    )
    def test_posix_hands_rawpy_dev_fd_of_checked_file(self):
        """imread gets /dev/fd/<fd>, not the file object (which rawpy would
        buffer whole), and the bytes through it are the checked file's even
        after the original pathname is replaced with another file."""
        checked = b"checked-raw-bytes"
        path = Path(self.tmp.name) / "photo.cr2"
        path.write_bytes(checked)
        record = {}
        with open(path, "rb") as f:
            replacement = Path(self.tmp.name) / "replacement.cr2"
            replacement.write_bytes(b"replacement-bytes-that-must-not-be-read")
            os.replace(replacement, path)
            with mock.patch.dict(sys.modules, {"rawpy": _fake_rawpy(record)}):
                result = check_raw_stream(f, len(checked), ".cr2")
            self.assertEqual(record["source"], f"/dev/fd/{f.fileno()}")
        self.assertEqual(result, ("ok", None))
        self.assertEqual(record["data"], checked)

    def test_in_memory_stream_falls_back_to_file_object(self):
        """No real descriptor: the documented buffered fallback hands rawpy
        the stream itself, still the checked bytes and no pathname."""
        data = b"in-memory-raw-bytes"
        stream = io.BytesIO(data)
        record = {}
        with mock.patch.dict(sys.modules, {"rawpy": _fake_rawpy(record)}):
            result = check_raw_stream(stream, len(data), ".cr2")
        self.assertEqual(result, ("ok", None))
        self.assertIs(record["source"], stream)
        self.assertEqual(record["data"], data)

    def test_unopenable_dev_fd_falls_back_to_file_object(self):
        path = Path(self.tmp.name) / "photo.cr2"
        path.write_bytes(b"checked-raw-bytes")
        with (
            open(path, "rb") as f,
            mock.patch.object(raw_module.os, "open", side_effect=OSError("no /dev/fd")),
        ):
            self.assertIs(_rawpy_source(f), f)


if __name__ == "__main__":
    unittest.main()
