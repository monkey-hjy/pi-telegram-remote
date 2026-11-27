import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from pi_remote import workspace
from pi_remote.config import Project, Refused, linked_worktree, load
from pi_remote.sessions import Catalog, inspect
from pi_remote.state import State
from tests.support import config, save


class Storage(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name).resolve()
        self.cfg, self.p = config(self.base, True)
        self.db = State(self.cfg.state)
        self.addCleanup(self.db.db.close)

    def test_worktree_only(self):
        self.assertTrue(linked_worktree(self.p.root))
        self.assertFalse(linked_worktree(self.base / "repo"))
        with self.assertRaises(Refused):
            workspace.prepare(
                replace(self.p, writable=False),
                {"path": "sample.txt", "old": "old", "new": "new"},
            )
        f = self.base / "bad.toml"
        f.write_text(
            f'owner_id=1\n[[projects]]\nname="bad"\npath="{self.base}/repo"\nmode="reviewed-worktree"'
        )
        with self.assertRaises(Refused):
            load(f)

    def test_rejects_disallowed_files(self):
        (self.p.root / "link").symlink_to(self.base)
        os.link(self.p.root / "sample.txt", self.p.root / "twice")
        for name in (
            "../repo/sample.txt",
            ".git",
            "link/repo/sample.txt",
            "twice",
            "credentials.json",
            "/etc/passwd",
        ):
            with self.subTest(name=name), self.assertRaises((Refused, OSError)):
                workspace.browse(self.p, "read", {"path": name})

    def test_bounded_read_and_listing(self):
        (self.p.root / ".env").write_text("private")
        (self.p.root / "notes.txt").write_text("api_key = sensitive-value")
        self.assertNotIn(".env", workspace.browse(self.p, "list", {}))
        self.assertIn(
            "1: value=old", workspace.browse(self.p, "read", {"path": "sample.txt"})
        )
        with self.assertRaises(Refused):
            workspace.browse(self.p, "read", {"path": "notes.txt"})

    def test_file_changes_void_approval(self):
        plan = workspace.prepare(
            self.p, {"path": "sample.txt", "old": "old", "new": "new"}
        )
        path = self.p.root / "sample.txt"
        path.write_text("unrelated change\n")
        with self.assertRaises(Refused):
            workspace.apply(self.p, plan)
        self.assertEqual(path.read_text(), "unrelated change\n")

    def test_claim_consumed_and_stamp_invalidated(self):
        f = save(self.p)
        s = inspect(self.p, f)
        self.db.grant(s)
        self.db.claim(s)
        with self.assertRaises(Refused):
            self.db.claim(s)
        self.db.grant(s)
        f.write_text(f.read_text() + "\n")
        self.assertFalse(self.db.released(inspect(self.p, f)))

    def test_project_lease_and_restart(self):
        with self.db.lease(self.p.root), self.assertRaises(Refused):
            self.db.lease(self.p.root)
        with self.db.lease(self.p.root):
            pass
        self.db.start("r", "demo", "sid", 7)
        self.assertEqual(self.db.recover(), [("r", 7, 0)])
        self.assertFalse(self.db.recover())

    def test_duplicate_names_branch_and_exact_cwd(self):
        f = save(self.p)
        p2 = Project("second", self.base / "repo", self.base / "sessions2")
        save(p2, text="beta")
        with f.open("a") as out:
            for e in [
                {
                    "type": "message",
                    "id": "ab",
                    "parentId": "n1",
                    "message": {"role": "assistant", "content": "inactive branch"},
                },
                {
                    "type": "message",
                    "id": "ac",
                    "parentId": "n1",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "PRIVATE"},
                            {"type": "text", "text": "active branch"},
                        ],
                    },
                },
            ]:
                out.write(json.dumps(e) + "\n")
        self.assertEqual(len(Catalog().list([self.p, p2], "桌面")), 2)
        s = inspect(self.p, f)
        self.assertNotIn("inactive branch", " ".join(s.nodes))
        self.assertNotIn("PRIVATE", " ".join(s.nodes))
        self.assertEqual(s.last, "active branch")
        (p2.sessions / "wrong.jsonl").write_bytes(f.read_bytes())
        (p2.sessions / "link.jsonl").symlink_to(f)
        self.assertEqual(len(Catalog().list([p2])), 1)
