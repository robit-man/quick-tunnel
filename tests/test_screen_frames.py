import io
import random
import sys
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageChops, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloudflared_quick_tunnel_screen import DesktopStream, FrameEncoder, ScreenContentEncoder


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


class ScreenContentTests(unittest.TestCase):
    def setUp(self):
        encoder = FrameEncoder()
        if not encoder.webp:
            self.skipTest("Pillow WebP encoder unavailable")
        self.content = ScreenContentEncoder(encoder, True)

    def apply(self, canvas, plan):
        meta = plan.metadata
        atlas = None
        if meta["codec"].startswith("rgb-"):
            raw = bytearray(zlib.decompress(plan.payload))
            width, height = meta["atlasSize"]
            if meta["codec"] == "rgb-sub":
                for row in range(height):
                    for i in range(row * width * 3 + 3, (row + 1) * width * 3):
                        raw[i] = (raw[i] + raw[i - 3]) % 256
            atlas = Image.frombytes("RGB", (width, height), bytes(raw))
        elif meta["codec"] != "copy":
            atlas = Image.open(io.BytesIO(plan.payload)).convert("RGB")
        if meta["base"] == 0:
            canvas = atlas.resize(meta["size"]) if meta.get("overview") else atlas
        else:
            previous = canvas.copy()
            for sx, sy, x, y, w, h in meta.get("copies", []):
                canvas.paste(previous.crop((sx, sy, sx + w, sy + h)), (x, y))
            for x, y, w, h, sx, sy in meta.get("rects", []):
                canvas.paste(atlas.crop((sx, sy, sx + w, sy + h)), (x, y))
        self.content.commit(plan)
        return canvas

    def test_budgeted_overview_recovers_every_native_pixel_with_cursor_motion(self):
        size = (640, 480)
        image = Image.new("RGB", size, "#20252a")
        draw = ImageDraw.Draw(image)
        for y in range(0, 480, 16):
            draw.text((3, y), f"Terminal output {y:04d}", fill="white")
        noise = random.Random(12).randbytes(320 * 480 * 3)
        image.paste(Image.frombytes("RGB", (320, 480), noise), (320, 0))
        budget = 48 * 1024
        plan = self.content.plan(image, budget, 38)
        self.assertTrue(plan.metadata["overview"])
        self.assertEqual(plan.metadata["size"], size)
        canvas = self.apply(None, plan)
        for step in range(100):
            image.putpixel((10, 10), (step, 255, 0))
            plan = self.content.plan(image, budget, 38)
            if plan:
                self.assertLessEqual(len(plan.payload), budget)
                canvas = self.apply(canvas, plan)
            if not self.content.approximate:
                break
        self.assertFalse(self.content.approximate)
        self.assertIsNone(ImageChops.difference(canvas, image).getbbox())
        self.assertIsNone(self.content.plan(image, budget, 38))
        image.paste("red", (42, 12, 48, 18))
        plan = self.content.plan(image, budget, 38)
        self.assertEqual(plan.metadata["rects"], [(42, 12, 6, 6, 0, 0)])
        self.assertLess(len(plan.payload), 50)
        canvas = self.apply(canvas, plan)
        self.assertIsNone(ImageChops.difference(canvas, image).getbbox())

    def test_scrolling_reuses_exact_previous_pixels(self):
        size = (640, 480)
        image = Image.new("RGB", size, "#101418")
        draw = ImageDraw.Draw(image)
        for row in range(30):
            for col in range(4):
                draw.text((col * 160, row * 16), f"line {row:02d} col {col:02d}", fill="white")
        budget = 48 * 1024
        canvas = self.apply(None, self.content.plan(image, budget, 55))
        while self.content.approximate:
            canvas = self.apply(canvas, self.content.plan(image, budget, 55))
        moved = Image.new("RGB", size, "#101418")
        moved.paste(image.crop((0, 32, 640, 480)), (0, 0))
        plan = self.content.plan(moved, budget, 55)
        self.assertTrue(plan.metadata.get("copies"))
        self.assertLess(len(plan.payload), 2000)
        canvas = self.apply(canvas, plan)
        self.assertIsNone(ImageChops.difference(canvas, moved).getbbox())

    @patch("cloudflared_quick_tunnel_screen.time.monotonic")
    def test_dense_transitions_skip_lossless_work_and_restore_exact_detail(self, clock):
        size = (1280, 720)
        budget = 48 * 1024
        clock.return_value = 10
        image = Image.new("RGB", size, "#202633")
        canvas = self.apply(None, self.content.plan(image, budget, 38))
        for step in range(10):
            clock.return_value += .025
            image = Image.new("RGB", size, "white" if step % 2 == 0 else "#202633")
            draw = ImageDraw.Draw(image)
            for row in range(0, 720, 20):
                draw.text((10, row), f"Page {step} line {row}", fill="red")
            with patch.object(self.content, "exact_image", side_effect=AssertionError("Motion attempted lossless encoding")):
                plan = self.content.plan(image, budget, 38)
            self.assertTrue(plan.metadata["motion"])
            self.assertTrue(plan.metadata["overview"])
            self.assertEqual(plan.metadata["base"], 0)
            self.assertEqual(plan.metadata["size"], size)
            self.assertLessEqual(len(plan.payload), 6 * 1024)
            self.assertLess(Image.open(io.BytesIO(plan.payload)).width, size[0])
            canvas = self.apply(canvas, plan)
        self.assertIsNone(self.content.plan(image, budget, 38))
        clock.return_value += .15
        self.assertIsNone(self.content.plan(image, budget, 38, allow_refinement=False))
        for _ in range(100):
            plan = self.content.plan(image, budget, 38)
            if plan is None:
                break
            self.assertGreater(plan.metadata["base"], 0)
            canvas = self.apply(canvas, plan)
        self.assertFalse(self.content.approximate)
        self.assertIsNone(ImageChops.difference(canvas, image).getbbox())

    def test_broad_changes_with_identical_background_use_preview(self):
        size = (1280, 720)
        budget = 48 * 1024
        first = Image.new("RGB", size, "#ededed")
        second = first.copy()
        for y in range(40, 680, 32):
            for x in range(40, 1240, 40):
                ImageDraw.Draw(first).rectangle((x, y, x + 18, y + 12), fill="#303030")
                ImageDraw.Draw(second).rectangle((x + 20, y + 14, x + 38, y + 26), fill="#303030")
        # A page change can touch much of the viewport while leaving the pale
        # background and margins unchanged.
        self.content.commit(self.content.plan(first, budget, 38))
        plan = self.content.plan(second, budget, 38)
        self.assertTrue(plan.metadata["motion"])
        self.assertLessEqual(len(plan.payload), 6 * 1024)


class DesktopStreamTests(unittest.TestCase):
    @patch("cloudflared_quick_tunnel_screen.packet")
    @patch("cloudflared_quick_tunnel_screen.send")
    @patch("cloudflared_quick_tunnel_screen.time.monotonic")
    def test_refinement_leaves_credit_for_immediate_scene_change(self, clock, send, packet):
        clock.return_value = 10
        encoder = FrameEncoder()
        if not encoder.webp:
            self.skipTest("Pillow WebP encoder unavailable")
        stream = DesktopStream({"selection": 1, "width": 640, "quality": 38, "window": 2,
                                "codec": "webp", "maxBytes": 48 * 1024, "content": 1, "deflate": True}, encoder)
        first = Image.frombytes("RGB", (640, 480), random.Random(4).randbytes(640 * 480 * 3))
        capture = Mock(return_value=first)
        stream.tick(capture, Mock(), False)
        self.assertTrue(send.call_args.args[0]["overview"])
        self.assertEqual(list(stream.pending), [1])
        clock.return_value = 10.04
        stream.tick(capture, Mock(), False)
        self.assertEqual(packet.call_count, 1)
        self.assertEqual(list(stream.pending), [1])
        capture.return_value = Image.new("RGB", first.size, "white")
        clock.return_value = 10.08
        stream.tick(capture, Mock(), False)
        self.assertEqual(list(stream.pending), [1, 2])
        self.assertTrue(send.call_args.args[0]["motion"])
        self.assertLessEqual(send.call_args.args[0]["bytes"], 6 * 1024)
        self.assertEqual(stream.width, 640)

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
