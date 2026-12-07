"""Tests for backend/repair.py: JPEG salvage, fotonervic #50 and #53.

All fixtures are generated in code (Pillow-built JPEGs with a zeroed
prefix, or plain byte patterns); nothing from a real photo is checked in.
The donor-table graft path is covered here since #53: a damaged file
carrying only scan data is rebuilt from a donor's tables, with and
without restart markers.

Run from the repo root: python3 -m unittest discover -s tests -v
"""

import io
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from backend.repair import (
    _extract_donor_tables,
    _find_donor,
    _restart_candidates,
    salvage_jpeg,
)


def _valid_jpeg(path, size=(600, 600)):
    Image.new("RGB", size, color="red").save(path, "JPEG")
    return path


def _gradient_jpeg(path, size=(256, 256), restart_blocks=0, noise=0):
    """A noisy JPEG whose scan data is large enough to salvage.

    noise > 0 adds seeded pixel noise, so two files differ and a wrong
    restart interval shows up as a large pixel error.
    """
    import random

    rng = random.Random(noise)
    img = Image.new("RGB", size)
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            n = rng.randint(0, noise) if noise else 0
            px[x, y] = ((x * 3 + n) % 256, (y * 2 + n) % 256, (x + y + n) % 256)
    kwargs = {"format": "JPEG"}
    if restart_blocks:
        kwargs["restart_marker_blocks"] = restart_blocks
    img.save(path, **kwargs)
    return path


def _scan_data(jpeg_bytes):
    """Return the entropy-coded scan data of a JPEG (bytes after SOS)."""
    pos = 2
    while pos < len(jpeg_bytes) - 1:
        if jpeg_bytes[pos] != 0xFF:
            pos += 1
            continue
        marker = jpeg_bytes[pos + 1]
        if marker == 0xD9:
            return b""
        if marker == 0x00 or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        seg_len = struct.unpack(">H", jpeg_bytes[pos + 2 : pos + 4])[0]
        if marker == 0xDA:  # SOS: scan data follows the segment
            return jpeg_bytes[pos + 2 + seg_len :]
        pos += 2 + seg_len
    return b""


class TestSalvageJpeg(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_file_too_small(self):
        path = Path(self.tmp.name) / "small.jpg"
        path.write_bytes(b"\x00" * 100)
        with self.assertRaisesRegex(ValueError, "too small"):
            salvage_jpeg(str(path))

    def test_not_a_regular_file(self):
        path = Path(self.tmp.name) / "dir.jpg"
        path.mkdir()
        with self.assertRaisesRegex(ValueError, "Not a regular file"):
            salvage_jpeg(str(path))

    def test_file_entirely_zeros(self):
        path = Path(self.tmp.name) / "zeros.jpg"
        path.write_bytes(b"\x00" * 3000)
        with self.assertRaisesRegex(ValueError, "entirely zeros"):
            salvage_jpeg(str(path))

    def test_no_donor_in_directory(self):
        folder = Path(self.tmp.name) / "nodonor"
        folder.mkdir()
        path = folder / "damaged.jpg"
        path.write_bytes(b"\x00" * 100 + b"\x01" * 3000)
        with self.assertRaisesRegex(ValueError, "No valid donor JPEG"):
            salvage_jpeg(str(path))

    def test_salvage_with_own_tables(self):
        """A valid JPEG whose SOI was zeroed still has its own tables."""
        good = _valid_jpeg(Path(self.tmp.name) / "good.jpg")
        damaged = Path(self.tmp.name) / "damaged.jpg"
        damaged.write_bytes(b"\x00" * 256 + good.read_bytes())
        out, name = salvage_jpeg(str(damaged))
        self.assertEqual(name, "damaged_salvaged.jpg")
        img = Image.open(io.BytesIO(out))
        img.load()
        self.assertEqual(img.size, (600, 600))

    def test_salvage_leaves_truncated_flag_clear(self):
        """The clear recipe resets LOAD_TRUNCATED_IMAGES on every path."""
        from PIL import ImageFile

        good = _valid_jpeg(Path(self.tmp.name) / "good.jpg")
        damaged = Path(self.tmp.name) / "damaged.jpg"
        damaged.write_bytes(b"\x00" * 256 + good.read_bytes())
        salvage_jpeg(str(damaged))
        self.assertFalse(ImageFile.LOAD_TRUNCATED_IMAGES)

    def test_salvage_with_donor_graft(self):
        """Scan data without its own tables is rebuilt from a donor's tables."""
        donor = _gradient_jpeg(Path(self.tmp.name) / "donor.jpg")
        damaged = Path(self.tmp.name) / "damaged.jpg"
        damaged.write_bytes(b"\x00" * 256 + _scan_data(donor.read_bytes()))
        out, name = salvage_jpeg(str(damaged))
        self.assertEqual(name, "damaged_salvaged.jpg")
        img = Image.open(io.BytesIO(out))
        img.load()
        self.assertEqual(img.size, (256, 256))

    def test_salvage_with_donor_graft_rst(self):
        """RST-marked scan data grafts and goes through the MCU remap."""
        folder = Path(self.tmp.name) / "rst"
        folder.mkdir()
        donor = _gradient_jpeg(folder / "donor.jpg", restart_blocks=4)
        scan = _scan_data(donor.read_bytes())
        rst_count = sum(
            1 for i in range(len(scan) - 1) if scan[i] == 0xFF and 0xD0 <= scan[i + 1] <= 0xD7
        )
        self.assertGreaterEqual(rst_count, 10)
        damaged = folder / "damaged.jpg"
        damaged.write_bytes(b"\x00" * 256 + scan)
        out, name = salvage_jpeg(str(damaged))
        self.assertEqual(name, "damaged_salvaged.jpg")
        img = Image.open(io.BytesIO(out))
        img.load()
        self.assertEqual(img.size, (256, 256))


class TestRestartInterval(unittest.TestCase):
    """fotonervic #76: salvage must not assume restart interval 4."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _mean_error(self, a, b):
        from PIL import ImageChops, ImageStat

        diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
        return sum(ImageStat.Stat(diff).mean) / 3

    def test_salvage_matches_original_for_any_interval(self):
        for interval in (1, 2, 3, 4, 8, 16):
            with self.subTest(interval=interval):
                folder = Path(self.tmp.name) / f"r{interval}"
                folder.mkdir()
                _gradient_jpeg(folder / "donor.jpg", size=(512, 512), restart_blocks=4, noise=7)
                _gradient_jpeg(
                    folder / "src.jpg", size=(512, 512), restart_blocks=interval, noise=20
                )
                damaged = folder / "damaged.jpg"
                damaged.write_bytes(b"\x00" * 256 + _scan_data((folder / "src.jpg").read_bytes()))
                out, _ = salvage_jpeg(str(damaged))
                salvaged = Image.open(io.BytesIO(out))
                salvaged.load()
                original = Image.open(folder / "src.jpg")
                original.load()
                # Re-encoding at quality 100 costs a few levels; a desynced
                # decode costs 100+ (about 280/765 before the fix).
                self.assertLess(self._mean_error(salvaged, original), 20)

    def test_candidates_try_default_first_and_stay_in_range(self):
        cands = _restart_candidates(mcu_cols=32, total_mcus=1024, rst_count=64)
        self.assertEqual(cands[0], 4)
        self.assertEqual(len(cands), len(set(cands)))
        # rst_count * interval cannot exceed the MCUs in the image
        self.assertTrue(all(c * 64 <= 1024 for c in cands))
        self.assertIn(16, cands)
        self.assertNotIn(32, cands)

    def test_candidates_empty_when_stream_has_too_many_markers(self):
        self.assertEqual(_restart_candidates(mcu_cols=4, total_mcus=16, rst_count=100), [])


class TestDonorHelpers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_extract_donor_tables_from_valid_jpeg(self):
        good = _valid_jpeg(Path(self.tmp.name) / "good.jpg")
        pre_sos, sos_segment, sof_info = _extract_donor_tables(good.read_bytes())
        self.assertTrue(pre_sos)
        self.assertIsNotNone(sos_segment)
        self.assertEqual(sof_info[0:2], (600, 600))
        self.assertIn(sof_info[2], (8, 16))
        self.assertIn(sof_info[3], (8, 16))

    def test_extract_donor_tables_from_garbage(self):
        pre_sos, sos_segment, sof_info = _extract_donor_tables(b"not a jpeg at all")
        self.assertEqual(pre_sos, [])
        self.assertIsNone(sos_segment)
        self.assertIsNone(sof_info)

    def test_find_donor_in_directory(self):
        _valid_jpeg(Path(self.tmp.name) / "donor.jpg")
        pre_sos, sos_segment, sof_info = _find_donor(
            self.tmp.name, str(Path(self.tmp.name) / "damaged.jpg")
        )
        self.assertTrue(pre_sos)
        self.assertIsNotNone(sos_segment)
        self.assertEqual(sof_info[0:2], (600, 600))

    def test_find_donor_skips_non_jpeg(self):
        folder = Path(self.tmp.name) / "empty"
        folder.mkdir()
        (folder / "notes.txt").write_text("not a jpeg")
        self.assertEqual(_find_donor(str(folder), str(folder / "x.jpg")), (None, None, None))

    def test_find_donor_missing_directory(self):
        self.assertEqual(
            _find_donor(str(Path(self.tmp.name) / "nope"), "x.jpg"), (None, None, None)
        )


if __name__ == "__main__":
    unittest.main()
