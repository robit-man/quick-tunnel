import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloudflared_quick_tunnel_terminal import TerminalSession


class TerminalInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_stops_old_writer_after_partial_pty_write(self):
        session = TerminalSession.__new__(TerminalSession)
        session.fd = -1
        session.received = 0
        old, replacement = object(), object()
        session.attachment = old
        session.input_lock = asyncio.Lock()
        blocked, can_write = asyncio.Event(), asyncio.Event()
        received = bytearray()

        def write(fd, data):
            if received and not can_write.is_set():
                raise BlockingIOError
            part = data if can_write.is_set() else data[:2]
            received.extend(part)
            return len(part)

        async def wait_for_fd(fd, writable=True):
            blocked.set()
            await can_write.wait()

        module = "cloudflared_quick_tunnel_terminal"
        with patch(module + ".os.write", side_effect=write), patch(module + ".wait_for_fd", wait_for_fd):
            previous = asyncio.create_task(session._write_input(old, memoryview(b"hello")))
            await asyncio.wait_for(blocked.wait(), 2)
            session.attachment = replacement
            acknowledged = session.received
            can_write.set()
            await previous
            await session._write_input(replacement, memoryview(b"hello")[acknowledged:])

        self.assertEqual(acknowledged, 2)
        self.assertEqual(received, b"hello")
        self.assertEqual(session.received, 5)
