"""Desktop side channel and one-use faster connection for an authenticated SSH pane."""

import asyncio
import base64
import contextlib
import json
import os
import re
import secrets
import socket
from pathlib import Path
from shutil import which

from cryptography.exceptions import InvalidTag
from websockets.exceptions import ConnectionClosed
from websockets.legacy.server import serve

from cloudflared_quick_tunnel_noise import MAX_MESSAGE, SecureSocket, SecureTransportError, respond
from cloudflared_quick_tunnel_terminal import ProtocolError, control_message

MAX_FRAME = 4 * 1024 * 1024
HELLO_TIMEOUT = 5
QUICK_HOST = re.compile(rb"https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com)\b")
COMMANDS = frozenset({"desktop-select", "desktop-list", "desktop-frame", "desktop-stream", "desktop-stream-ack", "desktop-control",
                      "desktop-release", "desktop-pointer", "desktop-key", "desktop-text", "desktop-guac",
                      "desktop-clipboard-get", "desktop-clipboard-set", "desktop-audio", "desktop-mic"})
BUSY_MESSAGE = "Desktop sharing is already connected to this terminal."


async def stop_process(process) -> None:
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), 2)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()


async def desktop_channel(wire, attachment, command) -> None:
    if attachment.closed.is_set() or attachment.desktop_channels >= 2:
        await wire.send(json.dumps({"type": "desktop-error", "message": BUSY_MESSAGE}))
        return
    attachment.desktop_channels += 1
    process = None
    ready = False

    async def to_browser():
        nonlocal ready
        guacamole = False
        expected = 0
        while True:
            length = int.from_bytes(await process.stdout.readexactly(4), "big")
            if length < 2 or length > MAX_FRAME + 1:
                raise ProtocolError("desktop", "Invalid desktop response")
            packet = await process.stdout.readexactly(length)
            if packet[0] == ord("f") and expected == len(packet) - 1:
                expected = 0
                # The Noise transport splits the frame while keeping it off the SSH PTY.
                await wire.send(packet[1:])
            elif packet[0] == ord("g") and guacamole and length <= 49153:
                await wire.send(packet[1:])
            elif packet[0] == ord("j") and not expected and length <= 32768:
                payload = json.loads(packet[1:])
                if payload.get("type") == "desktop-ready":
                    ready = True
                    guacamole = payload.get("backend") in ("rdp", "vnc")
                    provider = payload.pop("provider_id", None)
                    if guacamole and isinstance(provider, str) and re.fullmatch(r"\$[A-Za-z0-9_-]{1,80}", provider):
                        attachment.desktop_provider = provider
                    attachment.desktop_ready += 1
                if payload.get("type") == "desktop-frame":
                    expected = payload.get("bytes")
                    if type(expected) is not int or not 0 < expected <= MAX_FRAME:
                        raise ProtocolError("desktop", "Invalid desktop frame")
                await wire.send(json.dumps(payload))
                if payload.get("type") == "desktop-error":
                    return
            else:
                raise ProtocolError("desktop", "Invalid desktop packet")

    async def to_host():
        async for incoming in wire:
            request = control_message(incoming)
            if request.get("type") not in COMMANDS:
                raise ProtocolError("desktop", "Invalid desktop request")
            process.stdin.write(json.dumps(request).encode() + b"\n")
            await process.stdin.drain()

    tasks = []
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        tasks = [asyncio.create_task(job) for job in (to_browser(), to_host(), attachment.closed.wait(), wire.wait_closed())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (ConnectionClosed, SecureTransportError):
        pass
    except (OSError, asyncio.IncompleteReadError, ValueError, ProtocolError):
        with contextlib.suppress(ConnectionClosed, SecureTransportError):
            await wire.send(json.dumps({"type": "desktop-error", "message":
                "Desktop sharing ended." if ready else "The host desktop did not start. Reconnect to the terminal and retry."}))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if process is not None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 1)
            except asyncio.TimeoutError:
                await stop_process(process)
        attachment.desktop_channels -= 1
        if ready:
            attachment.desktop_ready -= 1


class QuickTunnelRateLimited(OSError):
    pass


async def quick_hostname(tunnel) -> str:
    hostname = None
    while line := await tunnel.stderr.readline():
        if b'429 Too Many Requests' in line or b'error code: 1015' in line:
            raise QuickTunnelRateLimited("Quick Tunnel provisioning rate limited")
        match = QUICK_HOST.search(line)
        if match:
            hostname = match.group(1).decode("ascii")
        if hostname and b"Registered tunnel connection" in line:
            return hostname
    raise OSError("Quick Tunnel could not start")


async def drain_logs(tunnel) -> None:
    while await tunnel.stderr.read(4096):
        pass


async def wait_for_dns(hostname: str) -> None:
    loop = asyncio.get_running_loop()
    while True:
        try:
            await loop.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
            return
        except socket.gaierror:
            await asyncio.sleep(1)


def cloudflared_path() -> str | None:
    bundled = Path(__file__).with_name("cloudflared-quick-tunnel-cloudflared")
    return str(bundled) if os.access(bundled, os.X_OK) else which("cloudflared")


class DesktopOffer:
    def __init__(self, attachment, command, handler=None):
        self.attachment = attachment
        self.command = command
        self.handler = handler
        self.path = "/ws/v2" if handler else "/ws/desktop"
        self.secret = secrets.token_bytes(32)
        self.opened = asyncio.Event()
        self.finished = asyncio.Event()
        self.endpoint = None


class DesktopTunnelPool:
    """Reuse one public tunnel without sharing any desktop authentication key."""

    def __init__(self):
        self.listener = None
        self.tunnel = None
        self.log_task = None
        self.start_task = None
        self.hostname = None
        self.pending = {}
        self.handshakes = 0
        self.retry_at = 0
        self.closed = False

    async def connect(self, endpoint):
        if endpoint.path not in ("/ws/desktop", "/ws/v2") or not self.pending or self.handshakes >= 24:
            await endpoint.close(1008)
            return
        self.handshakes += 1
        offer = None
        try:
            incoming = await asyncio.wait_for(endpoint.recv(), HELLO_TIMEOUT)
            for secret, candidate in self.pending.items():
                if candidate.path != endpoint.path or candidate.attachment.closed.is_set():
                    continue
                try:
                    reply, read_key, write_key = respond(secret, incoming)
                except (InvalidTag, ValueError):
                    continue
                offer = candidate
                break
            if offer is None:
                await endpoint.close(1008)
                return
            self.pending.pop(offer.secret)
            offer.endpoint = endpoint
            offer.opened.set()
        except (asyncio.TimeoutError, ConnectionClosed):
            await endpoint.close(1008)
            return
        finally:
            self.handshakes -= 1
        try:
            await endpoint.send(reply)
            wire = SecureSocket(endpoint, read_key, write_key)
            if offer.handler:
                await offer.handler(wire)
            else:
                await desktop_channel(wire, offer.attachment, offer.command)
        except ConnectionClosed:
            pass
        finally:
            offer.finished.set()

    async def stop_tunnel(self):
        listener, tunnel, logs = self.listener, self.tunnel, self.log_task
        self.listener = self.tunnel = self.log_task = self.hostname = None
        if listener:
            listener.close()
            await listener.wait_closed()
        if tunnel:
            await stop_process(tunnel)
        if logs:
            logs.cancel()
            await asyncio.gather(logs, return_exceptions=True)

    async def start(self):
        await self.stop_tunnel()
        if asyncio.get_running_loop().time() < self.retry_at:
            raise QuickTunnelRateLimited("Quick Tunnel is cooling down")
        binary = cloudflared_path()
        if not binary:
            raise OSError("cloudflared is unavailable")
        try:
            self.listener = await serve(self.connect, "127.0.0.1", 0, compression=None,
                                        close_timeout=.5, max_size=MAX_MESSAGE, max_queue=4)
            port = self.listener.sockets[0].getsockname()[1]
            self.tunnel = await asyncio.create_subprocess_exec(
                binary, "tunnel", "--config", os.devnull, "--no-autoupdate", "--metrics", "127.0.0.1:0",
                "--url", f"http://127.0.0.1:{port}", stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            hostname = await asyncio.wait_for(quick_hostname(self.tunnel), 25)
            self.log_task = asyncio.create_task(drain_logs(self.tunnel))
            await asyncio.wait_for(wait_for_dns(hostname), 12)
            self.hostname = hostname
        except BaseException as error:
            if isinstance(error, QuickTunnelRateLimited):
                self.retry_at = asyncio.get_running_loop().time() + 120
            await self.stop_tunnel()
            raise

    async def ensure(self):
        if self.closed:
            raise OSError("Desktop tunnel pool is closed")
        if self.hostname and self.tunnel and self.tunnel.returncode is None:
            return self.hostname, self.tunnel
        if self.start_task is None or self.start_task.done():
            self.start_task = asyncio.create_task(self.start())
            # An individual desktop can be closed while provisioning is shared.
            self.start_task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        await asyncio.shield(self.start_task)
        if self.closed or not self.hostname or self.tunnel is None or self.tunnel.returncode is not None:
            raise OSError("Desktop tunnel is unavailable")
        return self.hostname, self.tunnel

    async def upgrade(self, attachment, command):
        await self.offer(attachment, command)

    async def files(self, attachment, handler):
        # Share the already connected (or provisioning) desktop tunnel. Bulk
        # uploads can proceed over brokers while it becomes available.
        connected = self.hostname and self.tunnel and self.tunnel.returncode is None
        if not connected and (self.start_task is None or self.start_task.done()):
            await attachment.websocket.send(json.dumps({"type":"files-upgrade-unavailable", "retryAfter":15}))
            return
        await self.offer(attachment, None, handler)

    async def offer(self, attachment, command, handler=None):
        kind = "files" if handler else "desktop"
        offer = DesktopOffer(attachment, command, handler)
        tasks = []
        try:
            hostname, tunnel = await self.ensure()
            if attachment.closed.is_set():
                return
            if len(self.pending) >= 16:
                raise OSError("Too many pending desktop offers")
            self.pending[offer.secret] = offer
            token = base64.urlsafe_b64encode(offer.secret).rstrip(b"=").decode("ascii")
            await attachment.websocket.send(json.dumps({"type": kind + "-offer", "host": hostname, "key": token}))
            tasks = [asyncio.create_task(tunnel.wait()), asyncio.create_task(attachment.closed.wait()),
                     asyncio.create_task(offer.finished.wait()), asyncio.create_task(offer.opened.wait())]
            done, _ = await asyncio.wait(tasks, timeout=30, return_when=asyncio.FIRST_COMPLETED)
            if tasks[3] in done:
                await asyncio.wait(tasks[:3], return_when=asyncio.FIRST_COMPLETED)
            elif not attachment.closed.is_set():
                await attachment.websocket.send(json.dumps({"type": kind + "-upgrade-unavailable"}))
        except (OSError, asyncio.TimeoutError, ConnectionClosed) as error:
            if not attachment.closed.is_set():
                with contextlib.suppress(ConnectionClosed):
                    notice = {"type": kind + "-upgrade-unavailable"}
                    if isinstance(error, QuickTunnelRateLimited):
                        notice["retryAfter"] = 120
                    await attachment.websocket.send(json.dumps(notice))
        finally:
            self.pending.pop(offer.secret, None)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if offer.endpoint:
                await offer.endpoint.close()

    async def close(self):
        self.closed = True
        if self.start_task:
            self.start_task.cancel()
            await asyncio.gather(self.start_task, return_exceptions=True)
        await self.stop_tunnel()
