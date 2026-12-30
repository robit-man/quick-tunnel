#!/usr/bin/env python3
"""Exercise inventory over real loopback SSH and Noise using disposable test keys."""

from __future__ import annotations

import asyncio
import json
import os
import pwd
import secrets
import shutil
import socket
import subprocess
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

from websockets.legacy.client import connect

from test_gateway import gateway, reference_initiator, NoiseClient


async def main():
    if os.getuid() == 0:
        raise SystemExit("Run the loopback fixture as an ordinary account.")
    if not Path("/run/sshd").is_dir():
        raise SystemExit("The test requires an OpenSSH server with /run/sshd available.")
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        async with AsyncExitStack() as cleanup:
            key = work / "client"
            host = work / "host"
            for path in (key, host):
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path],
                               check=True, capture_output=True, timeout=5)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            known_hosts = work / "known_hosts"
            known_hosts.write_text(f"[127.0.0.1]:{port} " + host.with_suffix(".pub").read_text())
            user = pwd.getpwuid(os.getuid()).pw_name
            config = work / "sshd_config"
            config.write_text(
                f"Port {port}\nListenAddress 127.0.0.1\nHostKey {host}\nPidFile {work / 'sshd.pid'}\n"
                f"AuthorizedKeysFile {key.with_suffix('.pub')}\nStrictModes no\n"
                "UsePAM no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n"
                f"AuthenticationMethods publickey\nAllowUsers {user}\nDisableForwarding yes\n"
                f"SetEnv QTTY_DIR={work / 'holder'} XDG_CONFIG_HOME={work / 'config'} XDG_STATE_HOME={work / 'state'}\n"
            )
            sshd_path = shutil.which("sshd") or "/usr/sbin/sshd"
            sshd = await asyncio.create_subprocess_exec(sshd_path, "-D", "-f", config,
                                                       stdout=asyncio.subprocess.DEVNULL,
                                                       stderr=asyncio.subprocess.DEVNULL)
            async def stop_process(process):
                if process.returncode is None:
                    process.terminate()
                await process.wait()
            cleanup.push_async_callback(stop_process, sshd)

            for _ in range(60):
                if sshd.returncode is not None:
                    raise RuntimeError("The disposable loopback sshd failed to start.")
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.close()
                    await writer.wait_closed()
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            else:
                raise TimeoutError("The disposable loopback sshd did not start.")

            qtty = Path(__file__).resolve().parents[1] / "src/cloudflared_quick_tunnel_qtty.py"
            scanner = work / "qtty"
            scanner.symlink_to(qtty)
            runtime = work / "codex"
            shutil.copyfile("/usr/bin/sleep", runtime)
            runtime.chmod(0o700)
            shell = work / "fixture-shell"
            shell.write_text('#!/bin/sh\nexec "$(dirname "$0")/codex" 30\n')
            shell.chmod(0o700)
            env = dict(os.environ, QTTY_DIR=str(work / "holder"), SHELL=str(shell))
            held = await asyncio.create_subprocess_exec(scanner, "new", "inventory-fixture", cwd=work, env=env,
                                                       stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                       stderr=asyncio.subprocess.DEVNULL)
            cleanup.push_async_callback(stop_process, held)
            try:
                await asyncio.wait_for(held.stdout.readuntil(b"\x07"), 4)
                held.stdin.write(b"\x1d")
                await held.stdin.drain()
                assert await asyncio.wait_for(held.wait(), 4) == 0
            finally:
                async def kill_session():
                    process = await asyncio.create_subprocess_exec(scanner, "kill", "inventory-fixture", env=env,
                                                                   stdout=asyncio.subprocess.DEVNULL,
                                                                   stderr=asyncio.subprocess.DEVNULL)
                    await process.wait()
                cleanup.push_async_callback(kill_session)

            token = secrets.token_urlsafe(32)
            listen_port = asyncio.get_running_loop().create_future()
            start_ssh = gateway.start_ssh
            def use_fixture_ssh(args, cols, rows, **kwargs):
                return start_ssh([args[0], "-p", str(port), *args[1:]], cols, rows, **kwargs)

            for name, value in (("stage_identity", key), ("stage_host_keys", known_hosts), ("askpass_path", None)):
                cleanup.enter_context(patch.object(gateway, name, return_value=value))
            cleanup.enter_context(patch.object(gateway, "QTTY", str(scanner)))
            cleanup.enter_context(patch.object(gateway, "start_ssh", side_effect=use_fixture_ssh))
            cleanup.enter_context(patch.object(gateway, "print", create=True, side_effect=lambda value, **_: listen_port.set_result(value)))
            server = asyncio.create_task(gateway.run_gateway(token, work, None))
            async def stop_gateway():
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)
            cleanup.push_async_callback(stop_gateway)
            ws = f"ws://127.0.0.1:{await asyncio.wait_for(listen_port, 3)}/ws/v2"

            async def secure():
                wire = await cleanup.enter_async_context(connect(ws))
                noise = reference_initiator(token)
                await wire.send(noise.write_message())
                assert noise.read_message(await wire.recv()) == b""
                return NoiseClient(wire, noise)

            terminal = await secure()
            await terminal.send(json.dumps({
                "type": "hello", "v": 1, "user": user,
                "cols": 80, "rows": 25, "resume": True, "agent_control_v1": True, "attach": "inventory-fixture",
            }))
            ready = json.loads(await asyncio.wait_for(terminal.recv(), 5))
            assert ready.get("agent_control_v1") is True
            master = work / f"cm-{ready['session']}"
            for _ in range(60):
                if master.is_socket():
                    break
                await asyncio.sleep(0.05)
            else:
                raise TimeoutError("The terminal never authenticated to the test SSH server.")

            agent_channel = await secure()
            request = {
                "type": "agent-control", "v": 1, "session": ready["session"], "resume": ready["resume"],
                "requestId": secrets.token_hex(16), "method": "agent.inventory.get",
            }
            await agent_channel.send(json.dumps(request))
            reply = json.loads(await asyncio.wait_for(agent_channel.recv(), 5))
            assert reply.get("ok") is True, reply.get("error")
            assert set(reply["result"]) == {"observedAt", "partial", "runtimes", "sessions"}
            assert (work / "state/quick-tunnel/agents/inventory.sqlite3").is_file()
            candidates = [row for row in reply["result"]["sessions"] if row.get("qtty") == "inventory-fixture"]
            assert len(candidates) == 1
            assert candidates[0]["runtimeId"] == "codex" and candidates[0]["cwd"] == str(work.resolve())

            await terminal.send('{"type":"ping"}')
            while not isinstance(frame := await asyncio.wait_for(terminal.recv(), 3), str):
                pass
            assert json.loads(frame)["type"] == "pong"

            if os.environ.get("TTY_PLAYWRIGHT"):
                script = Path(__file__).with_name("browser-agent-inventory-live.mjs")
                browser = await asyncio.create_subprocess_exec("node", str(script), stdin=asyncio.subprocess.PIPE)
                payload = json.dumps({"url": ws, "token": token, "user": user, "cwd": str(work.resolve())}).encode()
                try:
                    await asyncio.wait_for(browser.communicate(payload), 55)
                    assert browser.returncode == 0, "Browser inventory fixture failed"
                finally:
                    await stop_process(browser)
    print("PASS real OpenSSH/Noise agent inventory and terminal heartbeat")


if __name__ == "__main__":
    asyncio.run(main())
