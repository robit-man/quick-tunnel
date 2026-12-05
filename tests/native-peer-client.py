"""Exercise wssh's peer routes with an isolated OpenSSH server."""

import asyncio
import json
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloudflared_quick_tunnel_wssh import decode_endpoint, relay_connection


async def main(fixture, url, provider):
    registry = json.loads((fixture / "registry.json").read_text())
    registry["providers"] = [{"type": provider, "urls": [url]}]
    client_home = fixture / "client-home"
    directory = client_home / ".config" / "pointblank-tty"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "signaling.json").write_text(json.dumps(registry))
    psk, address = decode_endpoint((fixture / "relay-key").read_text())
    user = (fixture / "ssh-user").read_text().strip()
    with patch.object(Path, "home", return_value=client_home):
        async with asyncio.timeout(20), relay_connection(psk, address) as terminal:
            await terminal.send(json.dumps({"type": "hello", "v": 1, "user": user, "rows": 24, "cols": 80}))
            ready = json.loads(await terminal.recv())
            assert ready["type"] == "ready", "OpenSSH fixture rejected the session"
            await terminal.send(b"native-peer-terminal\n")
            output = b""
            while b"SSH_RECEIVED:native-peer-terminal" not in output:
                result = await terminal.recv()
                if isinstance(result, bytes):
                    output = (output + result)[-65536:]
                elif json.loads(result).get("type") in ("error", "closed"):
                    raise RuntimeError("OpenSSH fixture closed before returning terminal data")
    print(f"PASS native wssh authenticated Noise and exchanged OpenSSH terminal data over {provider}")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]))
