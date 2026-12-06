from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from websockets.exceptions import InvalidStatusCode
from websockets.legacy.client import connect

from test_gateway import NoiseClient, gateway, reference_initiator
from cloudflared_quick_tunnel_qr import relay_qr_png
from cloudflared_quick_tunnel_relay import encode_relay_key, load_identity, peer_runtime, publish_relay, signaling_config

RELAY = os.environ.get("TTY_RELAY_TEST_URL")
ORIGIN = "https://tty.pointblankllc.com"


class RelayIdentityTests(unittest.TestCase):
    def test_installed_providers_are_the_default_and_user_config_takes_precedence(self):
        with tempfile.TemporaryDirectory() as directory, patch("sys._MEIPASS", directory, create=True):
            home = Path(directory) / "home"
            override = home / ".config/pointblank-tty/signaling.json"
            defaults = Path(directory) / "signaling-defaults.json"
            config = {"providers": [{"type": "nostr", "urls": ["wss://relay.example/"]}]}
            defaults.write_text(json.dumps(config))
            with patch.object(Path, "home", return_value=home):
                self.assertEqual(signaling_config(), (override, {}))
                runtime = Path(directory) / "tty-peer"
                runtime.mkdir()
                (runtime / "node").touch(mode=0o755)
                (runtime / "tty-peer-host.mjs").touch()
                self.assertEqual(signaling_config(), (defaults, config))
                override.parent.mkdir(parents=True)
                override.write_text("{}")
                self.assertEqual(signaling_config(), (override, {}))

    def test_peer_runtime_uses_installed_files_and_keeps_explicit_overrides(self):
        with tempfile.TemporaryDirectory() as directory, patch("sys._MEIPASS", directory, create=True):
            with self.assertRaises(ValueError):
                peer_runtime({})
            runtime = Path(directory) / "tty-peer"
            runtime.mkdir()
            companion = runtime / "tty-peer-host.mjs"
            companion.touch()
            loader = runtime / "node"
            loader.touch(mode=0o755)
            self.assertEqual(peer_runtime({}), (str(loader), companion))
            override = "/opt/tty/tty-peer-host.mjs"
            self.assertEqual(peer_runtime({"companion": override}), ("/usr/bin/node", Path(override)))
            self.assertEqual(peer_runtime({"node": "/opt/node", "companion": override}), ("/opt/node", Path(override)))
            with self.assertRaises(ValueError):
                peer_runtime({"node": "node", "companion": override})

    def test_relay_qr_accepts_only_a_raw_key(self):
        with tempfile.TemporaryDirectory() as directory:
            identity = load_identity(Path(directory) / "identity")
            self.assertTrue(relay_qr_png(encode_relay_key(identity.token)).startswith(b"\x89PNG\r\n\x1a\n"))
            with self.assertRaises(ValueError):
                relay_qr_png(identity.link)

    def test_restart_reuses_identity_and_cycle_revokes_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "relay-identity"
            initial = load_identity(path)
            self.assertEqual(load_identity(path).link, initial.link)
            self.assertEqual(load_identity(path).peer_pin, initial.peer_pin)
            raw = encode_relay_key(initial.token)
            self.assertEqual(len(raw), 64)
            self.assertNotEqual(raw, initial.address)
            self.assertEqual(base64.urlsafe_b64encode(bytes.fromhex(raw)).decode().rstrip("="), initial.token)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(initial.registration, initial.link)
            rotated = load_identity(path, rotate=True)
            self.assertNotEqual(rotated.address, initial.address)
            self.assertNotEqual(rotated.token, initial.token)
            self.assertNotEqual(rotated.lookup, initial.lookup)
            self.assertNotEqual(rotated.peer_pin, initial.peer_pin)
            self.assertEqual(load_identity(path).link, rotated.link)

    def test_rejects_a_nonprivate_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "relay-identity"
            load_identity(path)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                load_identity(path)


@unittest.skipUnless(RELAY, "Set TTY_RELAY_TEST_URL to test a running relay")
class RelayIntegrationTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def host(self, identity, directory):
        announced = asyncio.Event()

        def fixture(_command, cols, rows):
            script = 'printf "TTY_RELAY_READY\\n"; while IFS= read -r line; do printf "received:%s\\n" "$line"; done'
            return start_ssh(["/bin/sh", "-c", script], cols, rows)

        start_ssh = gateway.start_ssh
        with patch.object(gateway, "start_ssh", side_effect=fixture):
            task = asyncio.create_task(gateway.run_gateway(
                identity.token, directory, None,
                publish=lambda port: publish_relay(port, identity, on_ready=announced.set, relay_url=RELAY),
            ))
            try:
                await asyncio.wait_for(announced.wait(), 12)
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @asynccontextmanager
    async def terminal(self, identity):
        url = f"{RELAY}/v1/terminal/{identity.address}"
        async with connect(url, origin=ORIGIN, subprotocols=["tty.relay.v1", identity.admission]) as wire:
            noise = reference_initiator(identity.token)
            await wire.send(noise.write_message())
            noise.read_message(await asyncio.wait_for(wire.recv(), 5))
            yield NoiseClient(wire, noise)

    async def assert_denied(self, url, status, **kwargs):
        with self.assertRaises(InvalidStatusCode) as error:
            async with connect(url, **kwargs):
                self.fail("Unauthorized relay request upgraded")
        self.assertEqual(error.exception.status_code, status)

    async def resolve(self, lookup, origin=ORIGIN, method="GET"):
        url = ("https://" if RELAY.startswith("wss://") else "http://") + RELAY.split("://", 1)[1] + "/v1/resolve"
        headers = {"Origin": origin, "User-Agent": "TTY-Relay-Integration-Test/1"}
        if method == "OPTIONS":
            headers.update({"Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "x-tty-lookup"})
        else:
            headers["X-TTY-Lookup"] = lookup

        def request():
            try:
                with urlopen(Request(url, headers=headers, method=method), timeout=5) as response:
                    return response.status, response.headers, response.read().decode()
            except HTTPError as error:
                with error:
                    return error.code, error.headers, error.read().decode()

        return await asyncio.to_thread(request)

    async def test_key_discovery_requires_origin_and_retains_first_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host = load_identity(root / "owner")
            other = load_identity(root / "other")
            self.assertEqual((await self.resolve(host.lookup))[0], 404)
            self.assertEqual((await self.resolve("invalid"))[0], 400)
            status, headers, _ = await self.resolve(host.lookup, method="OPTIONS")
            self.assertEqual(status, 204)
            self.assertEqual(headers["Access-Control-Allow-Origin"], ORIGIN)
            self.assertIn("x-tty-lookup", headers["Access-Control-Allow-Headers"].lower())
            async with self.host(host, root):
                status, headers, address = await self.resolve(host.lookup)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(address, host.address)
                self.assertEqual((await self.resolve(host.lookup, "https://invalid.example"))[0], 403)
                self.assertEqual((await self.resolve(host.address))[0], 404)
            await self.assert_denied(
                f"{RELAY}/v1/host/{other.address}", 403,
                extra_headers={"X-TTY-Registration": other.registration, "X-TTY-Admission": other.admission,
                               "X-TTY-Lookup": host.lookup},
            )
            async with self.host(host, root):
                self.assertEqual((await self.resolve(host.lookup))[2], host.address)

    async def test_routed_terminal_registration_and_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "identity"
            first = load_identity(path)
            url = f"{RELAY}/v1/terminal/{first.address}"
            await self.assert_denied(
                f"{RELAY}/v1/host/{first.address}", 403,
                extra_headers={"X-TTY-Registration": "b" * 43, "X-TTY-Admission": first.admission},
            )
            async with self.host(first, root):
                await self.assert_denied(url, 403, origin="https://invalid.example",
                                         subprotocols=["tty.relay.v1", first.admission])
                await self.assert_denied(url, 403, origin=ORIGIN, subprotocols=["tty.relay.v1", "0" * 64])
                async with self.terminal(first) as peer:
                    await peer.send(json.dumps({"type": "hello", "v": 1, "user": "fixture", "cols": 80, "rows": 24}))
                    self.assertEqual(json.loads(await asyncio.wait_for(peer.recv(), 5))["type"], "ready")
                    output = await asyncio.wait_for(peer.recv(), 5)
                    self.assertIn(b"TTY_RELAY_READY", output)
                    await peer.send(b"relay-probe\r")
                    output = b""
                    while b"received:relay-probe" not in output:
                        output += await asyncio.wait_for(peer.recv(), 5)
            await self.assert_denied(url, 404, origin=ORIGIN, subprotocols=["tty.relay.v1", first.admission])
            saved = load_identity(path)
            async with self.host(saved, root):
                self.assertEqual(first.link, saved.link)
                async with self.terminal(saved):
                    pass
            rotated = load_identity(path, rotate=True)
            async with self.host(rotated, root):
                await self.assert_denied(url, 404, origin=ORIGIN, subprotocols=["tty.relay.v1", first.admission])
                async with self.terminal(rotated):
                    pass
