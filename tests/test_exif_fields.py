"""Tests for the EXIF helpers in backend/exif.py, fotonervic #50.

Covers the pure formatters (rational, shutter, aperture, focal length,
date, GPS, lens spec, string cleaning), the normalized field extraction
from synthetic tag dicts, and a Pillow EXIF round trip on a generated
JPEG, including the orientation swap. No real photo is used.

Run from the repo root: python3 -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image
from PIL.TiffImagePlugin import IFDRational

from backend.exif import (
    _clean_str,
    _dms_to_decimal,
    _editor_name,
    _exif_fields,
    _extract_pillow_exif,
    _fmt_aperture,
    _fmt_date,
    _fmt_focal,
    _fmt_lens_spec,
    _fmt_rational,
    _fmt_shutter,
    _metadata_note,
    extract_exif,
)


class TestFormatters(unittest.TestCase):
    def test_fmt_rational(self):
        self.assertEqual(_fmt_rational(IFDRational(1, 250)), 1 / 250)
        self.assertEqual(_fmt_rational((1, 2)), 0.5)
        self.assertEqual(_fmt_rational(3), 3.0)
        self.assertIsNone(_fmt_rational((1, 0)))  # zero denominator
        self.assertIsNone(_fmt_rational("abc"))
        self.assertIsNone(_fmt_rational(None))

    def test_fmt_shutter(self):
        self.assertEqual(_fmt_shutter(IFDRational(1, 250)), "1/250s")
        self.assertEqual(_fmt_shutter(0.5), "0.5s")
        self.assertEqual(_fmt_shutter(2.0), "2s")
        self.assertEqual(_fmt_shutter(30), "30s")
        self.assertIsNone(_fmt_shutter(0))
        self.assertIsNone(_fmt_shutter(None))

    def test_fmt_aperture(self):
        self.assertEqual(_fmt_aperture(2.8), "f/2.8")
        self.assertEqual(_fmt_aperture(16), "f/16.0")
        self.assertIsNone(_fmt_aperture(0))
        self.assertIsNone(_fmt_aperture(None))

    def test_fmt_focal(self):
        self.assertEqual(_fmt_focal(50), "50mm")
        self.assertEqual(_fmt_focal(24.6), "25mm")
        self.assertIsNone(_fmt_focal(0))
        self.assertIsNone(_fmt_focal(None))

    def test_fmt_date(self):
        self.assertEqual(_fmt_date("2024:01:02 03:04:05"), "2024-01-02 03:04")
        self.assertEqual(_fmt_date("2024:01:02"), "2024:01:02")
        self.assertIsNone(_fmt_date(""))
        self.assertIsNone(_fmt_date(None))

    def test_dms_to_decimal(self):
        dms = (IFDRational(37, 1), IFDRational(46, 1), IFDRational(0, 1))
        self.assertEqual(_dms_to_decimal(dms, "N"), 37.766667)
        self.assertEqual(_dms_to_decimal(dms, "S"), -37.766667)
        lng = (IFDRational(122, 1), IFDRational(25, 1), IFDRational(0, 1))
        self.assertEqual(_dms_to_decimal(lng, "W"), -122.416667)
        self.assertIsNone(_dms_to_decimal((), "N"))
        self.assertIsNone(_dms_to_decimal((1, 2), "N"))  # not a triple

    def test_fmt_lens_spec(self):
        spec = (IFDRational(24, 1), IFDRational(70, 1), IFDRational(28, 10), IFDRational(40, 10))
        self.assertEqual(_fmt_lens_spec(spec), "24-70mm f/2.8-4")
        prime = (IFDRational(50, 1), IFDRational(50, 1), IFDRational(18, 10), IFDRational(18, 10))
        self.assertEqual(_fmt_lens_spec(prime), "50mm f/1.8")
        self.assertIsNone(_fmt_lens_spec(None))
        self.assertIsNone(_fmt_lens_spec((0, 1)))

    def test_clean_str(self):
        self.assertEqual(_clean_str(b"Canon\x00junk"), "Canon")
        self.assertEqual(_clean_str("  Nikon  "), "Nikon")
        self.assertIsNone(_clean_str(b""))
        self.assertIsNone(_clean_str(None))
        self.assertIsNone(_clean_str("\x00"))


class TestExifFields(unittest.TestCase):
    def test_make_model_and_date(self):
        fields = _exif_fields({271: "Canon", 272: "EOS R5", 306: "2024:01:02 03:04:05"}, {}, {})
        self.assertTrue(fields["has_exif"])
        self.assertEqual(fields["make"], "Canon")
        self.assertEqual(fields["model"], "EOS R5")
        self.assertEqual(fields["date"], "2024-01-02 03:04")

    def test_no_tags_means_no_exif(self):
        self.assertEqual(_exif_fields({}, {}, {}), {"has_exif": False})

    def test_sub_ifd_wins_over_ifd0(self):
        """Tag lookups try the Exif sub-IFD first, then IFD0."""
        fields = _exif_fields({34855: 100}, {34855: 400}, {})
        self.assertEqual(fields["iso"], 400)
        fields = _exif_fields({34855: 100}, {}, {})
        self.assertEqual(fields["iso"], 100)

    def test_iso_tuple_and_65535_fallback(self):
        fields = _exif_fields({}, {34855: (400, 800)}, {})
        self.assertEqual(fields["iso"], 400)
        fields = _exif_fields({}, {34855: 65535, 34867: 200}, {})
        self.assertEqual(fields["iso"], 200)
        fields = _exif_fields({}, {34855: 65535}, {})
        self.assertIsNone(fields["iso"])

    def test_apex_aperture_and_shutter_fallbacks(self):
        # ApertureValue 3.0 APEX is f/2.8; ShutterSpeedValue 8 APEX is 1/256s.
        fields = _exif_fields({}, {37378: IFDRational(3, 1), 37377: IFDRational(8, 1)}, {})
        self.assertEqual(fields["aperture"], "f/2.8")
        self.assertEqual(fields["shutter"], "1/256s")

    def test_direct_exposure_values_win_over_apex(self):
        fields = _exif_fields(
            {}, {33437: IFDRational(4, 1), 33434: IFDRational(1, 60), 37378: IFDRational(3, 1)}, {}
        )
        self.assertEqual(fields["aperture"], "f/4.0")
        self.assertEqual(fields["shutter"], "1/60s")

    def test_flash_bit(self):
        self.assertTrue(_exif_fields({}, {37385: 9}, {})["flash"])
        self.assertFalse(_exif_fields({}, {37385: 16}, {})["flash"])
        self.assertIsNone(_exif_fields({271: "Canon"}, {}, {})["flash"])

    def test_gps_present_and_zero_dropped(self):
        gps = {
            1: "N",
            2: (IFDRational(37, 1), IFDRational(46, 1), IFDRational(0, 1)),
            3: "W",
            4: (IFDRational(122, 1), IFDRational(25, 1), IFDRational(0, 1)),
        }
        fields = _exif_fields({}, {}, gps)
        self.assertEqual(fields["gps_lat"], 37.766667)
        self.assertEqual(fields["gps_lng"], -122.416667)
        zero = {1: "N", 2: (0, 0, 0), 3: "E", 4: (0, 0, 0)}
        fields = _exif_fields({}, {}, zero)
        self.assertIsNone(fields["gps_lat"])
        self.assertIsNone(fields["gps_lng"])

    def test_exif_dimensions_must_be_int(self):
        fields = _exif_fields({}, {40962: 6000, 40963: 4000}, {})
        self.assertEqual(fields["exif_width"], 6000)
        self.assertEqual(fields["exif_height"], 4000)
        fields = _exif_fields({}, {40962: "6000", 40963: 4000.5}, {})
        self.assertIsNone(fields["exif_width"])
        self.assertIsNone(fields["exif_height"])

    def test_lens_model_wins_over_spec(self):
        fields = _exif_fields(
            {},
            {
                42036: "RF 24-70mm",
                42034: (
                    IFDRational(24, 1),
                    IFDRational(24, 1),
                    IFDRational(18, 10),
                    IFDRational(18, 10),
                ),
            },
            {},
        )
        self.assertEqual(fields["lens"], "RF 24-70mm")


class TestEditorAndNotes(unittest.TestCase):
    def test_editor_name(self):
        self.assertEqual(
            _editor_name("Adobe Photoshop Lightroom Classic 13.3.1 (Macintosh)"),
            "Adobe Photoshop Lightroom Classic",
        )
        self.assertIsNone(_editor_name("16.1.2"))  # iOS version, not an app
        self.assertIsNone(_editor_name("Ver.1.00"))  # camera firmware
        self.assertIsNone(_editor_name(None))

    def test_metadata_note_export(self):
        fields = {
            "make": None,
            "model": None,
            "date": None,
            "iso": None,
            "aperture": None,
            "shutter": None,
            "focal_length": None,
        }
        kind, note = _metadata_note(fields, None, "Adobe Photoshop Lightroom Classic 13.3.1", None)
        self.assertEqual(kind, "export")
        self.assertIn("Lightroom", note)

    def test_metadata_note_no_camera(self):
        fields = {
            "make": None,
            "model": None,
            "date": None,
            "iso": None,
            "aperture": None,
            "shutter": None,
            "focal_length": None,
        }
        self.assertEqual(_metadata_note(fields, None, None, None)[0], "no_camera")

    def test_metadata_note_none_when_camera_present(self):
        fields = {
            "make": "Canon",
            "model": None,
            "date": None,
            "iso": None,
            "aperture": None,
            "shutter": None,
            "focal_length": None,
        }
        self.assertEqual(_metadata_note(fields, None, None, None), (None, None))


class TestPillowExifRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _jpeg_with_exif(self, name, tags):
        path = Path(self.tmp.name) / name
        img = Image.new("RGB", (64, 48), color="blue")
        exif = Image.Exif()
        for tag, value in tags.items():
            exif[tag] = value
        img.save(path, "JPEG", exif=exif)
        return str(path)

    def test_extract_fields_from_generated_jpeg(self):
        path = self._jpeg_with_exif(
            "exif.jpg",
            {271: "Canon", 272: "EOS R5", 34855: 400, 36867: "2024:01:02 03:04:05"},
        )
        with Image.open(path) as img:
            fields = _extract_pillow_exif(img)
        self.assertTrue(fields["has_exif"])
        self.assertEqual(fields["make"], "Canon")
        self.assertEqual(fields["model"], "EOS R5")
        self.assertEqual(fields["iso"], 400)
        self.assertEqual(fields["date"], "2024-01-02 03:04")

    def test_jpeg_without_exif(self):
        path = Path(self.tmp.name) / "plain.jpg"
        Image.new("RGB", (64, 48), color="red").save(path, "JPEG")
        with Image.open(path) as img:
            fields = _extract_pillow_exif(img)
        self.assertFalse(fields["has_exif"])

    def test_orientation_swaps_reported_dimensions(self):
        """Orientation 6 means the stored pixels are rotated 90 degrees."""
        path = self._jpeg_with_exif("orient.jpg", {274: 6})
        result = extract_exif(path)
        self.assertEqual((result["width"], result["height"]), (48, 64))

    def test_extract_exif_reads_generated_fields(self):
        path = self._jpeg_with_exif(
            "full.jpg",
            {271: "Canon", 272: "EOS R5", 34855: 400, 36867: "2024:01:02 03:04:05"},
        )
        result = extract_exif(path)
        self.assertEqual(result["make"], "Canon")
        self.assertEqual(result["iso"], 400)
        self.assertEqual((result["width"], result["height"]), (64, 48))


if __name__ == "__main__":
    unittest.main()
