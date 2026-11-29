from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloudflared_quick_tunnel_files import ref, serve_files


SFTP_SERVER = "/usr/lib/openssh/sftp-server"


class FixtureWire:
    def __init__(self):
        self.inbound = asyncio.Queue()
        self.outbound = asyncio.Queue()

    async def recv(self):
        return await self.inbound.get()

    async def send(self, data):
        await self.outbound.put(json.loads(data) if isinstance(data, str) else data)

    async def request(self, kind, path, **extra):
        await self.inbound.put(json.dumps({"type": kind, "ref": ref(os.fsencode(path)), **extra}))

    async def reply(self):
        return await asyncio.wait_for(self.outbound.get(), 4)


@unittest.skipUnless(os.access(SFTP_SERVER, os.X_OK), "OpenSSH SFTP server is required")
class FileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.folder = self.root / "work"
        self.folder.mkdir()
        self.process = await asyncio.create_subprocess_exec(
            SFTP_SERVER, "-d", str(self.root), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        self.wire = FixtureWire()
        self.work = asyncio.create_task(serve_files(self.wire, self.process, os.fsencode(self.folder)))
        self.assertEqual(await self.wire.reply(), {"type": "files-ready", "cwd": ref(os.fsencode(self.folder))})

    async def asyncTearDown(self):
        self.work.cancel()
        await asyncio.gather(self.work, return_exceptions=True)
        if self.process.returncode is None:
            self.process.terminate()
            await self.process.wait()

    async def test_browse_download_and_archive(self):
        note = self.folder / "ñ note.txt"
        note.write_bytes(b"explorer fixture")
        (self.folder / "parent-link").symlink_to(self.root)
        (self.folder / "note\\..").write_bytes(b"archive name")
        await self.wire.request("list", self.folder)
        directory = await self.wire.reply()
        self.assertEqual(directory["parent"], ref(os.fsencode(self.root)))
        entries = [await self.wire.reply() for _ in range(3)]
        self.assertIn("ñ note.txt", [item["entry"]["name"] for item in entries])
        self.assertEqual(await self.wire.reply(), {"type": "done"})

        await self.wire.request("download", note)
        self.assertEqual((await self.wire.reply())["name"], note.name)
        self.assertEqual(await self.wire.reply(), note.read_bytes())
        self.assertEqual(await self.wire.reply(), {"type": "done"})

        await self.wire.request("download", self.folder)
        self.assertEqual(await self.wire.reply(), {"type": "preparing"})
        self.assertEqual((await self.wire.reply())["name"], "work.zip")
        archive = await self.wire.reply()
        self.assertEqual(await self.wire.reply(), {"type": "done"})
        with zipfile.ZipFile(io.BytesIO(archive)) as content:
            self.assertEqual(content.read("work/ñ note.txt"), note.read_bytes())
            self.assertIn("work/note%5C..", content.namelist())
            self.assertNotIn("work/parent-link", content.namelist())

    async def test_upload_commits_once_and_cleans_abandoned_files(self):
        for payload in (b"first", b"second"):
            await self.wire.request("upload", self.folder, name="sample.txt", size=len(payload))
            self.assertEqual(await self.wire.reply(), {"type": "upload-ready"})
            await self.wire.inbound.put(payload)
            reply = await self.wire.reply()
            self.assertEqual(reply["type"], "done" if payload == b"first" else "file-error")
            self.assertEqual((self.folder / "sample.txt").read_bytes(), b"first")
            self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["sample.txt"])

        await self.wire.request("upload", self.folder, name="abandoned.bin", size=12)
        self.assertEqual(await self.wire.reply(), {"type": "upload-ready"})
        self.work.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.work
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["sample.txt"])
