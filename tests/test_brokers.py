import hmac
import time
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import test_core  # Adds the gateway source directory to sys.path.
from cloudflared_quick_tunnel_brokers import Admission, broker_routes
from cloudflared_quick_tunnel_noise import initiate
from cloudflared_quick_tunnel_pkarr import LABEL, sign_routes


class TransportTests(unittest.TestCase):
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
