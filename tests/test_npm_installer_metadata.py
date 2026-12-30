from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_core import ROOT, load_module


SCRIPT = ROOT / "packaging/npm-installer-metadata.py"
metadata = load_module("npm_installer_metadata", SCRIPT)


class InstallerMetadataTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.manifest = self.directory / "SHA256SUMS"
        lines = []
        for name in (*metadata.CANONICAL, "quick-tunnel-linux-amd64.deb"):
            asset = self.directory / name
            asset.write_bytes(name.encode("ascii"))
            digest = hashlib.sha256(asset.read_bytes()).hexdigest()
            lines.append(f"{digest}  {name}")
        self.manifest.write_text("\n".join(lines) + "\n", encoding="ascii")

    def test_generates_only_canonical_metadata_and_verifies_exact_size(self):
        result = metadata.metadata(self.directory)
        self.assertEqual(tuple(result), metadata.CANONICAL)
        tracked = self.directory / "installers.json"
        tracked.write_text(json.dumps(result))
        subprocess.run([sys.executable, SCRIPT, self.directory, "--check", tracked], check=True)
        result[metadata.CANONICAL[0]]["size"] += 1
        tracked.write_text(json.dumps(result))
        check = subprocess.run([sys.executable, SCRIPT, self.directory, "--check", tracked], capture_output=True)
        self.assertNotEqual(check.returncode, 0)
        self.assertIn(b"does not match", check.stderr)

    def test_rejects_changed_bytes_in_an_alias(self):
        alias = self.directory / "quick-tunnel-linux-amd64.deb"
        asset = alias.read_bytes()
        alias.write_bytes(b"x" + asset[1:])
        with self.assertRaisesRegex(ValueError, "failed SHA-256 verification"):
            metadata.metadata(self.directory)

    def test_rejects_missing_or_duplicate_manifest_entries(self):
        lines = self.manifest.read_text().splitlines()
        self.manifest.write_text("\n".join(lines[1:]) + "\n")
        with self.assertRaisesRegex(ValueError, "is missing"):
            metadata.metadata(self.directory)
        self.manifest.write_text("\n".join(lines + lines[:1]) + "\n")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            metadata.metadata(self.directory)

    def test_rejects_symlink_assets(self):
        asset = self.directory / metadata.CANONICAL[0]
        target = self.directory / "other"
        asset.rename(target)
        asset.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "invalid release asset"):
            metadata.metadata(self.directory)
