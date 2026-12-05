"""ESP-TTY v22 text transports for TLS WebSocket brokers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import secrets
import time

from cloudflared_quick_tunnel_schnorr import SystemSchnorr

NOSTR_KIND = 25081
TEXT_LIMIT = 100_000


def encode(payload):
    return base64.b64encode(payload).decode("ascii")


def decode(text):
    if not isinstance(text, str) or len(text) > TEXT_LIMIT:
        return None
    try:
        return base64.b64decode(text, validate=True)
    except ValueError:
        return None


class TextBroker:
    def __init__(self, socket):
        self.socket = socket
        self.pong = False

    async def ping(self):
        self.pong = False
        await asyncio.wait_for(await self.socket.ping(), 4)
        self.pong = True

    async def json(self, message):
        await self.socket.send(json.dumps(message, separators=(",", ":")))

    async def documents(self, separator):
        async for message in self.socket:
            if isinstance(message, bytes):
                message = message.decode("utf-8")
            if len(message) > TEXT_LIMIT:
                raise ValueError("Oversized TTY broker text")
            for line in message.split(separator) if separator else (message,):
                if line:
                    yield json.loads(line)


class Stomp(TextBroker):
    async def send(self, command, headers, content=""):
        fields = "".join(f"{key}:{value}\n" for key, value in headers.items())
        await self.socket.send(command + "\n" + fields + "\n" + content + "\0")

    async def publish(self, name, body):
        content = encode(body)
        await self.send("SEND", {"destination": "/topic/" + name, "content-type": "text/plain",
                                 "content-length": len(content)}, content)

    async def packets(self, subjects):
        await self.send("STOMP", {"accept-version": "1.2", "host": "/", "heart-beat": "0,0"})
        buffer = ""
        receipts = set()
        subscribed = False
        async for message in self.socket:
            if isinstance(message, bytes):
                message = message.decode("utf-8")
            buffer += message
            if len(buffer) > TEXT_LIMIT:
                raise ValueError("Oversized STOMP buffer")
            while "\0" in buffer:
                raw, buffer = buffer.split("\0", 1)
                header, delim, body = raw.lstrip("\r\n").replace("\r\n", "\n").partition("\n\n")
                if not delim:
                    continue
                command, *lines = header.split("\n")
                fields = dict(line.split(":", 1) for line in lines if ":" in line)
                if command == "CONNECTED":
                    for number, topic in enumerate(subjects, 1):
                        sub = f"tty-{number}"
                        receipts.add(sub)
                        await self.send("SUBSCRIBE", {"id": sub, "destination": "/topic/" + topic,
                                                      "ack": "auto", "receipt": sub})
                elif command == "ERROR":
                    raise ValueError("STOMP rejected the connection")
                elif command == "RECEIPT" and fields.get("receipt-id") in receipts:
                    receipts.remove(fields["receipt-id"])
                    if not receipts:
                        self.pong = subscribed = True
                        yield None, b""
                elif command == "MESSAGE" and subscribed:
                    topic = fields.get("destination", "").removeprefix("/topic/")
                    packet = decode(body)
                    if topic in subjects and packet:
                        yield topic, packet


class Centrifugo(TextBroker):
    def __init__(self, socket):
        super().__init__(socket)
        self.sequence = itertools.count(16)

    async def publish(self, name, body):
        await self.json({"id": next(self.sequence), "publish": {"channel": name, "data": {"b": encode(body)}}})

    async def packets(self, subjects):
        await self.json({"id": 1, "connect": {}})
        pending = set(range(2, len(subjects) + 2))
        async for message in self.documents("\n"):
            if not isinstance(message, dict):
                continue
            push = message.get("push") or {}
            id_ = message.get("id")
            if not isinstance(push, dict):
                continue
            if message.get("error") or push.get("disconnect") is not None or push.get("unsubscribe") is not None:
                raise ValueError("Centrifugo rejected the connection")
            if not message:
                await self.json({})
            elif id_ == 1 and "connect" in message:
                for number, topic in enumerate(subjects, 2):
                    await self.json({"id": number, "subscribe": {"channel": topic}})
            elif isinstance(id_, int) and id_ in pending and "subscribe" in message:
                pending.remove(id_)
                if not pending:
                    self.pong = True
                    yield None, b""
            elif not pending and push.get("channel") in subjects:
                publication = push.get("pub")
                data = publication.get("data") if isinstance(publication, dict) else None
                packet = decode(data.get("b")) if isinstance(data, dict) else None
                if packet:
                    yield push["channel"], packet


def nostr_digest(event):
    body = [0, event["pubkey"], event["created_at"], event["kind"], event["tags"], event["content"]]
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()).digest()


class Nostr(TextBroker):
    def __init__(self, socket):
        super().__init__(socket)
        try:
            from coincurve import PrivateKey, PublicKeyXOnly
        except ImportError:
            try:
                signer = SystemSchnorr()
            except (OSError, AttributeError) as error:
                raise ValueError("Nostr requires libsecp256k1 or coincurve on the gateway") from error
            self.public_key = signer.public_key.hex()
            self.sign = signer.sign
            self.verify_signature = signer.verify
        else:
            signer = PrivateKey()
            self.public_key = signer.public_key_xonly.format().hex()
            self.sign = signer.sign_schnorr
            self.verify_signature = lambda key, signature, digest: PublicKeyXOnly(key).verify(signature, digest)
        self.pending = set()
        self.seen = {}

    async def event(self, topic, body):
        event = {"pubkey": self.public_key, "created_at": int(time.time()), "kind": NOSTR_KIND,
                 "tags": [["t", topic]], "content": encode(body)}
        digest = nostr_digest(event)
        event["id"] = digest.hex()
        event["sig"] = self.sign(digest).hex()
        if len(self.pending) >= 128:
            raise ValueError("Nostr publisher acknowledgments are delayed")
        self.pending.add(event["id"])
        await self.json(["EVENT", event])
        return event["id"]

    async def publish(self, name, body):
        if body != b"\2" and not (name.endswith(".in") and len(body) == 33 and body[32] == 2):
            await self.event(name, body)

    def verify(self, event, subjects):
        if not isinstance(event, dict) or event.get("kind") != NOSTR_KIND:
            return None
        if not isinstance(event.get("created_at"), int) or abs(event["created_at"] - time.time()) > 120:
            return None
        tags = event.get("tags")
        if not isinstance(tags, list):
            return None
        topic = next((tag[1] for tag in tags if isinstance(tag, list) and len(tag) == 2
                      and tag[0] == "t" and tag[1] in subjects), None)
        id_ = event.get("id")
        if not topic or not isinstance(id_, str) or id_ in self.seen:
            return None
        packet = decode(event.get("content"))
        prefix = 32 if topic.endswith(".in") else 0
        if not packet or len(packet) < prefix + 18 or packet[prefix] != 1:
            return None
        try:
            digest = nostr_digest(event)
            if (digest.hex() != id_ or not self.verify_signature(
                    bytes.fromhex(event["pubkey"]), bytes.fromhex(event["sig"]), digest)):
                return None
        except (KeyError, TypeError, ValueError):
            return None
        self.seen[id_] = None
        if len(self.seen) > 128:
            self.seen.pop(next(iter(self.seen)))
        return topic, packet

    async def packets(self, subjects):
        await self.json(["REQ", "tty", {"kinds": [NOSTR_KIND], "#t": subjects,
                                        "limit": 1, "since": int(time.time()) - 5}])
        probe = None
        subscribed = False
        async for message in self.documents(None):
            if not isinstance(message, list) or len(message) < 2:
                continue
            kind, id_, *_ = message
            if kind == "AUTH" or (kind == "CLOSED" and id_ == "tty"):
                raise ValueError("Nostr relay requires another authorization policy")
            if kind == "OK" and isinstance(id_, str) and id_ in self.pending:
                self.pending.remove(id_)
                if len(message) < 3 or message[2] is not True:
                    raise ValueError("Nostr rejected the publication")
                if id_ == probe:
                    self.pong = subscribed = True
                    yield None, b""
            elif kind == "EOSE" and id_ == "tty" and probe is None:
                probe = await self.event(subjects[0] + ".probe", secrets.token_bytes(16))
            elif kind == "EVENT" and id_ == "tty" and len(message) == 3 and subscribed:
                packet = self.verify(message[2], subjects)
                if packet:
                    yield packet
