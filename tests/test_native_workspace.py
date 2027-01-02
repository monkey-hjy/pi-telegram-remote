"""Exercise the native menu, title service events and topic FIFO together."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pi_remote.bridge import Bridge
from pi_remote.dialogs import project_identity
from pi_remote.state import State
from pi_remote.telegram import TelegramError
from pi_remote.topics import TopicHub
from tests.support import FakePi, click, config, message, until
from tests.test_native_dialogs import Wire
from tests.test_topics import routed


def topic_event(name, *, created=False, sender=123):
    msg = message("", owner=sender)["message"]
    msg.pop("text")
    msg["message_id"] = 30
    msg["forum_topic_created" if created else "forum_topic_edited"] = {"name": name}
    return {"message": msg}


class Workspace(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cfg, self.project = config(base)
        self.db = State(self.cfg.state)
        self.addCleanup(self.db.db.close)
        self.tg = Wire()
        self.seq = 0
        self.restart()

    def restart(self):
        self.hub = TopicHub(Bridge(self.cfg, self.db, self.tg, FakePi))
        self.hub.username = "workspace_fixture_bot"
        self.addAsyncCleanup(self.hub.shutdown)
        self.c = self.hub.center(123)
        self.c.save(native_dialogs=True, dedicated=7)

    def bind(self, tid=12):
        s = self.hub.session(123, tid)
        self.c.bind_project(s, self.project, "pi", "排版")
        return s

    async def send(self, event, tid=12):
        self.seq += 1
        if isinstance(event, str):
            event = message(event)
        if "callback_query" in event:
            event["callback_query"]["id"] = f"click-{self.seq}"
        self.hub.submit(dict(routed(tid, event), update_id=self.seq))
        await until(lambda: not self.hub.lanes)
        return self.tg.counter

    async def tap(self, mid, label, tid=12):
        return await self.send(click(self.tg.button(mid, label), mid), tid)

    async def test_native_settings_in_place_no_model_on_browse(self):
        s = self.bind()
        mid = await self.send("/menu")
        self.assertIn("本话题设置", self.tg.visible(mid))
        self.assertIn("模型", str(self.tg.messages[mid]["reply_markup"]))
        await self.tap(mid, "更多设置")
        await self.tap(mid, "返回控制台")
        self.assertEqual(mid, self.tg.counter)
        self.assertFalse(s.backend)
        await self.tap(mid, "项目管理")
        self.assertNotIn(mid, self.tg.messages)
        self.assertIn("选择 Agent", self.tg.visible(self.tg.counter))
        self.assertFalse(s.backend)
        mid = await self.send("/menu")
        await self.tap(mid, "收起")
        self.assertNotIn(mid, self.tg.messages)
        self.assertFalse(s.backend)

    async def test_user_rename_suspends_edits_until_explicit_title(self):
        s = self.bind()
        await self.send(topic_event("其他用户", sender=456))
        await self.send(topic_event("机器人回声", sender=self.tg.bot_id))
        self.assertFalse(s.title_paused)
        await self.send(topic_event("自己命名"))
        self.assertTrue(s.title_paused)
        self.assertEqual(s.topic_name, "自己命名")
        self.assertFalse(s.backend)
        await self.hub.shutdown()
        self.restart()
        s = self.hub.session(123,12)
        self.assertTrue(s.title_paused)
        await self.send("/title 页面复核")
        self.assertFalse(s.title_paused)
        self.assertFalse(s.backend)
        with patch("pi_remote.topic_titles.monotonic", return_value=float("inf")):
            self.hub.titles._tick()
            await until(lambda: not self.hub.titles._jobs)
        edits = [body for method, body in self.tg.calls if method == "editForumTopic"]
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["message_thread_id"],12)
        self.assertEqual(edits[0]["name"], "⚪ Pi · demo · 页面复核 · 空闲")

    async def test_manual_creation_retains_name_without_creating_a_second_topic(self):
        await self.send(topic_event("单元校验", created=True))
        self.assertFalse(self.tg.messages)
        mid = await self.send("检查错字")
        await self.tap(mid, "Pi")
        await self.tap(mid, "demo")
        self.assertIn("单元校验", self.tg.visible(mid))
        await self.tap(mid, "绑定本话题并发送")
        self.assertEqual(self.hub.session(123,12).topic_name,"单元校验")
        self.assertFalse(any(k=="createForumTopic" for k,_ in self.tg.calls))

    async def test_new_topic_starts_with_composed_name_not_prompt(self):
        mid = await self.send("这是用户输入，不可作为标题",7)
        await self.tap(mid,"Pi",7)
        await self.tap(mid,"demo",7)
        await self.tap(mid,"创建并发送",7)
        created = [b for method,b in self.tg.calls if method == "createForumTopic"]
        self.assertEqual(len(created),1)
        self.assertIn("⚪ Pi · demo ·",created[0]["name"])
        self.assertNotIn("用户输入",created[0]["name"])
        self.assertIsNotNone(self.hub.session(123,42).run)

    async def test_recheck_under_destination_lock_rejects_intervening_change(self):
        s = self.bind()
        async with s.lock:
            self.hub.continue_task(s,"不能被发送",s.delivery_guard(),
                                   identity=project_identity(self.project))
            await asyncio.sleep(0)
            s.epoch += 1
        await until(lambda: not self.hub.lanes)
        self.assertFalse(s.backend)
        self.assertIn("未自动重发",self.tg.visible(self.tg.counter))

    async def test_replaced_directory_between_confirmation_and_fifo(self):
        s = self.bind()
        async with s.lock:
            self.hub.continue_task(s,"未发送",s.delivery_guard(),identity=project_identity(self.project))
            self.project.root.rename(self.project.root.with_name("old"))
            self.project.root.mkdir()
        await until(lambda: not self.hub.lanes)
        self.assertFalse(s.backend)
        self.assertIn("目录已变化",self.tg.visible(self.tg.counter))

    async def test_no_transport_retry_of_outdated_status(self):
        from pi_remote.telegram import Telegram
        tg = Telegram("123:fixture", 123)
        with patch.object(tg, "_post", side_effect=TelegramError(429, retry=1)) as call:
            with self.assertRaises(TelegramError):
                await tg.call("editForumTopic", name="示例")
            self.assertEqual(call.call_count,1)
