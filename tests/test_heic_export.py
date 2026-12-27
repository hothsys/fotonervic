import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageCms

from backend.export_destination import _open_absolute_folder
from backend.heic_export import _is_technical_xmp
from backend.metadata_export import UnsafeExport, scrub_snapshot, write_new_copy

XMP = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
    b'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description '
    b'xmlns:dc="http://purl.org/dc/elements/1.1/" dc:creator="synthetic-owner-marker"/>'
    b"</rdf:RDF></x:xmpmeta>"
)


def sample(orientation=1, **extra):
    from pillow_heif import from_pillow

    image = Image.new("RGB", (64, 48), (207, 23, 33))
    image.paste((40, 175, 70), (0, 0, 32, 24))
    exif = Image.Exif()
    exif[274] = orientation
    exif[271] = "synthetic-camera-marker"
    exif[34853] = {1: "N", 2: (12.0, 34.0, 0.0), 3: "E", 4: (45.0, 56.0, 0.0)}
    image.info["exif"] = exif.tobytes()
    image.info["xmp"] = XMP
    image.info["icc_profile"] = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    out = io.BytesIO()
    from_pillow(image).save(out, **extra)
    return out.getvalue()


def decoded(data):
    from pillow_heif import open_heif

    photo = open_heif(io.BytesIO(data), convert_hdr_to_8bit=False)
    return photo.mode, photo.size, bytes(photo.data), photo.info.get("icc_profile")


@unittest.skipUnless(importlib.util.find_spec("pillow_heif"), "pillow-heif not installed")
class HeicExportTest(unittest.TestCase):
    def assert_clean(self, data):
        for marker in (b"synthetic-camera-marker", b"synthetic-owner-marker"):
            self.assertNotIn(marker, data)
        from pillow_heif import open_heif

        info = open_heif(io.BytesIO(data)).info
        exif = Image.Exif()
        if info.get("exif"):
            exif.load(info["exif"])
        self.assertLessEqual(set(exif), {274})
        self.assertFalse(exif.get_ifd(34853))

    def test_metadata_is_removed_and_picture_is_identical(self):
        for orientation in range(1, 9):
            with self.subTest(orientation=orientation):
                data = sample(orientation)
                self.assertIn(b"synthetic-camera-marker", data)
                self.assertIn(b"synthetic-owner-marker", data)
                result = scrub_snapshot(data)
                self.assertEqual(result.format, "HEIF")
                self.assertFalse(result.image_data_reencoded)
                self.assertEqual(len(result.data), len(data))
                self.assertEqual(decoded(result.data), decoded(data))
                self.assert_clean(result.data)

    def test_original_file_is_unchanged_and_copy_is_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            source = folder / "IMG_0001.heic"
            source.write_bytes(sample())
            before = hashlib.sha256(source.read_bytes()).hexdigest()
            with _open_absolute_folder(str(folder)) as fd:
                name = write_new_copy(fd, scrub_snapshot(source.read_bytes()))
            self.assertTrue(name.endswith(".heic"))
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)
            self.assert_clean((folder / name).read_bytes())

    def test_stale_bytes_in_the_media_box_are_cleared(self):
        data = sample()
        at = data.index(b"mdat") - 4
        size = int.from_bytes(data[at : at + 4], "big")
        self.assertEqual(at + size, len(data))
        stale = b"synthetic-camera-marker"
        padded = data[:at] + (size + len(stale)).to_bytes(4, "big") + data[at + 4 :] + stale
        self.assert_clean(scrub_snapshot(padded).data)

    def test_only_gain_map_xmp_counts_as_technical(self):
        head = (
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
            b'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        )
        tail = b"</rdf:RDF></x:xmpmeta>"
        gain_map = (
            b'<rdf:Description xmlns:g="http://ns.apple.com/HDRGainMap/1.0/" '
            b'g:HDRGainMapVersion="65536"/>'
        )
        self.assertTrue(_is_technical_xmp(head + gain_map + tail))
        self.assertFalse(_is_technical_xmp(XMP))
        self.assertFalse(_is_technical_xmp(head + b"<!-- note -->" + gain_map + tail))
        bomb = '<!DOCTYPE x [<!ENTITY a "aaaa">]><x:xmpmeta xmlns:x="adobe:ns:meta/"/>'
        for encoding in ("utf-8", "utf-16"):
            self.assertFalse(_is_technical_xmp(bomb.encode(encoding)))

    def test_damaged_and_unknown_layouts_are_refused(self):
        data = sample()
        cases = {
            "truncated": data[:-40],
            "extra top-level box": data + (12).to_bytes(4, "big") + b"uuidabcd",
            "trailing bytes": data + b"synthetic-camera-marker",
            "not a picture": (16).to_bytes(4, "big") + b"ftypheic" + bytes(4),
        }
        for name, case in cases.items():
            with self.subTest(case=name), self.assertRaises(UnsafeExport):
                scrub_snapshot(case)

    def test_two_pictures_are_refused(self):
        from pillow_heif import from_pillow

        heif = from_pillow(Image.new("RGB", (64, 48), "red"))
        heif.add_from_pillow(Image.new("RGB", (64, 48), "blue"))
        out = io.BytesIO()
        heif.save(out)
        with self.assertRaises(UnsafeExport):
            scrub_snapshot(out.getvalue())

    @unittest.skipUnless(shutil.which("exiftool"), "exiftool not installed")
    def test_exiftool_reads_no_location_or_camera(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "copy.heic"
            path.write_bytes(scrub_snapshot(sample()).data)
            tags = json.loads(subprocess.check_output(["exiftool", "-j", "-a", str(path)]))[0]
        self.assertFalse([k for k in tags if k.startswith("GPS") or k in ("Make", "Creator")])


if __name__ == "__main__":
    unittest.main()
