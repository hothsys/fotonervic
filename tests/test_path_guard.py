"""Regression tests for fotonervic #84: the file endpoints only open scanned folders.

The thumbnail, preview, extract-preview, repair-jpeg and salvage-image
endpoints take a client-supplied path; integrity takes a server-issued
selection issued only for a checked file under a registered folder. They now refuse (400) any path outside a
folder that was scanned in this server run or registered again by the page for a
saved scan.

Stdlib unittest only. Run from the repo root: python3 -m unittest discover -s tests -v
"""

import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import server
from backend.server import AppServer, ScannerHandler


class PathGuardTest(unittest.TestCase):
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

    def setUp(self):
        server.SCANNED_ROOTS.clear()
        self.addCleanup(server.SCANNED_ROOTS.clear)
        server._REVEAL_ROOT_ALIASES.clear()
        self.addCleanup(server._REVEAL_ROOT_ALIASES.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / "scanned"
        self.other = base / "other"
        self.root.mkdir()
        self.other.mkdir()
        self.inside = self.root / "a.jpg"
        self.outside = self.other / "b.jpg"
        self.inside.write_bytes(b"x")
        self.outside.write_bytes(b"x")

    def request(self, method, path, payload=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            body = json.dumps(payload).encode() if payload is not None else None
            headers = {"Host": f"localhost:{self.port}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            return conn.getresponse().status
        finally:
            conn.close()

    def integrity(self, path):
        # Integrity consumes a server-issued selection (#131): opening the
        # row issues it after the checked containment test, then the
        # integrity route reads the checked snapshot.
        status = self.request("POST", "/api/integrity-selection", {"path": str(path)})
        return status

    def register(self, path):
        return self.request("POST", "/api/register-root", {"dir": str(path)})

    def test_nothing_is_served_before_a_folder_is_registered(self):
        self.assertEqual(self.integrity(self.inside), 400)

    def test_a_file_inside_a_registered_folder_is_served(self):
        self.assertEqual(self.register(self.root), 200)
        self.assertEqual(self.integrity(self.inside), 200)

    def test_a_file_outside_the_registered_folder_is_refused(self):
        self.register(self.root)
        self.assertEqual(self.integrity(self.outside), 400)

    def test_dotdot_cannot_step_out(self):
        self.register(self.root)
        sneaky = self.root / ".." / "other" / "b.jpg"
        self.assertEqual(self.integrity(sneaky), 400)

    def test_a_symlink_out_of_the_folder_is_refused(self):
        self.register(self.root)
        link = self.root / "link.jpg"
        os.symlink(self.outside, link)
        self.assertEqual(self.integrity(link), 400)

    def test_a_sibling_folder_with_the_same_prefix_is_refused(self):
        sibling = self.root.parent / "scanned-extra"
        sibling.mkdir()
        (sibling / "c.jpg").write_bytes(b"x")
        self.register(self.root)
        self.assertEqual(self.integrity(sibling / "c.jpg"), 400)

    def test_register_root_refuses_a_missing_folder_and_a_file(self):
        self.assertEqual(self.register(self.root / "nope"), 400)
        self.assertEqual(self.register(self.inside), 400)
        self.assertEqual(self.request("POST", "/api/register-root", {}), 400)

    def test_a_scan_registers_its_folder(self):
        with mock.patch("backend.server.scan_directory_gen", lambda root, cancel: iter(())):
            self.request("GET", f"/api/scan?dir={quote(str(self.root))}")
        self.assertEqual(self.integrity(self.inside), 200)

    def test_the_post_endpoints_refuse_a_path_outside(self):
        self.register(self.root)
        for route in ("/api/extract-preview", "/api/repair-jpeg", "/api/salvage-image"):
            with self.subTest(route=route):
                self.assertEqual(self.request("POST", route, {"filepath": str(self.outside)}), 400)

    def test_reveal_refuses_unscanned_paths_before_calling_the_opener(self):
        with mock.patch.object(server.subprocess, "Popen") as opener:
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(self.inside)}), 400)
            self.assertEqual(self.register(self.root), 200)
            alias = self.root / "linked.jpg"
            alias.symlink_to(self.outside)
            for target in (self.outside, alias):
                with self.subTest(path=target):
                    self.assertEqual(
                        self.request("POST", "/api/reveal", {"path": str(target)}), 400
                    )
            opener.assert_not_called()

    def test_reveal_rejects_a_foreign_target_before_filesystem_checks(self):
        self.assertEqual(self.register(self.root), 200)
        with (
            mock.patch.object(server.os.path, "realpath", wraps=os.path.realpath) as canonical,
            mock.patch.object(server.os.path, "exists", wraps=os.path.exists) as exists,
            mock.patch.object(server.subprocess, "Popen") as opener,
        ):
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(self.outside)}), 400)
        self.assertNotIn(mock.call(str(self.outside)), canonical.call_args_list)
        self.assertNotIn(mock.call(str(self.outside)), exists.call_args_list)
        opener.assert_not_called()

    def test_reveal_keeps_a_registered_saved_folder_alias_without_rescanning(self):
        alias = self.root.parent / "saved-folder"
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.register(alias), 200)
        with (
            mock.patch.object(server.sys, "platform", "darwin"),
            mock.patch.object(server.subprocess, "Popen") as opener,
        ):
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(alias)}), 200)
            self.assertEqual(
                self.request("POST", "/api/reveal", {"path": str(alias / self.inside.name)}), 200
            )
        self.assertEqual(
            opener.call_args_list,
            [
                mock.call(["/usr/bin/open", "-b", "com.apple.finder", str(self.root)], shell=False),
                mock.call(["/usr/bin/open", "-R", str(self.inside)], shell=False),
            ],
        )

    def test_reveal_refuses_an_alias_that_moved_after_registration(self):
        alias = self.root.parent / "saved-folder"
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.register(alias), 200)
        alias.unlink()
        alias.symlink_to(self.other, target_is_directory=True)
        with (
            mock.patch.object(server.os.path, "exists", wraps=os.path.exists) as exists,
            mock.patch.object(server.subprocess, "Popen") as opener,
        ):
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(alias)}), 400)
        self.assertNotIn(mock.call(str(self.other)), exists.call_args_list)
        opener.assert_not_called()

    def test_reveal_still_opens_a_scanned_file_and_the_scanned_folder(self):
        self.assertEqual(self.register(self.root), 200)
        with (
            mock.patch.object(server.sys, "platform", "darwin"),
            mock.patch.object(server.subprocess, "Popen") as opener,
        ):
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(self.inside)}), 200)
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(self.root)}), 200)
        self.assertEqual(
            opener.call_args_list,
            [
                mock.call(["/usr/bin/open", "-R", str(self.inside)], shell=False),
                mock.call(["/usr/bin/open", "-b", "com.apple.finder", str(self.root)], shell=False),
            ],
        )

    def test_reveal_keeps_links_to_existing_files_inside_the_scanned_folder(self):
        self.assertEqual(self.register(self.root), 200)
        alias = self.root / "album shortcut.jpg"
        alias.symlink_to(self.inside)
        with (
            mock.patch.object(server.sys, "platform", "darwin"),
            mock.patch.object(server.subprocess, "Popen") as opener,
        ):
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(alias)}), 200)
        opener.assert_called_once_with(["/usr/bin/open", "-R", str(self.inside)], shell=False)

    def test_reveal_keeps_the_path_separate_from_the_platform_command(self):
        win_folder = PureWindowsPath(r"C:\Scanned Folder")
        win_file = win_folder / "Photo, Lake.jpg"
        for platform, target, is_file, argv in (
            ("win32", win_file, True, ["explorer", "/select,", str(win_file)]),
            ("win32", win_folder, False, ["explorer", str(win_folder)]),
            ("linux", self.inside, True, ["xdg-open", str(self.root)]),
            ("linux", self.root, False, ["xdg-open", str(self.root)]),
        ):
            with (
                self.subTest(platform=platform, is_file=is_file),
                mock.patch.object(server.sys, "platform", platform),
                mock.patch.object(server.subprocess, "Popen") as opener,
            ):
                server._reveal_in_file_manager(target, is_file)
                opener.assert_called_once_with(argv, shell=False)

    def test_reveal_uses_checked_kind_without_reopening_for_classification(self):
        self.assertEqual(self.register(self.root), 200)
        with (
            mock.patch.object(server.sys, "platform", "darwin"),
            mock.patch.object(server.os.path, "isfile", wraps=os.path.isfile) as isfile,
            mock.patch.object(server.subprocess, "Popen") as opener,
        ):
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(self.inside)}), 200)
        self.assertNotIn(mock.call(str(self.inside)), isfile.call_args_list)
        opener.assert_called_once_with(["/usr/bin/open", "-R", str(self.inside)], shell=False)

    def test_reveal_rejects_unexpected_link_metadata_before_opening(self):
        self.assertEqual(self.register(self.root), 200)
        path_lstat = os.lstat

        def checked_stat(path, *args, **kwargs):
            if path == str(self.inside):
                return types.SimpleNamespace(st_mode=stat.S_IFLNK)
            return path_lstat(path, *args, **kwargs)

        with (
            mock.patch.object(os, "lstat", new=checked_stat),
            mock.patch.object(server.subprocess, "Popen") as opener,
        ):
            self.assertEqual(self.request("POST", "/api/reveal", {"path": str(self.inside)}), 400)
        opener.assert_not_called()

    def test_reveal_keeps_not_found_response_for_missing_target(self):
        self.assertEqual(self.register(self.root), 200)
        with mock.patch.object(server.subprocess, "Popen") as opener:
            self.assertEqual(
                self.request("POST", "/api/reveal", {"path": str(self.root / "missing.jpg")}), 404
            )
        opener.assert_not_called()

    def test_thumbnail_and_preview_refuse_a_path_outside(self):
        self.register(self.root)
        for route in ("/api/thumbnail", "/api/preview"):
            with self.subTest(route=route):
                self.assertEqual(
                    self.request("GET", f"{route}?path={quote(str(self.outside))}"), 400
                )


if __name__ == "__main__":
    unittest.main()
