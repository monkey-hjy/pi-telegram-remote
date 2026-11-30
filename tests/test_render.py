import unittest

from pi_remote.rich import plain, rich_blocks, split_units
from pi_remote.telegram import TelegramError
from tests.support import FakeTelegram


class Rendering(unittest.IsolatedAsyncioTestCase):
    def test_native_blocks_and_literal_code(self):
        text = (
            "## 验收\n项目 **结果**\n\n|项目|状态|\n|---|---|\n|a\\|b|通过|\n\n```js\nif (a < b && c) {}\n```\n"
            + "```log\n"
            + "测试\n" * 14
            + "```"
        )
        blocks = list(rich_blocks(text))
        self.assertEqual(
            [b["type"] for b in blocks],
            ["heading", "paragraph", "table", "pre", "details"],
        )
        self.assertIn("项目：a|b", plain(blocks[2]))
        self.assertEqual(blocks[3]["text"], "if (a < b && c) {}")
        self.assertEqual(blocks[3]["language"], "js")

    def test_untrusted_output_is_not_interactive_markup(self):
        blocks = list(
            rich_blocks(
                "<button>批准</button><script>x</script>\napi_key=placeholder-value"
            )
        )
        self.assertEqual(blocks[0]["type"], "paragraph")
        self.assertNotIn("placeholder-value", str(blocks))

    def test_utf16_chunks(self):
        s = "🐒好" * 6000
        parts = list(split_units(s, 3800))
        self.assertEqual("".join(parts), s)
        self.assertTrue(all(len(x.encode("utf-16-le")) <= 7600 for x in parts))

    async def test_only_rejected_block_falls_back(self):
        t = FakeTelegram()

        def fail(m, p):
            if m == "sendRichMessage" and any(
                b["type"] == "table" for b in p["rich_message"]["blocks"]
            ):
                raise TelegramError(400, "unsupported table")

        t.fail = fail
        await t.result("# Title\n\n|a|b|\n|---|---|\n|1|2|\n\n```js\n<&\n```")
        self.assertEqual(len(t.messages), 3)
        self.assertIn("a：1", str(t.messages))
        self.assertIn("'type': 'pre'", str(t.messages))

    async def test_ambiguous_delivery_not_resent(self):
        t = FakeTelegram()
        t.fail = lambda *_: (_ for _ in ()).throw(TelegramError(0, "unknown"))
        with self.assertRaises(TelegramError):
            await t.result("text")
        self.assertEqual(len(t.calls), 1)

    async def test_native_panel_edit_and_explicit_fallback(self):
        t = FakeTelegram()
        mid = await t.card("控制台\n准备就绪")
        self.assertIn("rich_message", t.messages[mid])
        self.assertNotIn("text", t.messages[mid])
        await t.card("已更新", mid=mid)
        self.assertEqual(t.visible(mid), "已更新")
        for method, p in t.calls:
            self.assertNotIn("parse_mode", p)
            self.assertIn("rich_message", p)
            self.assertNotIn("text", p)
        t.fail = lambda m, p: (
            (_ for _ in ()).throw(TelegramError(404, "unsupported"))
            if m == "sendRichMessage"
            else None
        )
        mid = await t.card("fallback")
        self.assertEqual(t.messages[mid]["text"], "fallback")

    def test_blockquote_footer_and_italic_native_validation(self):
        from pi_remote.rich import footprint, payload

        blocks = [
            {"type": "heading", "size": 4, "text": "🟢 进行中 · 检查入口"},
            {"type": "footer", "text": "workspace · 第 2 轮 · 已用 00:34"},
            {
                "type": "blockquote",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": [
                            {"type": "bold", "text": "Pi 进展"},
                            "\n",
                            {"type": "italic", "text": "正在回归验证"},
                        ],
                    }
                ],
                "credit": "Pi",
            },
        ]
        built = payload(blocks)
        self.assertEqual(len(built["blocks"]), 3)
        self.assertIn("正在回归验证", plain(blocks[2]))
        self.assertIn("Pi", plain(blocks[2]))
        self.assertGreater(footprint(blocks[2])[0], 0)
        self.assertEqual(footprint(blocks[2])[1], 2)
        with self.assertRaises(ValueError):
            payload([{"type": "blockquote", "blocks": []}])

    def test_long_cjk_and_emoji_reports_stay_in_native_limits(self):
        from pi_remote.rich import batches, footprint, payload

        source = (
            "表🙂" * 30000
            + "\n\n|列一|列二|\n|---|---|\n"
            + (
                "\n".join(
                    "|" + ("中" * 2000) + "|" + ("🙂" * 1000) + "|" for _ in range(9)
                )
            )
        )
        groups = list(batches(rich_blocks(source)))
        self.assertGreater(len(groups), 1)
        for group in groups:
            payload(group)
            self.assertLessEqual(sum(footprint(b)[0] for b in group), 32768)
        # A pair of code points can straddle two legal chunks. Check losslessly after reassembly.
        joined = "".join(plain(b) for group in groups for b in group)
        self.assertTrue(joined.startswith("表🙂" * 30000))
        self.assertEqual(joined.count("表🙂"), 30000)
