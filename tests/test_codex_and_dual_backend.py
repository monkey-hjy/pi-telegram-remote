"""覆盖 Codex app-server 协议适配、双引擎配置、会话索引、切换与真实 CLI 握手验证。"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pi_remote import __main__ as cli
from pi_remote.bridge import Bridge
from pi_remote.codex import Codex
from pi_remote.config import Config, Project, Refused, load
from pi_remote.sessions import Catalog, inspect_codex
from pi_remote.state import State
from pi_remote.text import PublicSummaryFilter
from tests.support import (
    FakePi,
    FakeTelegram,
    click,
    isolated_home,
    message,
    mock_cli,
    requires_cli,
    save,
    until,
)

MOCK_CODEX_SERVER = r'''
import json, sys

THREAD_ID = "019a0000-0000-7000-8000-000000000001"
ROLLOUT = sys.argv[1]
CWD = sys.argv[2]

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

model = "gpt-5.4"
effort = "medium"
name = ""
resumed = False

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if "developerInstructions" in params or "baseInstructions" in params:
        emit({"id": rid, "error": {"code": -32602, "message": "Unexpected instruction override"}})
        continue
    if method == "initialized":
        continue
    if method == "initialize":
        emit({"id": rid, "result": {"userAgent": "mock-codex/0.165.0"}})
    elif method == "model/list":
        emit({
            "id": rid,
            "result": {
                "data": [
                    {
                        "id": "gpt-5.4",
                        "model": "gpt-5.4",
                        "displayName": "GPT-5.4",
                        "hidden": False,
                        "isDefault": True,
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low", "description": "low"},
                            {"reasoningEffort": "medium", "description": "medium"},
                            {"reasoningEffort": "high", "description": "high"},
                        ],
                    },
                    {
                        "id": "gpt-5.3-codex",
                        "model": "gpt-5.3-codex",
                        "displayName": "GPT-5.3-Codex",
                        "hidden": False,
                        "isDefault": False,
                        "defaultReasoningEffort": "high",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "high", "description": "high"},
                        ],
                    },
                ],
                "nextCursor": None,
            },
        })
    elif method in ("thread/start", "thread/resume"):
        resumed = (method == "thread/resume")
        tid = params.get("threadId") or THREAD_ID
        emit({
            "id": rid,
            "result": {
                "approvalPolicy": params.get("approvalPolicy", "never"),
                "approvalsReviewer": "user",
                "cwd": CWD,
                "model": model,
                "modelProvider": "openai",
                "reasoningEffort": effort,
                "sandbox": params.get("sandbox", "danger-full-access"),
                "thread": {
                    "id": tid,
                    "cwd": CWD,
                    "path": ROLLOUT,
                    "name": name,
                    "turns": [],
                },
            },
        })
    elif method == "thread/name/set":
        name = params.get("name", "")
        emit({"id": rid, "result": {}})
        emit({"method": "thread/name/updated", "params": {"threadId": THREAD_ID, "threadName": name}})
    elif method == "thread/settings/update":
        if params.get("model"):
            model = params["model"]
        if params.get("effort"):
            effort = params["effort"]
        emit({"id": rid, "result": {}})
    elif method == "turn/start":
        emit({"id": rid, "result": {"turn": {"id": "turn-1", "status": "inProgress"}}})
        emit({"method": "turn/started", "params": {"threadId": THREAD_ID, "turn": {"id": "turn-1", "status": "inProgress"}}})
        # 先发一次服务端审批请求，确认客户端会自动安全应答而不阻塞
        emit({"id": 9001, "method": "item/commandExecution/requestApproval", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "itemId": "cmd-0"}})
    elif rid == 9001:
        # 收到客户端的 decline 应答后继续执行后续事件流
        assert msg["result"]["decision"] == "decline"
        emit({"method": "item/started", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "startedAtMs": 1000, "item": {"type": "reasoning", "id": "r1", "summary": [], "content": []}}})
        emit({"method": "item/reasoning/summaryTextDelta", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "itemId": "r1", "summaryIndex": 0, "delta": "先检查当前文件。\n"}})
        emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "completedAtMs": 1200, "item": {"type": "reasoning", "id": "r1", "summary": ["先检查当前文件。"], "content": ["PRIVATE_THOUGHT"]}}})
        emit({"method": "item/started", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "startedAtMs": 1300, "item": {"type": "commandExecution", "id": "c1", "command": "pytest -q", "cwd": CWD, "status": "inProgress"}}})
        emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "completedAtMs": 1800, "item": {"type": "commandExecution", "id": "c1", "command": "pytest -q", "cwd": CWD, "status": "completed", "exitCode": 0, "durationMs": 500}}})
        emit({"method": "item/started", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "startedAtMs": 1900, "item": {"type": "fileChange", "id": "f1", "changes": [{"path": "app.py", "kind": "update"}], "status": "inProgress"}}})
        emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "completedAtMs": 2000, "item": {"type": "fileChange", "id": "f1", "changes": [{"path": "app.py", "kind": "update"}], "status": "completed"}}})
        emit({"method": "item/agentMessage/delta", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "itemId": "m1", "delta": "已完成"}})
        emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "completedAtMs": 2100, "item": {"type": "agentMessage", "id": "m1", "phase": "final_answer", "text": "已完成检查，全部通过。"}}})
        emit({"method": "thread/tokenUsage/updated", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "tokenUsage": {"modelContextWindow": 200000, "last": {"inputTokens": 4000, "cachedInputTokens": 1000, "outputTokens": 200, "reasoningOutputTokens": 50, "totalTokens": 5250}, "total": {"inputTokens": 14000, "cachedInputTokens": 2000, "outputTokens": 600, "reasoningOutputTokens": 150, "totalTokens": 16600}}}})
        emit({"method": "turn/completed", "params": {"threadId": THREAD_ID, "turn": {"id": "turn-1", "status": "completed", "items": []}}})
    elif method == "turn/steer":
        emit({"id": rid, "result": {"turnId": "turn-1"}})
    elif method == "turn/interrupt":
        emit({"id": rid, "result": {}})
        emit({"method": "turn/completed", "params": {"threadId": THREAD_ID, "turn": {"id": "turn-1", "status": "interrupted", "items": []}}})
    elif method == "thread/compact/start":
        emit({"id": rid, "result": {}})
        emit({"method": "item/started", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "startedAtMs": 2200, "item": {"type": "contextCompaction", "id": "cmp1"}}})
        emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "completedAtMs": 2400, "item": {"type": "contextCompaction", "id": "cmp1"}}})
        emit({"method": "thread/compacted", "params": {"threadId": THREAD_ID, "turnId": "turn-1"}})
    elif method == "thread/read":
        emit({"id": rid, "result": {"thread": {"id": THREAD_ID, "cwd": CWD, "path": ROLLOUT, "name": name, "turns": [{"id": "turn-1", "status": "completed", "items": [{"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "检查"}]}, {"type": "agentMessage", "id": "m1", "phase": "final_answer", "text": "已完成检查，全部通过。"}]}]}}})
    elif method == "account/rateLimits/read":
        emit({
            "id": rid,
            "result": {
                "ordinaryUsageAllowed": True,
                "rateLimits": {
                    "limitId": "codex",
                    "planType": "pro",
                    "primary": {"usedPercent": 15, "windowDurationMins": 300, "resetsAt": 1900003600},
                    "secondary": {"usedPercent": 28, "windowDurationMins": 10080, "resetsAt": 1900500000},
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "$12.50"},
                },
                "rateLimitsByLimitId": {
                    "codex": {
                        "limitId": "codex",
                        "planType": "pro",
                        "primary": {"usedPercent": 15, "windowDurationMins": 300, "resetsAt": 1900003600},
                        "secondary": {"usedPercent": 28, "windowDurationMins": 10080, "resetsAt": 1900500000},
                        "credits": {"hasCredits": True, "unlimited": False, "balance": "$12.50"},
                    }
                },
            },
        })
    elif method == "thread/unsubscribe":
        emit({"id": rid, "result": {"status": "unsubscribed"}})
'''


def _write_codex_rollout(codex_home: Path, project: Project, sid: str, title: str, last_msg: str):
    day_dir = codex_home / "sessions" / "2026" / "12" / "01"
    day_dir.mkdir(parents=True, exist_ok=True)
    path = day_dir / f"rollout-2026-12-01T10-00-00-{sid}.jsonl"
    lines = [
        {"type": "session_meta", "payload": {"id": sid, "cwd": str(project.root)}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "帮我看下测试"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": last_msg}},
    ]
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
    db = sqlite3.connect(codex_home / "state_5.sqlite")
    db.execute(
        "CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, name TEXT, title TEXT, first_user_message TEXT, archived INTEGER DEFAULT 0)"
    )
    db.execute(
        "INSERT OR REPLACE INTO threads(id, name, title, first_user_message, archived) VALUES (?,?,?,?,0)",
        (sid, title, title, "帮我看下测试"),
    )
    db.commit()
    db.close()
    return path


class CodexUnitTests(unittest.TestCase):
    def test_public_summary_filter_sentence_boundary_and_throttle(self):
        f = PublicSummaryFilter(interval_ms=1250)
        # 首段超过间隔但没有句子边界时不输出（避免泄露出半截凭据）
        self.assertIsNone(f.accept_delta("r1:0", "正在读取 token=sk-abc", now_ms=2000))
        self.assertEqual(
            f.accept_delta("r1:0", "。\n下一步继续检查", now_ms=2100),
            "正在读取 token=sk-abc。\n",
        )
        # 间隔内不重复发布
        self.assertIsNone(f.accept_delta("r1:0", "完成！", now_ms=2500))

    def test_dual_backend_config_loading_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            proj = base / "repo"
            proj.mkdir()
            cfg_path = base / "dual.toml"
            cfg_path.write_text(
                f"""
allowed_user_ids = [101]
backend = "codex"
backends = ["pi", "codex"]
state_dir = "{base / 'state'}"
agent_dir = "{base / 'pi_agent'}"

[codex]
bin = "codex"
home = "{base / 'codex_home'}"
approval_policy = "never"
sandbox = "workspace-write"
extra_args = ["--profile", "fast"]

[[projects]]
name = "repo"
path = "{proj}"
backend = "codex"
"""
            )
            cfg = load(cfg_path)
            self.assertEqual(cfg.backend, "codex")
            self.assertEqual(cfg.backends, ("pi", "codex"))
            self.assertEqual(cfg.codex_home, (base / "codex_home").resolve())
            self.assertEqual(cfg.codex_sandbox, "workspace-write")
            self.assertEqual(cfg.codex_extra_args, ("--profile", "fast"))
            self.assertEqual(cfg.projects["repo"].backend, "codex")

            bad = base / "bad.toml"
            bad.write_text(
                f'allowed_user_ids=[101]\nbackend="unknown"\n[[projects]]\nname="repo"\npath="{proj}"\n'
            )
            with self.assertRaises(Refused):
                load(bad)

    def test_dual_catalog_lists_pi_and_codex_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "demo"
            root.mkdir()
            codex_home = base / "codex_home"
            p = Project("demo", root, base / "pi_sessions")
            cfg = Config(
                123,
                "pi",
                base / "state",
                base / "agent",
                {"demo": p},
                backend="pi",
                backends=("pi", "codex"),
                codex="codex",
                codex_home=codex_home,
            )
            pi_file = save(p, sid="pi-1", title="Pi 历史")
            codex_file = _write_codex_rollout(
                codex_home, p, "codex-1", "Codex 历史", "已修复单测"
            )
            # 归档线程不应出现在结果中
            archived_file = _write_codex_rollout(
                codex_home, p, "codex-arch", "已归档", "忽略"
            )
            db = sqlite3.connect(codex_home / "state_5.sqlite")
            db.execute("UPDATE threads SET archived=1 WHERE id='codex-arch'")
            db.commit()
            db.close()

            cat = Catalog()
            items = cat.list([p], cfg=cfg)
            self.assertEqual({(s.backend, s.sid) for s in items}, {("pi", "pi-1"), ("codex", "codex-1")})
            self.assertEqual(len(cat.list([p], "Codex", cfg=cfg)), 1)
            inspected = inspect_codex(p, codex_file, codex_home)
            self.assertEqual(inspected.title, "Codex 历史")
            self.assertEqual(inspected.last, "已修复单测")
            self.assertTrue(pi_file.exists())
            self.assertTrue(archived_file.exists())


class CodexProtocolAndBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "demo"
        self.root.mkdir()
        self.codex_home = self.base / "codex_home"
        self.codex_home.mkdir()
        self.rollout = _write_codex_rollout(
            self.codex_home,
            Project("demo", self.root, self.base / "pi_sessions"),
            "019a0000-0000-7000-8000-000000000001",
            "旧 Codex 会话",
            "上次答复",
        )
        self.mock_script = self.base / "mock_codex.py"
        self.mock_script.write_text(MOCK_CODEX_SERVER)
        self.wrapper = self.base / "codex-bin"
        mock_cli(self.wrapper, self.mock_script, self.rollout, self.root)
        self.p = Project("demo", self.root, self.base / "pi_sessions")
        self.cfg = Config(
            123,
            "pi",
            self.base / "state",
            self.base / "agent",
            {"demo": self.p},
            backend="codex",
            backends=("pi", "codex"),
            codex=str(self.wrapper),
            codex_home=self.codex_home,
        )
        self.st = State(self.cfg.state)
        self.addCleanup(self.st.db.close)
        self.tg = FakeTelegram()
        self.b = Bridge(self.cfg, self.st, self.tg, FakePi, codex_factory=Codex)
        self.addAsyncCleanup(self.b.shutdown)

    async def tap(self, mid, label):
        await self.b.update(click(self.tg.button(mid, label), mid))

    async def test_unsupported_identity_handshake_stops_before_starting_a_thread(self):
        self.mock_script.write_text(MOCK_CODEX_SERVER.replace(
            "mock-codex/0.165.0", "codex-backend/0.164.0 (codex-backend; )"
        ))
        backend = Codex()
        with (
            self.st.lease(self.root) as lease,
            self.assertRaisesRegex(Refused, "保留原生客户端标识"),
        ):
            await backend.start(self.cfg, self.p, "ignored", None, lease)
        self.assertEqual(backend.thread_id, "")
        self.assertIsNotNone(backend.proc.returncode)

    async def test_model_menu_refreshes_and_preserves_codex_order_after_recents(self):
        await self.b.ensure()
        self.st.set("recent", [["", "gpt-5.4"]])
        pages = [
            {"data": [{"model": "gpt-6.3-astra"}, {"model": "hidden", "hidden": True}],
             "nextCursor": "next"},
            {"data": [{"model": "gpt-5.4"}, {"model": "gpt-6.2-sol"}]},
            {"data": [{"model": "gpt-new"}]},
            {"data": []},
        ]
        with patch.object(self.b.backend, "rpc", AsyncMock(side_effect=pages)) as rpc:
            await self.b.models()
            card = self.tg.counter
            rows = self.tg.messages[card]["reply_markup"]["inline_keyboard"]
            self.assertEqual(
                [row[0]["text"].removeprefix("✓ ") for row in rows[:-1]],
                ["gpt-5.4", "gpt-6.3-astra", "gpt-6.2-sol"],
            )
            self.assertEqual(rpc.await_args.args[1]["cursor"], "next")
            await self.tap(card, "刷新")
            self.assertTrue(self.tg.button(card, "gpt-new"))
            await self.tap(card, "刷新")
            self.assertIn("未返回可用模型", self.tg.visible(card))
            self.assertEqual(self.b.backend.models_cache, {})

    async def test_codex_full_turn_models_compact_and_switch_to_pi(self):
        # 1. 打开控制台，验证 Codex 标签与引擎切换按钮
        await self.b.update(message("/menu"))
        card = self.tg.counter
        self.assertIn("Codex 控制台", self.tg.visible(card))
        self.assertIn("直接执行（Codex 原生权限）", self.tg.visible(card))

        # 2. 模型与推理强度切换
        await self.tap(card, "模型")
        await self.tap(card, "gpt-5.3-codex")
        self.assertEqual(self.b.info["model"]["id"], "gpt-5.3-codex")
        await self.tap(card, "推理")
        await self.tap(card, "high")
        self.assertEqual(self.b.info["thinkingLevel"], "high")

        # 3. 发起任务，验证运行卡和结束报告均显示 5h/周余额与 Credits 余额
        await self.b.update(message("请帮我检查"))
        running_card = self.b.run.card
        running_visible = self.tg.visible(running_card)
        self.assertIn("5h 剩 85% · 周 剩 72% · 余额 $12.50", running_visible)
        await until(lambda: self.b.run is None, 6)
        report_text = self.tg.visible(self.tg.counter)
        self.assertIn("已完成检查，全部通过。", report_text)
        self.assertNotIn("PRIVATE_THOUGHT", report_text)
        self.assertIn("16.6k", report_text)
        self.assertIn("3% (5.2k/200k)", report_text)
        self.assertIn("5h 剩 85% · 周 剩 72% · 余额 $12.50", report_text)
        self.assertIn("5h 额度", report_text)
        self.assertIn("周额度", report_text)

        # 4. 上下文视图与 /quota 额度视图：展示 5h 剩 85%、周 剩 72%、Credits 余额
        await self.b.update(message("/context"))
        ctx_card = self.tg.counter
        self.assertNotIn("toggle_auto_compact", str(self.tg.messages[ctx_card]["reply_markup"]))
        ctx_visible = self.tg.visible(ctx_card)
        self.assertIn("5h 额度", ctx_visible)
        self.assertIn("剩 85%", ctx_visible)
        self.assertIn("周额度", ctx_visible)
        self.assertIn("剩 72%", ctx_visible)
        self.assertIn("$12.50", ctx_visible)

        await self.b.update(message("/quota"))
        quota_visible = self.tg.visible(self.tg.counter)
        self.assertIn("Codex 账户额度", quota_visible)
        self.assertIn("套餐 pro", quota_visible)
        self.assertIn("剩 85%", quota_visible)
        self.assertIn("剩 72%", quota_visible)

        # 控制台摘要同步显示额度
        await self.b.update(message("/menu"))
        self.assertIn("5h 剩 85% · 周 剩 72% · 余额 $12.50", self.tg.visible(self.tg.counter))

        await self.b.update(message("/compact"))
        await until(lambda: not self.b.compacting, 6)
        self.assertIn("压缩", self.tg.visible(self.tg.counter))

        # 5. 获取最近答复 (/last)
        await self.b.update(message("/menu"))
        await self.tap(self.tg.counter, "更多操作")
        await self.tap(self.tg.counter, "最近答复")
        self.assertIn("已完成检查，全部通过。", self.tg.visible(self.tg.counter))

        # 6. 切换回 Pi 引擎并执行任务
        await self.b.update(message("/backend pi"))
        self.assertEqual(self.b._active_backend_name(), "pi")
        self.assertIn("Pi 控制台", self.tg.visible(self.tg.counter))
        with self.assertRaises(Refused):
            await self.b.update(message("/quota"))
        await self.b.update(message("Pi 任务"))
        self.assertIsInstance(self.b.pi, FakePi)
        self.b.pi.events.put_nowait({"type": "agent_settled", "aborted": False})
        await until(lambda: self.b.run is None, 4)

    async def test_codex_quota_sparse_notification_merge(self):
        await self.b.update(message("/quota"))
        codex = self.b.backend
        codex._handle_notification(
            "account/rateLimits/updated",
            {
                "rateLimits": {
                    "limitId": "codex",
                    "primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 1900003600},
                }
            },
        )
        quota = await codex.get_account_quota(refresh=False)
        self.assertEqual(quota["windows"][0]["remainingPercent"], 60)
        self.assertEqual(quota["windows"][1]["remainingPercent"], 72)

    async def test_dual_history_resumes_codex_session_and_releases(self):
        saved_codex = inspect_codex(self.p, self.rollout, self.codex_home)
        self.st.grant(saved_codex)
        # 即使当前默认切到了 Pi，从历史任务打开 Codex 记录仍会自动切回 Codex
        await self.b.update(message("/backend pi"))
        await self.b.update(message("继续：旧 Codex"))
        card = self.tg.counter
        self.assertIn("[Codex]", self.tg.visible(card))
        await self.tap(card, "旧 Codex")
        await self.tap(card, "继续此任务")
        self.assertEqual(self.b._active_backend_name(), "codex")
        self.assertEqual(self.b.sid, saved_codex.sid)
        await self.b.update(message("/release"))
        self.assertTrue(self.st.released(inspect_codex(self.p, self.rollout, self.codex_home)))


class RealCodexAppServerHandshakeTests(unittest.IsolatedAsyncioTestCase):
    @requires_cli("codex")
    async def test_real_codex_app_server_initialize_and_thread_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            codex_home = base / "codex_home"
            codex_home.mkdir()
            p = Project("repo", root, base / "pi_sessions")
            cfg = Config(
                123,
                "pi",
                base / "state",
                base / "agent",
                {"repo": p},
                backend="codex",
                backends=("codex",),
                codex="codex",
                codex_home=codex_home,
            )
            st = State(cfg.state)
            self.addCleanup(st.db.close)
            backend = Codex()
            with isolated_home(base), st.lease(root) as lease:
                info = await backend.start(cfg, p, "ignored", None, lease)
                try:
                    self.assertEqual(info["backend"], "codex")
                    self.assertTrue(info["sessionId"])
                    models = await backend.get_available_models()
                    self.assertTrue(models)
                    levels = await backend.get_available_thinking_levels()
                    self.assertTrue(levels)
                    await backend.set_session_name("真实握手验证")
                    state = await backend.get_state()
                    self.assertEqual(state["sessionName"], "真实握手验证")
                    msgs = await backend.get_messages()
                    self.assertEqual(msgs, [])
                finally:
                    await backend.close()

    @requires_cli("codex")
    def test_doctor_supports_codex_only_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            cfg_file = base / "codex_only.toml"
            cfg_file.write_text(
                f"""
allowed_user_ids = [101]
backend = "codex"
backends = ["codex"]
state_dir = "{base / 'state'}"

[codex]
home = "{base / 'codex_home'}"

[[projects]]
name = "repo"
path = "{root}"
"""
            )
            cfg = load(cfg_file)
            with isolated_home(base):
                cli.doctor(cfg)
