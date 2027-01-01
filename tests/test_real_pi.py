"""使用真实 Pi RPC、轻量桥接扩展、本地模拟模型与模拟 Telegram 的端到端集成测试。"""

import asyncio
import json
import os
import shlex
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
from tests.support import FakeTelegram, click, config, message, requires_cli, until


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
                    "write",
                    {"path": "sample.txt", "content": "value=new\n"},
                )
            elif "执行命令整理日志" in prompt:
                cmd = shlex.join(["mv", str(self.server.source), str(self.server.destination)])
                tool = ("bash", {"command": f"{cmd} && echo moved_ok"})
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


@requires_cli("pi")
class RealPi(unittest.IsolatedAsyncioTestCase):
    async def test_native_tools_direct_execution_and_resume_same_session(self):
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
                        # Pi 1.6 persists the tool set with the desktop session.
                        # Use its normal set here; the local fixture returns only
                        # text on this first request. Never re-enable disabled
                        # tools from the bridge when resuming a user's session.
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
                    try:
                        _, errors = await asyncio.wait_for(desktop.communicate(), 12)
                    except TimeoutError:
                        desktop.kill()
                        await desktop.wait()
                        raise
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
                    # 原生 write 工具免审批直接修改工作区文件
                    await bot.update(message("先修复配置"))
                    await until(
                        lambda: bot.run is None and not db.process_cleanup(bot.scope),
                        12,
                    )
                    self.assertEqual((p.root / "sample.txt").read_text(), "value=new\n")
                    self.assertEqual(len(server.requests), 3)
                    tool_names = {
                        t["function"]["name"] for t in server.requests[1]["tools"]
                    }
                    self.assertTrue(
                        {"read", "bash", "edit", "write"}.issubset(tool_names),
                        tool_names,
                    )
                    self.assertIn("'type': 'table'", str(tg.messages))
                    report_visible = tg.visible(tg.counter)
                    self.assertIn("✓ 写入 sample.txt", report_visible)
                    self.assertIn("64k", report_visible)

                    # 释放并再次接手同一原会话，确认上下文完整延续
                    original = bot.file
                    sid = bot.sid
                    await bot.update(message("/release"))
                    saved = inspect(p, original)
                    self.assertTrue(db.released(saved))
                    self.assertIn("写入文件 sample.txt", "\n".join(saved.nodes))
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
                    self.assertNotIn("fence language copy", request)
                    self.assertNotIn("Telegram remote interface", request)
                    self.assertNotIn("Your final reply is read on a phone", request)
                    self.assertEqual(bot.file, original)
                    self.assertEqual(len(list(p.sessions.glob("*.jsonl"))), 1)

                    # 原生 bash 工具无需 /grant 或审批，直接操作项目外文件并执行终端命令
                    data = home / "data"
                    data.mkdir()
                    server.source = data / "entry.log"
                    server.destination = data / "archive.log"
                    server.source.write_text("verified")
                    await bot.update(message("执行命令整理日志"))
                    await until(
                        lambda: bot.run is None and not db.process_cleanup(bot.scope),
                        12,
                    )
                    self.assertFalse(server.source.exists())
                    self.assertEqual(server.destination.read_text(), "verified")
                    self.assertIn("moved_ok", str(server.requests[-1]["messages"][-1]))
                    self.assertIn("✓ 运行 mv ", tg.visible(tg.counter))

                    # 真实 Pi 上下文用量面板与 /compact 协议端到端验证
                    await bot.update(message("/context"))
                    self.assertIn("64,000", tg.visible(tg.counter))
                    await bot.update(message("/compact 保留日志迁移结论"))
                    await until(
                        lambda: not bot.compacting and not db.process_cleanup(bot.scope),
                        12,
                    )
                    compact_notice = tg.visible(tg.counter)
                    self.assertTrue(
                        "上下文已压缩" in compact_notice or "暂无需压缩" in compact_notice,
                        compact_notice,
                    )
            finally:
                await bot.shutdown()
                db.db.close()
                server.shutdown()
                server.server_close()
                thread.join()
