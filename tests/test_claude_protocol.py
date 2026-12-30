"""Claude stream-json responses must complete the real Telegram bridge lifecycle."""

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pi_remote.backend import model_key
from pi_remote.bridge import Bridge
from pi_remote.config import Refused
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, click, config, message, until

LEVELS = ["low", "medium", "high", "xhigh", "max"]


class StreamProcess:
    def __init__(self):
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.requests = []
        self.effort = "max"
        self.model = "claude-opus-test"
        self.fail = {}
        self.hold = set()
        self.clamp = False
        self.settings_reply = None
        self.context = {"totalTokens": 1234, "rawMaxTokens": 200000, "maxTokens": 180000, "percentage": 1}

    def emit(self, msg):
        self.stdout.feed_data((json.dumps(msg) + "\n").encode())

    def write(self, data):
        msg = json.loads(data)
        self.requests.append(msg)
        if msg["type"] != "control_request":
            return
        request = msg["request"]
        kind = request["subtype"]
        if kind in self.hold:
            return
        response = {"subtype": "success", "request_id": msg["request_id"]}
        if kind in self.fail:
            response.update(subtype="error", error=self.fail[kind])
        elif kind == "initialize":
            response["response"] = {"models": [
                {"value": "opus", "resolvedModel": "claude-opus-test",
                 "supportsEffort": True, "supportedEffortLevels": LEVELS},
                {"value": "sonnet", "resolvedModel": "claude-sonnet-test",
                 "supportsEffort": True, "supportedEffortLevels": LEVELS[:3]},
                {"value": "blocked", "disabled": True},
            ]}
        elif kind == "get_settings":
            response["response"] = {"applied": {"model": self.model, "effort": self.effort}}
            if self.settings_reply is not None:
                response["response"] = self.settings_reply
        elif kind == "get_context_usage":
            response["response"] = self.context
        elif kind == "apply_flag_settings":
            if not self.clamp:
                self.effort = request["settings"]["effortLevel"]
        elif kind == "set_model":
            self.model = "claude-" + request["model"] + "-test"
            self.effort = "high"
        self.emit({"type": "control_response", "response": response})

    async def drain(self):
        await asyncio.sleep(0)

    def terminate(self):
        self.returncode = 0
        self.stdout.feed_eof()

    kill = terminate

    async def wait(self):
        return self.returncode

    def result(self, text="正常回复", **extra):
        self.emit({
            "type": "result", "subtype": "success", "is_error": False,
            "result": text, "usage": {"input_tokens": 11, "output_tokens": 7,
                "cache_read_input_tokens": 5, "cache_creation_input_tokens": 3},
            **extra,
        })


class ClaudeProtocol(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cfg, self.project = config(Path(temp.name).resolve())
        self.cfg = replace(cfg, backend="claude", backends=("claude",))
        self.state = State(self.cfg.state)
        self.addCleanup(self.state.db.close)
        self.tg = FakeTelegram()
        self.bridge = Bridge(self.cfg, self.state, self.tg, FakePi)
        self.process = StreamProcess()
        self.spawn = patch("pi_remote.claude.asyncio.create_subprocess_exec", return_value=self.process)
        self.spawn_mock = self.spawn.start()
        self.addCleanup(self.spawn.stop)
        self.addAsyncCleanup(self.bridge.shutdown)

    async def start(self, text="你好"):
        await self.bridge.update(message(text))
        self.assertIsNotNone(self.bridge.run)
        return self.bridge.run

    async def test_delayed_result_reaches_telegram_and_next_turn(self):
        first = await self.start()
        await asyncio.sleep(0.02)
        self.assertIs(self.bridge.run, first)
        self.assertNotIn("未启动模型", self.tg.visible(first.card))
        user = next(r for r in self.process.requests if r["type"] == "user")
        self.assertEqual(user["message"]["content"], "你好")
        argv = self.spawn_mock.call_args.args
        self.assertNotIn("--effort", argv)
        self.assertNotIn("--model", argv)
        self.assertNotIn("--append-system-prompt", argv)

        self.process.result("第一条正常回复")
        await until(lambda: self.bridge.run is None)
        self.assertEqual(first.answer, "第一条正常回复")
        self.assertEqual(first.usage["totalTokens"], 26)
        self.assertIn("第一条正常回复", "\n".join(self.tg.visible(m) for m in self.tg.messages))

        second = await self.start("第二条")
        self.process.result("第二条正常回复")
        await until(lambda: self.bridge.run is None)
        self.assertEqual(second.answer, "第二条正常回复")
        self.assertEqual(second.turns, 1)

    async def test_assistant_result_no_duplicate_or_private_thinking(self):
        run = await self.start()
        self.process.emit({"type": "stream_event", "event": {
            "type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "secret"}}})
        self.process.emit({"type": "stream_event", "event": {
            "type": "content_block_delta", "delta": {"type": "text_delta", "text": "公开回复"}}})
        self.process.emit({"type": "assistant", "message": {
            "id": "a1", "model": "claude-opus-test", "content": [
                {"type": "thinking", "thinking": "secret"}, {"type": "text", "text": "公开回复"}],
            "usage": {"input_tokens": 11, "output_tokens": 7}}})
        await until(lambda: run.draft == "公开回复")
        self.assertIs(self.bridge.run, run)
        self.process.result("公开回复")
        self.process.result("不应重复收尾")
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "公开回复")
        self.assertEqual(run.usage["totalTokens"], 26)
        visible = "\n".join(self.tg.visible(m) for m in self.tg.messages)
        self.assertNotIn("secret", visible)
        self.assertNotIn("不应重复收尾", visible)

    async def test_live_thinking_phase_and_public_progress_without_preview(self):
        run = await self.start()
        self.assertFalse(run.preview)
        self.process.emit({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "live"}}})
        self.process.emit({"type": "stream_event", "event": {"type": "content_block_start",
                           "content_block": {"type": "thinking", "thinking": "private chain"}}})
        self.process.emit({"type": "stream_event", "event": {"type": "content_block_delta",
                           "delta": {"type": "thinking_delta", "thinking": "private chain"}}})
        await until(lambda: run.phase == "模型正在思考")
        await self.bridge.show_run(run)
        self.assertIn("模型正在思考", self.tg.visible(run.card))
        self.process.emit({"type": "stream_event", "event": {"type": "content_block_delta",
                           "delta": {"type": "text_delta", "text": "正在检查文件。"}}})
        await until(lambda: run.public_update == "正在检查文件。")
        await self.bridge.show_run(run)
        visible = self.tg.visible(run.card)
        self.assertIn("Claude 进展", visible)
        self.assertIn("正在检查文件。", visible)
        self.assertNotIn("private chain", visible)
        self.assertEqual(run.answer, "")
        self.process.result("检查完成")
        await until(lambda: self.bridge.run is None)
        visible = "\n".join(self.tg.visible(m) for m in self.tg.messages)
        self.assertNotIn("private chain", visible)
        self.assertNotIn("正在检查文件。", visible)

    async def test_stream_usage_reconciles_snapshots_result_and_next_prompt(self):
        run = await self.start()
        first = {"input_tokens": 100, "output_tokens": 1,
                 "cache_read_input_tokens": 20, "cache_creation_input_tokens": 30}
        self.process.emit({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "usage": first}}})
        await until(lambda: run.usage.get("totalTokens") == 151)
        for _ in range(2):
            self.process.emit({"type": "stream_event", "event": {"type": "message_delta", "usage": {"output_tokens": 7}}})
            self.process.emit({"type": "assistant", "message": {"id": "m1", "usage": first, "content": []}})
        await until(lambda: run.usage.get("totalTokens") == 157)
        self.process.emit({"type": "stream_event", "parent_tool_use_id": "child", "event": {
            "type": "message_start", "message": {"id": "nested", "usage": {"input_tokens": 500}}}})
        self.process.emit({"type": "stream_event", "event": {"type": "message_start", "message": {
            "id": "m2", "usage": {"input_tokens": 200, "output_tokens": 0}}}})
        self.process.emit({"type": "stream_event", "event": {"type": "message_delta", "usage": {"output_tokens": 9}}})
        await until(lambda: run.usage.get("totalTokens") == 366)
        self.assertIs(self.bridge.run, run)
        await self.bridge.show_run(run)
        self.assertIn("用量 366 tokens", self.tg.visible(run.card))
        final = {"input_tokens": 310, "output_tokens": 16,
                 "cache_read_input_tokens": 20, "cache_creation_input_tokens": 30}
        self.process.result("完成", usage=final)
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.usage["totalTokens"], 376)
        self.assertEqual(self.bridge.stats["tokens"]["total"], 376)

        next_run = await self.start("下一条")
        self.process.emit({"type": "stream_event", "event": {"type": "message_start", "message": {
            "id": "m3", "usage": {"input_tokens": 10, "output_tokens": 2}}}})
        await until(lambda: next_run.usage.get("totalTokens") == 12)
        self.process.result("继续完成", usage={"input_tokens": 10, "output_tokens": 4})
        await until(lambda: self.bridge.run is None)
        self.assertEqual(next_run.usage["totalTokens"], 14)
        self.assertEqual(self.bridge.stats["tokens"]["total"], 390)

    async def test_native_context_tracks_compaction_without_using_billed_total(self):
        run = await self.start()
        await until(lambda: run.context_usage is not None)
        self.assertEqual(run.context_usage, {"tokens": 1234, "contextWindow": 200000, "percent": .617})
        self.process.context = {"totalTokens": 900, "rawMaxTokens": 1000000, "maxTokens": 900000,
                                "apiUsage": {"input_tokens": 99999999}}
        await self.bridge.backend._refresh_context()
        await until(lambda: run.context_usage["tokens"] == 900)
        self.assertEqual(run.context_usage["contextWindow"], 1000000)
        self.assertIsNone(run.usage.get("totalTokens"))
        self.process.context = {"totalTokens": 800, "maxTokens": 180000}
        await self.bridge.backend._refresh_context()
        await until(lambda: run.context_usage["tokens"] == 800)
        self.assertEqual(run.context_usage["contextWindow"], 180000)
        self.process.context = ["unexpected optional response"]
        await self.bridge.backend._refresh_context()
        self.assertEqual(run.context_usage["tokens"], 800)
        self.assertFalse(self.bridge.backend.dead)
        await self.bridge.show_run(run)
        self.assertIn("上下文", self.tg.visible(run.card))
        self.process.result()
        await until(lambda: self.bridge.run is None)

    async def test_unsupported_context_is_optional_and_missing_usage_is_not_zero(self):
        self.process.fail["get_context_usage"] = "Unsupported control request subtype: get_context_usage"
        run = await self.start()
        self.process.emit({"type": "assistant", "message": {"id": "no-usage", "content": [{"type": "text", "text": "仍可回复"}]}})
        await until(lambda: run.public_update == "仍可回复")
        self.assertFalse(self.bridge.backend._context_supported)
        self.assertIsNone(run.context_usage)
        self.assertNotIn("totalTokens", run.usage)
        self.process.result("仍可回复", usage={})
        await until(lambda: self.bridge.run is None)
        self.assertNotIn("totalTokens", run.usage)
        self.assertEqual(len([r for r in self.process.requests if r.get("request", {}).get("subtype") == "get_context_usage"]), 1)

    async def test_queued_prompt_starts_only_after_previous_result(self):
        first = await self.start()
        await self.bridge.update(message("排队消息"))
        self.assertIs(self.bridge.run, first)
        self.assertEqual(len([r for r in self.process.requests if r["type"] == "user"]), 1)
        self.process.result("第一条结束")
        await until(lambda: self.bridge.run is not None and self.bridge.run is not first)
        second = self.bridge.run
        users = [r for r in self.process.requests if r["type"] == "user"]
        self.assertEqual(users[-1]["message"]["content"], "排队消息")
        self.process.result("队列回复")
        await until(lambda: self.bridge.run is None)
        self.assertEqual(second.answer, "队列回复")
        self.assertFalse(self.bridge.queue)

    async def test_tool_progress_tracks_native_events_without_finishing_between_steps(self):
        run = await self.start()
        tool = {"type": "assistant", "message": {"id": "a1", "content": [
            {"type": "tool_use", "id": "t1", "name": "Write",
             "input": {"file_path": "sample.txt", "content": "private payload"}},
        ]}}
        self.process.emit(tool)
        self.process.emit(tool)
        await until(lambda: "t1" in run.active_tools)
        self.assertEqual(len(run.milestones), 1)
        self.assertIs(self.bridge.run, run)
        result = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "private tool output", "is_error": True},
        ]}}
        self.process.emit(result)
        self.process.emit(result)
        await until(lambda: not run.active_tools)
        self.assertEqual(run.milestones[0]["status"], "error")
        self.process.emit({"type": "assistant", "parent_tool_use_id": "nested", "message": {
            "id": "child", "content": [{"type": "tool_use", "id": "childtool", "name": "Bash"}]}})
        self.process.emit({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "a2"}}})
        self.process.emit({"type": "assistant", "message": {"id": "a2", "content": [{"type": "text", "text": "无法写入"}]}})
        await until(lambda: run.turns == 2)
        self.assertIs(self.bridge.run, run)
        self.process.result("无法写入", num_turns=2, stop_reason="end_turn")
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.turns, 2)
        self.assertEqual(len(run.milestones), 1)
        visible = "\n".join(self.tg.visible(m) for m in self.tg.messages)
        self.assertNotIn("private payload", visible)
        self.assertNotIn("private tool output", visible)
        self.assertIn("本轮回复结束", visible)

    async def test_native_end_turn_does_not_claim_task_done_or_inject_continue(self):
        run = await self.start("执行多步任务")
        with self.assertLogs("pi_remote.claude", level="INFO") as logs:
            self.process.result("第一步完成，接下来我会继续。", num_turns=1, stop_reason="end_turn")
            await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "第一步完成，接下来我会继续。")
        self.assertIn("stop_reason=end_turn turns=1 tools=0 tool_results=0", "\n".join(logs.output))
        self.assertEqual(len([r for r in self.process.requests if r["type"] == "user"]), 1)
        visible = "\n".join(self.tg.visible(m) for m in self.tg.messages)
        self.assertIn("本轮回复结束", visible)
        self.assertNotIn("任务完成", visible)

    async def test_background_result_waits_for_native_continuation_before_queue(self):
        run = await self.start("执行后台任务")
        self.process.emit({"type": "system", "subtype": "task_started", "task_id": "bg1"})
        self.process.result("已开始，稍后继续", num_turns=2)
        await until(lambda: run.answer == "已开始，稍后继续")
        self.assertIs(self.bridge.run, run)
        self.assertIn("后台任务", run.phase)
        await self.bridge.update(message("排队消息"))
        self.assertEqual(len([r for r in self.process.requests if r["type"] == "user"]), 1)

        self.process.emit({"type": "system", "subtype": "task_updated", "task_id": "bg1",
                           "patch": {"status": "completed"}})
        self.process.emit({"type": "system", "subtype": "task_notification", "task_id": "bg1", "status": "completed"})
        self.process.emit({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
        await until(lambda: "处理后台结果" in run.phase)
        self.assertIs(self.bridge.run, run)
        self.process.emit({"type": "system", "subtype": "init"})
        self.process.result("后台结果已验证", num_turns=1)
        await until(lambda: self.bridge.run is not None and self.bridge.run is not run)
        self.assertEqual(run.answer, "后台结果已验证")
        self.assertEqual(run.turns, 3)
        self.assertEqual(run.usage["totalTokens"], 52)
        self.assertEqual([r["message"]["content"] for r in self.process.requests if r["type"] == "user"],
                         ["执行后台任务", "排队消息"])
        self.process.result("队列完成")
        await until(lambda: self.bridge.run is None)

    async def test_background_completion_during_query_does_not_lose_queued_notification(self):
        run = await self.start()
        self.process.emit({"type": "system", "subtype": "task_started", "task_id": "fast"})
        self.process.emit({"type": "system", "subtype": "task_updated", "task_id": "fast",
                           "patch": {"status": "completed"}})
        self.process.result("第一段结束", num_turns=2)
        await until(lambda: run.answer == "第一段结束")
        self.assertIs(self.bridge.run, run)
        self.process.emit({"type": "system", "subtype": "task_notification", "task_id": "fast", "status": "completed"})
        self.process.emit({"type": "system", "subtype": "init"})
        # Replayed task notifications must not keep the run open forever.
        self.process.emit({"type": "system", "subtype": "task_notification", "task_id": "fast", "status": "completed"})
        self.process.result("后续完成", num_turns=1)
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "后续完成")
        self.assertEqual(run.turns, 3)

    async def test_foreground_task_and_killed_background_do_not_require_notification(self):
        run = await self.start()
        self.process.emit({"type": "system", "subtype": "task_started", "task_id": "foreground", "is_backgrounded": False})
        self.process.emit({"type": "system", "subtype": "task_updated", "task_id": "foreground", "patch": {"status": "completed"}})
        self.process.emit({"type": "system", "subtype": "task_notification", "task_id": "foreground", "status": "completed"})
        self.process.emit({"type": "system", "subtype": "task_started", "task_id": "killed"})
        self.process.emit({"type": "system", "subtype": "task_updated", "task_id": "killed", "patch": {"status": "killed"}})
        self.process.result("已结束")
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "已结束")

    async def test_background_notification_consumed_in_same_query(self):
        run = await self.start()
        self.process.emit({"type": "system", "subtype": "task_started", "task_id": "bg"})
        self.process.emit({"type": "system", "subtype": "task_notification", "task_id": "bg", "status": "completed"})
        self.process.emit({"type": "system", "subtype": "status", "status": "requesting"})
        self.process.result("同一轮已处理后台结果", num_turns=3)
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "同一轮已处理后台结果")
        self.assertEqual(run.turns, 3)

    async def test_background_snapshot_clears_terminal_task_without_notification(self):
        run = await self.start()
        self.process.emit({"type": "system", "subtype": "task_started", "task_id": "silent"})
        self.process.result("已处理", num_turns=2)
        await until(lambda: run.answer == "已处理")
        self.assertIs(self.bridge.run, run)
        self.process.emit({"type": "system", "subtype": "task_updated", "task_id": "silent", "patch": {"status": "completed"}})
        self.process.emit({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "已处理")

    async def test_stop_while_waiting_for_background_stops_native_task(self):
        run = await self.start()
        self.process.emit({"type": "system", "subtype": "task_started", "task_id": "bg1"})
        self.process.result("已启动后台任务")
        await until(lambda: run.answer == "已启动后台任务")
        self.process.hold.add("stop_task")
        stopping = asyncio.create_task(self.bridge.stop(run.id))
        await until(lambda: self.process.requests[-1].get("request", {}).get("subtype") == "stop_task")
        request = self.process.requests[-1]
        self.assertEqual(request["request"]["task_id"], "bg1")
        self.process.emit({"type": "system", "subtype": "task_updated", "task_id": "bg1", "patch": {"status": "killed"}})
        self.process.emit({"type": "control_response", "response": {"subtype": "success", "request_id": request["request_id"]}})
        await stopping
        await until(lambda: self.bridge.run is None)
        self.assertIn("已停止", "\n".join(self.tg.visible(m) for m in self.tg.messages))

    async def test_background_completion_crossing_stop_task_stays_completed(self):
        run = await self.start()
        self.process.emit({"type": "system", "subtype": "task_started", "task_id": "bg"})
        self.process.result("后台任务执行中")
        await until(lambda: run.answer == "后台任务执行中")
        self.process.hold.add("stop_task")
        stop = asyncio.create_task(self.bridge.update(message("/stop")))
        await until(lambda: self.process.requests[-1].get("request", {}).get("subtype") == "stop_task")
        request = self.process.requests[-1]
        self.process.emit({"type": "system", "subtype": "task_updated", "task_id": "bg",
                           "patch": {"status": "completed"}})
        self.process.emit({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
        self.process.emit({"type": "control_response", "response": {
            "subtype": "success", "request_id": request["request_id"],
        }})
        await stop
        await until(lambda: self.bridge.run is None)
        self.assertIn("本轮回复结束", self.tg.visible(self.tg.counter))
        self.assertNotIn("任务已停止", self.tg.visible(self.tg.counter))
        self.assertFalse(any(r.get("request", {}).get("subtype") == "interrupt" for r in self.process.requests))

    async def test_result_without_text_uses_final_assistant_blocks(self):
        run = await self.start()
        for mid, text in (("old", "准备中"), ("final", "段落一"), ("final", "段落二")):
            self.process.emit({"type": "assistant", "message": {
                "id": mid, "content": [{"type": "text", "text": text}]}})
        self.process.emit({"type": "assistant", "parent_tool_use_id": "nested", "message": {
            "id": "child", "content": [{"type": "text", "text": "子任务内容"}]}})
        self.process.result(None)
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "段落一\n\n段落二")

    async def test_error_result_and_disconnect_do_not_report_success(self):
        run = await self.start()
        self.process.result(None, subtype="error_during_execution", is_error=True, errors=["上游拒绝"])
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.error, "上游拒绝")
        self.assertIn("失败", "\n".join(self.tg.visible(m) for m in self.tg.messages))
        await self.start("断开测试")
        self.process.terminate()
        await until(lambda: self.bridge.run is None)
        self.assertTrue(self.bridge.backend.dead)
        self.assertIn("中断", "\n".join(self.tg.visible(m) for m in self.tg.messages))

    async def test_stop_sends_interrupt_and_waits_for_native_result(self):
        run = await self.start()
        await self.bridge.stop(run.id)
        self.assertTrue(any(r.get("request", {}).get("subtype") == "interrupt" for r in self.process.requests))
        self.assertIs(self.bridge.run, run)
        self.process.result(None, subtype="error_during_execution", is_error=True, errors=["Interrupted"])
        await until(lambda: self.bridge.run is None)
        self.assertIn("已停止", "\n".join(self.tg.visible(m) for m in self.tg.messages))

    async def test_normal_result_crossing_interrupt_ack_is_still_success(self):
        run = await self.start()
        await self.bridge.update(message("停止后不应继续"))
        self.process.hold.add("interrupt")
        stop = asyncio.create_task(self.bridge.update(message("/stop")))
        await until(lambda: any(r.get("request", {}).get("subtype") == "interrupt" for r in self.process.requests))
        request = next(r for r in self.process.requests if r.get("request", {}).get("subtype") == "interrupt")
        self.process.result("正常收尾", stop_reason="end_turn")
        await until(lambda: not self.bridge.backend._active)
        self.process.emit({"type": "control_response", "response": {
            "subtype": "success", "request_id": request["request_id"],
        }})
        await stop
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "正常收尾")
        self.assertIn("本轮回复结束", self.tg.visible(self.tg.counter))
        self.assertNotIn("任务已停止", self.tg.visible(self.tg.counter))
        self.assertEqual(sum(r["type"] == "user" for r in self.process.requests), 1)

    async def test_stop_request_does_not_hide_unrelated_execution_error(self):
        run = await self.start()
        await self.bridge.update(message("/stop"))
        self.process.result(None, subtype="error_during_execution", is_error=True,
                            errors=["Cannot interrupt: permission denied"])
        await until(lambda: self.bridge.run is None)
        self.assertIn("permission denied", run.error)
        self.assertIn("任务失败", self.tg.visible(self.tg.counter))
        self.assertNotIn("任务已停止", self.tg.visible(self.tg.counter))

    async def test_error_or_incomplete_result_stops_the_queue_even_with_partial_text(self):
        for receipt in (
            {"subtype": "success", "errors": "上游错误"},
            {"subtype": "success", "errors": ["   "]},
            {"subtype": "success", "error": "上游错误"},
            {"subtype": "success", "stop_reason": "error"},
            {"subtype": "success", "is_error": True},
            {},
        ):
            with self.subTest(receipt=receipt):
                run = await self.start()
                await self.bridge.update(message("不应执行"))
                self.process.emit({"type": "result", "result": "部分输出", **receipt})
                await until(lambda: self.bridge.run is not run)
                self.assertIsNone(self.bridge.run)
                self.assertFalse(self.bridge.queue)
                self.assertTrue(run.error)
                self.assertIn("任务失败", self.tg.visible(self.tg.counter))
                self.assertIn("部分输出", self.tg.visible(self.tg.counter))

    async def test_native_levels_menu_and_model_switch_apply_real_controls(self):
        await self.bridge.ensure()
        backend = self.bridge.backend
        self.assertEqual(self.bridge.info["thinkingLevel"], "max")
        self.assertEqual(await backend.get_available_models(), [("claude", "opus"), ("claude", "sonnet")])
        await self.bridge.levels(None)
        mid = self.tg.counter
        buttons = [b["text"] for row in self.tg.messages[mid]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(buttons, ["low", "medium", "high", "xhigh", "✓ max", "返回"])
        await self.bridge.update(click(self.tg.button(mid, "xhigh"), mid))
        self.assertEqual(self.process.effort, "xhigh")
        self.assertEqual(self.bridge.info["thinkingLevel"], "xhigh")
        await self.bridge.configure("model", ("claude", "sonnet"))
        self.assertEqual(model_key(self.bridge.info["model"]), ("claude", "claude-sonnet-test"))
        self.assertEqual(await backend.get_available_thinking_levels(), LEVELS[:3])

    async def test_rejected_or_clamped_effort_is_not_reported_as_success(self):
        await self.bridge.ensure()
        backend = self.bridge.backend
        self.process.fail["apply_flag_settings"] = "effort denied"
        with self.assertRaisesRegex(Refused, "effort denied"):
            await backend.set_thinking_level("low")
        self.assertEqual((await backend.get_state())["thinkingLevel"], "max")
        self.process.fail.clear()
        self.process.clamp = True
        with self.assertRaisesRegex(Refused, "实际为 max"):
            await backend.set_thinking_level("low")
        with self.assertRaises(Refused):
            await backend.set_thinking_level("1")

    async def test_model_change_requires_fresh_applied_model_even_if_cache_matches(self):
        await self.bridge.ensure()
        for reply in ({}, {"applied": {"effort": "high"}}, {"applied": []}, ["bad response"]):
            with self.subTest(reply=reply):
                self.process.settings_reply = reply
                with self.assertRaisesRegex(Refused, "未返回实际设置"):
                    await self.bridge.configure("model", ("claude", "opus"))
                self.assertFalse(self.state.get("recent"))

    async def test_effort_change_requires_fresh_applied_effort(self):
        await self.bridge.ensure()
        self.process.settings_reply = {"applied": {"model": self.process.model}}
        with self.assertRaisesRegex(Refused, "未返回实际设置"):
            await self.bridge.backend.set_thinking_level("max")
        self.assertNotIn("thinkingLevel", await self.bridge.backend.get_state())

    async def test_contradictory_control_error_is_not_an_ack(self):
        await self.bridge.ensure()
        self.process.hold.add("set_model")
        change = asyncio.create_task(self.bridge.backend.set_model("claude", "opus"))
        await until(lambda: self.process.requests[-1].get("request", {}).get("subtype") == "set_model")
        self.process.emit({"type": "control_response", "response": {
            "subtype": "success", "request_id": self.process.requests[-1]["request_id"],
            "error": "拒绝修改",
        }})
        with self.assertRaisesRegex(Refused, "拒绝修改"):
            await change

    async def test_control_waits_for_ack_and_rejects_on_disconnect(self):
        await self.bridge.ensure()
        backend = self.bridge.backend
        self.process.hold.add("apply_flag_settings")
        task = asyncio.create_task(backend.set_thinking_level("low"))
        await until(lambda: any(r.get("request", {}).get("subtype") == "apply_flag_settings" for r in self.process.requests))
        self.assertFalse(task.done())
        self.assertEqual(backend.thinking_level, "max")
        self.process.terminate()
        with self.assertRaisesRegex(Refused, "断开"):
            await task

    async def test_initialize_failure_cleans_up_process(self):
        self.process.fail["initialize"] = "initialize denied"
        with self.assertRaisesRegex(Refused, "initialize denied"):
            await self.bridge.ensure()
        self.assertEqual(self.process.returncode, 0)
        self.assertIsNone(self.bridge.backend)

    async def test_control_timeout_clears_waiter_and_malformed_stream_disconnects(self):
        await self.bridge.ensure()
        backend = self.bridge.backend
        self.process.hold.add("get_settings")
        with self.assertRaisesRegex(Refused, "未确认"):
            await backend._send_control("get_settings", timeout=0.01)
        self.assertFalse(backend._pending)
        self.process.hold.clear()
        await self.start()
        self.process.stdout.feed_data(b'{"type":"stream_event","event":1}\n')
        await until(lambda: self.bridge.run is None)
        self.assertTrue(backend.dead)

    async def test_older_cli_without_settings_can_reply_but_cannot_fake_effort(self):
        self.process.fail["get_settings"] = "Unsupported control request subtype: get_settings"
        run = await self.start()
        self.assertNotIn("thinkingLevel", self.bridge.info)
        self.assertEqual(await self.bridge.backend.get_available_thinking_levels(), [])
        self.assertEqual(await self.bridge.backend.get_available_models(), [])
        with self.assertRaisesRegex(Refused, "无法确认实际模型"):
            await self.bridge.backend.set_model("claude", "opus")
        self.assertFalse(any(r.get("request", {}).get("subtype") == "set_model" for r in self.process.requests))
        self.process.result("旧版仍可回复")
        await until(lambda: self.bridge.run is None)
        self.assertEqual(run.answer, "旧版仍可回复")
