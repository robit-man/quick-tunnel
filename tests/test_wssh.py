import sys
import unittest
from unittest.mock import AsyncMock, patch

import cloudflared_quick_tunnel_wssh as wssh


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
