"""Project the visible conversation from a live agent's own JSONL journal."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from contextlib import suppress
from pathlib import Path

MAX_TAIL = 4 * 1024 * 1024
MAX_FRAME = 64 * 1024
MAX_MESSAGES = 80
MAX_CANDIDATES = 16


def message(record, runtime):
    """Accept public conversation events only. Ignore context, tool results and reasoning."""
    if runtime == "codex":
        if record.get("type") != "event_msg":
            return None
        event = record["payload"]
        if event.get("type") == "item_completed":
            item = event["item"]
            role = {"UserMessage": "user", "AgentMessage": "assistant"}.get(item.get("type"))
            if not role:
                return None
            text = "".join(part["text"] for part in item["content"] if part.get("type") in ("text", "Text"))
        else:
            role = {"user_message": "user", "agent_message": "assistant"}.get(event.get("type"))
            if not role:
                return None
            text = event.get("message")
    elif runtime == "pi" and record.get("type") == "message":
        item = record["message"]
        role = item.get("role")
        content = item.get("content")
        text = content if isinstance(content, str) else "".join(
            part["text"] for part in content if part.get("type") == "text")
    else:
        return None
    if role in ("user", "assistant") and isinstance(text, str) and text.strip():
        return {"role": role, "text": text}
    return None


def read_messages(stream, runtime, offset=0):
    size = os.fstat(stream.fileno()).st_size
    stream.seek(max(offset, size - MAX_TAIL))
    if stream.tell() != offset:
        stream.readline(MAX_TAIL)
    messages = []
    lines = stream.read(MAX_TAIL).split(b"\n")
    stream.seek(-len(lines.pop()), os.SEEK_CUR)
    for line in lines:
        with suppress(ValueError, KeyError, TypeError, AttributeError, RecursionError):
            entry = message(json.loads(line), runtime)
            if entry:
                messages.append(entry)
    return messages[-MAX_MESSAGES:]


def journals(process, runtime, cwd):
    """Only consider files held open by the verified process or a local Codex writer."""
    for descriptor in (process / "fd").iterdir():
        with suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
            name = Path(os.readlink(descriptor))
            if name.suffix != ".jsonl" or runtime == "codex" and not name.name.startswith("rollout-"):
                continue
            info = descriptor.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                continue
            with descriptor.open("rb") as stream:
                header = json.loads(stream.readline(256 * 1024))
                if runtime == "codex":
                    meta = header["payload"]
                    if (header.get("type") != "session_meta" or meta.get("parent_thread_id")
                            or meta.get("thread_source", "user") != "user"):
                        continue
                else:
                    meta = header
                    if header.get("type") != "session":
                        continue
                if meta.get("cwd") == cwd and name.samefile(descriptor):
                    yield name


def compact(text):
    # The terminal turns Markdown into styled text and wraps it to the viewport.
    return re.sub(r"[^\w]+", "", text).casefold()


def matches_view(messages, view):
    # Require two independent spans of visible text. A single long answer can
    # fill the viewport, leaving no second turn to compare.
    visible = compact(view)
    matches = set()
    for entry in reversed(messages):
        text = compact(entry["text"])
        for start in range(0, len(text), 64):
            span = text[start:start + 64]
            if len(span) >= 32 and span in visible:
                matches.add(span)
                if len(matches) >= 2:
                    return True
    return False


class LiveTranscript:
    def __init__(self, process, runtime, cwd):
        self.process = process
        self.runtime = runtime
        self.cwd = cwd
        self.path = None
        self.previous = None
        self.offset = 0
        self.messages = []
        self.next_read = 0.0

    def locate(self, view):
        direct = list(journals(self.process, self.runtime, self.cwd))
        if len(direct) == 1:
            return direct[0]
        if self.runtime != "codex" or not view:
            return None
        candidates = set(direct)
        for proc in Path("/proc").glob("[0-9]*"):
            with suppress(OSError):
                if proc.stat().st_uid != os.getuid() or (proc / "comm").read_text().strip() != "codex":
                    continue
                if (proc / "cmdline").read_bytes().split(b"\0")[1:2] == [b"app-server"]:
                    candidates.update(journals(proc, self.runtime, self.cwd))
        if len(candidates) > MAX_CANDIDATES:
            return None
        matching = []
        for path in candidates:
            with path.open("rb") as stream:
                if matches_view(read_messages(stream, self.runtime), view):
                    matching.append(path)
        return matching[0] if len(matching) == 1 else None

    def update(self, view):
        now = time.monotonic()
        if now < self.next_read:
            return b""
        self.next_read = now + .5
        try:
            if self.path is None:
                self.next_read = now + 3
                self.path = self.locate(view)
                if self.path is None:
                    return b""
            with self.path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                revision = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
                if revision == self.previous:
                    return b""
                if not self.previous or revision[:2] != self.previous[:2] or info.st_size < self.offset:
                    self.offset = 0
                    self.messages = []
                messages = read_messages(stream, self.runtime, self.offset)
                self.offset = stream.tell()
            self.previous = revision
            if not messages:
                return b""
            self.messages = (self.messages + messages)[-MAX_MESSAGES:]
            rows, size = [], 2
            for entry in reversed(self.messages):
                encoded = json.dumps(entry, separators=(",", ":")).encode()
                if size + len(encoded) + 1 > MAX_FRAME:
                    break
                rows.append(encoded)
                size += len(encoded) + 1
            if rows:
                return b"\x1b]5379;transcript;[" + b",".join(reversed(rows)) + b"]\x07"
        except (OSError, ValueError):
            self.path = None
        return b""
