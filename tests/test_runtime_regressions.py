"""Offline regressions for turn settlement, handoff and backend capabilities."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pi_remote.agy import Agy
from pi_remote.bridge import Bridge
from pi_remote.claude import Claude
from pi_remote.codex import Codex
from pi_remote.config import Project, Refused
from pi_remote.sessions import inspect_agy
from pi_remote.state import State
from pi_remote.ui import Button
from tests.support import FakePi, FakeTelegram, click, config, message, until


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        cfg, self.project = config(base)
        self.other = Project("other", base / "other", base / "other-sessions")
        self.other.root.mkdir()
        self.cfg = replace(
            cfg, backends=("pi", "codex", "agy", "claude"),
            allowed_users=(123, 456), projects={**cfg.projects, "other": self.other},
            agy_home=base / "agy", codex_home=base / "codex",
        )
        self.db = State(self.cfg.state)
        self.addCleanup(self.db.db.close)
        self.tg = FakeTelegram()
        self.agy, self.codex = Agy(), Codex()
        self.agy.session_id, self.codex.thread_id = "sample-session", "sample-thread"
        self.agy.session_name = self.codex.thread_name = "示例任务"
        for client in (self.agy, self.codex):
            client.start = AsyncMock(return_value=await client.get_state())
            client.close = AsyncMock(return_value=True)
            client.get_account_quota = AsyncMock(return_value=None)
            client._send = AsyncMock()
            client.rpc = AsyncMock(return_value={"turn": {"id": "turn-1"}})
        self.bridge = Bridge(
            self.cfg, self.db, self.tg, FakePi,
            codex_factory=lambda: self.codex, agy_factory=lambda: self.agy,
        )
        self.bridge.catalog.list_async = AsyncMock(return_value=[])
        self.addAsyncCleanup(self.bridge.shutdown)

    async def send(self, text):
        await self.bridge.update(message(text))

    def latest(self):
        return self.tg.visible(self.tg.counter)

    async def test_partial_agy_response_then_rpc_error_preserves_text_and_stops_queue(self):
        await self.send("/backend agy")
        gate = asyncio.Event()

        async def prompt(*args, **kwargs):
            await gate.wait()
            self.agy._handle_notification("session/update", {
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "部分输出"}}
            })
            raise Refused("服务中断")

        self.agy.rpc.side_effect = prompt
        await self.send("开始")
        first = self.bridge.run
        await self.send("下一条")
        gate.set()
        await until(lambda: self.bridge.run is not first)
        self.assertIsNone(self.bridge.run)
        self.assertFalse(self.bridge.queue)
        self.agy.rpc.assert_awaited_once()
        self.assertIn("任务失败", self.latest())
        self.assertIn("部分输出", self.latest())
        self.assertIn("服务中断", self.latest())

    async def test_codex_failure_without_details_stops_queue(self):
        await self.send("/backend codex")
        await self.send("开始")
        first = self.bridge.run
        await self.send("下一条")
        self.codex._handle_notification("turn/completed", {"turn": {"status": "failed"}})
        await until(lambda: self.bridge.run is not first)
        self.assertIsNone(self.bridge.run)
        self.assertFalse(self.bridge.queue)
        self.codex.rpc.assert_awaited_once()
        self.assertIn("任务失败", self.latest())

    async def test_codex_conflicting_error_receipt_does_not_start_queued_work(self):
        await self.send("/backend codex")
        await self.send("开始")
        first = self.bridge.run
        await self.send("下一条")
        self.codex._handle_notification("turn/completed", {"turn": {
            "id": "turn-1", "status": "completed", "error": {"message": "执行失败"},
        }})
        await until(lambda: self.bridge.run is not first)
        self.assertIsNone(self.bridge.run)
        self.assertFalse(self.bridge.queue)
        self.codex.rpc.assert_awaited_once()
        self.assertIn("任务失败", self.latest())
        self.assertIn("执行失败", self.latest())

    async def test_codex_missing_start_confirmation_releases_lock_without_replay(self):
        await self.send("/backend codex")
        self.codex.rpc.return_value = {}
        with self.assertRaisesRegex(Refused, "未确认"):
            await self.send("开始")
        self.assertIsNone(self.bridge.run)
        self.assertFalse(self.db.busy(self.project.root))
        self.codex.rpc.assert_awaited_once()
        self.assertIn("待核实", self.latest())

    async def test_codex_rejected_stop_restores_controls_and_clears_queue(self):
        await self.send("/backend codex")
        await self.send("开始")
        await self.send("待取消")
        self.codex.rpc.side_effect = Refused("停止被拒绝")
        with self.assertRaisesRegex(Refused, "停止被拒绝"):
            await self.send("/stop")
        self.assertFalse(self.bridge.run.stopping)
        self.assertFalse(self.bridge.queue)
        self.assertNotIn("正在停止", self.tg.visible(self.bridge.run.card))
        await self.send("新的排队项")
        self.assertEqual(list(self.bridge.queue), ["新的排队项"])
        self.codex.rpc.side_effect = None
        await self.send("/stop")
        self.codex._handle_notification("turn/completed", {"turn": {"status": "completed"}})
        await until(lambda: self.bridge.run is None)
        self.assertIn("任务完成", self.latest())
        self.assertNotIn("任务已停止", self.latest())

    async def test_stop_invalidates_pending_steering_and_buttons(self):
        await self.send("开始")
        run = self.bridge.run
        await self.bridge.action(Button("", "steer", run.id), run.card)
        await self.send("/stop")
        self.assertIsNone(self.bridge.input)
        self.assertNotIn("纠正方向", str(self.tg.messages[run.card]["reply_markup"]))
        with self.assertRaises(Refused):
            await self.send("不应发给正在中止的引擎")
        with self.assertRaises(Refused):
            await self.bridge.action(Button("", "steer", run.id), run.card)
        self.assertFalse(any(k == "steer" for k, _ in self.bridge.pi.calls))

    async def test_agy_stop_race_reports_actual_completion_even_with_bad_counters(self):
        await self.send("/backend agy")
        gate = asyncio.Event()

        async def prompt(*args, **kwargs):
            await gate.wait()
            return {"stopReason": "end_turn", "usage": {"inputTokens": "invalid", "outputTokens": 17}}

        self.agy.rpc.side_effect = prompt
        await self.send("开始")
        await self.send("/stop")
        self.assertTrue(self.bridge.run.stopping)
        gate.set()
        await until(lambda: self.bridge.run is None)
        self.assertIn("任务完成", self.latest())
        self.assertEqual((await self.agy.get_stats())["tokens"]["total"], 17)

    async def test_idle_choices_supersede_stale_model_and_level_reservations(self):
        await self.send("开始")
        raw = self.bridge.pi
        for op, reserved, confirmed in (
            ("model", ("demo", "beta"), ("demo", "alpha")),
            ("level", (("demo", "beta"), "high"), (("demo", "beta"), "off")),
        ):
            if op == "level":
                await self.bridge.configure("model", ("demo", "beta"))
                await self.send("再开始")
            await self.bridge.action(Button("", op, reserved), None)
            self.assertEqual(self.bridge.deferred[op], reserved)
            raw.events.put_nowait({"type": "agent_settled"})
            await until(lambda: self.bridge.run is None)
            await self.bridge.action(Button("", op, confirmed), None)
            self.assertEqual(self.bridge.deferred, {})
            await self.send("后续")
            self.assertEqual(raw.state["model"]["id"], "alpha" if op == "model" else "beta")
            self.assertEqual(raw.state["thinkingLevel"], "off")
            raw.events.put_nowait({"type": "agent_settled"})
            await until(lambda: self.bridge.run is None)

    async def test_busy_destination_preserves_live_session_and_lease(self):
        await self.bridge.ensure()
        old = self.bridge.backend
        sid = self.bridge.sid
        with self.db.lease(self.other.root), self.assertRaises(Refused):
            await self.bridge.connect(self.other)
        self.assertIs(self.bridge.backend, old)
        self.assertEqual(self.bridge.sid, sid)
        self.assertTrue(self.db.busy(self.project.root))
        self.assertFalse(old.dead)
        lease = self.bridge.lease
        await self.bridge.connect(self.project)
        self.assertIs(self.bridge.lease, lease)
        self.assertTrue(self.db.busy(self.project.root))

    async def test_failed_shutdown_does_not_leave_destination_locked(self):
        await self.bridge.ensure()
        self.bridge.pi.dead = True
        with self.assertRaises(Refused):
            await self.bridge.connect(self.other)
        self.assertFalse(self.db.busy(self.project.root))
        self.assertFalse(self.db.busy(self.other.root))

    async def test_missing_agy_file_rechecks_current_version_on_release(self):
        await self.send("/backend agy")
        await self.bridge.ensure()
        old = inspect_agy(
            self.project, self.bridge.file, self.cfg.agy_home,
            sid=self.bridge.sid, modified=10, updated_raw="old",
        )
        self.bridge.catalog.agy_cache[(self.project.name, old.sid)] = old
        new = replace(old, modified=20, signature="agy:sample-session:new")
        self.bridge.catalog.list_async.return_value = [new]
        await self.send("/release")
        self.assertTrue(self.db.released(new))
        self.assertFalse(self.db.released(old))
        self.assertIn("回到电脑继续", self.latest())

    def agy_history(self):
        item = inspect_agy(
            self.project, self.cfg.agy_home / "sessions" / "sample-session.agy",
            self.cfg.agy_home, sid="sample-session", title="示例历史", modified=10, updated_raw="old",
        )
        self.db.grant(item)
        self.bridge.catalog.list_async.return_value = [item]
        return item, (self.project.name, item.file, item.sid, "agy")

    async def test_agy_preview_and_resume_without_local_file_or_cached_history(self):
        item, arg = self.agy_history()
        self.assertFalse(item.file.exists())
        self.assertFalse(self.bridge.catalog.agy_cache)
        card = await self.bridge.peek(arg, None)
        self.assertIn("已交接，可继续", self.tg.visible(card))
        self.assertIn("示例历史", self.tg.visible(card))
        await self.bridge.update(click(self.tg.button(card, "继续此任务"), card))
        self.assertEqual(self.bridge.sid, item.sid)
        self.assertIs(self.bridge.backend, self.agy)
        self.assertFalse(self.db.released(item))
        self.assertGreaterEqual(self.bridge.catalog.list_async.await_count, 2)

    async def test_agy_resume_is_bound_to_preview_even_after_cache_and_grant_change(self):
        item, arg = self.agy_history()
        key = (self.project.name, item.sid)
        self.bridge.catalog.agy_cache[key] = item
        card = await self.bridge.peek(arg, None)
        new = replace(item, modified=20, signature="agy:sample-session:new")
        self.bridge.catalog.agy_cache[key] = new
        self.bridge.catalog.list_async.return_value = [new]
        self.db.grant(new)
        with self.assertRaises(Refused):
            await self.bridge.update(click(self.tg.button(card, "继续此任务"), card))
        self.agy.start.assert_not_awaited()
        self.assertTrue(self.db.released(new))

    async def test_agy_stale_cache_does_not_authorize_an_unverifiable_preview(self):
        item, arg = self.agy_history()
        self.bridge.catalog.agy_cache[(self.project.name, item.sid)] = item
        self.bridge.catalog.list_async.return_value = []
        with self.assertRaisesRegex(Refused, "无法确认"):
            await self.bridge.peek(arg, None)
        self.assertFalse(self.tg.messages)

    async def test_unverifiable_agy_history_does_not_confirm_handoff(self):
        await self.send("/backend agy")
        await self.bridge.ensure()
        self.bridge.catalog.list_async.side_effect = Refused("历史不可用")
        await self.send("/release")
        self.assertIn("未登记交接", self.latest())
        self.assertFalse(self.db.busy(self.project.root))
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM releases").fetchone()[0], 0)

    async def test_agy_resume_rejects_newer_version_even_if_preview_is_cached(self):
        await self.bridge.ensure()
        original = self.bridge.backend
        old = inspect_agy(
            self.project, self.cfg.agy_home / "sessions" / "sample-session.agy",
            self.cfg.agy_home, sid="sample-session", modified=10, updated_raw="old",
        )
        self.db.grant(old)
        self.bridge.catalog.agy_cache[(self.project.name, old.sid)] = old
        self.bridge.catalog.list_async.return_value = [replace(old, modified=20, signature="new")]
        with self.assertRaisesRegex(Refused, "已改变"):
            await self.bridge.connect(self.project, old)
        self.agy.start.assert_not_awaited()
        self.assertIs(self.bridge.backend, original)
        self.assertTrue(self.db.busy(self.project.root))

    async def test_claude_only_menu_and_commands_do_not_offer_unsupported_operations(self):
        self.bridge.cfg = replace(self.cfg, backend="claude", backends=("claude",))
        self.bridge.backend_name = "claude"
        await self.send("/start")
        keyboard = str(self.tg.messages[self.tg.counter]["reply_markup"])
        for label in ("历史任务", "最近答复", "释放给电脑", "压缩上下文"):
            self.assertNotIn(label, keyboard)
        self.assertNotIn("关闭会话", keyboard)
        await self.send("/history")
        self.assertIn("Claude 暂不支持", self.latest())
        self.bridge.catalog.list_async.assert_not_awaited()
        with self.assertRaisesRegex(Refused, "Claude 暂不支持"):
            await self.send("/last")
        await self.send("/context")
        self.assertNotIn("/compact", self.latest())
        self.assertIsNone(self.bridge.backend)
        with patch.object(Claude, "start", AsyncMock(return_value={"sessionId": "sample"})):
            await self.bridge.ensure()
            self.assertIsInstance(self.bridge.pi, Claude)
            await self.send("/menu")
            mid = self.tg.counter
            await self.bridge.update(click(self.tg.button(mid, "更多操作"), mid))
            keyboard = str(self.tg.messages[mid]["reply_markup"])
            self.assertIn("关闭会话", keyboard)
            for label in ("历史任务", "最近答复", "释放给电脑", "压缩上下文"):
                self.assertNotIn(label, keyboard)
            await self.send("/release")
        self.assertIn("暂不支持桌面交接", self.latest())
        self.assertNotIn("可以回到电脑", self.latest())

    async def test_codex_custom_compaction_rejected_before_card_or_rpc(self):
        await self.send("/backend codex")
        await self.bridge.ensure()
        await self.send("/context")
        self.assertNotIn("保留重点", self.latest())
        before = self.tg.counter
        with self.assertRaisesRegex(Refused, "自定义压缩"):
            await self.send("/compact 保留某个目标")
        with self.assertRaisesRegex(Refused, "自定义压缩"):
            await self.codex.compact("自定义")
        self.assertFalse(self.bridge.compacting)
        self.assertEqual(self.tg.counter, before)
        self.codex.rpc.assert_not_awaited()

    async def test_chat_switch_expires_prompts_callbacks_and_reservations(self):
        await self.bridge.ensure()
        await self.send("/menu")
        card = self.tg.counter
        key = self.tg.button(card, "模型")
        self.bridge.input = ("rename", self.bridge.sid)
        self.bridge.deferred["model"] = ("demo", "beta")
        await self.bridge.update(message("新消息", owner=456, chat=456))
        self.assertFalse(self.bridge.deferred)
        self.assertNotIn(key, self.bridge.ui.keys)
        self.assertIsNone(self.bridge.input)
        self.assertIsNotNone(self.bridge.run)
        self.assertEqual(self.bridge.pi.state["model"]["id"], "alpha")
        self.bridge.pi.events.put_nowait({"type": "agent_settled"})
        await until(lambda: self.bridge.run is None)
        await self.bridge.update(click(key, card))
        self.assertTrue(self.tg.calls[-1][1]["show_alert"])

    async def test_malformed_or_unsupported_updates_do_not_take_over_chat(self):
        self.bridge.input = ("search", None)
        for update in (
            {"message": None}, {"message": {"from": None, "chat": {}}},
            {"callback_query": {"id": "test", "message": None}},
            {"callback_query": True}, message(None, owner=456, chat=456),
            message(["bad"], owner=456, chat=456), message("  ", owner=456, chat=456),
        ):
            await self.bridge.update(update)
        self.assertEqual(self.bridge.input, ("search", None))
        self.assertEqual(self.bridge.active_chat, 123)
        self.assertFalse(self.tg.calls)

    async def test_slow_quota_probe_does_not_block_start_stop_or_report(self):
        await self.send("/backend codex")
        del self.codex.get_account_quota
        gate = asyncio.Event()

        async def rpc(method, *args, **kwargs):
            if method == "account/rateLimits/read":
                await gate.wait()
                return {"rateLimits": {"primary": {"usedPercent": 20}}}
            return {"turn": {"id": "turn-1"}}

        self.codex.rpc.side_effect = rpc
        task = self.codex._schedule_quota_refresh()
        try:
            async with asyncio.timeout(2):
                await self.send("开始")
                await self.send("/stop")
                self.codex._handle_notification("turn/completed", {"turn": {"status": "interrupted"}})
                await until(lambda: self.bridge.run is None)
                self.assertIn("任务已停止", self.latest())
                self.assertFalse(task.done())
                self.assertIs(task, self.codex._schedule_quota_refresh())
        finally:
            gate.set()
            await task
        self.assertEqual((await self.codex.get_account_quota(refresh=False))["windows"][0]["remainingPercent"], 80)

    async def test_event_errors_are_logged_without_exception_text_or_traceback(self):
        await self.bridge.ensure()
        self.bridge.tool = AsyncMock(side_effect=RuntimeError("sensitive example"))
        with self.assertLogs("pi_remote.bridge", level="ERROR") as captured:
            self.bridge.pi.events.put_nowait({"type": "extension_ui_request"})
            await until(lambda: bool(captured.output))
        self.assertIn("RuntimeError", captured.output[0])
        self.assertNotIn("sensitive example", captured.output[0])
        self.assertNotIn("Traceback", captured.output[0])

    async def test_permissions_report_the_configured_backend_mode(self):
        for backend, expected in (("codex", "workspace-write"), ("agy", "未开启"), ("claude", "default")):
            await self.send(f"/backend {backend}")
            await self.send("/permissions")
            self.assertIn(expected, self.latest())
            self.assertIsNone(self.bridge.backend)


class BackendProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_errors_are_scoped_to_one_turn_and_respect_retry(self):
        client = Codex()
        for turn_id, stale, retry in (("a", False, False), ("b", False, True), ("c", True, False)):
            client.rpc = AsyncMock(return_value={"turn": {"id": turn_id}})
            await client.start_turn("test")
            client._handle_notification("error", {
                "turnId": "a" if stale else turn_id,
                "error": {"message": "error"}, "willRetry": retry,
            })
            client._handle_notification("turn/completed", {"turn": {"id": turn_id, "status": "completed"}})
            events = []
            while not client.events.empty():
                events.append(client.events.get_nowait()["type"])
            expected = [] if stale else ["auto_retry_start"] if retry else ["message_end"]
            self.assertEqual(events, [*expected, "agent_settled"])

    async def test_codex_endless_distinct_cursors_have_a_finite_page_budget(self):
        client = Codex()
        client.models_cache = {"old": {"model": "old"}}
        client.rpc = AsyncMock(side_effect=[{"data": [], "nextCursor": str(i)} for i in range(101)])
        with self.assertRaisesRegex(Refused, "分页过多"):
            await client.get_available_models()
        self.assertEqual(client.rpc.await_count, 100)
        self.assertEqual(list(client.models_cache), ["old"])

    async def test_late_completion_does_not_end_a_different_codex_turn(self):
        client = Codex()
        client.active_turn_id = "current"
        client._handle_notification("turn/completed", {"turn": {"id": "old", "status": "failed"}})
        self.assertTrue(client.events.empty())
        self.assertEqual(client.active_turn_id, "current")
        for _ in range(2):
            client._handle_notification("turn/completed", {"turn": {"id": "current", "status": "completed"}})
        self.assertEqual(client.events.get_nowait()["type"], "agent_settled")
        self.assertTrue(client.events.empty())

    async def test_agy_cancelled_quota_caller_leaves_the_shared_probe_running(self):
        client = Agy()
        client._agy_bin = "mock-only"
        gate = asyncio.Event()

        async def probe():
            await gate.wait()
            return {"ok": False, "reason": "unsupported"}

        client._probe_cli_quota = probe
        probe_task = client._schedule_quota_refresh()
        caller = asyncio.create_task(client.get_account_quota(refresh=True))
        await asyncio.sleep(0)
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        self.assertFalse(probe_task.done())
        gate.set()
        await probe_task

    async def test_codex_malformed_pages_do_not_commit_partial_state(self):
        for malformed in (
            None, [], {}, {"data": None}, {"data": [{}]}, {"data": [1]},
            {"data": [], "nextCursor": 1}, {"data": [], "nextCursor": "more"},
        ):
            with self.subTest(malformed=malformed):
                client = Codex()
                client.models_cache = {"old": {"model": "old"}}
                first = {"data": [{"model": "new", "isDefault": True}], "nextCursor": "more"}
                client.rpc = AsyncMock(side_effect=[first, malformed])
                with self.assertRaises(Refused):
                    await client.get_available_models()
                self.assertEqual(list(client.models_cache), ["old"])
                self.assertEqual(client.model, "")
                self.assertEqual(client.rpc.await_count, 2)

    async def test_agy_model_and_effort_require_actual_readback(self):
        client = Agy()
        options = [
            {"configId": "model", "currentValue": "alpha"},
            {"configId": "effort", "currentValue": "medium"},
        ]
        client._ingest_config_options(options)
        client.rpc = AsyncMock(return_value={"configOptions": options})
        with self.assertRaisesRegex(Refused, "实际为 alpha"):
            await client.set_model("", "beta")
        with self.assertRaisesRegex(Refused, "实际为 medium"):
            await client.set_thinking_level("high")
        client.rpc.return_value = {}
        with self.assertRaisesRegex(Refused, "未返回实际值"):
            await client.set_model("", "alpha")
        self.assertEqual(client.model, "alpha")
        self.assertEqual(client.thinking_level, "medium")

    async def test_agy_accepts_notification_during_update_and_rejects_unverified_legacy_model(self):
        client = Agy()
        client.rpc = AsyncMock(return_value={})
        with self.assertRaisesRegex(Refused, "未确认"):
            await client.set_model("", "alpha")
        self.assertFalse(client.model)
        client._ingest_config_options([{"configId": "model", "currentValue": "alpha"}])

        async def update(*args):
            client._handle_notification("session/update", {
                "sessionUpdate": "config_option_update",
                "configOptions": [{"configId": "model", "currentValue": "beta"}],
            })
            return {}

        client.rpc.side_effect = update
        self.assertEqual((await client.set_model("", "beta"))["model"]["id"], "beta")

    async def test_agy_permission_decisions_require_explicit_known_grant(self):
        client = Agy()
        client._send = AsyncMock()
        options = [{"kind": "allow_once", "optionId": "one"}, {"kind": "allow_always", "optionId": "many"}]
        for skip, choices, expected in (
            (False, options, {"outcome": "cancelled"}),
            (True, [{"kind": "other", "optionId": "disallow"}], {"outcome": "cancelled"}),
            (True, options, {"outcome": "selected", "optionId": "one"}),
        ):
            with self.subTest(skip=skip, choices=choices):
                client._skip_permissions = skip
                await client._reply_server_request(1, "session/request_permission", {"options": choices})
                self.assertEqual(client._send.await_args.args[0]["result"]["outcome"], expected)
