import io
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloudflared_quick_tunnel_screen import DesktopStream, FrameEncoder


class FrameEncoderTests(unittest.TestCase):
    def test_webp_keeps_large_partial_updates_sparse(self):
        encoder = FrameEncoder()
        if not encoder.webp:
            self.skipTest("Pillow WebP encoder unavailable")
        first = Image.new("RGB", (1920, 1080), "black")
        encoder.encode(first, 45, 0, "webp")
        changed = first.copy()
        for index in range(90):
            x, y = index % 20 * 96, index // 20 * 96
            changed.paste("white", (x + 8, y + 8, x + 26, y + 26))
        metadata, data = encoder.encode(changed, 45, 1, "webp")
        self.assertEqual(metadata["base"], 1)
        self.assertEqual(len(metadata["tiles"]), 90)
        self.assertEqual(metadata["codec"], "webp")
        self.assertLess(len(data), len(encoder.jpeg(changed, 76)))
        self.assertEqual(encoder.encode(changed, 45, 2, "webp"), ({}, b""))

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


class DesktopStreamTests(unittest.TestCase):
    @patch("cloudflared_quick_tunnel_screen.packet")
    @patch("cloudflared_quick_tunnel_screen.send")
    @patch("cloudflared_quick_tunnel_screen.time.monotonic")
    def test_pipelined_frames_stop_at_credit_and_resume_with_fresh_capture(self, clock, send, packet):
        clock.return_value = 10
        stream = DesktopStream({"selection": 1, "width": 640, "quality": 76, "window": 2}, FrameEncoder())
        capture = Mock(side_effect=[Image.new("RGB", (640, 480), color) for color in ("red", "green", "blue", "white")])
        for now in (10, 10.04, 10.08):
            clock.return_value = now
            stream.tick(capture, Mock(), False)
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(list(stream.pending), [1, 2])
        stream.acknowledge({"selection": 2, "seq": 1})
        self.assertEqual(list(stream.pending), [1, 2])
        stream.acknowledge({"selection": 1, "seq": 1})
        stream.tick(capture, Mock(), False)
        self.assertEqual(list(stream.pending), [2, 3])
        stream.acknowledge({"selection": 1, "seq": 2, "resync": True})
        clock.return_value = 10.12
        stream.tick(capture, Mock(), False)
        self.assertEqual(send.call_args.args[0]["base"], 0)
        self.assertEqual(send.call_args.args[0]["selection"], 1)
        self.assertEqual(packet.call_count, 4)

    @patch("cloudflared_quick_tunnel_screen.packet")
    @patch("cloudflared_quick_tunnel_screen.send")
    @patch("cloudflared_quick_tunnel_screen.time.monotonic")
    def test_idle_heartbeat_has_no_pixel_payload(self, clock, send, packet):
        clock.return_value = 5
        stream = DesktopStream({"selection": 1, "width": 640, "quality": 76, "window": 4}, FrameEncoder())
        capture = Mock(return_value=Image.new("RGB", (640, 480)))
        stream.tick(capture, Mock(), False)
        stream.acknowledge({"selection": 1, "seq": 1})
        clock.return_value = 7
        stream.tick(capture, Mock(), False)
        self.assertEqual(send.call_args.args[0], {"type": "desktop-stream-idle", "selection": 1})
        self.assertEqual(packet.call_count, 1)
