import json
import tempfile
import unittest
from pathlib import Path

from pi_remote.config import Project, Refused, load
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

    def test_config_supports_extra_args_and_legacy_fields(self):
        plain_dir = self.base / "plain"
        plain_dir.mkdir()
        f = self.base / "legacy.toml"
        f.write_text(
            f"""
owner_id = 1
state_dir = "{self.base / 'st'}"
agent_dir = "{self.base / 'ag'}"

[permissions]
protected_paths = ["/etc"]

[pi]
extra_args = ["--approve", "--thinking", "high"]

[[projects]]
name = "plain"
path = "{plain_dir}"
mode = "reviewed-worktree"

[[projects]]
name = "parent"
path = "{self.base}"
mode = "read-only"
"""
        )
        cfg = load(f)
        self.assertEqual(cfg.pi_extra_args, ("--approve", "--thinking", "high"))
        self.assertEqual(set(cfg.projects), {"plain", "parent"})
        self.assertEqual(cfg.projects["parent"].root, self.base)

        bad = self.base / "bad.toml"
        bad.write_text(
            f'owner_id=1\npi_extra_args="not-a-list"\n[[projects]]\nname="a"\npath="{plain_dir}"\n'
        )
        with self.assertRaises(Refused):
            load(bad)

    def test_config_bot_token_and_allowed_user_ids(self):
        import os
        from unittest.mock import patch

        from pi_remote.__main__ import configured_telegram

        proj = self.base / "app"
        proj.mkdir()
        f = self.base / "direct.toml"
        f.write_text(
            f"""
bot_token = "999999:token_from_config"
allowed_user_ids = [101, 202, 101]
state_dir = "{self.base / 'st1'}"
agent_dir = "{self.base / 'ag1'}"

[[projects]]
name = "app"
path = "{proj}"
"""
        )
        cfg = load(f)
        self.assertEqual(cfg.bot_token, "999999:token_from_config")
        self.assertEqual(cfg.owner, 101)
        self.assertEqual(cfg.allowlist, (101, 202))
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "888888:env_token"}):
            tg = configured_telegram(cfg)
            self.assertEqual(tg.bot_id, 999999)

        section = self.base / "section.toml"
        section.write_text(
            f"""
[telegram]
bot_token = ""
owner_id = 303
allowed_user_ids = [404, 303]

[[projects]]
name = "app"
path = "{proj}"
"""
        )
        cfg2 = load(section)
        self.assertEqual(cfg2.bot_token, "")
        self.assertEqual(cfg2.owner, 303)
        self.assertEqual(cfg2.allowlist, (303, 404))
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "777777:env_fallback"}, clear=True):
            self.assertEqual(configured_telegram(cfg2).bot_id, 777777)
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(Refused):
            configured_telegram(cfg2)

        invalid = self.base / "empty_allow.toml"
        invalid.write_text(
            f'allowed_user_ids = []\n[[projects]]\nname="app"\npath="{proj}"\n'
        )
        with self.assertRaises(Refused):
            load(invalid)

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
        other = self.base / "repo"
        other.mkdir()
        p2 = Project("second", other, self.base / "sessions2")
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
