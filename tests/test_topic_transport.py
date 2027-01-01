"""Synthetic private updates and outbound Bot API calls; never contact Telegram."""

import asyncio
import unittest
from unittest.mock import patch

from pi_remote.telegram import Telegram, TelegramError, private_route
from tests.support import FakeTelegram, click, message


def events():
    """The clicker, not the sender of the card, is the callback's author."""
    update = message("查看进度")
    msg = update["message"]
    yield update, msg, msg["from"]
    update = click("ticket", 61)
    query = update["callback_query"]
    yield update, query["message"], query["from"]


class PrivateRoute(unittest.TestCase):
    def test_plain_chat_topic_with_and_without_flag_and_second_user(self):
        for update, msg, user in events():
            self.assertEqual(private_route(update, (123,)), (123, 0))
            msg["message_thread_id"] = 7
            self.assertEqual(private_route(update, (123,)), (123, 7))
            msg["is_topic_message"] = True
            user["is_bot"] = False
            self.assertEqual(private_route(update, (123,)), (123, 7))
            msg["chat"]["id"] = user["id"] = 456
            self.assertIsNone(private_route(update, (123,)))
            self.assertEqual(private_route(update, {123, 456}), (456, 7))

    def test_reply_target_is_not_a_route(self):
        update = message("回复")
        msg = update["message"]
        msg["reply_to_message"] = {"message_id": 42}
        self.assertEqual(private_route(update, (123,)), (123, 0))
        with patch.dict(msg["reply_to_message"], chat={"type": "private", "id": 456}):
            self.assertIsNone(private_route(update, (123, 456)))
        msg["reply_to_message"]["chat"] = msg["chat"]
        msg["message_thread_id"] = 9
        self.assertEqual(private_route(update, (123,)), (123, 9))
        msg["reply_to_message"]["message_thread_id"] = 8
        self.assertIsNone(private_route(update, (123,)))
        msg["reply_to_message"]["message_thread_id"] = 9
        msg["is_topic_message"] = True
        self.assertEqual(private_route(update, (123,)), (123, 9))
        del msg["message_thread_id"]
        self.assertIsNone(private_route(update, (123,)))
        del msg["is_topic_message"]
        self.assertIsNone(private_route(update, (123,)))
        del msg["reply_to_message"]
        msg["external_reply"] = {"message_id": 99, "chat": {"id": -123, "type": "channel"}}
        self.assertEqual(private_route(update, (123,)), (123, 0))

    def test_bad_topic_metadata_never_falls_back_to_plain_chat(self):
        for bad in (True, False, 0, -1, "7", 7.0, None, [], 2**31):
            for update, msg, _ in events():
                with self.subTest(thread=bad, kind=next(iter(update))):
                    msg["message_thread_id"] = bad
                    self.assertIsNone(private_route(update, (123,)))
                    msg["is_topic_message"] = True
                    self.assertIsNone(private_route(update, (123,)))
        for flag in (True, "true", 1, None):
            for update, msg, _ in events():
                msg["is_topic_message"] = flag
                self.assertIsNone(private_route(update, (123,)))
        for update, msg, _ in events():
            msg.update(is_topic_message=False, message_thread_id=7)
            self.assertIsNone(private_route(update, (123,)))

    def test_private_human_author_only(self):
        for update, msg, user in events():
            msg["message_thread_id"] = 7
            for invalid in ({"id": 456}, {"id": 123.0}, {"is_bot": True}, {"is_bot": 0}):
                with patch.dict(user, invalid):
                    self.assertIsNone(private_route(update, (123, 456)))
            for invalid in (
                {"chat": None}, {"chat": {"id": 123, "type": "supergroup"}},
                {"chat": {"id": 456, "type": "private"}}, {"sender_chat": {"id": 123}},
                {"via_bot": {"id": 321}}, {"business_connection_id": "separate"},
                {"direct_messages_topic": {"topic_id": 9}},
            ):
                with patch.dict(msg, invalid):
                    self.assertIsNone(private_route(update, (123, 456)))
        for uid, cid in ((True, 1), (1, True), (-1, -1), (0, 0)):
            self.assertIsNone(private_route(message("x", uid, cid), (1, -1, 0)))
        self.assertIsNone(private_route(message("x", 1, 1), (True, 1.0)))

    def test_malformed_or_unsupported_updates_are_ignored(self):
        for update in (
            None, [], {}, {"message": None}, {"callback_query": True},
            {"edited_message": message("x")["message"]}, {**message("x"), **click("x", 1)},
            {"message": {"text": "x", "from": None}}, message(None), message(["x"]),
            message("\n  "), message("\ud800"), message("x", kind="group"),
            {"message": {**message("x")["message"], "message_id": False}},
        ):
            self.assertIsNone(private_route(update, (123,)))

    def test_callback_requires_an_accessible_card_and_valid_button_data(self):
        update = click("🐒" * 16, 61)
        cb = update["callback_query"]
        msg = cb["message"]
        msg.update(date=10, message_thread_id=7)
        msg["from"] = {"id": 321, "is_bot": True}
        self.assertEqual(private_route(update, (123,)), (123, 7))
        for invalid in (
            {"inline_message_id": "inline"}, {"message": None}, {"from": None},
            {"data": None}, {"data": "  "}, {"data": "🐒" * 17}, {"game_short_name": "game"},
            {"id": 1}, {"id": ""},
        ):
            with patch.dict(cb, invalid):
                self.assertIsNone(private_route(update, (123,)))
        for mid in (0, -1, True, "61", None):
            with patch.dict(msg, message_id=mid):
                self.assertIsNone(private_route(update, (123,)))
        # An InaccessibleMessage carries chat and message IDs but loses its topic.
        with patch.dict(msg, chat=msg["chat"], message_id=61, date=0, clear=True):
            self.assertIsNone(private_route(update, (123,)))


class TopicTransport(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("offline")))
        self.tg = FakeTelegram()

    async def test_parallel_views_share_only_transport_and_bot_identity(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.tg.call

        async def paused(method, **body):
            if (body.get("chat_id"), body.get("message_thread_id")) == (123, 7):
                entered.set()
                await release.wait()
            return await original(method, **body)

        self.tg.call = paused
        a = self.tg.for_topic(123, 7)
        b = self.tg.for_topic(123, 8)
        other = self.tg.for_topic(456, 7)
        plain = self.tg.for_topic(456, 0)
        self.assertIsInstance(a, Telegram)
        self.tg.bot_id = (await self.tg.call("getMe"))["id"]
        self.assertEqual(a.bot_id, 901234)
        self.assertEqual((a.owner, other.owner, self.tg.owner), (123, 456, 123))
        a.widgets.add(88)
        self.assertFalse(b.widgets or self.tg.widgets or self.tg.for_topic(123, 7).widgets)
        b.simple = True
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(a.card("甲"))
            await entered.wait()
            second = await b.card("乙")
            third = await other.card("丙")
            fourth = await plain.card("普通")
            self.assertFalse(first.done())
            release.set()
        for mid, chat, thread in (
            (first.result(), 123, 7), (second, 123, 8), (third, 456, 7), (fourth, 456, 0),
        ):
            body = self.tg.messages[mid]
            self.assertEqual(body["chat_id"], chat)
            self.assertEqual(body.get("message_thread_id"), thread or None)
            self.assertEqual("text" in body, mid == second)
        self.assertNotIn("message_thread_id", self.tg.messages[fourth])
        self.assertFalse(self.tg.simple)
        self.assertEqual(self.tg.owner, 123)

    async def test_cards_drafts_edits_legacy_widgets_pin_and_delete(self):
        view = self.tg.for_topic(456, 7)
        mid = await view.card("进度", [[{"text": "停止", "callback_data": "ticket"}]])
        self.assertEqual(self.tg.button(mid, "停止"), "ticket")
        await view.call(
            "sendRichMessageDraft", chat_id=456, draft_id=mid,
            rich_message={"blocks": [{"type": "thinking", "text": "准备"}]},
        )
        await view.call("sendMessageDraft", draft_id=mid, text="进度")
        await view.call("sendChatAction", action="typing")
        await view.call("copyMessage", from_chat_id=456, message_id=mid)
        await view.card("已更新", mid=mid)
        view.widgets.add(mid)
        await view.card("恢复", mid=mid)
        self.assertFalse(view.widgets)
        await view.call("pinChatMessage", message_id=mid, message_thread_id=7)
        await view.clear_process(mid, "delete")
        self.assertNotIn(mid, self.tg.messages)
        self.assertEqual([method for method, _ in self.tg.calls], [
            "sendRichMessage", "sendRichMessageDraft", "sendMessageDraft", "sendChatAction",
            "copyMessage", "editMessageText", "editMessageCaption", "editMessageWidgetData",
            "pinChatMessage", "deleteMessage",
        ])
        for method, body in self.tg.calls:
            self.assertEqual(body["chat_id"], 456)
            if method.startswith("send") or method == "copyMessage":
                self.assertEqual(body["message_thread_id"], 7)
            else:
                self.assertEqual(body["message_id"], mid)
                self.assertNotIn("message_thread_id", body)

    async def test_plain_view_does_not_inherit_a_topic_or_emit_a_zero_id(self):
        topic = self.tg.for_topic(456, 7)
        plain = topic.for_topic(456, 0)
        plain.simple = True
        mid = await plain.card("普通私聊")
        await plain.call("sendRichMessageDraft", draft_id=mid, rich_message={"blocks": []})
        await plain.card("编辑", mid=mid)
        for _, body in self.tg.calls:
            self.assertEqual(body["chat_id"], 456)
            self.assertNotIn("message_thread_id", body)
        self.assertFalse(topic.simple)

    async def test_non_message_calls_are_forwarded_unchanged(self):
        view = self.tg.for_topic(456, 7)
        calls = [
            ("answerCallbackQuery", {"callback_query_id": "qid", "text": "已收到"}),
            ("setMyCommands", {"scope": {"type": "chat", "chat_id": 456}, "commands": []}),
        ]
        for method, body in calls:
            await view.call(method, **body)
        self.assertEqual(self.tg.calls, calls)

    async def test_cannot_redirect_a_bound_call(self):
        for cid, tid in ((True, 1), (0, 1), (-1, 1), (1, False), (1, -1), (1, "7"), (1, 2**31)):
            with self.assertRaises(ValueError):
                self.tg.for_topic(cid, tid)
        view = self.tg.for_topic(1, 1)
        for method, body in (
            ("sendMessage", {"chat_id": True}), ("sendMessage", {"chat_id": 456}),
            ("sendRichMessageDraft", {"message_thread_id": True}),
            ("sendMessage", {"message_thread_id": 2}), ("sendMessage", {"message_thread_id": 0}),
            ("sendMessage", {"reply_parameters": {"chat_id": 456, "message_id": 3}}),
            ("sendMessage", {"ephemeral_message_parameters": {"callback_query_id": "other"}}),
            ("sendGift", {"user_id": 456}),
            ("editMessageText", {"inline_message_id": "foreign"}),
            ("deleteMessage", {"chat_id": 456, "message_id": 3}),
            ("setMyCommands", {"scope": {"type": "chat", "chat_id": 456}}),
        ):
            with self.subTest(method=method, body=body), self.assertRaises(TelegramError):
                await view.call(method, **body)
        with self.assertRaises(TelegramError):
            await self.tg.for_topic(123, 0).call("sendMessage", message_thread_id=4, text="x")
        view.owner = 456
        with self.assertRaises(TelegramError):
            await view.card("不能重新指定目的地")
        self.assertFalse(self.tg.calls)

    async def test_rich_rejections_and_split_fallback_stay_in_topic(self):
        def reject(method, _):
            if method == "sendRichMessage":
                raise TelegramError(400, "unsupported format")

        self.tg.fail = reject
        view = self.tg.for_topic(456, 7)
        mid = await view.card("降级")
        self.assertEqual(self.tg.messages[mid]["text"], "降级")
        content = "内容🐒" * 4000
        await view.result(f"```copy\n{content}\n```")
        pieces = [msg["text"] for key, msg in self.tg.messages.items() if key != mid]
        self.assertGreater(len(pieces), 1)
        self.assertEqual("".join(pieces), content)
        for method, body in self.tg.calls:
            self.assertIn(method, ("sendRichMessage", "sendMessage"))
            self.assertEqual((body["chat_id"], body["message_thread_id"]), (456, 7))

    async def test_unknown_delivery_not_retried_and_missing_topic_not_bypassed(self):
        for code in (0, 400):
            def fail(*_):
                raise TelegramError(code, "unknown" if not code else "message thread not found")

            tg = FakeTelegram()
            tg.fail = fail
            with self.assertRaises(TelegramError):
                await tg.for_topic(456, 7).result("结果")
            if not code:
                self.assertEqual(len(tg.calls), 1)
            for _, body in tg.calls:
                self.assertEqual((body["chat_id"], body["message_thread_id"]), (456, 7))

    async def test_transport_rate_limit_retry_keeps_the_same_topic(self):
        tg = Telegram("123:fixture", 123)
        view = tg.for_topic(456, 7)
        view.simple = True
        responses = [TelegramError(429, retry=2), {"message_id": 51}]
        with (
            patch.object(tg, "_post", side_effect=responses) as post,
            patch("pi_remote.telegram.asyncio.sleep") as sleep,
        ):
            self.assertEqual(await view.card("等待限流"), 51)
        sleep.assert_awaited_once_with(2)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0], post.call_args_list[1])
        method, body = post.call_args.args
        self.assertEqual(
            (method, body["chat_id"], body["message_thread_id"]), ("sendMessage", 456, 7)
        )

    async def test_delete_failure_only_scrubs_the_same_message(self):
        def refuse_delete(method, _):
            if method == "deleteMessage":
                raise TelegramError(400, "cannot delete")

        view = self.tg.for_topic(456, 7)
        mid = await view.card("临时过程")
        other = await self.tg.for_topic(456, 8).card("另一任务")
        self.tg.fail = refuse_delete
        await view.clear_process(mid, "delete")
        self.assertEqual([m for m, _ in self.tg.calls[2:]], ["deleteMessage", "editMessageText"])
        for _, body in self.tg.calls[2:]:
            self.assertEqual((body["chat_id"], body["message_id"]), (456, mid))
            self.assertNotIn("message_thread_id", body)
        self.assertEqual(self.tg.visible(other), "另一任务")

    async def test_richcheck_sends_in_topic_and_cleans_up_only_its_card(self):
        result = await self.tg.for_topic(456, 7).richcheck()
        self.assertTrue(result.passed, result.note)
        self.assertEqual([method for method, _ in self.tg.calls], [
            "sendRichMessage", "editMessageText", "sendRichMessage", "deleteMessage",
        ])
        self.assertEqual(len(self.tg.messages), 1)
        for method, body in self.tg.calls:
            self.assertEqual(body["chat_id"], 456)
            if method == "sendRichMessage":
                self.assertEqual(body["message_thread_id"], 7)
            else:
                self.assertNotIn("message_thread_id", body)
                self.assertNotIn(body["message_id"], self.tg.messages)
