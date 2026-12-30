from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import termios
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from noise.connection import NoiseConnection
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK, InvalidStatusCode
from websockets.legacy.client import connect
from websockets.legacy.server import serve

from test_core import ROOT, load_module
from cloudflared_quick_tunnel_terminal import wait_for_fd
import cloudflared_quick_tunnel_display as display


gateway = load_module("quick_tunnel_gateway", ROOT / "src/cloudflared_quick_tunnel_gateway.py")


def reference_initiator(token: str) -> NoiseConnection:
    noise = NoiseConnection.from_name(b"Noise_NNpsk0_25519_AESGCM_SHA256")
    noise.set_as_initiator()
    noise.set_prologue(b"tty-websocket-v2")
    noise.set_psks(psk=base64.urlsafe_b64decode(token + "="))
    noise.start_handshake()
    return noise


class NoiseClient:
    def __init__(self, wire, noise):
        self.wire = wire
        self.noise = noise

    async def send(self, value):
        marker, body = (b"\x00", value.encode()) if isinstance(value, str) else (b"\x01", value)
        for pos in range(0, max(1, len(body)), 65518):
            await self.wire.send(self.noise.encrypt(marker + body[pos:pos + 65518]))

    async def recv(self):
        body = self.noise.decrypt(await self.wire.recv())
        return body[1:].decode() if body[:1] == b"\x00" else body[1:]

    async def close(self):
        await self.wire.close()

    @property
    def transport(self):
        return self.wire.transport

    @property
    def close_code(self):
        return self.wire.close_code


class DesktopTunnelPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_offers_share_tunnel_and_expire_independently(self):
        pool = display.DesktopTunnelPool()
        self.addAsyncCleanup(pool.close)
        allocated = 0
        stopped = asyncio.Event()
        port = None

        async def start():
            nonlocal allocated, port
            allocated += 1
            pool.listener = await serve(pool.connect, "127.0.0.1", 0)
            port = pool.listener.sockets[0].getsockname()[1]
            pool.hostname = "test.trycloudflare.com"
            pool.tunnel = SimpleNamespace(returncode=0, wait=stopped.wait)
            pool.tunnel.returncode = None

        async def stop(process):
            stopped.set()

        async def channel(wire, attachment, command):
            await wire.send(json.dumps({"type": "desktop-ready", "command": command}))
            await wire.wait_closed()

        def attachment():
            inbox = asyncio.Queue()
            return SimpleNamespace(closed=asyncio.Event(), websocket=SimpleNamespace(send=inbox.put)), inbox

        first, first_inbox = attachment()
        second, second_inbox = attachment()
        with patch.object(pool, "start", start), patch.object(display, "desktop_channel", channel), patch.object(display, "stop_process", stop):
            tasks = [asyncio.create_task(pool.upgrade(first, "first")), asyncio.create_task(pool.upgrade(second, "second"))]
            try:
                offers = [json.loads(await asyncio.wait_for(inbox.get(), 2)) for inbox in (first_inbox, second_inbox)]
                self.assertEqual(allocated, 1)
                self.assertEqual(offers[0]["host"], offers[1]["host"])
                self.assertNotEqual(offers[0]["key"], offers[1]["key"])
                file_attachment, file_inbox = attachment()
                async def file_handler(wire):
                    await wire.send(json.dumps({"type":"files-ready"}))
                    await wire.wait_closed()
                tasks.append(asyncio.create_task(pool.files(file_attachment, file_handler)))
                file_offer = json.loads(await asyncio.wait_for(file_inbox.get(), 2))
                self.assertEqual(file_offer["type"], "files-offer")
                self.assertEqual(file_offer["host"], offers[0]["host"])
                self.assertNotIn(file_offer["key"], [offer["key"] for offer in offers])
                self.assertEqual(allocated, 1)
                async with connect(f"ws://127.0.0.1:{port}/ws/v2") as wire:
                    noise = reference_initiator(file_offer["key"])
                    await wire.send(noise.write_message())
                    self.assertEqual(noise.read_message(await wire.recv()), b"")
                    self.assertEqual(json.loads(await NoiseClient(wire, noise).recv())["type"], "files-ready")
                url = f"ws://127.0.0.1:{port}/ws/desktop"
                for offer, command in zip(offers, ("first", "second")):
                    async with connect(url) as wire:
                        noise = reference_initiator(offer["key"])
                        await wire.send(noise.write_message())
                        self.assertEqual(noise.read_message(await wire.recv()), b"")
                        self.assertEqual(json.loads(await NoiseClient(wire, noise).recv())["command"], command)
                        async with connect(url) as reused:
                            await reused.send(reference_initiator(offer["key"]).write_message())
                            with self.assertRaises(ConnectionClosedError) as closed:
                                await reused.recv()
                            self.assertEqual(closed.exception.code, 1008)
                await asyncio.wait_for(asyncio.gather(*tasks), 2)
                self.assertFalse(pool.pending)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await pool.close()


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.token = secrets.token_urlsafe(32)
        listening = asyncio.get_running_loop().create_future()
        print_patch = patch.object(gateway, "print", create=True, side_effect=lambda port, **kw: listening.set_result(port))
        identity_patch = patch.object(gateway, "stage_identity", return_value=None)
        pin_patch = patch.object(gateway, "password_host_key", return_value=(
            Path(directory.name) / "password-host", "ssh-ed25519", "SHA256:" + "A" * 43,
        ))
        helper_patch = patch.object(gateway, "askpass_path", return_value="/test/askpass")
        self.addCleanup(print_patch.stop)
        self.addCleanup(identity_patch.stop)
        self.addCleanup(pin_patch.stop)
        self.addCleanup(helper_patch.stop)
        print_patch.start()
        identity_patch.start()
        pin_patch.start()
        helper_patch.start()
        self.control, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.control.setblocking(False)
        self.addCleanup(self.control.close)
        self.addCleanup(child.close)
        self.server_task = asyncio.create_task(gateway.run_gateway(self.token, Path(directory.name), child))
        self.addAsyncCleanup(self.stop_server)
        port = await asyncio.wait_for(listening, timeout=3)
        self.url = f"ws://127.0.0.1:{port}"

    async def stop_server(self) -> None:
        self.server_task.cancel()
        await asyncio.gather(self.server_task, return_exceptions=True)

    def hello(self, **overrides) -> str:
        hello = {"type": "hello", "v": 1, "user": "ubuntu", "cols": 120, "rows": 35}
        return json.dumps(hello | overrides)

    async def request(self, action: str, **fields) -> dict:
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(self.control, json.dumps({"action": action, **fields}).encode())
        return json.loads(await asyncio.wait_for(loop.sock_recv(self.control, 16 * 1024), timeout=4))

    async def establish(self, wire):
        noise = reference_initiator(self.token)
        await wire.send(noise.write_message())
        self.assertEqual(noise.read_message(await wire.recv()), b"")
        return NoiseClient(wire, noise)

    @asynccontextmanager
    async def secure_connection(self, **kwargs):
        async with connect(self.url + "/ws/v2", **kwargs) as wire:
            yield await self.establish(wire)

    async def test_wrong_secret_and_plaintext_never_start_ssh(self) -> None:
        wrong_key = reference_initiator(secrets.token_urlsafe(32))
        with patch.object(gateway, "start_ssh") as start_ssh:
            for frame in (self.hello(), wrong_key.write_message()):
                async with connect(self.url + "/ws/v2") as wire:
                    await wire.send(frame)
                    with self.assertRaises(ConnectionClosedError) as closed:
                        await wire.recv()
                    self.assertEqual(closed.exception.code, 1008)
            start_ssh.assert_not_called()
        self.assertEqual((await self.request("list"))["sessions"], [])

    async def test_saved_password_host_key_mismatch_never_starts_ssh(self) -> None:
        with patch.object(gateway, "start_ssh") as start_ssh:
            async with self.secure_connection() as wire:
                await wire.send(self.hello(auth="password", hostKey="SHA256:" + "B" * 43))
                self.assertEqual(json.loads(await wire.recv())["code"], "ssh_host")
            start_ssh.assert_not_called()

    async def test_invalid_login_parameters_never_start_ssh(self) -> None:
        with patch.object(gateway, "start_ssh") as start_ssh:
            for message in (self.hello(user="-invalid"), self.hello(cols=True), self.hello(v=True)):
                async with self.secure_connection(origin="https://static.example") as websocket:
                    await websocket.send(message)
                    response = json.loads(await websocket.recv())
                    self.assertEqual((response["type"], response["code"]), ("error", "bad_request"))
                    with self.assertRaises(ConnectionClosedError):
                        await websocket.recv()
            start_ssh.assert_not_called()

    async def test_modified_and_replayed_frames_cannot_reach_ssh(self) -> None:
        with patch.object(gateway, "start_ssh") as start_ssh:
            hello = b"\x00" + self.hello().encode()
            async with self.secure_connection() as client:
                frame = bytearray(client.noise.encrypt(hello))
                frame[-1] ^= 1
                await client.wire.send(frame)
                with self.assertRaises(ConnectionClosedError):
                    await client.wire.recv()
            async with self.secure_connection() as previous:
                saved = previous.noise.encrypt(hello)
            async with self.secure_connection() as client:
                await client.wire.send(saved)
                with self.assertRaises(ConnectionClosedError):
                    await client.wire.recv()
            start_ssh.assert_not_called()

    async def test_only_exact_websocket_path_upgrades(self) -> None:
        for path in ("/", "/session", "/ws", "/ws/v2?query=ignored"):
            with self.assertRaises(InvalidStatusCode) as rejected:
                async with connect(self.url + path):
                    self.fail("Unexpected WebSocket upgrade")
            self.assertEqual(rejected.exception.status_code, 404)

    def fake_ssh(self, script: str, commands: list | None = None):
        """Run a local shell in place of OpenSSH, recording the requested command."""
        actual = gateway.start_ssh

        def spawn(command, cols, rows):
            if commands is not None:
                commands.append((command, cols, rows))
            return actual(["/bin/sh", "-c", script], cols, rows)

        return patch.object(gateway, "start_ssh", side_effect=spawn)

    async def read_bytes(self, websocket, size: int) -> bytes:
        received = bytearray()
        while len(received) < size:
            frame = await asyncio.wait_for(websocket.recv(), timeout=3)
            self.assertIsInstance(frame, bytes)
            received.extend(frame)
        return bytes(received)

    async def test_qtty_session_name_is_validated_before_ssh(self) -> None:
        commands: list = []
        with self.fake_ssh("exec cat", commands), patch.object(gateway.os, "access", return_value=True):
            for name, expected in (("agent-1", "ready"), ("x; rm -rf ~", "error"), ("", "error"), (7, "error")):
                async with self.secure_connection() as websocket:
                    await websocket.send(self.hello(attach=name))
                    self.assertEqual(json.loads(await websocket.recv())["type"], expected)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][0][-3:], ["/usr/local/bin/qtty", "login", "agent-1"])

    async def test_valid_hello_targets_only_loopback_ssh(self) -> None:
        commands: list = []
        with self.fake_ssh("exec cat", commands), patch.object(gateway.os, "access", return_value=True):
            async with self.secure_connection(origin="https://static.example") as websocket:
                await websocket.send(self.hello(host="remote.example"))
                self.assertEqual(json.loads(await websocket.recv()), {"type": "ready", "v": 1})
        command, cols, rows = commands[0]
        self.assertEqual(command[0], "/usr/bin/ssh")
        self.assertEqual(command[-6:], ["-l", "ubuntu", "--", "127.0.0.1", "/usr/local/bin/qtty", "login"])
        self.assertIn("IdentityFile=none", command)
        self.assertIn("IdentityAgent=none", command)
        self.assertEqual((cols, rows), (120, 35))

    async def test_binary_pty_round_trip(self) -> None:
        payload = bytes(range(256)) * 513
        with self.fake_ssh("stty raw -echo && printf 'start' && exec cat"):
            async with self.secure_connection() as websocket:
                await websocket.send(self.hello())
                self.assertEqual(json.loads(await websocket.recv()), {"type": "ready", "v": 1})
                self.assertEqual(await self.read_bytes(websocket, 5), b"start")
                await websocket.send(payload)
                self.assertEqual(await self.read_bytes(websocket, len(payload)), payload)

    async def test_ending_one_registered_session_keeps_the_other_pty_open(self) -> None:
        async def open_terminal(websocket, user):
            await websocket.send(self.hello(user=user))
            self.assertEqual(json.loads(await websocket.recv()), {"type": "ready", "v": 1})
            self.assertEqual(await websocket.recv(), b"ready")

        with self.fake_ssh("stty raw -echo && printf 'ready' && exec cat"):
            async with self.secure_connection() as first, self.secure_connection() as second:
                await open_terminal(first, "first")
                await open_terminal(second, "second")
                registered = (await self.request("list"))["sessions"]
                self.assertEqual([item["user"] for item in registered], ["first", "second"])
                first_id = registered[0]["id"]
                result = await self.request("end", id=first_id)
                self.assertTrue(result["ended"])
                self.assertEqual(result["sessions"], registered[1:])
                self.assertEqual(json.loads(await first.recv()), {
                    "type": "closed", "message": "Ended by tunnel owner",
                })
                self.assertEqual(first.close_code, 1000)
                self.assertFalse((await self.request("end", id=first_id))["ended"])
                await second.send(b"still alive")
                self.assertEqual(await second.recv(), b"still alive")

    async def test_legacy_session_closes_its_pty_with_the_socket(self) -> None:
        with self.fake_ssh("stty raw -echo && printf 'ready' && exec cat"):
            async with self.secure_connection() as websocket:
                await websocket.send(self.hello())
                await websocket.recv()
                self.assertEqual(await websocket.recv(), b"ready")
            for _ in range(40):
                if not (await self.request("list"))["sessions"]:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual((await self.request("list"))["sessions"], [])

    async def open_resumable(self, script: str, **hello):
        websocket = await self.establish(await connect(self.url + "/ws/v2"))
        await websocket.send(self.hello(resume=True, **hello))
        ready = json.loads(await websocket.recv())
        self.assertEqual((ready["type"], ready["v"]), ("ready", 1))
        return websocket, ready

    def resume(self, ready: dict, offset: int, **overrides) -> str:
        request = {"type": "resume", "v": 1, "session": ready["session"], "resume": ready["resume"],
                   "offset": offset, "cols": 100, "rows": 30}
        return json.dumps(request | overrides)

    async def test_agent_channel_requires_ssh_ownership_and_preserves_terminal_io(self):
        fixtures = json.loads((ROOT / "protocols/agent-control-v1/fixtures.json").read_text())
        commands = []
        fixture_json = json.dumps({"result": fixtures["success"]["result"]})
        calls = []

        async def scanner(*command, **options):
            calls.append(command)
            return await create_process("/bin/printf", "%s", fixture_json, **options)

        create_process = asyncio.create_subprocess_exec
        with (
            self.fake_ssh("stty raw -echo && exec cat", commands),
            patch.object(gateway, "agent_inventory_supported", return_value=True),
            patch.object(gateway.asyncio, "create_subprocess_exec", side_effect=scanner),
            socket.socket(socket.AF_UNIX) as master,
        ):
            terminal, ready = await self.open_resumable("", agent_control_v1=True)
            self.addAsyncCleanup(terminal.close)
            self.assertIs(ready["agent_control_v1"], True)
            request = fixtures["request"] | {"session": ready["session"], "resume": ready["resume"]}

            async def query(**changes):
                async with self.secure_connection() as channel:
                    await channel.send(json.dumps(request | changes))
                    return json.loads(await asyncio.wait_for(channel.recv(), 3))

            self.assertEqual(await query(), fixtures["failure"])
            master.bind(next(arg.split("=", 1)[1] for arg in commands[0][0] if arg.startswith("ControlPath=")))
            self.assertEqual((await query(resume="Z" * 43))["code"], "expired")
            self.assertEqual((await query(user="another-user"))["error"]["code"], "INVALID_ARGUMENT")
            self.assertEqual((await query(method="agent.session.launch"))["error"]["code"], "UNSUPPORTED")
            async with connect(self.url + "/ws/v2/esp") as esp:
                channel = await self.establish(esp)
                await channel.send(json.dumps(request))
                self.assertEqual(json.loads(await channel.recv())["code"], "unsupported")
            self.assertEqual(calls, [])

            self.assertEqual(await query(), fixtures["success"])
            self.assertEqual(await query(), fixtures["success"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][-8:], ("-l", "ubuntu", "--", gateway.SSH_HOST,
                                            gateway.QTTY, "agents", "list", "--json"))
            self.assertIn("ProxyCommand=false", calls[0])
            await terminal.send(b"terminal still works")
            self.assertEqual(await terminal.recv(), b"terminal still works")

    async def test_serial_device_bridges_binary_data_and_closes_with_the_attachment(self):
        commands = []
        helper = ROOT / "src/cloudflared_quick_tunnel_serial.py"
        with (
            self.fake_ssh("stty raw -echo && exec cat", commands),
            patch.object(gateway, "serial_command", return_value=[sys.executable, "-I", str(helper)]) as serial_command,
            socket.socket(socket.AF_UNIX) as master,
        ):
            terminal, ready = await self.open_resumable("")
            self.addAsyncCleanup(terminal.close)
            self.assertIs(ready["serial"], True)
            request = {"type": "serial", "v": 1, "session": ready["session"], "resume": ready["resume"]}
            async with self.secure_connection() as denied:
                await denied.send(json.dumps(request))
                self.assertEqual(json.loads(await denied.recv())["code"], "serial")
            serial_command.assert_not_called()
            master.bind(next(arg.split("=", 1)[1] for arg in commands[0][0] if arg.startswith("ControlPath=")))

            async with self.secure_connection() as denied:
                await denied.send(json.dumps(request | {"resume": "Z" * 43}))
                self.assertEqual(json.loads(await denied.recv())["code"], "expired")
            serial_command.assert_not_called()

            async with self.secure_connection() as serial:
                await serial.send(json.dumps(request))
                result = json.loads(await asyncio.wait_for(serial.recv(), 3))
                self.assertEqual(result["type"], "serial-ready")
                path = Path(result["path"])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
                try:
                    async with self.secure_connection() as duplicate:
                        await duplicate.send(json.dumps(request))
                        self.assertEqual(json.loads(await duplicate.recv())["code"], "serial")
                    incoming, outgoing = b"\x00\x03\r\n\xff", b"\x01\x80\x1b\r\n"
                    await serial.send(incoming)
                    self.assertEqual(json.loads(await serial.recv()), {"type": "serial-ack", "bytes": len(incoming)})
                    await asyncio.wait_for(wait_for_fd(fd), 3)
                    self.assertEqual(os.read(fd, len(incoming)), incoming)
                    os.write(fd, outgoing)
                    self.assertEqual(await asyncio.wait_for(serial.recv(), 3), outgoing)
                    await serial.send(json.dumps({"type": "serial-ack", "bytes": len(outgoing)}))
                    await terminal.close()
                    await asyncio.wait_for(serial.wire.wait_closed(), 3)
                    self.assertFalse(path.exists())
                finally:
                    os.close(fd)

    async def test_remote_serial_inventory_and_hardware_connection(self):
        commands = []
        master_fd, slave_fd = os.openpty()
        self.addCleanup(os.close, master_fd)
        self.addCleanup(os.close, slave_fd)
        device = "/dev/ttyUSB99"
        actual = os.ttyname(slave_fd)
        initial = termios.tcgetattr(slave_fd)
        initial[4:6] = [termios.B9600] * 2
        termios.tcsetattr(slave_fd, termios.TCSANOW, initial)
        helper = f"""
import re, sys
sys.path.insert(0, {str(ROOT / 'src')!r})
import cloudflared_quick_tunnel_serial as serial
serial.serial_devices = lambda: [{{'path': {device!r}, 'available': True}}]
open_hardware = serial.open_hardware
serial.HARDWARE = re.compile(r'/dev/pts/[0-9]+')
serial.open_hardware = lambda path, settings: open_hardware({actual!r}, settings)
raise SystemExit(serial.main())
"""
        def command(_session, *args):
            return [sys.executable, "-I", "-c", helper, *args]

        with (self.fake_ssh("stty raw -echo && exec cat", commands),
              patch.object(gateway, "serial_command", side_effect=command),
              socket.socket(socket.AF_UNIX) as ssh_control):
            terminal, ready = await self.open_resumable("")
            self.addAsyncCleanup(terminal.close)
            self.assertIs(ready["serialRemote"], True)
            ssh_control.bind(next(arg.split("=", 1)[1] for arg in commands[0][0] if arg.startswith("ControlPath=")))
            request = {"type": "serial", "v": 1, "session": ready["session"], "resume": ready["resume"]}
            async with self.secure_connection() as serial:
                await serial.send(json.dumps(request | {"mode": "list"}))
                self.assertEqual(json.loads(await serial.recv()),
                                 {"type": "serial-devices", "devices": [{"path": device, "available": True}]})
            async with self.secure_connection() as serial:
                await serial.send(json.dumps(request | {"mode": "remote", "path": "/dev/tty"}))
                self.assertEqual(json.loads(await serial.recv())["code"], "serial")
            settings = {"baudRate": 57600, "dataBits": 8, "stopBits": 1, "parity": "none", "flowControl": "none"}
            for config, speed in ((None, termios.B9600), (settings, termios.B57600)):
                async with self.secure_connection() as serial:
                    await serial.send(json.dumps(request | {"mode": "remote", "path": device, "settings": config}))
                    self.assertEqual(json.loads(await asyncio.wait_for(serial.recv(), 3)), {"type": "serial-ready", "path": device})
                    self.assertEqual(termios.tcgetattr(slave_fd)[5], speed)
                    await serial.send(b"\x00\xff\r\n")
                    self.assertEqual(json.loads(await serial.recv()), {"type": "serial-ack", "bytes": 4})
                    await asyncio.wait_for(wait_for_fd(master_fd), 3)
                    self.assertEqual(os.read(master_fd, 4), b"\x00\xff\r\n")
                    os.write(master_fd, b"\x80\x00\n")
                    self.assertEqual(await asyncio.wait_for(serial.recv(), 3), b"\x80\x00\n")
                    await serial.send(json.dumps({"type": "serial-ack", "bytes": 3}))
                for _ in range(50):
                    if termios.tcgetattr(slave_fd)[5] == termios.B9600:
                        await asyncio.sleep(.05)
                        break
                    await asyncio.sleep(.02)
                self.assertEqual(termios.tcgetattr(slave_fd)[5], termios.B9600)

    async def test_dropped_socket_resumes_with_missed_output_and_input_count(self) -> None:
        script = "stty raw -echo && printf 'ready' && exec cat"
        with self.fake_ssh(script):
            first, ready = await self.open_resumable(script)
            self.assertEqual(await self.read_bytes(first, 5), b"ready")
            await first.send(b"one")
            self.assertEqual(await self.read_bytes(first, 3), b"one")
            # Abort without a close frame, like a phone leaving Wi-Fi.
            first.transport.abort()
            await asyncio.sleep(0.2)
            sessions = (await self.request("list"))["sessions"]
            self.assertEqual(len(sessions), 1)
            self.assertFalse(sessions[0]["attached"])

            async with self.secure_connection() as second:
                await second.send(self.resume(ready, 5))
                resumed = json.loads(await second.recv())
                self.assertEqual(resumed, {"type": "resumed", "v": 1, "in": 3, "offset": 5, "serial": True,
                                           "serialRemote": True, "multipath": 1})
                self.assertEqual(await self.read_bytes(second, 3), b"one")
                await second.send(b"two")
                self.assertEqual(await self.read_bytes(second, 3), b"two")
                await second.send(json.dumps({"type": "ping"}))
                self.assertEqual(json.loads(await second.recv()), {"type": "pong", "in": 6})
                self.assertTrue((await self.request("list"))["sessions"][0]["attached"])

    async def test_parallel_output_and_promotion_keep_the_same_pty(self) -> None:
        script = "stty raw -echo && printf 'ready' && exec cat"
        with self.fake_ssh(script):
            first, ready = await self.open_resumable(script)
            self.assertEqual(ready["multipath"], 1)
            self.assertEqual(await self.read_bytes(first, 5), b"ready")
            lane_request = {"type": "lane", "v": 1, "session": ready["session"], "resume": ready["resume"], "offset": 5}
            async with self.secure_connection() as lane:
                await lane.send(json.dumps(lane_request))
                self.assertEqual(json.loads(await lane.recv()), {"type": "lane-ready", "v": 1, "offset": 5})
                async with self.secure_connection() as duplicate:
                    await duplicate.send(json.dumps(lane_request))
                    self.assertEqual(json.loads(await duplicate.recv())["code"], "busy")
                await first.send(b"one")
                self.assertEqual(await self.read_bytes(first, 3), b"one")
                self.assertEqual(await lane.recv(), (5).to_bytes(8, "big") + b"one")
                await lane.send(json.dumps({"type": "lane-ack", "offset": 8, "ping": True}))
                self.assertEqual(json.loads(await lane.recv()), {"type": "lane-pong"})
                first.transport.abort()
                await lane.send(self.resume(ready, 8))
                self.assertEqual(json.loads(await lane.recv())["in"], 3)
                await lane.send(b"two")
                self.assertEqual(await self.read_bytes(lane, 3), b"two")
                await lane.send(json.dumps({"type": "ping"}))
                self.assertEqual(json.loads(await lane.recv()), {"type": "pong", "in": 6})

    async def test_resume_takes_over_a_stale_connection(self) -> None:
        script = "stty raw -echo && printf 'ready' && exec cat"
        with self.fake_ssh(script):
            first, ready = await self.open_resumable(script)
            self.assertEqual(await self.read_bytes(first, 5), b"ready")
            async with self.secure_connection() as second:
                await second.send(self.resume(ready, 5))
                self.assertEqual(json.loads(await second.recv())["type"], "resumed")
                notice = json.loads(await asyncio.wait_for(first.recv(), timeout=3))
                self.assertEqual(notice, {"type": "closed", "message": "Resumed by another connection"})
                with self.assertRaises(ConnectionClosedOK):
                    await first.recv()
                await second.send(b"live")
                self.assertEqual(await self.read_bytes(second, 4), b"live")

    async def test_bye_ends_a_resumable_session(self) -> None:
        script = "stty raw -echo && printf 'ready' && exec cat"
        with self.fake_ssh(script):
            first, ready = await self.open_resumable(script)
            await first.send(json.dumps({"type": "bye"}))
            await first.close()
            for _ in range(40):
                if not (await self.request("list"))["sessions"]:
                    break
                await asyncio.sleep(0.05)
            async with self.secure_connection() as second:
                await second.send(self.resume(ready, 0))
                self.assertEqual(json.loads(await second.recv())["code"], "expired")

    async def test_fork_reuses_the_parent_login_and_requires_its_secret(self) -> None:
        commands: list = []
        script = "stty raw -echo && exec cat"
        with self.fake_ssh(script, commands), patch.object(gateway.os, "access", return_value=True):
            parent, ready = await self.open_resumable(script)
            self.addAsyncCleanup(parent.close)
            fork = {"type": "fork", "v": 1, "session": ready["session"], "resume": ready["resume"],
                    "cols": 90, "rows": 20, "fork": "main"}
            async with self.secure_connection() as websocket:
                await websocket.send(json.dumps(fork | {"resume": secrets.token_urlsafe(32)}))
                self.assertEqual(json.loads(await websocket.recv())["code"], "expired")
            async with self.secure_connection() as websocket:
                await websocket.send(json.dumps(fork))
                child = json.loads(await websocket.recv())
                self.assertEqual(child["type"], "ready")
                self.assertNotEqual(child["session"], ready["session"])
                await websocket.send(b"forked")
                self.assertEqual(await self.read_bytes(websocket, 6), b"forked")
        (parent_command, *_), (child_command, cols, rows) = commands
        control = next(item for item in parent_command if item.startswith("ControlPath="))
        self.assertIn(control, child_command)
        self.assertIn("ControlMaster=auto", child_command)
        self.assertEqual(child_command[-6:], ["--", "127.0.0.1", "/usr/local/bin/qtty", "login", "--fork", "main"])
        self.assertEqual((cols, rows), (90, 20))
        users = [item["user"] for item in (await self.request("list"))["sessions"]]
        self.assertEqual(users, ["ubuntu", "ubuntu"])

    async def test_resume_rejects_a_wrong_secret(self) -> None:
        script = "stty raw -echo && exec cat"
        with self.fake_ssh(script):
            first, ready = await self.open_resumable(script)
            self.addAsyncCleanup(first.close)
            for secret in (secrets.token_urlsafe(32), "🍕", None):
                async with self.secure_connection() as second:
                    await second.send(self.resume(ready, 0, resume=secret))
                    response = json.loads(await second.recv())
                    self.assertEqual(response["code"], "expired")
            self.assertTrue((await self.request("list"))["sessions"][0]["attached"])

    async def test_resumed_session_delivers_output_written_after_ssh_exits(self) -> None:
        with self.fake_ssh("stty raw -echo && read line && sleep 0.3 && printf 'bye'"):
            first, ready = await self.open_resumable("")
            await first.send(b"x\n")  # Raw mode has no CR-to-LF translation.
            await asyncio.sleep(0.05)
            first.transport.abort()
            await asyncio.sleep(0.6)  # SSH exits while no browser is attached.
            async with self.secure_connection() as second:
                await second.send(self.resume(ready, 0))
                self.assertEqual(json.loads(await second.recv())["type"], "resumed")
                received = bytearray()
                while True:
                    frame = await asyncio.wait_for(second.recv(), timeout=3)
                    if isinstance(frame, str):
                        self.assertEqual(json.loads(frame)["type"], "closed")
                        break
                    received.extend(frame)
                self.assertTrue(received.endswith(b"bye"))


class IdentityTests(unittest.TestCase):
    def test_openssh_requires_a_passphrase_for_the_staged_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name, passphrase in (("unencrypted", ""), ("encrypted", "test-only-passphrase")):
                path = Path(tmp) / name
                subprocess.run(
                    ["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-f", str(path)], check=True,
                )
                self.assertEqual(gateway.encrypted_openssh_key(path.read_bytes()), bool(passphrase))
