"""Private-topic replay for the single editable task card, without a Telegram account."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pi_remote.bridge import Bridge
from pi_remote.config import Refused
from pi_remote.state import State
from pi_remote.telegram import TelegramError
from pi_remote.topics import TopicHub
from tests.support import FakePi, click, config, message, until
from tests.test_native_dialogs import Wire, upload
from tests.test_topics import routed


class NativeProgress(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, project = config(base)
        state = State(cfg.state)
        self.addCleanup(state.db.close)
        self.tg = Wire()
        self.hub = TopicHub(Bridge(cfg, state, self.tg, FakePi))
        self.addAsyncCleanup(self.hub.shutdown)
        center = self.hub.center(123)
        center.save(native_dialogs=True, dedicated=7)
        self.actor = self.hub.session(123, 21)
        center.bind_project(self.actor, project, "pi", "队列测试")
        await self.send("第一个任务")
        self.run = self.actor.run
        self.mid = self.run.card

    async def send(self, data, tid=21):
        update = message(data) if isinstance(data, str) else data
        await self.hub.session(123, tid).update(routed(tid, update))

    async def tap(self, label):
        await self.send(click(self.tg.button(self.mid, label), self.mid))

    def text(self):
        return self.tg.visible(self.mid)

    def actions(self):
        return [cell["text"] for row in self.tg.messages[self.mid]["reply_markup"]["inline_keyboard"]
                for cell in row]

    def assert_single(self):
        self.assertEqual(set(self.tg.messages), {self.mid})
        self.assertEqual(self.actor.run.card, self.mid)
        self.assertEqual([m for m, args in self.tg.calls if m in ("sendMessage", "sendRichMessage")],
                         ["sendRichMessage"])

    async def test_same_content_queue_identity_and_refresh(self):
        await self.send("同一条内容")
        await self.send("同一条内容")
        first, second = self.actor.queue
        self.assertNotEqual(first.ref, second.ref)
        await self.tap("排队 2")
        old = self.tg.button(self.mid, "提前补充第 1")
        self.run.phase = "正在写入"
        await self.actor.maybe_refresh_run(self.run, force=True)
        self.assertIn("正在写入", self.text())
        self.assertIn("后续任务 · 2/5", self.text())
        await self.tap("取消第 1")
        self.assertIs(self.actor.queue[0], second)
        await self.send(click(old, self.mid))
        self.assertIs(self.actor.queue[0], second)
        self.assertFalse(any(k == "steer" for k, _ in self.actor.pi.calls))
        key = self.tg.button(self.mid, "提前补充第 1")
        await self.send(click(key, self.mid))
        await self.send(click(key, self.mid))
        self.assertFalse(self.actor.queue)
        self.assertEqual([a["message"] for k, a in self.actor.pi.calls if k == "steer"], ["同一条内容"])
        self.assertIn("引擎已接收", self.text())
        await self.tap("返回进度")
        self.assertIn("引擎已接收", self.text())
        self.assert_single()
        self.run.answer = "已处理"
        await self.actor.finish("已完成")
        self.assertNotIn(self.mid, self.tg.messages)
        self.assertIsNone(self.actor.run)
        self.assertEqual(len(self.tg.messages), 1)
        self.assertIn("已处理", self.tg.visible(self.tg.counter))
        self.assertEqual([a["message"] for k, a in self.actor.pi.calls if k == "prompt"], ["第一个任务"])

    async def test_paged_timeline_and_queue_survive_ticks_in_plain_mode(self):
        self.actor.simple = self.actor.tg.simple = True
        for i in range(18):
            self.run.add_milestone(f"操作 {i}")
        await self.send("/timeline")
        self.assertIn("执行记录 · 1/2", self.text())
        await self.tap("下页")
        self.assertIn("操作 17", self.text())
        await self.send("后续检查")
        await self.actor.show_run(self.run)
        self.assertIn("执行记录 · 2/2", self.text())
        await self.tap("上页")
        self.assertIn("操作 0", self.text())
        await self.tap("返回进度")
        await self.send("/queue")
        self.assertIn("后续检查", self.text())
        await self.send("/timeline 2")
        self.assertIn("操作 17", self.text())
        self.assert_single()

    async def test_confirm_expires_and_cannot_stop_a_different_run(self):
        await self.tap("停止")
        old = self.tg.button(self.mid, "确认停止")
        await self.send(click(old, self.mid), tid=22)
        self.assertFalse(self.run.stopping)
        await self.actor.maybe_refresh_run(self.run, force=True)
        self.assertIn("确认停止", self.actions())
        await self.tap("继续运行")
        await self.send(click(old, self.mid))
        self.assertFalse(self.run.stopping)
        await self.tap("停止")
        future = time.monotonic() + 65
        with patch("pi_remote.bridge.time.monotonic", return_value=future):
            await self.tap("确认停止")
        self.assertIn("停止确认已过期", self.text())
        self.assertFalse(self.run.stopping)
        await self.tap("停止")
        changed = self.tg.button(self.mid, "确认停止")
        await self.send("新增后续")
        await self.send(click(changed, self.mid))
        self.assertEqual(list(self.actor.queue), ["新增后续"])
        self.assertFalse(self.run.stopping)
        await self.tap("停止")
        prior = self.tg.button(self.mid, "确认停止")
        self.assert_single()
        await self.actor.finish("已完成")
        next_run = self.actor.run
        self.assertNotEqual(next_run.card, self.mid)
        await self.send(click(prior, self.mid))
        self.assertFalse(next_run.stopping)
        self.assertNotIn(self.mid, self.tg.messages)
        self.assertFalse(any(k == "abort" for k, _ in self.actor.pi.calls))

    async def test_force_reply_keeps_original_message_and_cleans_prompt(self):
        for text in ("修改要求", upload(caption="补充截图")):
            await self.tap("补充本轮")
            prompt = self.tg.counter
            self.assertTrue(self.tg.messages[prompt]["reply_markup"]["force_reply"])
            reply = text if isinstance(text, dict) else message(text)
            reply["message"]["reply_to_message"] = self.tg.receipt(prompt)
            await self.send(reply)
            self.assertIn("引擎已接收", self.text())
            self.assertNotIn(prompt, self.tg.messages)
            self.assertEqual(set(self.tg.messages), {self.mid})
            with self.assertRaises(Refused):
                await self.send(reply)
            self.assertFalse(self.actor.queue)
        steers = [a for k, a in self.actor.pi.calls if k == "steer"]
        self.assertEqual(len(steers), 2)
        self.assertIn("images", steers[1])
        await self.tap("补充本轮")
        self.assertEqual(len(self.tg.messages), 2)
        await self.actor.finish("已完成")
        self.assertEqual(len(self.tg.messages), 1)

    async def test_waiting_question_prevents_promotion_and_keeps_queue(self):
        await self.send("下一轮的任务")
        await self.tap("排队 1")
        key = self.tg.button(self.mid, "提前补充第 1")
        self.actor.pi.events.put_nowait({"type": "extension_ui_request", "id": "theme",
                                        "method": "input", "title": "请选择主题"})
        await until(lambda: self.actor.questions.waiting)
        async with self.actor.lock:
            await self.actor.show_run(self.run)
        self.assertIn("等待回答", self.text())
        self.assertFalse(any("补充" in button for button in self.actions()))
        await self.send(click(key, self.mid))
        self.assertEqual(list(self.actor.queue), ["下一轮的任务"])
        await self.send("/answer 浅色")
        self.assertFalse(self.actor.questions.waiting)
        await self.actor.show_run(self.run)
        self.assertIn("提前补充第 1 条", self.actions())
        self.assertFalse(any(k == "steer" for k, _ in self.actor.pi.calls))
        self.assertEqual(len(self.tg.messages), 2)  # question and editable run only

    async def test_unknown_supplement_outcome_is_never_replayed(self):
        await self.send("改用方案二")
        await self.send("/queue")
        with patch.object(self.actor.backend, "steer", AsyncMock(side_effect=OSError)) as steer:
            await self.tap("提前补充")
            steer.assert_awaited_once()
        self.assertFalse(self.actor.queue)
        self.assertIn("未确认", self.text())
        self.assert_single()
        await self.actor.finish("已完成")
        self.assertIsNone(self.actor.run)
        self.assertEqual(sum(k == "prompt" for k, _ in self.actor.pi.calls), 1)

    async def test_delivery_unknown_only_retires_progress(self):
        await self.send("不要自动重试")
        await self.send("/queue")
        attempts = []

        def fail(method, body):
            if method == "sendRichMessage":
                attempts.append(method)
                raise TelegramError(0)

        self.tg.fail = fail
        await self.actor.finish("已完成")
        self.assertEqual(attempts, ["sendRichMessage"])
        self.assertFalse(self.actor.queue)
        self.assertIsNone(self.actor.run)
        self.assertIn("投递未确认", self.text())
        self.assertFalse(self.actions())

    async def test_delete_failure_only_edits_the_progress_card(self):
        attempted = []

        def fail(method, body):
            if method == "deleteMessage":
                attempted.append(body["message_id"])
                raise TelegramError(403)

        self.tg.fail = fail
        self.run.answer = "正式结果"
        await self.tap("执行记录")
        await self.actor.finish("已完成")
        self.assertEqual(attempted, [self.mid])
        self.assertIn("临时过程已收起", self.text())
        self.assertFalse(self.actions())
        self.assertIn("正式结果", self.tg.visible(self.tg.counter))
        self.assertEqual(len(self.tg.messages), 2)

    async def test_view_switch_revokes_old_queue_buttons_without_changing_queue(self):
        await self.send("排队一")
        await self.tap("排队 1")
        old = self.tg.button(self.mid, "取消第 1")
        await self.tap("执行记录")
        await self.send(click(old, self.mid))
        self.assertEqual(list(self.actor.queue), ["排队一"])
        self.assertIn("执行记录", self.text())
        await self.tap("排队 1")
        new = self.tg.button(self.mid, "取消第 1")
        self.assertNotEqual(new, old)
        await self.send(click(old, self.mid))
        self.assertEqual(list(self.actor.queue), ["排队一"])
        await self.tap("返回进度")
        await self.send(click(new, self.mid))
        self.assertEqual(list(self.actor.queue), ["排队一"])
        self.assertIn("执行记录", self.actions())
        self.assert_single()

    async def test_legacy_mode_retains_separate_queue_and_timeline(self):
        await self.actor.finish("已完成")
        self.hub.center(123).save(native_dialogs=False)
        await self.send("普通对话")
        r = self.actor.run
        self.assertIn("查看节点", str(self.tg.messages[r.card]))
        await self.send("旧版待处理")
        await self.send("/queue")
        self.assertNotEqual(r.card, r.queue_card)
        self.assertEqual(r.queue_card, self.tg.counter)
        self.assertIn("旧版待处理", self.tg.visible(r.queue_card))
        await self.send("/timeline")
        self.assertNotIn(self.tg.counter, (r.queue_card, r.card))
        self.assertIn("执行记录", self.tg.visible(self.tg.counter))
        await self.send(click(self.tg.button(r.queue_card, "取消第 1"), r.queue_card))
        self.assertFalse(self.actor.queue)
        await self.actor.finish("已完成")
        self.assertNotIn(r.card, self.tg.messages)
        self.assertNotIn(r.queue_card, self.tg.messages)
