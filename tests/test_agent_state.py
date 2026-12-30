from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from test_core import ROOT, load_module


state = load_module("cloudflared_quick_tunnel_agent_state", ROOT / "src/cloudflared_quick_tunnel_agent_state.py")


class AgentStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "agent-state"
        self.project = self.root / "project"
        (self.project / ".git").mkdir(parents=True)
        self.subdir = self.project / "src"
        self.subdir.mkdir()

    def inventory(self, *paths):
        return {
            "observedAt": 1798646400, "partial": False, "runtimes": [],
            "sessions": [{"id": str(index), "cwd": str(cwd)} for index, cwd in enumerate(paths)],
        }

    def test_persists_opaque_account_and_only_changes_revision_on_inventory_change(self):
        inventory = self.inventory(self.project, self.subdir)
        first = state.reconcile(inventory, self.directory)
        second = state.reconcile(inventory | {"observedAt": inventory["observedAt"] + 10}, self.directory)
        self.assertEqual(first["accountId"], second["accountId"])
        self.assertEqual(first["revision"], second["revision"])
        self.assertEqual(len(first["accountId"]), 32)
        self.assertEqual(first["sessions"][0]["workspaceId"], first["sessions"][1]["workspaceId"])
        self.assertNotEqual(first["sessions"][0]["id"], first["sessions"][1]["id"])
        removal = state.reconcile(self.inventory(), self.directory)
        self.assertEqual(removal["revision"], second["revision"] + 1)
        seen_again = state.reconcile(inventory, self.directory)
        self.assertEqual(seen_again["sessions"][0]["workspaceId"], first["sessions"][0]["workspaceId"])
        other_account = state.reconcile(inventory, self.root / "other")
        self.assertNotEqual(other_account["accountId"], first["accountId"])

    def test_linked_worktree_has_a_distinct_workspace_and_non_project_is_unassigned(self):
        linked = self.root / "linked"
        linked.mkdir()
        (linked / ".git").write_text("gitdir: ../project/.git/worktrees/linked\n")
        result = state.reconcile(self.inventory(self.project, linked, self.root), self.directory)
        main, alternate, unassigned = result["sessions"]
        self.assertEqual(main["worktree"], str(self.project))
        self.assertEqual(alternate["worktree"], str(linked))
        self.assertNotEqual(main["workspaceId"], alternate["workspaceId"])
        self.assertNotIn("workspaceId", unassigned)

    def test_rejects_symlink_and_open_permissions(self):
        self.directory.mkdir(mode=0o700)
        db = self.directory / "inventory.sqlite3"
        db.symlink_to(self.root / "elsewhere")
        with self.assertRaises(OSError):
            state.reconcile(self.inventory(), self.directory)
        self.assertFalse((self.root / "elsewhere").exists())
        db.unlink()
        self.directory.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "directory must be private"):
            state.reconcile(self.inventory(), self.directory)

    def test_refuses_future_schema_and_keeps_database_private(self):
        state.reconcile(self.inventory(), self.directory)
        database = self.directory / "inventory.sqlite3"
        self.assertEqual(os.stat(database).st_mode & 0o777, 0o600)
        connection = sqlite3.connect(database)
        try:
            connection.execute("PRAGMA user_version = 2")
        finally:
            connection.close()
        with self.assertRaisesRegex(ValueError, "version is unsupported"):
            state.reconcile(self.inventory(), self.directory)
