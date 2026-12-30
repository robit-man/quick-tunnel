"""Account-private SQLite state for passive agent observations."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

SCHEMA_VERSION = 1
MAX_WORKSPACES = 512
MAX_PROJECT_ANCESTORS = 24


def state_directory() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "quick-tunnel" / "agents"


def private_directory(directory: Path, *, create: bool = False) -> None:
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Agent state directory must be private")


def private_database(directory: Path) -> Path:
    private_directory(directory, create=True)
    path = directory / "inventory.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("Agent state database must be private")
    finally:
        os.close(fd)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            sidecar = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(sidecar.st_mode) or sidecar.st_uid != os.getuid() or sidecar.st_mode & 0o077:
            raise ValueError("Agent state sidecar must be private")
    return path


def git_worktree(cwd: str | None) -> str | None:
    if cwd is None:
        return None
    path = Path(cwd)
    for _ in range(MAX_PROJECT_ANCESTORS):
        try:
            info = (path / ".git").lstat()
        except OSError:
            pass
        else:
            # Linked worktrees have a regular .git file. No git settings or hooks are loaded.
            if stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode):
                return str(path)
        if path.parent == path:
            break
        path = path.parent
    return None


def initialize(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version != 0:
        raise ValueError("Agent state database version is unsupported")
    connection.execute("""
        CREATE TABLE account (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            id TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0,
            snapshot TEXT NOT NULL DEFAULT ''
        )
    """)
    connection.execute("""
        CREATE TABLE workspaces (
            id TEXT PRIMARY KEY,
            worktree TEXT UNIQUE NOT NULL
        )
    """)
    connection.execute("INSERT INTO account(singleton, id) VALUES (1, ?)", (secrets.token_hex(16),))
    connection.execute("PRAGMA user_version = 1")


def reconcile(inventory: dict, directory: Path | None = None) -> dict:
    """Persist the current observation set and assign exact worktree references."""
    directory = directory if directory is not None else state_directory()
    db = private_database(directory)
    with closing(sqlite3.connect(db, timeout=0.5)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        worktrees = {row.get("cwd"): git_worktree(row.get("cwd")) for row in inventory["sessions"]}
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            initialize(connection)
            account, revision, previous = connection.execute(
                "SELECT id, revision, snapshot FROM account WHERE singleton = 1"
            ).fetchone()
            workspaces = dict(connection.execute("SELECT worktree, id FROM workspaces"))
            rows = []
            for observation in inventory["sessions"]:
                row = dict(observation)
                worktree = worktrees[observation.get("cwd")]
                if worktree is not None:
                    row["worktree"] = worktree
                    if worktree not in workspaces and len(workspaces) < MAX_WORKSPACES:
                        workspace = secrets.token_hex(16)
                        connection.execute("INSERT INTO workspaces(id, worktree) VALUES (?, ?)", (workspace, worktree))
                        workspaces[worktree] = workspace
                    if worktree in workspaces:
                        row["workspaceId"] = workspaces[worktree]
                rows.append(row)
            current = inventory | {"sessions": rows}
            payload = json.dumps({key: value for key, value in current.items() if key != "observedAt"},
                                 sort_keys=True, separators=(",", ":"))
            if payload != previous:
                revision += 1
                connection.execute("UPDATE account SET revision = ?, snapshot = ? WHERE singleton = 1",
                                   (revision, payload))
            return current | {"accountId": account, "revision": revision}
