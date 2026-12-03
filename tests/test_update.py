from __future__ import annotations

import io
import hashlib
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from test_core import ROOT, load_module


update = load_module("quick_tunnel_update", ROOT / "src/cloudflared_quick_tunnel_update.py")
REVISION = "2a" * 20
ARCHIVE_ROOT = f"cloudflared-quick-tunnel-tray-{REVISION}"


def make_archive(*files: tuple[tarfile.TarInfo, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for entry, content in files:
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    return buffer.getvalue()


class UpdateTests(unittest.TestCase):
    def test_rate_limited_rest_falls_back_to_a_pinned_git_reference(self) -> None:
        def record(value):
            return f"{len(value) + 4:04x}".encode() + value
        payload = (record(b"# service=git-upload-pack\n") + b"0000" +
                   record(b"0" * 40 + b" HEAD\0capabilities\n") +
                   record(REVISION.encode() + b" refs/heads/main\n") + b"0000")
        for status in (403, 429):
            exception = HTTPError(update.COMMIT_URL, status, "rate limited", {}, None)
            with patch.object(update, "download", side_effect=[exception, payload]) as download:
                self.assertEqual(update.latest_revision(), REVISION)
                self.assertEqual(download.call_args.args[0], update.GIT_REFS_URL)
        with self.assertRaises(ValueError):
            update.main_git_ref(payload.replace(b"refs/heads/main", b"refs/heads/here"))

    def test_main_commit_must_be_a_full_sha(self) -> None:
        with patch.object(update, "download", return_value=REVISION.encode()) as download:
            self.assertEqual(update.latest_revision(), REVISION)
            download.assert_called_once_with(update.COMMIT_URL, 128, "application/vnd.github.sha")
        for invalid in (b"main", b"../../file", b"1" * 41):
            with self.subTest(invalid=invalid), patch.object(update, "download", return_value=invalid):
                with self.assertRaisesRegex(ValueError, "invalid commit"):
                    update.latest_revision()

    def test_archive_extracts_and_records_the_exact_revision(self) -> None:
        archive = make_archive(
            (tarfile.TarInfo(ARCHIVE_ROOT + "/install.sh"), b"exit 0\n"),
            (tarfile.TarInfo(ARCHIVE_ROOT + "/src/indicator.py"), b"pass\n"),
        )
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            update.unpack_source(archive, REVISION, project)
            self.assertEqual((project / "REVISION").read_text(), REVISION + "\n")
            self.assertEqual((project / "src/indicator.py").read_bytes(), b"pass\n")

    def test_archive_rejects_external_paths_links_and_different_commits(self) -> None:
        symlink = tarfile.TarInfo(ARCHIVE_ROOT + "/install.sh")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "/etc/passwd"
        for entry in (
            tarfile.TarInfo(ARCHIVE_ROOT + "/../outside"),
            tarfile.TarInfo("/etc/passwd"),
            tarfile.TarInfo("wrong-commit/install.sh"),
            symlink,
        ):
            with self.subTest(entry=entry.name), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(ValueError):
                    update.unpack_source(make_archive((entry, b"")), REVISION, Path(directory))

    def test_install_requires_root_before_network_access(self) -> None:
        with patch.object(update.os, "geteuid", return_value=1000), patch.object(update, "latest_revision") as latest:
            with self.assertRaises(PermissionError):
                update.install_latest()
            latest.assert_not_called()

    def test_current_version_does_not_download_or_restart(self) -> None:
        with (
            patch.object(update.os, "geteuid", return_value=0),
            patch.object(update, "latest_revision", return_value=REVISION),
            patch.object(update, "installed_revision", return_value=REVISION),
            patch.object(update, "download") as download,
            patch.object(update.subprocess, "run") as run,
            patch("builtins.print"),
        ):
            update.install_latest()
            download.assert_not_called()
            run.assert_not_called()


INSTALLED = "1b" * 20


def slot(user, state="ready", mode="browser-tty", port=22, sessions=()):
    return {"owner_user": user, "state": state, "mode": mode, "port": port, "browser_sessions": list(sessions)}


class AutomaticUpdateTests(unittest.TestCase):
    def run_auto(self, slots, latest=REVISION):
        with (
            patch.object(update, "latest_revision", return_value=latest),
            patch.object(update, "installed_revision", return_value=INSTALLED),
            patch.object(update, "tunnel_slots", return_value=slots),
            patch.object(update, "install_latest") as install,
            patch.object(update.subprocess, "run") as run,
            patch.object(update.shutil, "which", return_value="/usr/sbin/runuser"),
            patch("builtins.print"),
        ):
            run.return_value.returncode = 0
            update.install_automatically()
        return install, run

    def test_current_revision_does_nothing(self) -> None:
        install, run = self.run_auto([slot("roko")], latest=INSTALLED)
        install.assert_not_called()
        run.assert_not_called()

    def test_attached_browser_terminal_does_not_defer_the_update(self) -> None:
        busy = slot("roko", sessions=[{"id": "a" * 32, "attached": True}])
        install, run = self.run_auto([busy, slot("other")])
        install.assert_called_once_with()
        self.assertEqual(run.call_count, 2)

    def test_detached_sessions_do_not_block_and_tunnels_come_back(self) -> None:
        detached = slot("roko", sessions=[{"id": "a" * 32, "attached": False}])
        native = slot("dev", mode="native", port=8080)
        stopped = slot("idle", state="stopped")
        install, run = self.run_auto([detached, native, stopped])
        install.assert_called_once_with()
        commands = [call.args[0] for call in run.call_args_list]
        ctl = "/usr/local/bin/cloudflared-quick-tunnelctl"
        self.assertEqual(commands, [
            ["/usr/sbin/runuser", "-u", "roko", "--", ctl, "start", "--browser"],
            ["/usr/sbin/runuser", "-u", "dev", "--", ctl, "start", "--port", "8080"],
        ])

    def test_restore_ignores_malformed_slots(self) -> None:
        for bad in (slot("", ), slot(None), slot("roko", mode="other"), slot("roko", mode="native", port=True),
                    slot("roko", mode="native", port=70000)):
            with self.subTest(slot=bad):
                self.assertIsNone(update.restore_command(bad))


class PackageUpdateTests(unittest.TestCase):
    def test_package_status_reports_only_a_newer_installable_release(self) -> None:
        release = ("2.12.2", "quick-tunnel-amd64.deb", 512, "d" * 64)
        for package, installed, code, expected in (
            ("quick-tunnel", "2.12.1", 0, release),
            ("quick-tunnel", "2.12.2", 1, None),
            ("cloudflared-quick-tunnel-tray", "2.12.2", 0, release),
        ):
            with (
                self.subTest(installed=installed),
                patch.object(update, "latest_package", return_value=release),
                patch.object(update.subprocess, "check_output", return_value="amd64"),
                patch.object(update.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 1, stdout=f"{package}\tinstalled\t{installed}\n"),
                    subprocess.CompletedProcess([], code),
                ]) as run,
            ):
                self.assertEqual(update.available_package(), (installed, "amd64", expected))
                comparison = "gt" if package == "quick-tunnel" else "ge"
                self.assertEqual(run.call_args.args[0][-2:], [comparison, installed])

    def test_release_requires_a_digest_for_the_requested_architecture(self) -> None:
        release = {
            "tag_name": "v2.8.1",
            "assets": [
                {"name": "quick-tunnel-linux-amd64.deb", "size": 512, "digest": "sha256:" + "f" * 64},
                {"name": "quick-tunnel-amd64.deb", "size": 512, "digest": "sha256:" + "c" * 64},
            ],
        }
        with patch.object(update, "download", return_value=json.dumps(release).encode()):
            self.assertEqual(update.latest_package("amd64"), ("2.8.1", "quick-tunnel-amd64.deb", 512, "c" * 64))
            with self.assertRaisesRegex(ValueError, "digest"):
                update.latest_package("arm64")

    def test_package_stream_is_verified_before_installation(self) -> None:
        content = b"test Debian package"
        digest = hashlib.sha256(content).hexdigest()
        with tempfile.TemporaryDirectory() as directory, patch.object(update, "build_opener") as opener:
            target = Path(directory) / "test.deb"
            opener.return_value.open.return_value = io.BytesIO(content)
            update.fetch_package("2.8.1", target, len(content), digest)
            self.assertEqual(target.read_bytes(), content)
            target.unlink()
            opener.return_value.open.return_value = io.BytesIO(content + b"unexpected")
            with self.assertRaisesRegex(ValueError, "published size"):
                update.fetch_package("2.8.1", target, len(content), digest)

    def test_dpkg_upgrade_installs_with_an_attached_terminal(self) -> None:
        busy = slot("shuttle", sessions=[{"attached": True}])
        with (
            patch.object(update.os, "geteuid", return_value=0),
            patch.object(update, "latest_package", return_value=("2.8.1", "test.deb", 512, "d" * 64)),
            patch.object(update, "fetch_package") as fetch,
            patch.object(update, "tunnel_slots", return_value=[busy]) as slots,
            patch.object(update.subprocess, "check_output",
                         side_effect=["amd64", "quick-tunnel\t2.8.1\tamd64"]),
            patch.object(update.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 1, stdout="cloudflared-quick-tunnel-tray\tinstalled\t2.5.0\n"),
                *[subprocess.CompletedProcess([], 0)] * 3,
            ]) as run,
            patch("builtins.print"),
        ):
            update.install_package_automatically()
        fetch.assert_called_once()
        slots.assert_called_once_with(strict=True)
        self.assertEqual(run.call_args_list[1].args[0],
                         ["/usr/bin/dpkg", "--compare-versions", "2.8.1", "ge", "2.5.0"])
        self.assertEqual(run.call_args_list[2].args[0][:3], ["/usr/bin/apt-get", "install", "-y"])
        self.assertEqual(run.call_args_list[2].kwargs["env"]["QUICK_TUNNEL_PACKAGE_CUTOVER"], "1")
        self.assertEqual(run.call_args_list[3].args[0][-4:],
                         ["--", "/usr/bin/cloudflared-quick-tunnelctl", "start", "--browser"])
