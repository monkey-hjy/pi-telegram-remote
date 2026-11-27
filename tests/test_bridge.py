import json
import tempfile
import time
import unittest
from pathlib import Path

from pi_remote.bridge import Bridge
from pi_remote.config import Refused
from pi_remote.sessions import inspect
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, click, config, message, save, until


class Phone(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg, self.p = config(Path(self.temp.name).resolve(), True)
        self.st = State(self.cfg.state)
        self.addCleanup(self.st.db.close)
        self.tg = FakeTelegram()
        self.b = Bridge(self.cfg, self.st, self.tg, FakePi)
        self.addAsyncCleanup(self.b.shutdown)

    async def tap(self, mid, label):
        await self.b.update(click(self.tg.button(mid, label), mid))

    async def request(self, rid, op, args):
        await self.b.tool(
            {
                "type": "extension_ui_request",
                "id": rid,
                "method": "input",
                "title": "PI_REMOTE_TOOL_V1",
                "placeholder": json.dumps({"op": op, "args": args}),
            }
        )

    async def plan(self, rid="req"):
        await self.request(
            rid, "replace", {"path": "sample.txt", "old": "old", "new": "new"}
        )
        return self.b.pending[rid].card

    async def test_owner_and_private_only(self):
        for u in [
            message("hello", owner=999),
            message("/menu", kind="group"),
            message("hello", chat=1000),
        ]:
            await self.b.update(u)
        self.assertFalse(self.tg.calls)
        self.assertIsNone(self.b.pi)

    async def test_menu_real_options_and_stale_callback(self):
        await self.b.update(message("/menu"))
        card = self.tg.counter
        await self.tap(card, "模型")
        key = self.tg.button(card, "beta")
        self.assertLessEqual(len(key.encode()), 64)
        await self.b.update(click(key, card + 1))
        self.assertEqual(self.b.info["model"]["id"], "alpha")
        self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        await self.b.update(click(key, card))
        self.assertEqual(self.b.info["model"]["id"], "beta")
        await self.tap(card, "推理")
        await self.tap(card, "high")
        self.assertEqual(self.b.info["thinkingLevel"], "high")
        self.assertNotIn(
            "set_model", [k for k, v in self.b.pi.calls if v.get("modelId") != "beta"]
        )

    async def test_resume_exact_session_no_implicit_claim(self):
        s = inspect(self.p, save(self.p))
        await self.b.update(message("继续：桌面"))
        card = self.tg.counter
        await self.tap(card, "桌面")
        self.assertIsNone(self.b.pi)
        with self.assertRaises(Refused):
            await self.tap(card, "继续此任务")
        self.st.grant(s)
        await self.tap(card, "继续此任务")
        self.assertEqual(self.b.file, s.file)
        self.assertEqual(self.b.sid, s.sid)
        await self.b.update(message("/release"))
        self.assertTrue(self.st.released(inspect(self.p, s.file)))

    async def test_accepted_not_complete_usage_and_progress(self):
        await self.b.update(message("检查"))
        r = self.b.run
        pi = self.b.pi
        self.assertIn("未上报", self.b.status(r))
        self.assertNotIn("%", self.b.status(r))
        old_key = self.tg.button(r.card, "停止")
        await self.b.show_run(r)
        self.assertEqual(self.tg.button(r.card, "停止"), old_key)
        for ev in [
            {"type": "turn_start"},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "do not send"},
                        {"type": "toolCall", "id": "a"},
                        {"type": "toolCall", "id": "b"},
                    ],
                    "usage": {"input": 12, "output": 3, "totalTokens": 15},
                },
            },
            {
                "type": "tool_execution_end",
                "toolName": "project_read",
                "toolCallId": "a",
            },
            {"type": "agent_end", "willRetry": True},
        ]:
            pi.events.put_nowait(ev)
        await until(lambda: r.progress == (1, 2))
        self.assertIs(self.b.run, r)
        self.assertIn("1/2", self.b.status(r))
        self.assertEqual(len(self.tg.messages), 1)
        pi.events.put_nowait(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "|a|b|\n|---|---|\n|1|2|"}],
                },
            }
        )
        pi.events.put_nowait({"type": "agent_settled", "aborted": False})
        await until(lambda: self.b.run is None)
        self.assertEqual(len(self.tg.messages), 1)
        self.assertNotIn(r.card, self.tg.messages)
        self.assertNotIn("do not send", str(self.tg.messages))
        self.assertIn("'type': 'table'", str(self.tg.messages))
        self.assertIn("15", self.tg.visible(self.tg.counter))
        self.assertIn("99", self.tg.visible(self.tg.counter))

    async def test_stop_is_confirmed_and_blocked_unknown_dialogs(self):
        await self.b.update(message("任务"))
        r = self.b.run
        pi = self.b.pi
        await self.b.update(message("后续"))
        await self.b.tool({"id": "foreign", "method": "confirm", "title": "arbitrary"})
        self.assertTrue(pi.calls[-1][1]["cancelled"])
        await self.b.update(message("/stop"))
        self.assertIs(self.b.run, r)
        self.assertFalse(self.b.queue)
        pi.events.put_nowait({"type": "agent_settled", "aborted": True})
        await until(lambda: self.b.run is None)
        self.assertIn("已停止", self.tg.visible(self.tg.counter))

    async def test_switch_deferred_until_next_prompt(self):
        await self.b.update(message("任务"))
        await self.b.update(message("/menu"))
        card = self.tg.counter
        await self.tap(card, "模型")
        await self.tap(card, "beta")
        pi = self.b.pi
        self.assertEqual(pi.state["model"]["id"], "alpha")
        await self.b.update(message("后续任务"))
        pi.events.put_nowait({"type": "agent_settled"})
        await until(lambda: len([k for k, _ in pi.calls if k == "prompt"]) == 2)
        self.assertEqual(pi.state["model"]["id"], "beta")

    async def test_two_phase_one_use_approval(self):
        await self.b.update(message("修改"))
        mid = await self.plan()
        f = self.p.root / "sample.txt"
        key = self.tg.button(mid, "仅允许这一次")
        await self.b.update(click(key, mid, owner=999))
        self.assertNotIn("req", self.b.pi.responses)
        self.assertIn("old", f.read_text())
        await self.b.update(click(key, mid))
        ok, grant = self.b.pi.responses["req"]
        self.assertTrue(ok)
        self.assertIn("old", f.read_text())
        await self.b.update(click(key, mid))
        self.assertEqual(len(self.b.authorized), 1)
        await self.request("receipt", "apply", {"grant": grant})
        self.assertEqual(f.read_text(), "value=new\n")
        self.assertTrue(self.b.pi.responses["receipt"][0])
        await self.request("again", "apply", {"grant": grant})
        self.assertFalse(self.b.pi.responses["again"][0])
        self.assertEqual(
            (self.p.root.parent / "repo" / "sample.txt").read_text(), "value=old\n"
        )

    async def test_denied_expired_and_file_changed(self):
        await self.b.update(message("修改"))
        mid = await self.plan("one")
        await self.tap(mid, "拒绝")
        self.assertFalse(self.b.pi.responses["one"][0])
        mid = await self.plan("two")
        self.b.pending["two"].expiry = time.monotonic() - 1
        await self.tap(mid, "仅允许这一次")
        self.assertFalse(self.b.pi.responses["two"][0])
        mid = await self.plan("three")
        await self.tap(mid, "仅允许这一次")
        grant = self.b.pi.responses["three"][1]
        f = self.p.root / "sample.txt"
        f.write_text("other user")
        await self.request("redeem", "apply", {"grant": grant})
        self.assertFalse(self.b.pi.responses["redeem"][0])
        self.assertEqual(f.read_text(), "other user")

    async def test_disconnect_invalidates_grant(self):
        await self.b.update(message("修改"))
        mid = await self.plan()
        await self.tap(mid, "仅允许这一次")
        self.b.pi.dead = True
        self.b.pi.events.put_nowait({"type": "disconnected"})
        await until(lambda: self.b.run is None)
        self.assertFalse(self.b.authorized)
        self.assertEqual((self.p.root / "sample.txt").read_text(), "value=old\n")

    async def test_updates_deduplicated(self):
        event = {"update_id": 7, **message("一次")}
        await self.b.dispatch(event)
        await self.b.dispatch(event)
        self.assertEqual(self.st.get("offset"), 8)
        self.assertFalse(self.b.queue)
        self.assertEqual(len([k for k, _ in self.b.pi.calls if k == "prompt"]), 1)

    async def test_long_change_requires_expanding_diff_before_approval(self):
        await self.b.update(message("修改"))
        text = "长" * 300
        await self.request(
            "long", "replace", {"path": "sample.txt", "old": "old", "new": text}
        )
        mid = self.b.pending["long"].card
        self.assertNotIn("仅允许这一次", str(self.tg.messages[mid]["reply_markup"]))
        self.assertIn(mid, self.st.unresolved_cards())
        await self.tap(mid, "查看完整差异")
        self.assertIn(text, self.tg.visible(mid))
        await self.tap(mid, "拒绝")
        self.assertNotIn(mid, self.st.unresolved_cards())
        self.assertFalse(self.b.pi.responses["long"][0])

    async def test_failed_exit_is_not_a_handoff(self):
        await self.b.ensure()
        s = inspect(self.p, self.b.file)
        self.b.pi.dead = True
        with self.assertRaises(Refused):
            await self.b.update(message("/release"))
        self.assertFalse(self.st.released(s))
        self.assertFalse(self.st.busy(self.p.root))

    async def test_stop_before_redeem_and_sensitive_input(self):
        with self.assertRaises(Refused):
            await self.b.update(message("password=example-for-test"))
        self.assertIsNone(self.b.pi)
        await self.b.update(message("任务"))
        mid = await self.plan()
        await self.tap(mid, "仅允许这一次")
        nonce = self.b.pi.responses["req"][1]
        await self.b.update(message("/stop"))
        await self.request("late", "apply", {"grant": nonce})
        self.assertFalse(self.b.pi.responses["late"][0])
        self.assertEqual((self.p.root / "sample.txt").read_text(), "value=old\n")
