import asyncio
import unittest
from unittest.mock import AsyncMock

from pi_remote.agy import Agy
from pi_remote.agy_forms import parse_form
from pi_remote.claude import Claude
from pi_remote.codex import Codex
from pi_remote.config import Refused
from tests.support import until


def form():
    options = [{"const": "r", "title": "红"}, {"const": "b", "title": "蓝"}]
    return {
        "mode": "form",
        "sessionId": "session",
        "toolCallId": "question",
        "requestedSchema": {
            "type": "object",
            "properties": {
                "q1": {"type": "array", "title": "配色？", "items": {"anyOf": options}},
                "q0": {"type": "string", "title": "主色？", "oneOf": options},
                "q0_other": {"type": "string", "title": "其他颜色"},
            },
        },
    }


class AgentProgress(unittest.IsolatedAsyncioTestCase):
    def agy(self):
        client = Agy()
        client.session_id = "session"
        client._turn_active = True
        client._prompt_task = asyncio.current_task()
        client._send = AsyncMock()
        return client

    async def test_acyclic_form_answer_and_decline_permissions(self):
        client = self.agy()

        async def send():
            await client._reply_server_request(4, "elicitation/create", form())

        await send()
        req = client.events.get_nowait()
        self.assertEqual(req["questions"][0]["text"], "主色？")
        self.assertTrue(req["questions"][1]["multiple"])
        await send()
        self.assertTrue(client.events.empty())
        await req["respond"]([["紫"], ["蓝", "红"]])
        await req["respond"]([["蓝"], ["红"]])
        client._send.assert_awaited_once_with(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "result": {"action": "accept", "content": {"q0_other": "紫", "q1": ["b", "r"]}},
            }
        )
        await client._reply_server_request(5, "session/request_permission", form())
        self.assertEqual(client._send.await_args.args[0]["result"]["outcome"]["outcome"], "cancelled")
        self.assertTrue(client.events.empty())

    async def test_form_mixed_identity_sensitive_and_duplicate_choices(self):
        client = self.agy()
        for i, key in enumerate(("mode", "sessionId", "permission", "secret", "duplicate", "extra")):
            p = form()
            fields = p["requestedSchema"]["properties"]
            if key == "secret":
                fields["q1"]["title"] = "请输入验证码"
            elif key == "duplicate":
                fields["q0"]["oneOf"][1]["title"] = "红"
            elif key == "extra":
                fields["authorize"] = {"type": "boolean"}
            else:
                p[key] = "other"
            await client._reply_server_request(i, "elicitation/create", p)
            self.assertEqual(client._send.await_args.args[0]["result"], {"action": "cancel"})
            self.assertTrue(client.events.empty())
        self.assertIsNone(parse_form({"requestedSchema": []}))
        await client._reply_server_request(99, "elicitation/create", form())
        req = client.events.get_nowait()
        client._handle_notification("$/cancelRequest", {"id": 99})
        self.assertFalse(req["valid"]())
        await req["respond"]([["蓝"], ["红"]])
        self.assertEqual(client._send.await_count, 6)

    async def test_agy_waits_for_both_requests_and_emits_one_terminal(self):
        client = Agy()
        client._send = AsyncMock()
        client.session_id = "s"
        await client.start_turn("first")
        await until(lambda: len(client.pending) == 1)
        first = next(iter(client.pending.values()))
        await client.steer("more")
        with self.assertRaises(Refused):
            await client.steer("one at a time")
        second = next(iter(client._supplements.values()))
        first.set_result({"stopReason": "end_turn"})
        await asyncio.sleep(0)
        self.assertTrue(client._turn_active)
        client._handle_notification(
            "session/update",
            {
                "sessionId": "s",
                "update": {
                    "sessionUpdate": "plan",
                    "entries": [{"content": "填色", "status": "in_progress"}],
                },
            },
        )
        second.set_result({"stopReason": "end_turn"})
        await client._prompt_task
        kinds = []
        while not client.events.empty():
            kinds.append(client.events.get_nowait()["type"])
        self.assertEqual(kinds.count("agent_settled"), 1)
        self.assertIn("supplement", kinds)
        self.assertIn("task_plan", kinds)
        self.assertFalse(client.pending)

    async def test_claude_followup_does_not_consume_a_queued_prompt(self):
        client = Claude()
        client._active = client._query_running = True
        client.session_id = "session"
        client._send = AsyncMock()
        await client.steer("补充")
        uid = client._steer_id
        client._event({"type": "result", "subtype": "success", "result": "first"})
        self.assertTrue(client._active)
        client._event({"type": "user", "session_id": "other", "uuid": uid})
        self.assertEqual(client._steer_id, uid)
        client._event({"type": "user", "session_id": "session", "uuid": uid})
        self.assertIsNone(client._steer_id)
        client._event({"type": "result", "subtype": "success", "result": "second"})
        self.assertFalse(client._active)
        self.assertIsNone(client._steer_timer)
        events = [client.events.get_nowait()["type"] for _ in range(client.events.qsize())]
        self.assertEqual(
            events,
            ["usage_updated", "message_end", "supplement", "usage_updated", "message_end", "agent_settled"],
        )

    async def test_codex_plan_and_subtask_scoped_to_active_turn(self):
        client = Codex()
        client.thread_id = "a"
        client.active_turn_id = "t"
        for thread, turn in (("b", "t"), ("a", "old"), ("a", "t")):
            client._handle_notification(
                "turn/plan/updated",
                {"turnId": turn, "threadId": thread, "plan": [{"step": "复核", "status": "pending"}]},
            )
        self.assertEqual(client.events.qsize(), 1)
        self.assertEqual(client.events.get_nowait()["type"], "task_plan")
        client._handle_notification(
            "item/started",
            {
                "threadId": "a",
                "turnId": "t",
                "item": {
                    "type": "collabAgentToolCall",
                    "id": "call",
                    "agentsStates": {"peer": {"status": "running"}},
                },
            },
        )
        self.assertEqual(client.events.get_nowait(), {"type": "subtask", "key": "peer", "state": "running"})
