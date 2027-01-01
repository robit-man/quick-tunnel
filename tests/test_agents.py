from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_core import ROOT, load_module

agents = load_module("cloudflared_quick_tunnel_agents", ROOT / "src/cloudflared_quick_tunnel_agents.py")
agent_terminal = load_module("cloudflared_quick_tunnel_agent_terminal", ROOT / "src/cloudflared_quick_tunnel_agent_terminal.py")
transcript = load_module("cloudflared_quick_tunnel_agent_transcript", ROOT / "src/cloudflared_quick_tunnel_agent_transcript.py")
gnome_terminal = load_module("cloudflared_quick_tunnel_gnome_terminal", ROOT / "src/cloudflared_quick_tunnel_gnome_terminal.py")
PROTOCOL = ROOT / "protocols/agent-control-v1"
FIXTURES = json.loads((PROTOCOL / "fixtures.json").read_text())


class AgentTerminalTests(unittest.TestCase):
    def test_gnome_paste_is_atomic_across_fragmented_terminal_input(self):
        decoder = gnome_terminal.TerminalInput()
        draft = "First line\n\tSecond line\n\nLast line"
        data = "\x1b[200~" + draft + "\x1b[201~\r"
        self.assertEqual([event for char in data for event in decoder.feed(char)], [(draft, True), ("\r", False)])
        self.assertEqual(list(decoder.feed("\x1b")), [])
        self.assertEqual(list(decoder.feed("", idle=True)), [("\x1b", False)])
        with self.assertRaises(ValueError):
            list(decoder.feed("\x1b[200~untrusted\rinput\x1b[201~"))

    def test_opencode_only_projects_the_unique_visible_session(self):
        with tempfile.TemporaryDirectory() as temp:
            reader = transcript.NativeTranscript(Path(temp), "opencode", temp)
            reader.path = Path(temp) / "opencode.db"
            prompt = "Show the changes in the existing working directory"
            answer = "The example is in the second block.\n\n```python\n    print(42)\n```"
            with transcript.closing(transcript.sqlite3.connect(reader.path)) as db:
                db.execute("CREATE TABLE session_v2(id, directory, time_archived, time_updated)")
                db.execute("CREATE TABLE session_message(session_id, seq, type, data)")
                db.executemany("INSERT INTO session_v2 VALUES(?, ?, NULL, ?)", [("one", temp, 10), ("two", temp, 20)])
                for session, reply in [("one", answer), ("two", "Unrelated reply")]:
                    db.execute("INSERT INTO session_message VALUES(?, 1, 'user', ?)",
                               (session, json.dumps({"text": prompt})))
                    db.execute("INSERT INTO session_message VALUES(?, 2, 'assistant', ?)",
                               (session, json.dumps({"content": [{"type": "reasoning", "text": "private"},
                                                                  {"type": "text", "text": reply}]})))
                db.commit()
            self.assertIsNone(reader.read(prompt))
            self.assertEqual(reader.read(prompt + "\n" + answer), [
                {"role": "user", "text": prompt}, {"role": "assistant", "text": answer}])
            self.assertIsNone(reader.read(prompt + "\n" + answer))

    def test_freehand_ignores_harness_and_context_messages(self):
        record = {"items": [
            {"role": "user", "content": "[harness] internal instructions"},
            {"role": "user", "content": "<context>system state</context>\nQuestion"},
            {"role": "tool", "content": "result"},
            {"role": "assistant", "content": [{"type": "reasoning", "text": "private"},
                                                {"type": "text", "text": "Answer\n    code()"}]},
        ]}
        self.assertEqual(list(transcript.freehand_messages(record)), [
            {"role": "user", "text": "Question"}, {"role": "assistant", "text": "Answer\n    code()"}])

    def test_omnius_matches_the_checkpoint_to_the_tui_record_and_live_view(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "environ").write_bytes(b"HOME=" + os.fsencode(root) + b"\0")
            sessions = root / ".omnius" / "chat-sessions"
            sessions.mkdir(parents=True)
            (sessions.parent / "active-conversation.json").write_text(json.dumps({
                "projectRoot": temp, "activeId": "tui-1"}))
            turns = [{"role": "user", "content": "A question about this particular repository"},
                     {"role": "assistant", "content": "A reply with the original **Markdown** preserved"}]
            (sessions / "tui_tui-1.json").write_text(json.dumps({
                "id": "tui:tui-1", "projectRoot": temp, "messages": turns}))
            reader = transcript.NativeTranscript(root, "omnius", temp)
            self.assertIsNone(reader.read("Another agent in the same project"))
            self.assertEqual(reader.read("\n".join(turn["content"] for turn in turns)),
                             [{"role": turn["role"], "text": turn["content"]} for turn in turns])

    def test_pi_finds_the_visible_journal_after_the_writer_closes_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "environ").write_bytes(b"PI_CODING_AGENT_DIR=" + os.fsencode(root) + b"\0")
            (root / "fd").mkdir()
            folder = root / "sessions" / "--home-project--"
            folder.mkdir(parents=True)
            journal = folder / "session.jsonl"
            text = "A long answer with enough text to identify the correct conversation " * 3
            records = [{"type": "session", "cwd": "/home/project"},
                       {"type": "message", "message": {"role": "assistant", "content": text}}]
            journal.write_text("".join(json.dumps(row) + "\n" for row in records))
            reader = transcript.LiveTranscript(root, "pi", "/home/project")
            self.assertIsNone(reader.locate("A different conversation"))
            self.assertEqual(reader.locate(text), journal)

    def test_transcript_uses_message_events_and_preserves_code_and_whitespace(self):
        entries = [
            {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "UserMessage", "content": [{"type": "text", "text": "Explain this"}]}}},
            {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": "private"}},
            {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "AgentMessage", "content": [{"type": "Text", "text": "Answer\n\n    code()"}]}}},
            {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "CommandExecution", "content": [{"type": "Text", "text": "tool result"}]}}},
        ]
        with tempfile.TemporaryFile() as file:
            file.write(b"".join(json.dumps(entry).encode() + b"\n" for entry in entries))
            file.write(b'{"type":')
            self.assertEqual(transcript.read_messages(file, "codex"), [
                {"role": "user", "text": "Explain this"}, {"role": "assistant", "text": "Answer\n\n    code()"}])
            offset = file.tell()
            file.seek(0, os.SEEK_END)
            file.write(b'"event_msg","payload":{"type":"agent_message","message":"Complete"}}\n')
            self.assertEqual(transcript.read_messages(file, "codex", offset), [{"role": "assistant", "text": "Complete"}])
        self.assertEqual(transcript.message({"type": "message", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "internal"}, {"type": "text", "text": "Visible"}]}}, "pi"),
            {"role": "assistant", "text": "Visible"})

    def test_shared_writer_requires_unique_visible_text(self):
        answer = "A detailed response containing several words " + "and a second independent sentence with more content. " * 2
        messages = [{"role": "assistant", "text": answer}]
        self.assertTrue(transcript.matches_view(messages, answer.replace("response", "**response**\n  ")))
        self.assertFalse(transcript.matches_view(messages, "A detailed response containing several words"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            for name in ("one", "two"):
                (path / name).write_text(json.dumps({"type": "event_msg", "payload": {
                    "type": "agent_message", "message": answer}}) + "\n")
            reader = transcript.LiveTranscript(path, "codex", str(path))
            with patch.object(transcript, "journals", return_value=[path / "one", path / "two"]):
                self.assertIsNone(reader.locate(answer))

    def test_tmux_preserves_hidden_input_cursor_on_older_versions(self):
        size = os.terminal_size((80, 24))
        frame = agent_terminal.tmux_frame(b"3 1 0 \nstatus\n   draft\nfooter", size)
        self.assertIn(b"\x1b[?25l", frame)
        self.assertTrue(frame.endswith(b"\x1b[2;4H"))
        self.assertNotIn(b"\x1b[?25h", frame)
        self.assertNotIn(b"\x1b[?2004", frame)

    def test_tmux_reports_paste_only_when_its_version_reports_the_mode(self):
        size = os.terminal_size((80, 24))
        mode_on = agent_terminal.tmux_frame(b"2 1 1 1\nstatus\n  draft", size)
        mode_off = agent_terminal.tmux_frame(b"2 1 1 0\nstatus\n  draft", size)
        self.assertTrue(mode_on.endswith(b"\x1b[?2004h\x1b[2;3H\x1b[?25h"))
        self.assertTrue(mode_off.endswith(b"\x1b[?2004l\x1b[2;3H\x1b[?25h"))

    def test_gnome_reads_changing_modern_and_legacy_titles_in_single_requests(self):
        widget = gnome_terminal.TerminalWidget.__new__(gnome_terminal.TerminalWidget)
        widget.display = SimpleNamespace(intern_atom=lambda name: name)
        widget.X = SimpleNamespace(AnyPropertyType=0)
        window = Mock()
        window.get_full_property.side_effect = ValueError("X11 property shrank between requests")
        window.get_wm_name.side_effect = window.get_full_property.side_effect
        long_title = b"Codex project and current task " * 3
        marker = b"TTY terminal 0123456789abcdefabcdefab"
        window.get_property.side_effect = [
            SimpleNamespace(value=long_title, bytes_after=0), None,
            SimpleNamespace(value=marker, bytes_after=0),
            SimpleNamespace(value=marker, bytes_after=1),
            SimpleNamespace(value=[0], bytes_after=0),
        ]
        self.assertEqual(widget.title(window), long_title.decode())
        self.assertEqual(widget.title(window), marker.decode())
        self.assertIsNone(widget.title(window), "An incomplete title must never match the attachment marker")
        self.assertIsNone(widget.title(window), "An unexpected preferred title type must not fall back")
        self.assertEqual([request.args[:3] for request in window.get_property.call_args_list], [
            ("_NET_WM_NAME", 0, 0), ("_NET_WM_NAME", 0, 0), ("WM_NAME", 0, 0), ("_NET_WM_NAME", 0, 0),
            ("_NET_WM_NAME", 0, 0),
        ])

    def test_gnome_retains_the_notebook_and_tab_for_hidden_terminals(self):
        widget = gnome_terminal.TerminalWidget.__new__(gnome_terminal.TerminalWidget)
        tree = {gnome_terminal.ROOT: ["frame"], "frame": ["notebook"], "notebook": ["visible", "hidden"],
                "visible": ["visible-terminal"], "hidden": ["hidden-terminal"]}
        roles = {"frame": "frame", "notebook": "page tab list", "visible": "page tab", "hidden": "page tab",
                 "visible-terminal": "terminal", "hidden-terminal": "terminal"}
        widget.children = lambda node: tree[node]
        widget.call = lambda node, interface, method: roles[node]
        widget.showing = Mock(return_value=False)
        self.assertCountEqual(widget.terminal_widgets(), [("frame", "hidden-terminal", "notebook", "hidden"),
                                                        ("frame", "visible-terminal", "notebook", "visible")])
        widget.showing.assert_not_called()

    def test_snapshot_size_and_cursor_survive_a_taller_source(self):
        view = os.terminal_size((160, 80))
        source = os.terminal_size((120, 94))
        text = "earlier output\n" * 93 + "› "
        gnome = gnome_terminal.gnome_frame(text, len(text), view, source)
        tmux = agent_terminal.tmux_frame(b"2 93 1 0 120 94\n" + text.encode(), view)
        for frame in (gnome, tmux):
            self.assertTrue(frame.startswith(b"\x1b]5379;snapshot;120;94\x07"))
            self.assertTrue(frame.endswith(b"\x1b[80;3H\x1b[?25h"))
            self.assertIn("\x1b[80;1H› ".encode(), frame)
        full = gnome_terminal.gnome_frame(text, len(text), source, source)
        self.assertTrue(full.endswith(b"\x1b[94;3H\x1b[?25h"))


class AgentProtocolTests(unittest.TestCase):
    def test_fixture_digest(self):
        for line in (PROTOCOL / "SHA256SUMS").read_text().splitlines():
            digest, filename = line.split()
            self.assertEqual(hashlib.sha256((PROTOCOL / filename).read_bytes()).hexdigest(), digest)

    def test_known_request_and_error_projection(self):
        request = FIXTURES["request"]
        self.assertEqual(agents.inventory_request(request), request["requestId"])
        for invalid in FIXTURES["invalidRequestFields"]:
            self.assertIsNone(agents.inventory_request(request | invalid), invalid)
        self.assertEqual(agents.error_reply(request["requestId"], "AUTH_REQUIRED"), FIXTURES["failure"])


@unittest.skipUnless(sys.platform == "linux", "Linux process inventory")
class AgentInventoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.proc = self.directory / "proc"
        boot = self.proc / "sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True)
        boot.write_text("fixture-boot")
        self.bin = self.directory / "bin"
        self.bin.mkdir()

    def process(self, pid, uid, start=100, cwd="/project", executable="/exec/codex", name="codex"):
        path = self.proc / str(pid)
        path.mkdir(exist_ok=True)
        (path / "status").write_text(f"Name:\t{name}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        fields = ["S", "1", "200", "200"] + ["0"] * 15 + [str(start)]
        (path / "stat").write_text(f"{pid} ({name}) " + " ".join(fields))
        for link, target in (("exe", executable), ("cwd", cwd)):
            (path / link).unlink(missing_ok=True)
            (path / link).symlink_to(target)
        return path

    def inventory(self):
        with patch.dict(os.environ, {"PATH": str(self.bin), "HOME": str(self.directory),
                                    "QTTY_DIR": str(self.directory / "absent")}):
            return agents.snapshot(self.proc)

    def test_foreground_wrappers_have_one_interactive_row(self):
        for pid, executable, arguments in [
            (201, "python3.12", ["-I", "-m", "freehand"]),
            (202, "node", ["/bin/omnius"]),
            (203, "node", ["/lib/omnius/dist/index.js"]),
            (204, "node", ["/lib/pi-coding-agent/dist/bundle/cli.js"]),
            (205, "python3", ["-m", "freehand_helper"]),
            (206, "node", ["/bin/omnius", "serve", "--daemon"]),
        ]:
            path = self.process(pid, os.getuid(), name="MainThread", executable="/bin/" + executable)
            (path / "cmdline").write_bytes("\0".join([executable, *arguments, ""]).encode())
            group = 202 if pid == 203 else pid
            tty = 0 if pid == 206 else 42
            fields = ["S", "1", str(group), "200", str(tty), str(group)] + ["0"] * 13 + ["100"]
            (path / "stat").write_text(f"{pid} (MainThread) " + " ".join(fields))
        self.assertCountEqual([item["runtimeId"] for item in self.inventory()["sessions"]],
                              ["freehand", "omnius", "pi"])

    def test_empty_and_installed_candidate_without_live_process(self):
        empty = self.inventory()
        self.assertEqual((empty["sessions"], empty["runtimes"], empty["partial"]), ([], [], False))
        executable = self.bin / "codex"
        executable.write_text("#!/bin/sh\nexit 23\n")
        executable.chmod(0o700)
        self.assertEqual(self.inventory()["runtimes"], [{"runtimeId": "codex", "state": "unverified"}])
        self.assertEqual(self.inventory()["sessions"], [])

    def test_other_account_and_symlinked_pid_are_excluded(self):
        self.process(201, os.getuid() + 1)
        local = self.process(202, os.getuid(), cwd="/project\u202edanger")
        (self.proc / "203").symlink_to(local)
        rows = self.inventory()["sessions"]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("cwd", rows[0])
        self.assertNotIn("qtty", rows[0])

    def test_process_identity_is_stable_until_pid_incarnation_changes(self):
        self.process(201, os.getuid(), name="name with )", cwd="/same")
        self.process(202, os.getuid(), cwd="/same", executable="/usr/bin/node")
        rows = self.inventory()["sessions"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row["id"] for row in rows}), 2)
        self.assertEqual(rows, self.inventory()["sessions"])
        self.process(201, os.getuid(), start=101)
        new_rows = self.inventory()["sessions"]
        self.assertEqual(len({row["id"] for row in rows} & {row["id"] for row in new_rows}), 1)

    def test_process_scan_and_response_are_bounded(self):
        for pid in range(201, 201 + agents.MAX_SESSIONS + 1):
            self.process(pid, os.getuid())
        result = self.inventory()
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["sessions"]), agents.MAX_SESSIONS)

    def test_passive_freehand_metadata_preserves_ids_without_reading_history(self):
        root = self.directory / "freehand/sessions"
        native_id = "20261230-090000-123abc"
        session = root / native_id
        session.mkdir(parents=True)
        (session / "session.json").write_text(json.dumps({
            "id": native_id, "cwd": "/project", "created": "2026-12-30T09:00:00+0000",
            "title": "fixture-private-title",
        }))
        (session / "transcript.json").write_text("fixture-private-history")
        rejected = root / "20261230-090001-123abc"
        rejected.mkdir()
        (rejected / "session.json").symlink_to(session / "session.json")
        corrupt = root / "20261230-090002-123abc"
        corrupt.mkdir()
        (corrupt / "session.json").write_text("{")
        with patch.object(agents, "own_account", return_value=True), patch.object(agents, "discovery_enabled", return_value=True):
            result = agents.freehand_session_metadata(root)
        self.assertEqual(result, {"sessions": [
            {"runtimeId": "freehand", "nativeSessionId": native_id, "cwd": "/project",
             "createdAt": "2026-12-30T09:00:00+00:00", "status": "saved"}
        ], "partial": False})
        alias = self.directory / "symlinked-freehand"
        alias.symlink_to(root.parent)
        with patch.object(agents, "own_account", return_value=True), patch.object(agents, "discovery_enabled", return_value=True):
            self.assertEqual(agents.freehand_session_metadata(alias / "sessions"), {"error": "UNAVAILABLE"})

    @unittest.skipUnless(os.access(agents.TMUX, os.X_OK) and os.getuid() != 0, "requires non-root tmux")
    def test_live_tmux_agent_keeps_its_pane_on_a_custom_socket(self):
        socket_home = self.directory / f"tmux-{os.getuid()}"
        socket_home.mkdir(mode=0o700)
        executable = self.directory / "codex"
        shutil.copyfile("/usr/bin/sleep", executable)
        executable.chmod(0o700)
        tmux_socket = socket_home / "test"
        tmux = [agents.TMUX, "-f", os.devnull, "-S", str(tmux_socket)]
        created = subprocess.run(
            [*tmux, "new-session", "-d", "-P", "-F", "#{pane_pid} #{pane_id} #{session_id}",
             "-c", self.directory, str(executable), "30"],
            capture_output=True, check=True, timeout=3,
        )
        try:
            pid, pane, session = created.stdout.decode().split()
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            with patch.dict(os.environ, {"TMUX_TMPDIR": str(self.directory)}):
                leaders = agents.tmux_session_leaders(boot)
                row = agents.process_observation(f"/proc/{pid}", pid, boot, os.getuid(), {}, leaders)
                self.assertIsNotNone(row)
                self.assertEqual(row["tmux"]["paneId"], pane)
                self.assertEqual(row["tmux"]["sessionId"], session)
                self.assertEqual(leaders, agents.tmux_session_leaders(boot))
        finally:
            subprocess.run([*tmux, "kill-server"], timeout=3, capture_output=True, check=False)

    @unittest.skipIf(os.getuid() == 0, "QTTY agent inventory requires a non-root account")
    def test_live_qtty_session_discovery_and_exclusive_attachment(self):
        from cloudflared_quick_tunnel_qtty import ask

        qtty = ROOT / "src/cloudflared_quick_tunnel_qtty.py"
        work = self.directory.resolve()
        env = dict(os.environ, QTTY_DIR=str(work / "holder"), SHELL="/bin/sh",
                   XDG_CONFIG_HOME=str(work / "config"), XDG_STATE_HOME=str(work / "state"))
        executable = shutil.copyfile("/usr/bin/sleep", work / "codex")
        os.chmod(executable, 0o700)
        env["SHELL"] = str(work / "login-shell")
        shell = Path(env["SHELL"])
        shell.write_text('#!/bin/sh\nexec "$(dirname "$0")/codex" 30\n')
        shell.chmod(0o700)

        with patch.dict(os.environ, {"QTTY_DIR": env["QTTY_DIR"]}):
            terminal = subprocess.Popen([sys.executable, str(qtty), "new", "inventory-fixture"],
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, cwd=work, env=env)
            try:
                row = None
                boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                for _ in range(50):
                    listing = agents.qtty_session_leaders(Path(env["QTTY_DIR"]) / "control")
                    for pid, name in listing.items():
                        if name == "inventory-fixture":
                            row = agents.process_observation(f"/proc/{pid}", str(pid), boot_id, os.getuid(), listing)
                            if row:
                                break
                    else:
                        time.sleep(0.05)
                        continue
                    break
                self.assertIsNotNone(row)
                self.assertEqual(row.get("qtty"), "inventory-fixture")
                isolated = subprocess.run([sys.executable, str(qtty), "agents", "list", "--json"],
                                          env=env, capture_output=True, check=True, timeout=5)
                snapshot = json.loads(isolated.stdout)["result"]
                fixture = [row for row in snapshot["sessions"] if row.get("qtty") == "inventory-fixture"]
                if not snapshot["partial"]:
                    self.assertEqual([(item["runtimeId"], item["cwd"]) for item in fixture], [("codex", str(work))])
                denied = subprocess.run(
                    [sys.executable, str(qtty), "agents", "attach", row["id"]],
                    env=env, capture_output=True, timeout=5,
                )
                self.assertEqual(denied.returncode, 1)
                self.assertIn(b"already has an attached terminal", denied.stderr)
                self.assertIsNone(terminal.poll())

                terminal.communicate(input=b"\x1d", timeout=5)
                self.assertEqual(terminal.returncode, 0)
                refused = ask({"op": "attach-agent", "name": "inventory-fixture", "ref": "0" * 32}, start=False)
                self.assertFalse(refused["ok"])
                self.assertIn("has changed", refused["error"])
                attached = subprocess.run(
                    [sys.executable, str(qtty), "agents", "attach", row["id"]],
                    env=env, input=b"\x1d", capture_output=True, check=True, timeout=5,
                )
                self.assertIn(b"\x1b]5379;qtty;inventory-fixture\x07", attached.stdout)
            finally:
                try:
                    ask({"op": "kill", "name": "inventory-fixture"}, start=False)
                except OSError:
                    pass
                terminal.terminate()
                terminal.communicate(timeout=3)
