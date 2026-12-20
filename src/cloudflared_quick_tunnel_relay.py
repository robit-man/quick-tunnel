"""Private machine identity and outbound transport for TTY Relay."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from cloudflared_quick_tunnel_brokers import broker_routes, publish_brokers
from cloudflared_quick_tunnel_pkarr import directory_endpoints, publish_directory, sign_routes


TTY_SITE = "https://tty.pointblankllc.com/"
RELAY_URL = "wss://tty-relay.pointblankllc.com"
RELAY_MODE = "relay-tty"
MAX_FRAME = 65535
MAX_CLIENTS = 8
CLIENT_ID = re.compile(r"[0-9a-f]{32}")


def encode_relay_key(token: str) -> str:
    return base64.urlsafe_b64decode(token + "=").hex()


@dataclass(frozen=True)
class RelayIdentity:
    seed: bytes = field(repr=False)

    def derive(self, label: bytes) -> str:
        return base64.urlsafe_b64encode(hmac.digest(self.seed, label, "sha256")).decode("ascii").rstrip("=")

    @property
    def registration(self) -> str:
        return self.derive(b"pointblank-tty-relay-registration-v1")

    @property
    def address(self) -> str:
        return hashlib.sha256(self.registration.encode("ascii")).hexdigest()

    @property
    def token(self) -> str:
        return self.derive(b"pointblank-tty-relay-noise-v1")

    @property
    def admission(self) -> str:
        return hashlib.sha256(("tty-relay-admission-v1:" + self.token).encode("ascii")).hexdigest()

    @property
    def lookup(self) -> str:
        return hashlib.sha256(("tty-relay-lookup-v1:" + self.token).encode("ascii")).hexdigest()

    @property
    def peer_signing_seed(self) -> bytes:
        return hmac.digest(self.seed, b"pointblank-tty-relay-peer-signing-v1", "sha256")

    @property
    def peer_pin(self) -> dict[str, str]:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        public = Ed25519PrivateKey.from_private_bytes(self.peer_signing_seed).public_key()
        room = hmac.digest(self.token.encode("ascii"), b"pointblank.tty.rendezvous.v1:room", "sha256")
        return {"room": room.hex(), "public_key": public.public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        ).hex()}

    @property
    def link(self) -> str:
        return f"{TTY_SITE}#tty=v3.{self.address}.{self.token}"


def load_identity(path: Path, *, rotate: bool = False) -> RelayIdentity:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not rotate:
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as existing:
                info = os.fstat(existing.fileno())
                seed = existing.read(33)
                if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or len(seed) != 32:
                    raise ValueError("Invalid private Relay identity")
                return RelayIdentity(seed)
        except FileNotFoundError:
            pass
    seed = secrets.token_bytes(32)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".relay-", delete=False) as temporary:
        temporary.write(seed)
        temporary.flush()
        os.fsync(temporary.fileno())
        staging = Path(temporary.name)
    try:
        if rotate:
            os.replace(staging, path)
        else:
            try:
                os.link(staging, path)
            except FileExistsError:
                return load_identity(path)
    finally:
        staging.unlink(missing_ok=True)
    return RelayIdentity(seed)


async def forward_terminals(wire, port: int) -> None:
    from websockets.exceptions import ConnectionClosed
    from websockets.legacy.client import connect

    peers = {}

    async def downstream(id, terminal):
        try:
            async for packet in terminal:
                if not isinstance(packet, bytes) or not 17 <= len(packet) <= MAX_FRAME:
                    return
                await wire.send(id.encode("ascii") + packet)
        except ConnectionClosed:
            pass
        finally:
            if peers.pop(id, None):
                await terminal.close()
                try:
                    await wire.send(json.dumps({"type": "close", "id": id}))
                except ConnectionClosed:
                    pass

    async def drop(id):
        peer = peers.pop(id, None)
        if peer:
            terminal, task = peer
            task.cancel()
            await terminal.close()
            await asyncio.gather(task, return_exceptions=True)

    try:
        async for packet in wire:
            if isinstance(packet, bytes):
                if not 49 <= len(packet) <= MAX_FRAME + 32:
                    raise ValueError("Invalid Relay frame")
                id = packet[:32].decode("ascii")
                peer = peers.get(id)
                if peer:
                    try:
                        await peer[0].send(packet[32:])
                    except ConnectionClosed:
                        await drop(id)
                continue
            message = json.loads(packet)
            id = message.get("id", "")
            if not isinstance(id, str) or not CLIENT_ID.fullmatch(id):
                raise ValueError("Invalid Relay terminal ID")
            action = message.get("type")
            if action == "close":
                await drop(id)
            elif action == "open" and id not in peers:
                if len(peers) >= MAX_CLIENTS:
                    await wire.send(json.dumps({"type": "close", "id": id}))
                    continue
                try:
                    terminal = await connect(
                        f"ws://127.0.0.1:{port}/ws/v2", open_timeout=3, close_timeout=0.5,
                        compression=None, max_size=MAX_FRAME, max_queue=4,
                    )
                except (OSError, asyncio.TimeoutError):
                    await wire.send(json.dumps({"type": "close", "id": id}))
                    continue
                peers[id] = (terminal, asyncio.create_task(downstream(id, terminal)))
            else:
                raise ValueError("Invalid Relay control message")
    finally:
        await asyncio.gather(*(drop(id) for id in list(peers)))


async def publish_relay(port: int, identity: RelayIdentity, *, on_ready, relay_url: str = RELAY_URL) -> None:
    from websockets.exceptions import WebSocketException
    from websockets.legacy.client import connect

    headers = {
        "X-TTY-Registration": identity.registration,
        "X-TTY-Admission": identity.admission,
        "X-TTY-Lookup": identity.lookup,
    }
    delay = 1
    announced = False
    while True:
        try:
            async with connect(
                f"{relay_url}/v1/host/{identity.address}", extra_headers=headers, open_timeout=8,
                ping_interval=20, ping_timeout=10, close_timeout=0.5,
                compression=None, max_size=MAX_FRAME + 32, max_queue=16,
            ) as wire:
                message = await asyncio.wait_for(wire.recv(), 8)
                if message != '{"type":"ready"}':
                    raise ValueError("Relay registration was rejected")
                if not announced:
                    on_ready()
                    announced = True
                delay = 1
                await forward_terminals(wire, port)
        except (OSError, asyncio.TimeoutError, WebSocketException, ValueError):
            pass
        await asyncio.sleep(delay)
        delay = min(15, delay * 2)


def peer_directory() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).parent)).resolve() / "tty-peer"


def signaling_config() -> tuple[Path, dict]:
    path = Path.home() / ".config" / "pointblank-tty" / "signaling.json"
    runtime = peer_directory()
    defaults = runtime.parent / "signaling-defaults.json"
    paths = [path]
    if (runtime / "tty-peer-host.mjs").is_file() and os.access(runtime / "node", os.X_OK):
        paths.append(defaults)
    for candidate in paths:
        try:
            with candidate.open(encoding="utf-8") as file:
                config = json.loads(file.read(65537))
        except FileNotFoundError:
            continue
        if not isinstance(config, dict):
            raise ValueError("Invalid peer signaling configuration")
        return candidate, config
    return path, {}


def peer_runtime(config: dict) -> tuple[str, Path]:
    installed = peer_directory()
    if "companion" in config:
        default_node = "/usr/bin/node"
        companion = config["companion"]
    else:
        default_node = str(installed / "node")
        packaged = installed / "tty-peer-host.mjs"
        if not packaged.is_file() or ("node" not in config and not os.access(default_node, os.X_OK)):
            raise ValueError("Install a Quick Tunnel package with the peer runtime or configure a companion path.")
        companion = str(packaged)
    node = config.get("node", default_node)
    if not all(isinstance(path, str) and os.path.isabs(path) for path in (node, companion)):
        raise ValueError("Peer signaling requires absolute node and companion paths")
    return node, Path(companion)


async def publish_peer_network(port: int, identity: RelayIdentity, config_path: Path, config: dict, on_ready) -> None:
    node, companion = peer_runtime(config)
    request = json.dumps({
        "port": port, "token": identity.token, "configFile": str(config_path),
        "signingSeed": identity.peer_signing_seed.hex(),
    })
    delay = 1
    while True:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                # The Linux broker disallows writable executable memory.
                node, "--jitless", companion, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            process.stdin.write(request.encode("utf-8") + b"\n")
            await process.stdin.drain()
            if await asyncio.wait_for(process.stdout.readline(), 15) == b"ready\n":
                on_ready()
                delay = 1
                while await process.stdout.read(4096):
                    pass
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            if process is not None and process.returncode is None:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        await asyncio.sleep(delay)
        delay = min(15, delay * 2)


async def publish_network(port: int, identity: RelayIdentity, *, on_ready) -> None:
    path, config = signaling_config()
    use_relay = config.get("legacyRelay", config.get("relay", True))
    if not isinstance(use_relay, bool):
        raise ValueError("Invalid legacyRelay setting")
    routes = broker_routes(config.get("routes", []))
    host_routes = set(broker_routes(config.get("routes", []), host_only=True))
    esp_only = set(routes) - host_routes
    websocket_relays = [url for kind, url in routes if kind == "relay"]
    native_routes = {}
    for kind, url in routes:
        if kind == "relay":
            continue
        endpoint = ("https", url.rstrip("/")) if kind in ("sse", "https") else (kind, url)
        profiles = native_routes.setdefault(endpoint, set())
        profiles.add("esp")
        if (kind, url) in host_routes:
            profiles.add("host")
    directories = directory_endpoints(config.get("directory"))
    if directories:
        if not routes:
            raise ValueError("Pkarr publication requires native routes")
        sign_routes(base64.urlsafe_b64decode(identity.token + "="), routes, 0, 0, esp_only)
    if not use_relay and not config.get("providers") and not routes:
        raise ValueError("No transport providers are configured")

    announced = False

    def ready():
        nonlocal announced
        if not announced:
            announced = True
            on_ready()

    async def peers():
        try:
            await publish_peer_network(port, identity, path, config, ready)
        except ValueError:
            if not use_relay and not routes:
                raise

    tasks = []
    if use_relay:
        tasks.append(asyncio.create_task(publish_relay(port, identity, on_ready=ready)))
    if config.get("providers"):
        tasks.append(asyncio.create_task(peers()))
    if native_routes:
        tasks.append(asyncio.create_task(publish_brokers(port, identity, native_routes, ready)))
    for url in websocket_relays:
        tasks.append(asyncio.create_task(publish_relay(port, identity, on_ready=ready, relay_url=url.rstrip("/"))))
    if directories:
        tasks.append(asyncio.create_task(publish_directory(identity, routes, directories, esp_only)))
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
