"""Minimal offline Responses SSE peer for the real Codex prompt smoke test."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def prompt_provider(log, cleanup):
    log.touch()
    write_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            text = next(("".join(part.get("text", "") for part in message["content"])
                         for message in reversed(request.get("input", [])) if message.get("role") == "user"), "")
            match = re.search(r"tty-turn-[a-z]+", text)
            if not match:
                self.send_error(404)
                return
            label = match.group()
            # Codex can also ask the provider to name the session. Count turns only.
            if text.startswith(label):
                with write_lock, log.open("a", encoding="utf-8") as output:
                    output.write(json.dumps({"label": label, "text": text}) + "\n")
            answer = "Fixture assistant response for " + label
            response = {"id": "resp_" + label, "object": "response", "created_at": 1, "model": "gpt-5.2",
                        "status": "in_progress", "output": []}
            item = {"id": "msg_" + label, "type": "message", "role": "assistant", "status": "in_progress", "content": []}
            content = {"type": "output_text", "text": answer, "annotations": []}
            part = {"item_id": item["id"], "output_index": 0, "content_index": 0}
            completed = {**item, "status": "completed", "content": [content]}
            events = [
                ("response.created", {"response": response}),
                ("response.output_item.added", {"output_index": 0, "item": item}),
                ("response.content_part.added", part | {"part": content | {"text": ""}}),
                ("response.output_text.delta", part | {"delta": answer}),
                ("response.output_text.done", part | {"text": answer}),
                ("response.content_part.done", part | {"part": content}),
                ("response.output_item.done", {"output_index": 0, "item": completed}),
                ("response.completed", {"response": response | {
                    "status": "completed", "output": [completed],
                    "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8},
                }}),
            ]
            body = "".join(
                f"event: {kind}\ndata: {json.dumps(data | {'type': kind, 'sequence_number': index})}\n\n"
                for index, (kind, data) in enumerate(events)
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cleanup.callback(server.server_close)
    cleanup.callback(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}/v1"
