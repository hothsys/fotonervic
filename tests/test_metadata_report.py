"""Tests for the report-only metadata inspection, fotonervic #111.

Synthetic fixtures only, with fake GPS values (12.34, 45.5). Covers a JPEG
and a PNG carrying metadata, corrupted input, unsupported formats, and the
read-only guarantee: the original bytes are unchanged and no file is
created anywhere in the folder.

Run from the repo root: python3 -m unittest discover -s tests -v
"""

import hashlib
import http.client
import importlib.util
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image
from PIL.PngImagePlugin import PngInfo
from PIL.TiffImagePlugin import IFDRational

from backend import metadata_report, scan_boundary, server
from backend.blur.scan import blur_scan_gen
from backend.exif import exif_scan_gen
from backend.metadata_report import ReportSelections
from backend.metadata_report import inspect_metadata as _inspect_metadata
from backend.scan import count_media_gen, scan_directory_gen
from backend.scan_boundary import open_scanned_file, scan_candidate
from backend.server import AppServer, ScannerHandler


def _fake_exif():
    exif = Image.Exif()
    exif[271] = "FakeMake"
    exif[272] = "FakeModel"
    exif[274] = 6  # orientation: stored pixels are rotated 90 degrees
    exif[0x8769] = {34855: 200, 36867: "2024:01:02 03:04:05"}
    exif[0x8825] = {
        1: "N",
        2: (IFDRational(12, 1), IFDRational(20, 1), IFDRational(24, 1)),  # 12.34
        3: "E",
        4: (IFDRational(45, 1), IFDRational(30, 1), IFDRational(0, 1)),  # 45.5
    }
    return exif


def inspect_metadata(path, allowed_roots=None):
    """Test wrapper: default the allowed roots to the fixture's folder."""
    if allowed_roots is None:
        allowed_roots = [str(Path(path).parent)]
    return _inspect_metadata(path, allowed_roots)


def _heic(path):
    from pillow_heif import from_pillow

    image = Image.new("RGB", (32, 24), "red")
    image.info["exif"] = _fake_exif().tobytes()
    image.info["xmp"] = b'<x:xmpmeta xmlns:x="adobe:ns:meta/">Test fixture</x:xmpmeta>'
    from_pillow(image).save(path)
    return path


requires_heif = unittest.skipUnless(
    importlib.util.find_spec("pillow_heif"), "pillow-heif not installed"
)


class MetadataReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _jpeg(self, name="photo.jpg"):
        path = self.dir / name
        Image.new("RGB", (32, 24), color="red").save(path, "JPEG", exif=_fake_exif())
        return path

    def _png(self, name="photo.png"):
        path = self.dir / name
        info = PngInfo()
        info.add_text("Author", "Fake Person")
        Image.new("RGB", (32, 24), color="blue").save(path, "PNG", pnginfo=info, exif=_fake_exif())
        return path

    def test_jpeg_report_shows_metadata_and_integrity(self):
        report = inspect_metadata(str(self._jpeg()))
        self.assertEqual(report["format"], "JPEG")
        self.assertEqual(report["integrity"], "ok")
        self.assertTrue(report["export_ready"])
        self.assertTrue(report["read_only"])
        self.assertTrue(report["has_gps"])
        fields = {row["field"]: row for row in report["fields"]}
        self.assertEqual(fields["Location (GPS)"]["value"], "12.34, 45.5")
        self.assertTrue(fields["Location (GPS)"]["removable"])
        self.assertEqual(fields["Camera make"]["value"], "FakeMake")
        self.assertEqual(fields["ISO"]["value"], 200)
        # Orientation is reported as a value only: export handling is
        # undecided, so the report must not promise to keep or remove it.
        self.assertEqual(fields["Orientation"]["value"], 6)
        self.assertEqual(fields["Orientation"]["scrub"], "undecided")
        self.assertFalse(any("orientation" in item for item in report["would_keep"]))
        self.assertTrue(any("orientation is undecided" in limit for limit in report["limits"]))
        app1 = [c for c in report["containers"] if c["name"] == "APP1"]
        self.assertEqual(len(app1), 1)
        self.assertTrue(app1[0]["removable"])
        self.assertTrue(any("APP1" in item for item in report["would_remove"]))
        self.assertTrue(any("anonymous" in limit for limit in report["limits"]))

    def test_png_report_shows_text_and_exif_chunks(self):
        report = inspect_metadata(str(self._png()))
        self.assertEqual(report["format"], "PNG")
        self.assertEqual(report["integrity"], "ok")
        self.assertTrue(report["has_gps"])
        by_name = {}
        for chunk in report["containers"]:
            by_name.setdefault(chunk["name"], []).append(chunk)
        self.assertTrue(by_name["eXIf"][0]["removable"])
        self.assertTrue(by_name["tEXt"][0]["removable"])
        self.assertEqual(by_name["tEXt"][0]["detail"], "Author: Fake Person")
        self.assertFalse(by_name["IHDR"][0]["removable"])
        self.assertNotIn("IDAT", by_name)  # image data is not metadata

    @requires_heif
    def test_heic_and_heif_report_location_and_scrub_targets_without_writing(self):
        for ext in ("heic", "heif"):
            with self.subTest(ext=ext):
                photo = _heic(self.dir / f"photo.{ext}")
                before = photo.read_bytes()
                listing = sorted(self.dir.iterdir())
                report = inspect_metadata(str(photo))
                self.assertEqual(report["format"], "HEIC/HEIF")
                self.assertEqual(report["integrity"], "ok")
                self.assertTrue(report["metadata_available"])
                self.assertTrue(report["read_only"])
                self.assertTrue(report["has_gps"])
                self.assertFalse(report["export_supported"])
                self.assertFalse(report["export_ready"])
                fields = {row["field"]: row for row in report["fields"]}
                self.assertEqual(fields["Location (GPS)"]["value"], "12.34, 45.5")
                self.assertEqual(fields["Location (GPS)"]["scrub"], "remove")
                self.assertEqual(fields["Orientation"]["scrub"], "undecided")
                self.assertEqual(fields["Dimensions"]["value"], "32 x 24")
                self.assertEqual(
                    {item.split()[0] for item in report["would_remove"]}, {"EXIF", "XMP"}
                )
                self.assertEqual(photo.read_bytes(), before)
                self.assertEqual(sorted(self.dir.iterdir()), listing)

    @requires_heif
    def test_truncated_heic_and_unavailable_reader_do_not_claim_empty_metadata(self):
        photo = _heic(self.dir / "photo.heic")
        data = photo.read_bytes()
        cut = self.dir / "cut.heic"
        cut.write_bytes(data[:-12])
        report = inspect_metadata(str(cut))
        self.assertEqual(report["integrity"], "partial")
        self.assertFalse(report["metadata_available"])
        self.assertFalse(report["export_ready"])
        with mock.patch.object(metadata_report, "_open_heif_snapshot", side_effect=ImportError):
            report = inspect_metadata(str(photo))
        self.assertEqual(report["integrity"], "unsupported")
        self.assertIn("requires pillow-heif", report["integrity_reason"])
        self.assertFalse(report["metadata_available"])
        self.assertFalse(report["export_ready"])

    def test_file_renamed_to_heic_does_not_claim_heic_integrity(self):
        photo = self._jpeg("wrong.heic")
        report = inspect_metadata(str(photo))
        self.assertEqual(report["integrity"], "corrupt")
        self.assertFalse(report["metadata_available"])
        self.assertFalse(report["export_ready"])

    def test_clean_photo_reports_nothing_to_remove(self):
        path = self.dir / "clean.jpg"
        Image.new("RGB", (32, 24), color="green").save(path, "JPEG")
        report = inspect_metadata(str(path))
        self.assertEqual(report["integrity"], "ok")
        self.assertFalse(report["has_gps"])
        self.assertEqual(report["would_remove"], [])

    def test_corrupted_input_is_not_export_ready(self):
        path = self.dir / "broken.jpg"
        path.write_bytes(b"not a jpeg at all " * 100)
        report = inspect_metadata(str(path))
        self.assertNotEqual(report["integrity"], "ok")
        self.assertFalse(report["export_ready"])

    def test_truncated_png_is_not_export_ready(self):
        path = self._png("cut.png")
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])
        report = inspect_metadata(str(path))
        self.assertNotEqual(report["integrity"], "ok")
        self.assertFalse(report["export_ready"])

    def test_unsupported_format_and_missing_file(self):
        path = self.dir / "photo.gif"
        Image.new("RGB", (8, 8)).save(path, "GIF")
        with self.assertRaises(ValueError):
            inspect_metadata(str(path))
        # Missing files are the route's 404 (covered below); the report
        # itself works from bytes the caller read.

    def test_allowed_roots_rejects_outside_and_symlink_escape(self):
        inside = self.dir / "scanned"
        inside.mkdir()
        photo = inside / "photo.jpg"
        Image.new("RGB", (32, 24), color="red").save(photo, "JPEG", exif=_fake_exif())
        self.assertEqual(
            inspect_metadata(str(photo), allowed_roots=[str(inside)])["integrity"], "ok"
        )
        outside = self._jpeg("outside.jpg")
        with self.assertRaises(ValueError):
            inspect_metadata(str(outside), allowed_roots=[str(inside)])
        link = inside / "link.jpg"
        link.symlink_to(outside)
        with self.assertRaises(ValueError):
            inspect_metadata(str(link), allowed_roots=[str(inside)])
        with self.assertRaises(ValueError):
            inspect_metadata(str(inside / ".." / "outside.jpg"), allowed_roots=[str(inside)])

    def test_checked_read_fails_closed_for_link_and_non_regular(self):
        photo = self._jpeg()
        link = self.dir / "link-inside.jpg"
        link.symlink_to(photo)
        with self.assertRaises(ValueError):
            inspect_metadata(str(link))
        folder = self.dir / "folder.jpg"
        folder.mkdir()
        with self.assertRaises(ValueError):
            inspect_metadata(str(folder))
        # A hard link is the same regular file, so it reports normally.
        hard = self.dir / "hard.jpg"
        hard.hardlink_to(photo)
        self.assertEqual(inspect_metadata(str(hard))["integrity"], "ok")
        # Fields come from the snapshot built-in reader, never a reader
        # that reopens the name.
        self.assertEqual(inspect_metadata(str(photo))["metadata_source"], "built-in")

    def test_inspection_writes_nothing_and_leaves_original_unchanged(self):
        for path in (self._jpeg(), self._png()):
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            listing_before = sorted(p.name for p in self.dir.iterdir())
            inspect_metadata(str(path))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
            self.assertEqual(sorted(p.name for p in self.dir.iterdir()), listing_before)


class HeifScanBoundaryTest(unittest.TestCase):
    @requires_heif
    def test_regular_heic_is_scanned_and_file_link_is_not_a_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "selected"
            root.mkdir()
            regular = _heic(root / "regular.heic")
            other = _heic(base / "other.heic")
            link = root / "linked.heic"
            link.symlink_to(other)

            self.assertEqual(scan_candidate(root, root, regular.name), str(regular))
            self.assertIsNone(scan_candidate(root, root, link.name))
            self.assertEqual(list(count_media_gen(str(root), threading.Event()))[-1]["photos"], 1)
            for scan in (exif_scan_gen, scan_directory_gen, blur_scan_gen):
                with self.subTest(scan=scan.__name__):
                    events = list(scan(str(root), threading.Event()))
                    self.assertEqual([e["total"] for e in events if e["type"] == "total"], [1])
                    self.assertEqual(
                        [e["file"] for e in events if e["type"] == "scanning"], [regular.name]
                    )
                    self.assertEqual([e["scanned"] for e in events if e["type"] == "complete"], [1])
                    self.assertFalse(any(e["type"] in {"error", "issue"} for e in events))
                    results = [e for e in events if e["type"] in {"exif_result", "blur_result"}]
                    self.assertTrue(all(e["integrity"] == "ok" for e in results))
            self.assertEqual(set(root.iterdir()), {regular, link})

    @unittest.skipUnless(scan_boundary._DESCRIPTOR_WALK, "requires descriptor-relative open")
    def test_checked_reader_anchors_nested_open_at_the_selected_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "selected"
            nested = root / "album"
            nested.mkdir(parents=True)
            file = nested / "photo.heic"
            file.write_bytes(b"synthetic bytes")
            with (
                mock.patch.object(
                    scan_boundary,
                    "_open_absolute_folder",
                    wraps=scan_boundary._open_absolute_folder,
                ) as open_folder,
                open_scanned_file(file, (root,)) as stream,
            ):
                self.assertEqual(stream.read(), b"synthetic bytes")
            open_folder.assert_called_once_with(str(root))

    def test_checked_reader_does_not_switch_to_another_scanned_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            selected = base / "selected"
            other = base / "other"
            selected.mkdir()
            other.mkdir()
            (other / "photo.heic").write_bytes(b"synthetic bytes")
            alias = selected / "album"
            alias.symlink_to(other, target_is_directory=True)
            with (
                self.assertRaises(ValueError),
                open_scanned_file(alias / "photo.heic", (selected, other)),
            ):
                self.fail("the candidate must stay inside the original selected folder")

    def test_checked_reader_canonicalizes_only_the_parent_of_the_selected_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            album = root / "album"
            album.mkdir()
            file = album / "regular.heic"
            file.write_bytes(b"synthetic bytes")
            alias = root / "saved-album"
            alias.symlink_to(album, target_is_directory=True)
            requested = alias / file.name
            original_resolve = Path.resolve
            resolved = []

            def track(path, *args, **kwargs):
                resolved.append(path)
                return original_resolve(path, *args, **kwargs)

            with (
                mock.patch.object(Path, "resolve", new=track),
                open_scanned_file(requested, (root,)) as stream,
            ):
                self.assertEqual(stream.read(), b"synthetic bytes")
            self.assertIn(alias, resolved)
            self.assertNotIn(requested, resolved)

    def test_checked_reader_accepts_a_regular_file_only_under_its_selected_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "selected"
            root.mkdir()
            regular = root / "regular.heic"
            regular.write_bytes(b"synthetic bytes")
            for descriptor_walk in (True, False):
                if descriptor_walk and not scan_boundary._DESCRIPTOR_WALK:
                    continue
                with (
                    self.subTest(descriptor_walk=descriptor_walk),
                    mock.patch.object(scan_boundary, "_DESCRIPTOR_WALK", descriptor_walk),
                    open_scanned_file(regular, (root,)) as stream,
                ):
                    self.assertEqual(stream.read(), b"synthetic bytes")
            with self.assertRaises(ValueError), open_scanned_file(regular, ()):
                self.fail("a reader without a scanned root must not be opened")


class MetadataReportRouteTest(unittest.TestCase):
    """GET /api/metadata-report behind the scanned-folder guard."""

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

    @requires_heif
    def test_registered_saved_scan_keeps_existing_integrity_without_enumeration(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(server, "SCANNED_ROOTS", set()),
            mock.patch.object(server, "scan_directory_gen") as scan,
            mock.patch.object(server, "exif_scan_gen") as exif_scan,
            mock.patch.object(server, "count_media_gen") as count_media,
            mock.patch.object(server, "resolved_scan_file") as resolve_by_name,
            mock.patch.object(Path, "iterdir", side_effect=AssertionError("no folder enumeration")),
            mock.patch.object(os, "scandir", side_effect=AssertionError("no folder enumeration")),
        ):
            base = Path(tmp).resolve()
            root = base / "selected"
            nested = root / "album"
            nested.mkdir(parents=True)
            image = _heic(nested / "photo.heic")
            outside = _heic(base / "outside.heic")
            alias = root / "linked.heic"
            alias.symlink_to(outside)
            self.assertEqual(self.request("POST", "/api/register-root", {"dir": str(root)})[0], 200)
            status, data = self.request("GET", f"/api/integrity?path={quote(str(image))}")
            self.assertEqual(status, 200)
            self.assertEqual(
                json.loads(data), {"path": str(image), "integrity": "ok", "integrity_reason": None}
            )
            with mock.patch.object(server, "check_heic") as check:
                for refused in (outside, alias):
                    with self.subTest(path=refused):
                        status, _ = self.request(
                            "GET", f"/api/integrity?path={quote(str(refused))}"
                        )
                        self.assertEqual(status, 400)
                check.assert_not_called()
            scan.assert_not_called()
            exif_scan.assert_not_called()
            count_media.assert_not_called()
            resolve_by_name.assert_not_called()

    def request(self, method, path, payload=None, extra_headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {"Host": f"localhost:{self.port}", **(extra_headers or {})}
            body = json.dumps(payload).encode() if payload is not None else None
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_route_reports_and_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            photo = root / "photo.jpg"
            Image.new("RGB", (32, 24), color="red").save(photo, "JPEG", exif=_fake_exif())
            token = server._REPORT_SELECTIONS.remember(str(photo))
            self.assertTrue(token)

            status, body = self.request(
                "GET", "/api/metadata-report", extra_headers={"X-Fotonervic-Report": token}
            )
            self.assertEqual(status, 200)
            report = json.loads(body)
            self.assertEqual(report["integrity"], "ok")
            self.assertTrue(report["has_gps"])

            # No caller-supplied path is accepted, unknown tokens fail, and
            # a token in the URL is not accepted at all, so it cannot be
            # replayed from a request log.
            status, _ = self.request("GET", f"/api/metadata-report?path={quote(str(photo))}")
            self.assertEqual(status, 400)
            status, _ = self.request(
                "GET", "/api/metadata-report", extra_headers={"X-Fotonervic-Report": "nope"}
            )
            self.assertEqual(status, 400)
            status, _ = self.request("GET", f"/api/metadata-report?token={token}")
            self.assertEqual(status, 400)

            gif = root / "photo.gif"
            Image.new("RGB", (8, 8)).save(gif, "GIF")
            self.assertIsNone(server._REPORT_SELECTIONS.remember(str(gif)))

            # A file replaced after the scan no longer matches its token.
            Image.new("RGB", (16, 16), color="blue").save(photo, "JPEG")
            status, body = self.request(
                "GET", "/api/metadata-report", extra_headers={"X-Fotonervic-Report": token}
            )
            self.assertEqual(status, 400)
            self.assertIn("changed since the scan", json.loads(body)["error"])

    @requires_heif
    def test_existing_scan_and_report_route_work_for_heic(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo = _heic(Path(tmp) / "synthetic.heic")
            before = photo.read_bytes()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request("GET", f"/api/exif-scan?dir={quote(tmp)}")
                stream = conn.getresponse()
                self.assertEqual(stream.status, 200)
                for line in iter(stream.readline, b""):
                    if not line.startswith(b"data: "):
                        continue
                    event = json.loads(line[6:])
                    if event.get("type") == "exif_result":
                        result = event
                        break
                    if event.get("type") in ("complete", "cancelled", "error"):
                        self.fail("Scan ended without producing a HEIC result")
                else:
                    self.fail("No HEIC scan result")
            finally:
                conn.close()
            token = result["metadata_report_token"]
            status, body = self.request(
                "GET", "/api/metadata-report", extra_headers={"X-Fotonervic-Report": token}
            )
            self.assertEqual(status, 200)
            report = json.loads(body)
            self.assertTrue(report["has_gps"])
            self.assertFalse(report["export_supported"])
            self.assertEqual(photo.read_bytes(), before)
            self.assertEqual(list(Path(tmp).iterdir()), [photo])

    def test_request_log_redacts_query_token(self):
        fake = types.SimpleNamespace(address_string=lambda: "127.0.0.1")
        with self.assertLogs("backend.server", level="DEBUG") as logs:
            ScannerHandler.log_message(
                fake, '"GET /api/metadata-report?token=secret123 HTTP/1.1" %s', "200"
            )
        self.assertNotIn("secret123", "\n".join(logs.output))
        self.assertIn("token=<redacted>", "\n".join(logs.output))


class _CountingDict(dict):
    """Dict that counts iterations, to prove a path never scans it."""

    def __init__(self, *args):
        super().__init__(*args)
        self.iterations = 0

    def __iter__(self):
        self.iterations += 1
        return super().__iter__()

    def items(self):
        self.iterations += 1
        return super().items()

    def keys(self):
        self.iterations += 1
        return super().keys()

    def values(self):
        self.iterations += 1
        return super().values()


class ReportSelectionsTest(unittest.TestCase):
    def test_scan_larger_than_cache_keeps_every_token_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            photos = []
            for index in range(5):
                photo = root / f"photo{index}.jpg"
                Image.new("RGB", (8, 8)).save(photo, "JPEG")
                photos.append(photo)
            selections = ReportSelections()
            with mock.patch.object(metadata_report, "_MAX_SELECTIONS", 3):
                scan = selections.begin_scan()
                tokens = [selections.remember(str(photo), scan) for photo in photos]
                # The current scan exceeds the cache limit, and none of its
                # selections is evicted to make room for a later card.
                self.assertTrue(all(tokens))
                for token in tokens:
                    self.assertIsNotNone(selections.claim(token))
                # A later scan may evict the earlier scan's selections,
                # never its own.
                later = selections.begin_scan()
                later_tokens = [selections.remember(str(photo), later) for photo in photos[:3]]
                for token in later_tokens:
                    self.assertIsNotNone(selections.claim(token))
                self.assertIsNone(selections.claim(tokens[0]))

    def test_registering_past_the_limit_never_scans_active_entries(self):
        # Deterministic, not timing based: count iterations over the
        # active-scan storage while registering more cards after the
        # limit. Rebuilding the token map or hunting for an older entry
        # among the active ones would iterate it once per file.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            photos = []
            for index in range(8):
                photo = root / f"photo{index}.jpg"
                Image.new("RGB", (8, 8)).save(photo, "JPEG")
                photos.append(photo)
            selections = ReportSelections()
            with mock.patch.object(metadata_report, "_MAX_SELECTIONS", 3):
                scan = selections.begin_scan()
                tokens = [selections.remember(str(photo), scan) for photo in photos[:5]]
                selections._active = _CountingDict(selections._active)
                tokens += [selections.remember(str(photo), scan) for photo in photos[5:]]
                self.assertEqual(selections._active.iterations, 0)
                self.assertTrue(all(tokens))
                for token in tokens:
                    self.assertIsNotNone(selections.claim(token))

    def test_expired_selections_stop_claiming_and_free_the_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            photos = []
            for index in range(2):
                photo = root / f"photo{index}.jpg"
                Image.new("RGB", (8, 8)).save(photo, "JPEG")
                photos.append(photo)
            selections = ReportSelections()
            clock = [1000.0]
            with (
                mock.patch.object(metadata_report, "_MAX_SELECTIONS", 1),
                mock.patch.object(metadata_report.time, "monotonic", lambda: clock[0]),
            ):
                scan = selections.begin_scan()
                first = selections.remember(str(photos[0]), scan)
                self.assertIsNotNone(selections.claim(first))
                clock[0] += metadata_report._SELECTION_SECONDS + 1
                self.assertIsNone(selections.claim(first))
                # The expired entry was pruned, so a later scan's card
                # registers and claims normally at the same limit.
                later = selections.begin_scan()
                second = selections.remember(str(photos[1]), later)
                self.assertIsNotNone(selections.claim(second))


if __name__ == "__main__":
    unittest.main()
