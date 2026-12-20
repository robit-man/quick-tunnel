"""HTTP polling bridge for the ESP-TTY v22 mesh mailbox."""

from __future__ import annotations

import asyncio
import http.client
import re
import select
import threading
import time
from urllib.parse import urlsplit


class ConnectionLane:
    """One reusable HTTPS connection, with no concurrent HTTP exchanges."""

    def __init__(self, endpoint):
        self.connection = http.client.HTTPSConnection(endpoint.hostname, endpoint.port, timeout=3)
        self.lock = threading.Lock()
        self.closed = False
        self.last_used = 0
        self.idle_limit = 3

    def exchange(self, method, path, body, headers):
        with self.lock:
            if self.closed:
                raise OSError("TTY mailbox connection closed")
            socket = self.connection.sock
            if socket and (time.monotonic() - self.last_used > self.idle_limit or select.select([socket], [], [], 0)[0]):
                self.connection.close()
            try:
                self.connection.request(method, path, body=body, headers=headers)
                response = self.connection.getresponse()
                keepalive = re.search(r"(?:^|,\s*)timeout=(\d{1,4})(?:,|$)", response.getheader("Keep-Alive", ""))
                self.idle_limit = max(0, min(30, int(keepalive[1]) - 1)) if keepalive else 3
                if response.length is None or not 0 <= response.length <= 65568:
                    raise ValueError("Invalid TTY mailbox response length")
                if method == "POST" and response.status == 429:
                    response.read()
                    retry = response.getheader("Retry-After", "")
                    return None, min(300, int(retry)) if retry.isdigit() else .1
                if response.status != 200:
                    raise ValueError("TTY mailbox refused the request")
                return response.read(), response.getheader("TTY-Mailbox-Long-Poll") == "1"
            except http.client.HTTPException as error:
                self.connection.close()
                raise ValueError("Invalid TTY mailbox response") from error
            except (OSError, ValueError):
                self.connection.close()
                raise
            finally:
                self.last_used = time.monotonic()

    def close(self):
        with self.lock:
            self.closed = True
            self.connection.close()


class Http:
    def __init__(self, endpoint):
        self.endpoint = urlsplit(endpoint)
        self.pong = False
        self.entries = {}
        self.lanes = {}
        self.long_poll = set()

    async def request(self, method, topic, participant, body=None):
        path = self.endpoint.path.rstrip("/") + f"/v1/mesh/{topic}/{participant}"
        key = ("read" if method == "GET" else "write", topic, participant)
        lane = self.lanes.get(key)
        if lane is None:
            lane = self.lanes[key] = ConnectionLane(self.endpoint)
        headers = {"Content-Type": "application/octet-stream"}
        if method != "PUT" and topic in self.long_poll:
            headers["Prefer"] = "wait=2"

        async with asyncio.timeout(4):
            while True:
                data, supported = await asyncio.to_thread(lane.exchange, method, path, body, headers)
                if data is not None:
                    if method == "PUT" and supported:
                        self.long_poll.add(topic)
                    return data
                await asyncio.sleep(max(.1, supported))

    async def close(self):
        await asyncio.gather(*(asyncio.to_thread(lane.close) for lane in self.lanes.values()))

    async def ping(self):
        # Polls use a bounded, verified TLS request. A failed poll closes the route.
        pass

    async def publish(self, name, body):
        if name.endswith(".in"):
            topic = name.removesuffix(".in")
            id_ = self.entries[topic][1]
        else:
            topic, destination = name.split(".out.", 1)
            id_ = "node"
            body = destination.encode("ascii") + body
        await self.request("POST", topic, id_, body)

    async def packets(self, subjects):
        for name in subjects:
            topic, separator, id_ = name.partition(".out.")
            if not separator:
                topic = name.removesuffix(".in")
                id_ = "node"
            self.entries[topic] = name, id_
            await self.request("PUT", topic, id_)
        self.pong = True
        yield None, b""
        async def poll(topic, participant):
            last_frame = time.monotonic()
            while True:
                started = time.monotonic()
                packet = await self.request("GET", topic, participant)
                if packet:
                    return packet
                if topic not in self.long_poll or time.monotonic() - started < 1:
                    await asyncio.sleep(.05 if time.monotonic() - last_frame < 2 else .3)

        def start(topic):
            return asyncio.create_task(poll(topic, self.entries[topic][1]))

        pending = {start(topic): topic for topic in self.entries}
        try:
            while pending:
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    topic = pending.pop(task)
                    packet = task.result()
                    pending[start(topic)] = topic
                    yield self.entries[topic][0], packet
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
