#!/usr/bin/python3
"""Enroll a desktop provider for the desktop channel of a signed-in TTY."""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import ipaddress
import io
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

# The package installs this command in bin and its provider module in libexec.
module_dir = Path(__file__).resolve().parent
sys.path.insert(0, str(module_dir))
sys.path.append(str(module_dir.parent / "libexec"))
from cloudflared_quick_tunnel_guac import (  # noqa: E402
    CLIPBOARD_CHUNK, CLIPBOARD_LIMIT, ProviderError, check_clipboard, clipboard_chunk,
    rdp_cert_fingerprint, serve as guac_serve,
)
from cloudflared_quick_tunnel_desktop_session import DesktopSessionError, check_session, discover  # noqa: E402
from cloudflared_quick_tunnel_wayland import WaylandError, WaylandScreen  # noqa: E402
from cloudflared_quick_tunnel_audio import AUDIO_MESSAGES, DesktopAudio  # noqa: E402

MAX_FRAME = 4 * 1024 * 1024
MAX_PIXELS = 4096 * 4096
TILE_SIZE = 96
ATLAS_COLUMNS = 8
MAX_DIRTY_TILES = 64
SPARSE_TILE_LIMIT = 512
STREAM_HEARTBEAT = 1.5
KEYS = {
    "ArrowLeft": "Left", "ArrowRight": "Right", "ArrowUp": "Up", "ArrowDown": "Down",
    "Enter": "Return", "Backspace": "BackSpace", "PageUp": "Prior", "PageDown": "Next",
    "Space": "space", "Escape": "Escape", "Tab": "Tab", "Home": "Home", "End": "End",
    "Delete": "Delete", "Insert": "Insert", "CapsLock": "Caps_Lock",
    "ShiftLeft": "Shift_L", "ShiftRight": "Shift_R", "ControlLeft": "Control_L",
    "ControlRight": "Control_R", "AltLeft": "Alt_L", "AltRight": "Alt_R",
    "MetaLeft": "Super_L", "MetaRight": "Super_R",
    "Minus": "minus", "Equal": "equal", "BracketLeft": "bracketleft",
    "BracketRight": "bracketright", "Backslash": "backslash", "Semicolon": "semicolon",
    "Quote": "apostrophe", "Backquote": "grave", "Comma": "comma", "Period": "period",
    "Slash": "slash",
}


class ScreenError(Exception):
    pass


class NoEnrollment(ScreenError):
    pass


class FrameEncoder:
    """Keep one raw reference frame for the last transmitted revision."""

    def __init__(self):
        from PIL import Image, ImageChops, features

        self.Image, self.ImageChops = Image, ImageChops
        self.webp = features.check("webp")
        self.sequence = 0
        self.reset()

    def reset(self):
        self.previous = None
        self.quality = None

    @staticmethod
    def jpeg(image, quality):
        output = io.BytesIO()
        image.save(output, "JPEG", quality=quality)
        frame = output.getvalue()
        if len(frame) > MAX_FRAME:
            raise ScreenError("The encoded frame is too large.")
        return frame

    def changed_tiles(self, image, limit=MAX_DIRTY_TILES, fraction=45):
        if self.previous is image:
            return []
        difference = self.ImageChops.difference(self.previous, image)
        bounds = difference.getbbox()
        if bounds is None:
            return []
        width, height = image.size
        columns = (width + TILE_SIZE - 1) // TILE_SIZE
        area = 0
        regions = []
        for y in range(bounds[1] // TILE_SIZE * TILE_SIZE, bounds[3], TILE_SIZE):
            for x in range(bounds[0] // TILE_SIZE * TILE_SIZE, bounds[2], TILE_SIZE):
                box = x, y, min(x + TILE_SIZE, width), min(y + TILE_SIZE, height)
                if difference.crop(box).getbbox() is None:
                    continue
                regions.append((y // TILE_SIZE * columns + x // TILE_SIZE, box))
                area += (box[2] - x) * (box[3] - y)
                if len(regions) > limit or area * 100 > width * height * fraction:
                    return None
        return regions

    def encode(self, image, quality, base, codec="jpeg", fast_dense=False):
        if image is None:
            return {}, b""
        compatible = self.previous is not None and self.previous.size == image.size
        revision = type(base) is int
        regions = None
        if compatible and revision and base == self.sequence:
            regions = self.changed_tiles(image, SPARSE_TILE_LIMIT, 85) if codec == "webp" and self.webp else self.changed_tiles(image)
            if regions == []:
                return {}, b""
        elif compatible and not revision and quality == self.quality:
            if self.previous is image or self.ImageChops.difference(self.previous, image).getbbox() is None:
                return {}, b""

        metadata = {}
        if revision:
            metadata = {"seq": self.sequence + 1, "base": 0, "size": image.size}
        output = image
        if regions:
            columns = min(ATLAS_COLUMNS, len(regions))
            rows = (len(regions) + columns - 1) // columns
            output = self.Image.new("RGB", (columns * TILE_SIZE, rows * TILE_SIZE))
            for index, (_, box) in enumerate(regions):
                output.paste(image.crop(box), (index % columns * TILE_SIZE, index // columns * TILE_SIZE))
            metadata.update(base=self.sequence, tiles=[tile for tile, _ in regions])
        webp = codec == "webp" and self.webp
        if webp and fast_dense and output.width * output.height > 256 * 1024:
            # JPEG's inexpensive encoder is preferable for dense photographic
            # motion; flat desktop regions remain much smaller with WebP.
            sample = output.resize((64, 36), self.Image.Resampling.NEAREST)
            webp = sample.getcolors(128) is not None
        if webp:
            compressed = io.BytesIO()
            # Small flat-colour dirty regions can preserve exact text pixels
            # at a lower cost than a lossy full-screen JPEG.
            lossless = output.width * output.height <= 2 * 1024 * 1024 and output.getcolors(256) is not None
            output.save(compressed, "WEBP", quality=quality, method=1 if lossless else 0, lossless=lossless)
            frame = compressed.getvalue()
            if len(frame) > MAX_FRAME:
                raise ScreenError("The encoded frame is too large.")
            metadata["codec"] = "webp"
        else:
            frame = self.jpeg(output, quality)
        self.sequence += 1
        self.previous, self.quality = image, quality
        return metadata, frame


@dataclass
class ContentFrame:
    metadata: dict
    payload: bytes
    image: object
    reference: object
    updates: list
    approximate: set


class ScreenContentEncoder:
    """A native-size reference with exact rectangular updates and progressive detail."""

    TILE = 64
    MAX_RECTS = 128

    def __init__(self, encoder, deflate):
        self.encoder = encoder
        self.Image, self.ImageChops = encoder.Image, encoder.ImageChops
        self.deflate = deflate
        self.reset()

    def reset(self):
        self.reference = None
        self.approximate = set()
        self.refine_order = []
        self.bytes_per_pixel = .18
        self.motion_density = .12
        self.motion_at = float('-inf')

    def moving(self):
        return time.monotonic() - self.motion_at < .12

    def boxes(self, size):
        width, height = size
        return [(x, y, min(x + self.TILE, width), min(y + self.TILE, height))
                for y in range(0, height, self.TILE) for x in range(0, width, self.TILE)]

    def exact_image(self, image, refine=False):
        output = io.BytesIO()
        image.save(output, "WEBP", lossless=True, method=2 if refine else 1, quality=70 if refine else 55)
        best = "webp", output.getvalue()
        # Small regions can have less overhead as an entropy-coded RGB raster.
        pixels = image.width * image.height
        if self.deflate and pixels <= 128 * 1024 and (pixels <= 16 * 1024 or len(best[1]) <= pixels):
            raw = zlib.compress(image.tobytes(), 6)
            if len(raw) < len(best[1]):
                best = "rgb-deflate", raw
            left = self.ImageChops.offset(image, 1, 0)
            left.paste((0, 0, 0), (0, 0, 1, image.height))
            residual = zlib.compress(self.ImageChops.subtract_modulo(image, left).tobytes(), 6)
            if len(residual) < len(best[1]):
                best = "rgb-sub", residual
        return best

    def overview(self, image, budget, quality):
        # The logical canvas stays native-sized. Only this temporary preview
        # is rescaled; subsequent updates replace its pixels at full resolution.
        sample = image.resize((64, 36), self.Image.Resampling.NEAREST)
        if sample.getcolors(256) is not None:
            codec, exact = self.exact_image(image)
            if len(exact) <= budget:
                return self.full_plan(image, codec, exact, False)
        width, height = image.size
        preview_width = min(width, max(360, int((budget / .07 * width / height) ** .5)))
        quality = max(38, min(65, quality))
        while True:
            preview = image if preview_width == width else image.resize(
                (preview_width, max(1, round(height * preview_width / width))), self.Image.Resampling.BILINEAR)
            output = io.BytesIO()
            preview.save(output, "JPEG", quality=quality, subsampling=0)
            payload = output.getvalue()
            if len(payload) <= budget or preview_width <= 160:
                return self.full_plan(image, "jpeg", payload, True)
            preview_width = max(160, int(preview_width * max(.55, min(.85, (budget / len(payload)) ** .5))))
            quality = max(30, quality - 4)

    def motion_preview(self, image, budget, quality):
        # Dense transitions must fit in a single small delivery. Skip native
        # compression, palette analysis and high-quality chroma during motion.
        width, height = image.size
        scale = min(1, (budget * .8 / (self.motion_density * width * height)) ** .5)
        quality = max(18, min(32, quality - 14))
        while True:
            size = max(1, int(width * scale)), max(1, int(height * scale))
            preview = image.resize(size, self.Image.Resampling.BOX)
            output = io.BytesIO()
            preview.save(output, "JPEG", quality=quality, subsampling=2)
            payload = output.getvalue()
            if len(payload) <= budget:
                density = len(payload) / (size[0] * size[1])
                self.motion_density = max(.04, min(.6, .6 * self.motion_density + .4 * density))
                return self.full_plan(image, "jpeg", payload, True, motion=True)
            scale *= max(.35, min(.8, (budget / len(payload)) ** .5 * .85))
            quality = max(12, quality - 4)

    def motion_changes(self, image, reference):
        # The sampled occupancy detects page switches even when both pages
        # have the same background. The native dirty scan is much more costly.
        size = (128, 128)
        current = image.resize(size, self.Image.Resampling.NEAREST)
        previous = reference.resize(size, self.Image.Resampling.NEAREST)
        changed = self.ImageChops.difference(previous, current).convert("L").point(lambda n: 255 if n >= 16 else 0)
        fraction = changed.histogram()[255] / (size[0] * size[1])
        coverage = sum(changed.resize((16, 16), self.Image.Resampling.BOX).histogram()[20:]) / 256
        return fraction >= .28 or (fraction >= .09 and coverage >= .48) or (self.moving() and fraction >= .035 and coverage >= .20)

    def full_plan(self, image, codec, payload, overview, motion=False):
        metadata = {"seq":self.encoder.sequence + 1, "base":0, "size":image.size, "codec":codec}
        if overview:
            metadata["overview"] = True
        if motion:
            metadata["motion"] = True
        if codec.startswith("rgb-"):
            metadata["atlasSize"] = image.size
        approximate = set(range(len(self.boxes(image.size)))) if overview else set()
        return ContentFrame(metadata, payload, image, None, [], approximate)

    def scroll_copies(self, image, reference):
        """Find exact vertically displaced bands, including smooth terminal scrolling."""
        width, height = image.size
        copies = []
        band_width = max(128, (width + 3) // 4)
        # Estimate vertical offsets from narrow sampled rows before copying
        # native bands. Most page switches have no coherent displacement.
        sample_width = min(width, 256)
        old_sample = reference.resize((sample_width, height), self.Image.Resampling.NEAREST)
        new_sample = image.resize((sample_width, height), self.Image.Resampling.NEAREST)
        for left in range(0, width, band_width):
            right = min(left + band_width, width)
            sample_left = left * sample_width // width
            sample_right = max(sample_left + 1, right * sample_width // width)
            stride = (sample_right - sample_left) * 3
            old = old_sample.crop((sample_left, 0, sample_right, height)).tobytes()
            new = new_sample.crop((sample_left, 0, sample_right, height)).tobytes()
            positions = {}
            for index in range(height):
                row = old[index * stride:(index + 1) * stride]
                positions[row] = index if row not in positions else None
            votes = Counter()
            for index in range(height):
                row = new[index * stride:(index + 1) * stride]
                candidate = positions.get(row)
                if candidate is not None and 0 < abs(index - candidate) <= height // 2:
                    votes[index - candidate] += 1
            if not votes:
                continue
            offset, count = votes.most_common(1)[0]
            if count < 8:
                continue
            stride = (right - left) * 3
            old = reference.crop((left, 0, right, height)).tobytes()
            new = image.crop((left, 0, right, height)).tobytes()
            old_rows = [old[y * stride:(y + 1) * stride] for y in range(height)]
            new_rows = [new[y * stride:(y + 1) * stride] for y in range(height)]
            start = max(offset, 0)
            stop = min(height, height + offset)
            y = start
            while y < stop:
                if new_rows[y] != old_rows[y - offset]:
                    y += 1
                    continue
                begin = y
                changed = False
                while y < stop and new_rows[y] == old_rows[y - offset]:
                    changed |= new_rows[y] != old_rows[y]
                    y += 1
                if changed and y - begin >= 16:
                    copies.append((left, begin - offset, left, begin, right - left, y - begin))
                    if len(copies) >= 64:
                        return copies
        return copies

    def dirty(self, image, reference, boxes):
        difference = self.ImageChops.difference(reference, image)
        bounds = difference.getbbox()
        if bounds is None:
            return [], 0
        rects, area = [], 0
        for index, (x, y, right, bottom) in enumerate(boxes):
            if right <= bounds[0] or x >= bounds[2] or bottom <= bounds[1] or y >= bounds[3]:
                continue
            changed = difference.crop((x, y, right, bottom)).getbbox()
            if changed is None:
                continue
            rect = (x + changed[0], y + changed[1], x + changed[2], y + changed[3])
            area += (rect[2] - rect[0]) * (rect[3] - rect[1])
            rects.append((index, boxes[index] if index in self.approximate else rect))
        return rects, area

    def pack(self, image, updates, refine):
        # Tight shelves preserve small glyph/cursor updates without padding
        # every update to the full tile dimensions.
        area = sum((r[2] - r[0]) * (r[3] - r[1]) for _, r in updates)
        width = min(768, max(max(r[2] - r[0] for _, r in updates), int((area * 1.5) ** .5)))
        x = y = row_height = used_width = 0
        rects = []
        for _, (left, top, right, bottom) in sorted(updates, key=lambda pair: pair[1][3] - pair[1][1], reverse=True):
            w, h = right - left, bottom - top
            if x and x + w > width:
                x, y, row_height = 0, y + row_height, 0
            rects.append((left, top, w, h, x, y))
            x += w
            used_width = max(used_width, x)
            row_height = max(row_height, h)
        atlas = self.Image.new("RGB", (used_width, y + row_height))
        for left, top, w, h, x, y in rects:
            atlas.paste(image.crop((left, top, left + w, top + h)), (x, y))
        codec, payload = self.exact_image(atlas, refine)
        return codec, payload, atlas.size, rects, area

    def plan(self, image, budget, quality, *, motion_budget=None, allow_refinement=True):
        if image is None:
            return None
        motion_budget = min(budget, motion_budget or max(2048, min(12 * 1024, budget // 8)))
        if self.reference is None or self.reference.size != image.size:
            if self.encoder.sequence:
                return self.motion_preview(image, motion_budget, quality)
            return self.overview(image, budget, quality)
        boxes = self.boxes(image.size)
        reference = self.reference
        copies = []
        pixels = image.width * image.height
        broad_change = self.motion_changes(image, reference)
        if broad_change and self.approximate:
            return self.motion_preview(image, motion_budget, quality)
        if broad_change:
            copies = self.scroll_copies(image, reference)
            if not copies:
                return self.motion_preview(image, motion_budget, quality)
        else:
            dirty, area = self.dirty(image, reference, boxes)
            if not self.approximate and len(dirty) >= 20 and area >= pixels * .04:
                copies = self.scroll_copies(image, reference)
        if copies:
            working = reference.copy()
            for sx, sy, dx, dy, w, h in copies:
                working.paste(reference.crop((sx, sy, sx + w, sy + h)), (dx, dy))
            reference = working
            dirty, area = self.dirty(image, reference, boxes)
        # A broad residual needs a new preview even if the sample missed it.
        if area > pixels * .36:
            return self.motion_preview(image, motion_budget, quality)
        refine = not dirty and not copies
        allow_refinement = allow_refinement and not self.moving()
        if allow_refinement and self.approximate and not self.refine_order:
            def priority(index):
                sample = image.crop(boxes[index]).resize((12, 12), self.Image.Resampling.NEAREST)
                colors = sample.getcolors(40)
                return 0 if colors and len(colors) > 1 else 1 if colors else 2
            self.refine_order = sorted(self.approximate, key=priority)
        if refine:
            if not allow_refinement:
                return None
            dirty = [(index, boxes[index]) for index in self.refine_order if index in self.approximate]
        else:
            dirty.sort(key=lambda pair: (pair[1][2] - pair[1][0]) * (pair[1][3] - pair[1][1]))
            # A moving cursor or blinking caret must not indefinitely postpone
            # restoration of the static text around it.
            if allow_refinement and self.approximate and area < pixels * .02:
                changed = {index for index, _ in dirty}
                dirty.extend((index, boxes[index]) for index in self.refine_order
                             if index in self.approximate and index not in changed)
        metadata = {"seq":self.encoder.sequence + 1, "base":self.encoder.sequence, "size":image.size}
        if copies:
            metadata["copies"] = copies
        if not dirty:
            return ContentFrame(metadata | {"codec":"copy"}, b"\0", image, reference, [], set(self.approximate)) if copies else None
        # Budget actual bytes, rather than reducing the resolution of the
        # screen. Unsupplied rectangles remain dirty for the next credit.
        # Limit the duration of any one lossless encoding operation so an
        # arriving scene change can preempt further background refinement.
        if refine or self.approximate:
            budget = min(budget, max(16 * 1024, motion_budget * 3))
        area_limit = max(self.TILE ** 2, min(128 * 1024 if refine else 256 * 1024, int(budget / max(.04, self.bytes_per_pixel))))
        selected, selected_area = [], 0
        for item in dirty[:self.MAX_RECTS]:
            rect = item[1]
            cost = (rect[2] - rect[0]) * (rect[3] - rect[1])
            if selected and selected_area + cost > area_limit:
                break
            selected.append(item)
            selected_area += cost
        while selected:
            codec, payload, atlas_size, rects, packed_area = self.pack(image, selected, refine)
            self.bytes_per_pixel = .65 * self.bytes_per_pixel + .35 * len(payload) / max(1, packed_area)
            if len(payload) <= budget or len(selected) == 1:
                remaining = self.approximate.difference(index for index, _ in selected)
                metadata.update(codec=codec, atlasSize=atlas_size, rects=rects)
                return ContentFrame(metadata, payload, image, reference, selected, remaining)
            selected = selected[:max(1, int(len(selected) * budget / len(payload) * .88))]

    def commit(self, plan):
        self.encoder.sequence = plan.metadata["seq"]
        if plan.metadata["base"] == 0:
            self.reference = plan.image.copy()
            self.refine_order = []
            if plan.metadata.get("motion"):
                self.motion_at = time.monotonic()
        else:
            self.reference = plan.reference
            for _, rect in plan.updates:
                self.reference.paste(plan.image.crop(rect), rect[:2])
        self.approximate = plan.approximate


class DesktopStream:
    """Pace fresh captures with a small, acknowledged frame and byte window."""

    def __init__(self, message, encoder):
        self.encoder = encoder
        self.width, self.quality = frame_parameters(message)
        self.target_quality = self.quality
        self.target_width = self.width
        self.codec = "webp" if message.get("codec") == "webp" and encoder.webp else "jpeg"
        limit = message.get("maxBytes")
        self.max_bytes = limit if self.codec == "webp" and type(limit) is int and 16384 <= limit <= 512 * 1024 else None
        self.content = ScreenContentEncoder(encoder, message.get("deflate") is True) if self.max_bytes and message.get("content") == 1 else None
        self.motion_budget = self.motion_target = max(2048, min(12 * 1024, self.max_bytes // 8)) if self.content else 0
        self.selection = message.get("selection")
        self.window = message.get("window")
        if type(self.selection) is not int or type(self.window) is not int or not 1 <= self.window <= 4:
            raise ScreenError("Invalid desktop stream parameters.")
        self.budget = (self.max_bytes or 128 * 1024) * self.window
        self.pending = {}
        self.hidden = message.get("hidden") is True
        self.next_capture = self.last_change = 0
        self.next_heartbeat = time.monotonic() + STREAM_HEARTBEAT
        self.unavailable = False
        self.blocked = False
        self.needs_refinement = False
        self.fast = 0
        self.slow = 0

    def can_capture(self):
        return not self.blocked and len(self.pending) < self.window and sum(size for size, _ in self.pending.values()) < self.budget

    def timeout(self):
        deadline = self.next_heartbeat
        if self.can_capture():
            deadline = min(deadline, self.next_capture)
        return min(.25, max(0, deadline - time.monotonic()))

    def acknowledge(self, message):
        if message.get("selection") != self.selection:
            return
        self.hidden = message.get("hidden") is True
        seq = message.get("seq")
        if type(seq) is not int or seq not in self.pending:
            return
        size, sent = self.pending.pop(seq)
        self.blocked = False
        if message.get("resync") is True:
            self.encoder.reset()
            if self.content:
                self.content.reset()
        # Large frames that take too long to paint consume the window. Small
        # updates can tolerate a long round trip without sacrificing text quality.
        elapsed = time.monotonic() - sent
        if self.content and size >= 16 * 1024 and elapsed > 0:
            # Use the observed delivery rate to keep previews near one frame's
            # worth of bandwidth. A reserved credit leaves room for motion.
            estimate = min(self.motion_target, max(2048, int(size / elapsed / 24)))
            self.motion_budget = int(.75 * self.motion_budget + .25 * estimate)
        elif self.content and self.content.moving() and size >= 2048 and elapsed > .18:
            estimate = max(2048, int(size * self.window / elapsed / 30))
            self.motion_budget = min(self.motion_budget, int(.65 * self.motion_budget + .35 * estimate))
        elif self.content and self.content.moving() and elapsed < .10:
            self.motion_budget = min(self.motion_target, self.motion_budget + max(128, self.motion_budget // 16))
        if elapsed > (.22 if self.max_bytes else .3) and size >= (16 if self.max_bytes else 32) * 1024:
            self.quality = max(min(32 if self.max_bytes else 40, self.target_quality), self.quality - 8)
            self.fast = 0
            self.slow += 1
            if self.max_bytes and not self.content and self.slow >= 3 and self.width > 640:
                self.width = max(640, int(self.width * .85))
                self.slow = 0
        elif elapsed < .16 and size >= 16 * 1024:
            self.fast += 1
            self.slow = 0
            if self.fast >= 6:
                self.quality = min(self.target_quality, self.quality + 4)
                if self.max_bytes and not self.content and self.quality >= self.target_quality and self.width < self.target_width:
                    self.width = min(self.target_width, int(self.width * 1.12))
                self.fast = 0
        else:
            self.fast = 0

    def encode(self, image, reference, quality=None, base=None):
        quality = self.quality if quality is None else quality
        base = self.encoder.sequence if base is None else base
        metadata, frame = self.encoder.encode(image, quality, base, self.codec, bool(self.max_bytes))
        if not self.max_bytes or not frame or len(frame) <= self.max_bytes:
            return metadata, frame
        self.encoder.previous, self.encoder.quality, self.encoder.sequence = reference
        quality = max(30, quality - 14)
        self.quality = min(self.quality, quality)
        metadata, frame = self.encoder.encode(image, quality, base, self.codec, True)
        while len(frame) > self.max_bytes and image.width > 480:
            self.encoder.previous, self.encoder.quality, self.encoder.sequence = reference
            ratio = max(.60, min(.88, (self.max_bytes / len(frame)) ** .5))
            width = max(360, int(image.width * ratio))
            height = max(1, round(image.height * width / image.width))
            self.width = min(self.width, width)
            image = image.resize((width, height), self.encoder.Image.Resampling.BILINEAR)
            metadata, frame = self.encoder.encode(image, quality, 0, self.codec, True)
        return metadata, frame

    def tick(self, capture, check, wayland):
        if self.content:
            self.tick_content(capture, check, wayland)
            return
        now = time.monotonic()
        if now >= self.next_capture and self.can_capture():
            reference = self.encoder.previous, self.encoder.quality, self.encoder.sequence
            try:
                image = capture(self.width)
                metadata, frame = self.encode(image, reference)
                if (not frame and image is not None and not self.pending and not self.hidden
                        and now - self.last_change >= (1.25 if self.max_bytes else .75) and self.needs_refinement):
                    # Restore detail once motion stops, including previously
                    # transmitted low-quality tiles in otherwise static regions.
                    metadata, frame = self.encoder.encode(image, self.target_quality, 0, self.codec, bool(self.max_bytes))
                    if self.max_bytes and len(frame) > self.max_bytes:
                        self.encoder.previous, self.encoder.quality, self.encoder.sequence = reference
                        self.needs_refinement = False
                        metadata, frame = {}, b""
            except ScreenError as problem:
                self.report_unavailable(str(problem))
            except Exception:
                if wayland:
                    raise
                self.report_unavailable("The selected display is unavailable.")
            else:
                check()
                self.unavailable = False
                if frame:
                    if self.pending and len(frame) + sum(size for size, _ in self.pending.values()) > self.budget:
                        # Keep the transmitted reference. When a credit returns,
                        # capture the current desktop instead of queuing this frame.
                        self.encoder.previous, self.encoder.quality, self.encoder.sequence = reference
                        self.blocked = True
                        return
                    self.pending[metadata["seq"]] = (len(frame), time.monotonic())
                    if self.encoder.quality < self.target_quality:
                        self.needs_refinement = True
                    elif metadata["base"] == 0:
                        self.needs_refinement = False
                    send({"type": "desktop-frame", "bytes": len(frame), "selection": self.selection, **metadata})
                    packet(b"f", frame)
                    self.last_change = now
                    self.next_heartbeat = time.monotonic() + STREAM_HEARTBEAT
                interval = .75 if self.hidden else 1 / 30 if now - self.last_change < .5 else 1 / 12
                self.next_capture = max(now + interval, time.monotonic())
        if time.monotonic() >= self.next_heartbeat:
            send({"type": "desktop-stream-idle", "selection": self.selection})
            self.next_heartbeat = time.monotonic() + STREAM_HEARTBEAT

    def tick_content(self, capture, check, wayland):
        now = time.monotonic()
        if now >= self.next_capture and self.can_capture():
            pending_bytes = sum(size for size, _ in self.pending.values())
            available = min(self.max_bytes, self.budget - pending_bytes)
            if self.pending and available < 2048:
                self.blocked = True
                return
            try:
                refine = len(self.pending) < max(1, self.window - 1) and pending_bytes < max(8192, self.motion_budget * 2)
                plan = self.content.plan(capture(self.width), available, self.quality,
                                         motion_budget=self.motion_budget, allow_refinement=refine)
            except ScreenError as problem:
                self.report_unavailable(str(problem))
            except Exception:
                if wayland:
                    raise
                self.report_unavailable("The selected display is unavailable.")
            else:
                check()
                self.unavailable = False
                if plan:
                    if self.pending and len(plan.payload) > available:
                        self.blocked = True
                        return
                    self.content.commit(plan)
                    self.pending[plan.metadata["seq"]] = (len(plan.payload), time.monotonic())
                    send({"type":"desktop-frame", "bytes":len(plan.payload), "selection":self.selection, **plan.metadata})
                    packet(b"f", plan.payload)
                    self.last_change = now
                    self.next_heartbeat = time.monotonic() + STREAM_HEARTBEAT
                interval = .75 if self.hidden else 1 / 45 if self.content.moving() else 1 / 30 if now - self.last_change < .5 else 1 / 20
                self.next_capture = max(now + interval, time.monotonic())
        if time.monotonic() >= self.next_heartbeat:
            send({"type":"desktop-stream-idle", "selection":self.selection})
            self.next_heartbeat = time.monotonic() + STREAM_HEARTBEAT

    def report_unavailable(self, message):
        if not self.unavailable:
            self.encoder.reset()
            if self.content:
                self.content.reset()
            send({"type": "desktop-unavailable", "message": message, "selection": self.selection})
            self.unavailable = True
        self.next_capture = time.monotonic() + .4


def frame_parameters(message):
    width, quality = message.get("width"), message.get("quality")
    if type(width) is not int or not 360 <= width <= 2560 or type(quality) is not int or not 30 <= quality <= 90:
        raise ScreenError("Invalid desktop frame parameters.")
    return width, quality


def key_name(code: str) -> str | None:
    if re.fullmatch(r"Key[A-Z]|Digit[0-9]", code):
        return code[-1].lower()
    if re.fullmatch(r"F(?:[1-9]|1[0-9]|2[0-4])", code):
        return code
    return KEYS.get(code)


def setting_file() -> Path:
    # The graphical session and sshd may have different XDG_CONFIG_HOME values.
    return Path.home() / ".config/pointblank-tty/desktop.json"


def disabled_file() -> Path:
    return setting_file().with_name("desktop.disabled")


def legacy_setting() -> Path | None:
    configured = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    return configured / "pointblank-tty/desktop.json" if configured.is_absolute() else None


def valid_port(value) -> bool:
    return type(value) is int and 1 <= value <= 65535


def valid_server(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not address.is_unspecified and not address.is_multicast


def read_setting() -> dict:
    if disabled_file().exists():
        raise ScreenError("Desktop sharing is disabled for this host account.")
    try:
        target = setting_file()
        if not target.exists() and legacy_setting() is not None:
            target = legacy_setting()
        if target.stat().st_mode & 0o077:
            raise ScreenError("Set the desktop enrollment file to mode 600.")
        value = json.loads(target.read_bytes())
        backend = value.get("backend", "x11")
        if backend in ("rdp", "vnc"):
            if not valid_port(value.get("port")) or not valid_port(value.get("guacd")) or not valid_server(value.get("host")):
                raise ValueError
            if backend == "vnc" and not ipaddress.ip_address(value["host"]).is_loopback:
                raise ValueError
            if not isinstance(value.get("password"), str):
                raise ValueError
            return value
        if not isinstance(value.get("display"), str) or not re.fullmatch(r":\d+(?:\.\d+)?", value["display"]):
            raise ValueError
        if not isinstance(value.get("authority"), str) or not Path(value["authority"]).is_absolute():
            raise ValueError
        return value
    except FileNotFoundError:
        raise NoEnrollment("No desktop provider has been enrolled.") from None
    except (OSError, ValueError, AttributeError):
        raise ScreenError("The saved desktop enrollment could not be read. Re-enroll the host desktop.") from None


def resolve_setting() -> dict:
    try:
        return read_setting()
    except NoEnrollment:
        return discover()


class Screen:
    def __init__(self, settings: dict) -> None:
        try:
            from PIL import Image
            from Xlib import X, XK, display, error
            from Xlib.ext import composite, xtest
        except ImportError:
            raise ScreenError("Install Python Xlib and Pillow on the host.") from None
        if "session" not in settings and os.environ.get("XDG_SESSION_TYPE") == "wayland":
            raise ScreenError("Desktop capture requires an X11 session or a virtual X11 display.")
        os.environ["XAUTHORITY"] = settings["authority"]
        try:
            self.display = display.Display(settings["display"])
        except Exception:
            raise ScreenError("Couldn't open the enrolled X11 display. Check the session and X authorization.") from None
        self.X, self.XK, self.Image, self.xtest, self.composite = X, XK, Image, xtest, composite
        self.x_error = error.XError
        self.root = self.display.screen().root
        self.settings = settings
        self.target = self.root
        self.sources = {}
        self.monitors = {}
        self.source = "desktop"
        self.pixmap = None
        self.redirected = None
        self.control = False
        self.pressed = set()
        self.pressed_codes = {}
        self.buttons = 0
        self.size = None
        self.display.set_error_handler(lambda *_: None)
        self.cursor_available = self.display.has_extension("XFIXES")
        self.can_control = self.display.has_extension("XTEST")
        if self.cursor_available:
            self.display.xfixes_query_version()

    def monitor_regions(self):
        if not self.display.has_extension("RANDR"):
            return {}
        try:
            monitors = self.root.xrandr_get_monitors(is_active=True).monitors
            return {
                "screen." + str(monitor.name): (
                    self.display.get_atom_name(monitor.name),
                    monitor.x, monitor.y, monitor.width_in_pixels, monitor.height_in_pixels,
                )
                for monitor in monitors if monitor.width_in_pixels and monitor.height_in_pixels
            }
        except (AttributeError, self.x_error):
            return {}

    def capture_bounds(self):
        geometry = self.target.get_geometry()
        if self.source.startswith("screen."):
            monitor = self.monitors.get(self.source)
            if monitor is None:
                raise ScreenError("The selected display was disconnected. Choose another source.")
            _, x, y, width, height = monitor
            left, top = max(0, x), max(0, y)
            right, bottom = min(geometry.width, x + width), min(geometry.height, y + height)
            return left, top, right - left, bottom - top
        return 0, 0, geometry.width, geometry.height

    def extensions(self) -> list[dict]:
        self.sources = {"desktop": self.root}
        choices = [{"id": "desktop", "title": "Full desktop"}]
        self.monitors = self.monitor_regions()
        for source, (name, _, _, width, height) in list(self.monitors.items())[:16]:
            self.sources[source] = self.root
            choices.append({"id": source, "title": f"Display {name[:80]} ({width} × {height})"})
        if not self.display.has_extension("Composite"):
            return choices
        self.display.composite_query_version()
        clients = self.root.get_full_property(self.display.intern_atom("_NET_CLIENT_LIST"), 0)
        windows = [self.display.create_resource_object("window", int(w)) for w in clients.value] if clients else (
            self.root.query_tree().children
        )
        for window in windows:
            try:
                if window.get_attributes().map_state != self.X.IsViewable:
                    continue
                title = window.get_full_property(self.display.intern_atom("_NET_WM_NAME"), 0)
                name = bytes(title.value).decode(errors="replace") if title else window.get_wm_name()
                if not isinstance(name, str) or not name.strip():
                    continue
                self.sources[str(window.id)] = window
                choices.append({"id": str(window.id), "title": name[:160]})
                if len(choices) == 32:
                    break
            except Exception:
                continue  # Applications can close while the list is being read.
        return choices

    def release(self) -> None:
        for key in self.pressed:
            self.xtest.fake_input(self.display, self.X.KeyRelease, key)
        self.pressed.clear()
        self.pressed_codes.clear()
        for bit, button in ((1, 1), (2, 3), (4, 2)):
            if self.buttons & bit:
                self.xtest.fake_input(self.display, self.X.ButtonRelease, button)
        self.buttons = 0
        self.display.flush()

    def clear_pixmap(self) -> None:
        if self.pixmap is not None:
            self.pixmap.free()
            self.pixmap = None
        if self.redirected is not None:
            self.redirected.composite_unredirect_window(self.composite.RedirectAutomatic)
            self.redirected = None

    def select(self, source: str) -> None:
        window = self.sources.get(source)
        if window is None:
            raise ScreenError("Choose a display or window from the current list.")
        self.release()
        self.clear_pixmap()
        self.target = window
        self.source = source
        self.size = None

    def capture(self, width: int):
        x, y, width_px, height_px = self.capture_bounds()
        size = width_px, height_px
        if min(size) < 1 or size[0] * size[1] > MAX_PIXELS:
            raise ScreenError("The selected screen is too large to capture.")
        drawable = self.target
        if self.target != self.root:
            if self.target.get_attributes().map_state != self.X.IsViewable:
                self.clear_pixmap()
                raise ScreenError("Restore the selected window to keep sharing it.")
            if self.size != size or self.pixmap is None:
                self.clear_pixmap()
                self.target.composite_redirect_window(self.composite.RedirectAutomatic)
                self.redirected = self.target
                self.pixmap = self.target.composite_name_window_pixmap()
                self.display.sync()
            drawable = self.pixmap
        self.size = size
        raw = drawable.get_image(x, y, *size, self.X.ZPixmap, 0xFFFFFFFF)
        if not raw or len(raw.data) != size[0] * size[1] * 4:
            raise ScreenError("The X11 display must use 32-bit pixel storage.")
        image = self.Image.frombytes("RGB", size, raw.data, "raw", "BGRX")
        if self.cursor_available:
            self.draw_cursor(image, x, y)
        image.thumbnail((width, width), self.Image.Resampling.BILINEAR)
        return image

    def draw_cursor(self, image, x, y) -> None:
        try:
            cursor = self.display.xfixes_get_cursor_image(self.root)
            if not 0 < cursor.width <= 256 or not 0 < cursor.height <= 256:
                return
            origin = self.root.translate_coords(self.target, 0, 0)
            # XFixes delivers ARGB with premultiplied opacity.
            pixel = struct.pack(f">{len(cursor.cursor_image)}I", *cursor.cursor_image)
            overlay = self.Image.frombytes("RGBA", (cursor.width, cursor.height), pixel, "raw", "ARGB")
            image.paste(overlay, (cursor.x - cursor.xhot - origin.x - x, cursor.y - cursor.yhot - origin.y - y), overlay)
        except (AttributeError, ValueError):
            pass

    def inside(self, window) -> bool:
        if self.target == self.root:
            return True
        for _ in range(32):
            if not window or not hasattr(window, "query_tree") or window == self.root:
                return False
            if window == self.target:
                return True
            window = window.query_tree().parent
        return False

    def mouse(self, message: dict) -> None:
        x, y, buttons, wheel = (message.get(k) for k in ("x", "y", "buttons", "wheel"))
        if any(type(value) not in (int, float) or not 0 <= value <= 1 for value in (x, y)):
            return
        if type(buttons) is not int or not 0 <= buttons <= 7 or type(wheel) is not int or wheel not in (-2, -1, 0, 1, 2):
            return
        try:
            left, top, width, height = self.capture_bounds()
        except ScreenError:
            self.release()
            return
        if min(width, height) < 1:
            self.release()
            return
        origin = self.root.translate_coords(self.target, 0, 0)
        px = origin.x + left + min(width - 1, int(x * width))
        py = origin.y + top + min(height - 1, int(y * height))
        self.xtest.fake_input(self.display, self.X.MotionNotify, root=self.root, x=px, y=py)
        if not self.pointer_in_target():
            self.release()
            return
        for bit, button in ((1, 1), (2, 3), (4, 2)):
            if (self.buttons ^ buttons) & bit:
                self.xtest.fake_input(self.display, self.X.ButtonPress if buttons & bit else self.X.ButtonRelease, button)
        if wheel:
            button = {-2: 6, -1: 4, 1: 5, 2: 7}[wheel]
            self.xtest.fake_input(self.display, self.X.ButtonPress, button)
            self.xtest.fake_input(self.display, self.X.ButtonRelease, button)
        self.buttons = buttons

    def pointer_in_target(self) -> bool:
        # A window manager can reparent the app under a top-level frame.
        window = self.root
        for _ in range(32):
            if window == self.target:
                return True
            child = window.query_pointer().child
            if not child:
                break
            window = child
        return False

    def key(self, message: dict) -> None:
        code, down = message.get("code"), message.get("down")
        if not isinstance(code, str) or type(down) is not bool:
            return
        if not down and code in self.pressed_codes:
            key = self.pressed_codes.pop(code)
            self.pressed.discard(key)
            self.xtest.fake_input(self.display, self.X.KeyRelease, key)
            return
        if not down or code in self.pressed_codes or not self.inside(self.display.get_input_focus().focus):
            return
        name = key_name(code)
        key = self.display.keysym_to_keycode(self.XK.string_to_keysym(name)) if name else 0
        if key:
            self.pressed.add(key)
            self.pressed_codes[code] = key
            self.xtest.fake_input(self.display, self.X.KeyPress, key)

    def set_control(self, enabled: bool) -> None:
        self.release()
        self.control = enabled and self.can_control
        if self.control and self.target != self.root:
            self.target.configure(stack_mode=self.X.Above)
            if not self.inside(self.display.get_input_focus().focus):
                self.target.set_input_focus(self.X.RevertToParent, self.X.CurrentTime)
            self.display.flush()

    def text(self, text: str) -> None:
        if not self.inside(self.display.get_input_focus().focus):
            return
        try:
            subprocess.run(
                ["xdotool", "type", "--clearmodifiers", "--delay", "0", "--", text],
                env={**os.environ, "DISPLAY": self.settings["display"]}, check=False,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
            )
        except (OSError, subprocess.TimeoutExpired):
            send({"type": "desktop-input-error", "message": "The host could not enter desktop text."})

    def flush(self) -> None:
        self.display.flush()

    def close(self) -> None:
        try:
            if self.display.has_extension("XTEST"):
                self.release()
            self.clear_pixmap()
        finally:
            self.display.close()


class DesktopClipboard:
    def __init__(self, settings, wayland):
        self.pending = None
        self.environment = os.environ.copy()
        self.read = self.write = None
        if wayland:
            display = settings.get("wayland_display")
            if display and shutil.which("wl-copy") and shutil.which("wl-paste"):
                self.environment.update(XDG_RUNTIME_DIR=settings["runtime"], WAYLAND_DISPLAY=display)
                self.read = ["wl-paste", "--no-newline", "--type", "text"]
                self.write = ["wl-copy", "--type", "text/plain;charset=utf-8"]
        elif shutil.which("xclip"):
            self.environment.update(DISPLAY=settings["display"], XAUTHORITY=settings["authority"])
            self.read = ["xclip", "-selection", "clipboard", "-out", "-target", "UTF8_STRING"]
            self.write = ["xclip", "-selection", "clipboard", "-in", "-target", "UTF8_STRING"]

    def read_text(self, check):
        deadline = time.monotonic() + 3
        with subprocess.Popen(self.read, env=self.environment, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            try:
                data = bytearray()
                while len(data) <= CLIPBOARD_LIMIT:
                    check()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError("Desktop clipboard did not respond.")
                    if not select.select([process.stdout], [], [], min(.25, remaining))[0]:
                        continue
                    chunk = os.read(process.stdout.fileno(), CLIPBOARD_LIMIT + 1 - len(data))
                    if not chunk:
                        break
                    data.extend(chunk)
                check_clipboard(data)
                if process.wait(timeout=max(.01, deadline - time.monotonic())) != 0:
                    raise ValueError("The desktop clipboard has no readable text.")
                return data
            finally:
                if process.poll() is None:
                    process.kill()

    def receive(self, message, check):
        identifier = message.get("id")
        if not self.read or type(identifier) is not int or not 0 < identifier <= 0xFFFFFFFF:
            return
        result = {"type": "desktop-clipboard-result", "id": identifier, "ok": False}
        try:
            check()
            if message["type"] == "desktop-clipboard-get":
                data = self.read_text(check)
                check()
                for offset in range(0, max(1, len(data)), CLIPBOARD_CHUNK):
                    send({"type": "desktop-clipboard-data", "id": identifier,
                          "data": base64.b64encode(data[offset:offset + CLIPBOARD_CHUNK]).decode(),
                          "more": offset + CLIPBOARD_CHUNK < len(data)})
                return
            more = message.get("more")
            chunk = clipboard_chunk(message.get("data"))
            if type(more) is not bool or (more and not chunk):
                raise ValueError("Invalid clipboard data.")
            if self.pending is None or self.pending[0] != identifier:
                self.pending = (identifier, bytearray())
            data = self.pending[1]
            data.extend(chunk)
            if len(data) > CLIPBOARD_LIMIT:
                raise ValueError("Clipboard text exceeds 1 MiB.")
            if more:
                return
            self.pending = None
            check_clipboard(data)
            subprocess.run(self.write, input=data, env=self.environment, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3, check=True)
            result["ok"] = True
        except ValueError as error:
            self.pending = None
            result["message"] = str(error)
        except (OSError, subprocess.SubprocessError):
            self.pending = None
            result["message"] = "The desktop clipboard is unavailable."
        send(result)


def screen_messages(check, audio, timeout):
    pending = bytearray()
    while True:
        record = audio.record.stdout if audio.record else None
        inputs = [sys.stdin.buffer, record] if record else [sys.stdin.buffer]
        readable, _, _ = select.select(inputs, [], [], timeout())
        check()
        if record in readable:
            audio.capture()
        if sys.stdin.buffer not in readable:
            yield None
            continue
        chunk = sys.stdin.buffer.read1(8192)
        if not chunk:
            return
        pending.extend(chunk)
        while (end := pending.find(b"\n")) >= 0:
            if end >= 4096:
                raise ScreenError("Invalid desktop message.")
            message = json.loads(pending[:end])
            del pending[:end + 1]
            check()
            yield message
        if len(pending) >= 4096:
            raise ScreenError("Invalid desktop message.")
        yield None


def run_screen(screen, settings, audio):
    automatic = "session" in settings
    wayland = isinstance(screen, WaylandScreen)
    clipboard = DesktopClipboard(settings, wayland)
    encoder = FrameEncoder()
    stream = None
    selection = None
    next_check = 0

    def check():
        nonlocal next_check
        if wayland:
            screen.dispatch()
        if disabled_file().exists():
            raise ScreenError("Desktop sharing was stopped on the host.")
        if time.monotonic() < next_check:
            return
        if automatic:
            check_session(settings)
            if wayland:
                screen.check_unlocked()
        elif read_setting() != settings:
            raise ScreenError("Desktop sharing was stopped on the host.")
        next_check = time.monotonic() + .5

    check()
    send({"type": "desktop-ready", "backend": settings.get("backend", "x11"),
          "sources": screen.extensions(), "cursor": screen.cursor_available, "control": screen.can_control,
          "keyboardTap": True,
          "clipboard": clipboard.read is not None, "tileSize": TILE_SIZE, "stream": 1,
          "codecs": ["webp", "jpeg"] if encoder.webp else ["jpeg"], "tileLimit": SPARSE_TILE_LIMIT if encoder.webp else MAX_DIRTY_TILES,
          "content": 1 if encoder.webp else 0, "motion": 1 if encoder.webp else 0,
          "audio": audio.playback, "microphone": audio.microphone})
    for message in screen_messages(check, audio, lambda: stream.timeout() if stream else .25):
        if message is None:
            if stream:
                stream.tick(screen.capture, check, wayland)
            continue
        kind = message["type"]
        if kind in AUDIO_MESSAGES:
            audio.receive(message)
        elif kind == "desktop-list":
            send({"type": "desktop-sources", "sources": screen.extensions()})
        elif kind == "desktop-select":
            stream = None
            screen.select(message.get("source"))
            encoder.reset()
            selected = {"type": "desktop-selected", "source": message["source"]}
            selection = message.get("selection")
            if type(selection) is int:
                selected["selection"] = selection
            send(selected)
        elif kind == "desktop-stream":
            if type(selection) is not int or message.get("selection") != selection or stream is not None:
                continue
            stream = DesktopStream(message, encoder)
        elif kind == "desktop-stream-ack":
            if stream:
                stream.acknowledge(message)
        elif kind == "desktop-frame":
            if stream:
                continue
            width, quality = frame_parameters(message)
            try:
                metadata, frame = encoder.encode(screen.capture(width), quality, message.get("base"))
            except ScreenError as problem:
                send({"type": "desktop-unavailable", "message": str(problem)})
                continue
            except Exception:
                if wayland:
                    raise
                send({"type": "desktop-unavailable", "message": "The selected display is unavailable."})
                continue
            check()
            if frame:
                send({"type": "desktop-frame", "bytes": len(frame), **metadata})
                packet(b"f", frame)
            else:
                send({"type": "desktop-unchanged"})
        elif kind == "desktop-control":
            screen.set_control(message.get("enabled") is True)
            clipboard.pending = None
        elif kind == "desktop-release":
            screen.release()
        elif screen.control:
            if kind in ("desktop-clipboard-get", "desktop-clipboard-set"):
                clipboard.receive(message, check)
            elif kind == "desktop-pointer":
                screen.mouse(message)
            elif kind == "desktop-key":
                screen.key(message)
                if message.get("tap") is True and message.get("down") is True:
                    screen.key({"code": message.get("code"), "down": False})
            elif kind == "desktop-text":
                text = message.get("text")
                if isinstance(text, str) and 0 < len(text) <= 512 and "\0" not in text:
                    screen.text(text)
            screen.flush()
            if stream and not stream.hidden and kind in ("desktop-pointer", "desktop-key", "desktop-text"):
                now = time.monotonic()
                stream.next_capture = min(stream.next_capture, now + (1 / 60 if stream.content else 1 / 30))
                stream.last_change = now


def packet(kind: bytes, data: bytes) -> None:
    sys.stdout.buffer.write(struct.pack("!I", len(data) + 1) + kind + data)
    sys.stdout.buffer.flush()


def send(value: dict) -> None:
    packet(b"j", json.dumps(value).encode())


def save_setting(settings: dict) -> None:
    target = setting_file()
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as output:
        json.dump(settings, output)
    Path(output.name).replace(target)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("auto", "enable", "enable-rdp", "enable-vnc", "disable", "status", "serve"))
    parser.add_argument("--host", default="127.0.0.1", help="local desktop server IP")
    parser.add_argument("--port", type=int, help="desktop server port")
    parser.add_argument("--guacd-port", type=int, default=4822, help="local Apache guacd port")
    parser.add_argument("--username", help="RDP username")
    parser.add_argument("--domain", help="RDP login domain")
    parser.add_argument("--certificate", type=Path, help="trusted RDP server PEM certificate for a self-signed server")
    parser.add_argument("--tls-only", action="store_true", help="use TLS instead of RDP Network Level Authentication")
    parser.add_argument("--remote-app", help="optional server-published RemoteApp alias such as ||Editor")
    parser.add_argument("--join", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    action = args.action
    if os.geteuid() == 0:
        raise SystemExit("Use the Unix account that owns the desktop.")
    if action == "disable":
        disabled_file().parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        disabled_file().touch(mode=0o600)
        setting_file().unlink(missing_ok=True)
        if legacy_setting() is not None:
            legacy_setting().unlink(missing_ok=True)
        print("TTY desktop sharing is off.")
        return
    if action == "auto":
        disabled_file().unlink(missing_ok=True)
        print("TTY can discover the local desktop on connection.")
        return
    if action == "status":
        try:
            settings = resolve_setting()
            label = "Discovered local desktop:" if "session" in settings else "Enrolled desktop provider:"
            print(label, settings.get("backend", "x11"))
        except (ScreenError, DesktopSessionError) as problem:
            print(str(problem))
            raise SystemExit(1) from None
        return
    if action in ("enable-rdp", "enable-vnc"):
        backend = action.split("-")[1]
        if not valid_server(args.host) or not valid_port(args.guacd_port) or args.port is not None and not valid_port(args.port):
            parser.error("Enter a desktop server IP and valid ports.")
        if backend == "vnc" and not ipaddress.ip_address(args.host).is_loopback:
            parser.error("Enroll a local VNC server on loopback.")
        if backend == "rdp" and not args.username:
            parser.error("Enter the desktop's RDP username with --username.")
        settings = {"backend":backend, "host":args.host, "guacd":args.guacd_port, "port":args.port or (
            3389 if backend == "rdp" else 5900), "username":args.username or "", "domain":args.domain or "",
            "security":"tls" if args.tls_only else "nla", "remote_app":args.remote_app or ""}
        if backend == "rdp" and args.certificate:
            import hashlib
            import ssl
            try:
                pem = args.certificate.read_text().strip("\0 \t\r\n")
                expected = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
                if expected != rdp_cert_fingerprint(args.host, settings["port"]):
                    raise ProviderError("The enrolled RDP certificate does not match the listening server.")
                settings["certificate"] = expected
            except (ValueError, OSError, ProviderError) as problem:
                raise SystemExit(str(problem)) from None
        settings["password"] = getpass.getpass(backend.upper() + " password: ")
        if not settings["password"]:
            raise SystemExit("Enter the desktop server password.")
        save_setting(settings)
        disabled_file().unlink(missing_ok=True)
        print("TTY desktop sharing enabled via " + backend.upper() + ".")
        return
    if action == "enable":
        if os.environ.get("XDG_SESSION_TYPE") == "wayland":
            raise SystemExit("Enroll your Wayland session with tty-desktop enable-rdp or enable-vnc.")
        display = os.environ.get("DISPLAY", "")
        authority = Path(os.environ.get("XAUTHORITY") or Path.home() / ".Xauthority").resolve()
        if not re.fullmatch(r":\d+(?:\.\d+)?", display):
            raise SystemExit("Run tty-desktop enable in the X11 session you want to share.")
        settings = {"display": display, "authority": str(authority)}
        try:
            Screen(settings).close()
        except ScreenError as problem:
            raise SystemExit(str(problem)) from None
        save_setting(settings)
        disabled_file().unlink(missing_ok=True)
        print("TTY desktop sharing enabled for this X11 display.")
        return
    screen = audio = None
    try:
        settings = resolve_setting()
        if settings.get("backend") in ("rdp", "vnc"):
            join = args.join if args.join and re.fullmatch(r"\$[A-Za-z0-9_-]{1,80}", args.join) else None
            asyncio.run(guac_serve(settings, read_setting, send, packet, join))
        else:
            screen = WaylandScreen(settings, key_name, MAX_PIXELS) if settings.get("backend") == "wayland" else Screen(settings)
            audio = DesktopAudio(send)
            run_screen(screen, settings, audio)
    except (ScreenError, DesktopSessionError, ProviderError, WaylandError) as problem:
        send({"type": "desktop-error", "message": str(problem)})
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        send({"type": "desktop-error", "message": "The desktop provider disconnected or timed out."})
    finally:
        if audio is not None:
            audio.close()
        if screen is not None:
            screen.close()


if __name__ == "__main__":
    main()
