"""覆盖 Agy (Antigravity CLI) ACP 协议适配、三引擎配置、切换、会话恢复与真实 CLI 自检。"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from pi_remote import __main__ as cli
from pi_remote.agy import (
    Agy,
    format_agy_quota_buckets,
    list_agy_sessions,
    probe_agy_cli_quota,
)
from pi_remote.bridge import Bridge
from pi_remote.codex import Codex
from pi_remote.config import Config, Project, Refused, load
from pi_remote.state import State
from pi_remote.text import quota_summary
from tests.support import (
    FakePi,
    FakeTelegram,
    click,
    isolated_home,
    message,
    mock_cli,
    requires_cli,
    until,
)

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
    if "clientInfo" in params or "systemPrompt" in json.dumps(params):
        emit({"id": rid, "error": {"code": -32602, "message": "Unexpected client identity or prompt override"}})
        continue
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
        # 先发一次反向权限请求，确保客户端应答后可继续处理事件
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
        assert msg["result"]["outcome"] == {"outcome": "cancelled"}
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
        mock_cli(self.wrapper, self.mock_script, self.root)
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

        # 3. 执行一轮任务（含权限应答、思考摘要、工具节点、usage_update，以及运行卡和报告中的 5h/周余额规则）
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


class AgyQuotaAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_format_agy_quota_buckets_and_model_ordering(self):
        raw = {
            "3p-5h": {
                "remaining_fraction": 1,
                "reset_time": "1970-01-01T00:00:00Z",
                "reset_in_seconds": 0,
            },
            "3p-weekly": {
                "remaining_fraction": 0.0121141,
                "reset_time": "2026-12-03T08:47:42Z",
                "reset_in_seconds": 148880,
            },
            "gemini-5h": {
                "remaining_fraction": 0.9624,
                "reset_time": "2026-12-01T20:05:41Z",
                "reset_in_seconds": 16759,
            },
            "gemini-weekly": {
                "remaining_fraction": 0.7358,
                "reset_time": "2026-12-08T06:04:15Z",
                "reset_in_seconds": 571073,
            },
            "ai-credits": {
                "remaining_amount": 42,
            },
            "legacy-disabled": {
                "remaining_fraction": 0.5,
                "disabled": True,
            },
        }
        q_gem = format_agy_quota_buckets(
            raw, plan_tier="Google AI Pro", active_model="gemini-4-neon-high"
        )
        self.assertIsNotNone(q_gem)
        self.assertEqual(q_gem["planType"], "Google AI Pro")
        self.assertTrue(q_gem["ordinaryAllowed"])
        self.assertEqual(
            [w["short_label"] for w in q_gem["windows"]],
            ["Gemini 5h", "Gemini 周", "3P 5h", "3P 周"],
        )
        self.assertEqual(
            [w["remainingPercent"] for w in q_gem["windows"]],
            [96, 74, 100, 1],
        )
        # 1970-01-01 占位重置时间应被过滤为 None
        self.assertIsNone(q_gem["windows"][2]["resetsAt"])
        self.assertIsNotNone(q_gem["windows"][0]["resetsAt"])
        self.assertEqual(q_gem["credits"]["balance"], "42")

        # 切换到 Claude 模型时，3P 分组应排到最前
        q_3p = format_agy_quota_buckets(
            raw, plan_tier="Google AI Pro", active_model="claude-opus-5-5-high"
        )
        self.assertEqual(
            [w["short_label"] for w in q_3p["windows"]],
            ["3P 5h", "3P 周", "Gemini 5h", "Gemini 周"],
        )

        # 当前模型组有窗口耗尽时 ordinaryAllowed 应为 False
        exhausted = dict(raw)
        exhausted["3p-weekly"] = {"remaining_fraction": 0.0, "reset_in_seconds": 3600}
        q_exhausted = format_agy_quota_buckets(
            exhausted, plan_tier="Google AI Pro", active_model="claude-opus-5-5-high"
        )
        self.assertFalse(q_exhausted["ordinaryAllowed"])

    async def test_agy_cli_statusline_probe_and_telegram_quota_views(self):
        mock_cli_script = r'''
import json, subprocess, sys, time

CWD = sys.argv[1]
ARGS = sys.argv[2:]

if "--help" in ARGS:
    print("--app-data-dir")
    sys.exit(0)

if "--settings" in ARGS:
    # Report PTY startup before spawning the separate statusLine command.
    print("ready", flush=True)
    idx = ARGS.index("--settings")
    cfg = json.loads(ARGS[idx + 1])
    cmd = cfg["statusLine"]["command"]
    payload = {
        "agent_state": "idle",
        "plan_tier": "Google AI Pro",
        "quota": {
            "3p-5h": {
                "remaining_fraction": 1,
                "reset_time": "1970-01-01T00:00:00Z",
                "reset_in_seconds": 0,
            },
            "3p-weekly": {
                "remaining_fraction": 0.02,
                "reset_time": "2026-12-03T08:47:42Z",
                "reset_in_seconds": 148880,
            },
            "gemini-5h": {
                "remaining_fraction": 0.94,
                "reset_time": "2026-12-01T20:05:41Z",
                "reset_in_seconds": 16759,
            },
            "gemini-weekly": {
                "remaining_fraction": 0.73,
                "reset_time": "2026-12-08T06:04:15Z",
                "reset_in_seconds": 571073,
            },
        },
    }
    subprocess.run(
        ["/bin/sh", "-c", cmd],
        input=json.dumps(payload).encode("utf-8"),
        check=True,
    )
    time.sleep(5)
    sys.exit(0)
''' + "\n" + MOCK_ACP_SERVER

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "demo"
            root.mkdir()
            script = base / "mock_agy_full.py"
            script.write_text(mock_cli_script)
            wrapper = base / "agy-full"
            mock_cli(wrapper, script, root)
            p = Project("demo", root, base / "pi_sessions")
            cfg = Config(
                123,
                "pi",
                base / "state",
                base / "agent",
                {"demo": p},
                backend="agy",
                backends=("pi", "codex", "agy"),
                codex_home=base / "codex_home",
                agy=str(wrapper),
                agy_home=base / "agy_home",
            )
            st = State(cfg.state)
            tg = FakeTelegram()
            b = Bridge(cfg, st, tg, FakePi, codex_factory=Codex, agy_factory=Agy)
            try:
                # 1. /quota 与 /usage 均正常展示 Agy 的 Gemini / 3P 额度与套餐
                await b.update(message("/quota"))
                q_visible = tg.visible(tg.counter)
                self.assertIn("Agy 账户额度", q_visible)
                self.assertIn("套餐 Google AI Pro", q_visible)
                self.assertIn("Gemini 5h 额度", q_visible)
                self.assertIn("剩 94%", q_visible)
                self.assertIn("Gemini 周额度", q_visible)
                self.assertIn("剩 73%", q_visible)
                self.assertIn("3P 5h 额度", q_visible)
                self.assertIn("剩 100%", q_visible)
                self.assertIn("3P 周额度", q_visible)
                self.assertIn("剩 2%", q_visible)
                self.assertNotIn("1970", q_visible)

                await b.update(message("/usage"))
                self.assertIn("Agy 账户额度", tg.visible(tg.counter))
                self.assertIn("剩 94%", tg.visible(tg.counter))

                # 2. /menu 控制台展示紧凑额度行与“账户额度”快捷按钮
                await b.update(message("/menu"))
                menu_card = tg.counter
                menu_visible = tg.visible(menu_card)
                self.assertIn("Gemini 5h 剩 94%", menu_visible)
                self.assertIn("3P 周 剩 2%", menu_visible)
                await b.update(click(tg.button(menu_card, "更多操作"), menu_card))
                self.assertIn("账户额度", str(tg.messages[menu_card]["reply_markup"]))

                # 3. 执行一轮任务：运行卡与完成报告均以多行展示真实 Agy 额度与实时用量
                await b.update(message("查一下额度"))
                live_footer = tg.messages[b.run.card]["rich_message"]["blocks"][-1]["text"]
                live_lines = live_footer.splitlines()
                self.assertTrue(live_lines[0].startswith("用量 "))
                self.assertIn("额度 Gemini 5h 剩 94% · Gemini 周 剩 73%", live_lines)
                self.assertIn("额度 3P 5h 剩 100% · 3P 周 剩 2%", live_lines)
                await until(lambda: b.run is None, 6)
                report_blocks = tg.messages[tg.counter]["rich_message"]["blocks"]
                report_footers = [bl["text"] for bl in report_blocks if bl["type"] == "footer"]
                summary_lines = report_footers[-1].splitlines()
                self.assertTrue(summary_lines[0].startswith("用时 "))
                self.assertIn("额度 Gemini 5h 剩 94% · Gemini 周 剩 73%", summary_lines)
                self.assertIn("额度 3P 5h 剩 100% · 3P 周 剩 2%", summary_lines)
                report_text = tg.visible(tg.counter)
                self.assertIn("Agy 执行完成。", report_text)
                self.assertIn("Gemini 5h 剩 94%", report_text)
                self.assertIn("3P 周 剩 2%", report_text)
            finally:
                await b.shutdown()
                st.db.close()

    async def test_agy_runtime_live_usage_and_multi_turn_accumulation(self):
        """验证真实 Agy 协议流：运行中 usage_update 仅含 used/size 时运行卡实时显示用量与上下文，且多轮累计准确。"""
        live_acp_script = r'''
import json, sys

SID = "agy-live-001"

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

turn = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif method == "session/list":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessions": []}})
    elif method == "session/new":
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": SID,
                "models": {"currentModelId": "gemini-4-neon-high", "availableModels": [{"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"}]},
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": SID, "update": {"sessionUpdate": "usage_update", "used": 0, "size": 1048576}},
        })
    elif method == "session/prompt":
        turn += 1
        prompt_text = ((params.get("prompt") or [{}])[0]).get("text", "")
        if turn == 1:
            # 模拟真实 agy：第一步只发 used/size，再发工具节点，再发第二步 used/size
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": SID, "update": {"sessionUpdate": "usage_update", "used": 10486, "size": 1048576}},
            })
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": SID, "update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "kind": "read", "title": "pyproject.toml"}},
            })
            if "PAUSE_MID_TURN" in prompt_text:
                import time
                time.sleep(1.0)
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": SID, "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "kind": "read", "status": "completed"}},
            })
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": SID, "update": {"sessionUpdate": "usage_update", "used": 10820, "size": 1048576}},
            })
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "第一轮完成"}}},
            })
            emit({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 12807, "outputTokens": 158, "cachedReadTokens": 8341, "cachedWriteTokens": 0, "totalTokens": 21306},
                },
            })
        else:
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": SID, "update": {"sessionUpdate": "usage_update", "used": 10903, "size": 1048576}},
            })
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": SID, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "第二轮完成"}}},
            })
            emit({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 2181, "outputTokens": 13, "cachedReadTokens": 8709, "cachedWriteTokens": 0, "totalTokens": 10903},
                },
            })
    elif method == "session/close":
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
'''
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "demo"
            root.mkdir()
            script = base / "live_acp.py"
            script.write_text(live_acp_script)
            wrapper = base / "agy-live"
            mock_cli(wrapper, script)
            p = Project("demo", root, base / "pi_sessions")
            cfg = Config(
                123,
                "pi",
                base / "state",
                base / "agent",
                {"demo": p},
                backend="agy",
                backends=("agy",),
                agy=str(wrapper),
                agy_home=base / "agy_home",
            )
            st = State(cfg.state)
            tg = FakeTelegram()
            b = Bridge(cfg, st, tg, FakePi, codex_factory=Codex, agy_factory=Agy)
            try:
                # 1. 第一轮运行中应实时刷新 token 用量与上下文占用（不再一直显示“未上报”）
                await b.update(message("PAUSE_MID_TURN 测试实时用量"))
                await until(
                    lambda: b.run is not None
                    and "10.5k tokens" in tg.visible(b.run.card)
                    and "10.5k/1.05M" in tg.visible(b.run.card),
                    4,
                )
                mid_visible = tg.visible(b.run.card)
                self.assertIn("用量 10.5k tokens", mid_visible)
                self.assertIn("上下文 1% (10.5k/1.05M)", mid_visible)

                await until(lambda: b.run is None, 6)
                r1 = tg.visible(tg.counter)
                self.assertIn("第一轮完成", r1)
                self.assertIn("21.3k", r1)

                # 2. /context 应保留最新上下文占用与会话累计 tokens
                await b.update(message("/context"))
                ctx_visible = tg.visible(tg.counter)
                self.assertIn("10,820 / 1,048,576", ctx_visible)
                self.assertIn("21,306", ctx_visible)

                # 3. 第二轮的 per-turn usage 应正确累加，本轮为 10.9k（不会因减基线归零），会话累计为 32.2k
                await b.update(message("第二轮"))
                await until(lambda: b.run is None, 6)
                r2 = tg.visible(tg.counter)
                self.assertIn("第二轮完成", r2)
                self.assertIn("10.9k", r2)
                self.assertIn("32,209", r2)
            finally:
                await b.shutdown()
                st.db.close()


class RealAgyCliSmokeTests(unittest.IsolatedAsyncioTestCase):
    @requires_cli("agy")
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
            with isolated_home(base):
                cli.doctor(cfg)

    @requires_cli("agy")
    async def test_real_agy_acp_initialize_handshake(self):
        import asyncio

        home = self.enterContext(tempfile.TemporaryDirectory())
        proc = await asyncio.create_subprocess_exec(
            "agy",
            "acp",
            "--stdio",
            cwd=home,
            env={"HOME": home, "PATH": os.environ["PATH"]},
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
                                "clientCapabilities": {"elicitation": {"form": {}}},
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
            if proc.returncode is None:
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 4)
            except TimeoutError:
                proc.kill()
                await proc.wait()

    @requires_cli("agy", quota=True)
    def test_real_agy_cli_quota_probe(self):
        res = probe_agy_cli_quota("agy", total_timeout=12.0)
        if not res.get("ok") and res.get("reason") == "auth":
            self.skipTest("Agy CLI 未登录")
        self.assertTrue(res.get("ok"), "Agy 额度探测失败")
        formatted = format_agy_quota_buckets(
            res["quota"],
            plan_tier=res.get("plan_tier", ""),
        )
        self.assertIsNotNone(formatted)
        self.assertTrue(formatted["windows"])
        summary = quota_summary(formatted)
        self.assertIsNotNone(summary)
        self.assertTrue(summary["compact_line"])
        self.assertTrue(summary["rows"])
