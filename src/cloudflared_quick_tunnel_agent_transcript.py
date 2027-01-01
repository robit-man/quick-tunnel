"""Project the visible conversation from a live agent's own transcript."""

from __future__ import annotations

import json
import os
import re
import stat
import sqlite3
import time
from contextlib import closing, suppress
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


def process_directory(process, name, fallback):
    """Use only the agent's storage location, never its credentials or other environment."""
    key = name.encode() + b"="
    with (process / "environ").open("rb") as source:
        for entry in source.read(131072).split(b"\0"):
            if entry.startswith(key):
                root = Path(os.fsdecode(entry[len(key):]))
                if root.is_absolute():
                    return root
    return fallback


def pi_journals(process, cwd):
    # Pi opens the JSONL only while appending. Its session manager groups
    # journals by project, but the header is the authoritative workspace.
    home = process_directory(process, "HOME", Path.home())
    root = process_directory(process, "PI_CODING_AGENT_DIR", home / ".pi" / "agent")
    folder = root / "sessions" / ("--" + re.sub(r"[/\\:]", "-", cwd.lstrip("/")) + "--")
    candidates = []
    for path in folder.glob("*.jsonl"):
        with suppress(OSError):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                candidates.append((info.st_mtime_ns, path))
    for _, path in sorted(candidates, reverse=True)[:MAX_CANDIDATES]:
        with suppress(OSError, ValueError, AttributeError):
            with path.open("rb") as stream:
                meta = json.loads(stream.readline(256 * 1024))
                if meta.get("type") == "session" and meta.get("cwd") == cwd:
                    yield path


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_TAIL:
            raise ValueError("Unsupported agent record")
        return json.loads(source.read(MAX_TAIL + 1))


def conversation_text(role, content):
    if role not in ("assistant", "user"):
        return None
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content
                          if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"))
    if not isinstance(content, str) or not content.strip():
        return None
    return {"role": role, "text": content}


def freehand_messages(record):
    items = record.get("items") if isinstance(record, dict) else record
    for item in items:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        entry = conversation_text(role, item.get("content"))
        if not entry:
            continue
        if role == "user" and entry["text"].startswith("<context>"):
            entry["text"] = entry["text"].partition("</context>")[2].lstrip()
        if role == "user" and entry["text"].startswith("[harness]"):
            continue
        if entry["text"]:
            yield entry


def opencode_database(process):
    # The TUI delegates persistence to its service child in current OpenCode.
    children = (process / "task" / process.name / "children").read_text().split()
    for owner in [process, *(process.parent / pid for pid in children[:32])]:
        with suppress(OSError):
            if owner.stat().st_uid != os.getuid() or (owner / "comm").read_text().strip() != "opencode":
                continue
            for descriptor in (owner / "fd").iterdir():
                with suppress(OSError):
                    path = Path(os.readlink(descriptor))
                    if path.name == "opencode.db" and path.samefile(descriptor):
                        info = path.lstat()
                        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                            return path
    return None


def opencode_messages(db, session):
    # v2 stores authored user text directly and assistant text as content
    # parts. Other parts contain tool results, reasoning and control events.
    rows = db.execute("""
        SELECT type, data FROM session_message
        WHERE session_id = ? AND type IN ('user', 'assistant') AND length(data) <= ?
        ORDER BY seq DESC LIMIT 512
    """, (session, MAX_TAIL))
    messages = []
    for role, data in rows:
        with suppress(ValueError, TypeError, AttributeError, RecursionError):
            record = json.loads(data)
            entry = conversation_text(role, record.get("text") if role == "user" else record.get("content"))
            if entry:
                messages.append(entry)
                if len(messages) >= MAX_MESSAGES:
                    break
    return messages[::-1]


class NativeTranscript:
    """Resolve the active conversation from its native store and visible identity."""

    def __init__(self, process, runtime, cwd):
        self.process, self.runtime, self.cwd = process, runtime, cwd
        self.session = None
        self.path = None
        self.revision = None

    def file_source(self, view):
        home = process_directory(self.process, "HOME", Path.home())
        if self.runtime == "freehand":
            root = process_directory(self.process, "FREEHAND_HOME", home / ".freehand") / "sessions"
            ids = set(re.findall(r"\b\d{8}-\d{6}-[a-f0-9]{6}\b", view))
            if len(ids) == 1:
                name = ids.pop()
                metadata = read_json(root / name / "session.json")
                if metadata.get("id") == name and metadata.get("cwd") == self.cwd:
                    self.path = root / name / "transcript.json"
            return self.path
        checkpoint = read_json(Path(self.cwd) / ".omnius" / "active-conversation.json")
        identity = checkpoint.get("activeId")
        if (checkpoint.get("projectRoot") != self.cwd or not isinstance(identity, str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", identity)):
            return None
        root = process_directory(self.process, "OMNIUS_CONFIG_HOME", home) / ".omnius"
        # The project checkpoint uses the local ID. The shared store uses
        # "tui:<id>" and encodes the colon as an underscore in the filename.
        return root / "chat-sessions" / ("tui_" + identity + ".json")

    def read(self, view):
        if self.runtime == "opencode":
            if self.path is None:
                self.path = opencode_database(self.process)
            if self.path is None:
                return None
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
                db.execute("PRAGMA query_only=ON")
                if self.session is None:
                    candidates = db.execute("""
                        SELECT id FROM session_v2 WHERE directory = ? AND time_archived IS NULL
                        ORDER BY time_updated DESC LIMIT ?
                    """, (self.cwd, MAX_CANDIDATES))
                    matches = [sid for sid, in candidates if matches_view(opencode_messages(db, sid), view)]
                    if len(matches) != 1:
                        return None
                    self.session = matches[0]
                revision = db.execute("SELECT time_updated FROM session_v2 WHERE id = ? AND directory = ?",
                                      (self.session, self.cwd)).fetchone()
                if revision is None or revision == self.revision:
                    return None
                messages = opencode_messages(db, self.session)
        else:
            path = self.file_source(view)
            if path is None:
                return None
            info = path.lstat()
            revision = (info.st_ino, info.st_mtime_ns, info.st_size)
            if revision == self.revision:
                return None
            record = read_json(path)
            if self.runtime == "freehand":
                messages = list(freehand_messages(record))
            else:
                identity = path.stem.removeprefix("tui_")
                if record.get("projectRoot") != self.cwd or record.get("id") != "tui:" + identity:
                    return None
                messages = [entry for item in record.get("messages", []) if isinstance(item, dict)
                            if (entry := conversation_text(item.get("role"), item.get("content")))]
                if path != self.path and identity not in view and not matches_view(messages, view):
                    # Multiple terminals can share the project checkpoint.
                    return None
            self.path = path
        self.revision = revision
        return messages[-MAX_MESSAGES:]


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
        self.native = NativeTranscript(process, runtime, cwd) if runtime in ("freehand", "omnius", "opencode") else None

    def locate(self, view):
        direct = list(journals(self.process, self.runtime, self.cwd))
        if len(direct) == 1:
            return direct[0]
        if not view:
            return None
        candidates = set(direct)
        if self.runtime == "pi":
            candidates.update(pi_journals(self.process, self.cwd))
        elif self.runtime == "codex":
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
            if self.native:
                messages = self.native.read(view)
                if messages is None:
                    self.next_read = now + 1
                    return b""
                return self.publish(messages)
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
            return self.publish(self.messages)
        except (OSError, ValueError, TypeError, AttributeError, RecursionError, sqlite3.Error):
            self.path = None
        return b""

    def publish(self, messages):
        rows, size = [], 2
        for entry in reversed(messages):
            encoded = json.dumps(entry, separators=(",", ":")).encode()
            if size + len(encoded) + 1 > MAX_FRAME:
                break
            rows.append(encoded)
            size += len(encoded) + 1
        if rows:
            return b"\x1b]5379;transcript;[" + b",".join(reversed(rows)) + b"]\x07"
        return b""
