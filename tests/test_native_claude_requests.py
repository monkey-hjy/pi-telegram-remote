"""Exercise the installed Claude CLI against a local model, without account credentials."""

import asyncio
import json
import os
import shlex
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from pi_remote.bridge import Bridge
from pi_remote.claude import Claude
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, config, message, requires_cli, until


class LocalClaudeModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "count_tokens" in self.path:
            self.reply(b'{"input_tokens":10}', "application/json")
            return
        self.server.requests.append(body)
        number = len(self.server.requests)
        result = {
            "id": f"msg_test_{number}", "type": "message", "role": "assistant",
            "model": body["model"], "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 0},
        }
        events = [
            {"type": "message_start", "message": result},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": f"本地回复 {number}"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
             "usage": {"input_tokens": 10, "output_tokens": 4}},
            {"type": "message_stop"},
        ]
        payload = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.reply(payload, "text/event-stream")

    def reply(self, payload, content_type):
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("request-id", "local-fixture")
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            # Native context counting can be cancelled when the run settles.
            pass


class ProxyToolModel(LocalClaudeModel):
    """Anthropic-facing proxy contract, including an upstream non-Claude model ID."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "count_tokens" in self.path:
            self.reply(b'{"input_tokens":10}', "application/json")
            return
        self.server.requests.append(body)
        number = len(self.server.requests)
        blocks = self.response_blocks(number)
        events = [{"type": "message_start", "message": {
            "id": f"proxy_msg_{number}", "type": "message", "role": "assistant",
            "model": "proxy-upstream-model", "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 0},
        }}]
        for index, block in enumerate(blocks):
            start = dict(block)
            if block["type"] == "text":
                start["text"] = ""
                delta = {"type": "text_delta", "text": block["text"]}
            else:
                start["input"] = {}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            events.extend([
                {"type": "content_block_start", "index": index, "content_block": start},
                {"type": "content_block_delta", "index": index, "delta": delta},
                {"type": "content_block_stop", "index": index},
            ])
        events.extend([
            {"type": "message_delta", "delta": {
                "stop_reason": "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn",
                "stop_sequence": None,
            }, "usage": {"input_tokens": 10, "output_tokens": 4}},
            {"type": "message_stop"},
        ])
        self.reply("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode(), "text/event-stream")

    def response_blocks(self, number):
        path = str(self.server.root / "proxy-proof.txt")
        if number == 1:
            blocks = [
                {"type": "text", "text": "开始写入文件。"},
                {"type": "tool_use", "id": "call_write", "name": "Write",
                 "input": {"file_path": path, "content": "proof=success\n"}},
            ]
        elif number == 2:
            self.server.second_request.set()
            if not self.server.continue_response.wait(10):
                raise TimeoutError("fixture timed out")
            blocks = [{"type": "tool_use", "id": "call_read", "name": "Read",
                       "input": {"file_path": path}}]
        else:
            blocks = [{"type": "text", "text": "两步已完成" if number == 3 else "上次内容为 proof=success"}]
        return blocks


class LiveProgressModel(LocalClaudeModel):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "count_tokens" in self.path:
            self.reply(b'{"input_tokens":10}', "application/json")
            return
        self.server.requests.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def emit(event):
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()

        emit({"type": "message_start", "message": {
            "id": "live_message", "type": "message", "role": "assistant", "model": body["model"],
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 0,
                      "cache_read_input_tokens": 200, "cache_creation_input_tokens": 50},
        }})
        emit({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}})
        emit({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "private model reasoning"}})
        if not self.server.continue_text.wait(10):
            return
        emit({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "fixture-signature"}})
        emit({"type": "content_block_stop", "index": 0})
        emit({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}})
        emit({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "已检查输入，正在整理结果。"}})
        if not self.server.continue_result.wait(10):
            return
        emit({"type": "content_block_stop", "index": 1})
        emit({"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 12}})
        emit({"type": "message_stop"})


class BackgroundToolModel(ProxyToolModel):
    def response_blocks(self, number):
        if number == 1:
            script = (
                "import time\nfrom pathlib import Path\n"
                "deadline = time.monotonic() + 20\n"
                "while not Path('release-background').exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.05)\n"
                "assert Path('release-background').exists()\n"
                "Path('background-proof.txt').write_text('done')\n"
            )
            return [{"type": "tool_use", "id": "background", "name": "Bash", "input": {
                "command": f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}",
                "run_in_background": True, "description": "后台验证测试",
            }}]
        if number == 2:
            if self.server.in_loop:
                (self.server.root / "release-background").touch()
                if not self.server.notified.wait(10):
                    raise TimeoutError("background notification missing")
                return [{"type": "tool_use", "id": "read_background", "name": "Read",
                         "input": {"file_path": str(self.server.root / "background-proof.txt")}}]
            return [{"type": "text", "text": "已启动后台任务"}]
        self.server.continuation_request.set()
        if not self.server.continue_response.wait(10):
            raise TimeoutError("fixture timed out")
        return [{"type": "text", "text": "后台结果已验证"}]


@requires_cli("claude")
class NativeClaudeRequests(unittest.IsolatedAsyncioTestCase):
    async def test_live_card_shows_thinking_public_text_usage_and_native_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg, _ = config(base)
            cfg = replace(cfg, backend="claude", backends=("claude",))
            native_config = base / "claude-config"
            native_config.mkdir()
            server = ThreadingHTTPServer(("127.0.0.1", 0), LiveProgressModel)
            server.requests = []
            server.continue_text = threading.Event()
            server.continue_result = threading.Event()
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
            worker.start()
            (native_config / "settings.json").write_text(json.dumps({"model": "sonnet", "env": {
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "ANTHROPIC_AUTH_TOKEN": "PROXY_MANAGED",
            }}))
            env = {"HOME": str(base), "PATH": os.environ["PATH"], "CLAUDE_CONFIG_DIR": str(native_config),
                   "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "NO_PROXY": "127.0.0.1,localhost"}
            state = State(cfg.state)
            tg = FakeTelegram()
            bridge = Bridge(cfg, state, tg, FakePi)
            try:
                with patch.dict(os.environ, env, clear=True):
                    bridge.timer = asyncio.create_task(bridge.tick())
                    await bridge.update(message("检查输入并说明结果"))
                    run = bridge.run
                    self.assertFalse(run.preview)
                    await until(lambda: "模型正在思考" in tg.visible(run.card), 10)
                    self.assertIs(bridge.run, run)
                    self.assertEqual(run.usage["totalTokens"], 1250)
                    self.assertGreater(run.context_usage["tokens"], 0)
                    self.assertGreater(run.context_usage["contextWindow"], run.context_usage["tokens"])
                    visible = tg.visible(run.card)
                    self.assertIn("用量", visible)
                    self.assertIn("上下文", visible)
                    self.assertNotIn("未上报", visible)
                    self.assertNotIn("private model reasoning", visible)
                    server.continue_text.set()
                    await until(lambda: "已检查输入，正在整理结果。" in tg.visible(run.card), 10)
                    self.assertIs(bridge.run, run)
                    self.assertIn("Claude 进展", tg.visible(run.card))
                    server.continue_result.set()
                    await until(lambda: bridge.run is None, 10)
                    self.assertEqual(run.answer, "已检查输入，正在整理结果。")
                    self.assertEqual(run.usage["totalTokens"], 1262)
                    self.assertEqual(bridge.stats["tokens"]["total"], 1262)
                    self.assertEqual(len(server.requests), 1)
                    visible = "\n".join(tg.visible(m) for m in tg.messages)
                    self.assertNotIn("private model reasoning", visible)
                    self.assertNotIn("fixture-signature", visible)
            finally:
                server.continue_text.set()
                server.continue_result.set()
                await bridge.shutdown()
                state.db.close()
                await asyncio.to_thread(server.shutdown)
                server.server_close()
                worker.join()

    async def test_background_continuation_and_stop_use_native_lifecycle(self):
        for action in ("complete", "in_loop", "stop"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                cfg, project = config(base)
                cfg = replace(
                    cfg, backend="claude", backends=("claude",), claude_permission_mode="bypassPermissions"
                )
                native_config = base / "claude-config"
                native_config.mkdir()
                server = ThreadingHTTPServer(("127.0.0.1", 0), BackgroundToolModel)
                server.requests = []
                server.root = project.root
                server.in_loop = action == "in_loop"
                server.notified = threading.Event()
                server.continuation_request = threading.Event()
                server.continue_response = threading.Event()
                worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
                worker.start()
                (native_config / "settings.json").write_text(json.dumps({"model": "sonnet", "env": {
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                    "ANTHROPIC_AUTH_TOKEN": "PROXY_MANAGED",
                }}))
                env = {"HOME": str(base), "PATH": os.environ["PATH"], "CLAUDE_CONFIG_DIR": str(native_config),
                       "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "NO_PROXY": "127.0.0.1,localhost"}
                state = State(cfg.state)
                tg = FakeTelegram()
                bridge = Bridge(cfg, state, tg, FakePi)

                def capture(backend, event, server=server, original_event=Claude._event):
                    if event.get("type") == "system" and event.get("subtype") == "task_notification":
                        server.notified.set()
                    original_event(backend, event)

                try:
                    with patch.dict(os.environ, env, clear=True), patch.object(Claude, "_event", capture):
                        await bridge.update(message("启动后台任务，等待执行完成。"))
                        run = bridge.run
                        if action != "in_loop":
                            await until(lambda run=run: run.answer == "已启动后台任务", 20)
                            self.assertIs(bridge.run, run)
                            self.assertTrue(bridge.backend._background_tasks)
                            self.assertFalse((project.root / "background-proof.txt").exists())
                        if action != "stop":
                            (project.root / "release-background").touch()
                            await until(server.continuation_request.is_set, 10)
                            self.assertIs(bridge.run, run, "native task notification must not settle the run")
                            self.assertEqual((project.root / "background-proof.txt").read_text(), "done")
                            # Only Claude's native notification starts this query.
                            history = json.dumps(server.requests[2]["messages"])
                            self.assertIn("task-notification", history)
                            server.continue_response.set()
                            await until(lambda bridge=bridge: bridge.run is None, 10)
                            self.assertEqual(run.answer, "后台结果已验证")
                            self.assertEqual(run.turns, 3)
                            self.assertEqual(run.usage["totalTokens"], 42)
                            visible = "\n".join(tg.visible(m) for m in tg.messages)
                            self.assertIn("后台结果已验证", visible)
                            self.assertNotIn("已启动后台任务", visible)
                        else:
                            await bridge.stop(run.id)
                            await until(lambda bridge=bridge: bridge.run is None, 10)
                            self.assertFalse(bridge.backend._background_tasks)
                            self.assertFalse((project.root / "background-proof.txt").exists())
                            self.assertIn("已停止", "\n".join(tg.visible(m) for m in tg.messages))
                finally:
                    server.continue_response.set()
                    (project.root / "release-background").touch()
                    await bridge.shutdown()
                    state.db.close()
                    await asyncio.to_thread(server.shutdown)
                    server.server_close()
                    worker.join()

    async def test_proxy_settings_tool_loop_and_conversation_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg, project = config(base)
            cfg = replace(
                cfg, backend="claude", backends=("claude",), claude_permission_mode="bypassPermissions"
            )
            native_config = base / "claude-config"
            native_config.mkdir()
            server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyToolModel)
            server.root = project.root
            server.requests = []
            server.second_request = threading.Event()
            server.continue_response = threading.Event()
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
            worker.start()
            # Same configuration path used by proxy takeover: settings.json env,
            # not shell ANTHROPIC_* variables or adapter overrides.
            (native_config / "settings.json").write_text(json.dumps({
                "model": "opus", "env": {
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                    "ANTHROPIC_AUTH_TOKEN": "PROXY_MANAGED",
                },
            }))
            env = {
                "HOME": str(base), "PATH": os.environ["PATH"],
                "CLAUDE_CONFIG_DIR": str(native_config),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "NO_PROXY": "127.0.0.1,localhost",
            }
            state = State(cfg.state)
            tg = FakeTelegram()
            bridge = Bridge(cfg, state, tg, FakePi)
            try:
                with patch.dict(os.environ, env, clear=True):
                    await bridge.update(message("写入 proxy-proof.txt，然后读回验证，两步都执行后回复。"))
                    run = bridge.run
                    sid = bridge.sid
                    await until(lambda: server.second_request.is_set() or bridge.run is None, 20)
                    self.assertTrue(server.second_request.is_set())
                    self.assertIs(bridge.run, run, "tool completion must not finish the bridge run")
                    self.assertEqual((project.root / "proxy-proof.txt").read_text(), "proof=success\n")
                    await until(lambda: any(m.get("status") == "ok" for m in run.milestones))
                    await until(lambda: run.usage.get("totalTokens") == 14)
                    self.assertIsNotNone(run.context_usage)
                    self.assertEqual(run.public_update, "开始写入文件。")
                    self.assertIn("写入", "\n".join(m["display"] for m in run.milestones))
                    server.continue_response.set()
                    await until(lambda: bridge.run is None, 20)
                    self.assertEqual(run.answer, "两步已完成")
                    self.assertEqual(run.turns, 3)
                    self.assertEqual(run.usage["totalTokens"], 42)
                    self.assertEqual(run.model, "claude / proxy-upstream-model")
                    self.assertEqual(len(run.milestones), 2)
                    self.assertTrue(all(m["status"] == "ok" for m in run.milestones))
                    self.assertEqual(len(server.requests), 3)
                    self.assertTrue(server.requests[0]["tools"])
                    report = "\n".join(tg.visible(mid) for mid in tg.messages)
                    self.assertIn("本轮回复结束", report)
                    self.assertNotIn("任务完成", report)
                    self.assertIn("3 轮", report)
                    self.assertIn("写入", report)

                    await bridge.update(message("刚才写入了什么？"))
                    followup = bridge.run
                    await until(lambda: bridge.run is None, 20)
                    self.assertEqual(bridge.sid, sid)
                    self.assertEqual(followup.turns, 1)
                    self.assertEqual(followup.usage["totalTokens"], 14)
                    self.assertFalse(followup.milestones)
                    history = server.requests[-1]["messages"]
                    results = [block for m in history if m["role"] == "user"
                               and isinstance(m.get("content"), list)
                               for block in m["content"] if block.get("type") == "tool_result"]
                    self.assertEqual({b["tool_use_id"] for b in results}, {"call_write", "call_read"})
                    self.assertIn("proof=success", json.dumps(results))
            finally:
                server.continue_response.set()
                await bridge.shutdown()
                state.db.close()
                await asyncio.to_thread(server.shutdown)
                server.server_close()
                worker.join()

    async def test_native_effort_reaches_model_and_reply_reaches_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg, _ = config(base)
            cfg = replace(cfg, backend="claude", backends=("claude",))
            native_config = base / "claude-config"
            native_config.mkdir()
            (native_config / "settings.json").write_text('{"model":"opus","effortLevel":"high"}')
            server = ThreadingHTTPServer(("127.0.0.1", 0), LocalClaudeModel)
            server.requests = []
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
            worker.start()
            state = State(cfg.state)
            tg = FakeTelegram()
            bridge = Bridge(cfg, state, tg, FakePi)
            env = {
                "HOME": str(base), "PATH": os.environ["PATH"],
                "CLAUDE_CONFIG_DIR": str(native_config),
                "ANTHROPIC_API_KEY": "local-fixture",
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "NO_PROXY": "127.0.0.1,localhost",
            }
            try:
                with patch.dict(os.environ, env, clear=True):
                    await bridge.ensure()
                    levels = await bridge.backend.get_available_thinking_levels()
                    if not {"low", "max"}.issubset(levels):
                        self.skipTest("Installed Claude CLI does not expose native effort controls for this model")
                    for index, level in enumerate(("max", "low"), 1):
                        with self.subTest(effort=level):
                            info = await bridge.backend.set_thinking_level(level)
                            self.assertEqual(info["thinkingLevel"], level)
                            await bridge.update(message(f"请回复第 {index} 条"))
                            run = bridge.run
                            self.assertIsNotNone(run)
                            await until(lambda: bridge.run is None, 25)
                            self.assertEqual(run.answer, f"本地回复 {index}")
                            self.assertEqual(run.error, "")
                            self.assertEqual(run.usage["totalTokens"], 14)
                            self.assertEqual(len(server.requests), index)
                            body = server.requests[-1]
                            self.assertEqual(body["output_config"]["effort"], level)
                            self.assertIn(f"请回复第 {index} 条", json.dumps(body, ensure_ascii=False))
                            self.assertNotIn("Telegram remote interface", json.dumps(body))
                    visible = "\n".join(tg.visible(m) for m in tg.messages)
                    self.assertIn("本地回复 1", visible)
                    self.assertIn("本地回复 2", visible)
                    self.assertNotIn("未启动模型", visible)
            finally:
                await bridge.shutdown()
                state.db.close()
                await asyncio.to_thread(server.shutdown)
                server.server_close()
                worker.join()
