"""Run an isolated real Quick Tunnel gateway for the TTY native-broker browser test."""

import asyncio
import getpass
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import cloudflared_quick_tunnel_gateway as gateway
from cloudflared_quick_tunnel_relay import encode_relay_key, load_identity, publish_network


async def main(directory):
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    user = getpass.getuser()
    identity = load_identity(directory / "identity")
    (directory / "relay-key").write_text(encode_relay_key(identity.token))
    (directory / "ssh-user").write_text(user)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    for name in ("host-key", "client-key"):
        if not (directory / name).exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(directory / name)], check=True)
    known = directory / "known_hosts"
    known.write_text("127.0.0.1 " + (directory / "host-key.pub").read_text())
    config = directory / "sshd_config"
    config.write_text(f"""Port {port}
ListenAddress 127.0.0.1
HostKey {directory}/host-key
AuthorizedKeysFile {directory}/client-key.pub
PidFile {directory}/sshd.pid
AllowUsers {user}
StrictModes no
UsePAM no
PasswordAuthentication no
KbdInteractiveAuthentication no
DisableForwarding yes
PermitUserRC no
ForceCommand /bin/sh -c 'printf "NATIVE_BROKER_SSH_READY\\n"; while IFS= read -r cmd; do printf "SSH_RECEIVED:%s\\n" "$cmd"; done'
""")
    sshd = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(config)],
                            stdout=subprocess.DEVNULL, stderr=(directory / "sshd.log").open("wb"))
    try:
        async with asyncio.timeout(8):
            while True:
                try:
                    connection = await asyncio.open_connection("127.0.0.1", port)
                    connection[1].close()
                    await connection[1].wait_closed()
                    break
                except OSError:
                    if sshd.poll() is not None:
                        raise RuntimeError("Isolated OpenSSH failed. Read sshd.log.")
                    await asyncio.sleep(.05)
        wrapper = directory / "ssh"
        wrapper.write_text(f"#!/bin/sh\nexec {shlex.quote(shutil.which('ssh'))} -p {port} -o HostKeyAlias=127.0.0.1 \"$@\"\n")
        wrapper.chmod(0o700)
        home = directory / "home"
        (home / ".config/pointblank-tty").mkdir(parents=True, exist_ok=True)
        registry = directory / "registry.json"
        if registry.exists():
            signaling = json.loads(registry.read_text())
        else:
            signaling = {"legacyRelay": False, "routes": json.loads((directory / "routes.json").read_text())}
            discovery = directory / "directory.json"
            if discovery.exists():
                signaling["directory"] = json.loads(discovery.read_text())
        (home / ".config/pointblank-tty/signaling.json").write_text(json.dumps(signaling))
        with patch.object(gateway, "SSH", str(wrapper)), patch.object(gateway, "QTTY", "/dev/null"), \
                patch.object(gateway, "stage_host_keys", return_value=known), \
                patch.object(gateway, "stage_identity", return_value=directory / "client-key"), \
                patch.object(Path, "home", return_value=home):
            await gateway.run_gateway(identity.token, directory, None, publish=lambda port: publish_network(
                port, identity, on_ready=lambda: (directory / "gateway-ready").touch()))
    finally:
        sshd.terminate()
        sshd.wait(timeout=5)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        asyncio.run(main(Path(sys.argv[1]).resolve()))
    except asyncio.CancelledError:
        pass
