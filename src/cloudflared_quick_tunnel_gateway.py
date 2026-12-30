#!/usr/bin/python3
"""Bridge an authenticated browser WebSocket to a loopback OpenSSH PTY."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import signal
import socket
import stat
import struct
import sys
import tempfile
import time
from http import HTTPStatus
from pathlib import Path

from cryptography.exceptions import InvalidTag
from websockets.exceptions import ConnectionClosed
from websockets.legacy.server import WebSocketServerProtocol, serve

# The daemon runs this file with python3 -I, which leaves its directory off sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cloudflared_quick_tunnel_relay import RelayIdentity, load_identity, publish_network, publish_relay  # noqa: E402
from cloudflared_quick_tunnel_noise import MAX_MESSAGE, SecureSocket, SecureTransportError, respond  # noqa: E402
import cloudflared_quick_tunnel_agents as agents  # noqa: E402
from cloudflared_quick_tunnel_brokers import ESP_FRAME_LIMIT  # noqa: E402
from cloudflared_quick_tunnel_files import FileError, UploadRegistry, open_sftp, serve_files  # noqa: E402
from cloudflared_quick_tunnel_display import DesktopTunnelPool, desktop_channel  # noqa: E402
from cloudflared_quick_tunnel_serial import serial_channel, serial_list, serial_path, serial_settings  # noqa: E402
from cloudflared_quick_tunnel_terminal import (  # noqa: E402
    ProtocolError, TerminalSession, control_message, dimensions, resize, start_ssh,
)


TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
HELLO_TIMEOUT = 5
MAX_BROKER_MESSAGE = 16 * 1024
MAX_SESSIONS = 16
MAX_KEY_SIZE = 64 * 1024
SSH = "/usr/bin/ssh"
SSH_HOST = "127.0.0.1"
QTTY = "/usr/bin/qtty" if Path(__file__).parent == Path("/usr/libexec") else "/usr/local/bin/qtty"
TTY_DESKTOP = str(Path(QTTY).with_name("tty-desktop"))
QTTY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
PASSWORD_HOST_ALIAS = "tty-verified-host"


class TerminalProtocol(WebSocketServerProtocol):
    async def handshake(self, *args, **kwargs):
        # websockets 10 does not yet have the open_timeout option.
        return await asyncio.wait_for(super().handshake(*args, **kwargs), HELLO_TIMEOUT)


async def serve_broker(control: socket.socket, sessions: dict[str, TerminalSession]) -> None:
    control.setblocking(False)
    loop = asyncio.get_running_loop()
    while data := await loop.sock_recv(control, MAX_BROKER_MESSAGE):
        request = json.loads(data)
        ended = False
        if request["action"] == "end":
            session = sessions.get(request["id"])
            if session:
                await session.end_session("Ended by tunnel owner")
                ended = True
        response = {"sessions": [session.status(key) for key, session in sessions.items()], "ended": ended}
        await loop.sock_sendall(control, json.dumps(response).encode("utf-8"))


def login_parameters(hello: dict) -> tuple[str, int, int]:
    if hello.get("type") != "hello" or type(hello.get("v")) is not int or hello["v"] != 1:
        raise ProtocolError("bad_request", "Expected a version 1 terminal hello")
    user = hello.get("user")
    if not isinstance(user, str) or not USER_RE.fullmatch(user):
        raise ProtocolError("bad_request", "Invalid SSH username")
    return user, *dimensions(hello)


def remote_command(request: dict) -> list[str]:
    """Land browser logins in qtty so their terminals outlive the browser.

    "attach" returns to a named session; "fork" starts a new one in a named
    session's directory. Names are validated, so they are safe in the remote
    shell command line.
    """
    attach, fork = request.get("attach"), request.get("fork")
    for name in (attach, fork):
        if name is not None and (not isinstance(name, str) or not QTTY_NAME_RE.fullmatch(name)):
            raise ProtocolError("bad_request", "Invalid qtty session name")
    if not os.access(QTTY, os.X_OK):
        return []
    if fork is not None:
        return [QTTY, "login", "--fork", fork]
    return [QTTY, "login", attach] if attach is not None else [QTTY, "login"]


def owned_session(request: dict, sessions: dict[str, TerminalSession]) -> TerminalSession:
    """Find the session a resume or fork request proves it owns."""
    if type(request.get("v")) is not int or request["v"] != 1:
        raise ProtocolError("bad_request", "Expected a version 1 terminal request")
    session_id, secret = request.get("session"), request.get("resume")
    session = sessions.get(session_id) if isinstance(session_id, str) else None
    if (
        session is None
        or session.secret is None
        or not isinstance(secret, str)
        or not TOKEN_RE.fullmatch(secret)
        or not secrets.compare_digest(session.secret, secret)
    ):
        raise ProtocolError("expired", "The terminal session is no longer available")
    return session


def resume_target(request: dict, sessions: dict[str, TerminalSession]) -> tuple[TerminalSession, int]:
    """Validate a resume request. The per-session secret replaces the tunnel token."""
    session = owned_session(request, sessions)
    offset = request.get("offset")
    if type(offset) is not int or offset < 0:
        raise ProtocolError("bad_request", "Invalid output offset")
    return session, offset


def authenticated_ssh(session: TerminalSession, *, tty: bool = False) -> list[str]:
    # A missing or stale master must never fall back to a new SSH login.
    return [SSH, "-F", "none", *(("-tt", "-e", "none") if tty else ("-T",)), "-S", str(session.control_path),
            "-o", "ControlMaster=no", "-o", "ProxyCommand=false", "-o", "BatchMode=yes", "-l", session.user]


def desktop_helper() -> list[str]:
    if os.access(TTY_DESKTOP, os.X_OK):
        return [TTY_DESKTOP]
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        return [sys.executable, "--tty-desktop"]
    bundled = Path(__file__).with_name("cloudflared_quick_tunnel_screen.py")
    if bundled.is_file():
        return [sys.executable, "-I", str(bundled)]
    return []


def desktop_command(session: TerminalSession, provider: str | None = None) -> list[str]:
    command = [*desktop_helper(), "serve"]
    if provider:
        command += ["--join", provider]
    return [*authenticated_ssh(session), "--", SSH_HOST, shlex.join(command)]


def serial_command(session: TerminalSession, *args: str) -> list[str]:
    helper = [sys.executable, "--tty-serial"] if getattr(sys, "frozen", False) else [
        sys.executable, "-I", str(Path(__file__).with_name("cloudflared_quick_tunnel_serial.py")),
    ]
    return [*authenticated_ssh(session), "--", SSH_HOST, shlex.join([*helper, *args])]


def agent_inventory_supported() -> bool:
    holder_module = Path(__file__).with_name("cloudflared_quick_tunnel_qtty_holder.py")
    return agents.supported() and holder_module.is_file() and os.access(QTTY, os.X_OK)


async def read_agent_query(session: TerminalSession, runtime: str | None = None,
                           *, workspace: bool = False, capture: bool = False,
                           gnome: bool = False) -> tuple[dict | None, str | None]:
    process = None
    arguments = ["options", runtime] if runtime else ["list", "--json", *(["--gnome"] if gnome else [])]
    limit = agents.MAX_OPTIONS_REPLY if runtime else agents.MAX_HELPER_REPLY
    try:
        async with asyncio.timeout(5 if runtime else 3):
            # The account and command are selected here. The browser supplies neither.
            process = await asyncio.create_subprocess_exec(
                *authenticated_ssh(session), "--", SSH_HOST, QTTY, "agents", *arguments,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=limit,
            )
            try:
                await process.stdout.readexactly(limit + 1)
                return None, "UNAVAILABLE"
            except asyncio.IncompleteReadError as end:
                output = json.loads(end.partial)
            returncode = await process.wait()
            error = output.get("error")
            if error in ("UNSUPPORTED", "DISABLED", "UNAVAILABLE"):
                return None, error
            result = output.get("result")
            if returncode == 0 and isinstance(result, dict):
                if runtime:
                    return {"help": result["help"]}, None
                visible = {key: result[key] for key in ("runtimes", "sessions", "partial", "observedAt")}
                fields = {"id", "runtimeId", "status", "confidence", "cwd", "qtty", "tmux"}
                if workspace:
                    fields.add("worktree")
                else:
                    visible["runtimes"] = [row for row in visible["runtimes"]
                                           if row["runtimeId"] in agents.LEGACY_COMMANDS.values()]
                if capture:
                    fields.add("terminalSource")
                visible["sessions"] = [
                    {key: value for key, value in row.items() if key in fields}
                    for row in visible["sessions"]
                    if workspace or row["runtimeId"] in agents.LEGACY_COMMANDS.values()
                ]
                return visible, None
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError, TimeoutError):
        pass
    finally:
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            # Drain the bounded StreamReader so a paused pipe cannot delay shutdown.
            await process.stdout.read()
            await process.wait()
    return None, "UNAVAILABLE"


async def files_for_session(wire: SecureSocket, session: TerminalSession, request: dict) -> None:
    if not session.control_path or session.exited or session.ending:
        raise FileError("Sign in to the terminal before browsing files.")
    args = authenticated_ssh(session)
    if session.file_uploads is None:
        session.file_uploads = UploadRegistry()

        async def cleanup_uploads():
            uploads = session.file_uploads
            uploads.closed = True
            if not any(not item.committed for item in uploads.uploads.values()):
                return
            process = None
            try:
                async with asyncio.timeout(4):
                    process = await asyncio.create_subprocess_exec(
                        *args, "-s", "--", SSH_HOST, "sftp", stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                    await uploads.cleanup(await open_sftp(process))
            except (OSError, FileError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                pass
            finally:
                if process is not None and process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()

        session.file_cleanup = cleanup_uploads
    cwd = request.get("cwd")
    cwd = cwd.encode() if isinstance(cwd, str) and cwd.startswith("/") and "\x00" not in cwd else None
    name = request.get("qtty")
    if isinstance(name, str) and QTTY_NAME_RE.fullmatch(name) and os.access(QTTY, os.X_OK):
        inspect = await asyncio.create_subprocess_exec(
            *args, "--", SSH_HOST, QTTY, "cwd", name,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(inspect.communicate(), 3)
            location = json.loads(output) if inspect.returncode == 0 else None
            if isinstance(location, str) and location.startswith("/") and "\x00" not in location:
                cwd = location.encode(errors="surrogateescape")
        except (ValueError, UnicodeError, asyncio.TimeoutError):
            pass
        finally:
            if inspect.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    inspect.kill()
                await inspect.wait()
    process = await asyncio.create_subprocess_exec(
        *args, "-s", "--", SSH_HOST, "sftp",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    work = asyncio.create_task(serve_files(wire, process, cwd, session.file_uploads))
    tasks = (work, asyncio.create_task(wire.wait_closed()), asyncio.create_task(session.finished.wait()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if work not in done:
            await wire.close()
            # Let the SFTP upload remove its partial file before cancelling the operation.
            done, _ = await asyncio.wait([work], timeout=2)
        if work in done:
            work.result()
    except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError) as error:
        raise FileError("SSH file access is unavailable. Sign in and verify SFTP is enabled on the host.") from error
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            await process.wait()


def encrypted_openssh_key(data: bytes) -> bool:
    lines = data.splitlines()
    if (
        len(lines) < 3
        or lines[0] != b"-----BEGIN OPENSSH PRIVATE KEY-----"
        or lines[-1] != b"-----END OPENSSH PRIVATE KEY-----"
    ):
        return False
    try:
        envelope = base64.b64decode(b"".join(lines[1:-1]), validate=True)
        magic = b"openssh-key-v1\0"
        if not envelope.startswith(magic):
            return False
        cipher_size = struct.unpack_from("!I", envelope, len(magic))[0]
        cipher_start = len(magic) + 4
        cipher_end = cipher_start + cipher_size
        cipher = envelope[cipher_start:cipher_end]
        # OpenSSH requires a nonempty passphrase for encrypted bcrypt keys.
        return bool(
            cipher and cipher != b"none" and envelope[cipher_end:].startswith(b"\0\0\0\x06bcrypt")
        )
    except (ValueError, struct.error):
        return False


def stage_identity(directory: Path) -> Path | None:
    source = Path.home() / ".ssh" / "cloudflared-quick-tunnel"
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as key:
            info = os.fstat(key.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return None
            data = key.read(MAX_KEY_SIZE + 1)
    except OSError:
        return None
    if len(data) > MAX_KEY_SIZE or not encrypted_openssh_key(data):
        return None
    # Use a private snapshot so the verified file is the one OpenSSH reads.
    identity = directory / "identity"
    with os.fdopen(os.open(identity, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as key:
        key.write(data)
    return identity


def stage_host_keys(directory: Path) -> Path:
    known_hosts = directory / "known_hosts"
    with known_hosts.open("w", encoding="ascii") as destination:
        for key in sorted(Path("/etc/ssh").glob("ssh_host_*_key.pub")):
            try:
                key_type, value, *_ = key.read_bytes().decode("ascii").split()
            except (OSError, UnicodeError, ValueError):
                continue
            destination.write(f"{SSH_HOST} {key_type} {value}\n")
    return known_hosts


def password_host_key(directory: Path, known_hosts: Path):
    """Pin a single locally configured public key for password enrollment."""
    algorithms = {
        "ssh-ed25519": "ssh-ed25519", "ecdsa-sha2-nistp256": "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384": "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521": "ecdsa-sha2-nistp521",
        "ssh-rsa": "rsa-sha2-512,rsa-sha2-256",
    }
    keys = {}
    for line in known_hosts.read_text(encoding="ascii").splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] in algorithms:
            keys.setdefault(fields[1], fields[2])
    for kind, algorithm in algorithms.items():
        value = keys.get(kind)
        if not value:
            continue
        try:
            public_key = base64.b64decode(value, validate=True)
        except ValueError:
            continue
        if not public_key:
            continue
        pinned = directory / "password-host"
        pinned.write_text(f"{PASSWORD_HOST_ALIAS} {kind} {value}\n", encoding="ascii")
        fingerprint = base64.b64encode(hashlib.sha256(public_key).digest()).decode("ascii").rstrip("=")
        return pinned, algorithm, "SHA256:" + fingerprint
    return None


def askpass_path() -> str | None:
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        return sys.executable
    helper = Path(__file__).with_name("cloudflared_quick_tunnel_askpass.py")
    return str(helper) if os.access(helper, os.X_OK) else None


class PasswordUnavailable(ProtocolError):
    pass


async def authenticate_password(websocket, user, host_key, helper, launch):
    pinned, algorithm, fingerprint = host_key
    token = secrets.token_bytes(32)
    prompt = asyncio.get_running_loop().create_future()
    session = None

    async def receive_helper(reader, writer):
        try:
            secret = await asyncio.wait_for(reader.readexactly(len(token)), 2)
            if not prompt.done() and secrets.compare_digest(secret, token):
                prompt.set_result(writer)
                return
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError):
            pass
        writer.close()

    async def wait_for_ssh(check, message):
        while not check():
            if session.exited:
                raise ProtocolError("ssh_auth", message)
            await asyncio.sleep(.05)

    with tempfile.TemporaryDirectory(prefix="tty-auth-", dir="/tmp") as directory:
        path = str(Path(directory) / "ssh")
        listener = await asyncio.start_unix_server(receive_helper, path=path)
        try:
            env = {
                **os.environ, "SSH_ASKPASS": helper, "SSH_ASKPASS_REQUIRE": "force",
                "TTY_ASKPASS_SOCKET": path, "TTY_ASKPASS_TOKEN": token.hex(),
                "TTY_ASKPASS_PROMPT": f"{user}@{PASSWORD_HOST_ALIAS}'s password: ",
            }
            options = [
                "-o", f"GlobalKnownHostsFile={pinned}", "-o", "UserKnownHostsFile=none",
                "-o", f"HostKeyAlias={PASSWORD_HOST_ALIAS}", "-o", f"HostKeyAlgorithms={algorithm}",
                "-o", "PreferredAuthentications=password", "-o", "PasswordAuthentication=yes",
                "-o", "NumberOfPasswordPrompts=1",
            ]
            session, ready = launch(options, env)
            # OpenSSH requests a password only after verifying the pinned host key.
            try:
                await asyncio.wait_for(wait_for_ssh(
                    prompt.done, "The host did not accept password authentication.",
                ), 12)
            except (ProtocolError, asyncio.TimeoutError) as error:
                raise PasswordUnavailable("ssh_auth", str(error) or "SSH password authentication timed out.") from None
            challenge = secrets.token_urlsafe(24)
            await websocket.send(json.dumps({
                "type": "ssh-password", "challenge": challenge, "hostKey": fingerprint,
            }))
            request = control_message(await asyncio.wait_for(websocket.recv(), 75))
            password = request.get("password")
            if request.get("type") != "ssh-password" or request.get("challenge") != challenge or not isinstance(password, str):
                raise ProtocolError("ssh_auth", "Invalid SSH password response.")
            try:
                value = password.encode("utf-8")
            except UnicodeError:
                value = b""
            if not 1 <= len(value) <= 1024 or any(byte in value for byte in (b"\0", b"\r", b"\n")):
                raise ProtocolError("ssh_auth", "The SSH password cannot be sent.")
            writer = prompt.result()
            writer.write(value + b"\n")
            await asyncio.wait_for(writer.drain(), 3)
            writer.close()
            del request, password, value
            # The private ControlMaster listener is created after SSH user authentication succeeds.
            await asyncio.wait_for(wait_for_ssh(
                session.control_path.is_socket, "SSH rejected the password.",
            ), 12)
            session.password_host_key = fingerprint
            return session, ready | {"auth": "password", "hostKey": fingerprint}
        except BaseException as problem:
            if session is not None:
                await session.close()
            if isinstance(problem, asyncio.TimeoutError):
                raise ProtocolError("ssh_auth", "SSH authentication timed out.") from None
            raise
        finally:
            listener.close()
            await listener.wait_closed()
            if not prompt.done():
                prompt.cancel()
            elif not prompt.cancelled():
                prompt.result().close()


async def process_request(path, _headers):
    if path not in ("/ws/v2", "/ws/v2/esp"):
        return HTTPStatus.NOT_FOUND, [], b"Not found\n"
    return None


async def run_gateway(token: str, directory: Path, control: socket.socket | None, *, publish=None) -> None:
    psk = base64.urlsafe_b64decode(token + "=")
    identity = stage_identity(directory)
    known_hosts = stage_host_keys(directory)
    helper = askpass_path()
    password_target = password_host_key(directory, known_hosts) if helper else None
    command = [
        SSH, "-F", "none", "-tt", "-e", "none",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"GlobalKnownHostsFile={known_hosts} /etc/ssh/ssh_known_hosts /etc/ssh/ssh_known_hosts2",
        "-o", "UpdateHostKeys=no",
        "-o", "IdentitiesOnly=yes",
        "-o", f"IdentityFile={identity or 'none'}",
        "-o", "IdentityAgent=none",
        "-o", "PreferredAuthentications=publickey,keyboard-interactive,password",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=30",
    ]
    sessions: dict[str, TerminalSession] = {}
    desktop_tunnels = DesktopTunnelPool()
    agent_workers = asyncio.Semaphore(4)

    async def agent_control(websocket: SecureSocket, request: dict):
        session = owned_session(request, sessions)
        request_id = agents.inventory_request(request)
        if request_id is None:
            supplied_id = request.get("requestId")
            if isinstance(supplied_id, str) and agents.REQUEST_ID.fullmatch(supplied_id):
                await websocket.send(json.dumps(agents.error_reply(supplied_id, "INVALID_ARGUMENT")))
                return
            raise ProtocolError("bad_request", agents.ERRORS["INVALID_ARGUMENT"])
        response = {"type": "agent-response", "v": 1, "requestId": request_id, "ok": True}
        method = request["method"]
        gnome = method == agents.GNOME_INVENTORY
        capture = gnome or method == agents.CAPTURE_INVENTORY
        workspace = capture or method == agents.WORKSPACE_INVENTORY
        inventory = workspace or request["method"] == agents.METHOD
        runtime = request.get("runtimeId")
        error = None
        if not ((session.agent_access and request["method"] == agents.METHOD)
                or (session.agent_workspace and (workspace or runtime))):
            error = "UNSUPPORTED"
        elif (not session.attachment or session.exited or session.ending
              or not session.control_path or not session.control_path.is_socket()):
            error = "AUTH_REQUIRED"
        elif (inventory and session.agent_inventory and session.agent_inventory[2] == method
              and time.monotonic() - session.agent_inventory[0] < 15):
            response["result"] = session.agent_inventory[1]
        elif session.agent_scan_in_progress or agent_workers.locked():
            error = "BUSY"
        else:
            session.agent_scan_in_progress = True
            try:
                async with agent_workers:
                    result, error = await read_agent_query(session, runtime, workspace=workspace, capture=capture, gnome=gnome)
                if session.exited or session.ending or not session.attachment:
                    error = "AUTH_REQUIRED"
                elif error is None:
                    response["result"] = result
                    if inventory:
                        session.agent_inventory = (time.monotonic(), result, method)
            finally:
                session.agent_scan_in_progress = False
        payload = json.dumps(agents.error_reply(request_id, error) if error else response,
                             ensure_ascii=False, separators=(",", ":"))
        try:
            if len(payload.encode()) > (agents.MAX_REPLY if inventory else agents.MAX_OPTIONS_REPLY - 64):
                raise UnicodeError("Agent reply too large")
        except UnicodeError:
            payload = json.dumps(agents.error_reply(request_id, "UNAVAILABLE"))
        await websocket.send(payload)

    def launch(user, cols, rows, remote, resumable, control, options=(), env=None, *, offer_agents=False,
               offer_workspace=False, authenticated_parent=None):
        if len(sessions) >= MAX_SESSIONS:
            raise ProtocolError("busy", "Too many terminal sessions", 1013)
        session_id = secrets.token_hex(16)
        # The first login becomes an OpenSSH master; forks reuse its
        # authentication. If the master is gone, ssh simply asks again.
        control = control or directory / f"cm-{session_id}"
        multiplex = ["-o", "ControlMaster=auto", "-o", f"ControlPath={control}", "-o", "ControlPersist=60"]
        args = [command[0], *options, *command[1:], *multiplex, "-l", user, "--", SSH_HOST, *remote]
        if authenticated_parent is not None:
            args = [*authenticated_ssh(authenticated_parent, tty=True), "--", SSH_HOST, shlex.join(remote)]
        pid, fd = start_ssh(args, cols, rows, env=env) if env else start_ssh(args, cols, rows)
        session = sessions[session_id] = TerminalSession(
            user, pid, fd, resumable, lambda: sessions.pop(session_id, None),
        )
        session.control_path = control
        ready = {"type": "ready", "v": 1}
        if resumable:
            ready |= {"session": session_id, "resume": session.secret, "files": True, "serial": True,
                      "serialRemote": True, "multipath": 1}
            if offer_agents and agent_inventory_supported():
                session.agent_access = ready["agent_control_v1"] = True
                if offer_workspace:
                    session.agent_workspace = ready["agent_workspace_v1"] = True
                    ready["agent_capture_v1"] = True
                    ready["agent_capture_v2"] = True

            async def direct_files(wire):
                try:
                    request = control_message(await asyncio.wait_for(wire.recv(), HELLO_TIMEOUT))
                    if request.get("type") != "files" or owned_session(request, sessions) is not session:
                        raise ProtocolError("files", "The file offer belongs to another SSH session.")
                    await files_for_session(wire, session, request)
                except FileError as error:
                    await report_error(wire, ProtocolError("files", str(error)))
                except ProtocolError as error:
                    await report_error(wire, error)
                except (ConnectionClosed, SecureTransportError, asyncio.TimeoutError):
                    pass

            session.upgrade_files = lambda attachment: desktop_tunnels.files(attachment, direct_files)
            if desktop_helper():
                ready["desktop"] = True
                session.upgrade_desktop = lambda attachment: desktop_tunnels.upgrade(
                    attachment, desktop_command(session, attachment.desktop_provider))
        return session, ready

    async def open_session(websocket: SecureSocket, hello: dict):
        if hello.get("chat") is True:
            raise ProtocolError("ssh_auth", "Enter the SSH username for this host.")
        user, cols, rows = login_parameters(hello)
        remote = remote_command(hello)
        resumable = hello.get("resume") is True
        offer_agents = hello.get("agent_control_v1") is True
        offer_workspace = hello.get("agent_workspace_v1") is True
        auth = hello.get("auth")
        if auth == "password" or (auth == "password-if-available" and password_target and not identity):
            if not password_target:
                raise ProtocolError("ssh_auth", "This tray cannot verify an SSH host key for quick reconnect.")
            expected = hello.get("hostKey")
            if expected is not None and expected != password_target[2]:
                raise ProtocolError("ssh_host", "The SSH host key changed. Verify the host before saving a new login.")
            try:
                session, ready = await authenticate_password(
                    websocket, user, password_target, helper,
                    lambda options, env: launch(user, cols, rows, remote, resumable, None, options, env,
                                                offer_agents=offer_agents, offer_workspace=offer_workspace),
                )
            except PasswordUnavailable:
                if auth == "password":
                    raise
            else:
                return session, session.claim(websocket, 0), ready
        session, ready = launch(user, cols, rows, remote, resumable, None, offer_agents=offer_agents,
                                offer_workspace=offer_workspace)
        return session, session.claim(websocket, 0), ready

    async def fork_session(websocket: SecureSocket, request: dict):
        parent = owned_session(request, sessions)
        cols, rows = dimensions(request)
        authenticated_parent = None
        if "agent" in request:
            if (not parent.agent_workspace or not parent.attachment or parent.exited or parent.ending
                    or not parent.control_path or not parent.control_path.is_socket()):
                raise ProtocolError("agent_workspace", "Sign in to a host with agent workspace support.")
            try:
                agents.agent_workspace_request(request["agent"])
                payload = base64.urlsafe_b64encode(json.dumps(request["agent"], ensure_ascii=False).encode())
                if len(payload) > 32000:
                    raise ValueError("Agent launch arguments are too large.")
            except ValueError as error:
                raise ProtocolError("agent_workspace", "Invalid agent workspace request.") from error
            remote = [QTTY, "agents", "workspace", payload.decode("ascii")]
            authenticated_parent = parent
        else:
            remote = remote_command(request)
        session, ready = launch(parent.user, cols, rows, remote, True, parent.control_path,
                                offer_agents=request.get("agent_control_v1") is True,
                                offer_workspace=request.get("agent_workspace_v1") is True,
                                authenticated_parent=authenticated_parent)
        return session, session.claim(websocket, 0), ready

    async def resume_session(websocket: SecureSocket, request: dict):
        session, offset = resume_target(request, sessions)
        resize(session.fd, *dimensions(request))
        attachment = session.claim(websocket, offset)
        resumed = {"type": "resumed", "v": 1, "in": session.received, "offset": attachment.position, "serial": True,
                   "serialRemote": True, "multipath": 1}
        session.agent_access = request.get("agent_control_v1") is True and agent_inventory_supported()
        session.agent_workspace = session.agent_access and request.get("agent_workspace_v1") is True
        if session.agent_access:
            resumed["agent_control_v1"] = True
        if session.agent_workspace:
            resumed["agent_workspace_v1"] = True
            resumed["agent_capture_v1"] = True
            resumed["agent_capture_v2"] = True
        if session.password_host_key:
            resumed |= {"auth": "password", "hostKey": session.password_host_key, "files": True,
                        "desktop": bool(session.upgrade_desktop)}
        return session, attachment, resumed

    async def handle(relay: TerminalProtocol) -> None:
        try:
            handshake = await asyncio.wait_for(relay.recv(), HELLO_TIMEOUT)
            reply, incoming, outgoing = respond(psk, handshake)
            await relay.send(reply)
        except (asyncio.TimeoutError, ValueError, InvalidTag):
            await relay.close(1008)
            return
        except ConnectionClosed:
            return
        max_frame = ESP_FRAME_LIMIT if relay.path == "/ws/v2/esp" else MAX_MESSAGE
        frame_hint = relay.request_headers.get("X-TTY-Preferred-Frame", "")
        preferred = int(frame_hint) if re.fullmatch(r"[0-9]{2,5}", frame_hint) and 48 <= int(frame_hint) <= MAX_MESSAGE else None
        websocket = SecureSocket(relay, incoming, outgoing, max_frame, preferred)
        try:
            try:
                message = await asyncio.wait_for(websocket.recv(), HELLO_TIMEOUT)
            except asyncio.TimeoutError:
                raise ProtocolError("timeout", "Timed out waiting for terminal hello") from None
            request = control_message(message)
            if max_frame == ESP_FRAME_LIMIT and request.get("type") in ("desktop", "files", "serial", "lane", "agent-control"):
                raise ProtocolError("unsupported", "This route supports terminal traffic only.")
            if request.get("type") == "lane":
                session, offset = resume_target(request, sessions)
                request = await session.serve_parallel(websocket, offset)
                if request is None:
                    return
                claimed, _ = resume_target(request, sessions)
                if claimed is not session:
                    raise ProtocolError("bad_request", "A parallel path can only resume its own session")
            if request.get("type") == "agent-control":
                await agent_control(websocket, request)
                return
            if request.get("type") == "files":
                await files_for_session(websocket, owned_session(request, sessions), request)
                return
            if request.get("type") == "serial":
                session = owned_session(request, sessions)
                if (not session.attachment or session.exited or session.ending or
                        not session.control_path or not session.control_path.is_socket()):
                    raise ProtocolError("serial", "Finish signing in to the remote terminal first.")
                mode = request.get("mode", "share")
                if mode == "list":
                    await serial_list(websocket, session.attachment, serial_command(session, "list"))
                elif mode == "remote":
                    path = request.get("path")
                    if not serial_path(path):
                        raise ProtocolError("serial", "Select a remote serial device from the device list.")
                    settings = serial_settings(request.get("settings"))
                    await serial_channel(websocket, session.attachment,
                                         serial_command(session, "open", path, json.dumps(settings)), path)
                elif mode == "share":
                    await serial_channel(websocket, session.attachment, serial_command(session))
                else:
                    raise ProtocolError("serial", "Invalid serial device direction.")
                return
            if request.get("type") == "desktop":
                session = owned_session(request, sessions)
                if not session.upgrade_desktop or not session.attachment or session.exited or session.ending:
                    raise ProtocolError("desktop", "Sign in to a terminal with desktop sharing available.")
                await desktop_channel(websocket, session.attachment, desktop_command(session))
                return
            start = {"resume": resume_session, "fork": fork_session}.get(request.get("type"), open_session)
            session, attachment, header = await start(websocket, request)
            if max_frame == ESP_FRAME_LIMIT:
                for capability in ("desktop", "files", "serial", "serialRemote", "multipath",
                                   "agent_control_v1", "agent_workspace_v1", "agent_capture_v1", "agent_capture_v2"):
                    header.pop(capability, None)
            await session.serve(attachment, header)
        except ConnectionClosed:
            return
        except SecureTransportError:
            await relay.close(1008)
        except OSError:
            await report_error(websocket, ProtocolError("ssh_error", "Terminal I/O failed", 1011))
        except ProtocolError as exc:
            await report_error(websocket, exc)
        except FileError as exc:
            await report_error(websocket, ProtocolError("files", str(exc)))

    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    logger = logging.getLogger("terminal-websocket")
    logger.disabled = True  # Never log request headers, protocol frames or terminal bytes.
    try:
        async with serve(
            handle, SSH_HOST, 0, create_protocol=TerminalProtocol, process_request=process_request,
            logger=logger, server_header=None, compression=None, close_timeout=0.5,
            max_size=MAX_MESSAGE, max_queue=4,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            tasks = {asyncio.create_task(stopped.wait())}
            if control is not None:
                tasks.add(asyncio.create_task(serve_broker(control, sessions)))
            if publish is not None:
                tasks.add(asyncio.create_task(publish(port)))
            try:
                if publish is None:
                    print(port, flush=True)
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                # Detached sessions have no connection handler to stop their PTYs.
                await asyncio.gather(*(session.close() for session in list(sessions.values())))
    finally:
        await desktop_tunnels.close()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


async def report_error(websocket: SecureSocket, error: ProtocolError) -> None:
    try:
        await websocket.send(json.dumps({"type": "error", "code": error.code, "message": str(error)}))
        await websocket.close(error.close_code)
    except ConnectionClosed:
        pass


async def publish_desktop(port: int, cloudflared: str) -> None:
    loop = asyncio.get_running_loop()
    eof = asyncio.StreamReader()
    pipe, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(eof), sys.stdin.buffer)
    try:
        tunnel = await asyncio.create_subprocess_exec(
            cloudflared, "tunnel", "--config", os.devnull, "--no-autoupdate", "--metrics", "localhost:0",
            "--url", f"http://127.0.0.1:{port}", stdin=asyncio.subprocess.DEVNULL,
        )
        tasks = [asyncio.create_task(eof.read()), asyncio.create_task(tunnel.wait())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if tunnel.returncode is None:
                try:
                    tunnel.terminate()
                    await asyncio.wait_for(tunnel.wait(), 3)
                except ProcessLookupError:
                    pass
                except asyncio.TimeoutError:
                    tunnel.kill()
                    await tunnel.wait()
    finally:
        pipe.close()


async def publish_desktop_relay(port: int, identity: RelayIdentity) -> None:
    loop = asyncio.get_running_loop()
    eof = asyncio.StreamReader()
    pipe, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(eof), sys.stdin.buffer)
    tasks = [
        asyncio.create_task(eof.read()),
        asyncio.create_task(publish_network(port, identity, on_ready=lambda: print(identity.link, flush=True))),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        pipe.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main(args: list[str] | None = None) -> int:
    args = sys.argv[1:] if args is None else args
    if not os.getuid() or not os.geteuid() or not os.access(SSH, os.X_OK):
        return 1
    if not args:
        return 1
    relay_desktop = args[0] == "--relay-desktop"
    relay_broker = args[0] == "--relay"
    identity = None
    if relay_desktop:
        try:
            identity = load_identity(
                Path.home() / ".local/state/pointblank-tty/relay-identity",
                rotate=args[1:] == ["--cycle"],
            )
        except (OSError, ValueError):
            print("Could not read or write the private Relay identity.", flush=True)
            return 1
    elif relay_broker:
        try:
            seed = bytes.fromhex(sys.stdin.buffer.readline(66).decode("ascii").strip())
        except ValueError:
            return 1
        if len(seed) != 32 or len(args) != 2:
            return 1
        identity = RelayIdentity(seed)

    token = identity.token if identity else sys.stdin.buffer.readline(45).rstrip(b"\n").decode("ascii", errors="replace")
    if not TOKEN_RE.fullmatch(token):
        return 1
    os.environ["TERM"] = "xterm-256color"
    # A short path leaves space for OpenSSH's control sockets, including on macOS.
    with tempfile.TemporaryDirectory(prefix="quick-tunnel-tty-", dir="/tmp") as private_dir:
        directory = Path(private_dir)
        if relay_desktop or (len(args) == 2 and args[0] == "--desktop"):
            with socket.socket() as ssh:
                ssh.settimeout(1)
                if ssh.connect_ex((SSH_HOST, 22)):
                    print("No local SSH server is accepting connections on port 22.", flush=True)
                    return 1
            publish = (lambda port: publish_desktop_relay(port, identity)) if relay_desktop else (
                lambda port: publish_desktop(port, args[1])
            )
            asyncio.run(run_gateway(token, directory, None, publish=publish))
        else:
            with socket.socket(fileno=int(args[-1])) as control:
                control.set_inheritable(False)
                publish = None
                if identity:
                    publish = lambda port: publish_network(port, identity, on_ready=lambda: print("ready", flush=True))
                asyncio.run(run_gateway(token, directory, control, publish=publish))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
