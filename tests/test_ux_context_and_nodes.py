"""覆盖进度条优化、常驻重要会话节点、上下文用量展示、/compact 压缩与协议健壮性修复。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from pi_remote.bridge import Bridge, parse_command
from pi_remote.config import Refused
from pi_remote.rich import payload, plain
from pi_remote.rpc import Pi
from pi_remote.sessions import inspect
from pi_remote.state import State
from pi_remote.text import (
    context_summary,
    extract_common_dir,
    progress_bar,
    short_title,
    strip_dir_prefix,
)
from tests.support import FakePi, FakeTelegram, click, config, message, save, until


class ProgressAndFormatting(unittest.TestCase):
    def test_progress_bar_accuracy_and_block_alignment(self):
        self.assertEqual(progress_bar(0, 0), ("", 0))
        self.assertEqual(progress_bar(0, 1, active=True), ("╸─────────", 0))
        self.assertEqual(progress_bar(1, 10), ("━─────────", 10))
        self.assertEqual(progress_bar(9, 10), ("━━━━━━━━━─", 90))
        self.assertEqual(progress_bar(1, 2, active=True), ("━━━━━╸────", 50))
        self.assertEqual(progress_bar(2, 2, active=True), ("━━━━━━━━━━", 100))
        # 非 0 但四舍五入不足 1 格时至少 1 格；未满时最多 9 格
        self.assertEqual(progress_bar(1, 100), ("━─────────", 1))
        self.assertEqual(progress_bar(99, 100), ("━━━━━━━━━─", 99))
        for bar, _ in (
            progress_bar(0, 3, active=True),
            progress_bar(1, 3, active=True),
            progress_bar(3, 3, active=False),
        ):
            self.assertEqual(len(bar), 10)

    def test_short_title_and_common_dir_prefix_helpers(self):
        self.assertEqual(short_title("排查测试并修复", 24), "排查测试并修复")
        long_prompt = "根据 web_file 的 md 文档，你检查一下现在这个项目待完成的工作。我感觉页面打不开"
        cut = short_title(long_prompt, 24)
        self.assertTrue(cut.endswith("…"))
        self.assertLessEqual(len(cut), 24)
        self.assertEqual(cut, "根据 web_file 的 md 文档…")
        self.assertEqual(short_title("a" * 40, 12), "a" * 11 + "…")

        prefix = extract_common_dir(
            [
                "hotcontent-factory/TODO.md",
                "hotcontent-factory/docs/api/workbench.md",
                "hotcontent-factory/app/api/v1/auth.py",
            ]
        )
        self.assertEqual(prefix, "hotcontent-factory/")
        self.assertEqual(
            strip_dir_prefix("hotcontent-factory/TODO.md", prefix), "TODO.md"
        )
        self.assertEqual(
            strip_dir_prefix(
                "cd hotcontent-factory && bash deploy/upgrade-console.sh plan",
                prefix,
                is_cmd=True,
            ),
            "bash deploy/upgrade-console.sh plan",
        )
        self.assertEqual(extract_common_dir(["only-one/a.py"]), "")

    def test_context_summary_normal_high_and_post_compaction(self):
        normal = context_summary({"tokens": 42000, "contextWindow": 200000, "percent": 21.0})
        self.assertEqual(normal["bar"], "━━────────")
        self.assertFalse(normal["high"])
        self.assertIn("21%", normal["compact_line"])
        self.assertIn("42k/200k", normal["compact_line"])

        high = context_summary({"tokens": 170000, "contextWindow": 200000, "percent": 85.0})
        self.assertTrue(high["high"])
        self.assertIn("⚠", high["compact_line"])

        after = context_summary(
            {"tokens": None, "contextWindow": 200000, "percent": None},
            estimated_after=15000,
        )
        self.assertTrue(after["estimated"])
        self.assertIn("~15k/200k", after["compact_line"])

        unknown_after = context_summary(
            {"tokens": None, "contextWindow": 200000, "percent": None}
        )
        self.assertIn("待下轮更新", unknown_after["compact_line"])
        self.assertIsNone(context_summary({"tokens": 100, "contextWindow": 0}))

    def test_parse_command_supports_bot_mention_and_passes_unknown_to_pi(self):
        self.assertEqual(parse_command("/compact 保留表结构", "my_bot"), ("compact", "保留表结构"))
        self.assertEqual(
            parse_command("/compact@my_bot 保留关键决策", "my_bot"),
            ("compact", "保留关键决策"),
        )
        self.assertEqual(parse_command("/menu@other_bot", "my_bot"), (None, ""))
        self.assertEqual(parse_command("/review src/", "my_bot"), (None, ""))
        self.assertEqual(parse_command("/context", "my_bot"), ("context", ""))


class MilestonesAndContextWorkflow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg, self.p = config(Path(self.temp.name).resolve(), True)
        self.st = State(self.cfg.state)
        self.addCleanup(self.st.db.close)
        self.tg = FakeTelegram()
        self.b = Bridge(self.cfg, self.st, self.tg, FakePi)
        self.addAsyncCleanup(self.b.shutdown)

    async def tap(self, mid, label):
        await self.b.update(click(self.tg.button(mid, label), mid))

    async def test_progress_line_separation_and_persistent_milestones_in_report(self):
        await self.b.update(message("排查测试并修复"))
        r = self.b.run
        pi = self.b.pi
        pi.state["model"]["contextWindow"] = 100000
        pi.context_usage = {"tokens": 82000, "contextWindow": 100000, "percent": 82.0}
        # 初始尚未进入第 1 轮时不显示“第 0 轮”
        self.assertIn("准备中", self.b.status(r))
        self.assertNotIn("第 0 轮", self.b.status(r))

        for ev in [
            {"type": "turn_start"},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "demo",
                    "model": "alpha",
                    "content": [
                        {"type": "toolCall", "id": "t1"},
                        {"type": "toolCall", "id": "t2"},
                    ],
                    "usage": {"input": 50000, "output": 1000},
                },
            },
            {
                "type": "tool_execution_start",
                "toolName": "edit",
                "toolCallId": "t1",
                "args": {"path": "pi_remote/bridge.py"},
            },
            {
                "type": "tool_execution_start",
                "toolName": "bash",
                "toolCallId": "t2",
                "args": {"command": "python3 -m unittest"},
            },
            # 畸形 partialResult.details 不应崩溃事件协程
            {
                "type": "tool_execution_update",
                "toolCallId": "t2",
                "partialResult": {"details": None},
            },
            {
                "type": "tool_execution_end",
                "toolName": "edit",
                "toolCallId": "t1",
                "isError": False,
                "durationMs": 320,
            },
        ]:
            pi.events.put_nowait(ev)

        await until(lambda: r.progress == (1, 2) and "python3 -m unittest" in r.phase)
        # 并发工具 t1 结束时，阶段切换到仍在运行的 t2，且细线进度条独立成行
        status_lines = self.b.status(r).splitlines()
        self.assertTrue(any("阶段：执行命令 python3 -m unittest" in x for x in status_lines))
        self.assertTrue(any("本轮工具：━━━━━╸──── 50% (1/2)" in x for x in status_lines))
        # 运行中 message_end 实时推算上下文占用（51k / 100k = 51%）
        self.assertTrue(any("上下文 51% (51k/100k)" in x for x in status_lines))
        # 方案 A 运行卡：单行短标题、footer 元信息、细线 code 进度条、顶部动作与关键动态去重
        await self.b.show_run(r)
        live_blocks = self.tg.messages[r.card]["rich_message"]["blocks"]
        payload(live_blocks)
        live_visible = self.tg.visible(r.card)
        self.assertEqual(live_blocks[0]["type"], "heading")
        self.assertEqual(live_blocks[0]["size"], 4)
        self.assertEqual(live_blocks[1]["type"], "footer")
        self.assertEqual(live_blocks[-1]["type"], "footer")
        live_footer_lines = live_blocks[-1]["text"].splitlines()
        self.assertEqual(len(live_footer_lines), 2)
        self.assertTrue(live_footer_lines[0].startswith("用量 "))
        self.assertIn("上下文 51% (51k/100k)", live_footer_lines[1])
        self.assertIn("最近关键动态", live_visible)
        self.assertIn("✓ 编辑 pi_remote/bridge.py", live_visible)
        self.assertIn("▸ 正在运行 python3 -m unittest", live_visible)
        self.assertIn("━━━━━╸────", str(live_blocks))
        # 运行卡上点击「查看节点」发新消息，在新消息上点「刷新」原地更新而非再发新消息
        await self.tap(r.card, "查看节点")
        nodes_mid = self.tg.counter
        self.assertNotEqual(nodes_mid, r.card)
        msg_count_before = len(self.tg.messages)
        await self.tap(nodes_mid, "刷新")
        self.assertEqual(len(self.tg.messages), msg_count_before)

        # 完成 t2 并收到 Pi 1.1.0 原生自动压缩事件与最终答复
        for ev in [
            {
                "type": "tool_execution_end",
                "toolName": "bash",
                "toolCallId": "t2",
                "isError": True,
                "durationMs": 1400,
            },
            {"type": "compaction_start", "reason": "threshold"},
            {
                "type": "compaction_end",
                "reason": "threshold",
                "aborted": False,
                "result": {"tokensBefore": 82000, "estimatedTokensAfter": 18000},
            },
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "已完成排查并输出修复建议。"}],
                },
            },
            {"type": "agent_settled", "aborted": False},
        ]:
            pi.events.put_nowait(ev)

        await until(lambda: self.b.run is None)
        report_msg = self.tg.messages[self.tg.counter]
        report_blocks = report_msg["rich_message"]["blocks"]
        payload(report_blocks)
        # 保证 blocks[-1] 依然是包含表格的用量详情折叠块，且底部摘要为多行
        self.assertEqual(report_blocks[-1]["blocks"][0]["type"], "table")
        report_footers = [bl["text"] for bl in report_blocks if bl["type"] == "footer"]
        summary_lines = report_footers[-1].splitlines()
        self.assertGreaterEqual(len(summary_lines), 2)
        self.assertTrue(summary_lines[0].startswith("用时 "))
        self.assertTrue(summary_lines[1].startswith("上下文 "))
        report_text = self.tg.visible(self.tg.counter)
        # 临时卡已删，但关键节点永久保留在完成报告中
        self.assertNotIn(r.card, self.tg.messages)
        self.assertIn("重要节点（共 3 步）", report_text)
        self.assertIn("✓ 编辑 pi_remote/bridge.py", report_text)
        self.assertIn("✕ 运行 python3 -m unittest · 1.4s · 失败", report_text)
        self.assertIn("🗜 达到阈值自动压缩完成（82k → ~18k）", report_text)
        # 高上下文占用的显示与引用块压缩提示
        self.assertIn("82%", report_text)
        self.assertIn("/compact", report_text)
        self.assertTrue(any(b["type"] == "blockquote" for b in report_blocks))

    async def test_context_display_and_compact_command_with_custom_instructions(self):
        # 未连接会话时发 /compact 给出清晰拒绝提示，不创建空会话
        with self.assertRaisesRegex(Refused, "尚未连接"):
            await self.b.update(message("/compact"))
        self.assertIsNone(self.b.pi)

        await self.b.ensure()
        self.b.pi.context_usage = {
            "tokens": 84000,
            "contextWindow": 200000,
            "percent": 42.0,
        }
        await self.b.update(message("/menu"))
        menu_mid = self.tg.counter
        menu_text = self.tg.visible(menu_mid)
        self.assertIn("42%", menu_text)
        self.assertIn("84k/200k", menu_text)
        self.assertIn("压缩上下文", str(self.tg.messages[menu_mid]["reply_markup"]))

        # 打开 /context 面板并切换自动压缩
        await self.b.update(message("/context"))
        ctx_mid = self.tg.counter
        ctx_text = self.tg.visible(ctx_mid)
        self.assertIn("84,000 / 200,000", ctx_text)
        self.assertIn("已开启", ctx_text)
        await self.tap(ctx_mid, "关闭自动压缩")
        self.assertFalse(self.b.info["autoCompactionEnabled"])
        self.assertIn("已关闭", self.tg.visible(ctx_mid))

        # 直接发送带保留指令的 /compact
        started = asyncio.Event()
        release = asyncio.Event()
        captured = {}

        async def slow_compact(*, timeout=12, **args):
            captured["timeout"] = timeout
            captured["args"] = args
            started.set()
            await release.wait()
            self.b.pi.context_usage = {
                "tokens": None,
                "contextWindow": 200000,
                "percent": None,
            }
            return {
                "summary": "保留了数据库迁移方案与关键接口契约。",
                "firstKeptEntryId": "u1",
                "tokensBefore": 84000,
                "estimatedTokensAfter": 16800,
            }

        self.b.pi.compact_handler = slow_compact
        await self.b.update(message("/compact 保留数据库迁移方案"))
        await started.wait()
        self.assertTrue(self.b.compacting)
        self.assertGreaterEqual(captured["timeout"], 120)
        self.assertEqual(captured["args"], {"customInstructions": "保留数据库迁移方案"})
        # 压缩期间不锁死 Bridge，且拒绝插队新任务
        with self.assertRaisesRegex(Refused, "压缩中"):
            await self.b.update(message("新任务"))
        # 压缩期间能接收 Pi 的 compaction_start / retry 事件更新进度卡
        self.b.pi.events.put_nowait({"type": "compaction_start", "reason": "manual"})
        await until(lambda: "生成上下文摘要" in self.b.compact_phase)

        compact_card = self.b.compact_card
        release.set()
        await until(lambda: not self.b.compacting and compact_card not in self.tg.messages)
        report_text = self.tg.visible(self.tg.counter)
        self.assertIn("上下文已压缩", report_text)
        self.assertIn("84,000", report_text)
        self.assertIn("~16,800", report_text)
        self.assertIn("约减少 80%", report_text)
        self.assertIn("保留数据库迁移方案", report_text)
        self.assertFalse(self.st.process_cleanup(self.b.scope))

        # 压缩后控制台应展示压缩后估算上下文与近期节点
        await self.b.update(message("/menu"))
        after_menu = self.tg.visible(self.tg.counter)
        self.assertIn("~16.8k/200k", after_menu)
        self.assertIn("手动压缩上下文", after_menu)

    async def test_compact_abort_and_friendly_error_translation(self):
        await self.b.ensure()

        async def fail_small(*, timeout=12, **args):
            raise Refused("Pi：Nothing to compact (session too small)")

        self.b.pi.compact_handler = fail_small
        await self.b.update(message("/compact"))
        await until(lambda: not self.b.compacting)
        self.assertIn("内容较少，暂无需压缩", self.tg.visible(self.tg.counter))

    async def test_prompt_refused_while_pi_alive_does_not_kill_session(self):
        await self.b.ensure()
        pi = self.b.pi
        orig_ask = pi.ask

        async def reject_prompt(kind, *, timeout=12, **args):
            if kind == "prompt":
                raise Refused("Pi：No model selected")
            return await orig_ask(kind, timeout=timeout, **args)

        pi.ask = reject_prompt
        with self.assertRaisesRegex(Refused, "No model selected"):
            await self.b.update(message("测试提示"))
        # Pi 会话仍然存活且未释放，临时过程卡已清理
        self.assertIs(self.b.pi, pi)
        self.assertFalse(pi.dead)
        self.assertIsNone(self.b.run)
        self.assertFalse(self.st.process_cleanup(self.b.scope))

    async def test_sessions_inspect_parses_tool_targets_errors_and_compaction(self):
        path = save(self.p, title="重构排查", text="修复进度条")
        with path.open("a", encoding="utf-8") as out:
            for entry in [
                {
                    "type": "model_change",
                    "id": "m1",
                    "parentId": "n1",
                    "provider": "openai",
                    "modelId": "gpt-5",
                },
                {
                    "type": "message",
                    "id": "a1",
                    "parentId": "m1",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "toolCall",
                                "id": "c1",
                                "name": "edit",
                                "arguments": {"path": "pi_remote/bridge.py"},
                            },
                            {
                                "type": "toolCall",
                                "id": "c2",
                                "name": "bash",
                                "arguments": {"command": "pytest -q"},
                            },
                        ],
                    },
                },
                {
                    "type": "message",
                    "id": "r1",
                    "parentId": "a1",
                    "message": {
                        "role": "toolResult",
                        "toolCallId": "c1",
                        "toolName": "edit",
                        "isError": False,
                    },
                },
                {
                    "type": "message",
                    "id": "r2",
                    "parentId": "r1",
                    "message": {
                        "role": "toolResult",
                        "toolCallId": "c2",
                        "toolName": "bash",
                        "isError": True,
                    },
                },
                {
                    "type": "compaction",
                    "id": "cp1",
                    "parentId": "r2",
                    "tokensBefore": 64000,
                    "summary": "summary",
                },
            ]:
                out.write(json.dumps(entry, ensure_ascii=False) + "\n")
        saved = inspect(self.p, path)
        joined = "\n".join(saved.nodes)
        self.assertIn("模型：切换为 openai / gpt-5", joined)
        self.assertIn("工具：✓ 编辑文件 pi_remote/bridge.py", joined)
        self.assertIn("工具：✗ 执行命令 pytest -q", joined)
        self.assertIn("压缩：上下文压缩（压缩前 64k tokens）", joined)

    async def test_rpc_reader_ignores_non_json_lines_and_keeps_connection_alive(self):
        pi = Pi()
        pi.ready = asyncio.get_running_loop().create_future()

        class FakeStdin:
            def is_closing(self):
                return False

            def close(self):
                pass

        class FakeStdout:
            def __init__(self, lines):
                self._lines = list(lines)

            async def readline(self):
                return self._lines.pop(0) if self._lines else b""

        class FakeProc:
            returncode = None
            stdin = FakeStdin()
            stdout = FakeStdout(
                [
                    b"noisy extension debug log\n",
                    b"\n",
                    json.dumps(
                        {
                            "type": "extension_ui_request",
                            "method": "notify",
                            "message": pi.marker,
                        }
                    ).encode()
                    + b"\n",
                    json.dumps({"type": "compaction_start", "reason": "manual"}).encode()
                    + b"\n",
                ]
            )

        pi.proc = FakeProc()
        await pi._read()
        self.assertTrue(pi.ready.done() and pi.ready.result() is True)
        ev1 = pi.events.get_nowait()
        self.assertEqual(ev1["type"], "compaction_start")

    async def test_long_text_card_is_safely_truncated_under_telegram_limit(self):
        t = FakeTelegram()
        t.simple = True
        mid = await t.card("中" * 5000)
        sent = t.messages[mid]["text"]
        self.assertLessEqual(len(sent.encode("utf-16-le")) // 2, 4096)
        self.assertTrue(sent.endswith("…"))

    async def test_many_steps_prioritize_important_milestones_with_expandable_full_list(self):
        await self.b.update(message("大规模重构"))
        r = self.b.run
        pi = self.b.pi
        pi.events.put_nowait({"type": "turn_start"})
        # 1 个关键编辑 + 12 个只读扫描
        pi.events.put_nowait(
            {
                "type": "tool_execution_start",
                "toolName": "edit",
                "toolCallId": "edit1",
                "args": {"path": "core/app.py"},
            }
        )
        pi.events.put_nowait(
            {
                "type": "tool_execution_end",
                "toolName": "edit",
                "toolCallId": "edit1",
                "isError": False,
                "durationMs": 200,
            }
        )
        for i in range(12):
            cid = f"read_{i}"
            pi.events.put_nowait(
                {
                    "type": "tool_execution_start",
                    "toolName": "read",
                    "toolCallId": cid,
                    "args": {"path": f"file_{i}.py"},
                }
            )
            pi.events.put_nowait(
                {
                    "type": "tool_execution_end",
                    "toolName": "read",
                    "toolCallId": cid,
                    "isError": False,
                }
            )
        pi.events.put_nowait(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "重构完成"}],
                },
            }
        )
        pi.events.put_nowait({"type": "agent_settled", "aborted": False})
        await until(lambda: self.b.run is None)
        report_blocks = self.tg.messages[self.tg.counter]["rich_message"]["blocks"]
        payload(report_blocks)
        report_text = self.tg.visible(self.tg.counter)
        # 即使后面有 12 次 read，最早的关键 edit 仍被常驻展示，并且提供展开全部 13 条的折叠块
        self.assertIn("重要节点（共 13 步）", report_text)
        self.assertIn("编辑文件 core/app.py", report_text)
        self.assertIn("展开全部 13 条执行记录", report_text)
        self.assertEqual(report_blocks[-1]["blocks"][0]["type"], "table")

    async def test_stop_cancels_in_progress_compaction(self):
        await self.b.ensure()
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def blocking_compact(*, timeout=12, **args):
            started.set()
            await cancelled.wait()
            raise Refused("Pi：Compaction cancelled")

        orig_ask = self.b.pi.ask

        async def custom_ask(kind, *, timeout=12, **args):
            if kind == "abort":
                cancelled.set()
                return {}
            return await orig_ask(kind, timeout=timeout, **args)

        self.b.pi.compact_handler = blocking_compact
        self.b.pi.ask = custom_ask
        await self.b.update(message("/compact"))
        await started.wait()
        await self.b.update(message("/stop"))
        await until(lambda: not self.b.compacting)
        self.assertIn("已取消上下文压缩", self.tg.visible(self.tg.counter))

    async def test_plan_a_card_folds_readonly_keeps_failures_merges_edits_and_dedups_active(
        self,
    ):
        long_prompt = (
            "根据 web_file 的 md 文档，你检查一下现在这个项目待完成的工作。"
            "我打开这个页面根本无法使用，为什么直接弹出配置页"
        )
        await self.b.update(message(long_prompt))
        r = self.b.run
        pi = self.b.pi
        pi.state["model"]["contextWindow"] = 1_000_000

        events = [
            {"type": "turn_start"},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "openai",
                    "model": "gpt-5.4",
                    "stopReason": "toolUse",
                    "content": [
                        {
                            "type": "text",
                            "text": "工作台入口已经改好，正在做最终回归并核对台账。",
                        },
                        *({"type": "toolCall", "id": f"c{i}"} for i in range(1, 7)),
                    ],
                    "usage": {"totalTokens": 1_615_350},
                },
            },
            # 2 次相邻极快编辑，共享 hotcontent-factory/ 目录
            {
                "type": "tool_execution_start",
                "toolName": "edit",
                "toolCallId": "c1",
                "args": {"path": "hotcontent-factory/TODO.md"},
            },
            {
                "type": "tool_execution_end",
                "toolName": "edit",
                "toolCallId": "c1",
                "isError": False,
                "durationMs": 20,
            },
            {
                "type": "tool_execution_start",
                "toolName": "edit",
                "toolCallId": "c2",
                "args": {"path": "hotcontent-factory/docs/api/workbench.md"},
            },
            {
                "type": "tool_execution_end",
                "toolName": "edit",
                "toolCallId": "c2",
                "isError": False,
                "durationMs": 30,
            },
            # 1 次耗时 4.1s 的命令
            {
                "type": "tool_execution_start",
                "toolName": "bash",
                "toolCallId": "c3",
                "args": {
                    "command": "cd hotcontent-factory && bash deploy/upgrade-console.sh plan"
                },
            },
            {
                "type": "tool_execution_end",
                "toolName": "bash",
                "toolCallId": "c3",
                "isError": False,
                "durationMs": 4100,
            },
            # 1 次成功的只读（应折叠）+ 1 次失败的只读（必须保留在常驻区）
            {
                "type": "tool_execution_start",
                "toolName": "read",
                "toolCallId": "c4",
                "args": {"path": "hotcontent-factory/frontend/tests/orders.mjs"},
            },
            {
                "type": "tool_execution_end",
                "toolName": "read",
                "toolCallId": "c4",
                "isError": False,
                "durationMs": 10,
            },
            {
                "type": "tool_execution_start",
                "toolName": "read",
                "toolCallId": "c5",
                "args": {"path": "hotcontent-factory/app/api/v1/auth.py"},
            },
            {
                "type": "tool_execution_end",
                "toolName": "read",
                "toolCallId": "c5",
                "isError": True,
                "durationMs": 15,
            },
            # 1 次仍在运行中的命令（应在顶部展示，且不重复出现在最近关键动态）
            {
                "type": "tool_execution_start",
                "toolName": "bash",
                "toolCallId": "c6",
                "args": {
                    "command": "cd hotcontent-factory && export LD_LIBRARY_PATH=/tmp/hcf-con"
                },
            },
        ]
        for ev in events:
            pi.events.put_nowait(ev)

        await until(lambda: r.progress == (5, 6) and "LD_LIBRARY_PATH" in r.phase)
        await self.b.show_run(r)

        blocks = self.tg.messages[r.card]["rich_message"]["blocks"]
        payload(blocks)

        # 单行精简标题
        self.assertEqual(blocks[0]["type"], "heading")
        self.assertTrue(blocks[0]["text"].startswith("🟢 进行中 · 根据 web_file 的 md 文档…"))
        # Pi 进展放入原生 blockquote
        quotes = [b for b in blocks if b["type"] == "blockquote"]
        self.assertEqual(len(quotes), 1)
        self.assertIn("工作台入口已经改好", plain(quotes[0]))
        # 细线进度条 83% (5/6) + 缩写 tokens 1.62M
        non_details_text = "\n".join(plain(b) for b in blocks if b["type"] != "details")
        self.assertIn("━━━━━━━━╸─ 83% (5/6)", non_details_text)
        self.assertIn("1.62M tokens", non_details_text)
        # 公共目录前缀上提，连续编辑合并，慢耗时保留，0.0s 噪音消失
        self.assertIn("最近关键动态 (hotcontent-factory/)", non_details_text)
        self.assertIn("✓ 编辑 TODO.md、docs/api/workbench.md", non_details_text)
        self.assertIn("✓ 运行 bash deploy/upgrade-console.sh plan · 4.1s", non_details_text)
        self.assertNotIn("0.0s", non_details_text)
        # 只读成功被折叠，但只读失败保留在常驻动态；当前运行命令不重复出现
        self.assertNotIn("frontend/tests/orders.mjs", non_details_text)
        self.assertIn("✕ 读取 app/api/v1/auth.py · 失败", non_details_text)
        self.assertEqual(non_details_text.count("LD_LIBRARY_PATH"), 1)
        # 折叠区包含全部 6 条节点
        details_blocks = [b for b in blocks if b["type"] == "details"]
        self.assertEqual(len(details_blocks), 1)
        self.assertIn("查看全部 6 条节点", plain(details_blocks[0]))
        self.assertIn("orders.mjs", plain(details_blocks[0]))


