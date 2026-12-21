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
from cloudflared_quick_tunnel_files import CHUNK, UPLOAD_CHUNK, UploadRegistry, ref, serve_files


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
        await self.send_request(kind, ref=ref(os.fsencode(path)), **extra)

    async def send_request(self, action, **extra):
        await self.inbound.put(json.dumps({"type": action, **extra}))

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
        self.assertEqual(await self.wire.reply(), {"type": "files-ready", "cwd": ref(os.fsencode(self.folder)), "folders":True})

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

    async def test_parallel_chunk_upload_resumes_and_commits_once(self):
        registry = UploadRegistry()
        transfer = "a" * 32
        payload = bytes(range(251)) * ((UPLOAD_CHUNK * 3) // 251 + 1)

        async def start_lane():
            process = await asyncio.create_subprocess_exec(SFTP_SERVER, "-d", str(self.root),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            wire = FixtureWire()
            task = asyncio.create_task(serve_files(wire, process, os.fsencode(self.folder), registry))
            async def close():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if process.returncode is None:
                    process.terminate()
                    await process.wait()
            self.addAsyncCleanup(close)
            self.assertEqual((await wire.reply())["uploadChunks"], UPLOAD_CHUNK)
            await wire.request("upload-open", self.folder, transfer=transfer, name="parallel.bin", size=len(payload))
            opened = await wire.reply()
            self.assertEqual(opened["type"], "upload-opened")
            return wire, close, opened

        async def send_chunk(wire, index):
            await wire.send_request("upload-chunk", transfer=transfer, index=index)
            chunk = payload[index * UPLOAD_CHUNK:(index + 1) * UPLOAD_CHUNK]
            for offset in range(0, len(chunk), CHUNK):
                await wire.inbound.put(chunk[offset:offset + CHUNK])
            self.assertEqual(await wire.reply(), {"type":"upload-chunk-done", "index":index})

        first, close_first, _ = await start_lane()
        second, _, _ = await start_lane()
        await asyncio.gather(send_chunk(first, 2), send_chunk(second, 0))
        await first.send_request("upload-chunk", transfer=transfer, index=1)
        await first.inbound.put(payload[UPLOAD_CHUNK:UPLOAD_CHUNK + CHUNK])
        await asyncio.sleep(.05)
        await close_first()
        third, _, opened = await start_lane()
        import base64
        self.assertEqual(base64.b64decode(opened["bitmap"])[0] & 7, 5)
        await asyncio.gather(send_chunk(third, 1), send_chunk(second, 3))
        await third.send_request("upload-finish", transfer=transfer)
        self.assertEqual(await third.reply(), {"type":"upload-committed"})
        self.assertEqual((self.folder / "parallel.bin").read_bytes(), payload)
        _, _, receipt = await start_lane()
        self.assertTrue(receipt["committed"])
        self.assertEqual([item.name for item in self.folder.iterdir()], ["parallel.bin"])

    async def test_folder_upload_publishes_nested_files_and_empty_directories(self):
        await self.wire.request("upload-tree", self.folder, name="Project")
        self.assertEqual(await self.wire.reply(), {"type":"tree-ready"})
        for path in (["nested"], ["nested", "empty"]):
            await self.wire.send_request("tree-entry", kind="folder", path=path)
            self.assertEqual(await self.wire.reply(), {"type":"tree-entry-done"})
        await self.wire.send_request("tree-entry", kind="file", path=["nested", "ñ.txt"], size=7)
        self.assertEqual(await self.wire.reply(), {"type":"upload-ready"})
        await self.wire.inbound.put(b"payload")
        self.assertEqual(await self.wire.reply(), {"type":"tree-entry-done"})
        project = self.folder / "Project"
        self.assertFalse(project.exists())
        await self.wire.send_request("tree-finish")
        self.assertEqual(await self.wire.reply(), {"type":"done"})
        self.assertEqual((project / "nested/ñ.txt").read_bytes(), b"payload")
        self.assertEqual(list((project / "nested/empty").iterdir()), [])

    async def test_folder_upload_keeps_existing_folders_and_cleans_failed_staging(self):
        (self.folder / "existing").mkdir()
        await self.wire.request("upload-tree", self.folder, name="existing")
        self.assertEqual(await self.wire.reply(), {"type":"tree-ready"})
        await self.wire.send_request("tree-entry", kind="folder", path=["child"])
        self.assertEqual(await self.wire.reply(), {"type":"tree-entry-done"})
        await self.wire.send_request("tree-finish")
        self.assertEqual((await self.wire.reply())["type"], "file-error")
        self.assertEqual(list((self.folder / "existing").iterdir()), [])
        self.assertEqual([path.name for path in self.folder.iterdir()], ["existing"])

    async def test_folder_upload_rejects_traversal_and_cleans_on_cancellation(self):
        await self.wire.request("upload-tree", self.folder, name="bad")
        self.assertEqual(await self.wire.reply(), {"type":"tree-ready"})
        await self.wire.send_request("tree-entry", kind="folder", path=["..", "outside"])
        self.assertEqual((await self.wire.reply())["type"], "file-error")
        self.assertEqual(list(self.folder.iterdir()), [])

        await self.wire.request("upload-tree", self.folder, name="cancelled")
        self.assertEqual(await self.wire.reply(), {"type":"tree-ready"})
        await self.wire.send_request("tree-entry", kind="folder", path=["nested"])
        self.assertEqual(await self.wire.reply(), {"type":"tree-entry-done"})
        await self.wire.send_request("tree-entry", kind="file", path=["nested", "partial"], size=12)
        self.assertEqual(await self.wire.reply(), {"type":"upload-ready"})
        self.work.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.work
        self.assertEqual(list(self.folder.iterdir()), [])
