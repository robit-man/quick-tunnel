import asyncio
import base64
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloudflared_quick_tunnel_audio import MIC_BYTES, microphone_sample
from cloudflared_quick_tunnel_guac import clipboard_instruction, connect, instruction, permitted
from cloudflared_quick_tunnel_guac import serve as serve_guacamole
from cloudflared_quick_tunnel_desktop_session import DesktopSessionError, check_session, owned_session_socket
from cloudflared_quick_tunnel_wayland import WaylandError, WaylandScreen
from cloudflared_quick_tunnel_screen import ScreenError, disabled_file, read_setting, resolve_setting, save_setting, setting_file


class DesktopProviderTests(unittest.TestCase):
    def test_microphone_accepts_only_complete_pcm_packets(self):
        frame = bytes([73, 9]) * (MIC_BYTES // 2)
        self.assertEqual(microphone_sample(base64.b64encode(frame).decode()), frame)
        self.assertIsNone(microphone_sample("!" * (MIC_BYTES * 4 // 3)))
        self.assertIsNone(microphone_sample(base64.b64encode(frame[:-1]).decode()))

    def test_wayland_socket_can_be_group_writable_inside_the_runtime_directory(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as listener:
            path = Path(directory) / "wayland-0"
            listener.bind(str(path))
            path.chmod(0o775)
            self.assertTrue(owned_session_socket(path))
            link = path.with_name("wayland-1")
            link.symlink_to(path)
            self.assertFalse(owned_session_socket(link))

    def test_wayland_lists_active_displays_and_switches_capture(self):
        screen = WaylandScreen.__new__(WaylandScreen)
        screen.GLib = type("GLib", (), {"Error": RuntimeError})
        screen.proxy = Mock()
        screen.call = Mock(return_value=(1, [], [
            (0, 0, 1.0, 0, True, [("eDP-1", "Fixture", "Laptop", "")], {}),
            (1920, 0, 1.0, 0, False, [("HDMI-1", "Fixture", "External", "")], {}),
        ], {}))
        screen.source = "desktop"
        screen.control = False
        screen.stop_capture = Mock()
        screen.start_capture = Mock()
        screen.release = Mock()
        screen.check_unlocked = Mock()
        self.assertEqual([item["id"] for item in screen.extensions()],
                         ["desktop", "screen.eDP-1", "screen.HDMI-1"])
        screen.select("screen.HDMI-1")
        screen.stop_capture.assert_called_once()
        screen.start_capture.assert_called_once_with("HDMI-1")
        screen.select("screen.HDMI-1")
        screen.start_capture.assert_called_once()
        with self.assertRaises(WaylandError):
            screen.select("screen.removed")

    def test_display_acknowledgement_survives_view_only_but_input_requires_control(self):
        self.assertTrue(permitted(["sync", "12"], False))
        self.assertTrue(permitted(["ack", "2", "OK", "0"], False))
        self.assertFalse(permitted(["key", "65", "1"], False))
        self.assertFalse(permitted(["mouse", "50", "25", "1"], False))
        self.assertTrue(permitted(["key", "65", "1"], True))
        self.assertTrue(permitted(["mouse", "50", "25", "1"], True))
        self.assertFalse(permitted(["select", "rdp"], True))
        self.assertFalse(permitted(["mouse", "50", "25", "128"], True))

    def test_guacamole_clipboard_forwards_only_complete_plain_text(self):
        start = ["clipboard", "0", "text/plain"]
        blob = ["blob", "0", "w6kK"]
        end = ["end", "0"]
        self.assertFalse(permitted(start, False))
        self.assertFalse(permitted(blob, False))
        pending, forwarded = clipboard_instruction(start, None)
        self.assertFalse(forwarded)
        with self.assertRaises(ValueError):
            clipboard_instruction(["end", "1"], pending)
        with self.assertRaises(ValueError):
            clipboard_instruction(["blob", "0", "!!!"], pending)
        with self.assertRaises(ValueError):
            clipboard_instruction(["clipboard", "0", "text/html"], None)
        pending, forwarded = clipboard_instruction(blob, pending)
        self.assertFalse(forwarded)
        pending, forwarded = clipboard_instruction(end, pending)
        self.assertIsNone(pending)
        self.assertEqual(forwarded, [instruction(*item) for item in (start, blob, end)])

    def test_gui_and_ssh_with_different_xdg_paths_share_one_private_enrollment(self):
        with tempfile.TemporaryDirectory() as home:
            enroll = {"backend":"rdp", "host":"127.0.0.1", "port":3389,
                      "guacd":4822, "password":"fixture-password"}
            with patch.dict(os.environ, {"HOME":home, "XDG_CONFIG_HOME":home + "/graphical"}):
                save_setting(enroll)
                saved = setting_file()
            with patch.dict(os.environ, {"HOME":home, "XDG_CONFIG_HOME":home + "/ssh"}):
                self.assertEqual(read_setting(), enroll)
                self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
                saved.chmod(0o644)
                with self.assertRaisesRegex(ScreenError, "mode 600"):
                    read_setting()

    def test_opt_out_blocks_automatic_discovery_after_update(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            disabled_file().parent.mkdir(parents=True)
            disabled_file().touch()
            with patch("cloudflared_quick_tunnel_screen.discover") as discover:
                with self.assertRaisesRegex(ScreenError, "disabled"):
                    resolve_setting()
                discover.assert_not_called()
                disabled_file().unlink()
                self.assertIs(resolve_setting(), discover.return_value)

    def test_automatic_capture_stops_if_local_session_locks_or_switches_users(self):
        properties = {"User": str(os.geteuid()), "Type": "wayland", "Active": "yes", "Remote": "no", "LockedHint": "no"}
        settings = {"backend": "wayland", "session": "c3"}
        with patch("cloudflared_quick_tunnel_desktop_session.session_properties", return_value=properties):
            check_session(settings)
            properties["LockedHint"] = "yes"
            with self.assertRaisesRegex(DesktopSessionError, "Unlock"):
                check_session(settings)
            properties["User"] = str(os.geteuid() + 1)
            with self.assertRaisesRegex(DesktopSessionError, "switched users"):
                check_session(settings)


class GuacamoleAudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_typing_key_is_pressed_and_released_in_one_write(self):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock())
        writer.is_closing.return_value = False
        settings = {"backend": "rdp"}

        async def browser_pipe(factory, stdin):
            protocol = factory()
            protocol.data_received(b'{"type":"desktop-control","enabled":true}\n'
                                   b'{"type":"desktop-guac","parts":["key","108","1"],"tap":true}\n')
            protocol.eof_received()
            return Mock(), protocol

        with patch("cloudflared_quick_tunnel_guac.connect", return_value=(reader, writer, "$desktop")), \
                patch.object(asyncio.get_running_loop(), "connect_read_pipe", browser_pipe):
            await serve_guacamole(settings, lambda: settings, Mock(), Mock())

        key_writes = [args[0] for args, _ in writer.write.call_args_list if b"3.key" in args[0]]
        self.assertEqual(key_writes, [instruction("key", 108, 1) + instruction("key", 108, 0)])

    async def test_rdp_enables_audio_redirection_and_vnc_has_no_audio(self):
        for backend, formats, arguments in (
            ("rdp", ("audio/L16", "audio/L8"), ("false", "true")),
            ("vnc", (), ("", "")),
        ):
            with self.subTest(backend=backend):
                reader = asyncio.StreamReader()
                reader.feed_data(instruction("args", "disable-audio", "enable-audio-input"))
                reader.feed_data(instruction("ready", "$desktop"))
                writer = Mock(drain=AsyncMock())
                settings = {"backend":backend, "host":"127.0.0.1", "port":3389, "guacd":4822}
                with patch("cloudflared_quick_tunnel_guac.asyncio.open_connection", return_value=(reader, writer)):
                    await connect(settings, None)
                sent = writer.writelines.call_args.args[0]
                self.assertIn(instruction("audio", *formats), sent)
                self.assertIn(instruction("connect", *arguments), sent)
