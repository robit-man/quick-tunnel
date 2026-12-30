"""Read and control an owned GNOME Terminal tab through its X11 widget."""

from __future__ import annotations

import codecs
import fcntl
import importlib.util
import os
import re
import secrets
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import time
import tty
from contextlib import contextmanager, suppress
from pathlib import Path
from shutil import which

from cloudflared_quick_tunnel_desktop_session import DesktopSessionError, check_session, discover
from cloudflared_quick_tunnel_qtty_holder import runtime_dir

SOURCE = "gnome-x11"
ACCESSIBLE = "org.a11y.atspi.Accessible"
TEXT = "org.a11y.atspi.Text"
ROOT = "/org/a11y/atspi/accessible/root"
KEYS = {
    "\x00": "Control+space", "\r": "Return", "\n": "Return", "\t": "Tab", "\x7f": "BackSpace", "\x08": "BackSpace", "\x1b": "Escape",
    "\x1b[A": "Up", "\x1b[B": "Down", "\x1b[C": "Right", "\x1b[D": "Left", "\x1b[H": "Home", "\x1b[F": "End",
    "\x1bOA": "Up", "\x1bOB": "Down", "\x1bOC": "Right", "\x1bOD": "Left", "\x1bOH": "Home", "\x1bOF": "End",
    "\x1b[2~": "Insert", "\x1b[3~": "Delete", "\x1b[5~": "Prior", "\x1b[6~": "Next", "\x1b[Z": "Shift+Tab",
    **{f"\x1bO{suffix}": f"F{index}" for index, suffix in enumerate("PQRS", 1)},
    **{f"\x1b[{suffix}~": f"F{index}" for index, suffix in enumerate((15, 17, 18, 19, 20, 21, 23, 24), 5)},
}
KEY_SEQUENCE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|O[@-~]|[^\x1b])|[\s\S]")
INCOMPLETE_KEY = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*|O)?\Z")
MODIFIED_KEY = re.compile(r"\x1b\[1;([2-8])([A-DFHP-S])")
PTS = re.compile(r"/dev/pts/[0-9]+")


def gnome_terminal(leader: int, device: int) -> tuple[int, Path] | None:
    """Identify a same-account GNOME Terminal child and its controlling device."""
    if not device or leader <= 0 or not all(importlib.util.find_spec(name) for name in ("gi", "Xlib")) or not which("xdotool"):
        return None
    try:
        uid = os.getuid()
        child = Path("/proc") / str(leader)
        fields = (child / "stat").read_text().rsplit(") ", 1)[1].split()
        if child.stat().st_uid != uid or int(fields[3]) != leader or int(fields[4]) != device:
            return None
        owner = int(fields[1])
        terminal = Path("/proc") / str(owner)
        if terminal.stat().st_uid != uid or Path(os.readlink(terminal / "exe")).name != "gnome-terminal-server":
            return None
        path = Path(os.readlink(child / "fd/0"))
        info = path.lstat()
        if (PTS.fullmatch(str(path)) and stat.S_ISCHR(info.st_mode) and info.st_uid == uid
                and info.st_rdev == device):
            return owner, path
    except (OSError, ValueError, IndexError):
        pass
    return None


def peer_socket(owner: int) -> socket.socket:
    uid = os.getuid()
    path_prefix = f"/run/user/{uid}/"
    inodes = set()
    for fd in (Path("/proc") / str(owner) / "fd").iterdir():
        with suppress(OSError):
            match = re.fullmatch(r"socket:\[([0-9]+)\]", os.readlink(fd))
            if match:
                inodes.add(match[1])
    with Path("/proc/net/unix").open() as sockets:
        for line in sockets:
            fields = line.split()
            if (len(fields) != 8 or fields[6] not in inodes
                    or not re.fullmatch(re.escape(path_prefix) + r"at-spi2-[A-Za-z0-9]+/socket", fields[7])):
                continue
            peer = socket.socket(socket.AF_UNIX)
            try:
                peer.settimeout(1)
                peer.connect(fields[7])
                credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                pid, peer_uid, _ = struct.unpack("3i", credentials)
                if (pid, peer_uid) == (owner, uid):
                    peer.settimeout(None)
                    return peer
            except OSError:
                pass
            peer.close()
    raise ValueError("GNOME Terminal does not expose its text accessibility interface")


class TerminalWidget:
    def __init__(self, owner: int, output: int, settings: dict) -> None:
        from gi.repository import Gio, GLib
        from Xlib import X, XK, display, error
        from Xlib.ext import xtest

        self.Gio, self.GLib = Gio, GLib
        self.X, self.XK, self.xtest, self.x_error = X, XK, xtest, error.XError
        self.owner, self.output, self.settings = owner, output, settings
        self.environment = {**os.environ, "DISPLAY": settings["display"], "XAUTHORITY": settings["authority"]}
        os.environ["XAUTHORITY"] = settings["authority"]
        self.display = display.Display(settings["display"])
        self.root = self.display.screen().root
        self.connection = None
        self.previous_window = None
        try:
            if not self.display.has_extension("XTEST"):
                raise ValueError("This X11 session has no terminal keyboard support")
            with peer_socket(owner) as peer:
                stream = Gio.Socket.new_from_fd(os.dup(peer.fileno())).connection_factory_create_connection()
                self.connection = Gio.DBusConnection.new_sync(
                    stream, None, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT, None, None,
                )
            with self.tag() as marker:
                for _ in range(16):
                    windows = [window for window in self.windows() if self.title(window) == marker]
                    frames = [child for child in self.children(ROOT) if self.property(child, ACCESSIBLE, "Name") == marker]
                    if len(windows) == len(frames) == 1:
                        candidates = self.terminals(frames[0])
                        if len(candidates) == 1:
                            self.window, self.frame, self.terminal = windows[0], frames[0], candidates[0]
                            return
                    time.sleep(.035)
            raise ValueError("Show the agent's tab in GNOME Terminal before attaching")
        except Exception:
            self.close()
            raise

    def close(self):
        if self.previous_window is not None:
            with suppress(OSError, DesktopSessionError, subprocess.SubprocessError, self.x_error):
                check_session(self.settings)
                if self.focused():
                    subprocess.run(["xdotool", "windowactivate", str(self.previous_window)], env=self.environment,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=1, check=False)
        if self.connection is not None:
            with suppress(self.GLib.Error):
                self.connection.close_sync(None)
        self.display.close()

    def call(self, path, interface, name, arguments=None):
        result = self.connection.call_sync(None, path, interface, name, arguments, None,
                                           self.Gio.DBusCallFlags.NONE, 750, None).unpack()
        return result[0] if result else None

    def property(self, path, interface, name):
        return self.call(path, "org.freedesktop.DBus.Properties", "Get", self.GLib.Variant("(ss)", (interface, name)))

    def children(self, node):
        return [child for _, child in self.call(node, ACCESSIBLE, "GetChildren") if child != "/org/a11y/atspi/null"]

    def showing(self, node):
        # AT-SPI STATE_SHOWING is 25 in the first 32-bit state word.
        return bool(self.call(node, ACCESSIBLE, "GetState")[0] & (1 << 25))

    def terminals(self, frame):
        pending = [frame]
        selected = []
        for _ in range(128):
            if not pending:
                break
            node = pending.pop()
            if self.call(node, ACCESSIBLE, "GetRoleName") == "terminal" and self.showing(node):
                selected.append(node)
            pending.extend(self.children(node))
        return selected

    def xproperty(self, window, name):
        value = window.get_full_property(self.display.intern_atom(name), self.X.AnyPropertyType)
        return value.value if value else None

    def windows(self):
        ids = self.xproperty(self.root, "_NET_CLIENT_LIST")
        candidates = (self.display.create_resource_object("window", int(wid)) for wid in ids) if ids is not None else self.root.query_tree().children
        for window in candidates:
            with suppress(self.x_error):
                pid = self.xproperty(window, "_NET_WM_PID")
                if pid is not None and len(pid) == 1 and pid[0] == self.owner:
                    yield window

    def title(self, window):
        # The attachment marker fits in one bounded read. A second read at a
        # nonzero offset races VTE changing a longer title to the marker.
        for name in ("_NET_WM_NAME", "WM_NAME"):
            title = window.get_property(self.display.intern_atom(name), self.X.AnyPropertyType, 0, 64)
            if title is not None:
                if title.bytes_after or not isinstance(title.value, bytes):
                    return None
                return title.value.decode("utf-8", "replace")
        return None

    @contextmanager
    def tag(self):
        # This writes a reversible title to the slave, as output. It never reads the PTY.
        marker = "TTY terminal " + secrets.token_hex(12)
        os.write(self.output, f"\x1b[22;2t\x1b]2;{marker}\x07".encode())
        try:
            yield marker
        finally:
            with suppress(OSError):
                os.write(self.output, b"\x1b[23;2t")

    def snapshot(self):
        if not self.showing(self.terminal):
            return "Show the agent's tab in GNOME Terminal to continue.", 0
        count = self.property(self.terminal, TEXT, "CharacterCount")
        start = max(0, count - 32768)
        text = self.call(self.terminal, TEXT, "GetText", self.GLib.Variant("(ii)", (start, count)))
        caret = self.property(self.terminal, TEXT, "CaretOffset")
        return text, max(0, caret - start)

    def keycodes(self, text):
        for token in KEY_SEQUENCE.findall(text):
            name = KEYS.get(token)
            modified = MODIFIED_KEY.fullmatch(token) if name is None else None
            if modified:
                mask = int(modified[1]) - 1
                base = KEYS.get("\x1b[" + modified[2]) or KEYS.get("\x1bO" + modified[2])
                if base:
                    modifiers = [key for bit, key in enumerate(("Shift", "Alt", "Control")) if mask & (1 << bit)]
                    name = "+".join([*modifiers, base])
            if name is None and len(token) == 1 and 1 <= ord(token) <= 26:
                name = "Control+" + chr(96 + ord(token))
            if name is None and len(token) == 2 and token[0] == "\x1b" and token[1].isalnum():
                name = "Alt+" + token[1]
            if name is None and len(token) == 1 and token.isprintable():
                if ord(token) > 126:
                    # GTK's Unicode input method avoids changing the shared X11 keymap.
                    for name in ("Control+Shift+u", *format(ord(token), "x"), "Return"):
                        yield self.keycode(name)
                    continue
                name = token
            if name:
                yield self.keycode(name)

    def keycode(self, name):
        parts = name.split("+") if name != "+" else [name]
        modifiers = {"Shift": "Shift_L", "Control": "Control_L", "Alt": "Alt_L"}
        keys = [self.display.keysym_to_keycode(self.XK.string_to_keysym(modifiers[modifier])) for modifier in parts[:-1]]
        key = parts[-1]
        symbol = ord(key) if len(key) == 1 else self.XK.string_to_keysym(key)
        mappings = [pair for pair in self.display.keysym_to_keycodes(symbol) if pair[1] in (0, 1)] if symbol else []
        if not mappings or not all(keys):
            return (), 0
        code, shift = mappings[0]
        if shift and "Shift" not in parts[:-1]:
            keys.append(self.display.keysym_to_keycode(self.XK.string_to_keysym("Shift_L")))
        return tuple(keys), code

    def focused(self):
        window = self.display.get_input_focus().focus
        for _ in range(24):
            if window == self.window:
                return True
            if not hasattr(window, "query_tree") or window == self.root:
                return False
            window = window.query_tree().parent
        return False

    def send(self, text, live):
        keys = [(modifiers, key) for modifiers, key in self.keycodes(text) if key]
        if not keys or not live() or not self.showing(self.terminal):
            return
        check_session(self.settings)
        with self.tag() as marker:
            for _ in range(12):
                if self.title(self.window) == marker:
                    break
                time.sleep(.02)
            else:
                return
            if not self.focused():
                current = self.xproperty(self.root, "_NET_ACTIVE_WINDOW")
                if current is not None and len(current) == 1 and current[0] not in (0, self.window.id):
                    self.previous_window = int(current[0])
                subprocess.run(["xdotool", "windowactivate", "--sync", str(self.window.id)], env=self.environment,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               check=True, timeout=2)
            self.call(self.terminal, "org.a11y.atspi.Component", "GrabFocus")
            self.display.grab_server()
            try:
                if self.title(self.window) != marker or not self.focused() or not live():
                    return
                for modifiers, key in keys:
                    for code in (*modifiers, key):
                        self.xtest.fake_input(self.display, self.X.KeyPress, code)
                    for code in (key, *reversed(modifiers)):
                        self.xtest.fake_input(self.display, self.X.KeyRelease, code)
                self.display.sync()
            finally:
                self.display.ungrab_server()
                self.display.flush()


def open_gnome(target, live):
    owner, path = target
    from gi.repository import GLib
    from Xlib import error

    try:
        settings = discover()
        if settings["backend"] != "x11":
            raise ValueError("This GNOME Terminal attachment requires X11")
        info = path.lstat()
        lock_path = runtime_dir() / f"gnome-{info.st_rdev}.lock"
        with os.fdopen(os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "wb") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("This terminal already has an active TTY attachment") from None
            output = os.open(path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                actual = os.fstat(output)
                if actual.st_uid != os.getuid() or actual.st_rdev != info.st_rdev or not live():
                    raise ValueError("The agent's terminal has changed")
                def disconnect(*_):
                    raise SystemExit(0)

                handlers = {kind: signal.signal(kind, disconnect) for kind in (signal.SIGHUP, signal.SIGTERM)}
                try:
                    widget = TerminalWidget(owner, output, settings)
                    try:
                        return stream(widget, live)
                    finally:
                        widget.close()
                finally:
                    for kind, handler in handlers.items():
                        signal.signal(kind, handler)
            finally:
                os.close(output)
    except (DesktopSessionError, GLib.Error, error.XError, OSError, subprocess.SubprocessError) as issue:
        raise ValueError("Could not keep the GNOME Terminal tab attached") from issue


def stream(widget, live):
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    previous = None
    checked = 0.0
    saved = termios.tcgetattr(0)
    tty.setraw(0)
    try:
        while live():
            now = time.monotonic()
            if now - checked >= 1:
                check_session(widget.settings)
                checked = now
            text, cursor = widget.snapshot()
            dimensions = os.get_terminal_size(1)
            frame = text, cursor, dimensions
            if frame != previous:
                lines = text.split("\n")[:dimensions.lines]
                output = bytearray(b"\x1b[?25l\x1b[?7l\x1b[0m\x1b[H\x1b[2J")
                for row, line in enumerate(lines, 1):
                    output += f"\x1b[{row};1H".encode() + "".join(char for char in line if char.isprintable()).encode()
                before = text[:cursor]
                y, x = before.count("\n") + 1, len(before.rpartition("\n")[2]) + 1
                output += b"\x1b[?7h"
                if y <= dimensions.lines and x <= dimensions.columns:
                    output += f"\x1b[{y};{x}H\x1b[?25h".encode()
                sys.stdout.buffer.write(output)
                sys.stdout.buffer.flush()
                previous = frame
            if select.select([0], [], [], .15)[0]:
                data = os.read(0, 256)
                if not data:
                    break
                while len(data) < 1024 and INCOMPLETE_KEY.search(data) and select.select([0], [], [], .02)[0]:
                    continuation = os.read(0, 64)
                    if not continuation:
                        break
                    data += continuation
                widget.send(decoder.decode(data), live)
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, saved)
        sys.stdout.buffer.write(b"\x1b[0m\x1b[?7h\x1b[?25h")
        sys.stdout.buffer.flush()
    return 0
