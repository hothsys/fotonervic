"""Tests for backend/tiff.py: TIFF structure parsing and embedded preview
lookup, fotonervic #50.

All fixtures are generated in code (struct-built TIFF headers, Pillow-built
JPEGs); nothing from a real photo is checked in. The parser only reads
structure, never image data, so most cases are small hand-built files.

Run from the repo root: python3 -m unittest discover -s tests -v
"""

import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from backend.tiff import (
    _find_best_embedded_preview_stream,
    _has_usable_preview,
    _parse_tiff_structure,
)

# TIFF tag IDs used by the fixtures (mirrors backend/tiff.py)
_TAG_IMAGE_WIDTH = 0x0100
_TAG_IMAGE_LENGTH = 0x0101
_TAG_COMPRESSION = 0x0103
_TAG_STRIP_OFFSETS = 0x0111
_TAG_STRIP_BYTE_COUNTS = 0x0117
_TAG_JPEG_IF_OFFSET = 0x0201
_TAG_JPEG_IF_LENGTH = 0x0202
_TAG_SUB_IFDS = 0x014A
_TAG_EXIF_IFD = 0x8769
_TAG_MAKERNOTE = 0x927C


def _entry(endian, tag, dtype, count, value):
    """One 12-byte IFD entry with an inline value (count 1, fits in 4 bytes)."""
    body = struct.pack(f"{endian}HHI", tag, dtype, count)
    if dtype == 3:  # SHORT: value in the first two bytes of the field
        return body + struct.pack(f"{endian}H", value) + b"\x00\x00"
    return body + struct.pack(f"{endian}I", value)


def _ifd(endian, entries, next_offset=0):
    """IFD bytes: entry count, entries, next-IFD offset."""
    out = struct.pack(f"{endian}H", len(entries))
    out += b"".join(entries)
    out += struct.pack(f"{endian}I", next_offset)
    return out


def _tiff(endian="<", magic=42, first_ifd=8, body=b""):
    """Minimal TIFF: 8-byte header plus body (usually one IFD)."""
    bo = b"II" if endian == "<" else b"MM"
    return bo + struct.pack(f"{endian}H", magic) + struct.pack(f"{endian}I", first_ifd) + body


def _jpeg_bytes(path, size=(64, 48)):
    Image.new("RGB", size, color="red").save(path, "JPEG")
    return path.read_bytes()


class TestParseTiffStructure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write(self, name, data):
        path = Path(self.tmp.name) / name
        path.write_bytes(data)
        return str(path)

    def test_valid_little_endian_header(self):
        path = self._write("le.tif", _tiff(body=_ifd("<", [])))
        result = _parse_tiff_structure(path)
        self.assertTrue(result["valid_header"])
        self.assertEqual(result["byte_order"], "II")
        self.assertEqual(result["ifd_count"], 1)
        self.assertIsNone(result["error"])

    def test_valid_big_endian_header(self):
        path = self._write("be.tif", _tiff(endian=">", body=_ifd(">", [])))
        result = _parse_tiff_structure(path)
        self.assertTrue(result["valid_header"])
        self.assertEqual(result["byte_order"], "MM")

    def test_bad_byte_order(self):
        path = self._write("bad.tif", b"ZZ" + b"\x00" * 20)
        result = _parse_tiff_structure(path)
        self.assertFalse(result["valid_header"])
        self.assertIn("Invalid byte order", result["error"])

    def test_bad_magic(self):
        path = self._write("magic.tif", _tiff(magic=43, body=_ifd("<", [])))
        result = _parse_tiff_structure(path)
        self.assertFalse(result["valid_header"])
        self.assertIn("Invalid TIFF magic number: 43", result["error"])

    def test_file_too_small(self):
        path = self._write("tiny.tif", b"II*\x00")
        result = _parse_tiff_structure(path)
        self.assertFalse(result["valid_header"])
        self.assertEqual(result["error"], "File too small for TIFF header")

    def test_missing_file(self):
        result = _parse_tiff_structure(str(Path(self.tmp.name) / "nope.tif"))
        self.assertFalse(result["valid_header"])
        self.assertIsNotNone(result["error"])

    def test_ifd_offset_past_eof(self):
        path = self._write("past.tif", _tiff(first_ifd=100000, body=b""))
        result = _parse_tiff_structure(path)
        self.assertTrue(result["valid_header"])
        self.assertIn("past EOF", result["error"])

    def test_unreasonable_entry_count(self):
        path = self._write("many.tif", _tiff(body=struct.pack("<H", 5000)))
        result = _parse_tiff_structure(path)
        self.assertIn("Unreasonable IFD entry count: 5000", result["error"])

    def test_self_referencing_ifd_does_not_loop(self):
        path = self._write("loop.tif", _tiff(body=_ifd("<", [], next_offset=8)))
        result = _parse_tiff_structure(path)
        self.assertEqual(result["ifd_count"], 1)
        self.assertIsNone(result["error"])

    def test_ifd_chain_counts_both(self):
        # IFD0 at 8, IFD1 right after it; IFD0's next pointer links them.
        ifd0_len = 2 + 12 + 4
        ifd1_off = 8 + ifd0_len
        ifd0 = _ifd("<", [_entry("<", _TAG_EXIF_IFD, 4, 1, 0)], next_offset=ifd1_off)
        ifd1 = _ifd("<", [_entry("<", _TAG_MAKERNOTE, 2, 1, 0)])
        path = self._write("chain.tif", _tiff(body=ifd0 + ifd1))
        result = _parse_tiff_structure(path)
        self.assertEqual(result["ifd_count"], 2)
        self.assertTrue(result["has_exif"])
        self.assertTrue(result["has_makernote"])

    def test_exif_and_makernote_flags(self):
        entries = [
            _entry("<", _TAG_EXIF_IFD, 4, 1, 0),
            _entry("<", _TAG_MAKERNOTE, 2, 1, 0),
        ]
        path = self._write("flags.tif", _tiff(body=_ifd("<", entries)))
        result = _parse_tiff_structure(path)
        self.assertTrue(result["has_exif"])
        self.assertTrue(result["has_makernote"])
        self.assertFalse(result["has_image_data_tags"])

    def test_strip_data_within_file_is_accessible(self):
        entries = [
            _entry("<", _TAG_STRIP_OFFSETS, 4, 1, 8),
            _entry("<", _TAG_STRIP_BYTE_COUNTS, 4, 1, 10),
        ]
        path = self._write(
            "ok.tif",
            _tiff(
                body=_ifd("<", entries),
            )
            + b"X" * 200,
        )
        result = _parse_tiff_structure(path)
        self.assertTrue(result["has_image_data_tags"])
        self.assertTrue(result["image_data_accessible"])

    def test_strip_data_past_eof_is_not_accessible(self):
        entries = [
            _entry("<", _TAG_STRIP_OFFSETS, 4, 1, 100000),
            _entry("<", _TAG_STRIP_BYTE_COUNTS, 4, 1, 5000),
        ]
        path = self._write("trunc.tif", _tiff(body=_ifd("<", entries)))
        result = _parse_tiff_structure(path)
        self.assertTrue(result["has_image_data_tags"])
        self.assertFalse(result["image_data_accessible"])

    def test_sub_ifd_is_walked(self):
        # IFD0 holds a SubIFD pointer; the SubIFD holds the makernote tag.
        ifd0_len = 2 + 12 + 4
        sub_off = 8 + ifd0_len
        ifd0 = _ifd("<", [_entry("<", _TAG_SUB_IFDS, 4, 1, sub_off)])
        sub = _ifd("<", [_entry("<", _TAG_MAKERNOTE, 2, 1, 0)])
        path = self._write("sub.tif", _tiff(body=ifd0 + sub))
        result = _parse_tiff_structure(path)
        self.assertTrue(result["has_sub_ifds"])
        self.assertTrue(result["has_makernote"])
        self.assertEqual(result["ifd_count"], 2)


def _preview_entries(endian, width, height, jpeg_off, jpeg_len):
    return [
        _entry(endian, _TAG_IMAGE_WIDTH, 4, 1, width),
        _entry(endian, _TAG_IMAGE_LENGTH, 4, 1, height),
        _entry(endian, _TAG_COMPRESSION, 3, 1, 7),
        _entry(endian, _TAG_JPEG_IF_OFFSET, 4, 1, jpeg_off),
        _entry(endian, _TAG_JPEG_IF_LENGTH, 4, 1, jpeg_len),
    ]


class TestEmbeddedPreview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write(self, name, data):
        path = Path(self.tmp.name) / name
        path.write_bytes(data)
        return str(path)

    def _preview(self, path):
        with open(path, "rb") as f:
            return _find_best_embedded_preview_stream(f, Path(path).stat().st_size)

    def _tiff_with_preview(self, width, height):
        """TIFF whose IFD0 points at a Pillow-generated JPEG preview."""
        jpeg = _jpeg_bytes(Path(self.tmp.name) / "preview.jpg", (width, height))
        ifd_len = 2 + 5 * 12 + 4
        jpeg_off = 8 + ifd_len
        ifd = _ifd("<", _preview_entries("<", width, height, jpeg_off, len(jpeg)))
        return _tiff(body=ifd) + jpeg, jpeg

    def test_finds_embedded_preview(self):
        data, jpeg = self._tiff_with_preview(64, 48)
        path = self._write("prev.tif", data)
        found = self._preview(path)
        self.assertIsNotNone(found)
        width, height, offset, length = found
        self.assertEqual((width, height), (64, 48))
        self.assertEqual(length, len(jpeg))
        self.assertEqual(Path(path).read_bytes()[offset : offset + length], jpeg)

    def test_has_usable_preview_for_valid_jpeg(self):
        data, _ = self._tiff_with_preview(64, 48)
        path = self._write("prev.tif", data)
        self.assertTrue(_has_usable_preview(path))

    def test_no_preview_tags_means_none(self):
        path = self._write("noprev.tif", _tiff(body=_ifd("<", [])))
        self.assertIsNone(self._preview(path))
        self.assertFalse(_has_usable_preview(path))

    def test_bad_header_means_none(self):
        path = self._write("bad.tif", b"not a tiff at all, just text")
        self.assertIsNone(self._preview(path))

    def test_garbage_preview_bytes_are_found_but_not_usable(self):
        garbage = bytes(range(256)) * 4
        ifd_len = 2 + 5 * 12 + 4
        jpeg_off = 8 + ifd_len
        ifd = _ifd("<", _preview_entries("<", 64, 48, jpeg_off, len(garbage)))
        path = self._write("garbage.tif", _tiff(body=ifd) + garbage)
        self.assertIsNotNone(self._preview(path))
        self.assertFalse(_has_usable_preview(path))

    def test_largest_preview_wins(self):
        """Two IFDs in a chain, each with a preview: the bigger one wins."""
        small = _jpeg_bytes(Path(self.tmp.name) / "small.jpg", (64, 48))
        big = _jpeg_bytes(Path(self.tmp.name) / "big.jpg", (128, 96))
        ifd_len = 2 + 5 * 12 + 4
        small_off = 8 + ifd_len
        big_ifd_off = small_off + len(small)
        big_off = big_ifd_off + ifd_len
        ifd0 = _ifd(
            "<", _preview_entries("<", 64, 48, small_off, len(small)), next_offset=big_ifd_off
        )
        ifd1 = _ifd("<", _preview_entries("<", 128, 96, big_off, len(big)))
        data = _tiff(body=ifd0) + small + ifd1 + big
        path = self._write("two.tif", data)
        found = self._preview(path)
        self.assertIsNotNone(found)
        self.assertEqual(found[0:2], (128, 96))
        self.assertTrue(_has_usable_preview(path))


if __name__ == "__main__":
    unittest.main()
