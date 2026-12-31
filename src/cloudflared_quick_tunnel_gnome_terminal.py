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
import unicodedata
from contextlib import contextmanager, suppress
from pathlib import Path
from shutil import which

from cloudflared_quick_tunnel_agent_terminal import begin_snapshot, snapshot_top
from cloudflared_quick_tunnel_desktop_session import DesktopSessionError, check_session, discover
from cloudflared_quick_tunnel_qtty_holder import runtime_dir

SOURCE = "gnome-x11"
ACCESSIBLE = "org.a11y.atspi.Accessible"
TEXT = "org.a11y.atspi.Text"
SELECTION = "org.a11y.atspi.Selection"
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
INCOMPLETE_KEY = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|O)?\Z")
MODIFIED_KEY = re.compile(r"\x1b\[1;([2-8])([A-DFHP-S])")
PTS = re.compile(r"/dev/pts/[0-9]+")
PASTE_BEGIN = "\x1b[200~"
PASTE_END = "\x1b[201~"
MAX_PASTE_BYTES = 65536


class TerminalInput:
    """Keep a pasted draft separate from keypresses across arbitrary PTY reads."""

    def __init__(self):
        self.pending = ""
        self.pasting = False

    def feed(self, text, *, idle=False):
        self.pending += text
        while self.pending:
            if self.pasting:
                body, end, rest = self.pending.partition(PASTE_END)
                if len(body.encode()) > MAX_PASTE_BYTES:
                    raise ValueError("The terminal paste is too large")
                if not end:
                    return
                if not body or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", body):
                    raise ValueError("Invalid terminal paste")
                self.pending = rest
                self.pasting = False
                yield body, True
            else:
                keys, start, rest = self.pending.partition(PASTE_BEGIN)
                if start:
                    self.pending = rest
                    self.pasting = True
                else:
                    # A partial delimiter can also be a standalone Escape key.
                    partial = None if idle else INCOMPLETE_KEY.search(keys)
                    self.pending = partial[0] if partial else ""
                    if partial:
                        keys = keys[:partial.start()]
                if keys:
                    yield keys, False
                if not start:
                    return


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
    def __init__(self, owner: int, output: int, settings: dict, live) -> None:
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
        self.window = None
        self.previous_window = None
        try:
            if not self.display.has_extension("XTEST"):
                raise ValueError("This X11 session has no terminal keyboard support")
            with peer_socket(owner) as peer:
                stream = Gio.Socket.new_from_fd(os.dup(peer.fileno())).connection_factory_create_connection()
                self.connection = Gio.DBusConnection.new_sync(
                    stream, None, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT, None, None,
                )
            widgets = self.terminal_widgets()
            with self.tag() as marker:
                deadline = time.monotonic() + 2
                while live() and time.monotonic() < deadline:
                    matches = [widget for widget in widgets
                               if self.property(widget[1], ACCESSIBLE, "Description") == marker]
                    if len(matches) == 1:
                        self.frame, self.terminal, self.notebook, self.page = matches[0]
                        return
                    if matches:
                        break
                    self.mark_title(marker)
                    time.sleep(.025)
            raise ValueError("Could not identify the agent's GNOME Terminal tab")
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

    def terminal_widgets(self):
        matches = []
        for frame in self.children(ROOT):
            pending = [(frame, None, None)]
            for _ in range(512):
                if not pending:
                    break
                node, notebook, page = pending.pop()
                role = self.call(node, ACCESSIBLE, "GetRoleName")
                if role == "terminal":
                    matches.append((frame, node, notebook, page))
                    continue
                if role == "page tab list":
                    notebook, page = node, None
                elif role == "page tab":
                    page = node
                pending.extend((child, notebook, page) for child in self.children(node))
        return matches

    def select_target_tab(self):
        if not self.notebook or not self.page:
            return self.showing(self.terminal)
        selected = self.call(self.notebook, SELECTION, "GetSelectedChild", self.GLib.Variant("(i)", (0,)))
        if selected and selected[1] == self.page:
            return True
        pages = self.children(self.notebook)
        return self.page in pages and self.call(
            self.notebook, SELECTION, "SelectChild", self.GLib.Variant("(i)", (pages.index(self.page),))
        )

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
        os.write(self.output, b"\x1b[22;2t")
        try:
            self.mark_title(marker)
            yield marker
        finally:
            with suppress(OSError):
                os.write(self.output, b"\x1b[23;2t")

    def mark_title(self, marker):
        os.write(self.output, f"\x1b]2;{marker}\x1b\\".encode())

    def snapshot(self):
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

    def send(self, text, live, paste=False):
        keys = [] if paste else [(modifiers, key) for modifiers, key in self.keycodes(text) if key]
        if not (keys or paste) or not live():
            return
        display = self.settings["display"].lstrip(":").split(".", 1)[0]
        path = runtime_dir() / f"gnome-input-{display}.lock"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if live():
                self.send_keys(keys, live, text if paste else None)

    def send_keys(self, keys, live, paste=None):
        check_session(self.settings)
        with self.tag() as marker:
            for _ in range(24):
                if self.property(self.terminal, ACCESSIBLE, "Description") == marker:
                    break
                self.mark_title(marker)
                time.sleep(.02)
            else:
                return
            if not self.select_target_tab():
                return
            for _ in range(24):
                if self.property(self.frame, ACCESSIBLE, "Name") == marker:
                    windows = [window for window in self.windows() if self.title(window) == marker]
                    if len(windows) == 1:
                        self.window = windows[0]
                        break
                self.mark_title(marker)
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
            if not self.call(self.terminal, "org.a11y.atspi.Component", "GrabFocus"):
                return
            for _ in range(16):
                self.display.grab_server()
                try:
                    if not self.focused() or not live():
                        return
                    if self.title(self.window) == marker:
                        if paste is not None:
                            break
                        for modifiers, key in keys:
                            for code in (*modifiers, key):
                                self.xtest.fake_input(self.display, self.X.KeyPress, code)
                            for code in (key, *reversed(modifiers)):
                                self.xtest.fake_input(self.display, self.X.KeyRelease, code)
                        self.display.sync()
                        return
                finally:
                    self.display.ungrab_server()
                    self.display.flush()
                self.mark_title(marker)
                time.sleep(.02)
            else:
                return
            self.paste(paste, live)

    def paste(self, text, live):
        """Send one text drop to the selected VTE without touching either desktop clipboard."""
        from Xlib.protocol.event import ClientMessage, SelectionNotify

        display, window, X = self.display, self.window, self.X
        atom = display.intern_atom
        selection = atom("XdndSelection")
        target = atom("UTF8_STRING")
        action = atom("XdndActionCopy")
        aware = window.get_full_property(atom("XdndAware"), X.AnyPropertyType)
        if not aware or aware.value[0] < 5 or display.get_selection_owner(selection):
            raise ValueError("GNOME Terminal cannot receive a paste right now")
        # GTK requests the text on a temporary window from the same X client.
        client = next((c for c in display.res_query_clients().clients
                       if window.id & ~c.resource_mask == c.resource_base), None)
        if client is None:
            raise ValueError("Could not verify the terminal paste target")
        source = self.root.create_window(0, 0, 1, 1, 0, 0, X.InputOnly, X.CopyFromParent)

        def send(kind, *fields):
            event = ClientMessage(window=window, client_type=atom("Xdnd" + kind),
                                  data=(32, [source.id, *fields, *([0] * (4 - len(fields)))]))
            window.send_event(event)
            display.flush()

        try:
            source.set_selection_owner(selection, X.CurrentTime)
            send("Enter", 5 << 24, target, atom("text/plain;charset=utf-8"), atom("text/plain"))
            box = window.get_geometry()
            point = self.root.translate_coords(window, box.width // 2, box.height // 2)
            send("Position", 0, (point.x & 65535) << 16 | point.y & 65535, X.CurrentTime, action)
            deadline = time.monotonic() + 2
            dropped = delivered = False
            while live() and time.monotonic() < deadline:
                if not display.pending_events() and not select.select([display.fileno()], [], [], .05)[0]:
                    continue
                event = display.next_event()
                if event.type == X.ClientMessage and event.data[1][0] == window.id:
                    if event.client_type == atom("XdndStatus") and not dropped and event.data[1][1] & 1:
                        if not self.focused() or not self.showing(self.terminal):
                            break
                        send("Drop", 0, X.CurrentTime)
                        dropped = True
                    elif event.client_type == atom("XdndFinished"):
                        if delivered and event.data[1][1] & 1:
                            return
                        break
                if (event.type == X.SelectionRequest and dropped and not delivered
                        and event.selection == selection and event.target == target and event.property
                        and event.requestor.id & ~client.resource_mask == client.resource_base):
                    if not self.focused() or not self.showing(self.terminal):
                        break
                    event.requestor.change_property(event.property, target, 8, text.encode())
                    event.requestor.send_event(SelectionNotify(time=event.time, requestor=event.requestor,
                                                               selection=selection, target=target, property=event.property))
                    display.flush()
                    delivered = True
            raise ValueError("GNOME Terminal did not confirm the paste")
        finally:
            source.destroy()
            display.flush()


def open_gnome(target, live, transcript=None):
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
                    widget = TerminalWidget(owner, output, settings, live)
                    try:
                        return stream(widget, live, transcript)
                    finally:
                        widget.close()
                finally:
                    for kind, handler in handlers.items():
                        signal.signal(kind, handler)
            finally:
                os.close(output)
    except (DesktopSessionError, GLib.Error, error.XError, OSError, subprocess.SubprocessError) as issue:
        raise ValueError("Could not keep the GNOME Terminal tab attached") from issue


def stream(widget, live, transcript=None):
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    terminal_input = TerminalInput()
    paste = widget.display.has_extension("X-Resource") and hasattr(widget.display, "res_query_clients")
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
            source = os.get_terminal_size(widget.output)
            frame = text, cursor, dimensions, source
            if frame != previous:
                sys.stdout.buffer.write(gnome_frame(text, cursor, dimensions, source, paste=paste))
                sys.stdout.buffer.flush()
                previous = frame
            if transcript:
                update = transcript.update(text)
                if update:
                    os.write(1, update)
            delay = .03 if terminal_input.pending and not terminal_input.pasting else .15
            if select.select([0], [], [], delay)[0]:
                data = os.read(0, 4096)
                if not data:
                    break
            else:
                data = b""
            for content, pasted in terminal_input.feed(decoder.decode(data), idle=not data):
                if not pasted or paste:
                    widget.send(content, live, paste=pasted)
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, saved)
        sys.stdout.buffer.write(b"\x1b[0m\x1b[?7h\x1b[?25h")
        sys.stdout.buffer.flush()
    return 0


def gnome_frame(text, cursor, terminal, source, *, paste=False):
    before = text[:cursor]
    y = before.count("\n")
    x = sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
            for char in before.rpartition("\n")[2]
            if char.isprintable() and unicodedata.category(char) not in ("Mn", "Me"))
    top = snapshot_top(y, source.lines, terminal.lines)
    output = bytearray(begin_snapshot(source, paste=paste))
    for row, line in enumerate(text.split("\n")[top:top + terminal.lines], 1):
        output += f"\x1b[{row};1H".encode() + "".join(char for char in line if char.isprintable()).encode()
    output += b"\x1b[?7h"
    if 0 <= y - top < terminal.lines and x < terminal.columns:
        output += f"\x1b[{y - top + 1};{x + 1}H\x1b[?25h".encode()
    return bytes(output)
