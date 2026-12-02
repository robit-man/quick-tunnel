import base64
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_core import ROOT, load_module

vault = load_module("qtty_test_vault", ROOT / "src/cloudflared_quick_tunnel_vault.py")
key_program = load_module("qtty_test_key", ROOT / "src/cloudflared_quick_tunnel_vault_key.py")
tray = load_module("qtty_test_tray", ROOT / "src/cloudflared_quick_tunnel_tray_start.py")


class VaultTests(unittest.TestCase):
    @unittest.skipIf(os.getuid() == 0, "The workspace vault requires a regular account")
    def test_encrypted_profiles_and_host_pins_survive_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            key = key_program.user_key(directory / "keys", 1000)
            self.assertEqual(key_program.user_key(directory / "keys", 1000), key)
            self.assertNotEqual(key_program.user_key(directory / "keys", 1001), key)
            self.assertEqual((directory / "keys/1000").stat().st_mode & 0o777, 0o600)
            record = dict(label="Development", endpoint="a7" * 32, user="remote_user",
                          password="ssh-secret", sudo_password="sudo-secret", host_key="")
            account = directory / "account"

            def call(action, **data):
                return vault.request({"action": action, "key": base64.b64encode(key), **data}, account)

            call("add", profile=record)
            [item] = call("list")
            self.assertEqual(set(item), {"id", "label", "user"})
            identifier = item["id"]
            self.assertEqual(call("get", id=identifier)["password"], "ssh-secret")
            pin = "SHA256:" + "a" * 43
            call("pin", id=identifier, host_key=pin)
            with self.assertRaisesRegex(ValueError, "fingerprint changed"):
                call("pin", id=identifier, host_key="SHA256:" + "b" * 43)
            self.assertEqual(call("get", id=identifier)["host_key"], pin)
            path = account / "endpoints.vault"
            ciphertext = path.read_bytes()
            for secret in record.values():
                if secret:
                    self.assertNotIn(secret.encode(), ciphertext)
            with self.assertRaisesRegex(ValueError, "decrypted"):
                vault.load(path, bytes(32))
            path.write_bytes(ciphertext[:-1] + bytes([ciphertext[-1] ^ 1]))
            with self.assertRaisesRegex(ValueError, "decrypted"):
                call("list")
            path.write_bytes(ciphertext)
            call("remove", id=identifier)
            self.assertEqual(call("list"), [])

    def test_user_key_rejects_link(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "root-data"
            target.write_bytes(bytes(32))
            (Path(directory) / "1000").symlink_to(target)
            with self.assertRaises(OSError):
                key_program.user_key(Path(directory), 1000)


class TrayStartTests(unittest.TestCase):
    def test_desktop_selection_excludes_ssh_and_inactive_sessions(self):
        def run(*args, capture=False):
            if args[1] == "list-sessions":
                return subprocess.CompletedProcess(args, 0, stdout="1 1000\n2 1001\n3 1002\n4 1003\n")
            self.assertEqual(args[2:6], ("--property=User", "--property=Type", "--property=Remote", "--property=Active"))
            sessions = [
                ("wayland", "no", "yes"), ("tty", "yes", "yes"),
                ("x11", "no", "no"), ("x11", "no", "yes"),
            ]
            index = int(args[-1]) - 1
            kind, remote, active = sessions[index]
            return subprocess.CompletedProcess(args, 0, stdout=f"User={1000 + index}\nType={kind}\nRemote={remote}\nActive={active}\n")

        with patch.object(tray, "run", run):
            self.assertEqual(list(tray.desktop_users()), [1000, 1003])

    def test_correct_user_manager_is_targeted_and_policy_is_checked(self):
        with tempfile.TemporaryDirectory(prefix="tray-runtime-") as directory, socket.socket(socket.AF_UNIX) as bus:
            runtime = Path(directory)
            (runtime / "1000").mkdir()
            bus.bind(str(runtime / "1000/bus"))
            policy = runtime / "policy-rc.d"
            policy.write_text("#!/bin/sh\n")
            policy.chmod(0o755)
            with (
                patch.object(tray, "RUNTIME", runtime),
                patch.object(tray, "POLICY", policy),
                patch.object(tray.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="desktop")),
                patch.object(tray, "desktop_users", return_value=iter(())),
                patch.object(tray, "run", return_value=SimpleNamespace(returncode=101, stdout="")),
            ):
                tray.manage("start")
                tray.run.assert_called_once_with(str(policy), tray.TRAY, "start")
                tray.run.reset_mock()
                tray.run.return_value = SimpleNamespace(returncode=0, stdout="loaded")
                tray.manage("start")
                tray.run.assert_called_once_with(str(policy), tray.TRAY, "start")
                tray.run.reset_mock()
                tray.manage("try-restart")
                command = tray.run.call_args.args
                self.assertEqual(command[:4], ("runuser", "-u", "desktop", "--"))
                self.assertEqual(command[-4:], ("--user", "--no-block", "try-restart", tray.TRAY))
