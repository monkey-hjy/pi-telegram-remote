"""Refresh and handoff checks with synthetic local histories and a fake ACP binary."""

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pi_remote import sessions
from pi_remote.agy import agy_data_args, list_agy_sessions
from pi_remote.bridge import Bridge
from pi_remote.config import Project, Refused
from pi_remote.sessions import Catalog, inspect_agy, inspect_codex
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, config, message, mock_cli, save


class History(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, self.project = config(self.base)
        self.cfg = replace(cfg, backends=("pi", "codex", "agy"),
                           codex_home=self.base / "codex #1", agy_home=self.base / "agy profile")
        self.folder = self.cfg.codex_home / "sessions"
        self.folder.mkdir(parents=True)
        self.catalog = Catalog()

    def rollout(self, sid, project, count=1):
        path = self.folder / f"rollout-{sid}.jsonl"
        header = {"type": "session_meta", "payload": {"id": sid, "cwd": str(project.root)}}
        with path.open("w") as out:
            print(json.dumps(header), file=out)
            for i in range(count):
                row = {"type": "user_message", "message": f"query-{i}"}
                print(json.dumps({"type": "event_msg", "payload": row}), file=out)
        return path

    def codex(self, project=None):
        return self.catalog.list([project or self.project], cfg=self.cfg, backend="codex")

    def test_warm_search_skips_unchanged_files_and_rechecks_scope(self):
        other = Project("other", self.base / "other", self.base / "other-sessions")
        other.root.mkdir()
        file = self.rollout("selected", self.project, 100)
        self.rollout("excluded", other)
        with patch.object(sessions, "_open_safe_jsonl", wraps=sessions._open_safe_jsonl) as opened:
            first, = self.codex()
            self.assertEqual(opened.call_count, 2)
            self.assertEqual(len(first.nodes), 36)
            self.assertEqual(first.last, "query-99")
            opened.reset_mock()
            self.assertEqual(self.codex(), [first])
            opened.assert_not_called()
            self.assertEqual([s.sid for s in self.codex(other)], ["excluded"])
            self.rollout("selected", self.project, 2)
            self.assertEqual(self.codex()[0].last, "query-1")
            file.unlink()
            self.assertEqual(self.codex(), [])
            self.assertNotIn(file, self.catalog._codex_cache)

    def test_sqlite_rename_archive_unarchive_and_special_path(self):
        path = self.rollout("thread", self.project)
        db = sqlite3.connect(self.cfg.codex_home / "state_1.sqlite")
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE threads(id, name, title, archived); "
                         "INSERT INTO threads VALUES('thread', NULL, 'title', 0);")
        for name, title, archived, expected in [
            (None, "title", 0, ["title"]), ("renamed", "title", 0, ["renamed"]),
            (None, "replaced", 0, ["replaced"]), (None, None, 1, []),
            (None, None, 0, ["query-0"]),
        ]:
            with db:
                db.execute("UPDATE threads SET name=?, title=?, archived=?", (name, title, archived))
            self.assertEqual([s.title for s in self.codex()], expected)
            if archived:
                with self.assertRaisesRegex(Refused, "归档"):
                    inspect_codex(self.project, path, self.cfg.codex_home)

    async def test_mixed_history_runs_file_scan_off_loop_and_keeps_local_results(self):
        save(self.project, title="demo-title")
        state = State(self.cfg.state)
        self.addCleanup(state.db.close)
        bot = FakeTelegram()
        bridge = Bridge(self.cfg, state, bot, FakePi)
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        original = bridge.catalog.list

        def scan(*args, **kwargs):
            with self.assertRaises(RuntimeError):
                asyncio.get_running_loop()
            loop.call_soon_threadsafe(started.set)
            return original(*args, **kwargs)

        with patch.object(bridge.catalog, "list", side_effect=scan), patch.object(
            sessions, "list_agy_sessions", AsyncMock(side_effect=Refused("Agy 未响应"))
        ):
            await bridge.update(message("/history"))
        self.assertTrue(started.is_set())
        self.assertIn("demo-title", bot.visible(bot.counter))
        self.assertIn("Agy 未响应", bot.visible(bot.counter))

    async def test_idle_node_snapshot_invalidated_after_append_and_release(self):
        state = State(self.cfg.state)
        self.addCleanup(state.db.close)
        bridge = Bridge(self.cfg, state, FakeTelegram(), FakePi)
        self.addAsyncCleanup(bridge.shutdown)
        await bridge.ensure()
        with patch.object(bridge, "_inspect_saved", wraps=bridge._inspect_saved) as inspect_saved:
            await bridge._session_nodes()
            await bridge._session_nodes()
            self.assertEqual(inspect_saved.call_count, 1)
            with bridge.file.open("a") as stream:
                print(json.dumps({"type": "message", "id": "new", "parentId": "n1",
                                  "message": {"role": "assistant", "content": "new answer"}}), file=stream)
            self.assertIn("new answer", (await bridge._session_nodes())[-1])
            self.assertEqual(inspect_saved.call_count, 2)
        await bridge.release()
        self.assertEqual(await bridge._session_nodes(), [])

    async def test_agy_paging_scope_and_custom_directory(self):
        fake = self.base / "acp.py"
        wrapper = self.base / "fake agy"
        fake.write_text('''
import json, os, sys
from pathlib import Path
expected, loop = sys.argv[1:3]
profile = sys.argv[sys.argv.index("--app-data-dir") + 1]
assert (Path.home() / ".gemini" / profile).resolve() == Path(expected)
assert not {"TELEGRAM_BOT_TOKEN", "PI_REMOTE_CONFIG"}.intersection(os.environ)
for raw in sys.stdin:
    msg = json.loads(raw)
    out = {}
    if msg["method"] == "session/list":
        params = msg["params"]
        item = {"sessionId": "one", "cwd": params["cwd"], "updatedAt": "2026-01-01T00:00:00Z"}
        out = {"sessions": [item, {"sessionId": "no-cwd"}, dict(item, sessionId="../other")],
               "nextCursor": "second"}
        if "cursor" in params and loop == "no":
            out = {"sessions": [item, dict(item, sessionId="two")]}
    print(json.dumps({"id": msg["id"], "result": out}), flush=True)
''')
        cfg = replace(self.cfg, agy=str(wrapper))
        with patch.dict(os.environ, {"HOME": str(self.base), "TELEGRAM_BOT_TOKEN": "fake",
                                     "PI_REMOTE_CONFIG": "unused"}):
            mock_cli(wrapper, fake, cfg.agy_home, "no")
            rows = await list_agy_sessions(cfg, [self.project])
            self.assertEqual([s["sid"] for s in rows], ["one", "two"])
            mock_cli(wrapper, fake, cfg.agy_home, "yes")
            with self.assertRaisesRegex(Refused, "分页"):
                await list_agy_sessions(cfg, [self.project])
            default = replace(cfg, agy_home=self.base / ".gemini" / "antigravity-cli")
            self.assertEqual(agy_data_args(default, desktop=True), [])

    def test_no_version_means_no_grant(self):
        state = State(self.cfg.state)
        self.addCleanup(state.db.close)
        item = inspect_agy(self.project, self.catalog._agy_file(self.cfg, "missing"), self.cfg.agy_home)
        with self.assertRaisesRegex(Refused, "版本"):
            state.grant(item)
        self.assertFalse(state.released(item))

    def test_unchanged_long_metadata_skips_cleaning_and_detects_changes(self):
        path = self.rollout("thread", self.project, 0)
        db = sqlite3.connect(self.cfg.codex_home / "state_5.sqlite")
        self.addCleanup(db.close)
        original = "first " + "a" * 8192 + "private-tail"
        with db:
            db.execute("CREATE TABLE threads(id, first_user_message, archived)")
            db.execute("INSERT INTO threads VALUES('thread', ?, 0)", (original,))
        first, = self.codex()
        self.assertTrue(first.title.startswith("first"))
        self.assertNotIn("private-tail", repr(self.catalog._codex_cache[path]))
        with (
            patch.object(sessions, "brief", wraps=sessions.brief) as clean,
            patch.object(sessions, "_open_safe_jsonl", wraps=sessions._open_safe_jsonl) as opened,
        ):
            self.assertEqual(self.codex(), [first])
            clean.assert_not_called()
            opened.assert_not_called()
        with db:
            db.execute("UPDATE threads SET first_user_message = 'updated'")
        updated, = self.codex()
        self.assertEqual((updated.title, updated.last), ("updated", "updated"))

    def test_newest_schema_wins_after_filtering_links(self):
        self.rollout("thread", self.project)
        home = self.cfg.codex_home
        for version in (9, 10):
            db = sqlite3.connect(home / f"state_{version}.sqlite")
            self.addCleanup(db.close)
            with db:
                db.execute("CREATE TABLE threads(id, name, archived)")
                db.execute("INSERT INTO threads VALUES('thread', ?, 0)", (str(version),))
        for version in (98, 99):
            (home / f"state_{version}.sqlite").symlink_to(home / "state_9.sqlite")
        self.assertEqual([s.title for s in self.codex()], ["10"])
        with db:
            db.execute("UPDATE threads SET archived = 1")
        self.assertEqual(self.codex(), [])

    def test_history_limits_content_and_uses_structured_tool_status(self):
        path = self.rollout("thread", self.project, 0)
        rows = [
            {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "question"}]},
            {"type": "message", "role": "assistant", "content": [
                {"type": "thinking", "text": "private-thinking"},
                {"type": "reasoning", "text": "private-reasoning"},
                {"type": "unknown", "text": "private-other"},
                {"type": "output_text", "text": "answer"}]},
            {"type": "custom_tool_call", "call_id": "a", "name": "apply_patch",
             "input": "private-patch"},
            {"type": "custom_tool_call_output", "call_id": "a", "is_error": True,
             "output": "private-output"},
            {"type": "function_call", "call_id": "b", "name": "exec_command",
             "arguments": json.dumps({"cmd": "echo example"})},
            {"type": "function_call_output", "call_id": "b", "output": "private-text"},
            {"type": "function_call_output", "call_id": "c", "exit_code": 0},
            {"type": "function_call_output", "call_id": "d", "exitCode": 1},
            {"type": "function_call_output", "call_id": "e", "status": "cancelled"},
        ]
        with path.open("a") as stream:
            for row in rows:
                print(json.dumps({"type": "response_item", "payload": row}), file=stream)
        saved, = self.codex()
        self.assertEqual((saved.title, saved.last), ("question", "answer"))
        self.assertNotIn("private-", repr(saved))
        self.assertEqual([s.split()[0] for s in saved.nodes[-5:]],
                         [f"工具：{mark}" for mark in ("✗", "•", "✓", "✗", "■")])
        self.assertIn("echo example", saved.nodes[-4])

    def test_agy_cache_respects_project_root_and_profile(self):
        item = inspect_agy(self.project, self.catalog._agy_file(self.cfg, "one"), self.cfg.agy_home,
                           title="task", modified=100, updated_raw="example")
        self.catalog.agy_cache[(self.project.name, item.sid)] = item
        self.assertEqual(self.catalog.list([self.project], cfg=self.cfg, backend="agy"), [item])
        other_project = replace(self.project, root=self.base / "other")
        other_profile = replace(self.cfg, agy_home=self.base / "profile2")
        self.assertEqual(self.catalog.list([other_project], cfg=self.cfg, backend="agy"), [])
        self.assertEqual(self.catalog.list([self.project], cfg=other_profile, backend="agy"), [])
