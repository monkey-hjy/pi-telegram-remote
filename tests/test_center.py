"""Conversation center replay using real routing, no external connections."""

import json
import tempfile
import unittest
import zlib
from dataclasses import replace
from pathlib import Path

from pi_remote.bridge import Bridge
from pi_remote.center import HTML, widget_owner
from pi_remote.state import State
from pi_remote.telegram import TelegramError
from pi_remote.topics import TopicHub
from tests.support import FakePi, click, config, message, until
from tests.test_topics import TopicWire, routed


class CenterReplay(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, self.project = config(base)
        self.cfg = replace(cfg, allowed_users=(123, 456))
        self.db = State(cfg.state)
        self.addCleanup(self.db.db.close)
        self.tg = TopicWire()
        self.seq = 0
        self.restart()

    def restart(self):
        self.hub = TopicHub(Bridge(self.cfg, self.db, self.tg, FakePi))
        self.hub.username = "fixture_test_bot"
        self.center = self.hub.center(123)
        self.addAsyncCleanup(self.hub.shutdown)

    async def send(self, data, thread=0):
        self.seq += 1
        if isinstance(data, str):
            data = message(data)
        if "widget_query" not in data:
            routed(thread, data)
        self.hub.submit(dict(data, update_id=self.seq))
        await until(lambda: not self.hub.lanes)
        return self.tg.counter

    async def tap(self, mid, word, thread=0):
        event = click(self.tg.button(mid, word), mid)
        event["callback_query"]["id"] = f"click-{self.seq}"
        return await self.send(event, thread)

    def widget(self, mid, action="new", **kwargs):
        data = json.loads(self.tg.messages[mid]["chat_data"])
        q = {
            "id": f"query-{self.seq}",
            "type": {"type": "data"},
            "message_id": mid,
            "chat": {"type": "private", "id": 123},
            "from": {"id": 123},
            "data": f"cc:{data['v']}:{action}",
        }
        return {"widget_query": dict(q, **kwargs)}

    async def test_create_choose_name_start_and_update_in_place(self):
        first = await self.send("/start")
        self.assertIn("chat_data", self.tg.messages[first])
        self.assertNotIn("public_data", self.tg.messages[first])
        pick = await self.send(self.widget(first))
        engines = await self.tap(pick, "demo")
        confirm = await self.tap(engines, "Pi")
        prompt = await self.tap(confirm, "修改名称")
        reply = message("检查格式")
        reply["message"]["reply_to_message"] = {"message_id": prompt}
        confirm = await self.send(reply)
        old = self.tg.button(confirm, "创建对话")
        jump = await self.tap(confirm, "创建对话")
        self.assertIn("https://t.me/fixture_test_bot/42", str(self.tg.messages[jump]))
        await self.send(click(old, confirm))
        self.assertEqual(sum(m == "createForumTopic" for m, _ in self.tg.calls), 1)
        s = self.hub.session(123, 42)
        self.assertEqual(s.topic_name, "检查格式")
        self.assertIsNone(s.backend)
        await self.send("only in topic", 42)
        self.assertIsNotNone(s.run)
        await self.send("queued item", 42)
        await self.center.render(0)
        raw = self.tg.messages[first]["chat_data"]
        self.assertIn("排队 1", raw)
        self.assertNotIn("only in topic", raw)
        self.assertNotIn("queued item", raw)
        self.assertEqual(json.loads(raw)["t"][0][:3], [42, 1, "检查格式"])
        await self.send("/title 新名称", 42)
        self.assertEqual(s.topic_name, "新名称")
        self.assertTrue(
            any(m == "editForumTopic" and p["message_thread_id"] == 42 for m, p in self.tg.calls)
        )

    async def test_widget_auth_replay_stale_wrong_owner_and_malformed(self):
        mid = await self.send("/center", 7)
        event = self.widget(mid)
        for override in (
            {"from": {"id": 456}},
            {"type": {"type": "sign_data"}},
            {"widget_id": "shared"},
            {"message_id": True},
            {"data": "界" * 22},
            {"chat": {"id": 123, "type": "group"}},
            {"inline_message_id": "x"},
        ):
            bad = self.widget(mid, **override)
            self.assertIsNone(widget_owner(bad, self.cfg.allowlist))
            await self.send(bad)
        self.assertEqual(self.tg.counter, mid)
        await self.send(self.widget(mid, message_id=mid + 1))
        await self.send(self.widget(mid, chat={"type": "private", "id": 456}, **{"from": {"id": 456}}))
        self.assertEqual(self.tg.counter, mid)
        await self.send(event)
        await self.send(event)
        self.assertEqual(self.tg.counter, mid + 1)
        self.assertEqual(self.tg.messages[mid + 1]["message_thread_id"], 7)
        await self.send(self.widget(mid, "refresh"))
        event["widget_query"]["id"] = "stale"
        await self.send(event)
        self.assertEqual(self.tg.counter, mid + 1)
        self.assertNotIn((456, 7), self.hub.sessions)

    async def test_limits_filters_private_and_paging(self):
        self.assertLessEqual(len(HTML.encode()), 32768)
        self.assertLessEqual(len(zlib.compress(HTML.encode(), 9)), 4096)
        for i in range(1, 37):
            actor = self.hub.session(123, i)
            actor.record_name("🟢" * 23 + str(i))
            actor.result_note = "private"
        self.hub.session(456, 99).record_name("other user")
        mid = await self.send("/center")
        seen = []
        for _ in range(40):
            raw = self.tg.messages[mid]["chat_data"]
            self.assertLessEqual(len(raw.encode()), 1024)
            self.assertNotIn("other user", raw)
            self.assertNotIn("private", raw)
            d = json.loads(raw)
            seen.extend(t[0] for t in d["t"])
            if d["p"] + 1 == d["n"]:
                break
            await self.send(self.widget(mid, "next"))
        self.assertEqual(sorted(seen), list(range(1, 37)))
        await self.send("/center find 未匹配")
        self.assertEqual(self.center.rows(), [])

    async def test_fallback_only_for_definite_rejection_and_busy_project(self):
        def reject(method, body):
            if method == "sendWidget":
                raise TelegramError(400)

        self.tg.fail = reject
        mid = await self.send("/center")
        pick = await self.tap(mid, "新对话")
        engines = await self.tap(pick, "demo")
        confirm = await self.tap(engines, "Pi")
        with self.db.lease(self.project.root):
            notice = await self.tap(confirm, "创建对话")
        self.assertIn("占用", self.tg.visible(notice))
        self.assertFalse(any(m == "createForumTopic" for m, _ in self.tg.calls))

        def unknown(method, body):
            if method == "sendWidget":
                raise TelegramError(0)

        self.tg.fail = unknown
        await self.send("/center")
        self.assertEqual(notice, self.tg.counter)

    async def test_opt_in_pin_recover_no_unthreaded_dispatch(self):
        mid = await self.send("/center setup")
        await self.tap(mid, "确认创建")
        self.assertEqual(self.center.dedicated, 42)
        self.assertEqual(sum(m == "pinChatMessage" for m, _ in self.tg.calls), 1)
        first = self.center.saved["mid"]
        self.assertEqual(self.tg.messages[first]["message_thread_id"], 42)
        await self.hub.shutdown()
        self.restart()
        await self.hub._recover()
        self.assertEqual(self.center.dedicated, 42)
        await self.send("not a prompt")
        await self.send("not a prompt", 42)
        self.assertIsNone(self.hub.session(123, 0).backend)
        self.assertIsNone(self.hub.session(123, 42).backend)
        self.assertEqual(sum(m == "pinChatMessage" for m, _ in self.tg.calls), 1)

    async def test_forced_text_question_supplement_and_late_reply(self):
        await self.send("start")
        s = self.hub.session(123, 0)
        run = s.run
        ask = await self.tap(run.card, "纠正方向")
        await self.send("queue normally")
        reply = message("another approach")
        reply["message"]["reply_to_message"] = {"message_id": ask}
        await self.send(reply)
        await self.send(reply)
        self.assertEqual([k for k, _ in s.pi.calls].count("steer"), 1)
        self.assertEqual(list(s.queue), ["queue normally"])
        s.pi.events.put_nowait(
            {"type": "extension_ui_request", "id": "color", "method": "input", "title": "喜欢的颜色"}
        )
        await until(lambda: s.questions.waiting)
        qid = self.tg.counter
        prompt = await self.tap(qid, "文字回答")
        self.assertTrue(self.tg.messages[prompt]["reply_markup"]["force_reply"])
        answer = message("blue")
        answer["message"]["reply_to_message"] = {"message_id": prompt}
        await self.send(answer)
        await self.send(answer)
        self.assertFalse(s.questions.waiting)
        self.assertEqual(list(s.queue), ["queue normally"])

    async def test_public_plan_workers_and_redacted_history(self):
        await self.send("private request")
        s = self.hub.session(123, 0)
        s.pi.events.put_nowait(
            {
                "type": "task_plan",
                "steps": [
                    {"step": "检查缓存", "status": "completed"},
                    {"step": "采样", "status": "inProgress"},
                ],
            }
        )
        s.pi.events.put_nowait({"type": "subtask", "key": "opaque", "label": "复核", "state": "running"})
        await until(lambda: s.run.activity.workers)
        await s.show_run(s.run)
        text = self.tg.visible(s.run.card)
        self.assertIn("1/2", text)
        self.assertIn("复核", text)
        self.assertNotIn("opaque", text)
        await s.finish("已完成", False)
        stored = str(s.db.get("timeline"))
        self.assertNotIn("private", stored)
        self.assertNotIn("检查缓存", stored)
        self.assertIn("1/2", stored)
        self.assertIn("采样", self.tg.visible(await self.send("/timeline")))
