"""Exercise the compiled OpenTUI workspace through a real local PTY."""

import fcntl
import os
import pty
import re
import select
import signal
import struct
import sys
import tempfile
import termios
import time
from pathlib import Path


CONNECTOR = """
import json
import socket
import sys
import time
from pathlib import Path

address = Path(sys.argv[sys.argv.index("--upload-socket") + 1])
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
    server.bind(str(address))
    server.listen()
    print("SECOND-PANE-READY" if address.name == "2" else "FIRST-PANE-READY", flush=True)
    if address.name == "1":
        assert sys.stdin.readline().strip() == "stream"
        time.sleep(.4)
        print("DELAYED-OUTPUT", end="", flush=True)
        time.sleep(.4)
        print("\\nNEXT-OUTPUT", flush=True)
    with server.accept()[0] as client:
        path = json.loads(client.makefile().readline())
        assert path == "/tmp/workspace-upload.txt"
        client.sendall(json.dumps({"name": "received-in-pane-" + address.name}).encode() + b"\\n")
    sys.stdin.read()
"""


def expect(fd, pattern, timeout=6):
    deadline = time.monotonic() + timeout
    output = bytearray()
    while time.monotonic() < deadline:
        if select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            try:
                output.extend(os.read(fd, 65536))
            except OSError:
                break
            if re.search(pattern, output):
                return bytes(output)
    raise AssertionError(f"missing {pattern!r} in {bytes(output[-1800:])!r}")


def main(binary):
    with tempfile.TemporaryDirectory(prefix="wssh-tui-test-") as temporary:
        connector = Path(temporary) / "client"
        connector.write_text(f"#!{sys.executable}\n" + CONNECTOR)
        connector.chmod(0o700)
        pid, fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
            os.execve(binary, [binary, str(connector), "fixture"], {**os.environ, "TERM": "xterm-256color"})
        try:
            expect(fd, rb"FIRST-PANE-READY")
            os.write(fd, b"stream\r")
            expect(fd, rb"DELAYED-OUTPUT")
            expect(fd, rb"NEXT-OUTPUT")
            os.write(fd, b"\x1bOR")
            expect(fd, rb"SECOND-PANE-READY")
            os.write(fd, b"\x1b[15~")
            data = expect(fd, rb"Upload to outlined pane")
            border = re.search("┌(─+)┐", data.decode("utf-8", errors="replace"))
            assert border is not None and len(border[1]) == 58, "Outline should cover only the 60-column split"
            os.write(fd, b"\x1b[200~/tmp/workspace-upload.txt\x1b[201~\r")
            expect(fd, rb"received-in-pane-2")
            os.write(fd, b"\x1b[21~")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                child, status = os.waitpid(pid, os.WNOHANG)
                if child:
                    break
                time.sleep(.05)
            else:
                raise AssertionError("The workspace did not close")
            assert os.waitstatus_to_exitcode(status) == 0
            print("PASS compiled OpenTUI rendered delayed output without keyboard activity and routed upload to the outlined split.")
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
