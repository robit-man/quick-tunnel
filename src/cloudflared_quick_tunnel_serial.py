"""Forward one browser-selected serial port to an authenticated host PTY."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import sys
import tty
from pathlib import Path

from websockets.exceptions import ConnectionClosed

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from cloudflared_quick_tunnel_terminal import ProtocolError, control_message, wait_for_fd


FRAME = 16384
WINDOW = 128 * 1024
DEVICE = re.compile(rb"/dev/(?:pts/[0-9]+|ttys[0-9A-Za-z]+)")


async def copy_fd(source, destination):
    while True:
        try:
            data = memoryview(os.read(source, FRAME))
        except BlockingIOError:
            await wait_for_fd(source)
            continue
        if not data:
            return
        while data:
            try:
                data = data[os.write(destination, data):]
            except BlockingIOError:
                await wait_for_fd(destination, writable=True)


async def serve_device():
    master, slave = os.openpty()
    tasks = []
    try:
        tty.setraw(slave)
        os.fchmod(slave, 0o600)
        device = os.fsencode(os.ttyname(slave))
        if not DEVICE.fullmatch(device):
            raise OSError("Unsupported serial PTY path")
        os.write(1, device + b"\n")
        for fd in (0, 1, master):
            os.set_blocking(fd, False)
        tasks = [asyncio.create_task(copy_fd(0, master)), asyncio.create_task(copy_fd(master, 1))]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        os.close(master)
        os.close(slave)


async def serial_channel(wire, attachment, command):
    """Keep the auxiliary stream scoped to the SSH attachment that opened it."""
    if attachment.closed.is_set() or attachment.serial_active:
        raise ProtocolError("serial", "A serial device is already attached or the terminal closed.")
    attachment.serial_active = True
    process = None
    tasks = []
    inbound = asyncio.Queue()
    inbound_bytes = 0
    pending = 0
    credit = asyncio.Event()
    credit.set()

    async def read_wire():
        nonlocal inbound_bytes, pending
        async for message in wire:
            if isinstance(message, bytes):
                if not 0 < len(message) <= FRAME or inbound_bytes + len(message) > WINDOW:
                    raise ProtocolError("serial", "Serial input exceeded the receive window.")
                inbound_bytes += len(message)
                inbound.put_nowait(message)
                continue
            message = control_message(message)
            size = message.get("bytes")
            if message.get("type") != "serial-ack" or type(size) is not int or not 0 < size <= pending:
                raise ProtocolError("serial", "Invalid serial acknowledgement.")
            pending -= size
            credit.set()

    async def to_host():
        nonlocal inbound_bytes
        while True:
            data = await inbound.get()
            process.stdin.write(data)
            await process.stdin.drain()
            inbound_bytes -= len(data)
            await wire.send(json.dumps({"type": "serial-ack", "bytes": len(data)}))

    async def to_browser():
        nonlocal pending
        while True:
            while pending > WINDOW - FRAME:
                credit.clear()
                await credit.wait()
            data = await process.stdout.read(FRAME)
            if not data:
                return
            pending += len(data)
            await wire.send(data)

    async def bridge():
        line = await asyncio.wait_for(process.stdout.readline(), 8)
        path = line.rstrip(b"\n")
        if not DEVICE.fullmatch(path):
            raise ProtocolError("serial", "The host could not open a serial device. Reconnect and try again.")
        await wire.send(json.dumps({"type": "serial-ready", "path": path.decode("ascii")}))
        pumps = [asyncio.create_task(job()) for job in (read_wire, to_host, to_browser)]
        try:
            done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)

    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        tasks = [asyncio.create_task(job) for job in (bridge(), attachment.closed.wait(), wire.wait_closed())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except ConnectionClosed:
        pass
    except (OSError, ValueError, asyncio.TimeoutError) as error:
        raise ProtocolError("serial", "The remote serial device closed or could not start.") from error
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if process:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.communicate(), 1)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()
        attachment.serial_active = False


def main():
    try:
        asyncio.run(serve_device())
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
