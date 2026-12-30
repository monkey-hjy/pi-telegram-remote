"""Only synthetic examples are used, including the positive matches for the scanner."""

import io
import json
import unittest
from unittest.mock import AsyncMock, patch

from pi_remote.presentation import compaction_report
from pi_remote.rich import batches, inline, payload, plain, rich_blocks
from pi_remote.telegram import TelegramError
from pi_remote.text import brief, clean
from scripts.check_privacy import check_example, findings, private_path
from tests.support import FakeTelegram


class OutputPrivacy(unittest.IsolatedAsyncioTestCase):
    def test_redact_before_truncation_and_preserve_normal_text(self):
        sample = "private-placeholder"
        for value in (
            f'OPENAI_API_KEY="{sample} contains spaces"', f"passwd='{sample} and more'",
            f"TELEGRAM_BOT_TOKEN={sample}", f"Authorization: Basic {sample}",
            f"access_token=Bearer {sample}", f"refresh_token={sample}",
            json.dumps({"Authorization": "Basic " + sample}),
            "https://" + f"reader:{sample}@example.invalid", f"api\x00_key={sample}",
            "-----BEGIN " + "PRIVATE KEY-----\n" + sample + "\n",
        ):
            with self.subTest(value=value):
                self.assertNotIn(sample, clean(value))
                self.assertNotIn(sample[:7], brief(value, 24))
                self.assertIn("已脱敏", clean(value))
        for plain_text in ("task-descriptions", "disk-configuration.toml", "basic example", "保留英文和中文"):
            self.assertEqual(clean(plain_text), plain_text)

    def test_unmatched_brackets_do_not_swallow_an_adjacent_link(self):
        prefix = "[" * 50000
        self.assertEqual(inline(prefix), prefix)
        self.assertEqual(inline(prefix + "[参考](https://example.invalid)"),
                         prefix + "参考（https://example.invalid）")

    def test_compaction_summary_is_redacted_before_the_preview_cutoff(self):
        token = "123456" + ":" + "x" * 32
        blocks = list(compaction_report(
            project="demo", title="summary", model="mock", tokens_before=4000,
            tokens_after=1000, elapsed="00:01", summary="a " * 1742 + token,
        ))
        self.assertNotIn(token[:14], str(blocks))
        self.assertIn("已脱敏", str(blocks))

    async def test_missing_usable_message_id_does_not_trigger_resend(self):
        for mode in (True, False):
            for mid in (0, -1, True):
                bot = FakeTelegram()
                bot.simple = mode
                with (self.subTest(simple=mode, mid=mid),
                      patch.object(bot, "call", AsyncMock(return_value={"message_id": mid})) as call):
                    with self.assertRaises(TelegramError):
                        await bot.card("status")
                    call.assert_awaited_once()

    async def test_token_url_redacted_in_text_rich_copy_and_fallback(self):
        private = "123456" + ":" + "x" * 32
        text = "~~~copy\nhttps://api.telegram.org/bot" + private + "/getMe\n~~~"
        for simple in (True, False):
            tg = FakeTelegram()
            await tg.result(text, simple=simple)
            self.assertNotIn(private, str(tg.calls))
            self.assertIn("已脱敏", tg.visible(tg.counter))
            self.assertIn("copy_text", str(tg.calls))

    def test_source_scanner_reports_locations_but_not_contents(self):
        for filename in ("config.toml", "debug.env", "config.demo.toml", "private.sqlite-wal",
                         "sessions/example.jsonl", "artifacts/other", "backup.patch"):
            self.assertTrue(private_path(filename))
        self.assertFalse(private_path("config.example.toml"))
        self.assertTrue(check_example(b'bot_token = ""\nallowed_user_ids = []'))
        self.assertFalse(check_example(b'bot_token = ""\nallowed_user_ids = [1]'))
        self.assertEqual(list(findings(b"task-description-background")), [])
        for prefix in (b"bot_token", b"password", b"auth_token", b"api_key"):
            report = list(findings(b"ok\n" + prefix + b"=" + b"x" * 30))
            self.assertEqual(report, [(2, "credential-assignment")])

    def test_long_nested_lists_and_quotes_have_legal_lossless_batches(self):
        for value, marker, count in (
            ("- 汉\n" * 6000, "汉", 6000), ("1. " + "字" * 18000, "字", 18000),
            (">" * 1600 + "tail", "tail", 1), ("> " + "片" * 50000, "片", 50000),
        ):
            groups = list(batches(rich_blocks(value)))
            for group in groups:
                payload(group)
            self.assertEqual(sum(plain(block).count(marker) for group in groups for block in group), count)

    async def test_local_capacity_rejection_falls_back_without_ambiguous_http_retry(self):
        bot = FakeTelegram()
        text = "中" * 15000
        await bot.send_blocks([{"type": "paragraph", "text": text}])
        self.assertEqual("".join(m["text"] for m in bot.messages.values()), text)
        self.assertTrue(all(m == "sendMessage" for m, _ in bot.calls))

    async def test_probe_declines_malformed_edit_receipt(self):
        bot = FakeTelegram()
        ok = {"message_id": 1, "rich_message": {"blocks": [{"type": "paragraph"}]}}
        bad = {"message_id": 1, "rich_message": {"blocks": [None]}}
        with patch.object(bot, "native", AsyncMock(side_effect=[ok, bad])), patch.object(bot, "card", AsyncMock()):
            self.assertFalse((await bot.richcheck()).passed)

    def test_malformed_results_are_ambiguous_not_success_or_format_rejections(self):
        bot = FakeTelegram()
        for method, result in (("sendMessage", None), ("getMe", {}), ("getWebhookInfo", False),
                               ("getUpdates", [{}]), ("getUpdates", [{"update_id": True}])):
            body = io.BytesIO(json.dumps({"ok": True, "result": result}).encode())
            with (self.subTest(method=method), patch("urllib.request.urlopen", return_value=body),
                  self.assertRaises(TelegramError) as error):
                bot._post(method, {})
            self.assertEqual(error.exception.code, 0)
        self.assertEqual(TelegramError(429, retry="invalid").retry, 0)
