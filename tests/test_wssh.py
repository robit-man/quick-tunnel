import json
import os
import pty
import select
import subprocess
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import cloudflared_quick_tunnel_wssh as wssh
from websockets.exceptions import WebSocketException


class WsshArgumentsTests(unittest.TestCase):
    def test_nkn_address_matches_browser_capability(self):
        self.assertEqual(wssh.nkn_address(bytes(range(32))),
                         "17ae87a05c3315303093e505a4669c05bf18e0356cab68a62444dad6e13ba896")

    def setUp(self):
        self.key = "1a" * 32

    def test_relay_key_and_link_are_destinations(self):
        link = "https://tty.pointblankllc.com/#tty=v3." + "a" * 64 + "." + "A" * 43
        for destination in (self.key, link):
            with self.subTest(destination_type=type(destination).__name__):
                self.assertEqual(wssh.destination_parts(destination, None), (None, destination))
                self.assertEqual(wssh.destination_parts(destination, "dev"), ("dev", destination))
        self.assertEqual(wssh.destination_parts("dev", None), ("dev", ""))
        self.assertEqual(wssh.destination_parts("dev@" + self.key, None), ("dev", self.key))
        self.assertEqual(wssh.decode_endpoint(self.key.upper()), (bytes.fromhex(self.key), None))

    def test_bare_key_prompts_for_username_and_does_not_reprompt_for_key(self):
        with (
            patch.object(sys, "argv", ["wssh", "--raw", self.key]),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(wssh, "ask_username", return_value="dev") as username,
            patch.object(wssh.getpass, "getpass", side_effect=AssertionError("supplied key was prompted again")),
            patch.object(wssh, "login", new_callable=AsyncMock) as login,
        ):
            self.assertEqual(wssh.main(), 0)
        username.assert_called_once_with()
        login.assert_awaited_once_with("dev", bytes.fromhex(self.key), None, None, None)


class WsshForwardingTests(unittest.TestCase):
    def test_remote_output_arrives_without_a_second_keystroke(self):
        script = """
import asyncio
from cloudflared_quick_tunnel_wssh import forward

class Remote:
    def __init__(self):
        self.enter = asyncio.Event()

    async def send(self, data):
        if data == b"\\r":
            self.enter.set()

    async def __aiter__(self):
        print("ready", flush=True)
        await self.enter.wait()
        await asyncio.sleep(.05)
        yield b"delayed remote output\\n"
        yield '{"type":"closed"}'

asyncio.run(forward(Remote(), 0))
"""
        master, slave = pty.openpty()
        try:
            with subprocess.Popen(
                [sys.executable, "-c", script], stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**os.environ, "PYTHONPATH": str(Path(wssh.__file__).parent)}
            ) as client:
                try:
                    self.assertTrue(select.select([client.stdout], [], [], 5)[0], "wssh did not start")
                    self.assertEqual(client.stdout.readline(), b"ready\n")
                    os.write(master, b"\r")
                    output, errors = client.communicate(timeout=3)
                    self.assertEqual(client.returncode, 0, errors.decode())
                    self.assertEqual(output, b"delayed remote output\n")
                finally:
                    if client.poll() is None:
                        client.kill()
        finally:
            os.close(master)
            os.close(slave)


class WsshReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_password_requires_a_trusted_host_fingerprint(self):
        fingerprint = "SHA256:" + "A" * 43
        challenge = json.dumps({"type": "ssh-password", "hostKey": fingerprint, "challenge": "test"})
        ready = json.dumps({"type": "ready", "hostKey": fingerprint, "auth": "password"})
        with patch.object(wssh, "terminal_size", return_value={"cols": 80, "rows": 24}):
            for expected in (None, "SHA256:" + "B" * 43):
                terminal = AsyncMock()
                terminal.recv.return_value = challenge
                with patch("builtins.input", return_value="n"):
                    with self.assertRaises(ValueError):
                        await wssh.authenticate(terminal, "dev", 0, expected, "saved", None, False, saved=True)
                self.assertEqual(terminal.send.await_count, 1)
            terminal = AsyncMock()
            terminal.recv.side_effect = [challenge, ready]
            with patch("builtins.input", return_value="y"):
                await wssh.authenticate(terminal, "dev", 0, None, "saved", None, False, saved=True)
            self.assertEqual(json.loads(terminal.send.await_args.args[0])["password"], "saved")

    async def test_restores_qtty_after_transport_restarts(self):
        @asynccontextmanager
        async def relay(*_):
            yield object()

        fingerprint = "SHA256:" + "A" * 43
        ready = {"type": "ready"}
        attempts = 0

        async def attach(_terminal, _fd, _psk, _address, _ready, location, _upload, *_):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                location.read(b"\x1b]5379;qtty;running\x07")
                raise WebSocketException("Service restart")

        with (
            patch.object(wssh, "open", create=True),
            patch.object(wssh, "relay_connection", relay),
            patch.object(wssh, "authenticate", new_callable=AsyncMock,
                         return_value=(ready, "ephemeral", fingerprint)) as authenticate,
            patch.object(wssh, "attach_terminal", attach),
            patch.object(wssh.asyncio, "sleep", new_callable=AsyncMock),
            patch("builtins.print"),
        ):
            await wssh.login("dev", bytes(32), "a" * 64, None, None)
        self.assertEqual(attempts, 2)
        self.assertEqual(authenticate.await_args_list[0].args[3:], (None, None, None, False))
        self.assertEqual(authenticate.await_args_list[1].args[3:], (fingerprint, "ephemeral", "running", False))
