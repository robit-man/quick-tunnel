import tempfile
import unittest
from pathlib import Path

from test_core import ROOT, load_module


migration = load_module("package_cutover", ROOT / "packaging/debian-migrate-source.py")


class SourceMigrationTests(unittest.TestCase):
    def test_source_cutover_preserves_identity_settings_and_masks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def file(name, content):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                return path

            daemon = file("usr/local/libexec/cloudflared-quick-tunnel-daemon", b"previous broker")
            service = file("etc/systemd/system/" + migration.SERVICE, b"previous unit")
            canonical = file("usr/lib/systemd/system/" + migration.SERVICE, b"packaged unit")
            link = root / "etc/systemd/system/multi-user.target.wants" / migration.SERVICE
            link.parent.mkdir()
            link.symlink_to("../" + migration.SERVICE)
            mask = service.with_name(migration.TIMER)
            mask.symlink_to("/dev/null")
            identity = file("var/lib/cloudflared-quick-tunnel/relay-1000", b"existing Relay identity")
            identity.parent.chmod(0o700)
            settings = file("var/lib/cloudflared-quick-tunnel/relay-settings-1000", b"existing Relay settings")
            paths = ["/" + str(path.relative_to(root)) for path in (daemon, service, mask)]

            for _ in range(2):
                self.assertTrue(migration.migrate(root, paths))
                self.assertFalse(daemon.exists())
                self.assertEqual(link.readlink(), Path("/") / canonical.relative_to(root))
                self.assertEqual(mask.readlink(), Path("/dev/null"))
                self.assertEqual(identity.read_bytes(), b"existing Relay identity")
                self.assertEqual(settings.read_bytes(), b"existing Relay settings")
                backup = identity.parent / "source-install-backup"
                self.assertEqual((backup / daemon.relative_to(root)).read_bytes(), b"previous broker")
                self.assertEqual((backup / service.relative_to(root)).read_bytes(), b"previous unit")
