"""Outbound TTY broker adapters and bounded routing to the local Noise gateway."""

from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from websockets.exceptions import ConnectionClosedError, WebSocketException
from websockets.legacy.client import connect

from cloudflared_quick_tunnel_noise import SecureSocket, initiate, verify_initiation
from cloudflared_quick_tunnel_text_brokers import Centrifugo, Nostr, Stomp
from cloudflared_quick_tunnel_http_broker import Http


ESP_FRAME_LIMIT = 2064
HOST_FRAME_LIMIT = 65535
CLIENT_ID = re.compile(rb"[0-9a-f]{32}")
FRAME_LIMITS = {"host": HOST_FRAME_LIMIT, "esp": ESP_FRAME_LIMIT}
PACKET_LIMIT = 2 * HOST_FRAME_LIMIT + 2048
BINARY_BUFFER_LIMIT = 512 * 1024
BROKER_ERRORS = (OSError, asyncio.TimeoutError, ValueError, WebSocketException)
SUBPROTOCOLS = {"mqtt": ["mqtt"], "stomp": ["v12.stomp"]}


def broker_routes(values, *, host_only=False):
    if not isinstance(values, list) or len(values) > 12:
        raise ValueError("Invalid TTY broker routes")
    seen = set()
    routes = []
    for route in values:
        if not isinstance(route, dict) or route.get("type") not in ("nats", "mqtt", "nostr", "stomp", "centrifugo", "https", "sse", "relay"):
            raise ValueError("Unsupported TTY broker route")
        esp_only = route.get("espOnly", False)
        if type(esp_only) is not bool or (esp_only and route["type"] == "relay"):
            raise ValueError("Invalid ESP broker scope")
        url = route.get("url")
        if not isinstance(url, str) or not 0 < len(url) <= 2048 or any(ord(char) <= 32 for char in url):
            raise ValueError("Invalid TTY broker endpoint")
        endpoint = urlsplit(url)
        scheme = "https" if route["type"] in ("https", "sse") else "wss"
        if (endpoint.scheme != scheme or not endpoint.hostname or endpoint.username is not None
                or endpoint.password is not None or "?" in url or "#" in url
                or endpoint.port == 0 or "\\" in endpoint.netloc):
            raise ValueError("TTY broker endpoints require TLS without credentials or query parameters")
        item = route["type"], url
        if item in seen:
            raise ValueError("Duplicate TTY broker route")
        seen.add(item)
        if not host_only or not esp_only:
            routes.append(item)
    return routes


class Nats:
    def __init__(self, socket):
        self.socket = socket
        self.buffer = bytearray()
        self.pong = False
        self.max_packet = None

    async def publish(self, name, body):
        if self.max_packet is not None and len(body) > self.max_packet:
            raise ValueError("NATS maximum payload exceeded")
        header = f"PUB {name} {len(body)}\r\n".encode("ascii")
        await self.socket.send(header + body + b"\r\n")

    async def start(self, subject):
        for sid, name in enumerate(subject, 1):
            await self.socket.send(f"SUB {name} {sid}\r\n".encode("ascii"))
        await self.ping()

    async def ping(self):
        self.pong = False
        await self.socket.send(b"PING\r\n")

    async def packets(self, subjects):
        async for data in self.socket:
            if not isinstance(data, bytes) or len(self.buffer) + len(data) > BINARY_BUFFER_LIMIT:
                raise ValueError("Invalid NATS buffer")
            self.buffer.extend(data)
            while self.buffer:
                end = self.buffer.find(b"\r\n")
                if end > 2048 or (end < 0 and len(self.buffer) > 2048):
                    raise ValueError("Invalid NATS control line")
                if end == -1:
                    break
                line = self.buffer[:end]
                offset = end + 2
                packet = None
                if line.startswith(b"MSG "):
                    fields = line.split()
                    if len(fields) != 4 or not fields[2].isdigit() or not fields[3].isdigit():
                        raise ValueError("Invalid NATS message")
                    name, sid, size = fields[1].decode("ascii"), int(fields[2]), int(fields[3])
                    if not 1 <= sid <= len(subjects) or subjects[sid - 1] != name or size > HOST_FRAME_LIMIT + 33:
                        raise ValueError("Invalid NATS message bounds")
                    if len(self.buffer) < offset + size + 2:
                        break
                    if self.buffer[offset + size:offset + size + 2] != b"\r\n":
                        raise ValueError("Invalid NATS message end")
                    packet = name, bytes(self.buffer[offset:offset + size])
                    offset += size + 2
                elif line.startswith(b"INFO "):
                    info = json.loads(line[5:])
                    if not isinstance(info, dict):
                        raise ValueError("Invalid NATS INFO")
                    maximum = info.get("max_payload")
                    if maximum is not None:
                        if type(maximum) is not int or maximum < 81:
                            raise ValueError("NATS maximum payload cannot carry TTY")
                        self.max_packet = maximum
                    if not getattr(self, "connected", False):
                        await self.socket.send(b'CONNECT {"lang":"python","version":"1","protocol":1,"verbose":false,"echo":false}\r\n')
                        self.connected = True
                        await self.start(subjects)
                elif line == b"PING":
                    await self.socket.send(b"PONG\r\n")
                elif line == b"PONG":
                    self.pong = True
                    packet = None, b""
                elif line.startswith(b"-ERR"):
                    raise ValueError("NATS rejected the connection")
                del self.buffer[:offset]
                if packet:
                    yield packet


def mqtt_string(value):
    data = value.encode("ascii")
    return len(data).to_bytes(2, "big") + data


class Mqtt:
    def __init__(self, socket):
        self.socket = socket
        self.buffer = bytearray()
        self.pong = False

    async def write(self, control, body=b""):
        size = len(body)
        header = bytearray((control,))
        while size >= 128:
            header.append(size % 128 | 128)
            size //= 128
        header.append(size)
        await self.socket.send(header + body)

    async def publish(self, name, body):
        await self.write(0x30, mqtt_string(name) + body)

    async def ping(self):
        self.pong = False
        await self.write(0xC0)

    async def packets(self, subjects):
        await self.write(0x10, b"\x00\x04MQTT\x04\x02\x00\x1e" + mqtt_string("tty-" + secrets.token_hex(8)))
        subscribed = False
        async for data in self.socket:
            if not isinstance(data, bytes) or len(self.buffer) + len(data) > BINARY_BUFFER_LIMIT:
                raise ValueError("Invalid MQTT buffer")
            self.buffer.extend(data)
            while len(self.buffer) >= 2:
                size = 0
                offset = 1
                for count, byte in enumerate(self.buffer[1:5]):
                    size += (byte & 127) << (7 * count)
                    offset += 1
                    if byte < 128:
                        break
                else:
                    if len(self.buffer) >= 5:
                        raise ValueError("Invalid MQTT packet length")
                    break
                if size > HOST_FRAME_LIMIT + 256:
                    raise ValueError("Oversized MQTT packet")
                if len(self.buffer) < offset + size:
                    break
                control = self.buffer[0]
                body = bytes(self.buffer[offset:offset + size])
                del self.buffer[:offset + size]
                if control == 0x20 and not subscribed:
                    if body != b"\x00\x00":
                        raise ValueError("MQTT rejected the connection")
                    await self.write(0x82, b"\x00\x01" + b"".join(mqtt_string(name) + b"\0" for name in subjects))
                elif control == 0x90 and not subscribed:
                    if body != b"\x00\x01" + bytes(len(subjects)):
                        raise ValueError("MQTT rejected the subscription")
                    subscribed = self.pong = True
                    yield None, b""
                elif control == 0xD0 and not body:
                    self.pong = True
                    yield None, b""
                elif control == 0x30 and subscribed and len(body) >= 2:
                    length = int.from_bytes(body[:2], "big")
                    name = body[2:2 + length].decode("ascii")
                    if length <= len(body) - 2 and name in subjects:
                        yield name, body[2 + length:]


class Admission:
    def __init__(self, psk):
        self.psk = psk
        self.attempts = 0
        self.window = 0
        self.recent = OrderedDict()
        self.active = set()

    def accept(self, peer, hello):
        now = time.monotonic()
        if now >= self.window + 1:
            self.attempts = 0
            self.window = now
        if (len(self.active) >= 32 or self.attempts >= 32 or len(hello) != 48 or
                self.recent.get(hello, 0) > now):
            return False
        self.attempts += 1
        try:
            verify_initiation(self.psk, hello)
        except (InvalidTag, ValueError):
            return False
        if len(self.recent) >= 4096:
            oldest = next(iter(self.recent))
            if self.recent[oldest] > now:
                return False
            self.recent.popitem(last=False)
        self.recent[hello] = now + 180
        self.active.add(peer)
        return True


async def forward_broker(bus, port, identity, admission, on_ready, profiles=FRAME_LIMITS):
    subjects = {f"tty.{profile}.v1.{identity.lookup}.in": profile for profile in FRAME_LIMITS if profile in profiles}
    peers = {}

    async def maintain():
        for _ in range(4):
            await asyncio.sleep(2)
            if bus.pong:
                break
        else:
            raise asyncio.TimeoutError
        while True:
            await asyncio.sleep(12)
            if not bus.pong:
                raise asyncio.TimeoutError
            await bus.ping()

    async def bridge(queue, profile, destination):
        try:
            limit = FRAME_LIMITS[profile]
            max_packet = getattr(bus, "max_packet", None)
            headers = {"X-TTY-Preferred-Frame": str(min(limit, max_packet - 1))} if max_packet else None
            async with connect(
                f"ws://127.0.0.1:{port}/ws/v2" + ("/esp" if profile == "esp" else ""),
                open_timeout=3, close_timeout=.5, compression=None, max_queue=4, max_size=limit, extra_headers=headers,
            ) as socket:
                async def upstream():
                    while True:
                        await socket.send(await asyncio.wait_for(queue.get(), 90))

                async def downstream():
                    async for data in socket:
                        if not isinstance(data, bytes) or not 17 <= len(data) <= limit:
                            return
                        await bus.publish(destination, b"\1" + data)

                tasks = [asyncio.create_task(upstream()), asyncio.create_task(downstream())]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except BROKER_ERRORS:
            pass
        finally:
            try:
                await asyncio.wait_for(bus.publish(destination, b"\2"), 1)
            except BROKER_ERRORS:
                pass

    async def consume():
        async for subject, packet in bus.packets(list(subjects)):
            if subject is None:
                on_ready()
                continue
            if len(packet) < 33 or not CLIENT_ID.fullmatch(packet[:32]):
                continue
            profile = subjects[subject]
            client_id, kind, data = packet[:32], packet[32], packet[33:]
            key = subject, client_id
            peer = peers.get(key)
            if kind == 2 and not data:
                if peer:
                    peer[0].cancel()
                continue
            if kind != 1 or not 17 <= len(data) <= FRAME_LIMITS[profile]:
                continue
            if peer:
                try:
                    peer[1].put_nowait(data)
                except asyncio.QueueFull:
                    peer[0].cancel()
            elif client_id not in admission.active and admission.accept(client_id, data):
                queue = asyncio.Queue(maxsize=16)
                queue.put_nowait(data)
                destination = subject[:-3] + ".out." + client_id.decode("ascii")
                task = asyncio.create_task(bridge(queue, profile, destination))
                peers[key] = task, queue
                def cleanup(_task, key=key, client_id=client_id):
                    peers.pop(key, None)
                    admission.active.discard(client_id)

                task.add_done_callback(cleanup)

    tasks = [asyncio.create_task(maintain()), asyncio.create_task(consume())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        closing = tasks + [task for task, _ in peers.values()]
        for task in closing:
            task.cancel()
        await asyncio.gather(*closing, return_exceptions=True)


@asynccontextmanager
async def open_bus(kind, url):
    if kind in ("https", "sse"):
        bus = Http(url)
        try:
            yield bus
        finally:
            await bus.close()
        return
    buses = {"mqtt": Mqtt, "nats": Nats, "stomp": Stomp, "centrifugo": Centrifugo, "nostr": Nostr}
    max_size = BINARY_BUFFER_LIMIT if kind in ("nats", "mqtt") else PACKET_LIMIT
    async with connect(url, subprotocols=SUBPROTOCOLS.get(kind), open_timeout=5,
                       close_timeout=.5, max_size=max_size, max_queue=4, compression=None) as socket:
        yield buses[kind](socket)


async def publish_brokers(port, identity, routes, on_ready):
    admission = Admission(base64.urlsafe_b64decode(identity.token + "="))

    async def run(kind, url, profiles):
        delay = 1
        while True:
            retry_after = 0
            try:
                async with open_bus(kind, url) as bus:
                    def ready():
                        nonlocal delay
                        delay = 1
                        on_ready()

                    await forward_broker(bus, port, identity, admission, ready, profiles)
            except BROKER_ERRORS as error:
                if getattr(error, "status_code", None) == 429:
                    value = error.headers.get("Retry-After", "")
                    retry_after = min(300, int(value)) if value.isdigit() else 30
            await asyncio.sleep(max(retry_after, delay * random.uniform(.75, 1.25)))
            delay = min(60, delay * 2)

    await asyncio.gather(*(run(kind, url, profiles) for (kind, url), profiles in routes.items()))


class BrokerClient:
    request_headers = {}

    def __init__(self, bus, topic):
        self.bus = bus
        self.id = secrets.token_hex(16)
        self.outgoing = topic + ".in"
        self.incoming = topic + ".out." + self.id
        self.data = asyncio.Queue(maxsize=16)
        self.ready = asyncio.Event()
        self.closed = asyncio.Event()

    async def listen(self):
        try:
            async for name, data in self.bus.packets([self.incoming]):
                if name is None:
                    self.ready.set()
                elif name == self.incoming:
                    if data == b"\2":
                        return
                    if data[:1] == b"\1" and 18 <= len(data) <= HOST_FRAME_LIMIT + 1:
                        self.data.put_nowait(data[1:])
        except (*BROKER_ERRORS, asyncio.QueueFull):
            pass
        finally:
            self.closed.set()
            if not self.data.full():
                self.data.put_nowait(None)

    async def send(self, data):
        if self.closed.is_set():
            raise ConnectionClosedError(None, None)
        await self.bus.publish(self.outgoing, self.id.encode("ascii") + b"\1" + data)

    async def recv(self):
        if self.closed.is_set() and self.data.empty():
            raise ConnectionClosedError(None, None)
        packet = await self.data.get()
        if packet is None:
            raise ConnectionClosedError(None, None)
        return packet

    async def close(self, code=1000):
        if not self.closed.is_set():
            self.closed.set()
            await self.bus.publish(self.outgoing, self.id.encode("ascii") + b"\2")

    async def wait_closed(self):
        await self.closed.wait()


@asynccontextmanager
async def broker_connection(kind, url, psk, lookup):
    async with open_bus(kind, url) as bus:
        wire = BrokerClient(bus, "tty.host.v1." + lookup)
        listener = asyncio.create_task(wire.listen())
        ready = asyncio.create_task(wire.ready.wait())

        async def keepalive():
            try:
                while True:
                    await asyncio.sleep(12)
                    if not wire.bus.pong:
                        return
                    await wire.bus.ping()
            finally:
                if not wire.closed.is_set():
                    listener.cancel()

        ping = None
        try:
            await asyncio.wait([listener, ready], return_when=asyncio.FIRST_COMPLETED, timeout=5)
            if not wire.ready.is_set():
                raise TimeoutError("TTY broker did not subscribe")
            ping = asyncio.create_task(keepalive())
            message, finish = initiate(psk)
            await wire.send(message)
            incoming, outgoing = finish(await asyncio.wait_for(wire.recv(), 8))
            maximum = getattr(bus, "max_packet", None)
            yield SecureSocket(wire, incoming, outgoing, preferred_frame=maximum - 33 if maximum else None)
        finally:
            try:
                await wire.close()
            except BROKER_ERRORS:
                pass
            active = [task for task in (listener, ready, ping) if task]
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
