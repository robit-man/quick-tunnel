#!/usr/bin/env python3
"""Add compatibility asset names and write a complete release manifest."""

import argparse
import hashlib
import shutil
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=Path("release"))
    directory = parser.parse_args().directory

    linux = [
        f"quick-tunnel-{prefix}{arch}.deb"
        for arch in ("amd64", "arm64")
        for prefix in ("", "linux-", "tray-linux-")
    ]
    mac = [f"quick-tunnel-macos-{arch}.{format}"
           for arch in ("amd64", "arm64") for format in ("pkg", "dmg")]
    windows = ["quick-tunnel-windows-amd64.exe"]
    names = linux + mac + windows
    for name in names:
        path = directory / name
        if not path.is_file() or not path.stat().st_size:
            parser.error(f"missing or empty installer: {path}")

    for name in mac + windows:
        if name.endswith((".dmg", ".exe")):
            alias = name.replace("quick-tunnel-", "quick-tunnel-tray-", 1)
            shutil.copyfile(directory / name, directory / alias)
            names.append(alias)

    with (directory / "SHA256SUMS.tmp").open("w", encoding="ascii", newline="\n") as sums:
        for name in sorted(names):
            with (directory / name).open("rb") as installer:
                digest = hashlib.file_digest(installer, "sha256").hexdigest()
            sums.write(f"{digest}  {name}\n")
    (directory / "SHA256SUMS.tmp").replace(directory / "SHA256SUMS")


if __name__ == "__main__":
    main()
