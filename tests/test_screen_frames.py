import io
import sys
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloudflared_quick_tunnel_screen import FrameEncoder


class FrameEncoderTests(unittest.TestCase):
    def test_changed_tiles_and_unchanged_pixels(self):
        encoder = FrameEncoder()
        first = Image.new("RGB", (390, 294))
        meta, full = encoder.encode(first, 75, 0)
        self.assertEqual(meta, {"seq": 1, "base": 0, "size": first.size})
        self.assertEqual(Image.open(io.BytesIO(full)).size, first.size)
        # The last tile includes only a sliver along the right and bottom edges.
        second = first.copy()
        ImageDraw.Draw(second).rectangle((384, 288, 389, 293), fill="white")
        meta, patch = encoder.encode(second, 75, 1)
        self.assertEqual(meta, {"seq": 2, "base": 1, "size": first.size, "tiles": [19]})
        self.assertLess(len(patch), len(full))
        atlas = Image.open(io.BytesIO(patch))
        self.assertEqual(atlas.size, (96, 96))
        self.assertGreater(atlas.getpixel((1, 1))[0], 220)
        self.assertEqual(encoder.encode(second.copy(), 90, 2), ({}, b""))

    def test_dense_resize_reset_and_recovery_use_full_frames(self):
        encoder = FrameEncoder()
        first = Image.new("RGB", (640, 480))
        dense = Image.new("RGB", first.size, "white")
        resized = dense.crop((0, 0, 550, 430))
        encoder.encode(first, 75, 0)
        for image, base in ((dense, 1), (resized, 2), (resized, 1)):
            meta, data = encoder.encode(image, 75, base)
            self.assertEqual(meta["base"], 0)
            self.assertNotIn("tiles", meta)
            self.assertEqual(Image.open(io.BytesIO(data)).size, image.size)
        encoder.reset()
        meta, data = encoder.encode(resized, 75, 4)
        self.assertEqual(meta["seq"], 5)
        self.assertEqual(meta["base"], 0)
        self.assertTrue(data)

    def test_legacy_viewers_receive_regular_jpeg(self):
        encoder = FrameEncoder()
        first = Image.new("RGB", (1024, 700))
        meta, data = encoder.encode(first, 75, None)
        self.assertEqual(meta, {})
        self.assertEqual(Image.open(io.BytesIO(data)).size, first.size)
        self.assertEqual(encoder.encode(first, 75, None), ({}, b""))
        second = first.copy()
        second.putpixel((4, 4), (255, 255, 255))
        meta, data = encoder.encode(second, 75, None)
        self.assertEqual(meta, {})
        self.assertEqual(Image.open(io.BytesIO(data)).size, first.size)
