"""Verify image contents at the local model boundary, never via Telegram or a real account."""
import asyncio
import json
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from pi_remote.bridge import Bridge
from pi_remote.state import State
from pi_remote.topics import TopicHub
from tests.support import config, requires_cli, until
from tests.test_native_claude_requests import ProxyToolModel
from tests.test_native_dialogs import Wire, upload
from tests.test_real_pi import FixtureModel
from tests.test_topic_native import DelayedModel
from tests.test_topics import routed


class PictureClaude(ProxyToolModel):
    def response_blocks(self, number):
        return [{"type": "text", "text": "picture received"}]


class PictureCodex(DelayedModel):
    def do_POST(self):
        import io
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append(json.loads(raw))
        self.rfile = io.BytesIO(raw)
        super().do_POST()


class NativeInput(unittest.IsolatedAsyncioTestCase):
    async def replay(self, engine, handler, marker):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, p = config(base)
        cfg.agent.mkdir()
        home = base / "codex"
        home.mkdir()
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.requests = []
        server.entered = {"red": threading.Event()}
        server.release = {"red": threading.Event()}
        server.release["red"].set()
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}"
        (cfg.agent / "models.json").write_text(json.dumps({"providers": {"fixture": {
            "baseUrl": url+"/v1", "api": "openai-completions", "apiKey": "local-fixture",
            "models": [{"id": "fixture", "contextWindow": 64000, "maxTokens": 1024, "input": ["text","image"]}],
        }}}))
        (home / "config.toml").write_text(f'''
model = "gpt-5.3-codex"
model_provider = "loopback"
web_search = "disabled"
[analytics]
enabled = false
[model_providers.loopback]
name = "Local fixture"
base_url = "{url}/v1"
env_key = "LOCAL_CODEX_TEST_KEY"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
''')
        cfg = replace(cfg, backend=engine, backends=(engine,), codex_home=home, codex_sandbox="read-only",
                      pi_extra_args=("--offline", "--no-mcp", "--no-context-files", "--no-skills",
                                     "--provider", "fixture", "--model", "fixture"))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(base), "PATH": os.environ["PATH"], "NO_PROXY": "127.0.0.1,localhost",
            "LOCAL_CODEX_TEST_KEY": "local-fixture-no-account",
            "CLAUDE_CONFIG_DIR": str(base / "claude"), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": "local-fixture",
        }, clear=True))
        state = State(cfg.state)
        tg = Wire()
        hub = TopicHub(Bridge(cfg, state, tg))
        try:
            c = hub.center(123)
            c.save(native_dialogs=True)
            actor = hub.session(123, 13)
            c.bind_project(actor, p, engine, "图片测试")
            hub.submit(dict(update_id=1, **routed(13, upload(caption="request-red"))))
            await until(lambda: not hub.lanes and not actor.run, 35)
            self.assertEqual(actor.snapshot().status, "done")
            self.assertTrue(server.requests)
            payload = json.dumps(server.requests[-1])
            self.assertTrue(marker in payload and "request-red" in payload)
            self.assertFalse(list(p.root.glob(".pi-input-*")))
        finally:
            await hub.shutdown()
            state.db.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()

    @requires_cli("codex")
    async def test_codex_image(self):
        await self.replay("codex", PictureCodex, '"input_image"')

    @requires_cli("claude")
    async def test_claude_image(self):
        await self.replay("claude", PictureClaude, '"image/png"')

    @requires_cli("pi")
    async def test_pi_image(self):
        await self.replay("pi", FixtureModel, "data:image/png;base64,")
