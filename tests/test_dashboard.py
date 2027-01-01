"""Offline replays for the private task board and the opt-in monitor (R07/R08)."""

import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pi_remote.config import Refused
from pi_remote.dashboard import Dashboard, TaskView
from pi_remote.load import HostLoad
from pi_remote.state import State
from pi_remote.telegram import TelegramError
from tests.support import FakeTelegram, isolated_home


def query(mid, thread, data, chat=123):
    msg = {"message_id": mid, "chat": {"id": chat, "type": "private"}}
    if thread:
        msg.update(message_thread_id=thread, is_topic_message=True)
    return {"id": "question", "from": {"id": chat}, "message": msg, "data": data}


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="看板 test ")))
        self.enterContext(isolated_home(base))
        self.db = State(base / "state")
        self.addCleanup(self.db.db.close)
        self.tg = FakeTelegram()
        self.now = 1000
        self.enterContext(patch("pi_remote.dashboard.monotonic", lambda: self.now))
        self.sample = self.enterContext(patch.object(HostLoad, "sample", return_value="CPU 使用率 不可用"))
        self.stop = AsyncMock()
        self.task = TaskView(
            7, "项目 甲", "Codex", "running", "回放检查", "执行测试", 65, 3, "original-run"
        )
        self.tasks = [self.task]
        self.board = self.make_board()

    def make_board(self, bot=901, chat=123, username="fixture_bot", tasks=None):
        return Dashboard(
            self.db, bot, chat, lambda thread: self.tg.for_topic(chat, thread),
            lambda: self.tasks if tasks is None else tasks, self.stop, username=username,
        )

    def calls(self, method):
        return [body for name, body in self.tg.calls if name == method]

    def buttons(self, mid):
        return [b for row in self.tg.messages[mid]["reply_markup"]["inline_keyboard"] for b in row]

    async def tap(self, mid, thread, label, board=None):
        cb = query(mid, thread, self.tg.button(mid, label))
        self.assertTrue(await (board or self.board).callback(thread, cb))

    async def test_paginated_live_snapshot_has_metrics_links_status_and_manual_refresh(self):
        states = ["idle", "failed", "done", "interrupted", "stopped", "unsent",
                  "waiting", "stopping", "compacting", "running", "running"]
        for i, state in enumerate(states, 10):
            self.tasks.append(TaskView(i, f"样本{i}", "Agy", state, updated=i, run_id=f"run-{i}"))
        mid = await self.board.command(22, "tasks")
        self.assertEqual(self.tg.messages[mid]["message_thread_id"], 22)
        first = self.tg.visible(mid)
        for text in ("项目 甲", "Codex", "回放检查", "执行测试", "01:05", "排队 3", "CPU", "1/3"):
            self.assertIn(text, first)
        self.assertNotIn("样本10", first)
        keys = self.buttons(mid)
        self.assertIn("https://t.me/fixture_bot/7", [b.get("url") for b in keys])
        self.assertNotIn("停止话题 #17", str(keys))
        self.assertNotIn("停止话题 #18", str(keys))
        for button in keys:
            if "callback_data" in button:
                self.assertTrue(button["callback_data"].startswith("dash:"))
                self.assertLessEqual(len(button["callback_data"].encode()), 64)
        self.assertNotIn(self.task.run_id, str(self.tg.calls))
        self.task.phase = "完成检查"
        await self.board.tick()
        self.assertEqual(first, self.tg.visible(mid))
        await self.tap(mid, 22, "刷新")
        self.assertIn(self.task.phase, self.tg.visible(mid))
        pages = [self.tg.visible(mid)]
        for _ in range(2):
            await self.tap(mid, 22, "下一页")
            pages.append(self.tg.visible(mid))
        all_text = "\n".join(pages)
        for task in self.tasks:
            self.assertEqual(all_text.count(task.project), 1)
        for text in ("Agy", "等待回答", "停止中", "压缩中", "已完成", "投递未确认", "失败", "中断", "已停止", "空闲"):
            self.assertIn(text, all_text)
        self.assertLess(all_text.index("样本15"), all_text.index("样本11"))
        await self.tap(mid, 22, "上一页")
        self.assertEqual(self.tg.counter, mid)
        self.assertEqual(len(self.calls("answerCallbackQuery")), 4)
        for body in self.calls("editMessageText"):
            self.assertEqual((body["chat_id"], body["message_id"]), (123, mid))
            self.assertNotIn("message_thread_id", body)
        self.sample.assert_called_once()
        self.assertFalse(self.db.db.execute("SELECT * FROM kv").fetchall())

    async def test_no_username_plain_chat_and_scoped_callbacks(self):
        self.tasks.append(TaskView(0, "普通项目", "Pi", "idle"))
        board = self.make_board(username="")
        mid = await board.command(0, "tasks")
        self.assertNotIn("message_thread_id", self.tg.messages[mid])
        self.assertNotIn("url", str(self.buttons(mid)))
        self.assertFalse(await board.callback(0, query(mid, 0, "other")))
        self.assertEqual(self.calls("answerCallbackQuery"), [])
        data = self.tg.button(mid, "查看话题")
        for override in (
            {"message_id": mid + 1}, {"message_id": True}, {"is_topic_message": True},
            {"message_thread_id": False}, {"message_thread_id": 0}, {"date": 0},
            {"chat": {"id": 456, "type": "private"}}, {"chat": {"id": 123, "type": "group"}},
        ):
            cb = query(mid, 0, data)
            cb["message"].update(override)
            self.assertTrue(await board.callback(0, cb))
            self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        self.assertTrue(await board.callback(7, query(mid, 7, data)))
        forged = query(mid, 0, data)
        forged["from"]["id"] = 456
        self.assertTrue(await board.callback(0, forged))
        self.assertFalse(self.calls("editMessageText"))
        await self.tap(mid, 0, "查看话题", board)
        self.assertIn("任务详情", self.tg.visible(mid))
        await self.tap(mid, 0, "返回", board)
        self.assertIn("普通私聊", self.tg.visible(mid))
        other = self.make_board(chat=456, tasks=[])
        new = await other.command(0, "tasks")
        self.assertIn("暂无任务", self.tg.visible(new))
        self.assertNotIn(self.task.project, self.tg.visible(new))
        await other.callback(0, query(new, 0, self.tg.button(mid, "停止"), chat=456))
        self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        self.stop.assert_not_awaited()

    async def test_run_change_invalidates_both_steps_even_when_reusing_the_row(self):
        mid = await self.board.command(12, "tasks")
        data = self.tg.button(mid, "停止")
        for source in (0, 11, True):
            await self.board.callback(12, query(mid, source, data))
            self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        self.task.run_id = "replacement"
        await self.tap(mid, 12, "停止")
        self.assertIn("任务已变化", self.tg.visible(mid))
        self.assertNotIn("确认停止", str(self.buttons(mid)))
        await self.tap(mid, 12, "停止")
        self.assertIn("话题 #7", self.tg.visible(mid))
        self.task.run_id = "third"
        await self.tap(mid, 12, "确认停止")
        self.assertIn("任务已变化", self.tg.visible(mid))
        self.task.status = "stopping"
        await self.tap(mid, 12, "停止")
        self.assertNotIn("停止", str(self.buttons(mid)))
        self.stop.assert_not_awaited()

    async def test_cancel_expire_restart_and_forged_confirm_are_harmless(self):
        mid = await self.board.command(12, "tasks")
        await self.tap(mid, 12, "停止")
        old = query(mid, 12, self.tg.button(mid, "确认停止"))
        await self.tap(mid, 12, "取消")
        await self.board.callback(12, old)
        self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        await self.tap(mid, 12, "停止")
        confirm = self.tg.button(mid, "确认停止")
        for replay in [query(mid + 1, 12, confirm), query(mid, 12, "dash:confirm:7")]:
            await self.board.callback(12, replay)
            self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        await self.make_board().callback(12, query(mid, 12, confirm))
        self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        self.now += 61
        await self.board.callback(12, query(mid, 12, confirm))
        self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        self.stop.assert_not_awaited()

    async def test_consume_confirm_before_waiting_for_topic_without_lock_inversion(self):
        topic_lock, entered = asyncio.Lock(), asyncio.Event()

        async def guarded_stop(thread, run_id):
            entered.set()
            async with topic_lock:
                self.task.status = "stopping"

        self.stop.side_effect = guarded_stop
        self.task.status = "waiting"
        mid = await self.board.command(12, "tasks")
        await self.tap(mid, 12, "停止")
        self.stop.assert_not_awaited()
        cb = query(mid, 12, self.tg.button(mid, "确认停止"))
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            async with topic_lock:
                group.create_task(self.board.callback(12, cb))
                await entered.wait()
                # A topic's own menu may open either panel while holding its lock.
                await self.board.command(7, "tasks")
                await self.board.command(7, "monitor")
                await self.board.callback(12, cb)
                self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        self.stop.assert_awaited_once_with(7, "original-run")
        self.assertIn("已请求停止", self.tg.visible(mid))

    async def test_refusal_during_locked_recheck_updates_only_the_source_card(self):
        self.stop.side_effect = Refused("目标任务已切换。")
        mid = await self.board.command(13, "tasks")
        await self.tap(mid, 13, "停止")
        await self.tap(mid, 13, "确认停止")
        self.assertIn("目标任务已切换", self.tg.visible(mid))
        self.assertEqual(self.tg.counter, mid)
        self.assertEqual(len(self.calls("answerCallbackQuery")), 2)

    async def test_failed_edit_after_stop_does_not_replay_or_send_a_replacement(self):
        mid = await self.board.command(13, "tasks")
        await self.tap(mid, 13, "停止")
        cb = query(mid, 13, self.tg.button(mid, "确认停止"))

        def lost(method, body):
            if method == "editMessageText":
                raise TelegramError(0, "lost receipt")

        self.tg.fail = lost
        self.assertTrue(await self.board.callback(13, cb))
        self.assertTrue(await self.board.callback(13, cb))
        self.stop.assert_awaited_once_with(7, "original-run")
        self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        self.assertEqual(self.tg.counter, mid)

    async def test_monitor_pin_failure_restart_scope_repeated_on_and_off_in_another_topic(self):
        def no_pin(method, body):
            if method == "pinChatMessage":
                raise TelegramError(403, "no pin permission")

        self.tg.fail = no_pin
        self.task.phase = "执行命令 echo tool-argument"
        self.task.title = "prompt-body"
        self.tasks.append(TaskView(8, "fixture/private", "Pi", "idle"))
        await asyncio.gather(
            self.board.command(8, "monitor"), self.board.command(8, "monitor", "on")
        )
        mid = self.tg.counter
        self.assertEqual(len(self.tg.messages), 1)
        self.assertEqual(self.tg.messages[mid]["message_thread_id"], 8)
        self.assertEqual(self.calls("pinChatMessage"), [
            {"chat_id": 123, "message_id": mid, "disable_notification": True}
        ])
        for secret in (self.task.run_id, self.task.title, "tool-argument", "fixture/private"):
            self.assertNotIn(secret, str(self.tg.calls))
        rows = self.db.db.execute("SELECT k,v FROM kv").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0][1]), {"thread_id": 8, "message_id": mid})
        await self.board.command(10, "monitor", "on")
        self.assertEqual(self.tg.counter, mid + 1)
        self.assertIn("已在话题 #8 常驻", self.tg.visible(self.tg.counter))
        self.assertEqual(self.tg.messages[self.tg.counter]["message_thread_id"], 10)
        await self.make_board(chat=456).tick()
        await self.make_board(bot=902).tick()
        self.assertFalse(self.calls("editMessageText"))
        restored = self.make_board()
        await restored.tick()
        edit, = self.calls("editMessageText")
        self.assertEqual((edit["chat_id"], edit["message_id"]), (123, mid))
        self.assertNotIn("message_thread_id", edit)
        self.assertEqual(len(self.calls("pinChatMessage")), 1)
        await restored.command(11, "monitor", "off")
        self.assertEqual(self.calls("unpinChatMessage"), [{"chat_id": 123, "message_id": mid}])
        self.assertEqual(self.tg.messages[self.tg.counter]["message_thread_id"], 11)
        self.assertIn("已关闭", self.tg.visible(self.tg.counter))
        self.assertIsNone(self.db.get(rows[0][0]))
        n = len(self.tg.calls)
        self.now += 90
        await restored.tick()
        await self.make_board().tick()
        self.assertEqual(len(self.tg.calls), n)

    async def test_monitor_pages_and_tasks_share_throttled_samples_and_never_auto_send(self):
        self.tasks.extend(TaskView(i, f"仓库{i}", "Pi", "running") for i in range(10, 17))
        mid = await self.board.command(0, "monitor")
        self.assertNotIn("message_thread_id", self.tg.messages[mid])
        await self.tap(mid, 0, "下一页")
        self.assertIn("仓库16", self.tg.visible(mid))
        self.assertNotIn("停止", str(self.buttons(mid)))
        board_mid = await self.board.command(9, "tasks")
        self.assertIn("CPU", self.tg.visible(board_mid))
        self.sample.assert_called_once()
        self.now += 19
        await self.board.tick()
        self.assertEqual(len(self.calls("editMessageText")), 1)
        self.sample.return_value = "CPU 使用率 25.0%"
        self.now += 1
        await asyncio.gather(self.board.tick(), self.board.tick(), self.tap(board_mid, 9, "刷新"))
        self.assertEqual(self.sample.call_count, 2)
        self.assertIn("25.0%", self.tg.visible(board_mid))
        self.assertIn("25.0%", self.tg.visible(mid))
        self.assertIn("仓库16", self.tg.visible(mid))
        self.assertEqual(self.tg.counter, board_mid)

    async def test_retry_after_transient_backoff_and_permanent_deletion(self):
        mid = await self.board.command(1, "monitor")
        error = TelegramError(429, retry=71)

        def reject_edit(method, body):
            if method == "editMessageText" and error:
                raise error

        self.tg.fail = reject_edit
        self.now += 20
        await self.board.tick()
        self.now += 70
        await self.board.tick()
        await self.board.command(1, "monitor")
        self.assertEqual(len(self.calls("editMessageText")), 1)
        error = None
        self.now += 1
        await self.board.tick()
        self.assertEqual(len(self.calls("editMessageText")), 2)
        error = TelegramError(500)
        self.now += 20
        await self.board.tick()
        self.now += 29
        await self.board.tick()
        self.assertEqual(len(self.calls("editMessageText")), 3)
        self.now += 1
        await self.board.tick()
        self.now += 59
        await self.board.tick()
        self.assertEqual(len(self.calls("editMessageText")), 4)
        error = TelegramError(400, "message to edit not found")
        self.now += 1
        await self.board.tick()
        n = len(self.tg.calls)
        self.now += 3600
        await self.board.tick()
        await self.make_board().tick()
        self.assertEqual(len(self.tg.calls), n)
        self.assertEqual(self.tg.counter, mid)
        self.assertEqual(len(self.calls("pinChatMessage")), 1)

    async def test_unknown_send_receipt_never_creates_or_pins_a_replacement(self):
        def unknown(method, body):
            if method.startswith("send"):
                raise TelegramError(0, "ambiguous")

        self.tg.fail = unknown
        await self.board.command(12, "monitor")
        await self.board.command(12, "monitor")
        self.now += 3600
        await self.board.tick()
        await self.make_board().tick()
        self.assertEqual(len(self.tg.calls), 1)
        self.assertFalse(self.db.db.execute("SELECT * FROM kv").fetchall())

    async def test_off_is_durable_during_flood_wait_and_replies_in_plain_chat(self):
        def flood(method, body):
            if method == "pinChatMessage":
                raise TelegramError(429, retry=90)

        self.tg.fail = flood
        mid = await self.board.command(5, "monitor")
        self.now += 60
        await self.board.tick()
        await self.board.command(5, "monitor")
        self.assertEqual(self.tg.counter, mid)
        self.assertFalse(self.calls("editMessageText"))
        await self.board.command(0, "monitor", "off")
        self.assertIn("已关闭", self.tg.visible(mid + 1))
        self.assertIn("手动取消", self.tg.visible(mid + 1))
        self.assertNotIn("message_thread_id", self.tg.messages[mid + 1])
        n = len(self.tg.calls)
        self.now += 3600
        await self.board.tick()
        await self.make_board().tick()
        self.assertEqual(len(self.tg.calls), n)

    async def test_invalid_monitor_address_never_falls_back_to_another_topic(self):
        key = "dashboard:monitor:901:123"
        for thread, mid in ((True, 1), (-1, 1), (3, 0), (3, True), (3, 2**31)):
            self.db.set(key, {"thread_id": thread, "message_id": mid})
            await self.make_board().tick()
        with self.db.db:
            self.db.db.execute("UPDATE kv SET v=? WHERE k=?", ("bad-json", key))
        await self.make_board().tick()
        self.assertFalse(self.tg.calls)


class HostLoadTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("pi_remote.load.sys.platform", "linux"))
        self.avg = self.enterContext(
            patch("pi_remote.load.os.getloadavg", return_value=(1, 0.5, 0.2))
        )
        usage = SimpleNamespace(total=100 * 1024**3, free=40 * 1024**3)
        self.disk = self.enterContext(patch("pi_remote.load.shutil.disk_usage", return_value=usage))
        self.files = {
            "/proc/stat": "cpu 100 0 100 700 100 0 0 0 20 0\n",
            "/proc/meminfo": "MemTotal: 8388608 kB\nMemAvailable: 2097152 kB\n"
                             "SwapTotal: 2097152 kB\nSwapFree: 1048576 kB\n",
        }
        self.read = self.enterContext(patch(
            "pi_remote.load.open", create=True, side_effect=lambda path, **kw: io.StringIO(self.files[path])
        ))
        self.host = HostLoad()

    def test_linux_delta_skips_guest_and_counts_iowait_as_idle(self):
        first = self.host.sample()
        for part in ("CPU 使用率 不可用", "1.00 / 0.50 / 0.20", "物理内存 可用 2.0 GiB / 共 8.0 GiB",
                     "Swap 可用 1.0 GiB / 共 2.0 GiB", "磁盘 可用 40.0 GiB / 共 100.0 GiB"):
            self.assertIn(part, first)
        self.files["/proc/stat"] = "cpu 125 0 105 750 110 5 5 0 30 0\n"
        self.assertIn("CPU 使用率 40.0%", self.host.sample())
        self.assertIn("CPU 使用率 不可用", self.host.sample())
        self.files["/proc/stat"] = "cpu 1 0 0 1\n"
        self.assertIn("CPU 使用率 不可用", self.host.sample())

    def test_denied_malformed_and_disabled_are_distinct(self):
        self.files["/proc/stat"] = "invalid"
        self.files["/proc/meminfo"] = "MemTotal: unknown\nSwapTotal: 0 kB\n"
        self.avg.side_effect = OSError()
        self.disk.side_effect = PermissionError()
        text = self.host.sample()
        self.assertIn("Swap 未启用", text)
        self.assertEqual(text.count("不可用"), 4)
        self.read.side_effect = PermissionError()
        self.assertEqual(self.host.sample().count("不可用"), 5)

    def test_macos_uses_available_portable_metrics_without_proc_or_processes(self):
        with (patch("pi_remote.load.sys.platform", "darwin"),
              patch("pi_remote.load.os.sysconf", side_effect=ValueError())):
            text = self.host.sample()
        self.read.assert_not_called()
        self.assertIn("CPU 使用率 不可用", text)
        self.assertIn("1.00 / 0.50 / 0.20", text)
        self.assertIn("磁盘 可用", text)
        self.assertIn("Swap 不可用", text)
