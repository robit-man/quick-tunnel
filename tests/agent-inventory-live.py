#!/usr/bin/env python3
"""Exercise inventory over loopback SSH and Noise with disposable test keys.

TTY_REAL_CODEX_FIXTURE=1 adds an isolated Codex CLI session for the browser model picker.
TTY_REAL_CODEX_PROMPT_FIXTURE=1 exercises Chat Enter against isolated Codex sessions
in QTTY and tmux, using a local fake model provider to verify actual turn delivery.
TTY_AGENT_RELOAD_FIXTURE=1 checks repeated drops and same-tab Chat restoration.
Set TTY_AGENT_RELOAD_PROVIDER=tmux to exercise a session outside QTTY.
TTY_REAL_PI_PROMPT_FIXTURE=1 runs the same prompt checks against isolated Pi sessions.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pwd
import secrets
import shlex
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

from websockets.exceptions import ConnectionClosed
from websockets.legacy.client import connect

from codex_prompt_fixture import prompt_provider
from test_gateway import gateway, reference_initiator, NoiseClient


async def main():
    if os.getuid() == 0:
        raise SystemExit("Run the loopback fixture as an ordinary account.")
    if not Path("/run/sshd").is_dir():
        raise SystemExit("The test requires an OpenSSH server with /run/sshd available.")
    pi_fixture = os.environ.get("TTY_REAL_PI_PROMPT_FIXTURE") == "1"
    reload_fixture = os.environ.get("TTY_AGENT_RELOAD_FIXTURE") == "1"
    reload_provider = os.environ.get("TTY_AGENT_RELOAD_PROVIDER", "qtty")
    if reload_fixture and reload_provider not in {"qtty", "tmux"}:
        raise SystemExit("TTY_AGENT_RELOAD_PROVIDER must be qtty or tmux.")
    prompt_fixture = reload_fixture or pi_fixture or os.environ.get("TTY_REAL_CODEX_PROMPT_FIXTURE") == "1"
    workspace = bool(os.environ.get("TTY_LOCAL_PAGE") or os.environ.get("TTY_AGENT_WORKSPACE_SMOKE"))
    if prompt_fixture and (not workspace or not os.environ.get("TTY_PLAYWRIGHT")):
        raise SystemExit("The real prompt fixture requires TTY_PLAYWRIGHT and TTY_LOCAL_PAGE or TTY_AGENT_WORKSPACE_SMOKE.")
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
            project = work / "project with spaces"
            project.mkdir()
            screen_dir = work / "screen"
            screen_dir.mkdir(mode=0o700)
            agent = work / "claude"
            agent.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = --help ]; then printf "Options:\\n  --model <name>  Model name\\n"; exit; fi\n'
                'printf "%s\\n" "$$" > .fixture-pid\n'
                'printf "Assistant: active in %s with %s %s\\n" "$PWD" "$1" "$2"\n'
                'while IFS= read -r prompt; do\n'
                '  case "$prompt" in :size-before|:size-after) stty size > ".${prompt#*:}";; esac\n'
                '  printf "%s\\n" "$prompt" >> .received-prompts\n'
                '  printf "Assistant: received %s\\n" "$prompt"\n'
                'done\n'
            )
            agent.chmod(0o700)
            config = work / "sshd_config"
            config.write_text(
                f"Port {port}\nListenAddress 127.0.0.1\nHostKey {host}\nPidFile {work / 'sshd.pid'}\n"
                f"AuthorizedKeysFile {key.with_suffix('.pub')}\nStrictModes no\n"
                "UsePAM no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n"
                f"Subsystem sftp internal-sftp -d {work}\n"
                f"AuthenticationMethods publickey\nAllowUsers {user}\nDisableForwarding yes\n"
                f"SetEnv QTTY_DIR={work / 'holder'} XDG_CONFIG_HOME={work / 'config'} XDG_STATE_HOME={work / 'state'} "
                f"TMUX_TMPDIR={work} SCREENDIR={screen_dir} "
                f"PATH={work}:/usr/local/bin:/usr/bin:/bin\n"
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
            shell.write_text('#!/bin/sh\nexec "$(dirname "$0")/codex" 90\n')
            shell.chmod(0o700)
            env = dict(os.environ, QTTY_DIR=str(work / "holder"), SHELL=str(shell))
            async def cleanup_holder():
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-c",
                    'from cloudflared_quick_tunnel_qtty import ask, sessions\n'
                    'for item in sessions(): ask({"op": "kill", "name": item["name"]}, start=False)\n',
                    env={**env, "PYTHONPATH": str(qtty.parent)},
                    stdout=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
            cleanup.push_async_callback(cleanup_holder)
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
                await stop_process(held)

            model_project = None
            prompt_projects = None
            if prompt_fixture or os.environ.get("TTY_REAL_CODEX_FIXTURE") == "1":
                runtime = "pi" if pi_fixture else "codex"
                executable = shutil.which(runtime)
                if executable is None:
                    raise RuntimeError(f"The real {runtime} fixture requires its CLI.")
                prompt_log = work / "submitted-prompts.jsonl"
                provider = prompt_provider(prompt_log, cleanup) if prompt_fixture else None
                ready_text = b"gpt-5.2" if pi_fixture else b"Ask Codex to do anything"

                def prepare_pi(name):
                    folder = work / name
                    folder.mkdir()
                    state = work / (name + "-pi")
                    state.mkdir(mode=0o700)
                    node = shutil.which("node")
                    if node is None:
                        raise RuntimeError("The real Pi fixture requires Node.js.")
                    (state / "models.json").write_text(json.dumps({"providers": {"tty-fixture": {
                        "baseUrl": provider, "api": "openai-responses", "apiKey": "fixture-key",
                        "models": [{"id": "gpt-5.2"}],
                    }}}))
                    pi_env = {
                        "PATH": str(Path(node).parent) + os.pathsep + os.defpath, "HOME": str(work),
                        "PI_CODING_AGENT_DIR": str(state), "TERM": "xterm-256color", "LANG": "C.UTF-8",
                    }
                    shell = work / (name + "-shell")
                    shell.write_text("#!/bin/sh\nexec " + shlex.join([
                        "env", "-i", *(f"{key}={value}" for key, value in pi_env.items()), executable,
                        "--offline", "--no-session", "--no-tools", "--no-extensions", "--no-skills",
                        "--no-approve", "--no-context-files", "--no-prompt-templates", "--provider", "tty-fixture",
                        "--model", "gpt-5.2",
                    ]) + "\n")
                    shell.chmod(0o700)
                    return folder, shell

                def codex_fixture(name):
                    folder = work / name
                    folder.mkdir()
                    codex_home = work / (name + "-home")
                    codex_home.mkdir(mode=0o700)
                    codex_runtime = work / (name + "-runtime")
                    codex_runtime.mkdir(mode=0o700)
                    config = 'cli_auth_credentials_store = "file"\n'
                    if provider:
                        config += ('model_provider = "loopback"\nmodel = "gpt-5.2"\n'
                                   '[model_providers.loopback]\nname = "TTY fixture"\n'
                                   f'base_url = "{provider}"\nwire_api = "responses"\nsupports_websockets = false\n')
                    (codex_home / "config.toml").write_text(
                        config + '[features]\ndaemon_auto_start = false\ndaemon_updates = false\n'
                        f'[projects.{json.dumps(str(folder))}]\ntrust_level = "trusted"\n'
                    )
                    codex_env = {
                        "PATH": os.defpath, "HOME": str(work), "CODEX_HOME": str(codex_home),
                        "XDG_RUNTIME_DIR": str(codex_runtime), "TERM": "xterm-256color", "LANG": "C.UTF-8",
                        "OPENAI_BASE_URL": provider or "http://127.0.0.1:9/v1",
                    }
                    login = subprocess.run([executable, "login", "--with-api-key"], input=b"fixture-key\n",
                                           env=codex_env, capture_output=True, timeout=10)
                    assert login.returncode == 0, login.stderr.decode(errors="replace")
                    codex_shell = work / (name + "-shell")
                    codex_shell.write_text("#!/bin/sh\nexec " + shlex.join([
                        "env", "-i", *(f"{key}={value}" for key, value in codex_env.items()),
                        executable, "--sandbox", "read-only", "-a", "never", "--no-alt-screen",
                    ]) + "\n")
                    codex_shell.chmod(0o700)
                    return folder, codex_shell

                prepare_runtime = prepare_pi if pi_fixture else codex_fixture
                model_project, runtime_shell = prepare_runtime("model-picker-project")
                model_terminal = await asyncio.create_subprocess_exec(
                    scanner, "new", "model-fixture", cwd=model_project,
                    env={**env, "SHELL": str(runtime_shell)},
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    async with asyncio.timeout(14):
                        await model_terminal.stdout.readuntil(ready_text)
                        model_terminal.stdin.write(b"\x1d")
                        await model_terminal.stdin.drain()
                        assert await model_terminal.wait() == 0
                finally:
                    await stop_process(model_terminal)
                if prompt_fixture:
                    tmux = shutil.which("tmux")
                    if not tmux:
                        raise RuntimeError("The real prompt fixture requires tmux.")
                    tmux_project, tmux_shell = prepare_runtime("tmux-prompt-project")
                    sockdir = work / f"tmux-{os.getuid()}"
                    sockdir.mkdir(mode=0o700)
                    client = [tmux, "-f", os.devnull, "-S", str(sockdir / "prompt")]
                    subprocess.run([*client, "new-session", "-d", "-x", "88", "-y", "37", "-s", "agent-prompt",
                                    "-c", str(tmux_project), str(tmux_shell)], check=True)
                    cleanup.callback(subprocess.run, [*client, "kill-server"], capture_output=True, timeout=3)
                    async with asyncio.timeout(14):
                        while ready_text not in subprocess.check_output([*client, "capture-pane", "-p"]):
                            await asyncio.sleep(.1)
                    prompt_projects = {"qtty": str(model_project), "tmux": str(tmux_project), "log": str(prompt_log),
                                       "runtime": "Pi" if pi_fixture else "Codex"}

            token = secrets.token_urlsafe(32)
            listen_port = asyncio.get_running_loop().create_future()
            start_ssh = gateway.start_ssh
            launches = work / "terminal-launches.jsonl"
            if reload_fixture:
                launches.touch()

            def use_fixture_ssh(args, cols, rows, **kwargs):
                if reload_fixture:
                    command = shlex.split(args[-1])
                    if command[:3] == [str(scanner), "agents", "workspace"]:
                        kind = "agent"
                    elif str(scanner) in args and args[args.index(str(scanner)) + 1:][:1] == ["login"]:
                        kind = "login"
                    else:
                        kind = "other"
                    with launches.open("a", encoding="utf-8") as output:
                        output.write(json.dumps(kind) + "\n")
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
                "cols": 80, "rows": 25, "resume": True, "agent_control_v1": True, "agent_workspace_v1": True,
                "attach": "inventory-fixture",
            }))
            ready = json.loads(await asyncio.wait_for(terminal.recv(), 5))
            assert ready.get("agent_control_v1") is True
            assert ready.get("agent_workspace_v1") is True
            assert ready.get("agent_capture_v1") is True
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

            flags_channel = await secure()
            await flags_channel.send(json.dumps(request | {
                "requestId": secrets.token_hex(16), "method": "agent.launch.options", "runtimeId": "claude-code"
            }))
            flags = json.loads(await asyncio.wait_for(flags_channel.recv(), 6))
            assert flags["result"]["help"] == "Options:\n  --model <name>  Model name\n", flags

            async def fork_agent(selection):
                pane = await secure()
                await pane.send(json.dumps({
                    "type": "fork", "v": 1, "session": ready["session"], "resume": ready["resume"],
                    "cols": 80, "rows": 25, "agent_control_v1": True, "agent_workspace_v1": True, "agent": selection,
                }))
                response = json.loads(await asyncio.wait_for(pane.recv(), 5))
                assert response.get("agent_workspace_v1") is True, response
                return pane

            async def collect(pane, expected):
                output = bytearray()
                try:
                    async with asyncio.timeout(6):
                        while expected not in output:
                            data = await pane.recv()
                            if isinstance(data, str):
                                assert json.loads(data)["type"] != "exit", output.decode(errors="replace")
                            else:
                                output.extend(data)
                except (TimeoutError, ConnectionClosed) as error:
                    raise AssertionError(f"Missing {expected!r} in terminal output {bytes(output)[-1500:]!r}") from error
                return bytes(output)

            busy = await fork_agent({"id": candidates[0]["id"]})
            await collect(busy, b"This QTTY session already has an attached terminal.")
            fresh = await fork_agent({
                "runtimeId": "claude-code", "folder": base64.urlsafe_b64encode(os.fsencode(project)).decode(),
                "argv": ["--model", "fixture model"],
            })
            output = await collect(fresh, f"Assistant: active in {project} with --model fixture model".encode())
            assert b"\x1b]5379;qtty;agent-" in output
            await fresh.send(b"reply from the same terminal\r")
            await collect(fresh, b"Assistant: received reply from the same terminal")

            capture_dirs = {}
            tmux = shutil.which("tmux")
            if tmux and not prompt_fixture:
                sockdir = work / f"tmux-{os.getuid()}"
                sockdir.mkdir(mode=0o700)
                client = [tmux, "-f", os.devnull, "-S", str(sockdir / "fixture")]
                capture_dirs["tmux"] = work / "tmux terminal"
                capture_dirs["tmux"].mkdir()
                subprocess.run([*client, "new-session", "-d", "-s", "agent-capture", "/usr/bin/sleep 90"], check=True)
                cleanup.callback(subprocess.run, [*client, "kill-server"], capture_output=True, timeout=3)
                active = subprocess.check_output([*client, "display-message", "-p", "#{pane_id}"])
                subprocess.run([*client, "split-window", "-d", "-c", str(capture_dirs["tmux"]),
                                shlex.join([str(agent), "--model", "tmux fixture"])], check=True)
            screen = shutil.which("screen")
            if screen:
                capture_dirs["screen"] = work / "screen terminal"
                capture_dirs["screen"].mkdir()
                screen_env = {**os.environ, "SCREENDIR": str(screen_dir)}
                screen_env.pop("STY", None)
                subprocess.run([screen, "-c", os.devnull, "-dmS", "agent-capture", str(agent), "--model", "screen fixture"],
                               env=screen_env, cwd=capture_dirs["screen"], check=True)
                cleanup.callback(subprocess.run, [screen, "-S", "agent-capture", "-X", "quit"],
                                 env=screen_env, capture_output=True, timeout=3)
            if os.environ.get("TTY_GNOME_FIXTURE") == "1":
                folder = capture_dirs["gnome-x11"] = work / "gnome terminal"
                folder.mkdir()
                executable = shutil.which("gnome-terminal")
                if executable is None:
                    raise RuntimeError("The requested GNOME Terminal fixture needs gnome-terminal")
                fixture_env = {key: value for key, value in os.environ.items() if key != "GNOME_TERMINAL_SCREEN"}
                command = [executable, "--window", "--wait", f"--working-directory={folder}", "--",
                           str(agent), "--model", "gnome-x11 fixture"]
                with (work / "gnome-window.stderr").open("wb") as log:
                    window = await asyncio.create_subprocess_exec(*command, env=fixture_env,
                                                                  stdout=asyncio.subprocess.DEVNULL, stderr=log)
                cleanup.push_async_callback(stop_process, window)
                child_file = folder / ".fixture-pid"

                def close_fixture():
                    try:
                        pid = int(child_file.read_text())
                        if os.readlink(f"/proc/{pid}/cwd") == str(folder):
                            os.kill(pid, signal.SIGTERM)
                    except (OSError, ValueError):
                        pass

                cleanup.callback(close_fixture)
                for _ in range(60):
                    if child_file.is_file() and child_file.stat().st_size:
                        break
                    await asyncio.sleep(.05)
                else:
                    raise TimeoutError("The disposable GNOME Terminal did not launch its agent: "
                                       + (work / "gnome-window.stderr").read_text().strip())

            if capture_dirs:
                capture_channel = await secure()
                await capture_channel.send(json.dumps(request | {
                    "requestId": secrets.token_hex(16), "method": "agent.capture.inventory.v2",
                }))
                report = json.loads(await asyncio.wait_for(capture_channel.recv(), 5))
                for provider, folder in capture_dirs.items():
                    matches = [item for item in report["result"]["sessions"] if item.get("cwd") == str(folder)]
                    assert len(matches) == 1, (
                        f"Expected exactly one {provider} fixture, found {len(matches)} "
                        f"(partial inventory: {report['result']['partial']})"
                    )
                    assert matches[0].get("tmux") if provider == "tmux" else matches[0].get("terminalSource") == provider
                    captured = await fork_agent({"id": matches[0]["id"]})
                    await collect(captured, f"{provider} fixture".encode())
                    await captured.send(f"reply to {provider}\r".encode())
                    await collect(captured, f"received reply to {provider}".encode())
                    if provider == "gnome-x11":
                        await captured.send('{"type":"bye"}')
                        await captured.wire.wait_closed()
                if "tmux" in capture_dirs:
                    assert subprocess.check_output([*client, "display-message", "-p", "#{pane_id}"]) == active

            if os.environ.get("TTY_PLAYWRIGHT"):
                if workspace:
                    await terminal.send(b"\x1d")
                    await collect(terminal, b"qtty: detached from inventory-fixture")
                script = Path(__file__).with_name("browser-agent-inventory-live.mjs")
                browser = await asyncio.create_subprocess_exec("node", str(script), stdin=asyncio.subprocess.PIPE)
                payload = json.dumps({"url": ws, "token": token, "user": user, "cwd": str(work.resolve()),
                                      "project": str(project), "workspace": workspace,
                                      "modelProject": str(model_project) if model_project else None,
                                      "promptProjects": prompt_projects,
                                      "reload": {"provider": reload_provider, "launchLog": str(launches)}
                                      if reload_fixture else None,
                                      "capture": {provider: str(path) for provider, path in capture_dirs.items()}}).encode()
                try:
                    await asyncio.wait_for(browser.communicate(payload), 55)
                    assert browser.returncode == 0, "Browser inventory fixture failed"
                finally:
                    await stop_process(browser)
    print("PASS real OpenSSH/Noise agent inventory, terminal attachment, launch options, and interactive launch")


if __name__ == "__main__":
    asyncio.run(main())
