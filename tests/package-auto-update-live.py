#!/usr/bin/env python3
"""Rehearse the installed Debian updater inside an isolated test container."""

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pwd
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory


def updater():
    path = "/usr/libexec/cloudflared-quick-tunnel-update"
    loader = importlib.machinery.SourceFileLoader("installed_quick_tunnel_update", path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def main():
    if not Path("/.dockerenv").exists() or os.geteuid() != 0:
        raise SystemExit("Run this package fixture as root inside its disposable Docker container.")
    candidate, version, user = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    baseline = sys.argv[4] if len(sys.argv) > 4 else "2.12.24"
    user_info = pwd.getpwnam(user)
    with candidate.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    name = "quick-tunnel-amd64.deb"
    release = json.dumps({"tag_name": f"v{version}", "assets": [
        {"name": name, "size": candidate.stat().st_size, "digest": f"sha256:{digest}"}
    ]}).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/releases/latest":
                self.send_response(200)
                self.send_header("Content-Length", str(len(release)))
                self.end_headers()
                self.wfile.write(release)
            elif self.path == f"/download/v{version}/{name}":
                self.send_response(200)
                self.send_header("Content-Length", str(candidate.stat().st_size))
                self.end_headers()
                with candidate.open("rb") as file:
                    shutil.copyfileobj(file, self.wfile)
            else:
                self.send_error(404)

    with TemporaryDirectory(prefix="qt-update-") as directory, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        work = Path(directory)
        os.chown(work, user_info.pw_uid, user_info.pw_gid)
        runtime = work / "codex"
        shutil.copyfile("/usr/bin/sleep", runtime)
        runtime.chmod(0o700)
        os.chown(runtime, user_info.pw_uid, user_info.pw_gid)
        shell = work / "fixture-shell"
        shell.write_text('#!/bin/sh\nexec "$(dirname "$0")/codex" 120\n')
        shell.chmod(0o700)
        os.chown(shell, user_info.pw_uid, user_info.pw_gid)
        qtty = ["/usr/sbin/runuser", "-u", user, "--", "/usr/bin/env",
                f"QTTY_DIR={work / 'holder'}", f"SHELL={shell}", f"XDG_STATE_HOME={work / 'state'}",
                "/usr/bin/qtty"]
        detached = subprocess.run([*qtty, "new", "survivor"], cwd=work, input=b"\x1d",
                                  capture_output=True, check=True, timeout=6)
        assert b"detached from survivor" in detached.stdout
        endpoint = f"http://127.0.0.1:{server.server_port}"
        update = updater()
        update.RELEASE_URL = endpoint + "/releases/latest"
        update.ASSET_URL = endpoint + "/download"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            installed, architecture, available = update.available_package()
            assert installed == baseline and architecture == "amd64" and available[0] == version
            update.install_package_automatically()
            installed, _, available = update.available_package()
            assert installed == version and available is None
            sys.path.insert(0, "/usr/libexec")
            import cloudflared_quick_tunnel_gateway as gateway

            assert gateway.agent_inventory_supported()
            result = subprocess.run([*qtty, "ls"], capture_output=True, check=True, timeout=6)
            assert b"survivor" in result.stdout
            for _ in range(10):
                inventory = subprocess.run([*qtty, "agents", "list", "--json"],
                                           capture_output=True, check=True, timeout=6)
                rows = json.loads(inventory.stdout)["result"]["sessions"]
                if any(row["runtimeId"] == "codex" and row.get("cwd") == str(work) for row in rows):
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("The surviving process did not appear after the package update")
        finally:
            subprocess.run([*qtty, "kill", "survivor"], capture_output=True, check=False, timeout=6)
            server.shutdown()
    print("PASS installed native updater upgraded the verified package and retained the running QTTY agent")


if __name__ == "__main__":
    main()
