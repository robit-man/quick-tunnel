import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloudflared_quick_tunnel_guac import permitted
from cloudflared_quick_tunnel_desktop_session import DesktopSessionError, check_session
from cloudflared_quick_tunnel_screen import ScreenError, disabled_file, read_setting, resolve_setting, save_setting, setting_file


class DesktopProviderTests(unittest.TestCase):
    def test_display_acknowledgement_survives_view_only_but_input_requires_control(self):
        self.assertTrue(permitted(["sync", "12"], False))
        self.assertTrue(permitted(["ack", "2", "OK", "0"], False))
        self.assertFalse(permitted(["key", "65", "1"], False))
        self.assertFalse(permitted(["mouse", "50", "25", "1"], False))
        self.assertTrue(permitted(["key", "65", "1"], True))
        self.assertTrue(permitted(["mouse", "50", "25", "1"], True))
        self.assertFalse(permitted(["select", "rdp"], True))
        self.assertFalse(permitted(["mouse", "50", "25", "128"], True))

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
