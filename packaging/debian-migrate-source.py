"""Retire files from setup.sh without touching the broker's state."""

import os
import shutil
import stat
import tempfile
from pathlib import Path


SERVICE = "cloudflared-quick-tunnel.service"
TIMER = "cloudflared-quick-tunnel-auto-update.timer"
TRAY = "cloudflared-quick-tunnel-indicator.service"


def update_link(root, link, previous, replacement):
    path = root / link
    if not path.is_symlink():
        return
    destination = Path(os.readlink(path))
    target = destination if destination.is_absolute() else Path("/") / Path(link).parent / destination
    if os.path.normpath(target) != "/" + previous:
        return
    with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
        updated = Path(temporary) / path.name
        updated.symlink_to("/" + replacement)
        updated.replace(path)


def migrate(root, paths):
    state = root / "var/lib/cloudflared-quick-tunnel"
    backup = state / "source-install-backup"
    daemon = root / "usr/local/libexec/cloudflared-quick-tunnel-daemon"
    if not backup.is_dir() and not daemon.is_file():
        return False
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("Quick Tunnel state directory is not owned by the administrator")
    backup.mkdir(mode=0o700, exist_ok=True)
    info = backup.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Quick Tunnel source backup is not private")

    for manager, target, unit in (("system", "multi-user", SERVICE), ("system", "timers", TIMER),
                                  ("user", "graphical-session", TRAY)):
        update_link(root, f"etc/systemd/{manager}/{target}.target.wants/{unit}",
                    f"etc/systemd/{manager}/{unit}", f"usr/lib/systemd/{manager}/{unit}")

    for source in paths:
        path = Path(source).relative_to("/")
        original = root / path
        if original.is_symlink() and path.is_relative_to("etc/systemd") and os.readlink(original) == "/dev/null":
            continue
        peer_directory = path == Path("usr/local/libexec/tty-peer") and original.is_dir()
        if not (original.is_file() or original.is_symlink() or peer_directory):
            continue
        saved = backup / path
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(original, saved)
    return True


if __name__ == "__main__":
    if migrate(Path("/"), Path("/usr/share/quick-tunnel/source-files").read_text().splitlines()):
        print("source")
