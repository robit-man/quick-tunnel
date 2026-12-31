"""Bridge a same-account terminal through its native multiplexer."""

from __future__ import annotations

import os
import pwd
import re
import select
import stat
import subprocess
import sys
import termios
import tty
from pathlib import Path
from shutil import which


def begin_snapshot(source: os.terminal_size, *, paste=False) -> bytes:
    # TTY fits its emulator to the source without resizing the source PTY.
    columns, rows = (max(1, min(512, value)) for value in source)
    capability = ";paste" if paste else ""
    return f"\x1b]5379;snapshot;{columns};{rows}{capability}\x07\x1b[?25l\x1b[?7l\x1b[0m\x1b[H\x1b[2J".encode()


def snapshot_top(cursor_row: int, source_rows: int, available_rows: int) -> int:
    # Until the client resizes, keep the live cursor inside the copied viewport.
    return min(max(0, cursor_row - available_rows + 1), max(0, source_rows - available_rows))


def screen_terminal(leader: int) -> tuple[str, str, Path] | None:
    """Use the Screen window's own session leader, server and socket."""
    program = which("screen")
    if not program or leader <= 0:
        return None
    uid = os.getuid()
    proc = Path("/proc") / str(leader)
    try:
        if proc.stat().st_uid != uid:
            return None
        with (proc / "environ").open("rb") as source:
            env = dict(entry.partition(b"=")[::2] for entry in source.read(65536).split(b"\0")
                       if entry.startswith((b"STY=", b"WINDOW=", b"SCREENDIR=")))
        name = os.fsdecode(env.get(b"STY", b""))
        window = os.fsdecode(env.get(b"WINDOW", b""))
        if not re.fullmatch(r"[1-9][0-9]{0,9}\.[A-Za-z0-9_.-]{1,96}", name) or not re.fullmatch(r"[0-9]{1,6}", window):
            return None
        server = name.partition(".")[0]
        process_fields = (proc / "stat").read_text().rsplit(") ", 1)[1].split()
        server_path = Path("/proc") / server
        if (process_fields[1] != server or server_path.stat().st_uid != uid
                or not (server_path / "exe").samefile(program)):
            return None
        default = Path("/run/screen") / ("S-" + pwd.getpwuid(uid).pw_name)
        for directory in (Path(os.fsdecode(env.get(b"SCREENDIR", b""))), default):
            if not directory.is_absolute():
                continue
            try:
                parent = directory.lstat()
                info = (directory / name).lstat()
            except OSError:
                continue
            if (stat.S_ISDIR(parent.st_mode) and parent.st_uid == uid and not parent.st_mode & 0o077
                    and stat.S_ISSOCK(info.st_mode) and info.st_uid == uid):
                return name, window, directory
    except (OSError, ValueError, IndexError, KeyError):
        pass
    return None


def open_screen(target: tuple[str, str, Path], *, browser: bool = False) -> int:
    program = which("screen")
    if not program:
        raise ValueError("GNU Screen is unavailable")
    name, window, directory = target
    env = {**os.environ, "SCREENDIR": str(directory)}
    if browser or env.get("TERM") in (None, "", "dumb"):
        env["TERM"] = "xterm-256color"
    env.pop("STY", None)
    env.pop("WINDOW", None)
    os.execve(program, [program, "-x", name, "-p", window], env)
    return 1


def tmux_frame(capture: bytes, terminal: os.terminal_size) -> bytes:
    header, _, contents = capture.partition(b"\n")
    x_value, y_value, cursor, *metadata = header.split()
    x, y = int(x_value), int(y_value)
    lines = contents.split(b"\n")
    source = os.terminal_size(tuple(map(int, metadata[1:]))) if len(metadata) == 3 else terminal
    top = snapshot_top(y, source.lines, terminal.lines)
    output = bytearray(begin_snapshot(source))
    for row, line in enumerate(lines[top:top + terminal.lines], 1):
        output += f"\x1b[{row};1H".encode() + line
    output += b"\x1b[0m\x1b[?7h"
    if metadata and metadata[0] in (b"0", b"1"):
        output += b"\x1b[?2004h" if metadata[0] == b"1" else b"\x1b[?2004l"
    # A TUI can hide its cursor while still positioning it at the input field.
    if 0 <= x < terminal.columns and 0 <= y - top < terminal.lines:
        output += f"\x1b[{y - top + 1};{x + 1}H".encode()
        if cursor == b"1":
            output += b"\x1b[?25h"
    return bytes(output)


def open_tmux(executable: str, path: Path, pane: str, live, transcript=None) -> int:
    """Render the indexed pane and send bytes only to it, with no tmux focus changes."""
    socket_info = path.lstat()
    command = [executable, "-N", "-f", os.devnull, "-S", str(path)]
    dimensions = "#{cursor_x} #{cursor_y} #{cursor_flag} #{bracket_paste_flag} #{pane_width} #{pane_height}"
    previous = None
    old = termios.tcgetattr(0) if os.isatty(0) else None
    if old is not None:
        tty.setraw(0)
    try:
        while live():
            current_socket = path.lstat()
            if (current_socket.st_dev, current_socket.st_ino) != (socket_info.st_dev, socket_info.st_ino):
                break
            capture = subprocess.run(
                [*command, "display-message", "-p", "-t", pane, dimensions, ";",
                 "capture-pane", "-e", "-p", "-t", pane],
                capture_output=True, check=True, timeout=1,
            ).stdout
            terminal = os.get_terminal_size(1)
            frame = capture, terminal
            if frame != previous:
                sys.stdout.buffer.write(tmux_frame(capture, terminal))
                sys.stdout.buffer.flush()
                previous = frame
            if transcript:
                update = transcript.update(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", capture.decode(errors="replace")))
                if update:
                    os.write(1, update)
            if select.select([0], [], [], .15)[0]:
                data = os.read(0, 1024)
                if not data or not live():
                    break
                subprocess.run([*command, "send-keys", "-t", pane, "-H", *(f"{byte:02x}" for byte in data)],
                               check=True, timeout=1, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError("Could not keep the tmux pane attached") from error
    finally:
        if old is not None:
            termios.tcsetattr(0, termios.TCSADRAIN, old)
        os.write(1, b"\x1b[0m\x1b[?7h\x1b[?25h")
    return 0
