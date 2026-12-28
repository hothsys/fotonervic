"""Every frame of a multi-frame image is decoded, not only the first (#145)."""

import io
import unittest

from PIL import Image

from backend.integrity.generic import check_generic_pillow_stream


def _frames(fmt):
    frames = [Image.effect_noise((64, 64), 40 + i * 10) for i in range(5)]
    buf = io.BytesIO()
    frames[0].save(buf, fmt, save_all=True, append_images=frames[1:])
    return buf.getvalue()


def _check(data):
    return check_generic_pillow_stream(io.BytesIO(data), len(data))[0]


class MultiFrame(unittest.TestCase):
    def test_intact_files_are_ok(self):
        for fmt in ("GIF", "TIFF"):
            with self.subTest(fmt):
                self.assertEqual(_check(_frames(fmt)), "ok")

    def test_cut_files_are_not_ok(self):
        for fmt in ("GIF", "TIFF"):
            data = _frames(fmt)
            for percent in (40, 60, 80, 95):
                with self.subTest(fmt, percent=percent):
                    cut = data[: len(data) * percent // 100]
                    self.assertIn(_check(cut), ("partial", "corrupt"))


if __name__ == "__main__":
    unittest.main()
