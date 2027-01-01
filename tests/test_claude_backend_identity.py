"""Exercise Claude's identity through the real bridge UI without starting a model."""

import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pi_remote.bridge import Bridge
from pi_remote.claude import Claude
from pi_remote.config import Refused
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, click, config, message


async def start_without_process(self, cfg, project, sid, file, lease):
    self.session_id = sid
    return await self.get_state()


class ClaudeBackendIdentity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cfg, self.project = config(Path(temp.name).resolve())
        self.cfg = replace(cfg, backend="claude", backends=("pi", "claude"))
        self.state = State(self.cfg.state)
        self.addCleanup(self.state.db.close)
        self.tg = FakeTelegram()
        self.bridge = Bridge(self.cfg, self.state, self.tg, FakePi)
        starter = patch.object(Claude, "start", start_without_process)
        starter.start()
        self.addCleanup(starter.stop)
        self.addAsyncCleanup(self.bridge.shutdown)

    async def tap(self, mid, label):
        await self.bridge.update(click(self.tg.button(mid, label), mid))

    def buttons(self, mid):
        return [
            button["text"]
            for row in self.tg.messages[mid].get("reply_markup", {}).get("inline_keyboard", [])
            for button in row
        ]

    async def test_identity_stays_claude_before_connection_after_connection_and_release(self):
        for phase in ("before", "connected", "released"):
            with self.subTest(phase=phase):
                if phase == "connected":
                    await self.bridge.ensure()
                    self.assertIsInstance(self.bridge.backend, Claude)
                elif phase == "released":
                    await self.bridge.release()
                await self.bridge.update(message("/menu"))
                mid = self.tg.counter
                self.assertEqual(self.bridge._active_backend_name(), "claude")
                self.assertIn("Claude 控制台", self.tg.visible(mid))
                await self.tap(mid, "更多操作")
                self.assertIn("引擎：Claude（切换）", self.buttons(mid))
                await self.tap(mid, "引擎")
                self.assertIn("✓ Claude", self.buttons(mid))
                self.assertIn("Pi", self.buttons(mid))
                self.assertNotIn("✓ Pi", self.buttons(mid))

    async def test_switch_from_connected_claude_to_pi_and_back(self):
        await self.bridge.ensure()
        claude = self.bridge.backend
        with patch.object(claude, "close", AsyncMock(wraps=claude.close)) as close:
            await self.bridge.update(message("/menu"))
            mid = self.tg.counter
            await self.tap(mid, "更多操作")
            await self.tap(mid, "引擎")
            await self.tap(mid, "Pi")
            close.assert_awaited_once()
        self.assertIsNone(self.bridge.backend)
        self.assertEqual(self.state.get("backend"), "pi")
        await self.tap(mid, "更多操作")
        self.assertIn("引擎：Pi（切换）", self.buttons(mid))
        await self.bridge.ensure()
        self.assertEqual(self.bridge._active_backend_name(), "pi")
        self.assertIsInstance(self.bridge.backend.raw, FakePi)

        await self.bridge.update(message("/backend cc"))
        self.assertEqual(self.state.get("backend"), "claude")
        await self.bridge.ensure()
        self.assertIsInstance(self.bridge.backend, Claude)
        self.assertEqual(self.bridge._active_backend_name(), "claude")
        restored = Bridge(self.cfg, self.state, FakeTelegram(), FakePi)
        self.assertEqual(restored._active_backend_name(), "claude")

    async def test_selecting_current_claude_keeps_the_connected_session(self):
        await self.bridge.ensure()
        backend, sid = self.bridge.backend, self.bridge.sid
        with patch.object(backend, "close", AsyncMock(wraps=backend.close)) as close:
            await self.bridge.update(message("/backend claude"))
            close.assert_not_awaited()
        self.assertIs(self.bridge.backend, backend)
        self.assertEqual(self.bridge.sid, sid)

    async def test_claude_does_not_inherit_pi_compaction_cancel(self):
        await self.bridge.ensure()
        self.bridge.compacting = True
        self.bridge.compact_start = time.monotonic()
        try:
            await self.bridge.show_compact_card()
            self.assertNotIn("取消压缩", self.buttons(self.tg.counter))
            with patch.object(self.bridge.backend, "abort", AsyncMock()) as abort:
                with self.assertRaisesRegex(Refused, "Claude 当前不支持中途取消压缩"):
                    await self.bridge.abort_compact()
                abort.assert_not_awaited()
        finally:
            self.bridge.compacting = False
