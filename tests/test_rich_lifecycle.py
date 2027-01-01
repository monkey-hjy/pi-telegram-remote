"""Transport contract and message lifecycle; these tests do not constitute real Telegram receipts."""

import tempfile
import unittest
from pathlib import Path

from pi_remote.bridge import Bridge
from pi_remote.presentation import probe_blocks
from pi_remote.rich import payload
from pi_remote.state import State
from pi_remote.telegram import TelegramError
from tests.support import FakePi, FakeTelegram, config, message, until


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg, _ = config(Path(tmp.name).resolve())
        self.db = State(cfg.state)
        self.addCleanup(self.db.db.close)
        self.t = FakeTelegram()
        self.b = Bridge(cfg, self.db, self.t, FakePi)
        self.addAsyncCleanup(self.b.shutdown)

    async def thinking(self):
        await self.b.update(message("核对输出"))
        r = self.b.run
        p = self.b.pi
        p.events.put_nowait({"type": "thinking_started"})
        p.events.put_nowait({"type": "public_summary", "text": "公开摘要专属标记。"})
        await until(lambda: "公开摘要专属标记" in self.t.visible(r.card))
        return r, p

    async def test_thinking_deleted_after_full_report(self):
        r, p = await self.thinking()
        p.events.put_nowait(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "fixture",
                    "model": "beta",
                    "content": [
                        {"type": "thinking", "thinking": "PRIVATE-MARKER"},
                        {"type": "text", "text": "最终答复\n\n```copy\n需要复制的成稿\n```"},
                    ],
                },
            }
        )
        p.events.put_nowait({"type": "agent_settled"})
        await until(lambda: r.card not in self.t.messages)
        self.assertEqual(len(self.t.messages), 1)
        msg = self.t.messages[self.t.counter]
        blocks = msg["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["text"], "✓ 任务完成")
        self.assertEqual(blocks[-1]["blocks"][0]["type"], "table")
        self.assertIn("fixture / beta", self.t.visible(self.t.counter))
        self.assertNotIn("公开摘要专属标记", str(msg))
        self.assertNotIn("PRIVATE-MARKER", str(self.t.calls))
        self.assertEqual(
            msg["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"],
            "需要复制的成稿",
        )
        self.assertEqual(
            [m for m, _ in self.t.calls][-2:], ["sendRichMessage", "deleteMessage"]
        )
        self.assertFalse(self.db.process_cleanup(self.b.scope))

    async def test_unconfirmed_result_scrubs_but_does_not_delete_or_resend(self):
        r, p = await self.thinking()

        def fail(method, body):
            if method == "sendRichMessage":
                raise TelegramError(0, "network timeout")

        self.t.fail = fail
        p.events.put_nowait({"type": "agent_settled"})
        await until(lambda: "投递未确认" in self.t.visible(r.card))
        self.assertNotIn("公开摘要专属标记", str(self.t.messages))
        self.assertFalse(any(m == "deleteMessage" for m, _ in self.t.calls))
        self.assertEqual(sum(m == "sendRichMessage" for m, _ in self.t.calls), 2)

    async def test_delete_refused_replaces_on_same_message_with_no_controls(self):
        r, p = await self.thinking()
        self.t.fail = lambda method, body: (
            (_ for _ in ()).throw(TelegramError(400, "message can not be deleted"))
            if method == "deleteMessage"
            else None
        )
        p.events.put_nowait({"type": "agent_settled"})
        await until(lambda: "已收起" in self.t.visible(r.card))
        self.assertNotIn("公开摘要专属标记", str(self.t.messages))
        self.assertFalse(self.t.messages[r.card]["reply_markup"]["inline_keyboard"])
        self.assertFalse(self.db.process_cleanup(self.b.scope))
        self.assertNotIn(r.card, [v[0] for v in self.b.ui.keys.values()])

    async def test_cleanup_retried_without_second_result_and_scoped_to_bot_chat(self):
        r, p = await self.thinking()
        self.db.start("foreign", "test", "x", r.card, scope=(444, 456))
        self.db.end("foreign", "已完成", cleanup="delete")

        def fail(m, body):
            if m in ("deleteMessage", "editMessageText"):
                raise TelegramError(0, "offline")

        self.t.fail = fail
        p.events.put_nowait({"type": "agent_settled"})
        await until(lambda: self.b.run is None)
        self.assertEqual(
            self.db.process_cleanup(self.b.scope), [(r.id, r.card, "delete")]
        )
        self.t.fail = None
        await self.b.sweep_process_cards()
        self.assertNotIn(r.card, self.t.messages)
        self.assertEqual(len(self.t.messages), 1)
        self.assertEqual(len(self.db.process_cleanup((444, 456))), 1)
        self.assertNotIn(
            "公开摘要专属标记",
            str(self.db.db.execute("select * from process_cards").fetchall()),
        )

    async def test_simple_mode_applies_to_whole_chat_and_process_still_disappears(self):
        await self.b.update(message("/menu"))
        mid = self.t.counter
        from tests.support import click

        await self.b.update(click(self.t.button(mid, "更多操作"), mid))
        await self.b.update(click(self.t.button(mid, "简洁模式"), mid))
        self.assertIn("直接发消息", self.t.messages[mid]["text"])
        await self.b.update(message("任务"))
        r = self.b.run
        self.assertIn("text", self.t.messages[r.card])
        p = self.b.pi
        p.events.put_nowait({"type": "agent_settled"})
        await until(lambda: r.card not in self.t.messages)
        self.assertIn("text", self.t.messages[self.t.counter])
        self.assertIn("任务完成", self.t.visible(self.t.counter))

    async def test_probe_validates_contents_edits_and_delete_not_just_http_success(
        self,
    ):
        await self.b.update(message("/richcheck"))
        self.assertIn("已验证", self.t.visible(self.t.counter))
        self.assertIsNone(self.b.pi)
        self.assertEqual(
            [m for m, _ in self.t.calls],
            [
                "sendRichMessage",
                "editMessageText",
                "sendRichMessage",
                "deleteMessage",
                "sendRichMessage",
            ],
        )

        class NoNative(FakeTelegram):
            def receipt(self, mid):
                return {"message_id": mid, "text": "accepted as text"}

        t = NoNative()
        self.assertIn("未通过", (await t.richcheck()).note)
        self.assertEqual(sum(m == "sendRichMessage" for m, _ in t.calls), 1)

        class WrongEdit(FakeTelegram):
            async def call(self, m, **body):
                r = await super().call(m, **body)
                if m == "editMessageText":
                    r["rich_message"] = {
                        "blocks": [{"type": "paragraph", "text": "old"}]
                    }
                return r

        self.assertIn("未通过", (await WrongEdit().richcheck()).note)

    def test_native_limits_and_draft_only_thinking(self):
        self.assertIn("blocks", payload(probe_blocks("验证")))
        self.assertIn(
            "blocks", payload([{"type": "thinking", "text": "正在准备"}], draft=True)
        )
        for blocks in (
            [{"type": "thinking", "text": "不允许持久化"}],
            [{"type": "heading", "size": 9, "text": "X"}],
            [{"type": "paragraph", "text": "x" * 32769}],
            [
                {
                    "type": "details",
                    "summary": "x",
                    "blocks": [{"type": "divider"}] * 500,
                }
            ],
        ):
            with self.assertRaises(ValueError):
                payload(blocks)

    async def test_provider_commentary_in_mixed_assistant_message_is_not_final(self):
        await self.b.update(message("继续"))
        r = self.b.run
        p = self.b.pi
        p.events.put_nowait(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "text",
                            "text": "interim-only",
                            "textSignature": '{"v":1,"id":"m0","phase":"commentary"}',
                        },
                        {
                            "type": "text",
                            "text": "正式答案",
                            "textSignature": '{"v":1,"id":"m1","phase":"final_answer"}',
                        },
                    ],
                },
            }
        )
        p.events.put_nowait({"type": "agent_settled"})
        await until(lambda: r.card not in self.t.messages)
        self.assertIn("正式答案", self.t.visible(self.t.counter))
        self.assertNotIn("interim-only", str(self.t.messages))
