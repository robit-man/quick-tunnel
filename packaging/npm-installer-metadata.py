#!/usr/bin/env python3
"""Generate npm installer metadata from an authenticated native release download."""

import argparse
import hashlib
import json
import re
from pathlib import Path


CANONICAL = (
    "quick-tunnel-amd64.deb",
    "quick-tunnel-arm64.deb",
    "quick-tunnel-macos-amd64.pkg",
    "quick-tunnel-macos-arm64.pkg",
    "quick-tunnel-windows-amd64.exe",
)
MANIFEST_LINE = re.compile(r"([a-f0-9]{64})  (quick-tunnel-[a-z0-9-]+\.(?:deb|pkg|dmg|exe))")


def metadata(directory: Path) -> dict:
    manifest = directory / "SHA256SUMS"
    if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 16_384:
        raise ValueError("Missing or invalid release SHA256SUMS")
    expected = {}
    for line in manifest.read_text(encoding="ascii").splitlines():
        match = MANIFEST_LINE.fullmatch(line)
        if not match or match[2] in expected:
            raise ValueError("Invalid or duplicate entry in release SHA256SUMS")
        expected[match[2]] = match[1]

    missing = sorted(set(CANONICAL) - expected.keys())
    if missing:
        raise ValueError("Release SHA256SUMS is missing " + ", ".join(missing))

    verified = {}
    for name, digest in expected.items():
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing or invalid release asset {name}")
        with path.open("rb") as file:
            size = file.seek(0, 2)
            file.seek(0)
            actual = hashlib.file_digest(file, "sha256").hexdigest()
        if not size or actual != digest:
            raise ValueError(f"Release asset failed SHA-256 verification: {name}")
        verified[name] = {"size": size, "sha256": actual}
    return {name: verified[name] for name in CANONICAL}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="download directory containing the release assets and SHA256SUMS")
    parser.add_argument("--check", type=Path, metavar="FILE", help="compare with an existing npm/installers.json")
    args = parser.parse_args()
    try:
        expected = metadata(args.directory)
        if args.check is not None:
            actual = json.loads(args.check.read_text(encoding="utf-8"))
            if actual != expected or set(actual) != set(CANONICAL):
                raise ValueError("npm installer metadata does not match the verified release assets")
        else:
            print(json.dumps(expected, indent=2))
    except (OSError, ValueError, UnicodeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
