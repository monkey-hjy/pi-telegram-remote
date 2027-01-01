"""Synthetic app-server and Pi dialogs. No Bridge, CLI, config or Telegram."""

import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pi_remote.backend import PiBackend
from pi_remote.codex import Codex
from pi_remote.rpc import Pi


class Wire:
    """JSONL pipes with explicit delivery/EOF, including simultaneous requests."""

    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.sent = asyncio.Queue()
        self.returncode = None

    def emit(self, msg):
        self.stdout.feed_data((json.dumps(msg) + "\n").encode())

    def write(self, data):
        self.sent.put_nowait(json.loads(data))

    async def drain(self):
        pass

    def is_closing(self):
        return self.returncode is not None

    def close(self):
        self.returncode = 0
        self.stdout.feed_eof()

    async def receive(self):
        return await asyncio.wait_for(self.sent.get(), 2)


INPUT = "item/tool/requestUserInput"
CHOICE = {
    "id": "color", "header": "色彩", "question": "哪种颜色？",
    "isOther": False, "isSecret": False,
    "options": [{"label": "蓝 (推荐)", "description": "冷色"}, {"label": "红", "description": "暖色"}],
}


def codex_params(**updates):
    return {"threadId": "thread", "turnId": "turn", "itemId": "call", "questions": [CHOICE], **updates}


class PiAdmission(unittest.IsolatedAsyncioTestCase):
    async def test_extension_may_prompt_before_the_real_prompt_receipt(self):
        raw = Pi()
        pipe = raw.proc = Wire()
        backend = PiBackend(raw)
        reader = asyncio.create_task(raw._read())
        try:
            for ok in (True, False):
                submit = asyncio.create_task(backend.start_turn("test"))
                rpc = await pipe.receive()
                pipe.emit({"type": "extension_ui_request", "id": "choice", "method": "select",
                           "title": "颜色", "options": ["橙色", "蓝色"]})
                deferred = await asyncio.wait_for(submit, 1)
                self.assertEqual(deferred["pending_id"], rpc["id"])
                question = backend.user_question(await raw.events.get())
                await question["respond"]([["橙色"]])
                self.assertEqual((await pipe.receive())["value"], "橙色")
                pipe.emit({"type": "response", "id": rpc["id"], "command": "prompt", "success": ok,
                           "data": {"disposition": "handled"} if ok else {}})
                ack = await asyncio.wait_for(raw.events.get(), 1)
                self.assertEqual(ack["type"], "pi_prompt_reply")
                self.assertEqual((ack["id"], ack["ok"], ack["handled"]), (rpc["id"], ok, ok))
                self.assertFalse(raw.pending)
        finally:
            pipe.close()
            await asyncio.wait_for(reader, 1)


class CodexQuestions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.agent = Codex()
        self.agent.thread_id = "thread"
        self.agent.active_turn_id = "turn"
        self.agent._send = AsyncMock()

    async def ask(self, rid=1, **params):
        await asyncio.wait_for(self.agent._reply_server_request(rid, INPUT, codex_params(**params)), 2)
        event = self.agent.events.get_nowait()
        self.assertEqual(event["type"], "user_question")
        self.assertTrue(event["valid"]())
        return event

    async def test_reader_keeps_accepting_rpc_and_independent_server_requests(self):
        client = self.agent
        del client._send
        wire = client.proc = Wire()
        reader = asyncio.create_task(client._read())
        try:
            # Client RPC and server requests use independent ID spaces; 1 != "1".
            rpc = asyncio.create_task(client.rpc("thread/read", timeout=2))
            request = await wire.receive()
            wire.emit({"id": request["id"], "method": INPUT, "params": codex_params()})
            wire.emit({"id": "1", "method": INPUT, "params": codex_params(itemId="call2")})
            wire.emit({"id": request["id"], "result": {"ok": True}})
            self.assertEqual(await rpc, {"ok": True})
            one, two = client.events.get_nowait(), client.events.get_nowait()
            self.assertTrue(wire.sent.empty())
            await two["respond"]([["蓝 (推荐)"]])
            self.assertEqual(await wire.receive(), {
                "jsonrpc": "2.0", "id": "1", "result": {"answers": {"color": {"answers": ["蓝 (推荐)"]}}},
            })
            self.assertTrue(one["valid"]())
            self.assertFalse(two["valid"]())
        finally:
            wire.close()
            await asyncio.wait_for(reader, 2)
        self.assertFalse(one["valid"]())
        await one["respond"]([["红"]])
        self.assertTrue(wire.sent.empty())

    async def test_start_receipt_and_question_in_same_read_batch(self):
        client = self.agent
        client.active_turn_id = ""
        del client._send
        wire = client.proc = Wire()
        reader = asyncio.create_task(client._read())
        try:
            turn = asyncio.create_task(client.start_turn("开始"))
            request = await wire.receive()
            # No scheduling point for the start_turn caller between these lines.
            wire.emit({"id": request["id"], "result": {"turn": {"id": "turn"}}})
            wire.emit({"id": "early", "method": INPUT, "params": codex_params()})
            await asyncio.wait_for(turn, 2)
            event = client.events.get_nowait()
            self.assertTrue(event["valid"]())
            self.assertTrue(wire.sent.empty())
            await event["respond"]([["红"]])
            self.assertEqual((await wire.receive())["id"], "early")
        finally:
            wire.close()
            await asyncio.wait_for(reader, 2)

    async def test_order_raw_labels_custom_text_and_at_most_once(self):
        event = await self.ask(0, questions=[
            CHOICE, {**CHOICE, "id": "trim", "question": "边框？", "isOther": True},
            {"id": "note", "question": "说明？", "options": None},
        ])
        self.assertEqual(event["questions"][0], {
            "text": "哪种颜色？", "options": [("蓝 (推荐)", "冷色"), ("红", "暖色")],
            "multiple": False, "free_text": False,
        })
        self.assertTrue(event["questions"][1]["free_text"])
        self.assertTrue(event["questions"][2]["free_text"])
        self.agent._send.assert_not_awaited()
        await asyncio.gather(event["respond"]([["红"], ["黄"], ["甲\n乙"]]), event["respond"](None))
        self.assertFalse(event["valid"]())
        self.agent._send.assert_awaited_once_with({
            "jsonrpc": "2.0", "id": 0, "result": {"answers": {
                "color": {"answers": ["红"]}, "trim": {"answers": ["黄"]}, "note": {"answers": ["甲\n乙"]},
            }},
        })

    async def test_duplicate_resolution_and_turn_boundaries(self):
        client = self.agent
        first = await self.ask()
        await client._reply_server_request(1, INPUT, codex_params())
        self.assertTrue(client.events.empty())
        second = await self.ask("b", itemId="other")
        for thread, rid in (("foreign", 1), ("thread", "1"), ("thread", True)):
            client._handle_notification("serverRequest/resolved", {"threadId": thread, "requestId": rid})
        self.assertTrue(first["valid"]())
        client._handle_notification("serverRequest/resolved", {"threadId": "thread", "requestId": 1})
        self.assertFalse(first["valid"]())
        client._handle_notification("turn/completed", {"turn": {"id": "foreign"}})
        self.assertTrue(second["valid"]())
        client._handle_notification("turn/completed", {"turn": {"id": "turn", "status": "completed"}})
        self.assertFalse(second["valid"]())
        self.assertEqual(client.events.get_nowait()["type"], "agent_settled")
        client.rpc = AsyncMock(return_value={"turn": {"id": "next"}})
        await client.start_turn("next")
        new = await self.ask(1, turnId="next")
        for stale in (first, second):
            await stale["respond"]([["红"]])
        client._send.assert_not_awaited()
        await new["respond"](None)
        client._send.assert_awaited_once_with({"jsonrpc": "2.0", "id": 1, "result": {"answers": {}}})

    async def test_conflicting_id_never_forwards_answer_to_another_item(self):
        event = await self.ask()
        await self.agent._reply_server_request(1, INPUT, codex_params(itemId="another"))
        self.assertFalse(event["valid"]())
        await event["respond"]([["红"]])
        self.agent._send.assert_awaited_once_with({"jsonrpc": "2.0", "id": 1, "result": {"answers": {}}})

    async def test_queue_pressure_never_drops_a_waiting_question(self):
        client = self.agent
        client.events = asyncio.Queue(maxsize=1)
        await client._reply_server_request(1, INPUT, codex_params(isBlocking=False))
        await client._reply_server_request(2, INPUT, codex_params(itemId="overflow"))
        client._handle_notification("item/started", {"item": {"type": "reasoning"}})
        first = client.events.get_nowait()
        self.assertTrue(first["valid"]())
        self.assertEqual(first["timeout"], 120)
        client._send.assert_awaited_once_with({"jsonrpc": "2.0", "id": 2, "result": {"answers": {}}})
        client._handle_notification("item/completed", {"turnId": "turn", "item": {"id": "call"}})
        self.assertFalse(first["valid"]())

    async def test_timeout_error_and_abort(self):
        client = self.agent
        expired = await self.ask(autoResolutionMs=50)
        self.assertEqual(expired["timeout"], 0.05)
        async with asyncio.timeout(2):
            while expired["valid"]() or not client._send.await_count:
                await asyncio.sleep(0.005)
        await expired["respond"]([["红"]])
        client._send.assert_awaited_once_with({"jsonrpc": "2.0", "id": 1, "result": {"answers": {}}})
        client._send.reset_mock()
        failed = await self.ask(2)
        client._handle_notification("error", {"turnId": "other"})
        self.assertTrue(failed["valid"]())
        client._handle_notification("error", {"turnId": "turn", "willRetry": False})
        self.assertFalse(failed["valid"]())
        client.rpc = AsyncMock(return_value={"turn": {"id": "next"}})
        await client.start_turn("next")
        stopped = await self.ask(3, turnId="next")
        await client.abort()
        self.assertFalse(stopped["valid"]())
        for stale in (failed, stopped):
            await stale["respond"]([["红"]])
        client._send.assert_not_awaited()

    async def test_refuse_wrong_target_malformed_secret_and_disguised_approval(self):
        client = self.agent
        for rid, params in enumerate([
            {"turnId": "other"}, {"threadId": "other"}, {"turnId": ""}, {"questions": []},
            {"questions": [CHOICE, CHOICE]}, {"questions": [{**CHOICE, "options": [42]}]},
            {"questions": [CHOICE, {"id": "x", "question": "不应展示", "isSecret": True}]},
            {"questions": [{**CHOICE, "isSecret": "false"}]}, {"questions": [{**CHOICE, "id": ""}]},
            {"questions": [{**CHOICE, "id": "mcp_tool_call_approval_example"}]},
            {"questions": [{**CHOICE, "header": "Approve app tool call?"}]},
            {"questions": [{**CHOICE, "question": "请输入密钥"}]},
        ]):
            with self.subTest(rid=rid):
                await client._reply_server_request(rid, INPUT, codex_params(**params))
                self.assertTrue(client.events.empty())
                client._send.assert_awaited_once_with({"jsonrpc": "2.0", "id": rid, "result": {"answers": {}}})
                client._send.reset_mock()
        for method, result in (
            ("item/fileChange/requestApproval", {"decision": "decline"}),
            ("item/commandExecution/requestApproval", {"decision": "decline"}),
            ("item/permissions/requestApproval", {"permissions": {}}),
            ("execCommandApproval", {"decision": "abort"}),
            ("applyPatchApproval", {"decision": "abort"}),
        ):
            await client._reply_server_request(90, method, codex_params())
            client._send.assert_awaited_once_with({"jsonrpc": "2.0", "id": 90, "result": result})
            client._send.reset_mock()
        self.assertTrue(client.events.empty())

    async def test_invalid_answer_cancels_and_uncertain_send_never_retries(self):
        for rid, invalid in enumerate([[], [["红"], ["红"]], [["红", "蓝 (推荐)"]], [["蓝"]], ["红"]]):
            event = await self.ask(rid)
            await event["respond"](invalid)
            self.agent._send.assert_awaited_once_with({"jsonrpc": "2.0", "id": rid, "result": {"answers": {}}})
            self.agent._send.reset_mock()
        event = await self.ask("last")
        written, release = asyncio.Event(), asyncio.Event()

        async def delayed_failure(_):
            written.set()
            await release.wait()
            raise OSError()

        self.agent._send.side_effect = delayed_failure
        delivery = asyncio.create_task(event["respond"]([["红"]]))
        await asyncio.wait_for(written.wait(), 2)
        self.assertFalse(event["valid"]())
        await asyncio.wait_for(event["respond"](None), 2)
        release.set()
        with self.assertRaises(OSError):
            await delivery
        await event["respond"](None)
        self.agent._send.assert_awaited_once()


class PiQuestions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.raw = SimpleNamespace(dead=False, send=AsyncMock(), ask=AsyncMock(), close=AsyncMock())
        self.pi = PiBackend(self.raw)
        self.ui = {"type": "extension_ui_request", "id": "pick", "method": "select",
                   "title": "请选择", "options": ["甲", "乙"]}

    async def test_select_and_text_responses_are_native_values_not_prompts(self):
        select = self.pi.user_question({**self.ui, "timeout": 5500})
        self.assertEqual(select["type"], "user_question")
        self.assertEqual(select["timeout"], 5.5)
        self.assertEqual(select["questions"], [{
            "text": "请选择", "options": [("甲", ""), ("乙", "")], "multiple": False, "free_text": False,
        }])
        await select["respond"]([["乙"]])
        await select["respond"](None)
        self.assertFalse(select["valid"]())
        self.raw.send.assert_awaited_once_with({"type": "extension_ui_response", "id": "pick", "value": "乙"})
        for method, hint in (("input", {"placeholder": "名称"}), ("editor", {"prefill": "草稿正文"})):
            event = self.pi.user_question({"type": "extension_ui_request", "id": method, "method": method,
                                           "title": "描述", **hint})
            self.assertTrue(event["questions"][0]["free_text"])
            self.assertNotIn("草稿正文", str(event["questions"]))
            await event["respond"]([["甲\n乙"]])
            self.raw.send.assert_awaited_with({"type": "extension_ui_response", "id": method, "value": "甲\n乙"})
        self.raw.ask.assert_not_awaited()

    async def test_unrecognized_sensitive_and_permission_dialogs_still_cancel(self):
        for update in ({"method": "notify"}, {"method": "confirm"}, {"options": []}, {"options": [1]},
                       {"title": "Allow dangerous command?", "options": ["Allow", "Block"]},
                       {"title": "批准执行？"}, {"isSecret": True}, {"type": "other"}, {"timeout": True}):
            self.assertIsNone(self.pi.user_question({**self.ui, **update}))
        secret = {"type": "extension_ui_request", "id": "hidden", "method": "input",
                  "title": "补充内容", "placeholder": "API key"}
        self.assertIsNone(self.pi.user_question(secret))
        await self.pi.handle_ui_request(secret)
        self.raw.send.assert_awaited_once_with({"type": "extension_ui_response", "id": "hidden", "cancelled": True})

    async def test_id_collision_with_confirmation_fails_closed(self):
        event = self.pi.user_question(self.ui)
        await self.pi.handle_ui_request(dict(self.ui))
        self.raw.send.assert_not_awaited()
        confirm = {**self.ui, "method": "confirm"}
        self.assertIsNone(self.pi.user_question(confirm))
        await self.pi.handle_ui_request(confirm)
        await event["respond"]([["甲"]])
        self.raw.send.assert_awaited_once_with({"type": "extension_ui_response", "id": "pick", "cancelled": True})

    async def test_timeout_counts_time_in_queue_and_pi_resolves_without_a_late_write(self):
        with patch("pi_remote.backend.time") as clock:
            clock.monotonic.return_value = 101.5
            event = self.pi.user_question({**self.ui, "_received": 100.0, "timeout": 2000})
            self.assertEqual(event["timeout"], 0.5)
            self.assertTrue(event["valid"]())
            clock.monotonic.return_value = 102.0
            self.assertFalse(event["valid"]())
            await event["respond"]([["甲"]])
            await event["respond"](None)
        self.raw.send.assert_not_awaited()

    async def test_cancel_bad_choice_and_late_answers(self):
        for rid, answers in (("a", None), ("b", [["丙"]])):
            event = self.pi.user_question({**self.ui, "id": rid})
            await event["respond"](answers)
            self.raw.send.assert_awaited_once_with({"type": "extension_ui_response", "id": rid, "cancelled": True})
            self.raw.send.reset_mock()
        self.assertIsNone(self.pi.user_question({**self.ui, "timeout": 1000, "_received": time.monotonic() - 2}))
        event = self.pi.user_question({**self.ui, "id": "later"})
        await self.pi.start_turn("next")
        other = self.pi.user_question(self.ui)
        await self.pi.abort()
        closed = self.pi.user_question({**self.ui, "id": "last"})
        self.raw.dead = True
        for stale in (event, other, closed):
            self.assertFalse(stale["valid"]())
            await stale["respond"]([["乙"]])
        self.raw.send.assert_not_awaited()
