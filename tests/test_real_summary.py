"""Exercise the installed Pi and the actual extension against a streaming Responses endpoint."""

import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from pi_remote.bridge import Bridge
from pi_remote.state import State
from tests.support import FakeTelegram, config, message, until

PUBLIC = "公开摘要：正在核对两列示例。"
PRIVATE = "synthetic-private-not-for-chat"
ANSWER = "这两列匹配。"


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def event(typ, **kw):
            blob = json.dumps({"type": typ, **kw}, ensure_ascii=False)
            self.wfile.write(f"event: {typ}\ndata: {blob}\n\n".encode())
            self.wfile.flush()

        resp = {
            "id": "resp_1",
            "object": "response",
            "status": "in_progress",
            "model": "reasoner",
            "output": [],
        }
        think = {"type": "reasoning", "id": "rs_1", "summary": []}
        event("response.created", response=resp)
        event("response.output_item.added", output_index=0, item=think)
        event(
            "response.reasoning_text.delta",
            output_index=0,
            item_id="rs_1",
            content_index=0,
            delta=PRIVATE,
        )
        part = {"type": "summary_text", "text": PUBLIC}
        event(
            "response.reasoning_summary_text.delta",
            output_index=0,
            item_id="rs_1",
            summary_index=0,
            delta=PUBLIC,
        )
        event(
            "response.reasoning_summary_text.done",
            output_index=0,
            item_id="rs_1",
            summary_index=0,
            text=PUBLIC,
        )
        # Hold the final result until the test has actually observed the live card edit.
        self.server.finish.wait(8)
        think.update(summary=[part], encrypted_content="synthetic-opaque-do-not-send")
        event("response.output_item.done", output_index=0, item=think)
        msg = {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "in_progress",
            "content": [],
        }
        event("response.output_item.added", output_index=1, item=msg)
        event(
            "response.output_text.delta",
            item_id="msg_1",
            output_index=1,
            content_index=0,
            delta=ANSWER,
        )
        msg.update(
            content=[{"type": "output_text", "text": ANSWER, "annotations": []}],
            status="completed",
        )
        event("response.output_item.done", output_index=1, item=msg)
        resp.update(
            output=[think, msg],
            status="completed",
            usage={"input_tokens": 10, "output_tokens": 6, "total_tokens": 16},
        )
        event("response.completed", response=resp)


@unittest.skipUnless(shutil.which("pi"), "requires installed Pi")
class RealSummary(unittest.IsolatedAsyncioTestCase):
    async def test_native_responses_events_show_only_public_summary_then_remove_it(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            cfg, _ = config(root)
            cfg.agent.mkdir()
            st = State(cfg.state)
            t = FakeTelegram()
            b = Bridge(cfg, st, t)
            server = ThreadingHTTPServer(("127.0.0.1", 0), Responses)
            server.finish = threading.Event()
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
            )
            thread.start()
            spec = {
                "baseUrl": f"http://127.0.0.1:{server.server_port}/v1",
                "api": "openai-responses",
                "apiKey": "local-fixture",
                "models": [
                    {
                        "id": "reasoner",
                        "reasoning": True,
                        "contextWindow": 64000,
                        "maxTokens": 1024,
                    }
                ],
            }
            (cfg.agent / "models.json").write_text(
                json.dumps({"providers": {"fixture": spec}})
            )
            try:
                with patch.dict(
                    os.environ,
                    {
                        "HOME": temp,
                        "PATH": os.environ["PATH"],
                        "NO_PROXY": "127.0.0.1,localhost",
                    },
                    clear=True,
                ):
                    await b.ensure()
                    await b.configure("model", ("fixture", "reasoner"))
                    await b.update(message("核对示例"))
                    run = b.run
                    await until(lambda: PUBLIC in t.visible(run.card), 6)
                    self.assertEqual(len(t.messages), 1)
                    self.assertNotIn(PRIVATE, str(t.calls))
                    server.finish.set()
                    await until(lambda: run.card not in t.messages, 8)
                    self.assertIn(ANSWER, t.visible(t.counter))
                    self.assertNotIn(PUBLIC, str(t.messages))
                    self.assertNotIn(PRIVATE, str(t.calls))
                    self.assertNotIn("synthetic-opaque-do-not-send", str(t.calls))
                    self.assertFalse(st.process_cleanup(b.scope))
            finally:
                server.finish.set()
                await b.shutdown()
                st.db.close()
                server.shutdown()
                server.server_close()
                thread.join()
