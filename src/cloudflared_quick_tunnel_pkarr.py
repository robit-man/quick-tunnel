"""Optional BEP-44 route publication via operator-configured Pkarr relays."""

from __future__ import annotations

import asyncio
import base64
import hmac
import http.client
import json
import random
import struct
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ALPHABET = "ybndrfg8ejkmcpqxot1uwisza345h769"
LABEL = b"tty-pkarr-signing-v1"
TRANSLATE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", ALPHABET)


def directory_endpoints(config):
    if config is None:
        return []
    if not isinstance(config, dict) or not isinstance(config.get("relays"), list) or len(config["relays"]) > 4:
        raise ValueError("Invalid Pkarr directory configuration")
    endpoints = []
    for value in config["relays"]:
        if not isinstance(value, str) or len(value) > 2048 or any(ord(char) <= 32 for char in value):
            raise ValueError("Invalid Pkarr relay endpoint")
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                or "?" in value or "#" in value):
            raise ValueError("Pkarr relays require HTTPS endpoints without credentials")
        endpoints.append(url)
    return endpoints


def sign_routes(psk, routes, sequence, expires, esp_only=()):
    signing = Ed25519PrivateKey.from_private_bytes(hmac.digest(psk, LABEL, "sha256"))
    public = signing.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    name = base64.b32encode(public).decode().rstrip("=").translate(TRANSLATE)
    label = b"\x04_tty" + bytes([len(name)]) + name.encode() + b"\0"
    routes = [{"type": kind, "url": url, **({"espOnly": True} if (kind, url) in esp_only else {})}
              for kind, url in routes]
    manifest = json.dumps({"v": 1, "exp": expires, "routes": routes}, separators=(",", ":")).encode()
    content = b"".join(bytes([len(manifest[pos:pos + 255])]) + manifest[pos:pos + 255]
                       for pos in range(0, len(manifest), 255))
    dns = (struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + label +
           struct.pack(">HHIH", 16, 1, 120, len(content)) + content)
    if len(dns) > 1000:
        raise ValueError("TTY routes exceed the Pkarr signed packet size")
    digest = b"3:seqi" + str(sequence).encode() + b"e1:v" + str(len(dns)).encode() + b":" + dns
    return name, signing.sign(digest) + sequence.to_bytes(8, "big") + dns


async def publish_directory(identity, routes, endpoints, esp_only=()):
    psk = base64.urlsafe_b64decode(identity.token + "=")
    while True:
        now = time.time_ns() // 1000
        name, record = sign_routes(psk, routes, now, now // 1_000_000 + 180, esp_only)

        def send(url):
            connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=6)
            try:
                connection.request("PUT", url.path.rstrip("/") + "/" + name, body=record,
                                   headers={"Content-Type": "application/pkarr.org/relays#payload"})
                return connection.getresponse().status == 204
            except (OSError, http.client.HTTPException):
                return False
            finally:
                connection.close()

        results = await asyncio.gather(*(asyncio.to_thread(send, endpoint) for endpoint in endpoints))
        await asyncio.sleep(random.uniform(45, 65) if any(results) else random.uniform(15, 30))
