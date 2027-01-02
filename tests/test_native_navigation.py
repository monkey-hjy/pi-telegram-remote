"""Native workspace replay with synthetic private chats, directories and Telegram receipts."""
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from pi_remote.bridge import Bridge
from pi_remote.config import Project
from pi_remote.dashboard import TaskView
from pi_remote.state import State
from pi_remote.topics import TopicHub
from tests.support import FakePi, click, config, message, until
from tests.test_native_dialogs import Wire, upload
from tests.test_topics import routed


class Navigation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, self.project = config(self.base)
        self.cfg = replace(cfg, allowed_users=(123, 456), backends=("pi", "codex"))
        root = self.base / "第二种 项目"
        root.mkdir()
        self.other = Project("数据表格", root, self.base / "other-sessions")
        self.cfg.projects[self.other.name] = self.other
        self.db = State(cfg.state)
        self.addCleanup(self.db.db.close)
        self.wire = Wire()
        self.seq = 0
        self.restart()

    def restart(self):
        self.hub = TopicHub(Bridge(self.cfg, self.db, self.wire, FakePi))
        self.hub.username = "fixture_test_bot"
        self.c = self.hub.center(123)
        self.c.save(native_dialogs=True, dedicated=7)
        for tid in self.db.known_topics(self.wire.bot_id, 123):
            self.hub.session(123, tid)
        self.addAsyncCleanup(self.hub.shutdown)

    def bind(self, tid, project=None, agent="pi", chat=123):
        c = self.hub.center(chat)
        actor = self.hub.session(chat, tid)
        c.bind_project(actor, project or self.project, agent, f"示例 {tid}")
        return actor

    def post(self, data, thread=7):
        self.seq += 1
        if isinstance(data, str):
            data = message(data)
        if "callback_query" in data:
            data["callback_query"]["id"] = f"click-{self.seq}"
        self.hub.submit(dict(routed(thread, data), update_id=self.seq))

    async def send(self, data, thread=7):
        self.post(data, thread)
        await until(lambda: not self.hub.lanes)
        return self.wire.counter

    async def tap(self, label, mid=None):
        mid = mid or self.c.saved["nav_mid"]
        await self.send(click(self.wire.button(mid, label), mid))

    def keys(self):
        mid = self.c.saved["nav_mid"]
        return [b for row in self.wire.messages[mid]["reply_markup"]["inline_keyboard"] for b in row]

    def links(self):
        return [b["url"].rsplit("/", 1)[-1] for b in self.keys() if "url" in b]

    def labels(self):
        return [b["text"] for b in self.keys()]

    async def test_home_project_management_search_and_active(self):
        for tid in range(11, 18):
            actor = self.bind(tid)
            actor.touched = 50 + tid
        self.bind(28, self.other, "codex")
        self.bind(90, self.other, chat=456)
        mid = await self.send("/center")
        self.assertIn("项目管理", self.labels())
        self.assertIn("运行中", self.labels())
        self.assertNotIn("90", self.links())
        await self.tap("项目管理")
        await self.tap("Pi")
        self.assertTrue(any("demo" in key and "7" in key for key in self.labels()))
        await self.tap("demo")
        self.assertEqual(self.links(), ["17", "16", "15", "14", "13"])
        await self.tap("下一页")
        self.assertEqual(self.links(), ["12", "11"])
        await self.tap("全部对话")
        await self.tap("运行中")
        self.assertFalse(self.links())
        self.assertIn("暂无", self.wire.visible(mid))
        await self.tap("返回")
        states = ["running", "waiting", "stopping", "compacting", "failed"]
        for tid, status in enumerate(states, 11):
            actor = self.hub.session(123, tid)
            actor.snapshot = lambda tid=tid, status=status: TaskView(tid, "demo", "Pi", status)
        await self.tap("运行中")
        self.assertEqual(self.links(), ["14", "13", "12", "11"])
        self.assertIn("等待回答", self.wire.visible(mid))
        self.assertEqual(self.wire.counter, mid)
        await self.send("/center find 数据表格")
        self.assertEqual(self.links(), ["28"])
        self.assertFalse(any(s.backend for s in self.hub.sessions.values()))
        self.assertFalse(any(k == "createForumTopic" for k, _ in self.wire.calls))

    async def test_restart_shortcut_no_mutation_on_browse_and_cancel(self):
        self.bind(11)
        self.bind(28, self.other, "codex")
        self.bind(95, self.project, "pi", chat=456)
        last = self.c.saved["native_last"].copy()
        await self.hub.shutdown()
        self.restart()
        mid = await self.send("/new")
        self.assertIn("Codex", self.wire.visible(mid))
        self.assertIn("数据表格", self.wire.visible(mid))
        self.assertTrue(any("上次" in key for key in self.labels()))
        self.assertIn("28", self.links())
        await self.tap("重选 Agent")
        await self.tap("Pi")
        await self.tap("demo")
        await self.tap("取消")
        self.assertEqual(self.c.saved["native_last"], last)
        await self.send("/new")
        await self.tap("创建对话")
        new = self.hub.session(123, 42)
        self.assertEqual(new.backend_name, "codex")
        self.assertEqual(new.selected_name, self.other.name)
        self.assertIsNone(new.backend)

    async def test_replaced_directory_invalidates_shortcut_and_confirmation(self):
        self.bind(21, self.other)
        mid = await self.send("/new")
        old = self.wire.button(mid, "创建对话")
        self.other.root.rename(self.base / "old")
        self.other.root.mkdir()
        await self.send(click(old, mid))
        self.assertFalse(any(k == "createForumTopic" for k, _ in self.wire.calls))
        mid = await self.send("/new")
        self.assertIn("重新选择", self.wire.visible(mid))
        self.assertIn("Pi", self.labels())
        self.assertNotIn("创建对话", self.labels())
        self.assertNotIn(str(self.base), self.wire.visible(mid))

    async def test_busy_project_preserves_lease_and_shows_owner(self):
        self.bind(21)
        self.bind(22)
        await self.send("现有任务", 21)
        self.assertTrue(self.hub.session(123, 21).lease)
        await self.send("/new")
        self.assertNotIn("创建对话", self.labels())
        self.assertIn("21", self.links())
        self.assertNotIn("22", self.links())
        self.assertTrue(self.hub.session(123, 21).lease)

    async def test_explicit_continuation_uses_original_fifo_and_attachment(self):
        actor = self.bind(21)
        mid = await self.send(upload(False, "合成样表"))
        await self.tap("发送到上次")
        self.assertFalse(self.wire.downloads)
        self.assertIn("示例 21", self.wire.visible(mid))
        self.assertIn("demo", self.wire.visible(mid))
        old = self.wire.button(mid, "确认发送")
        await self.send(click(old, mid))
        await self.send(click(old, mid))
        self.assertEqual(self.wire.downloads, ["file-id"])
        self.assertEqual(sum(k == "prompt" for k, _ in actor.pi.calls), 1)
        self.assertEqual(self.wire.messages[actor.run.card]["message_thread_id"], 21)
        await self.send("后来一条")
        await self.tap("发送到上次")
        await self.tap("确认排队")
        self.assertEqual(list(actor.queue), ["后来一条"])
        self.assertFalse(any(k == "createForumTopic" for k, _ in self.wire.calls))

    async def test_continue_stale_run_or_expiry_does_not_transfer_to_new_task(self):
        actor = self.bind(21)
        await self.send("运行中", 21)
        mid = await self.send(upload())
        await self.tap("发送到上次")
        old = self.wire.button(mid, "确认排队")
        await actor.finish("已完成")
        await self.send(click(old, mid))
        self.assertIsNone(actor.run)
        self.assertFalse(self.wire.downloads)
        await self.send(upload())
        await self.tap("发送到上次")
        text, _ = self.c.dialogs.pending
        self.c.dialogs.pending = (text, 0)
        await self.tap("确认发送")
        self.assertIsNone(actor.run)
        self.assertFalse(self.wire.downloads)

    async def test_first_file_in_user_created_topic_binds_in_place(self):
        await self.send(upload(False, "查看文件"), 51)
        mid = self.c.saved["nav_mid"]
        await self.send(click(self.wire.button(mid, "Pi"), mid), 51)
        await self.send(click(self.wire.button(mid, "demo"), mid), 51)
        self.assertFalse(self.wire.downloads)
        await self.send(click(self.wire.button(mid, "绑定本话题并发送"), mid), 51)
        self.assertEqual(self.wire.downloads, ["file-id"])
        actor = self.hub.session(123, 51)
        self.assertIsNotNone(actor.run)
        self.assertEqual(self.wire.messages[actor.run.card]["message_thread_id"], 51)
        self.assertFalse(any(k == "createForumTopic" for k, _ in self.wire.calls))

    async def test_pending_file_never_rebinds_topic_changed_after_confirmation(self):
        await self.send(upload(), 52)
        mid = self.c.saved["nav_mid"]
        await self.send(click(self.wire.button(mid, "Pi"), mid), 52)
        await self.send(click(self.wire.button(mid, "demo"), mid), 52)
        key = self.wire.button(mid, "绑定本话题并发送")
        actor = self.bind(52, self.other)
        await self.send(click(key, mid), 52)
        self.assertFalse(self.wire.downloads)
        self.assertEqual(actor.project, self.other)
        self.assertIsNone(actor.backend)
        self.assertFalse(any(k == "createForumTopic" for k, _ in self.wire.calls))

    async def test_disabled_agent_and_moved_config_invalidate_previous_preference(self):
        self.bind(24, self.other, "codex")
        self.assertNotIn(str(self.base), str(self.c.saved["native_last"]))
        await self.hub.shutdown()
        self.cfg = replace(self.cfg, backends=("pi",))
        self.restart()
        mid = await self.send("/new")
        self.assertIn("重新选择", self.wire.visible(mid))
        self.assertNotIn("创建对话", self.labels())
        self.assertEqual(self.c.saved["native_last"]["agent"], "codex")
        await self.hub.shutdown()
        self.cfg = replace(self.cfg, backends=("pi", "codex"),
                           projects={self.other.name: replace(self.other, root=self.project.root)})
        self.restart()
        mid = await self.send("/new")
        self.assertIn("重新选择", self.wire.visible(mid))
        self.assertNotIn("创建对话", self.labels())

    async def test_cancel_and_cross_topic_buttons_do_not_misroute(self):
        self.bind(31)
        mid = await self.send(upload())
        await self.tap("发送到上次")
        stale = self.wire.button(mid, "确认发送")
        await self.send(click(stale, mid), 31)
        self.assertFalse(self.wire.downloads)
        await self.tap("取消")
        await self.send(click(stale, mid))
        self.assertFalse(self.wire.downloads)
        self.assertIsNone(self.hub.session(123, 31).backend)
        self.assertFalse(any(k == "createForumTopic" for k, _ in self.wire.calls))

    async def test_expired_input_clears_preview_and_cannot_be_reused(self):
        self.bind(21)
        mid = await self.send(upload(caption="暂存内容"))
        old = self.wire.button(mid, "创建并发送")
        text, _ = self.c.dialogs.pending
        self.c.dialogs.pending = (text, 0)
        await self.c.tick()
        self.assertNotIn("暂存内容", self.wire.visible(mid))
        await self.send(click(old, mid))
        self.assertFalse(self.wire.downloads)
        self.assertFalse(any(k == "createForumTopic" for k, _ in self.wire.calls))

    async def test_replacement_during_creation_never_downloads_or_binds(self):
        self.bind(21)
        await self.send(upload())
        original = self.wire.call

        async def changed(method, **payload):
            if method == "createForumTopic":
                self.project.root.rename(self.base / "moved")
                self.project.root.mkdir()
            return await original(method, **payload)

        self.wire.call = changed
        await self.tap("创建并发送")
        self.assertFalse(self.wire.downloads)
        self.assertFalse(self.hub.session(123, 42).selected)
        self.assertIsNone(self.hub.session(123, 42).backend)
        self.assertEqual(self.c.saved["native_last"]["thread"], 21)
