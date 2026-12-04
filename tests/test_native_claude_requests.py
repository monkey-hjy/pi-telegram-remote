"""Exercise the installed Claude CLI against a local model, without account credentials."""

import asyncio
import json
import os
import shutil
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from pi_remote.bridge import Bridge
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, config, message, until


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
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("request-id", "local-fixture")
        self.end_headers()
        self.wfile.write(payload)


@unittest.skipUnless(shutil.which("claude"), "Claude CLI 未安装")
class NativeClaudeRequests(unittest.IsolatedAsyncioTestCase):
    async def test_native_effort_reaches_model_and_reply_reaches_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg, project = config(base)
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
                "ANTHROPIC_API_KEY": "local-fixture-no-account",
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
