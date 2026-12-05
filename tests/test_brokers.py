import hmac
import time
import unittest
from ctypes.util import find_library

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import test_core  # Adds the gateway source directory to sys.path.
from cloudflared_quick_tunnel_brokers import Admission, broker_routes
from cloudflared_quick_tunnel_noise import initiate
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
