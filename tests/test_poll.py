import asyncio
import tempfile
import unittest
from pathlib import Path

from pi_remote.bridge import Bridge
from pi_remote.config import Refused
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, config, message, until


class Polling(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.cfg, _ = config(Path(t.name).resolve())
        self.st = State(self.cfg.state)
        self.addCleanup(self.st.db.close)

    async def test_bot_id_is_not_an_owner_and_polling_does_not_start(self):
        from dataclasses import replace

        tg = FakeTelegram()
        with self.assertRaisesRegex(Refused, "Bot 自己的 ID"):
            await Bridge(replace(self.cfg, owner=901234), self.st, tg, FakePi).serve()
        self.assertEqual([method for method, _ in tg.calls], ["getMe"])

    async def test_existing_webhook_is_never_modified(self):
        class InUse(FakeTelegram):
            async def call(self, k, **kw):
                if k == "getWebhookInfo":
                    return {"url": "https://example.invalid/hooks"}
                return await super().call(k, **kw)

        t = InUse()
        with self.assertRaisesRegex(Refused, "webhook"):
            await Bridge(self.cfg, self.st, t, FakePi).serve()
        self.assertEqual([m for m, _ in t.calls], ["getMe"])

    async def test_restart_reconciles_cards_and_polls_without_replaying(self):
        class Poll(FakeTelegram):
            async def call(self, k, **kw):
                if k == "getWebhookInfo":
                    return {"url": ""}
                if k == "getUpdates":
                    if kw["offset"] < 10:
                        return [{"update_id": 9, **message("/start")}]
                    await asyncio.Event().wait()
                return await super().call(k, **kw)

        t = Poll()
        t.messages[81] = {}
        t.messages[82] = {}
        self.st.start("old", "demo", "id", 81)
        self.st.track_card(82)
        b = Bridge(self.cfg, self.st, t, FakePi)
        task = asyncio.create_task(b.serve())
        try:
            await until(lambda: self.st.get("offset", 0) == 10)
            self.assertIn("中断", t.visible(81))
            self.assertIn("失效", t.visible(82))
            self.assertFalse(self.st.unresolved_cards())
            self.assertFalse(self.st.recover())
            self.assertIsNone(b.pi)
            commands = next(p for m, p in t.calls if m == "setMyCommands")
            self.assertEqual(commands["scope"], {"type": "chat", "chat_id": 123})
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
