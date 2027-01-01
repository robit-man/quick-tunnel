"""Read-only Linux agent inventory for the authenticated QTTY account."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import select
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from shutil import which

LEGACY_COMMANDS = {
    "freehand": "freehand",
    "codex": "codex",
    "claude": "claude-code",
    "hermes": "hermes",
    "opencode": "opencode",
}
COMMANDS = {
    **LEGACY_COMMANDS,
    "omnius": "omnius",
    "pi": "pi",
    "gemini": "gemini",
    "aider": "aider",
    "goose": "goose",
}
EXECUTABLES = {runtime: executable for executable, runtime in COMMANDS.items()}


def agent_program(runtime: str) -> str | None:
    # A noninteractive SSH command usually misses the user's Node installation.
    home = Path.home()
    paths = [os.environ.get("PATH", os.defpath), str(home / ".local/share/fnm/aliases/default/bin"),
             str(home / ".local/bin"), str(home / ".opencode/bin")]
    return which(EXECUTABLES.get(runtime, ""), path=os.pathsep.join(paths))


def agent_path(program: str) -> str:
    return str(Path(program).parent) + os.pathsep + os.environ.get("PATH", os.defpath)


MAX_REPLY = 12000
MAX_HELPER_REPLY = 24000
MAX_SESSIONS = 16
MAX_PROCESSES = 4096
MAX_TMUX_SOCKETS = 8
MAX_NATIVE_SCAN = 256
MAX_NATIVE_RESULTS = 64
FREEHAND_SESSION = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}")
TMUX = "/usr/bin/tmux"
PANE = re.compile(rb"([0-9]{1,10})	(%[0-9]{1,16})	(\$[0-9]{1,16})")
REQUEST_ID = re.compile(r"[a-f0-9]{32}")
RESUME_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
METHOD = "agent.inventory.get"
WORKSPACE_INVENTORY = "agent.workspace.inventory"
CAPTURE_INVENTORY = "agent.capture.inventory"
GNOME_INVENTORY = "agent.capture.inventory.v2"
OPTIONS_METHOD = "agent.launch.options"
MAX_OPTIONS_REPLY = 65536
ERRORS = {
    "INVALID_ARGUMENT": "Invalid agent inventory request.",
    "UNSUPPORTED": "This host does not support agent inventory for this request.",
    "AUTH_REQUIRED": "Finish signing in to the terminal first.",
    "BUSY": "Agent inventory is busy. Try again shortly.",
    "UNAVAILABLE": "Agent inventory is unavailable.",
    "DISABLED": "Agent inventory is disabled for this account.",
}


def error_reply(request_id: str, code: str) -> dict:
    return {"type": "agent-response", "v": 1, "requestId": request_id, "ok": False,
            "error": {"code": code, "message": ERRORS[code]}}


def inventory_request(request: dict) -> str | None:
    request_id = request.get("requestId")
    fields = {"type", "v", "session", "resume", "requestId", "method"}
    if request.get("method") == OPTIONS_METHOD:
        fields.add("runtimeId")
        if not isinstance(request.get("runtimeId"), str) or request["runtimeId"] not in EXECUTABLES:
            return None
    if (set(request) != fields
            or request["type"] != "agent-control" or type(request["v"]) is not int or request["v"] != 1
            or not isinstance(request["method"], str) or not 1 <= len(request["method"]) <= 64):
        return None
    for value, pattern in ((request_id, REQUEST_ID), (request["session"], REQUEST_ID),
                           (request["resume"], RESUME_SECRET)):
        if not isinstance(value, str) or not pattern.fullmatch(value):
            return None
    return request_id


def agent_workspace_request(request: dict) -> tuple:
    if isinstance(request, dict) and set(request) == {"id"}:
        identifier = request["id"]
        if isinstance(identifier, str) and REQUEST_ID.fullmatch(identifier):
            return (identifier,)
    if isinstance(request, dict) and set(request) == {"runtimeId", "folder", "argv"}:
        runtime, folder, args = (request[key] for key in ("runtimeId", "folder", "argv"))
        if (isinstance(runtime, str) and runtime in EXECUTABLES
                and isinstance(folder, str) and 1 <= len(folder) <= 5500
                and re.fullmatch(r"[A-Za-z0-9_=-]+", folder)
                and isinstance(args, list) and len(args) <= 128
                and all(isinstance(arg, str) and "\x00" not in arg for arg in args)
                and sum(len(arg.encode("utf-8")) for arg in args) <= 8192):
            path = base64.b64decode(folder, altchars=b"-_", validate=True)
            if path.startswith(b"/") and b"\x00" not in path and len(path) <= 4096:
                return runtime, os.fsdecode(path), args
    raise ValueError("Invalid agent workspace request")


def runtime_options(runtime: str) -> dict:
    if not supported() or not own_account():
        return {"error": "UNSUPPORTED"}
    if not discovery_enabled():
        return {"error": "DISABLED"}
    program = agent_program(runtime)
    if not program:
        return {"error": "UNAVAILABLE"}
    with subprocess.Popen(
        [program, "--help"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env={**os.environ, "PATH": agent_path(program), "TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "120"},
    ) as process:
        output = bytearray()
        deadline = time.monotonic() + 3
        try:
            while len(output) < MAX_OPTIONS_REPLY - 1024:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    break
                chunk = os.read(process.stdout.fileno(), min(4096, MAX_OPTIONS_REPLY - len(output)))
                if not chunk:
                    if process.wait(timeout=max(0, deadline - time.monotonic())) <= 2 and output:
                        help_text = output.decode("utf-8", errors="replace")
                        return {"result": {"help": help_text}}
                    break
                output.extend(chunk)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            if process.poll() is None:
                process.kill()
    return {"error": "UNAVAILABLE"}


def supported() -> bool:
    return sys.platform == "linux" and Path("/proc/sys/kernel/random/boot_id").is_file()


def own_account() -> bool:
    return os.getuid() == os.geteuid() and os.getuid() != 0


def receive_exact(connection: socket.socket, size: int) -> bytes:
    data = bytearray()
    deadline = time.monotonic() + 0.15
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Holder reply timed out")
        connection.settimeout(remaining)
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise OSError("Incomplete holder reply")
        data.extend(chunk)
    return bytes(data)


def qtty_bindings(path: Path) -> dict[int, tuple[str, str | None]]:
    """Query an existing holder. Discovery never creates a holder or attaches."""
    from cloudflared_quick_tunnel_qtty_holder import NAME_RE, frame

    try:
        directory, control = path.parent.lstat(), path.lstat()
        if (directory.st_uid != os.getuid() or not stat.S_ISDIR(directory.st_mode)
                or directory.st_mode & 0o077 or control.st_uid != os.getuid()
                or not stat.S_ISSOCK(control.st_mode)):
            return {}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(0.15)
            connection.connect(str(path))
            connection.sendall(frame(b"q", b'{"op":"agent-list"}'))
            header = receive_exact(connection, 5)
            size = struct.unpack("!I", header[1:])[0]
            if header[:1] != b"a" or size > MAX_HELPER_REPLY:
                return {}
            rows = json.loads(receive_exact(connection, size)).get("sessions", [])
        bindings = {}
        for row in rows:
            pid, name, ref = row["pid"], row["name"], row.get("ref")
            if type(pid) is int and pid > 0 and NAME_RE.fullmatch(name):
                bindings[pid] = (name, ref if isinstance(ref, str) and REQUEST_ID.fullmatch(ref) else None)
        return bindings
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return {}


def qtty_session_leaders(path: Path) -> dict[int, str]:
    return {pid: name for pid, (name, _) in qtty_bindings(path).items()}


def qtty_control_socket(uid: int) -> Path:
    return Path(os.environ.get("QTTY_DIR") or f"/tmp/qtty-{uid}") / "control"


def list_tmux_panes(path: Path, deadline: float) -> bytes:
    with subprocess.Popen(
        [TMUX, "-N", "-f", os.devnull, "-S", str(path), "list-panes", "-a",
         "-F", "#{pane_pid}\t#{pane_id}\t#{session_id}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        output = bytearray()
        try:
            while len(output) <= MAX_REPLY:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    return b""
                data = os.read(process.stdout.fileno(), MAX_REPLY + 1 - len(output))
                if not data:
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                    return bytes(output) if process.returncode == 0 else b""
                output.extend(data)
        except subprocess.TimeoutExpired:
            pass
        finally:
            if process.poll() is None:
                process.kill()
    return b""


def tmux_servers(boot_id: str):
    from cloudflared_quick_tunnel_qtty_holder import tmux_sockets

    if not os.access(TMUX, os.X_OK):
        return
    for path in tmux_sockets(MAX_TMUX_SOCKETS):
        try:
            info = path.lstat()
            server = hashlib.sha256(os.fsencode(f"{boot_id}:{info.st_dev}:{info.st_ino}:{path}")).hexdigest()[:32]
            yield server, path
        except OSError:
            continue


def tmux_session_leaders(boot_id: str) -> dict[int, dict]:
    deadline = time.monotonic() + 0.25
    panes = {}
    ambiguous = set()
    for server, path in tmux_servers(boot_id):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            rows = list_tmux_panes(path, min(deadline, time.monotonic() + 0.10))
        except OSError:
            continue
        for row in rows.splitlines():
            match = PANE.fullmatch(row)
            if not match:
                continue
            pid, pane, session = match.groups()
            pid = int(pid)
            reference = {"serverRef": server, "paneId": pane.decode(), "sessionId": session.decode()}
            previous = panes.setdefault(pid, reference)
            if previous != reference:
                ambiguous.add(pid)
    return {pid: reference for pid, reference in panes.items() if pid not in ambiguous}


def read_proc(directory: int, name: str) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        return stream.read(8192)


def wrapped_runtime(directory: int, executable: str, foreground: bool) -> str | None:
    """Recognize interpreter entry points, excluding their workers and subcommands."""
    if not foreground or not re.fullmatch(r"python(?:3(?:\.\d+)?)?|node|nodejs", executable):
        return None
    argv = read_proc(directory, "cmdline").split(b"\0")
    if executable.startswith("python"):
        arguments = argv[2:] if argv[1:2] == [b"-I"] else argv[1:]
        return "freehand" if arguments[:2] == [b"-m", b"freehand"] else None
    if len(argv) < 2:
        return None
    entry = Path(os.fsdecode(argv[1]))
    if entry.name in ("omnius", "pi"):
        return entry.name
    if entry.parts[-3:] in (("omnius", "dist", "launcher.cjs"), ("omnius", "dist", "index.js")):
        return "omnius"
    if entry.parts[-4:] == ("pi-coding-agent", "dist", "bundle", "cli.js"):
        return "pi"
    return None


def process_observation(path: str, pid: str, boot_id: str, uid: int,
                        qtty: dict[int, str], tmux: dict[int, dict] | None = None,
                        *, discover_screen: bool = True, discover_gnome: bool = False) -> dict | None:
    directory = None
    try:
        # Keep reads tied to one process incarnation, even when the kernel reuses a PID.
        directory = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        if os.fstat(directory).st_uid != uid:
            return None
        status = read_proc(directory, "status")
        identity = next((line.split()[1:] for line in status.splitlines() if line.startswith(b"Uid:")), [])
        if identity != [str(uid).encode()] * 4:
            return None
        before = read_proc(directory, "stat")
        command, fields = before.rsplit(b") ", 1)
        fields = fields.split()
        if fields[0] in (b"X", b"Z"):
            return None
        executable = os.readlink("exe", dir_fd=directory)
        runtime = COMMANDS.get(Path(executable).name)
        if runtime is None:
            # Omnius runs a Node launcher, a child CLI and a rendering worker
            # in the same process group. Only the foreground leader owns the row.
            foreground = fields[4] != b"0" and fields[2] == fields[5] and int(fields[2]) == int(pid)
            runtime = wrapped_runtime(directory, Path(executable).name, foreground)
        if runtime is None:
            # A wrapper can set its process name. Treat it only as a candidate.
            runtime = COMMANDS.get(command.split(b" (", 1)[1].decode("utf-8", "replace"))
        if runtime is None:
            return None
        result = {
            "id": hashlib.sha256(f"{boot_id}:{uid}:{pid}:{int(fields[19])}".encode()).hexdigest()[:32],
            "runtimeId": runtime,
            "status": "live",
            "confidence": "unverified",
        }
        leader = int(fields[3])
        if leader in qtty:
            result["qtty"] = qtty[leader]
        if tmux and leader in tmux:
            result["tmux"] = tmux[leader]
        if leader not in qtty and discover_screen and fields[4] != b"0" and not result.get("tmux"):
            from cloudflared_quick_tunnel_agent_terminal import screen_terminal

            if screen_terminal(leader):
                result["terminalSource"] = "screen"
        if (discover_gnome and fields[2] == fields[5]
                and not any(key in result for key in ("qtty", "tmux", "terminalSource"))):
            from cloudflared_quick_tunnel_gnome_terminal import SOURCE, gnome_terminal

            if gnome_terminal(leader, int(fields[4])):
                result["terminalSource"] = SOURCE
        try:
            cwd = os.readlink("cwd", dir_fd=directory)
            if (cwd.startswith("/") and len(cwd.encode("utf-8")) <= 256
                    and all(unicodedata.category(char) not in ("Cc", "Cf") for char in cwd)):
                result["cwd"] = cwd
        except (OSError, UnicodeError):
            pass
        return result
    except (OSError, ValueError, IndexError):
        return None
    finally:
        if directory is not None:
            os.close(directory)


def snapshot(proc: Path = Path("/proc"), *, qtty: dict[int, str] | None = None, locate: str | None = None,
             discover_gnome: bool = False) -> dict:
    uid = os.getuid()
    boot_id = (proc / "sys/kernel/random/boot_id").read_text().strip()
    if qtty is None:
        qtty = qtty_session_leaders(qtty_control_socket(uid))
    tmux = tmux_session_leaders(boot_id)
    runtimes = [{"runtimeId": runtime, "state": "unverified"} for runtime in COMMANDS.values()
                if agent_program(runtime)]
    sessions = []
    partial = False
    deadline = time.monotonic() + 0.5
    with os.scandir(proc) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_PROCESSES or time.monotonic() >= deadline:
                partial = True
                break
            if not entry.name.isdecimal():
                continue
            observation = process_observation(entry.path, entry.name, boot_id, uid, qtty, tmux, discover_gnome=discover_gnome)
            if observation is None:
                continue
            if locate is not None:
                if observation["id"] == locate:
                    sessions.append(observation | {"pid": entry.name})
                    break
                continue
            if len(sessions) >= MAX_SESSIONS:
                partial = True
                break
            sessions.append(observation)
    return {"runtimes": runtimes, "sessions": sorted(sessions, key=lambda row: row["id"]),
            "partial": partial, "observedAt": int(time.time())}


def discovery_enabled() -> bool:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return not (config / "pointblank-tty/agents-disabled").exists()


def agent_attachment(session_id: str, *, browser=False):
    """Resolve a live ID to an owned terminal. Terminal handles stay on the host."""
    if not REQUEST_ID.fullmatch(session_id) or not supported() or not own_account() or not discovery_enabled():
        raise ValueError("Agent attachment is unavailable for this account")
    bindings = qtty_bindings(qtty_control_socket(os.getuid()))
    observed = snapshot(qtty={pid: name for pid, (name, _) in bindings.items()}, locate=session_id, discover_gnome=True)
    if not observed["sessions"]:
        raise ValueError("The agent process is no longer available")
    row = observed["sessions"][0]
    pid = row["pid"]
    path = Path("/proc") / pid
    transcript = None
    if browser and row["runtimeId"] in ("codex", "pi", "freehand", "opencode", "omnius") and row.get("cwd"):
        from cloudflared_quick_tunnel_agent_transcript import LiveTranscript

        transcript = LiveTranscript(path, row["runtimeId"], row["cwd"])
    if row.get("qtty"):
        for name, reference in bindings.values():
            if name == row["qtty"] and reference:
                return "qtty", (name, reference, transcript)
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def live():
        current = process_observation(str(path), pid, boot_id, os.getuid(), {}, discover_screen=False)
        return current is not None and current["id"] == session_id

    mux = row.get("tmux")
    if mux:
        for server, socket_path in tmux_servers(boot_id):
            if server == mux["serverRef"] and live():
                return "tmux", (TMUX, socket_path, mux["paneId"], live, transcript)
    if row.get("terminalSource") == "screen":
        from cloudflared_quick_tunnel_agent_terminal import screen_terminal

        fields = (path / "stat").read_text().rsplit(") ", 1)[1].split()
        screen = screen_terminal(int(fields[3]))
        if screen and live():
            return "screen", (screen,)
    if row.get("terminalSource") == "gnome-x11":
        from cloudflared_quick_tunnel_gnome_terminal import gnome_terminal

        initial = (path / "stat").read_text().rsplit(") ", 1)[1].split()
        terminal = gnome_terminal(int(initial[3]), int(initial[4]))

        def foreground():
            if not live():
                return False
            with (path / "stat").open() as status:
                fields = status.read().rsplit(") ", 1)[1].split()
            return fields[3:5] == initial[3:5] and fields[2] == fields[5]

        if terminal and foreground():
            return "gnome-x11", (terminal, foreground, transcript)
    raise ValueError("The agent's terminal is no longer available for attachment.")


def local_inventory(*, discover_gnome: bool = False) -> tuple[dict | None, str | None]:
    if not supported() or not own_account():
        return None, "UNSUPPORTED"
    if not discovery_enabled():
        return None, "DISABLED"
    from cloudflared_quick_tunnel_agent_state import reconcile

    try:
        return reconcile(snapshot(discover_gnome=discover_gnome)), None
    except (OSError, ValueError, sqlite3.Error):
        return None, "UNAVAILABLE"


def freehand_session_metadata(root: Path) -> dict:
    """Read only FreeHand's session.json records, without running the native agent."""
    if not supported() or not own_account() or not discovery_enabled():
        return {"error": "UNSUPPORTED"}
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    results = []
    partial = False
    try:
        home_fd = os.open(root.parent, dir_flags)
        try:
            if os.fstat(home_fd).st_uid != os.getuid():
                return {"error": "UNAVAILABLE"}
            root_fd = os.open(root.name, dir_flags, dir_fd=home_fd)
        finally:
            os.close(home_fd)
    except FileNotFoundError:
        return {"sessions": results, "partial": False}
    except OSError:
        return {"error": "UNAVAILABLE"}
    try:
        if os.fstat(root_fd).st_uid != os.getuid():
            return {"error": "UNAVAILABLE"}
        deadline = time.monotonic() + 0.25
        with os.scandir(root_fd) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_NATIVE_SCAN or time.monotonic() >= deadline:
                    partial = True
                    break
                if not FREEHAND_SESSION.fullmatch(entry.name):
                    continue
                try:
                    fd = os.open(entry.name, dir_flags, dir_fd=root_fd)
                    try:
                        if os.fstat(fd).st_uid != os.getuid():
                            continue
                        record = freehand_record(fd, entry.name)
                    finally:
                        os.close(fd)
                except (OSError, ValueError, RecursionError):
                    continue
                if record is not None:
                    results.append(record)
    except OSError:
        return {"error": "UNAVAILABLE"}
    finally:
        os.close(root_fd)
    results.sort(key=lambda row: row["nativeSessionId"], reverse=True)
    return {"sessions": results[:MAX_NATIVE_RESULTS], "partial": partial or len(results) > MAX_NATIVE_RESULTS}


def freehand_record(directory: int, native_id: str) -> dict | None:
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("session.json", flags, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or not 0 < info.st_size <= 8192:
            return None
        data = source.read(8193)
    if len(data) > 8192:
        return None
    metadata = json.loads(data)
    if not isinstance(metadata, dict) or metadata.get("id") != native_id:
        return None
    cwd, created = metadata.get("cwd"), metadata.get("created")
    if (not isinstance(cwd, str) or not cwd.startswith("/") or len(cwd.encode()) > 256
            or any(unicodedata.category(char) in ("Cc", "Cf") for char in cwd)
            or not isinstance(created, str) or len(created) > 32):
        return None
    timestamp = datetime.fromisoformat(created)
    if timestamp.tzinfo is None:
        return None
    return {"runtimeId": "freehand", "nativeSessionId": native_id, "cwd": cwd,
            "createdAt": timestamp.isoformat(), "status": "saved"}


def print_inventory(*, discover_gnome: bool = False) -> int:
    result, error = local_inventory(discover_gnome=discover_gnome)
    print(json.dumps({"error": error} if error else {"result": result}, ensure_ascii=False))
    return int(error is not None)
