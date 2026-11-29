from __future__ import annotations

import json
import os
import pwd
import socket
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_core import daemon
from cloudflared_quick_tunnel_relay_settings import (
    VERSION, RelaySettings, linux_boot_id, linux_settings_path, migrate_linux_settings,
)


class RelaySettingsTests(unittest.TestCase):
    def test_linux_boot_and_update_are_independent(self):
        settings = RelaySettings(running=True, launch_stamp="boot-1")
        self.assertTrue(settings.for_broker_start("boot-1").running)
        self.assertTrue(settings.for_broker_start("boot-2").running)
        boot_disabled = replace(settings, start_at_boot=False)
        self.assertTrue(boot_disabled.for_broker_start("boot-1").running)
        self.assertFalse(boot_disabled.for_broker_start("boot-2").running)
        updates_disabled = replace(settings, restart_after_update=False)
        self.assertFalse(updates_disabled.for_broker_start("boot-1").running)
        self.assertTrue(updates_disabled.for_broker_start("boot-2").running)
        explicitly_stopped = replace(settings, running=False)
        self.assertFalse(explicitly_stopped.for_broker_start("boot-1").running)
        self.assertTrue(explicitly_stopped.for_broker_start("boot-2").running)

    def test_desktop_does_not_confuse_login_update_and_relaunch(self):
        self.assertTrue(RelaySettings().for_desktop_start().running)
        running = RelaySettings(running=True, launch_stamp=VERSION)
        self.assertFalse(running.for_desktop_start().running)
        self.assertTrue(running.for_desktop_start(login=True).running)
        self.assertTrue(running.for_desktop_start(updated=True).running)
        self.assertTrue(replace(running, launch_stamp="2.3.0").for_desktop_start().running)
        self.assertFalse(replace(running, restart_after_update=False).for_desktop_start(updated=True).running)
        self.assertTrue(replace(running, start_at_boot=False).for_desktop_start(updated=True).running)
        self.assertFalse(replace(running, start_at_boot=False).for_desktop_start(login=True).running)
        self.assertFalse(replace(running, running=False).for_desktop_start(updated=True).running)

    def test_settings_round_trip_and_private_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "relay-settings"
            settings = RelaySettings(start_at_boot=False, running=True, launch_stamp="boot", owner="test")
            self.assertIsNone(RelaySettings.read(path))
            settings.write(path)
            self.assertEqual(RelaySettings.read(path), settings)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text('{"running":true}')
            with self.assertRaises(ValueError):
                RelaySettings.read(path)

    def test_upgrading_legacy_relay_preserves_running_and_stopped_slots(self):
        uid = os.getuid() or pwd.getpwnam("nobody").pw_uid
        other = pwd.getpwnam("nobody").pw_uid if pwd.getpwuid(uid).pw_name != "nobody" else pwd.getpwnam("daemon").pw_uid
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            root = Path(directory)
            (root / f"relay-{uid}").touch()
            (root / f"relay-{other}").touch()
            address = root / "broker"
            listener.bind(str(address))
            listener.listen(1)

            def legacy_broker():
                conn, _ = listener.accept()
                with conn:
                    conn.recv(1024)
                    payload = {"ok": True, "slots": [
                        {"owner_uid": uid, "mode": "relay-tty", "state": "ready"},
                        {"owner_uid": other, "mode": "relay-tty", "state": "stopped"},
                    ]}
                    conn.sendall((json.dumps(payload) + "\n").encode())

            server = threading.Thread(target=legacy_broker, daemon=True)
            server.start()
            migrate_linux_settings(root, address)
            server.join(timeout=2)
            running = RelaySettings.read(linux_settings_path(uid, root))
            stopped = RelaySettings.read(linux_settings_path(other, root))
            self.assertEqual(running.launch_stamp, linux_boot_id())
            self.assertTrue(running.running)
            self.assertFalse(stopped.running)
            self.assertTrue(stopped.start_at_boot)
            disabled = replace(running, restart_after_update=False)
            disabled.write(linux_settings_path(uid, root))
            migrate_linux_settings(root, address)
            self.assertEqual(RelaySettings.read(linux_settings_path(uid, root)), disabled)


class BrokerRelaySettingsTests(unittest.TestCase):
    def test_first_tray_enrollment_and_explicit_stop(self):
        session = daemon.TunnelSession(1000, 1000, "fixture")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(daemon, "STATE_DIRECTORY", Path(directory)),
            patch.object(daemon.MANAGER, "session_for_peer", return_value=session),
            patch.object(session, "queue_relay_start") as schedule,
        ):
            reply = daemon.handle_request(1000, 1000, {"action": "relay-settings"})
            self.assertEqual(reply["relay_settings"], {"start_at_boot": True, "restart_after_update": True})
            self.assertTrue(session.relay_settings.running)
            schedule.assert_called_once()
            daemon.handle_request(1000, 1000, {"action": "stop"})
            self.assertFalse(session.relay_settings.running)
            daemon.handle_request(1000, 1000, {"action": "relay-settings"})
            schedule.assert_called_once()

    def test_tray_exit_leaves_relay_running_but_stops_other_modes(self):
        session = daemon.TunnelSession(1000, 1000, "fixture", mode=daemon.RELAY_MODE)
        with patch.object(daemon.MANAGER, "session_for_peer", return_value=session), patch.object(
            session, "stop", return_value={}
        ) as stop:
            daemon.handle_request(1000, 1000, {"action": "tray-exit"})
            stop.assert_not_called()
            session.mode = daemon.BROWSER_MODE
            daemon.handle_request(1000, 1000, {"action": "tray-exit"})
            stop.assert_called_once()
