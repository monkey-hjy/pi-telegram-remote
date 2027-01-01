"""Synthetic topic-local Telegram cards, native responders and time. No Bot or CLI."""

import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pi_remote.config import Refused
from pi_remote.questions import QuestionInbox
from pi_remote.state import State
from pi_remote.telegram import TelegramError
from pi_remote.ui import Button, Panels
from tests.support import FakeTelegram


def question(text="选哪种颜色？", labels=("蓝", "红"), *, multiple=False, free_text=False):
    return {
        "text": text, "options": [(label, f"说明 {i}") for i, label in enumerate(labels, 1)],
        "multiple": multiple, "free_text": free_text,
    }


def event(*questions, **fields):
    return {"type": "user_question", "questions": list(questions), "respond": AsyncMock(), **fields}


def reply(mid):
    return {"reply_to_message": {"message_id": mid}}


class Topic:
    """The Bridge side of the interface, with real Panels over a fake transport."""

    def __init__(self, thread=7, db=None):
        self.wire = FakeTelegram()
        self.tg = self.wire.for_topic(123, thread)
        self.ui = Panels(self.tg)
        self.db = db
        self.inbox = QuestionInbox(self)
        self.bot_username = "fixture_bot"
        self.run = SimpleNamespace(id="run", card=42, stopping=False)

    async def panel(self, text, rows, mid=None):
        return await self.ui.show(0, text, rows, mid)

    def button(self, mid, label):
        return self.ui.resolve(self.wire.button(mid, label), mid, 0)

    async def tap(self, mid, label):
        return await self.inbox.on_callback(self.button(mid, label), mid)


class Questions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.topic = Topic()
        self.inbox = self.topic.inbox
        self.tg = self.topic.wire

    async def test_interleaved_topics_equal_ids_and_buttons_are_not_interchangeable(self):
        other = Topic(8)
        self.assertIs(self.inbox.waiting, False)
        with self.assertRaises(AttributeError):
            self.inbox.waiting = True
        label = "  湖蓝（推荐）  "
        color = question(labels=(label, "红"), free_text=True)
        a = event(color, question("请写说明", (), free_text=True))
        b = event(color)
        async with asyncio.timeout(1):
            await asyncio.gather(self.inbox.offer(a), other.inbox.offer(b))
        self.assertIs(self.inbox.waiting, True)
        mid = self.tg.counter
        self.assertEqual(mid, other.wire.counter)
        self.assertNotEqual(mid, self.topic.run.card)
        for topic, thread in ((self.topic, 7), (other, 8)):
            [(method, payload)] = topic.wire.calls
            self.assertEqual(method, "sendRichMessage")
            self.assertEqual((payload["chat_id"], payload["message_thread_id"]), (123, thread))
            self.assertFalse(payload.get("disable_notification"))
            self.assertIn("说明 1", topic.wire.visible(mid))
        self.assertIn("1/2", self.tg.visible(mid))
        self.assertNotIn("请写说明", self.tg.visible(mid))
        key = self.tg.button(mid, "湖蓝")
        self.assertNotIn("湖蓝", key)
        self.assertLessEqual(len(key.encode()), 64)
        button = self.topic.button(mid, "湖蓝")
        self.assertEqual(button, other.button(mid, "湖蓝"))
        self.assertTrue(await other.inbox.on_callback(button, mid))
        self.assertTrue(await self.inbox.on_callback(button, mid + 1))
        self.assertFalse(await self.inbox.on_callback(Button("停止", "stop"), mid))
        self.assertFalse(await self.inbox.on_callback({}, mid))
        self.assertTrue(await self.inbox.on_callback(Button("蓝", "question", []), mid))
        b["respond"].assert_not_awaited()
        color["options"][0] = ("后来修改的标签", "")
        self.assertTrue(await self.inbox.on_callback(button, mid))
        current = self.tg.counter
        self.assertNotEqual(current, mid)
        self.assertIn("2/2", self.tg.visible(current))
        self.assertNotIn("湖蓝", self.tg.visible(mid))
        with self.assertRaises(Refused):
            self.topic.ui.resolve(key, mid, 0)
        self.assertTrue(await self.inbox.on_callback(button, mid))
        self.assertTrue(await self.inbox.on_message(reply(mid), "上一题的迟到内容"))
        a["respond"].assert_not_awaited()
        self.assertTrue(await other.tap(mid, "红"))
        b["respond"].assert_awaited_once_with([["红"]])
        self.assertFalse(other.inbox.waiting)
        self.assertTrue(self.inbox.waiting)
        self.assertTrue(await self.inbox.on_message(reply(current), "只发给原生请求\n第二行"))
        a["respond"].assert_awaited_once_with([[label], ["只发给原生请求\n第二行"]])
        self.assertFalse(self.inbox.waiting)
        self.assertNotIn("只发给原生请求", str(self.tg.calls))
        self.assertEqual(self.tg.messages[current]["reply_markup"]["inline_keyboard"], [])

    async def test_multi_select_pages_rekey_every_button_and_keep_original_order(self):
        q = question("包含哪些章节？", ("序言", "背景", "设计", "正文", "测试", "附录", "索引"), multiple=True)
        e = event(q)
        await self.inbox.offer(e)
        mid = self.tg.counter
        self.assertIn("多选", self.tg.visible(mid))
        await self.topic.tap(mid, "确认选择")
        e["respond"].assert_not_awaited()
        toggle = self.topic.button(mid, "正文")
        old_key = self.tg.button(mid, "序言")
        await self.inbox.on_callback(toggle, mid)
        await self.inbox.on_callback(toggle, mid)  # replay, not a second toggle
        with self.assertRaises(Refused):
            self.topic.ui.resolve(old_key, mid, 0)
        self.assertIn("☑", self.topic.button(mid, "正文").text)
        await self.topic.tap(mid, "下一页")
        self.assertIn("索引", self.tg.visible(mid))
        await self.topic.tap(mid, "索引")
        await self.topic.tap(mid, "上一页")
        await self.topic.tap(mid, "背景")
        await self.topic.tap(mid, "背景")  # intentional deselection with the new ticket
        await self.topic.tap(mid, "序言")
        e["respond"].assert_not_awaited()
        confirm = self.topic.button(mid, "确认选择")
        await self.inbox.on_callback(confirm, mid)
        await self.inbox.on_callback(confirm, mid)
        e["respond"].assert_awaited_once_with([["序言", "正文", "索引"]])
        self.assertFalse(self.topic.ui.keys)
        self.assertNotIn("序言", self.tg.visible(mid))

    async def test_long_labels_have_full_numbered_captions_in_plain_mode(self):
        self.topic.tg.simple = True
        labels = ("🌿" * 700 + "甲", "🌿" * 700 + "乙")
        e = event(question("📕" * 600, labels, free_text=True))
        await self.inbox.offer(e)
        mid = self.tg.counter
        self.assertIn(labels[0], self.tg.visible(mid))
        self.assertIn("/answer", self.tg.visible(mid))
        await self.topic.tap(mid, "下一页")
        self.assertIn(labels[1], self.tg.visible(mid))
        self.assertLessEqual(len(self.tg.visible(mid).encode("utf-16-le")) // 2, 3980)
        await self.topic.tap(mid, "2.")
        e["respond"].assert_awaited_once_with([[labels[1]]])

    async def test_message_routing_does_not_consume_tasks_or_other_commands(self):
        for cmd in ("/answer", "/answer 没有目标", "/ANSWER@Fixture_Bot 内容"):
            self.assertTrue(await self.inbox.on_message({}, cmd))
            self.assertIn("没有待回答", self.tg.visible(self.tg.counter))
        self.assertFalse(await self.inbox.on_message({}, "/cancel"))
        self.assertFalse(await self.inbox.on_message(reply(22), "/cancel"))
        e = event(question(), question("其他颜色？", multiple=True, free_text=True))
        await self.inbox.offer(e)
        first = self.tg.counter
        for text in ("/stop", "/menu", "/release", "/review foo", "/answering", "/cancelled"):
            self.assertFalse(await self.inbox.on_message(reply(first), text))
        self.assertFalse(await self.inbox.on_message({}, "普通排队任务"))
        self.assertFalse(await self.inbox.on_message(reply(22), "回复其他消息"))
        for msg, text in (({}, "/answer 红"), (reply(first), "蓝")):
            self.assertTrue(await self.inbox.on_message(msg, text))
            self.assertIn("按钮", self.tg.visible(self.tg.counter))
        await self.topic.tap(first, "蓝")
        second = self.tg.counter
        self.assertIn("/answer", self.tg.visible(second))
        await self.topic.tap(second, "红")
        self.assertTrue(await self.inbox.on_message({}, "/answer"))
        self.assertTrue(await self.inbox.on_message({"message_id": first}, "/answer 旧答案"))
        self.assertTrue(await self.inbox.on_message(reply(first), "/cancel"))
        self.assertTrue(await self.inbox.on_message(reply(first), "/answer 已迟到"))
        e["respond"].assert_not_awaited()
        self.assertTrue(await self.inbox.on_message({}, "/answer@fixture_bot  橙色\n自填"))
        e["respond"].assert_awaited_once_with([["蓝"], ["橙色\n自填"]])
        self.assertTrue(await self.inbox.on_message(reply(second), "迟到回复"))
        self.assertNotIn("迟到回复", str(self.tg.calls))
        self.assertTrue(await self.inbox.on_message({}, "/answer 重复"))
        e["respond"].assert_awaited_once()

    async def test_foreign_reply_metadata_and_repeated_text_cannot_authorize_a_question(self):
        e = event(question("说明一", (), free_text=True), question("说明二", (), free_text=True))
        await self.inbox.offer(e)
        mid = self.tg.counter
        for extra in ({"chat": {"id": 456}}, {"from": {"id": 456}}, {"message_thread_id": 8}):
            msg = {"reply_to_message": {"message_id": mid, **extra}}
            self.assertTrue(await self.inbox.on_message(msg, "不是这张卡"))
        self.assertTrue(await self.inbox.on_message({}, "/answer@foreign_bot 不能误投"))
        self.assertEqual(self.topic.button(mid, "取消问答").op, "question")
        msg = {"message_id": 500}
        self.assertTrue(await self.inbox.on_message(msg, "/answer 甲"))
        next_mid = self.tg.counter
        self.assertTrue(await self.inbox.on_message(msg, "/answer 甲"))
        e["respond"].assert_not_awaited()
        target = {**self.tg.receipt(next_mid), "from": {"id": self.tg.bot_id}, "message_thread_id": 7}
        self.assertTrue(await self.inbox.on_message({"reply_to_message": target}, "乙"))
        e["respond"].assert_awaited_once_with([["甲"], ["乙"]])

    async def test_two_simultaneous_requests_require_target_and_cancel_independently(self):
        one, two = (event(question(f"说明 {i}", (), free_text=True)) for i in range(2))
        await self.inbox.offer(one)
        first = self.tg.counter
        await self.inbox.offer(one)  # duplicate in-flight event
        self.assertEqual(first, self.tg.counter)
        await self.inbox.offer(two)
        second = self.tg.counter
        self.assertNotEqual(first, second)
        for cmd in ("/answer 内容", "/cancel"):
            self.assertTrue(await self.inbox.on_message({}, cmd))
            self.assertIn("对应", self.tg.visible(self.tg.counter))
        one["respond"].assert_not_awaited()
        two["respond"].assert_not_awaited()
        self.assertTrue(await self.inbox.on_message(reply(second), "/answer 第二条"))
        self.assertTrue(self.inbox.waiting)
        self.assertTrue(await self.inbox.on_message({}, "/cancel@fixture_bot"))
        await self.inbox.cancel()
        self.assertFalse(self.inbox.waiting)
        one["respond"].assert_awaited_once_with(None)
        two["respond"].assert_awaited_once_with([["第二条"]])
        self.assertIn("已取消", self.tg.visible(first))

    async def test_cancel_partial_request_and_stop_all_without_touching_other_panels(self):
        control = await self.topic.panel("控制台", [[Button("菜单", "home")]])
        partial = event(question(), question())
        await self.inbox.offer(partial)
        await self.topic.tap(self.tg.counter, "红")
        await self.topic.tap(self.tg.counter, "取消问答")
        partial["respond"].assert_awaited_once_with(None)
        events = [event(question()) for _ in range(3)]
        for e in events:
            await self.inbox.offer(e)
        old_mid = self.tg.counter
        old = self.topic.button(old_mid, "蓝")
        self.topic.run.stopping = True
        await self.inbox.cancel()
        self.topic.run = None
        await self.inbox.cancel()
        self.assertTrue(await self.inbox.on_callback(old, old_mid))
        self.assertTrue(await self.inbox.on_message(reply(old_mid), "迟到"))
        for e in events:
            e["respond"].assert_awaited_once_with(None)
        self.assertFalse(self.inbox.waiting)
        self.assertEqual(self.topic.button(control, "菜单").op, "home")
        self.assertEqual(len(self.topic.ui.keys), 1)

    async def test_expiry_checked_between_ticks_and_not_extended_by_new_question(self):
        with patch("pi_remote.questions.time") as clock:
            clock.monotonic.return_value = 10
            a = event(question(), question(), timeout=1.25)
            b = event(question(free_text=True), timeout=3)
            await self.inbox.offer(a)
            first = self.tg.counter
            await self.inbox.offer(b)
            second = self.tg.counter
            clock.monotonic.return_value = 11
            await self.topic.tap(first, "红")
            last = self.tg.counter
            clock.monotonic.return_value = 11.25
            await self.topic.tap(last, "蓝")
            self.assertIn("过期", self.tg.visible(last))
            self.assertTrue(self.inbox.waiting)
            a["respond"].assert_awaited_once_with(None)
            b["respond"].assert_not_awaited()
            clock.monotonic.return_value = 13
            await self.inbox.expire()
            await self.inbox.expire()
            self.assertFalse(self.inbox.waiting)
            self.assertTrue(await self.inbox.on_message(reply(second), "超时回答"))
            b["respond"].assert_awaited_once_with(None)

    async def test_revocation_before_during_and_after_show_never_calls_native_response(self):
        for check in (lambda: False, Mock(side_effect=ValueError("合成错误")), AsyncMock(), "bad"):
            e = event(question(), valid=check)
            await self.inbox.offer(e)
            e["respond"].assert_not_awaited()
        self.assertFalse(self.tg.calls)
        check = Mock(return_value=True)
        e = event(question(), valid=check)
        self.tg.fail = lambda *_: setattr(check, "return_value", False)
        await self.inbox.offer(e)
        self.assertFalse(self.inbox.waiting)
        self.assertIn("失效", self.tg.visible(self.tg.counter))
        self.tg.fail = None
        e["respond"].assert_not_awaited()
        for action in ("callback", "reply", "tick", "cancel"):
            check = Mock(return_value=True)
            e = event(question(free_text=True), valid=check)
            await self.inbox.offer(e)
            mid = self.tg.counter
            check.return_value = False
            if action == "callback":
                await self.topic.tap(mid, "蓝")
            elif action == "reply":
                self.assertTrue(await self.inbox.on_message(reply(mid), "回答"))
            elif action == "tick":
                await self.inbox.expire()
            else:
                await self.inbox.cancel()
            self.assertFalse(self.inbox.waiting)
            self.assertFalse(self.topic.ui.keys)
            e["respond"].assert_not_awaited()

    async def test_no_live_run_or_replacement_run_cannot_receive_answers(self):
        run = self.topic.run
        for invalid in (None, SimpleNamespace(id="other", stopping=True)):
            self.topic.run = invalid
            e = event(question())
            await self.inbox.offer(e)
            e["respond"].assert_awaited_once_with(None)
        self.assertFalse(self.tg.calls)
        self.topic.run = run
        e = event(question())
        await self.inbox.offer(e)
        self.topic.run = SimpleNamespace(id="replacement")
        await self.topic.tap(self.tg.counter, "蓝")
        self.assertFalse(self.inbox.waiting)
        e["respond"].assert_awaited_once_with(None)

    async def test_unknown_sensitive_or_incomplete_questions_never_reach_telegram(self):
        for bad in (None, [], {}, {"type": "approval"}, event(question(), respond=None)):
            await self.inbox.offer(bad)
        hidden = "123456" + ":" + "x" * 32
        bad_questions = [None, [], [None], [question(labels=())], [question("  ")], [question("甲" * 70000)],
                         [question("请输入密码")], [question(labels=("批准", "拒绝"))],
                         [question(), {**question(), "isSecret": True}],
                         [{**question(), "multiple": 1}], [{**question(), "free_text": "true"}]]
        for options in (["ab"], [("", "")], [(1, "")], [("红", None)], [("红", ""), (" 红 ", "")],
                        [("甲" * 2000, "")], [("Bearer\n" + "x" * 32, "")], [(hidden, "")],
                        [("选项", "说明" * 100 + hidden)], [("红\u202e", "")]):
            bad_questions.append([{**question(), "options": options}])
        for fields in ([{"questions": q} for q in bad_questions]
                       + [{"timeout": t} for t in (0, -1, True, "60", float("nan"), float("inf"))]
                       + [{"approval": True}]):
            e = event(question(), **fields)
            await self.inbox.offer(e)
            e["respond"].assert_awaited_once_with(None)
        self.assertFalse(self.inbox.waiting)
        self.assertFalse(self.tg.calls)

    async def test_restart_retains_only_card_ids_not_bodies_answers_or_authority(self):
        store = State(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(store.db.close)
        db = store.for_topic(123, 123, 7)
        topic = Topic(db=db)
        e = event(question("合成问题", (), free_text=True))
        await topic.inbox.offer(e)
        mid = topic.wire.counter
        self.assertEqual(db.get("question_cards"), [mid])
        restarted = Topic(db=db)
        self.assertFalse(restarted.inbox.waiting)
        self.assertTrue(await restarted.inbox.on_message(reply(mid), "迟到消息"))
        self.assertFalse(restarted.ui.keys)
        self.assertFalse(await Topic(8, store.for_topic(123, 123, 8)).inbox.on_message(reply(mid), "普通消息"))
        self.assertTrue(await topic.inbox.on_message({}, "/answer 合成答案"))
        e["respond"].assert_awaited_once_with([["合成答案"]])
        rows = store.db.execute("SELECT k, v FROM kv").fetchall()
        self.assertNotIn("合成", str(rows))
        self.assertNotIn("合成答案", str(topic.wire.calls))

    async def test_missing_send_receipt_cancels_once_and_untracked_replies_are_not_tasks(self):
        original = self.tg.call

        async def lost(method, **params):
            await original(method, **params)
            raise TelegramError(0)

        for simple in (True, False):
            self.topic.tg.simple = simple
            e = event(question(free_text=True))
            before = self.tg.counter
            with patch.object(self.tg, "call", lost):
                await self.inbox.offer(e)
            mid = self.tg.counter
            self.assertEqual(mid, before + 1)
            self.assertFalse(self.inbox.waiting)
            self.assertFalse(self.topic.ui.keys)
            msg = {"reply_to_message": self.tg.receipt(mid)}
            self.assertTrue(await self.inbox.on_message(msg, "回执丢失"))
            e["respond"].assert_awaited_once_with(None)

    async def test_failed_edit_or_native_write_is_never_retried_or_logged(self):
        def fail_edit(method, _):
            if method.startswith("edit"):
                raise TelegramError(429)

        self.tg.fail = fail_edit
        e = event(question(multiple=True))
        await self.inbox.offer(e)
        await self.topic.tap(self.tg.counter, "红")
        e["respond"].assert_awaited_once_with(None)
        self.assertFalse(self.topic.ui.keys)
        e = event(question())
        await self.inbox.offer(e)
        mid = self.tg.counter
        old = self.topic.button(mid, "蓝")
        await self.inbox.on_callback(old, mid)
        await self.inbox.on_callback(old, mid)
        await self.inbox.cancel()
        e["respond"].assert_awaited_once_with([["蓝"]])
        self.assertFalse(self.topic.ui.keys)

        self.tg.fail = None
        e = event(question("待输入的合成问题", (), free_text=True))
        e["respond"].side_effect = OSError("包含原始回答的异常")
        with self.assertNoLogs(level="WARNING"):
            await self.inbox.offer(e)
            mid = self.tg.counter
            self.assertTrue(await self.inbox.on_message({}, "/answer password=" + "x" * 30))
            e["respond"].assert_not_awaited()
            self.assertTrue(await self.inbox.on_message(reply(mid), "原始回答"))
            await self.inbox.cancel()
        e["respond"].assert_awaited_once_with([["原始回答"]])
        self.assertIn("未确认", self.tg.visible(mid))
        self.assertNotIn("原始回答", str(self.tg.calls))
        self.assertNotIn("x" * 30, str(self.tg.calls))
        self.assertNotIn("合成问题", self.tg.visible(mid))

    async def test_stalled_io_is_bounded_and_answer_commands_stay_consumed(self):
        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        e = event(question())
        e["respond"].side_effect = hang
        with (patch("pi_remote.questions._PANEL_TIMEOUT", 0), patch("pi_remote.questions._WRITE_TIMEOUT", 0),
              patch("pi_remote.questions._NOTICE_TIMEOUT", 0), patch.object(self.topic, "panel", hang),
              patch.object(self.topic.tg, "card", hang)):
            async with asyncio.timeout(1):
                await self.inbox.offer(e)
                self.assertFalse(self.inbox.waiting)
                self.assertTrue(await self.inbox.on_message({}, "/answer 迟到"))
        e["respond"].assert_awaited_once_with(None)
