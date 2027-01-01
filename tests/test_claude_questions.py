"""Claude stream-json permission and question separation on synthetic pipes."""

import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pi_remote.claude import Claude
from tests.test_agent_questions import Wire


FORMAT = {
    "question": "如何展示？", "header": "格式", "multiSelect": False,
    "options": [{"label": "图", "description": "图示"}, {"label": "表", "description": "列表"}],
}
SECTIONS = {
    "question": "展示哪些章节？", "header": "章节", "multiSelect": True,
    "options": [{"label": "正文", "description": "内容"}, {"label": "附录", "description": "补充"}],
}


def ask(rid="ask", **overrides):
    return {
        "type": "control_request", "request_id": rid,
        "request": {"subtype": "can_use_tool", "tool_name": "AskUserQuestion", "tool_use_id": "use-" + rid,
                    "input": {"questions": [FORMAT, SECTIONS]}, **overrides},
    }


class ClaudeQuestions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = Claude()
        self.client._context_supported = False
        self.client.session_id = "session"
        self.wire = self.client.proc = Wire()
        self.client.reader = asyncio.create_task(self.client._read())
        self.addAsyncCleanup(self.disconnect)
        await self.turn()

    async def disconnect(self):
        self.wire.close()
        await asyncio.wait_for(self.client.reader, 2)

    async def turn(self):
        await self.client.start_turn("示例")
        self.assertEqual((await self.wire.receive())["type"], "user")
        self.assertEqual((await self.event())["type"], "turn_start")

    async def event(self):
        return await asyncio.wait_for(self.client.events.get(), 2)

    async def sync(self):
        # A client-initiated control call must finish even with questions open.
        query = asyncio.create_task(self.client._send_control("get_settings", timeout=2))
        sent = await self.wire.receive()
        self.assertEqual(sent["request"]["subtype"], "get_settings")
        self.wire.emit({"type": "control_response", "response": {
            "subtype": "success", "request_id": sent["request_id"], "response": {"ok": True}}})
        self.assertEqual(await query, {"ok": True})

    async def test_only_control_request_yields_questions_and_exact_answer_mapping(self):
        self.wire.emit({"type": "assistant", "message": {"id": "reply", "content": [{
            "type": "tool_use", "name": "AskUserQuestion", "id": "use-1", "input": {"questions": [FORMAT]},
        }]}})
        tool = await self.event()
        self.assertEqual(tool["type"], "tool_execution_start")
        self.assertNotIn("questions", tool["args"])
        self.wire.emit(ask("1", permission_suggestions=[], decision_reason_type="other", requires_user_interaction=True))
        event = await self.event()
        self.assertEqual(event["type"], "user_question")
        self.assertEqual(event["questions"][0], {
            "text": "如何展示？", "options": [("图", "图示"), ("表", "列表")], "multiple": False, "free_text": True,
        })
        self.assertTrue(event["questions"][1]["multiple"])
        await self.sync()
        self.assertTrue(event["valid"]())
        await event["respond"]([["纯文字"], ["正文", "附录"]])
        self.assertEqual(await self.wire.receive(), {"type": "control_response", "response": {
            "subtype": "success", "request_id": "1", "response": {"behavior": "allow", "updatedInput": {
                "questions": [FORMAT, SECTIONS], "answers": {"如何展示？": "纯文字", "展示哪些章节？": "正文, 附录"},
            }},
        }})
        self.assertFalse(event["valid"]())
        await event["respond"](None)
        self.assertTrue(self.wire.sent.empty())

    async def test_no_allow_for_other_tools_subagents_or_unsafe_requests(self):
        for n, override in enumerate([
            {"tool_name": "Bash"}, {"tool_name": "mcp__app__AskUserQuestion"},
            {"subtype": "hook_callback"}, {"agent_id": "child"}, {"mcp_server": {"name": "app"}},
            {"isSecret": True}, {"parent_tool_use_id": "parent"},
            {"decision_reason_type": "safetyCheck"}, {"auto_mode_unchecked": True},
            {"permission_suggestions": [{"type": "setMode"}]}, {"blocked_path": "sample"},
            {"input": {"questions": [FORMAT], "command": "sample"}},
            {"input": {"questions": [FORMAT, FORMAT]}}, {"input": {"questions": []}},
            {"input": {"questions": [{**FORMAT, "isSecret": True}]}},
            {"input": {"questions": [{**FORMAT, "multiSelect": "true"}]}},
            {"input": {"questions": [{**FORMAT, "question": "Password?"}]}},
            {"input": {"questions": [{**FORMAT, "options": [FORMAT["options"][0]]}]}},
        ]):
            with self.subTest(n=n):
                self.wire.emit(ask(str(n), **override))
                response = (await self.wire.receive())["response"]
                self.assertEqual(response["request_id"], str(n))
                self.assertEqual(response["subtype"], "error")
                self.assertTrue(self.client.events.empty())

    async def test_cancellation_and_malformed_answers_deny_once(self):
        for n, answers in enumerate((None, [["图"]], [["图", "表"], ["正文"]], [["图"], ["正文", "正文"]])):
            self.wire.emit(ask(str(n)))
            event = await self.event()
            await event["respond"](answers)
            response = (await self.wire.receive())["response"]
            self.assertEqual(response["request_id"], str(n))
            self.assertEqual(response["response"]["behavior"], "deny")
            self.assertNotIn("updatedInput", response["response"])
            await event["respond"]([["表"], ["正文"]])
            self.assertTrue(self.wire.sent.empty())

    async def test_only_matching_control_cancel_or_tool_result_withdraws_question(self):
        self.wire.emit(ask("a"))
        self.wire.emit(ask("b"))
        a, b = await self.event(), await self.event()
        self.wire.emit({"type": "control_cancel_request", "request_id": "a"})
        await self.sync()
        self.assertFalse(a["valid"]())
        self.assertTrue(b["valid"]())
        self.wire.emit({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "use-b", "is_error": True},
        ]}})
        await self.sync()
        self.assertFalse(b["valid"]())
        for stale in (a, b):
            await stale["respond"]([["图"], ["附录"]])
        self.assertTrue(self.wire.sent.empty())

    async def test_same_control_id_cannot_redirect_allow_to_another_tool(self):
        self.wire.emit(ask())
        event = await self.event()
        self.wire.emit(ask())
        await self.sync()
        self.assertTrue(event["valid"]())
        self.assertTrue(self.client.events.empty())
        self.wire.emit(ask(tool_name="Bash", tool_use_id="other"))
        self.assertEqual((await self.wire.receive())["response"]["subtype"], "error")
        self.assertFalse(event["valid"]())
        await event["respond"]([["图"], ["正文"]])
        self.assertTrue(self.wire.sent.empty())

    async def test_failed_result_reused_id_stop_and_disconnect(self):
        self.wire.emit(ask())
        previous = await self.event()
        self.wire.emit({"type": "result", "subtype": "error_during_execution", "is_error": True})
        await self.sync()
        self.assertFalse(previous["valid"]())
        while not self.client.events.empty():
            self.client.events.get_nowait()
        self.wire.emit(ask("idle"))
        self.assertEqual((await self.wire.receive())["response"]["subtype"], "error")
        await self.turn()
        self.wire.emit(ask())
        new = await self.event()
        await previous["respond"]([["图"], ["附录"]])
        self.assertTrue(new["valid"]())
        with patch.object(self.client, "_send_control", AsyncMock(return_value={})):
            await self.client.abort()
        self.assertFalse(new["valid"]())
        await self.disconnect()
        await new["respond"](None)
        self.assertTrue(self.wire.sent.empty())

    async def test_wrong_session_or_tool_id_and_disconnect(self):
        self.wire.emit({"type": "assistant", "message": {"id": "other", "content": [{
            "type": "tool_use", "name": "Bash", "id": "unrelated", "input": {},
        }]}})
        self.assertEqual((await self.event())["type"], "tool_execution_start")
        self.wire.emit(ask("tool", tool_use_id="unrelated"))
        self.wire.emit({**ask("sid"), "session_id": "elsewhere"})
        for rid in ("tool", "sid"):
            rejection = (await self.wire.receive())["response"]
            self.assertEqual((rejection["subtype"], rejection["request_id"]), ("error", rid))
        self.wire.emit(ask("live"))
        pending = await self.event()
        await self.disconnect()
        self.assertFalse(pending["valid"]())
        await pending["respond"]([["表"], ["正文"]])
        self.assertTrue(self.wire.sent.empty())

    async def test_stdio_callback_does_not_override_permission_mode_or_tools(self):
        client, wire = Claude(), Wire()
        cfg = SimpleNamespace(claude="fake-claude", claude_permission_mode="plan")
        with (tempfile.TemporaryDirectory() as project,
              patch("pi_remote.claude.asyncio.create_subprocess_exec", return_value=wire) as spawn,
              patch.object(client, "_send_control", AsyncMock(return_value={}))):
            try:
                await client.start(cfg, SimpleNamespace(root=project), None, None, SimpleNamespace(fd=5))
                args = spawn.call_args.args
                self.assertEqual(args[args.index("--permission-mode") + 1], "plan")
                self.assertEqual(args[args.index("--permission-prompt-tool") + 1], "stdio")
                self.assertFalse({"--allowedTools", "--tools", "--dangerously-skip-permissions"} & set(args))
            finally:
                wire.close()
                await client.close()
