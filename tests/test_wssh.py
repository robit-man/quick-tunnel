import sys
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import cloudflared_quick_tunnel_wssh as wssh
from websockets.exceptions import WebSocketException


class WsshArgumentsTests(unittest.TestCase):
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


class WsshReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_restores_qtty_after_transport_restarts(self):
        @asynccontextmanager
        async def relay(*_):
            yield object()

        fingerprint = "SHA256:" + "A" * 43
        ready = {"type": "ready"}
        attempts = 0

        async def attach(_terminal, _fd, _psk, _address, _ready, location, _upload):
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
