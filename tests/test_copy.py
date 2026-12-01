"""Copyable output across rich messages, plain-message fallback and API rejections."""

import unittest

from pi_remote.rich import rich_blocks
from pi_remote.telegram import TelegramError, copy_keyboard
from tests.support import FakeTelegram


class CopyableMessages(unittest.IsolatedAsyncioTestCase):
    async def test_new_cards_and_results_allow_copying_without_changing_controls(self):
        for simple in (False, True):
            with self.subTest(simple=simple):
                bot = FakeTelegram()
                bot.simple = simple
                controls = [[{"text": "继续", "callback_data": "opaque-action"}]]
                mid = await bot.card("控制台\n就绪", controls)
                await bot.card("控制台\n已更新", controls, mid)
                await bot.result("普通答复")
                self.assertEqual(bot.messages[mid]["reply_markup"]["inline_keyboard"], controls)
                for method, body in bot.calls:
                    if method.startswith("send"):
                        self.assertIs(body["protect_content"], False)
                    else:
                        self.assertNotIn("protect_content", body)

    def test_copy_fence_is_literal_visible_and_keeps_redaction(self):
        content = "  **保留星号** <tag> & `字符`\n\t第二行\n" + "保留换行\n" * 14
        blocks = list(rich_blocks("解释\n\n```copy\n" + content + "\n```\n\n后续"))
        self.assertEqual([b["type"] for b in blocks], ["paragraph", "pre", "paragraph"])
        self.assertEqual(blocks[1]["text"], content)
        self.assertEqual(blocks[1]["language"], "text")
        redacted = list(rich_blocks("```copy\napi_key=placeholder-value\n```"))
        keyboard = copy_keyboard(redacted)
        self.assertNotIn("placeholder-value", str(redacted) + str(keyboard))
        self.assertEqual(keyboard[0][0]["copy_text"]["text"], redacted[0]["text"])

    def test_copy_button_limits_preserve_whole_snippets_and_block_numbers(self):
        contents = ["中" * 256, "中" * 257, "🐒" * 128, "🐒" * 129, "最后一段"]
        blocks = [
            {"type": "pre", "text": contents[0]},
            {"type": "pre", "text": contents[1]},
            {"type": "details", "summary": "详情", "blocks": [
                {"type": "pre", "text": contents[2]},
                {"type": "pre", "text": contents[3]},
            ]},
            {"type": "blockquote", "blocks": [{"type": "pre", "text": contents[4]}]},
        ]
        buttons = [row[0] for row in copy_keyboard(blocks)]
        self.assertEqual([b["text"] for b in buttons], ["📋 复制第 1 块", "📋 复制第 3 块", "📋 复制第 5 块"])
        self.assertEqual([b["copy_text"]["text"] for b in buttons], [contents[i] for i in (0, 2, 4)])
        self.assertTrue(all(set(b) == {"text", "copy_text"} for b in buttons))

    async def test_simple_and_rejected_rich_keep_exact_text_and_utf16_entities(self):
        content = "  echo '🐒 <tag> & **literal**'\n\t第二行\n"
        for mode in ("simple", "rejected"):
            with self.subTest(mode=mode):
                bot = FakeTelegram()
                bot.simple = mode == "simple"
                if mode == "rejected":
                    def fail(method, _):
                        if method == "sendRichMessage":
                            raise TelegramError(404, "unsupported method")
                    bot.fail = fail
                await bot.result("说明\n\n```copy\n" + content + "\n```\n\n结束")
                before, snippet, after = bot.messages.values()
                self.assertEqual(before["text"], "说明")
                self.assertEqual(after["text"], "结束")
                self.assertEqual(snippet["text"], content)
                self.assertEqual(snippet["entities"], [{
                    "type": "pre", "offset": 0,
                    "length": len(content.encode("utf-16-le")) // 2, "language": "text",
                }])
                self.assertEqual(snippet["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"], content)
                self.assertTrue(all(msg["protect_content"] is False for msg in bot.messages.values()))

    async def test_long_copy_blocks_are_not_truncated_in_rich_or_simple_mode(self):
        content = ("  猴🐒与空格\n\t第二行 < & >\n" * 1000) + "末尾完整标记"
        for simple in (False, True):
            with self.subTest(simple=simple):
                bot = FakeTelegram()
                await bot.result("```copy\n" + content + "\n```", simple=simple)
                parts = []
                for msg in bot.messages.values():
                    if simple:
                        self.assertEqual(msg["entities"][0]["type"], "pre")
                        self.assertLessEqual(msg["entities"][0]["length"], 3800)
                        parts.append(msg["text"])
                    else:
                        blocks = msg["rich_message"]["blocks"]
                        self.assertTrue(all(b["type"] == "pre" for b in blocks))
                        parts.extend(b["text"] for b in blocks)
                self.assertEqual("".join(parts), content)
                self.assertGreater(len(parts), 1)

    async def test_rejected_copy_button_keeps_message_format(self):
        for simple in (False, True):
            with self.subTest(simple=simple):
                bot = FakeTelegram()
                def reject_button(method, body):
                    if "copy_text" in str(body.get("reply_markup", {})):
                        raise TelegramError(400, "unsupported copy button")
                bot.fail = reject_button
                await bot.result("```copy\n可复制内容\n```", simple=simple)
                self.assertEqual(len(bot.calls), 2)
                self.assertEqual(len(bot.messages), 1)
                msg = bot.messages[bot.counter]
                if simple:
                    self.assertEqual(msg["entities"][0]["type"], "pre")
                    self.assertEqual(msg["text"], "可复制内容")
                else:
                    self.assertEqual(msg["rich_message"]["blocks"][0]["type"], "pre")

    async def test_uncertain_copy_delivery_never_retries(self):
        for simple in (False, True):
            with self.subTest(simple=simple):
                bot = FakeTelegram()
                def uncertain(*_):
                    raise TelegramError(0, "unknown delivery")
                bot.fail = uncertain
                with self.assertRaises(TelegramError):
                    await bot.result("```copy\nhello\n```", simple=simple)
                self.assertEqual(len(bot.calls), 1)
