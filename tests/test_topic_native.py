"""Real CLI processes, temporary homes, loopback models and fake Telegram."""

import asyncio
import json
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from pi_remote.bridge import Bridge
from pi_remote.config import Project
from pi_remote.state import State
from pi_remote.topics import TopicHub
from tests.support import click, config, message, requires_cli, until
from tests.test_native_claude_requests import ProxyToolModel
from tests.test_real_pi import FixtureModel
from tests.test_topics import TopicWire, routed


class DelayedModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        key = next((k for k in self.server.release if f"request-{k}".encode() in body), None)
        if not key or self.path != "/v1/responses":
            self.send_error(400)
            return
        self.server.entered[key].set()
        if not self.server.release[key].wait(20):
            self.send_error(408)
            return
        item = {"id": f"msg_{key}", "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": f"result-{key}"}]}
        if key == "blue":
            output = next((x for x in json.loads(body)["input"] if x.get("type") == "function_call_output"
                           and x.get("call_id") == "format-choice"), None)
            if output is not None:
                self.server.answer = output["output"]
            else:
                item = {"type": "function_call", "name": "request_user_input", "namespace": "message_user",
                        "call_id": "format-choice", "arguments": json.dumps({"questions": [{
                            "id": "format", "header": "Format", "question": "Which format?",
                            "options": [{"label": "CSV", "description": "Spreadsheet"},
                                        {"label": "JSON", "description": "Structured"}],
                        }]})}
        events = [
            {"type": "response.created", "response": {"id": f"resp_{key}"}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": f"resp_{key}", "status": "completed"}},
        ]
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@requires_cli("codex")
class RealTopicCodex(unittest.IsolatedAsyncioTestCase):
    async def test_two_processes_complete_in_reverse_order_only_in_their_own_topic(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, _ = config(base)
        second = base / "second"
        second.mkdir()
        cfg.projects["second"] = Project("second", second, base / "other-sessions")
        home = base / "codex"
        home.mkdir()
        server = ThreadingHTTPServer(("127.0.0.1", 0), DelayedModel)
        server.answer = None
        server.entered = {k: threading.Event() for k in ("red", "blue")}
        server.release = {k: threading.Event() for k in server.entered}
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        worker.start()
        (home / "config.toml").write_text(f'''
model = "gpt-5.3-codex"
model_provider = "loopback"
web_search = "disabled"
[analytics]
enabled = false
[model_providers.loopback]
name = "Local fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
env_key = "LOCAL_CODEX_TEST_KEY"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
''')
        cfg = replace(cfg, backend="codex", backends=("codex",), codex_home=home,
                      codex_sandbox="read-only")
        state = State(cfg.state)
        tg = TopicWire()
        hub = TopicHub(Bridge(cfg, state, tg))
        env = {"HOME": str(base), "PATH": os.environ["PATH"], "NO_PROXY": "127.0.0.1,localhost",
               "LOCAL_CODEX_TEST_KEY": "local-fixture-no-account"}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        try:
            for i, (name, key) in enumerate((("demo", "red"), ("second", "blue")), 1):
                hub.submit(dict(update_id=i * 4, **routed(i, message("/new"))))
                await until(lambda: not hub.lanes)
                mid = tg.counter
                pick = click(tg.button(mid, name), mid)
                hub.submit(dict(update_id=i * 4 + 1, **routed(i, pick)))
                if key == "blue":
                    hub.submit(dict(update_id=i * 4 + 2, **routed(i, message("/plan on"))))
                hub.submit(dict(update_id=i * 4 + 3, **routed(i, message(f"request-{key}"))))
                await until(server.entered[key].is_set, 12)
            a, b = hub.sessions[123, 1], hub.sessions[123, 2]
            self.assertNotEqual(a.backend.proc.pid, b.backend.proc.pid)
            self.assertNotEqual(a.sid, b.sid)
            self.assertNotEqual(a.project.root, b.project.root)
            self.assertTrue(a.run and b.run)
            server.release["blue"].set()
            await until(lambda: not b.run or b.questions.waiting, 10)
            self.assertTrue(b.questions.waiting, server.answer)
            mid = next(m for m in tg.messages if "Which format?" in tg.visible(m))
            self.assertEqual(tg.messages[mid]["message_thread_id"], 2)
            hub.submit(dict(update_id=12, **routed(2, click(tg.button(mid, "CSV"), mid))))
            await until(lambda: b.run is None, 10)
            self.assertIn("CSV", str(server.answer))
            self.assertIsNotNone(a.run)
            self.assertEqual(b.snapshot().status, "done")
            server.release["red"].set()
            await until(lambda: a.run is None, 10)
            self.assertEqual(a.snapshot().status, "done")
            for i, label in enumerate(("result-red", "result-blue"), 1):
                self.assertEqual([msg.get("message_thread_id") for mid, msg in tg.messages.items()
                                  if label in tg.visible(mid)], [i])
        finally:
            for event in server.release.values():
                event.set()
            await hub.shutdown()
            state.db.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()


class QuestionModel(ProxyToolModel):
    def response_blocks(self, number):
        if number == 1:
            return [{"type": "tool_use", "name": "AskUserQuestion", "id": "call_ask",
                     "input": {"questions": [{
                         "question": "请选择导出格式", "header": "导出", "multiSelect": False,
                         "options": [{"label": "CSV", "description": "逗号分隔"},
                                     {"label": "JSON", "description": "结构化数据"}],
                     }]}}]
        return [{"type": "text", "text": "format selected"}]


class SupplementModel(ProxyToolModel):
    def response_blocks(self, number):
        if number == 1:
            self.server.entered.set()
            if not self.server.proceed.wait(12):
                raise TimeoutError("fixture")
        return [{"type": "text", "text": "first result" if number == 1 else "supplement received"}]


@requires_cli("claude")
class RealTopicClaude(unittest.IsolatedAsyncioTestCase):
    async def test_supplement_echo_and_result_share_the_original_run(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, _ = config(base)
        cfg = replace(cfg, backend="claude", backends=("claude",))
        server = ThreadingHTTPServer(("127.0.0.1", 0), SupplementModel)
        server.requests = []
        server.entered, server.proceed = threading.Event(), threading.Event()
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        worker.start()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(base), "PATH": os.environ["PATH"], "NO_PROXY": "127.0.0.1,localhost",
            "CLAUDE_CONFIG_DIR": str(base / "claude"), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}", "ANTHROPIC_API_KEY": "local-fixture",
        }, clear=True))
        state = State(cfg.state)
        tg = TopicWire()
        hub = TopicHub(Bridge(cfg, state, tg))
        try:
            actor = hub.session(123, 10)
            await actor.prepare()
            await actor.connect(actor.project)
            await actor.update(routed(10, message("first prompt")))
            await until(server.entered.is_set, 15)
            mid = actor.run.card
            await actor.update(routed(10, click(tg.button(mid, "补充指令"), mid)))
            reply = message("add this instruction")
            reply["message"]["reply_to_message"] = {"message_id": tg.counter}
            await actor.update(routed(10, reply))
            server.proceed.set()
            await until(lambda: actor.run is None, 15)
            self.assertGreaterEqual(len(server.requests), 2)
            self.assertIn("add this instruction", str(server.requests[-1]["messages"]))
            self.assertEqual(actor.snapshot().status, "done")
            self.assertIn("supplement received", tg.visible(tg.counter))
            self.assertEqual(state.db.execute("select count(*) from runs").fetchone()[0], 1)
        finally:
            server.proceed.set()
            await hub.shutdown()
            state.db.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()

    async def test_answer_button_completes_the_original_ask_user_question(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, _ = config(base)
        cfg = replace(cfg, backend="claude", backends=("claude",))
        server = ThreadingHTTPServer(("127.0.0.1", 0), QuestionModel)
        server.requests = []
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        worker.start()
        env = {
            "HOME": str(base), "PATH": os.environ["PATH"], "NO_PROXY": "127.0.0.1,localhost",
            "CLAUDE_CONFIG_DIR": str(base / "claude"), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}", "ANTHROPIC_API_KEY": "local-fixture",
        }
        self.enterContext(patch.dict(os.environ, env, clear=True))
        state = State(cfg.state)
        tg = TopicWire()
        hub = TopicHub(Bridge(cfg, state, tg))
        try:
            actor = hub.session(123, 10)
            await actor.prepare()
            await actor.connect(actor.project)
            hub.submit(dict(update_id=1, **routed(10, message("选择导出格式"))))
            await until(lambda: not hub.lanes and (not actor.run or actor.questions.waiting), 15)
            self.assertTrue(actor.questions.waiting)
            mid = next(m for m in tg.messages if "请选择导出格式" in tg.visible(m))
            self.assertEqual(tg.messages[mid]["message_thread_id"], 10)
            hub.submit(dict(update_id=2, **routed(10, click(tg.button(mid, "CSV"), mid))))
            await until(lambda: actor.run is None, 10)
            self.assertEqual(actor.snapshot().status, "done")
            results = [block for m in server.requests[-1]["messages"] if m["role"] == "user"
                       and isinstance(m["content"], list) for block in m["content"]
                       if block.get("tool_use_id") == "call_ask"]
            self.assertEqual(len(results), 1)
            self.assertFalse(results[0].get("is_error"))
            self.assertIn("CSV", str(results[0]["content"]))
        finally:
            await hub.shutdown()
            state.db.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()


@requires_cli("pi")
class RealTopicPi(unittest.IsolatedAsyncioTestCase):
    async def test_select_dialog_returns_to_the_pi_extension_not_the_prompt_queue(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, project = config(base)
        cfg.agent.mkdir()
        extension = base / "ask.ts"
        extension.write_text('''
import { writeFileSync } from "node:fs";
export default function (pi) {
    pi.on("before_agent_start", async (_event, ctx) => {
        const selection = await ctx.ui.select("选择配色", ["海蓝", "橙色"]);
        writeFileSync("choice.txt", selection ?? "cancelled");
    });
}
''')
        cfg = replace(cfg, pi_extra_args=("--offline", "--no-mcp", "--no-context-files", "--no-skills",
                                          "--provider", "fixture", "--model", "fixture",
                                          "--extension", str(extension)))
        server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureModel)
        server.requests = []
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        worker.start()
        (cfg.agent / "models.json").write_text(json.dumps({"providers": {"fixture": {
            "baseUrl": f"http://127.0.0.1:{server.server_port}/v1",
            "api": "openai-completions", "apiKey": "local-fixture",
            "models": [{"id": "fixture", "contextWindow": 64000, "maxTokens": 1024}],
        }}}))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(base), "PATH": os.environ["PATH"], "NO_PROXY": "127.0.0.1,localhost",
        }, clear=True))
        state = State(cfg.state)
        tg = TopicWire()
        hub = TopicHub(Bridge(cfg, state, tg))
        try:
            actor = hub.session(123, 30)
            await actor.prepare()
            await actor.connect(actor.project)
            hub.submit(dict(update_id=1, **routed(30, message("请设计图表"))))
            await until(lambda: not hub.lanes and (not actor.run or actor.questions.waiting), 15)
            self.assertTrue(actor.questions.waiting)
            mid = next(m for m in tg.messages if "选择配色" in tg.visible(m))
            hub.submit(dict(update_id=2, **routed(30, click(tg.button(mid, "海蓝"), mid))))
            await until(lambda: actor.run is None, 10)
            self.assertEqual((project.root / "choice.txt").read_text(), "海蓝")
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(actor.snapshot().status, "done")
        finally:
            await hub.shutdown()
            state.db.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()
