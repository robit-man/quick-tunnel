"""Exercise the compiled qtty workspace and mouse input in a real PTY."""

import fcntl
import os
import pty
import runpy
import signal
import struct
import sys
import tempfile
import termios
import time
from pathlib import Path


expect = runpy.run_path(str(Path(__file__).with_name("wssh-workspace-live.py")))["expect"]

CONNECTOR = """
import json
import sys

if sys.argv[1:] == ["workspace-request"]:
    assert json.load(sys.stdin) == {"op": "sessions"}
    print(json.dumps({"ok": True, "value": {"name": "test-shell", "items": [
        {"action": "attach", "name": "pane-7", "label": "Open pane-seven", "command": []}
    ]}}))
elif sys.argv[1:] == ["attach", "pane-7"]:
    print("ATTACHED-PANE-SEVEN", flush=True)
else:
    raise SystemExit(2)
"""


def main(binary):
    with tempfile.TemporaryDirectory(prefix="qtty-tui-test-") as temporary:
        client = Path(temporary) / "qtty"
        client.write_text(f"#!{sys.executable}\n" + CONNECTOR)
        client.chmod(0o700)
        pid, fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 110, 0, 0))
            os.execve(binary, [binary, "--qtty-workspace", str(client)], {**os.environ, "TERM": "xterm-256color"})
        try:
            expect(fd, rb"Open pane-seven")
            os.write(fd, b"\x1bOR")
            expect(fd, rb"Unlock saved ")
            os.write(fd, b"\x1b[<0;4;2M\x1b[<0;4;2m")
            expect(fd, rb"Open pane-sev")
            os.write(fd, b"\x1b[B\r")
            expect(fd, rb"ATTACHED-PANE-SEVEN")
            time.sleep(.2)
            os.write(fd, b"q")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                child, status = os.waitpid(pid, os.WNOHANG)
                if child:
                    break
                time.sleep(.05)
            else:
                raise AssertionError("qtty did not close")
            assert os.waitstatus_to_exitcode(status) == 0
            print("PASS compiled qtty loaded sessions, switched views by keyboard and mouse, and attached to a session.")
        finally:
            os.close(fd)
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == 0:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
            except ChildProcessError:
                pass


if __name__ == "__main__":
    main(os.path.abspath(sys.argv[1]))
