"""Bridge a browser serial port or an authenticated host serial device."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import re
import stat
import sys
import termios
import tty
from pathlib import Path

from websockets.exceptions import ConnectionClosed

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from cloudflared_quick_tunnel_terminal import ProtocolError, control_message, wait_for_fd


FRAME = 16384
WINDOW = 128 * 1024
DEVICE = re.compile(rb"/dev/(?:pts/[0-9]+|ttys[0-9A-Za-z]+)")
HARDWARE = re.compile(r"/dev/(?:tty(?:USB|ACM|S|AMA|THS|AP|XRUSB|CH|GS|MI)[0-9]+|rfcomm[0-9]+|cu\.[A-Za-z0-9_.-]+)")
DEVICE_ALIAS = re.compile(r"/dev/serial/by-(?:id|path)/[A-Za-z0-9_.:+-]+")


def serial_path(path):
    return isinstance(path, str) and len(path) <= 300 and bool(HARDWARE.fullmatch(path) or DEVICE_ALIAS.fullmatch(path))


def serial_target(path):
    if not serial_path(path):
        return None
    target = Path(path).resolve(strict=True)
    if not HARDWARE.fullmatch(str(target)) or not stat.S_ISCHR(target.stat().st_mode):
        return None
    if sys.platform.startswith("linux") and re.fullmatch(r"ttyS[0-9]+", target.name):
        # The 8250 driver creates placeholder nodes for UARTs that are not installed.
        try:
            if (Path("/sys/class/tty") / target.name / "type").read_text().strip() == "0":
                return None
        except OSError:
            pass
    return target


def serial_devices():
    devices = {}
    for pattern in ("serial/by-id/*", "serial/by-path/*", "ttyUSB*", "ttyACM*", "ttyS*", "ttyAMA*",
                    "ttyTHS*", "ttyAP*", "ttyXRUSB*", "ttyCH*", "ttyGS*", "ttyMI*", "rfcomm*", "cu.*"):
        for path in sorted(Path("/dev").glob(pattern)):
            try:
                target = serial_target(str(path))
                if target is None:
                    continue
                devices.setdefault(str(target), {"path": str(path), "available": os.access(target, os.R_OK | os.W_OK)})
            except (OSError, RuntimeError):
                continue
    return list(devices.values())[:128]


def serial_settings(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or type(value.get("baudRate")) is not int or
            not 1 <= value["baudRate"] <= 2147483647 or
            type(value.get("dataBits")) is not int or value["dataBits"] not in (7, 8) or
            type(value.get("stopBits")) is not int or value["stopBits"] not in (1, 2) or
            value.get("parity") not in ("none", "even", "odd") or value.get("flowControl") not in ("none", "hardware")):
        raise ProtocolError("serial", "Invalid serial port settings.")
    return {name: value[name] for name in ("baudRate", "dataBits", "stopBits", "parity", "flowControl")}


def open_hardware(path, settings):
    # Only physical/driver serial character devices are addressable.
    target = serial_target(path)
    if target is None:
        raise OSError("Invalid serial device")
    fd = os.open(target, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISCHR(os.fstat(fd).st_mode):
            raise OSError("Invalid serial device")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = termios.tcgetattr(fd)
        tty.setraw(fd, termios.TCSANOW)
        attrs = termios.tcgetattr(fd)
        hardware_flow = getattr(termios, "CRTSCTS", 0)
        framing = termios.CSIZE | termios.PARENB | termios.PARODD | termios.CSTOPB | hardware_flow
        attrs[2] = (attrs[2] & ~framing) | (original[2] & framing) | termios.CLOCAL | termios.CREAD
        if settings:
            baud = getattr(termios, "B" + str(settings["baudRate"]), None)
            if baud is None or (settings["flowControl"] == "hardware" and not hardware_flow):
                raise OSError("Unsupported serial port settings")
            attrs[4] = attrs[5] = baud
            attrs[2] &= ~framing
            attrs[2] |= termios.CS7 if settings["dataBits"] == 7 else termios.CS8
            if settings["stopBits"] == 2:
                attrs[2] |= termios.CSTOPB
            if settings["parity"] != "none":
                attrs[2] |= termios.PARENB
                if settings["parity"] == "odd":
                    attrs[2] |= termios.PARODD
            if settings["flowControl"] == "hardware":
                attrs[2] |= hardware_flow
        else:
            attrs[4:6] = original[4:6] if original[5] != termios.B0 else [termios.B115200] * 2
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        return fd, original
    except BaseException:
        if "original" in locals():
            with contextlib.suppress(OSError, termios.error):
                termios.tcsetattr(fd, termios.TCSANOW, original)
        os.close(fd)
        raise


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


async def serve_fd(fd, device):
    os.write(1, os.fsencode(device) + b"\n")
    for stream in (0, 1, fd):
        os.set_blocking(stream, False)
    tasks = [asyncio.create_task(copy_fd(0, fd)), asyncio.create_task(copy_fd(fd, 1))]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve_device():
    master, slave = os.openpty()
    try:
        tty.setraw(slave)
        os.fchmod(slave, 0o600)
        device = os.fsencode(os.ttyname(slave))
        if not DEVICE.fullmatch(device):
            raise OSError("Unsupported serial PTY path")
        await serve_fd(master, device)
    finally:
        os.close(master)
        os.close(slave)


async def serve_hardware(path, settings):
    fd, original = open_hardware(path, settings)
    try:
        await serve_fd(fd, path)
    finally:
        with contextlib.suppress(OSError, termios.error):
            termios.tcsetattr(fd, termios.TCSANOW, original)
        os.close(fd)


async def serial_list(wire, attachment, command):
    if attachment.closed.is_set():
        raise ProtocolError("serial", "The terminal closed.")
    process = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 8)
        devices = json.loads(output)
        if process.returncode or not isinstance(devices, list) or len(devices) > 128 or any(
                not isinstance(item, dict) or not serial_path(item.get("path")) or
                type(item.get("available")) is not bool for item in devices):
            raise ValueError("Invalid serial inventory")
        if not attachment.closed.is_set():
            await wire.send(json.dumps({"type": "serial-devices", "devices": devices}))
    except (OSError, ValueError, asyncio.TimeoutError) as error:
        raise ProtocolError("serial", "Could not enumerate remote serial devices.") from error
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


async def serial_channel(wire, attachment, command, remote_path=None):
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
        if (remote_path is not None and path != os.fsencode(remote_path)) or (remote_path is None and not DEVICE.fullmatch(path)):
            raise ProtocolError("serial", "The host could not open the serial device. Check its permissions, availability and port settings.")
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


def main(args=None):
    args = sys.argv[1:] if args is None else args
    try:
        if args == ["list"]:
            print(json.dumps(serial_devices()))
        elif len(args) == 3 and args[0] == "open":
            asyncio.run(serve_hardware(args[1], serial_settings(json.loads(args[2]))))
        elif not args:
            asyncio.run(serve_device())
        else:
            return 1
    except (OSError, ValueError, ProtocolError, termios.error):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
