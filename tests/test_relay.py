from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from websockets.exceptions import InvalidStatusCode
from websockets.legacy.client import connect

from test_gateway import NoiseClient, gateway, reference_initiator
from cloudflared_quick_tunnel_relay import load_identity, publish_relay

RELAY = os.environ.get("TTY_RELAY_TEST_URL")
ORIGIN = "https://tty.pointblankllc.com"


class RelayIdentityTests(unittest.TestCase):
    def test_restart_reuses_identity_and_cycle_revokes_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "relay-identity"
            initial = load_identity(path)
            self.assertEqual(load_identity(path).link, initial.link)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(initial.registration, initial.link)
            rotated = load_identity(path, rotate=True)
            self.assertNotEqual(rotated.address, initial.address)
            self.assertNotEqual(rotated.token, initial.token)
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
