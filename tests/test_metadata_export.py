import http.client
import io
import json
import os
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from PIL import Image, ImageChops
from PIL.ExifTags import IFD
from PIL.PngImagePlugin import PngInfo

from backend.export_destination import ExportDestinations
from backend.metadata_export import UnsafeExport, scrub_snapshot, write_new_copy
from backend.server import AppServer, ScannerHandler


def sample(image_format, orientation):
    img = Image.new("RGB", (24, 16), (207, 23, 33))
    img.paste((40, 175, 70), (0, 0, 12, 8))
    img.paste((17, 56, 212), (12, 8, 24, 16))
    exif = Image.Exif()
    exif[274] = orientation
    exif[271] = "Synthetic Camera"
    exif[34853] = {1: "N", 2: (12.0, 34.0, 0.0), 3: "E", 4: (45.0, 56.0, 0.0)}
    buf = io.BytesIO()
    kwargs = {"exif": exif}
    if image_format == "PNG":
        pnginfo = PngInfo()
        pnginfo.add_text("Comment", "synthetic-location-marker")
        kwargs["pnginfo"] = pnginfo
    img.save(buf, image_format, **kwargs)
    return buf.getvalue()


class ExportTests(unittest.TestCase):
    def test_upright_rotated_mirrored_jpeg_and_png(self):
        cases = (
            (1, None),
            (2, Image.Transpose.FLIP_LEFT_RIGHT),
            (3, Image.Transpose.ROTATE_180),
            (4, Image.Transpose.FLIP_TOP_BOTTOM),
            (5, Image.Transpose.TRANSPOSE),
            (6, Image.Transpose.ROTATE_270),
            (7, Image.Transpose.TRANSVERSE),
            (8, Image.Transpose.ROTATE_90),
        )
        for fmt in ("JPEG", "PNG"):
            for orientation, method in cases:
                with self.subTest(fmt=fmt, orientation=orientation):
                    data = sample(fmt, orientation)
                    result = scrub_snapshot(data)
                    self.assertEqual(result.format, fmt)
                    self.assertEqual(result.image_data_reencoded, orientation != 1)
                    with (
                        Image.open(io.BytesIO(data)) as before,
                        Image.open(io.BytesIO(result.data)) as after,
                    ):
                        self.assertIn(34853, before.getexif())
                        self.assertFalse(after.getexif())
                        self.assertNotIn(b"synthetic-location-marker", result.data)
                        expected = before if method is None else before.transpose(method)
                        self.assertEqual(after.size, expected.size)
                        diff = ImageChops.difference(after.convert("RGB"), expected.convert("RGB"))
                        if fmt == "JPEG" and orientation != 1:
                            self.assertLess(max(hi for _, hi in diff.getextrema()), 35)
                        else:
                            self.assertIsNone(diff.getbbox())

    def test_corrupt_and_unrecognized_assets_fail(self):
        for data in (
            b"not an image",
            sample("JPEG", 1)[:-20],
            sample("PNG", 1)[:-4],
            sample("PNG", 9),
        ):
            with self.subTest(size=len(data)), self.assertRaises(UnsafeExport):
                scrub_snapshot(data)

    def test_embedded_exif_thumbnail_is_removed(self):
        # TIFF header, one IFD0 orientation entry, and IFD1 thumbnail offset/length.
        tiff = b"II*\0\x08\0\0\0" + struct.pack("<HHHII", 1, 274, 3, 1, 1)
        tiff += struct.pack("<I", 26)
        thumb = sample("JPEG", 1)
        tiff += struct.pack("<HHHIIHHIII", 2, 513, 4, 1, 56, 514, 4, 1, len(thumb), 0)
        out = io.BytesIO()
        Image.new("RGB", (24, 16), (60, 30, 90)).save(out, "JPEG", exif=b"Exif\0\0" + tiff + thumb)
        data = out.getvalue()
        self.assertIn(thumb, data)
        with Image.open(io.BytesIO(data)) as src:
            self.assertEqual(src.getexif().get_ifd(IFD.IFD1)[514], len(thumb))
        scrubbed = scrub_snapshot(data)
        self.assertNotIn(thumb, scrubbed.data)
        with Image.open(io.BytesIO(scrubbed.data)) as dst:
            self.assertFalse(dst.getexif())

    def test_refuses_profile_and_multiple_frames(self):
        cases = (
            ("JPEG", {"icc_profile": b"synthetic-profile"}),
            ("PNG", {"icc_profile": b"synthetic-profile"}),
            ("PNG", {"save_all": True, "append_images": [Image.new("RGB", (5, 5), "blue")]}),
        )
        for fmt, opts in cases:
            with self.subTest(fmt=fmt, opts=list(opts)):
                out = io.BytesIO()
                Image.new("RGB", (5, 5), "red").save(out, fmt, **opts)
                with self.assertRaises(UnsafeExport):
                    scrub_snapshot(out.getvalue())

    def test_refuses_alternate_orientation_hint(self):
        png_info = PngInfo()
        png_info.add_itxt("XML:com.adobe.xmp", "<tiff:Orientation>8</tiff:Orientation>", zip=True)
        out = io.BytesIO()
        Image.new("RGB", (5, 5), "red").save(out, "PNG", pnginfo=png_info)
        with self.assertRaisesRegex(UnsafeExport, "possible source of orientation"):
            scrub_snapshot(out.getvalue())
        payload = b"http://ns.adobe.com/xap/1.0/\0<tiff:Orientation>8</tiff:Orientation>"
        data = sample("JPEG", 6)
        with self.assertRaisesRegex(UnsafeExport, "possible source of orientation"):
            scrub_snapshot(
                data[:2] + b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload + data[2:]
            )

    def test_no_overwrite_of_source_target_or_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "original.jpg"
            data = sample("JPEG", 6)
            source.write_bytes(data)
            (root / "alias.jpg").symlink_to(source)
            (root / "hard.jpg").hardlink_to(source)
            (root / "prior.jpg").write_bytes(b"already present")
            result = scrub_snapshot(source.read_bytes())
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)

            def attempt(name):
                with patch("backend.metadata_export._new_copy_name", return_value=name):
                    return write_new_copy(fd, result)

            try:
                before = source.stat()
                for name in ("original.jpg", "alias.jpg", "hard.jpg", "prior.jpg"):
                    with self.subTest(name=name), self.assertRaises(FileExistsError):
                        attempt(name)
                with (
                    patch(
                        "backend.metadata_export.os.fsync",
                        side_effect=OSError("interrupted"),
                    ),
                    self.assertRaises(OSError),
                ):
                    attempt("interrupted.jpg")
                real_link = os.link

                def create_racer(*args, **kwargs):
                    (root / "race.jpg").write_bytes(b"other writer")
                    real_link(*args, **kwargs)

                with (
                    patch("backend.metadata_export.os.link", side_effect=create_racer),
                    self.assertRaises(FileExistsError),
                ):
                    attempt("race.jpg")
                self.assertEqual((root / "race.jpg").read_bytes(), b"other writer")
                name = write_new_copy(fd, result)
                self.assertRegex(name, r"^scrubbed-[0-9a-f]{24}\.jpg$")
                self.assertEqual((root / name).read_bytes(), result.data)
                self.assertFalse((root / "interrupted.jpg").exists())
                self.assertEqual(list(root.glob("*.partial")), [])
                self.assertEqual(source.read_bytes(), data)
                self.assertEqual(source.stat().st_mtime_ns, before.st_mtime_ns)
                self.assertNotEqual(source.stat().st_ino, (root / name).stat().st_ino)
                self.assertEqual((root / "prior.jpg").read_bytes(), b"already present")
            finally:
                os.close(fd)


class FolderSelectionTests(unittest.TestCase):
    def test_single_use_and_folders_that_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "destination"
            folder.mkdir()
            picks = ExportDestinations()
            token = picks.remember(str(folder))
            with picks.claim(token) as fd:
                self.assertEqual(os.fstat(fd).st_ino, folder.stat().st_ino)
            with self.assertRaises(UnsafeExport), picks.claim(token):
                self.fail("selection was accepted a second time")
            token = picks.remember(str(folder))
            folder.rename(root / "renamed")
            folder.mkdir()
            with self.assertRaises(UnsafeExport), picks.claim(token):
                self.fail("replacement folder was accepted")
            token = picks.remember(str(folder))
            folder.rmdir()
            folder.symlink_to(root / "renamed", target_is_directory=True)
            with self.assertRaises(OSError), picks.claim(token):
                self.fail("replacement symlink was accepted")

    def test_renew_keeps_the_verified_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "destination"
            folder.mkdir()
            picks = ExportDestinations()
            token = picks.remember(str(folder))
            self.assertIsNone(picks.renew(token))
            with picks.claim(token):
                pass
            renewed = picks.renew(token)
            self.assertNotEqual(renewed, token)
            folder.rename(folder.with_name("moved"))
            folder.mkdir()
            with self.assertRaises(UnsafeExport), picks.claim(renewed):
                self.fail("replacement folder was accepted")
            self.assertIsNone(picks.renew(renewed))


class ExportApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = AppServer(("127.0.0.1", 0), ScannerHandler)
        cls.host = f"127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join()

    def ask(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(self.host, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            payload = response.read()
            return response.status, json.loads(
                payload
            ) if response.headers.get_content_type() == "application/json" else None
        finally:
            conn.close()

    def test_pathless_browser_input_and_exclusive_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source.png"
            data = sample("PNG", 8)
            source.write_bytes(data)

            def selected():
                status, reply = self.ask(
                    "GET",
                    "/api/browse?" + urlencode({"path": str(root)}),
                    headers={"X-Fotonervic-Export-Browse": "1"},
                )
                self.assertEqual(status, 200)
                return reply["export_selection"]

            def submit(token, *, origin=None, body=data, query=""):
                return self.ask(
                    "POST",
                    "/api/metadata-export" + query,
                    body=body,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "X-Fotonervic-Destination": token,
                        "Origin": origin or f"http://{self.host}",
                    },
                )

            self.assertEqual(submit(selected(), origin="http://example.invalid")[0], 403)
            self.assertEqual(submit("missing")[0], 422)
            self.assertEqual(submit(selected(), body=b"broken")[0], 422)
            self.assertEqual(submit(selected(), query="?filename=source.png")[0], 400)
            with patch("backend.metadata_export._new_copy_name", return_value="source.png"):
                self.assertEqual(submit(selected())[0], 409)
            token = selected()
            status, result = submit(token)
            self.assertEqual(status, 201)
            renewed = result.pop("selection")
            name = result["filename"]
            self.assertRegex(name, r"^scrubbed-[0-9a-f]{24}\.png$")
            self.assertEqual(
                result, {"filename": name, "format": "PNG", "image_data_reencoded": True}
            )
            self.assertEqual(submit(token)[0], 422)
            self.assertEqual(sorted(f.name for f in root.iterdir()), [name, "source.png"])
            # The same folder stays selected, also after a refused photo
            status, refused = submit(renewed, body=b"broken")
            self.assertEqual(status, 422)
            status, second = submit(refused["selection"])
            self.assertEqual(status, 201)
            self.assertNotEqual(second["filename"], name)
            (root / second["filename"]).unlink()
            self.assertEqual(source.read_bytes(), data)
            with Image.open(root / name) as exported:
                self.assertEqual(exported.size, (16, 24))
                self.assertFalse(exported.getexif())


if __name__ == "__main__":
    unittest.main()
