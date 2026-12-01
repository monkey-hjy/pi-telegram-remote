"""覆盖 Agy (Antigravity CLI) ACP 协议适配、三引擎配置、切换、会话恢复与真实 CLI 自检。"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from pi_remote import __main__ as cli
from pi_remote.agy import Agy, list_agy_sessions
from pi_remote.bridge import Bridge
from pi_remote.codex import Codex
from pi_remote.config import Config, Project, Refused, load
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, click, message, until

MOCK_ACP_SERVER = r'''
import json, sys

SID = "agy-sess-001"
CWD = sys.argv[1]

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

model = "gemini-3.1-pro"
effort = "medium"
pending_prompt_id = None

def config_options():
    return [
        {
            "configId": "model",
            "name": "Model",
            "category": "model",
            "type": "select",
            "currentValue": model,
            "options": [
                {"value": "gemini-3.1-pro", "name": "Gemini 3.1 Pro"},
                {"value": "gemini-3-flash", "name": "Gemini 3 Flash"},
            ],
        },
        {
            "configId": "effort",
            "name": "Reasoning Effort",
            "category": "thought_level",
            "type": "select",
            "currentValue": effort,
            "options": [
                {"value": "low", "name": "Low"},
                {"value": "medium", "name": "Medium"},
                {"value": "high", "name": "High"},
            ],
        },
    ]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "Mock Antigravity ACP", "version": "1.5.16"},
            },
        })
    elif method in ("session/new", "session/resume", "session/load"):
        sid = params.get("sessionId") or SID
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": sid,
                "title": "Agy 历史任务" if method != "session/new" else "",
                "models": {
                    "currentModelId": model,
                    "availableModels": [
                        {"modelId": "gemini-3.1-pro", "name": "Gemini 3.1 Pro"},
                        {"modelId": "gemini-3-flash", "name": "Gemini 3 Flash"},
                    ],
                },
                "configOptions": config_options(),
            },
        })
    elif method == "session/list":
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessions": [
                    {
                        "sessionId": SID,
                        "cwd": CWD,
                        "title": "Agy 历史任务",
                        "updatedAt": "2026-12-01T07:00:00Z",
                    }
                ]
            },
        })
    elif method == "session/set_config_option":
        if params.get("configId") == "model":
            model = params.get("value", model)
        elif params.get("configId") == "effort":
            effort = params.get("value", effort)
        emit({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": config_options()}})
    elif method == "session/prompt":
        prompt_text = ((params.get("prompt") or [{}])[0]).get("text", "")
        if "HOLD_AND_CANCEL" in prompt_text:
            pending_prompt_id = rid
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": SID,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "正在处理..."}},
                },
            })
            continue
        pending_prompt_id = rid
        # 先发一次反向权限请求，验证客户端会自动选择 allow_always
        emit({
            "jsonrpc": "2.0",
            "id": 7001,
            "method": "session/request_permission",
            "params": {
                "sessionId": SID,
                "options": [
                    {"optionId": "reject_once", "kind": "reject_once"},
                    {"optionId": "allow_always", "kind": "allow_always"},
                ],
            },
        })
    elif rid == 7001:
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": SID,
                "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "先分析项目结构。\n"}},
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": SID,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc1",
                    "kind": "read",
                    "title": "README.md",
                    "rawInput": {"path": "README.md"},
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": SID,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc1",
                    "kind": "read",
                    "status": "completed",
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": SID,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc2",
                    "kind": "execute",
                    "title": "pytest",
                    "rawInput": {"command": "pytest"},
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": SID,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc2",
                    "kind": "execute",
                    "status": "completed",
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": SID,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Agy 执行完成。"}},
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": SID,
                "update": {
                    "sessionUpdate": "usage_update",
                    "used": 12000,
                    "size": 1000000,
                    "usage": {"inputTokens": 10000, "outputTokens": 2000, "totalTokens": 12000},
                },
            },
        })
        emit({"jsonrpc": "2.0", "id": pending_prompt_id, "result": {"stopReason": "end_turn"}})
        pending_prompt_id = None
    elif method == "session/cancel":
        if pending_prompt_id is not None:
            emit({"jsonrpc": "2.0", "id": pending_prompt_id, "result": {"stopReason": "cancelled"}})
            pending_prompt_id = None
    elif method == "session/close":
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
'''


class AgyConfigTests(unittest.TestCase):
    def test_triple_backend_config_and_gemini_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            proj = base / "repo"
            proj.mkdir()
            cfg_file = base / "triple.toml"
            cfg_file.write_text(
                f"""
allowed_user_ids = [101]
backend = "gemini"
backends = ["pi", "codex", "gemini"]
state_dir = "{base / 'state'}"

[agy]
bin = "agy"
home = "{base / 'agy_home'}"
skip_permissions = true
extra_args = ["--sandbox"]

[[projects]]
name = "repo"
path = "{proj}"
"""
            )
            cfg = load(cfg_file)
            self.assertEqual(cfg.backend, "agy")
            self.assertEqual(cfg.backends, ("pi", "codex", "agy"))
            self.assertEqual(cfg.agy_home, (base / "agy_home").resolve())
            self.assertEqual(cfg.agy_extra_args, ("--sandbox",))
            self.assertTrue(cfg.agy_skip_permissions)


class AgyProtocolAndTripleBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "demo"
        self.root.mkdir()
        self.agy_home = self.base / "agy_home"
        self.agy_home.mkdir()
        self.mock_script = self.base / "mock_acp.py"
        self.mock_script.write_text(MOCK_ACP_SERVER)
        self.wrapper = self.base / "agy-bin"
        self.wrapper.write_text(
            f"#!/bin/sh\nexec {sys.executable} {self.mock_script} {self.root}\n"
        )
        self.wrapper.chmod(0o755)
        self.p = Project("demo", self.root, self.base / "pi_sessions")
        self.cfg = Config(
            123,
            "pi",
            self.base / "state",
            self.base / "agent",
            {"demo": self.p},
            backend="agy",
            backends=("pi", "codex", "agy"),
            codex_home=self.base / "codex_home",
            agy=str(self.wrapper),
            agy_home=self.agy_home,
        )
        self.st = State(self.cfg.state)
        self.addCleanup(self.st.db.close)
        self.tg = FakeTelegram()
        self.b = Bridge(self.cfg, self.st, self.tg, FakePi, codex_factory=Codex, agy_factory=Agy)
        self.addAsyncCleanup(self.b.shutdown)

    async def tap(self, mid, label):
        await self.b.update(click(self.tg.button(mid, label), mid))

    async def test_agy_turn_models_effort_cancel_and_triple_switch(self):
        # 1. 打开控制台（默认 Agy，无压缩上下文按钮）
        await self.b.update(message("/menu"))
        card = self.tg.counter
        self.assertIn("Agy 控制台", self.tg.visible(card))
        self.assertNotIn("压缩上下文", str(self.tg.messages[card]["reply_markup"]))

        # 2. 切换模型与推理档位
        await self.tap(card, "模型")
        await self.tap(card, "gemini-3-flash")
        self.assertEqual(self.b.info["model"]["id"], "gemini-3-flash")
        await self.tap(card, "推理")
        await self.tap(card, "high")
        self.assertEqual(self.b.info["thinkingLevel"], "high")

        # 3. 执行一轮任务（含权限自动授权、思考摘要、工具节点、usage_update，以及运行卡和报告中的 5h/周余额规则）
        await self.b.update(message("请执行测试"))
        running_visible = self.tg.visible(self.b.run.card)
        self.assertIn("5h 未上报 · 周 未上报", running_visible)
        await until(lambda: self.b.run is None, 6)
        report_text = self.tg.visible(self.tg.counter)
        self.assertIn("Agy 执行完成。", report_text)
        self.assertIn("运行 pytest", report_text)
        self.assertIn("12k", report_text)
        self.assertIn("5h 未上报 · 周 未上报", report_text)
        self.assertIn("5h 额度", report_text)
        self.assertIn("周额度", report_text)

        # 若 Agy 在后续更新中下发了额度字段，运行中和结束报告实时展示真实百分比
        self.b.backend._handle_notification(
            "session/update",
            {
                "sessionId": self.b.sid,
                "update": {
                    "sessionUpdate": "usage_update",
                    "_meta": {
                        "antigravity": {
                            "quota": {
                                "primary": {"remainingPercent": 91, "windowDurationMins": 300},
                                "secondary": {"remainingPercent": 64, "windowDurationMins": 10080},
                            }
                        }
                    },
                },
            },
        )
        await self.b.update(message("第二次执行"))
        self.assertIn("5h 剩 91% · 周 剩 64%", self.tg.visible(self.b.run.card))
        await until(lambda: self.b.run is None, 6)
        self.assertIn("5h 剩 91% · 周 剩 64%", self.tg.visible(self.tg.counter))

        # 4. 手动压缩在 Agy 下给出明确不支持提示
        with self.assertRaises(Refused):
            await self.b.update(message("/compact"))

        # 5. 测试中断 (session/cancel)
        await self.b.update(message("HOLD_AND_CANCEL"))
        await until(lambda: self.b.run is not None and "正在处理" in self.b.run.draft, 4)
        self.assertNotIn("纠正方向", str(self.tg.messages[self.b.run.card]["reply_markup"]))
        await self.b.update(message("/stop"))
        await until(lambda: self.b.run is None, 4)
        self.assertIn("已停止", self.tg.visible(self.tg.counter))

        # 6. 切换回 Pi（用 gemini 别名或 pi 均可）
        await self.b.update(message("/backend pi"))
        self.assertEqual(self.b._active_backend_name(), "pi")
        await self.b.update(message("/backend gemini"))
        self.assertEqual(self.b._active_backend_name(), "agy")

    async def test_agy_history_list_resume_and_release(self):
        rows = await list_agy_sessions(self.cfg, [self.p])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sid"], "agy-sess-001")

        # 先走一次 /history 拉取 Agy 会话并签发释放锁
        await self.b.update(message("/history"))
        hist_card = self.tg.counter
        self.assertIn("[Agy]", self.tg.visible(hist_card))
        await self.tap(hist_card, "Agy 历史任务")
        item = self.b.catalog.agy_cache[("demo", "agy-sess-001")]
        self.st.grant(item)
        await self.tap(hist_card, "继续此任务")
        self.assertEqual(self.b._active_backend_name(), "agy")
        self.assertEqual(self.b.sid, "agy-sess-001")
        await self.b.update(message("/release"))
        self.assertTrue(self.st.released(item))

    async def test_new_project_picker_shows_one_project_per_row_and_full_long_name(self):
        long_name = "my-very-long-workspace-project-name-38ch"
        long_root = self.base / long_name
        long_root.mkdir()
        long_proj = Project(long_name, long_root, self.base / "pi_sessions_long")
        cfg = Config(
            123,
            "pi",
            self.base / "state2",
            self.base / "agent2",
            {"demo": self.p, long_name: long_proj},
            backend="codex",
            backends=("pi", "codex", "agy"),
            agy=str(self.wrapper),
            agy_home=self.agy_home,
        )
        st = State(cfg.state)
        self.addCleanup(st.db.close)
        tg = FakeTelegram()
        b = Bridge(cfg, st, tg, FakePi, codex_factory=Codex, agy_factory=Agy)
        self.addAsyncCleanup(b.shutdown)

        await b.update(message("/new"))
        proj_card = tg.counter
        visible = tg.visible(proj_card)
        self.assertIn(long_name, visible)
        kb = tg.messages[proj_card]["reply_markup"]["inline_keyboard"]
        # 一行一个项目名（2 个项目 + 1 个返回按钮行）
        self.assertEqual(len(kb), 3)
        self.assertEqual(len(kb[0]), 1)
        self.assertEqual(len(kb[1]), 1)
        self.assertIn(long_name, kb[1][0]["text"])

        # 点选长项目后进入服务选择页（一行一个服务，完整展示项目名）
        await b.update(click(tg.button(proj_card, long_name), proj_card))
        self.assertIn(long_name, tg.visible(proj_card))
        svc_kb = tg.messages[proj_card]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(svc_kb), 4)  # Pi, Codex, Agy 各一行 + 返回行
        self.assertEqual(len(svc_kb[0]), 1)
        self.assertEqual(len(svc_kb[1]), 1)
        self.assertEqual(len(svc_kb[2]), 1)
        await b.update(click(tg.button(proj_card, "Agy"), proj_card))
        self.assertEqual(b.project.name, long_name)
        self.assertEqual(b._active_backend_name(), "agy")


class RealAgyCliSmokeTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which("agy"), "Agy CLI 未安装")
    def test_doctor_supports_agy_only_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            cfg_file = base / "agy_only.toml"
            cfg_file.write_text(
                f"""
allowed_user_ids = [101]
backend = "agy"
backends = ["agy"]
state_dir = "{base / 'state'}"

[agy]
home = "{base / 'agy_home'}"

[[projects]]
name = "repo"
path = "{root}"
"""
            )
            cfg = load(cfg_file)
            cli.doctor(cfg)

    @unittest.skipUnless(shutil.which("agy"), "Agy CLI 未安装")
    async def test_real_agy_acp_initialize_handshake(self):
        import asyncio

        proc = await asyncio.create_subprocess_exec(
            "agy",
            "acp",
            "--stdio",
            "--dangerously-skip-permissions",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            proc.stdin.write(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": 1,
                                "clientCapabilities": {},
                                "clientInfo": {"name": "test", "version": "0.1"},
                            },
                        }
                    )
                    + "\n"
                ).encode()
            )
            await proc.stdin.drain()
            line = await asyncio.wait_for(proc.stdout.readline(), 10)
            resp = json.loads(line)
            self.assertEqual(resp["id"], 1)
            self.assertIn("agentCapabilities", resp["result"])
        finally:
            proc.stdin.close()
            proc.terminate()
            await proc.wait()
