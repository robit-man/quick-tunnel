import asyncio
import hmac
import time
import unittest
from ctypes.util import find_library
from unittest.mock import AsyncMock, Mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import test_core  # Adds the gateway source directory to sys.path.
from cloudflared_quick_tunnel_brokers import Admission, Nats, broker_routes
from cloudflared_quick_tunnel_display import QuickTunnelRateLimited, quick_hostname
from cloudflared_quick_tunnel_noise import SecureSocket, initiate
from cloudflared_quick_tunnel_pkarr import LABEL, sign_routes
from cloudflared_quick_tunnel_schnorr import SystemSchnorr


class TransportTests(unittest.TestCase):
    @unittest.skipUnless(find_library("secp256k1"), "requires system libsecp256k1")
    def test_native_nostr_signing_without_python_coincurve(self):
        # BIP-340 verification vector 0.
        key = bytes.fromhex("F9308A019258C31049344F85F89D5229B531C845836F99B08601F113BCE036F9")
        signature = bytes.fromhex(
            "E907831F80848D1069A5371B402410364BDF1C5F8307B0084C55F1CE2DCA82152"
            "5F66A4A85EA8B71E482A74F382D2CE5EBEEE8FDB2172F477DF4900D310536C0"
        )
        digest = bytes(32)
        signer = SystemSchnorr()
        self.assertTrue(signer.verify(key, signature, digest))
        self.assertTrue(signer.verify(signer.public_key, signer.sign(digest), digest))
        self.assertFalse(signer.verify(key, signature, b"\1" + digest[1:]))
        self.assertFalse(signer.verify(key, signature[:-1], digest))

    def test_admission_rejects_invalid_noise_and_replay_across_carriers(self):
        key = bytes(range(32))
        admission = Admission(key)
        first, _ = initiate(key)
        wrong, _ = initiate(bytes(32))
        self.assertFalse(admission.accept(b"a", wrong))
        self.assertFalse(admission.accept(b"a", b"x" * 48))
        self.assertTrue(admission.accept(b"a", first))
        self.assertFalse(admission.accept(b"b", first))
        second, _ = initiate(key)
        self.assertTrue(admission.accept(b"b", second))

    def test_provider_configuration_requires_tls_and_strips_no_security_fields(self):
        self.assertEqual(broker_routes([{"type": "mqtt", "url": "wss://mqtt.example/mqtt"}]),
                         [("mqtt", "wss://mqtt.example/mqtt")])
        for url in ("ws://broker.example", "wss://admin@broker.example", "wss://broker.example/?", "wss://broker.example/#"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                broker_routes([{"type": "mqtt", "url": url}])
        scoped = [{"type": "nostr", "url": "wss://relay.example/", "espOnly": True}]
        self.assertEqual(broker_routes(scoped), [("nostr", "wss://relay.example/")])
        self.assertEqual(broker_routes(scoped, host_only=True), [])
        with self.assertRaises(ValueError):
            broker_routes([{"type": "relay", "url": "wss://relay.example/", "espOnly": True}])

    def test_signed_route_packet_matches_bep44_and_rejects_overflow(self):
        key = bytes(range(32))
        now = time.time_ns() // 1000
        name, data = sign_routes(key, [("https", "https://broker.example/")], now, now // 1000000 + 180)
        self.assertEqual(len(name), 52)
        self.assertEqual(int.from_bytes(data[64:72], "big"), now)
        dns = data[72:]
        public = Ed25519PrivateKey.from_private_bytes(hmac.digest(key, LABEL, "sha256")).public_key()
        public.verify(data[:64], f"3:seqi{now}e1:v{len(dns)}:".encode() + dns)
        with self.assertRaises(ValueError):
            sign_routes(key, [("https", "https://broker.example/" + "x" * 1000)], now, now // 1000000 + 180)
        scoped = ("nostr", "wss://relay.example/")
        _, packet = sign_routes(key, [scoped], now, now // 1000000 + 180, {scoped})
        self.assertIn(b'"espOnly":true', packet)


class CarrierFramingTests(unittest.IsolatedAsyncioTestCase):
    async def test_quick_tunnel_rate_limit_is_detected_before_another_attempt(self):
        stderr = asyncio.StreamReader()
        stderr.feed_data(b'ERR QuickTunnel response error code: 1015 status_code="429 Too Many Requests"\n')
        stderr.feed_eof()
        with self.assertRaises(QuickTunnelRateLimited):
            await quick_hostname(Mock(stderr=stderr))

    async def test_nats_accepts_coalesced_records_and_observes_updated_payload_limit(self):
        class Wire:
            send = AsyncMock()

            async def __aiter__(self):
                yield b'INFO {"max_payload":65536}\r\nPONG\r\n'
                message = b"MSG subject 1 65535\r\n" + b"x" * 65535 + b"\r\n"
                yield message * 4
                yield b'INFO {"max_payload":4096}\r\n'

        bus = Nats(Wire())
        frames = [packet async for subject, packet in bus.packets(["subject"]) if subject]
        self.assertEqual(frames, [b"x" * 65535] * 4)
        self.assertEqual(bus.max_packet, 4096)
        with self.assertRaises(ValueError):
            await bus.publish("subject", b"x" * 4097)
        await bus.publish("subject", b"x" * 4096)

    async def test_preferred_binary_frame_keeps_full_control_message_limit(self):
        wire = Mock(request_headers={}, send=AsyncMock())
        cipher = AESGCM(bytes(32))
        socket = SecureSocket(wire, cipher, cipher, preferred_frame=16000)
        payload = bytes(65535)
        await socket.send(payload)
        await socket.send("x" * 20000)
        frames = [call.args[0] for call in wire.send.call_args_list]
        self.assertTrue(all(len(frame) <= 16000 for frame in frames[:-1]))
        received = [cipher.decrypt(index.to_bytes(12, "big"), frame, None) for index, frame in enumerate(frames)]
        self.assertEqual(b"".join(frame[1:] for frame in received[:-1]), payload)
        self.assertEqual(received[-1], b"\0" + b"x" * 20000)
