import tempfile
import threading
import unittest
from pathlib import Path

from backend.scan import count_media_gen, scan_directory_gen


class LinkedFolderTests(unittest.TestCase):
    def test_count_and_scan_report_folders_they_do_not_enter(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            root = Path(tmp)
            (Path(other) / "behind.jpg").write_bytes(b"x")
            (root / "normal").mkdir()
            (root / "normal" / "seen.jpg").write_bytes(b"x")
            (root / "normal" / "link").symlink_to(other, target_is_directory=True)
            count = list(count_media_gen(tmp, threading.Event()))[-1]
            self.assertEqual((count["photos"], count["skipped_links"]), (1, 1))
            events = list(scan_directory_gen(tmp, threading.Event()))
            total = next(e for e in events if e["type"] == "total")
            self.assertEqual(total["total"], 1)
            self.assertEqual(events[-1]["skipped_links"], ["normal/link"])


if __name__ == "__main__":
    unittest.main()
