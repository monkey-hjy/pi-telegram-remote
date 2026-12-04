"""Capture real Codex model requests locally, without third-party credentials."""

import asyncio
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from pi_remote.codex import Codex
from pi_remote.config import Config, Project
from pi_remote.state import State
from tests.support import until


class CaptureModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append({
            "path": self.path,
            "originator": self.headers.get("originator"),
            "user_agent": self.headers.get("User-Agent"),
            "body": body,
        })
        # Finish without model output or any tool execution.
        payload = b'{"error":{"message":"Local capture complete","type":"forbidden_error"}}'
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@unittest.skipUnless(shutil.which("codex"), "Codex CLI 未安装")
class NativeCodexRequests(unittest.IsolatedAsyncioTestCase):
    async def test_new_and_resumed_threads_preserve_native_identity_and_instructions(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            codex_home = base / "codex"
            codex_home.mkdir()
            server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureModel)
            server.requests = []
            worker = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.025},
                daemon=True,
            )
            worker.start()
            native_instruction = "NATIVE_CONFIG_INSTRUCTIONS_FOR_TEST"
            (codex_home / "config.toml").write_text(f'''
model = "gpt-5.3-codex"
model_provider = "local_fixture"
developer_instructions = "{native_instruction}"
web_search = "disabled"
[analytics]
enabled = false
[model_providers.local_fixture]
name = "Local fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
env_key = "LOCAL_CODEX_TEST_KEY"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
''')
            project = Project("repo", root, base / "pi_sessions")
            cfg = Config(
                123, "pi", base / "state", base / "agent", {"repo": project},
                backend="codex", backends=("codex",), codex_home=codex_home,
                codex_sandbox="read-only",
            )
            state = State(cfg.state)
            env = {
                "HOME": str(base),
                "PATH": os.environ["PATH"],
                "NO_PROXY": "127.0.0.1,localhost",
                "LOCAL_CODEX_TEST_KEY": "local-fixture-no-account",
            }
            sid, rollout = "ignored", None
            try:
                with patch.dict(os.environ, env, clear=True), state.lease(root) as lease:
                    for index in range(2):
                        with self.subTest(resume=bool(rollout)):
                            backend = Codex()
                            try:
                                await backend.start(cfg, project, sid, rollout, lease)
                                if rollout:
                                    self.assertEqual(backend.thread_id, sid)
                                sid = backend.thread_id
                                rollout = Path(backend.session_file)
                                await backend.start_turn("Reply OK.")
                                await until(lambda: len(server.requests) > index, 10)
                                await until(lambda: not backend.active_turn_id, 10)
                            finally:
                                await backend.close()
                            request = server.requests[index]
                            self.assertEqual(request["path"], "/v1/responses")
                            self.assertEqual(request["originator"], "codex_cli_rs")
                            self.assertTrue(request["user_agent"].startswith("codex_cli_rs/"))
                            self.assertNotIn("codex-backend", request["user_agent"])
                            self.assertNotIn("pi-telegram-remote", request["user_agent"])
                            payload = json.dumps(request["body"])
                            self.assertIn(native_instruction, payload)
                            self.assertIn("Reply OK.", payload)
                            self.assertNotIn("Telegram remote interface", payload)
                            self.assertNotIn("fence language copy", payload)
                            self.assertNotIn("Your final reply is read on a phone", payload)
                    self.assertEqual(len(server.requests), 2)
            finally:
                state.db.close()
                await asyncio.to_thread(server.shutdown)
                server.server_close()
                worker.join()
