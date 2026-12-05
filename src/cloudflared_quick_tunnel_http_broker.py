"""HTTP polling bridge for the ESP-TTY v22 mesh mailbox."""

from __future__ import annotations

import asyncio
import http.client
from urllib.parse import urlsplit


class Http:
    def __init__(self, endpoint):
        self.endpoint = urlsplit(endpoint)
        self.pong = False
        self.entries = {}

    async def request(self, method, topic, participant, body=None):
        path = self.endpoint.path.rstrip("/") + f"/v1/mesh/{topic}/{participant}"

        def exchange():
            connection = http.client.HTTPSConnection(self.endpoint.hostname, self.endpoint.port, timeout=3)
            try:
                connection.request(method, path, body=body, headers={"Content-Type": "application/octet-stream"})
                response = connection.getresponse()
                if method == "POST" and response.status == 429:
                    return None
                if response.status != 200 or response.length is None or not 0 <= response.length <= 65568:
                    raise ValueError("TTY mailbox refused the request")
                return response.read()
            except http.client.HTTPException as error:
                raise ValueError("Invalid TTY mailbox response") from error
            finally:
                connection.close()

        async with asyncio.timeout(4):
            while True:
                result = await asyncio.to_thread(exchange)
                if result is not None:
                    return result
                await asyncio.sleep(.1)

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
        while True:
            frames = await asyncio.gather(*(self.request("GET", topic, id_)
                                            for topic, (_, id_) in self.entries.items()))
            for packet, (name, _) in zip(frames, self.entries.values()):
                if packet:
                    yield name, packet
            if not any(frames):
                await asyncio.sleep(.3)
