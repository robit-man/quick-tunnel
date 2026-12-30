"""Local stdio access to the owner's read-only agent inventory."""

from __future__ import annotations

import json
import os
import stat
import sys
import time

from cloudflared_quick_tunnel_agent_state import private_directory, state_directory
from cloudflared_quick_tunnel_agents import discovery_enabled, local_inventory, own_account, supported

MAX_LINE = 65536
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
GRANT = "mcp-inventory.allowed"
TOOL = {
    "name": "tty_agent_list",
    "description": "List local agent candidates and observed worktree references for this account.",
    "inputSchema": {"type": "object", "additionalProperties": False},
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}


def inventory_allowed() -> bool:
    if not own_account() or not supported() or not discovery_enabled():
        return False
    directory = state_directory()
    try:
        private_directory(directory)
        info = (directory / GRANT).lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and not info.st_mode & 0o077)
    except (OSError, ValueError):
        return False


def set_inventory_access(allowed: bool) -> int:
    if not own_account() or not supported() or (allowed and not discovery_enabled()):
        return 1
    directory = state_directory()
    try:
        private_directory(directory, create=allowed)
        path = directory / GRANT
        if allowed:
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                return int(not inventory_allowed())
            os.close(fd)
        else:
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        return int(allowed)
    except (OSError, ValueError):
        return 1
    return 0


def tool_result(data: dict, version: str, *, error: bool = False) -> dict:
    result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}
    if error:
        result["isError"] = True
    elif version in VERSIONS[:2]:
        result["structuredContent"] = data
    return result


def serve_stdio() -> int:
    version = ""
    ready = False
    cached = None

    def send(request_id, *, result=None, error=None):
        fields = {"error": error} if error else {"result": result}
        print(json.dumps({"jsonrpc": "2.0", "id": request_id} | fields, ensure_ascii=True), flush=True)

    def error(request_id, code: int, message: str):
        send(request_id, error={"code": code, "message": message})

    while line := sys.stdin.buffer.readline(MAX_LINE + 1):
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            error(None, -32700, "Invalid message frame")
            return 1
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            error(None, -32700, "Invalid JSON")
            continue
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)):
            error(None, -32600, "Invalid request")
            continue
        method = request["method"]
        if "id" not in request:
            if method == "notifications/initialized" and version:
                ready = True
            continue
        request_id = request["id"]
        if type(request_id) not in (str, int):
            error(None, -32600, "Invalid request ID")
            continue
        params = request.get("params", {})
        if not isinstance(params, dict):
            error(request_id, -32602, "Invalid parameters")
        elif method == "ping":
            send(request_id, result={})
        elif method == "initialize" and not version and isinstance(params.get("protocolVersion"), str):
            selected = params["protocolVersion"]
            version = selected if selected in VERSIONS else VERSIONS[0]
            send(request_id, result={"protocolVersion": version, "capabilities": {"tools": {}},
                                     "serverInfo": {"name": "tty", "version": "1.0.0"}})
        elif not ready:
            error(request_id, -32002, "Initialize the MCP session first")
        elif method == "tools/list":
            send(request_id, result={"tools": [TOOL] if inventory_allowed() else []})
        elif method != "tools/call":
            error(request_id, -32601, "Method not found")
        elif params.get("name") != TOOL["name"] or params.get("arguments", {}) != {}:
            error(request_id, -32602, "Unknown tool or invalid arguments")
        elif not inventory_allowed():
            cached = None
            send(request_id, result=tool_result({"error": "GRANT_REQUIRED"}, version, error=True))
        else:
            if cached is None or time.monotonic() - cached[0] >= 15:
                inventory, failure = local_inventory()
                if failure:
                    send(request_id, result=tool_result({"error": failure}, version, error=True))
                    continue
                cached = (time.monotonic(), inventory)
            if not inventory_allowed():
                cached = None
                send(request_id, result=tool_result({"error": "GRANT_REQUIRED"}, version, error=True))
            else:
                send(request_id, result=tool_result(cached[1], version))
    return 0
