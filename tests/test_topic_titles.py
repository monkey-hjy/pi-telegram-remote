"""Offline sidebar replay. No real Telegram, CLI or account."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pi_remote.bridge import Bridge, Run
from pi_remote.state import State
from pi_remote.telegram import TelegramError
from pi_remote.topic_titles import TopicTitles, topic_title
from pi_remote.topics import TopicHub
from tests.support import FakePi, config, until
from tests.test_topics import TopicWire


class TitleText(unittest.TestCase):
    def test_short_names_status_time_label_and_length(self):
        self.assertEqual(topic_title("claude", "样例商城", "导出格式", "waiting"),
                         "🟠 Claude Code · 样例商城 · 导出格式 · 待回答")
        self.assertEqual(topic_title("codex", "站点 · 4f6c47dcab", "Codex · 01-12 09:02", "running"),
                         "🔵 Codex · 站点 · 01-12 09:02 · 运行中")
        for status, label in (("done", "已完成"), ("failed", "失败"), ("stopped", "已停止"),
                              ("unsent", "待核实"), ("interrupted", "待核实"),
                              ("stopping", "停止中"), ("compacting", "压缩中"), ("idle", "空闲")):
            title = topic_title("claude", "🐚" * 120, "🔎" * 120, status)
            self.assertTrue(title.endswith(label))
            self.assertIn("Claude Code", title)
            self.assertLessEqual(len(title.encode("utf-16-le")) // 2, 128)

    def test_unsafe_fields_are_replaced_whole_before_truncation(self):
        for label in ("样例站/私有笔记", r"C:\example\item", "作业\u202e命名", "请改 final.csv",
                      "git status", "运行 && 输出", "token=fixture", "abcdeabcdeabcdeabcde",
                      "http://example.invalid", "01234567-89ab-cdef-0123-456789abcdef"):
            with self.subTest(label=label):
                self.assertEqual(topic_title("pi", label, label, "done"),
                                 "🟢 Pi · 项目 · 工作对话 · 已完成")
        self.assertNotIn("invalid-backend", topic_title("invalid-backend", "站点", "", "other"))


class TitleReplay(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, self.project = config(base)
        self.db = State(cfg.state)
        self.addCleanup(self.db.db.close)
        self.tg = TopicWire()
        self.hub = TopicHub(Bridge(replace(cfg, allowed_users=(123, 456)), self.db, self.tg, FakePi))
        self.hub.center(123).save(native_dialogs=True, dedicated=7)
        self.hub.center(456).save(native_dialogs=True)
        self.titles = TopicTitles(self.hub)
        self.now = 100.0
        self.enterContext(patch("pi_remote.topic_titles.monotonic", side_effect=lambda: self.now))

    def bind(self, thread=11, chat=123):
        actor = self.hub.session(chat, thread)
        self.hub.center(chat).bind_project(actor, self.project, "pi", "整理文档")
        return actor

    def edits(self):
        self.assertTrue(all(k == "editForumTopic" for k, _ in self.tg.calls))
        return [body for _, body in self.tg.calls]

    async def advance(self, seconds=10):
        self.now += seconds
        self.titles._tick()
        await asyncio.sleep(0)  # let non-blocking fake calls run

    async def test_only_watched_bound_native_topics(self):
        a = self.bind()
        for s in (self.bind(0), self.bind(7), self.hub.session(123, 22)):
            self.titles.watch(s)
        self.hub.center(456).save(native_dialogs=False)
        self.titles.watch(self.bind(11, 456))
        a.run = Run("test-run", "私密提示词")
        await self.advance()
        self.assertFalse(self.edits())
        self.titles.watch(a)
        await self.advance()
        self.assertEqual(self.edits(), [dict(chat_id=123, message_thread_id=11,
                                             name="🔵 Pi · demo · 整理文档 · 运行中")])
        a.run.phase = "读取私有文件"
        self.titles.watch(a)
        await self.advance()
        self.assertEqual(len(self.edits()), 1)
        a.run = None
        a.last_result = ["已完成", "不要暴露的正文", 15, 100]
        await self.advance()
        self.assertEqual(self.edits()[-1]["name"], "🟢 Pi · demo · 整理文档 · 已完成")

    async def test_initial_title_debounces_bursts_and_preserves_user_title(self):
        a = self.bind()
        self.titles.watch(a, initial=topic_title("pi", "demo", "整理文档", "idle"))
        await self.advance()
        self.assertFalse(self.edits())
        a.run = Run("sample", "秘密")
        await self.advance()
        a.run.stopping = True
        await self.advance(0.1)
        a.run = None
        a.last_result = ["已停止", "", 1, 100]
        await self.advance(0.2)
        self.assertEqual(len(self.edits()), 1)
        await self.advance()
        self.assertEqual(len(self.edits()), 2)
        self.assertTrue(self.edits()[-1]["name"].endswith("已停止"))
        a.title_paused = True
        self.titles.pause(a)
        self.titles.watch(a)
        a.last_result = None
        await self.advance()
        self.assertEqual(len(self.edits()), 2)
        a.title_paused = False
        a.record_name("新名称")
        self.titles.watch(a)
        await self.advance()
        self.assertIn("新名称", self.edits()[-1]["name"])

    async def test_flood_control_preserves_latest_state_and_no_sensitive_payload(self):
        a, b = self.bind(), self.bind(chat=456)
        self.titles.watch(a)
        self.titles.watch(b)
        a.run = Run("test-run", "隐藏")
        a.topic_name = ""
        a.questions._pending.append(object())

        def fail(_, body):
            if body["chat_id"] == 123:
                raise TelegramError(429, "limited", retry=55)

        self.tg.fail = fail
        await self.advance()
        self.assertEqual({x["chat_id"] for x in self.edits()}, {123, 456})
        self.assertIn("工作对话 · 待回答", self.edits()[0]["name"])
        self.tg.fail = None
        a.questions._pending.clear()
        self.titles.watch(a)
        await self.advance(54)
        self.assertEqual(len(self.edits()), 2)
        a.run = None
        a.last_result = ["失败", "不可见正文", 1, 100]
        await self.advance(2)
        self.assertEqual(len(self.edits()), 3)
        self.assertTrue(self.edits()[-1]["name"].endswith("失败"))
        self.assertEqual(self.edits()[-1]["chat_id"], 123)

    async def test_not_modified_permanent_error_and_ambiguous_timeout(self):
        a = self.bind()
        self.titles.watch(a)
        failure = TelegramError(400, "TOPIC_NOT_MODIFIED")

        def fail(*_):
            raise failure

        self.tg.fail = fail
        await self.advance()
        await self.advance(100)
        self.assertEqual(len(self.edits()), 1)
        a.run = Run("sample", "私密文本")
        failure = TimeoutError()
        await self.advance()
        await self.advance(100)  # do not repeat an ambiguous edit
        self.assertEqual(len(self.edits()), 2)
        a.run.stopping = True
        failure = TelegramError(403, "denied")
        await self.advance(100)
        self.assertEqual(len(self.edits()), 3)
        a.run = None
        self.titles.watch(a)
        await self.advance(600)
        self.assertEqual(len(self.edits()), 3)

    async def test_in_flight_edits_do_not_hold_other_topics_and_converge(self):
        held = asyncio.Event()
        released = asyncio.Event()
        first, other = self.bind(), self.bind(12)
        original = self.tg.call

        async def slow(method, **body):
            if body["message_thread_id"] == first.thread and not held.is_set():
                held.set()
                await released.wait()
            return await original(method, **body)

        self.tg.call = slow
        self.titles.watch(first)
        self.titles.watch(other)
        await self.advance()
        await until(held.is_set)
        self.assertEqual([entry["message_thread_id"] for entry in self.edits()], [12])
        self.assertFalse(first.lock.locked())
        self.titles.pause(first)
        self.titles.watch(first)
        first.run = Run("next", "隐藏")
        await self.advance()
        first.run = None
        first.last_result = ["已完成", "不可见", 1, 100]
        await self.advance()
        self.assertEqual(len(self.edits()), 1)
        released.set()
        await until(lambda: len(self.edits()) == 2)
        await self.advance()
        self.assertEqual(len(self.edits()), 3)
        self.assertTrue(self.edits()[-1]["name"].endswith("已完成"))

    async def test_bad_legacy_snapshot_and_detached_actor_are_isolated(self):
        broken, valid = self.bind(11), self.bind(12)
        broken.last_result = ["已完成"]
        self.titles.watch(broken)
        self.titles.watch(valid)
        await self.advance()
        self.assertEqual([entry["message_thread_id"] for entry in self.edits()], [12])
        broken.last_result = None
        self.hub.sessions.pop((123, 11))
        await self.advance(90)
        self.assertEqual(len(self.edits()), 1)

    async def test_run_cancel_drains_inflight_without_new_edits(self):
        actor = self.bind()
        held, stopped = asyncio.Event(), asyncio.Event()

        async def block(*args, **kwargs):
            held.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.tg.call = block
        self.titles.watch(actor)
        self.now += 30
        runner = asyncio.create_task(self.titles.run())
        await until(held.is_set)
        runner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await runner
        self.assertTrue(stopped.is_set())
