"""Real Pi JSONL, real extension, synthetic loopback model and fake Telegram. No accounts."""

import asyncio
import json
import os
import shutil
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from pi_remote.bridge import Bridge
from pi_remote.sessions import inspect
from pi_remote.state import State
from tests.support import FakeTelegram, click, config, message, until


class FixtureModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        last = body["messages"][-1]
        tool = None
        if last.get("role") == "user":
            prompt = str(last.get("content"))
            if "先修复配置" in prompt:
                tool = (
                    "project_replace",
                    {"path": "sample.txt", "old": "old", "new": "new"},
                )
            elif "移动日志文件" in prompt:
                tool = (
                    "project_fs",
                    {
                        "action": "move",
                        "path": str(self.server.source),
                        "destination": str(self.server.destination),
                        "reason": "按要求整理日志",
                    },
                )
        if tool:
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_fixture_1",
                        "type": "function",
                        "function": {
                            "name": tool[0],
                            "arguments": json.dumps(tool[1]),
                        },
                    }
                ],
            }
            reason = "tool_calls"
        else:
            delta = {
                "role": "assistant",
                "content": "|项目|结果|\n|---|---|\n|配置|已复核|",
            }
            reason = "stop"
        base = {
            "id": "chatcmpl-fixture",
            "object": "chat.completion.chunk",
            "model": "fixture",
            "created": 1,
        }
        chunks = [
            dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}]),
            dict(
                base,
                choices=[{"index": 0, "delta": {}, "finish_reason": reason}],
                usage={"prompt_tokens": 31, "completion_tokens": 7, "total_tokens": 38},
            ),
        ]
        raw = (
            "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
            + "data: [DONE]\n\n"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@unittest.skipUnless(shutil.which("pi"), "安装有 RPC 支持的 Pi 时运行真实协议测试")
class RealPi(unittest.IsolatedAsyncioTestCase):
    async def test_phone_approval_and_resume_same_native_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg, p = config(home, True)
            cfg.agent.mkdir()
            db = State(cfg.state)
            tg = FakeTelegram()
            bot = Bridge(cfg, db, tg)
            server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureModel)
            server.requests = []
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.025},
                daemon=True,
            )
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}/v1"
            (cfg.agent / "models.json").write_text(
                json.dumps(
                    {
                        "providers": {
                            "fixture": {
                                "baseUrl": url,
                                "api": "openai-completions",
                                "apiKey": "local-test",
                                "models": [
                                    {
                                        "id": "fixture",
                                        "contextWindow": 64000,
                                        "maxTokens": 1024,
                                    }
                                ],
                            }
                        }
                    }
                )
            )
            env = {
                "HOME": str(home),
                "PATH": os.environ["PATH"],
                "NO_PROXY": "127.0.0.1,localhost",
            }
            try:
                with patch.dict(os.environ, env, clear=True):
                    desktop_sid = str(uuid.uuid4())
                    desktop = await asyncio.create_subprocess_exec(
                        cfg.pi,
                        "--offline",
                        "--mode",
                        "json",
                        "--no-approve",
                        "--no-tools",
                        "--no-extensions",
                        "--no-mcp",
                        "--no-skills",
                        "--no-context-files",
                        "--session-id",
                        desktop_sid,
                        "--session-dir",
                        str(p.sessions),
                        "--name",
                        "昨日配置排查",
                        "--provider",
                        "fixture",
                        "--model",
                        "fixture",
                        "-p",
                        "桌面记录：之前失败的是 alpha",
                        cwd=p.root,
                        env={**env, "PI_CODING_AGENT_DIR": str(cfg.agent)},
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    _, errors = await asyncio.wait_for(desktop.communicate(), 12)
                    self.assertEqual(desktop.returncode, 0, errors.decode()[-500:])
                    self.assertEqual(len(server.requests), 1)
                    original = next(p.sessions.glob("*.jsonl"))
                    saved = inspect(p, original)
                    self.assertEqual(saved.sid, desktop_sid)
                    self.assertEqual(saved.title, "昨日配置排查")
                    db.grant(saved)
                    await bot.update(message("继续：昨日配置"))
                    history = tg.counter
                    await bot.update(click(tg.button(history, "昨日配置排查"), history))
                    await bot.update(click(tg.button(history, "继续此任务"), history))
                    self.assertEqual(bot.sid, desktop_sid)
                    self.assertEqual(bot.file, original)
                    choices = (await bot.pi.ask("get_available_models"))["models"]
                    self.assertIn(
                        ("fixture", "fixture"),
                        [(m["provider"], m["id"]) for m in choices],
                    )
                    await bot.configure("model", ("fixture", "fixture"))
                    self.assertEqual(
                        (await bot.pi.ask("get_available_thinking_levels"))["levels"],
                        ["off"],
                    )
                    await bot.update(message("先修复配置"))
                    await until(lambda: bool(bot.pending) or bot.run is None, 12)
                    self.assertTrue(
                        bot.pending,
                        (
                            tg.messages,
                            [
                                (r.get("model"), len(r.get("tools", [])))
                                for r in server.requests
                            ],
                        ),
                    )
                    mid = next(iter(bot.pending.values())).card
                    self.assertEqual((p.root / "sample.txt").read_text(), "value=old\n")
                    await bot.update(click(tg.button(mid, "仅允许这一次"), mid))
                    await until(
                        lambda: bot.run is None and not db.process_cleanup(bot.scope),
                        12,
                    )
                    self.assertEqual((p.root / "sample.txt").read_text(), "value=new\n")
                    self.assertEqual(
                        (home / "repo" / "sample.txt").read_text(), "value=old\n"
                    )
                    self.assertEqual(len(server.requests), 3)
                    self.assertEqual(
                        {t["function"]["name"] for t in server.requests[1]["tools"]},
                        {
                            "project_fs",
                            "project_list",
                            "project_read",
                            "project_replace",
                        },
                    )
                    self.assertIn("'type': 'table'", str(tg.messages))
                    original = bot.file
                    sid = bot.sid
                    await bot.update(message("/release"))
                    saved = inspect(p, original)
                    self.assertTrue(db.released(saved))
                    await bot.update(message("继续：昨日配置"))
                    history = tg.counter
                    await bot.update(click(tg.button(history, "昨日配置排查"), history))
                    await bot.update(click(tg.button(history, "继续此任务"), history))
                    self.assertEqual(bot.sid, sid)
                    await bot.configure("model", ("fixture", "fixture"))
                    await bot.update(message("继续上次的工作"))
                    await until(
                        lambda: bot.run is None and not db.process_cleanup(bot.scope),
                        12,
                    )
                    request = json.dumps(
                        server.requests[-1]["messages"], ensure_ascii=False
                    )
                    self.assertIn("桌面记录：之前失败的是 alpha", request)
                    self.assertIn("先修复配置", request)
                    self.assertIn("继续上次的工作", request)
                    self.assertEqual(bot.file, original)
                    self.assertEqual(len(list(p.sessions.glob("*.jsonl"))), 1)
                    data = home / "data"
                    data.mkdir()
                    server.source = data / "entry.log"
                    server.destination = data / "archive.log"
                    server.source.write_text("verified")
                    await bot.update(message("/grant " + str(data)))
                    mid = tg.counter
                    await bot.update(click(tg.button(mid, "完整文件管理"), mid))
                    await bot.update(click(tg.button(mid, "确认永久授权"), mid))
                    await bot.update(message("移动日志文件"))
                    await until(
                        lambda: (
                            (bot.run is None and not db.process_cleanup(bot.scope))
                            or bool(bot.pending)
                        ),
                        12,
                    )
                    self.assertFalse(bot.pending)
                    self.assertFalse(server.source.exists())
                    self.assertEqual(server.destination.read_text(), "verified")
                    self.assertIn("已移动到", str(server.requests[-1]["messages"][-1]))
            finally:
                await bot.shutdown()
                db.db.close()
                server.shutdown()
                server.server_close()
                thread.join()
