import asyncio
import logging
import secrets
import time
import uuid
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from . import presentation
from .config import Refused
from .rich import payload
from .rpc import Pi
from .sessions import Catalog, inspect
from .telegram import TelegramError
from .text import (
    TOOL_LABELS,
    brief,
    clean,
    compact_tokens,
    context_summary,
    format_duration_ms,
    progress_bar,
    public_texts,
    short_title,
    tool_desc,
    tool_label,
    tool_short_label,
    tool_target,
    visible_content,
)
from .ui import Button as B
from .ui import Panels, paginate

log = logging.getLogger(__name__)

# 只读探测类工具默认重要度较低（执行失败时会自动提升为重要节点）
READONLY_TOOLS = {"read", "grep", "find", "ls", "tool_search"}
BRIDGE_COMMANDS = {
    "start",
    "menu",
    "cancel",
    "richcheck",
    "permissions",
    "grant",
    "stop",
    "release",
    "new",
    "history",
    "context",
    "compact",
    "nodes",
}
COMPACT_REASON_LABELS = {
    "manual": "手动压缩",
    "threshold": "达到阈值自动压缩",
    "overflow": "上下文溢出自动压缩",
}


def stamp(t):
    return time.strftime("%m-%d %H:%M", time.localtime(t))


def duration(s):
    s = max(0, int(s))
    return f"{s // 60:02d}:{s % 60:02d}"


def model_key(m):
    return (m.get("provider", ""), m.get("id", "")) if isinstance(m, dict) else ("", "")


def model_label(m):
    return " / ".join(filter(None, m)) or "未选择"


def parse_command(text, bot_username=""):
    """解析已知桥接斜杠命令（兼容 /cmd@botname 参数），未知命令返回 (None, '') 以透传给 Pi。"""
    if not text.startswith("/"):
        return None, ""
    head, _, rest = text.partition(" ")
    cmd_part = head[1:]
    if not cmd_part:
        return None, ""
    if "@" in cmd_part:
        name, target = cmd_part.split("@", 1)
        if bot_username and target.casefold() != bot_username.casefold():
            return None, ""
    else:
        name = cmd_part
    name = name.casefold()
    if name not in BRIDGE_COMMANDS:
        return None, ""
    return name, rest.strip()


def friendly_compact_error(msg):
    low = msg.lower()
    if "nothing to compact" in low:
        return "当前会话内容较少，暂无需压缩。"
    if "already compacted" in low:
        return "上下文已处于最新压缩状态，暂无需再次压缩。"
    if "cancelled" in low or "canceled" in low or "aborted" in low:
        return "已取消上下文压缩。"
    if "no model selected" in low:
        return "尚未选择模型，请先在控制台选择可用模型后再压缩上下文。"
    return f"上下文压缩未完成：{msg}"


@dataclass
class Run:
    id: str
    title: str
    card: int = 0
    start: float = field(default_factory=time.monotonic)
    turns: int = 0
    phase: str = "已提交，等待 Pi"
    answer: str = ""
    error: str = ""
    draft: str = ""
    last_draft: str = ""
    preview: bool = False
    stopping: bool = False
    usage: dict = field(default_factory=dict)
    nodes: deque = field(default_factory=lambda: deque(maxlen=60))
    milestones: list = field(default_factory=list)
    milestone_index: dict = field(default_factory=dict)
    progress: tuple | None = None
    progress_label: str = "工具进度"
    sub_progress: tuple | None = None
    expected_tools: set = field(default_factory=set)
    done_tools: set = field(default_factory=set)
    active_tools: dict = field(default_factory=dict)
    active_tool_meta: dict = field(default_factory=dict)
    tool_info: dict = field(default_factory=dict)
    tool_meta: dict = field(default_factory=dict)
    model: str = ""
    public_summary: str = ""
    public_update: str = ""
    summary_rendered: float = 0.0
    last_rendered: float = 0.0
    dirty: bool = False
    context_usage: dict | None = None

    def add_milestone(
        self,
        display,
        *,
        key=None,
        important=True,
        readonly=False,
        status="info",
        tool="",
        action="",
        target="",
        duration_ms=None,
    ):
        """记录或原地更新一条结构化执行节点，供卡片按重要度与只读策略智能排版。"""
        entry = {
            "key": key,
            "important": important,
            "readonly": readonly,
            "status": status,
            "tool": tool,
            "action": action,
            "target": target,
            "duration_ms": duration_ms,
            "display": display,
        }
        if key and key in self.milestone_index:
            idx = self.milestone_index[key]
            if 0 <= idx < len(self.milestones):
                # 一旦被标为高重要度（如出错），保留高重要度标记
                entry["important"] = important or self.milestones[idx]["important"]
                self.milestones[idx] = entry
                return
        if len(self.milestones) >= 120:
            self.milestones.pop(0)
            self.milestone_index = {
                k: v - 1 for k, v in self.milestone_index.items() if v > 0
            }
        self.milestones.append(entry)
        if key:
            self.milestone_index[key] = len(self.milestones) - 1


class Bridge:
    def __init__(self, cfg, state, tg, pi_factory=Pi):
        self.cfg = cfg
        self.db = state
        self.tg = tg
        self.ui = Panels(tg)
        self.make_pi = pi_factory
        self.project = cfg.projects.get(state.get("project")) or next(
            iter(cfg.projects.values())
        )
        self.catalog = Catalog()
        self.epoch = 0
        self.pi = None
        self.sid = None
        self.info = {}
        self.stats = {}
        self.compacted_estimate = None
        self.recent_nodes = []
        self.file = None
        self.lease = None
        self.pump = None
        self.timer = None
        self.lock = asyncio.Lock()
        self.run = None
        self.compacting = False
        self.compact_id = ""
        self.compact_card = 0
        self.compact_start = 0.0
        self.compact_phase = ""
        self.compact_instructions = ""
        self.compact_task = None
        self.input = None
        self.queue = deque()
        self.deferred = {}
        self.simple = state.get("simple", False)
        self.tg.simple = self.simple
        self.bot_id = self.tg.bot_id
        self.bot_username = ""
        self.active_chat = self.cfg.owner
        self.scope = (self.bot_id, self.active_chat)
        self.next_cleanup = 0.0

    async def panel(self, text, rows=(), mid=None, *, blocks=None):
        return await self.ui.show(self.epoch, text, rows, mid, blocks=blocks)

    async def refresh_stats(self):
        if not self.pi or self.pi.dead:
            return
        with suppress(Refused, OSError):
            stats = await self.pi.ask("get_session_stats")
            if isinstance(stats, dict):
                self.stats = stats
                cu = stats.get("contextUsage")
                if isinstance(cu, dict) and type(cu.get("tokens")) is int:
                    self.compacted_estimate = None

    def current_context(self, run=None):
        usage = None
        if run and isinstance(run.context_usage, dict):
            usage = run.context_usage
        elif isinstance(self.stats, dict):
            usage = self.stats.get("contextUsage")
        return context_summary(usage, estimated_after=self.compacted_estimate)

    def _session_nodes(self, limit=18, *, key_only=False):
        if self.run:
            if self.run.milestones:
                source = (
                    presentation.select_key_milestones(
                        self.run.milestones, limit=limit
                    )
                    if key_only
                    else self.run.milestones[-limit:]
                )
                return [m["display"] for m in source]
            return list(self.run.nodes)[-limit:]
        if self.file and self.file.exists():
            with suppress(Refused, OSError, ValueError):
                saved = inspect(self.project, self.file)
                if saved.nodes:
                    return list(saved.nodes)[-limit:]
        return list(self.recent_nodes)[-limit:]

    async def release(self, clean_exit=True):
        if self.run:
            raise Refused("请先停止当前任务，等 Pi 确认后再释放或切换。")
        if self.compacting:
            raise Refused("正在压缩上下文，请等待完成或先取消压缩后再释放。")
        if self.pump and self.pump != asyncio.current_task():
            self.pump.cancel()
            with suppress(asyncio.CancelledError):
                await self.pump
        self.pump = None
        try:
            if self.pi:
                safe = clean_exit and not self.pi.dead
                closed = await self.pi.close()
                if clean_exit and not (safe and closed):
                    raise Refused("Pi 未确认正常退出，未自动交接；请先核实历史。")
                if safe and closed and self.file and self.file.exists():
                    item = inspect(self.project, self.file)
                    if item.sid == self.sid:
                        self.db.grant(item)
        finally:
            if self.lease:
                self.lease.close()
            self.pi = self.lease = self.file = self.sid = None
            self.info = {}
            self.stats = {}
            self.compacted_estimate = None
            self.recent_nodes = []
            self.epoch += 1
            self.input = None
            self.deferred.clear()
            self.queue.clear()
            self.ui.keys.clear()

    async def connect(self, project, item=None):
        if (
            item
            and self.pi
            and not self.pi.dead
            and self.sid == item.sid
            and self.file == item.file
        ):
            return
        if self.run:
            raise Refused("运行中的任务不允许切换；可以只读查看历史。")
        if self.compacting:
            raise Refused("上下文正在压缩中，暂不允许切换会话。")
        if item:
            current = inspect(project, item.file)
            if (current.sid, current.signature) != (item.sid, item.signature):
                raise Refused("会话已经变化，请重新预览。")
            if not self.db.released(item):
                raise Refused(
                    "尚未确认电脑已释放这段会话。请在电脑退出后执行 handoff，再点刷新。"
                )
        await self.release()
        lease = self.db.lease(project.root)
        pi = self.make_pi()
        sid = item.sid if item else str(uuid.uuid4())
        try:
            if item:
                current = inspect(project, item.file)
                if (current.sid, current.signature) != (item.sid, item.signature):
                    raise Refused("接手前会话已改变，请重新预览。")
                self.db.claim(current)
            data = await pi.start(
                self.cfg, project, sid, item.file if item else None, lease
            )
        except BaseException:
            lease.close()
            raise
        self.pi = pi
        self.lease = lease
        self.sid = sid
        self.project = project
        self.info = data
        self.stats = {}
        self.compacted_estimate = None
        self.recent_nodes = list(item.nodes[-8:]) if item else []
        self.file = Path(data["sessionFile"])
        self.db.set("project", project.name)
        await self.refresh_stats()
        self.pump = asyncio.create_task(self.events(pi))

    async def ensure(self):
        if self.pi and self.pi.dead:
            raise Refused("Pi RPC 已断开，请先释放会话并核实状态。")
        if not self.pi:
            await self.connect(self.project)

    async def home(self, mid=None, note=""):
        if self.pi and not self.pi.dead and not self.run and not self.compacting:
            with suppress(Refused, OSError):
                self.info = await self.pi.ask("get_state")
            await self.refresh_stats()
        model = model_label(model_key(self.info.get("model")))
        name = brief(self.info.get("sessionName") or "新任务", 64)
        run_state = (
            "压缩上下文中"
            if self.compacting
            else (self.run.phase if self.run else "空闲")
        )
        ctx = self.current_context(self.run)
        auto_compact = self.info.get("autoCompactionEnabled")
        recent = self._session_nodes(4, key_only=True)
        text = (
            f"Pi 控制台 · {self.project.name}\n"
            f"{short_title(name, 26)} · {run_state}\n"
            f"模型：{model}\n"
            f"推理：{self.info.get('thinkingLevel', '—')} · 直接执行（Pi 原生权限）"
        )
        if ctx:
            text += f"\n上下文：{ctx['bar']} {ctx['compact_line']}"
        else:
            text += "\n上下文：未连接或暂无用量"
        if recent:
            text += "\n\n最近关键节点：\n" + "\n".join(recent)
        if self.deferred:
            text += "\n有设置将在下个任务生效。"
        if note:
            text += "\n\n" + note
        blocks = presentation.home_blocks(
            project=self.project.name,
            name=name,
            run_state=run_state,
            model=model,
            thinking=self.info.get("thinkingLevel", "—"),
            ctx=ctx,
            auto_compact=auto_compact,
            deferred=bool(self.deferred),
            recent_nodes=recent,
            note=note,
        )
        return await self.panel(
            text,
            [
                [B("模型", "models"), B("推理强度", "levels")],
                [B("上下文用量", "context"), B("压缩上下文", "compact")],
                [B("历史任务", "history"), B("会话节点", "nodes")],
                [B("新建任务", "projects"), B("任务改名", "rename")],
                [B("最近答复", "last"), B("释放给电脑", "release")],
                [B("切换为富消息" if self.simple else "切换为简洁模式", "simple")],
            ],
            mid,
            blocks=blocks,
        )

    async def context_view(self, mid=None, note=""):
        if self.pi and not self.pi.dead:
            if not self.run and not self.compacting:
                with suppress(Refused, OSError):
                    self.info = await self.pi.ask("get_state")
            await self.refresh_stats()
        model = model_label(model_key(self.info.get("model")))
        name = brief(self.info.get("sessionName") or "新任务", 64)
        ctx = self.current_context(self.run)
        auto_compact = self.info.get("autoCompactionEnabled")
        session_tokens = (
            self.stats.get("tokens")
            if isinstance(self.stats, dict) and isinstance(self.stats.get("tokens"), dict)
            else {}
        )
        msg_count = (
            self.stats.get("totalMessages")
            if isinstance(self.stats, dict)
            and type(self.stats.get("totalMessages")) is int
            else self.info.get("messageCount")
        )
        auto_label = (
            "已开启"
            if auto_compact is True
            else "已关闭"
            if auto_compact is False
            else "未知"
        )
        lines = [
            f"上下文用量 · {self.project.name}",
            f"{short_title(name, 26)} · 模型：{model}",
            (
                f"当前占用：{ctx['bar']} {ctx['detail_line']}"
                if ctx
                else "当前占用：未上报（请先连接并开始对话）"
            ),
            f"自动压缩：{auto_label} · 会话累计 tokens：{presentation.count(session_tokens, 'total')}",
            "发送 /compact 或 /compact <保留重点> 可立即压缩上下文。",
        ]
        if note:
            lines.append(note)
        blocks = presentation.context_panel_blocks(
            project=self.project.name,
            name=name,
            model=model,
            ctx=ctx,
            auto_compact=auto_compact,
            session_tokens=session_tokens,
            message_count=msg_count if type(msg_count) is int else None,
            note=note,
        )
        rows = [[B("立即压缩上下文", "compact", style="primary"), B("刷新", "context")]]
        if self.pi and not self.pi.dead and isinstance(auto_compact, bool):
            rows.append(
                [
                    B(
                        "关闭自动压缩" if auto_compact else "开启自动压缩",
                        "toggle_auto_compact",
                        not auto_compact,
                    )
                ]
            )
        rows.append([B("控制台", "home")])
        return await self.panel("\n".join(lines), rows, mid, blocks=blocks)

    async def show_compact_card(self):
        elapsed = duration(time.monotonic() - self.compact_start)
        ctx = self.current_context()
        lines = [
            "🗜 正在压缩上下文",
            f"项目：{self.project.name}",
            f"阶段：{self.compact_phase or '正在整理会话并生成摘要'}",
            f"耗时：{elapsed}",
        ]
        if ctx:
            lines.append(f"当前上下文：{ctx['bar']} {ctx['compact_line']}")
        if self.compact_instructions:
            lines.append(f"保留重点：{brief(self.compact_instructions, 80)}")
        blocks = presentation.compact_card_blocks(
            project=self.project.name,
            phase=self.compact_phase or "正在整理会话并生成摘要",
            elapsed=elapsed,
            ctx=ctx,
            instructions=brief(self.compact_instructions, 80)
            if self.compact_instructions
            else "",
        )
        return await self.ui.show(
            self.epoch,
            "\n".join(lines),
            [[B("取消压缩", "abort_compact", style="danger")]],
            self.compact_card or None,
            blocks=blocks,
        )

    async def start_compact(self, instructions=""):
        if self.run:
            raise Refused("当前有任务运行中，请先等待完成或发送 /stop 后再压缩上下文。")
        if self.compacting:
            raise Refused("上下文正在压缩中，请稍候。")
        if not self.pi:
            raise Refused(
                "当前尚未连接任何会话，请先发消息开始任务或从「历史任务」继续已有会话后再压缩上下文。"
            )
        if self.pi.dead:
            raise Refused("Pi RPC 已断开，请先释放会话并核实状态。")
        with suppress(Refused, OSError):
            self.info = await self.pi.ask("get_state")
        await self.refresh_stats()
        self.compacting = True
        self.compact_id = secrets.token_hex(10)
        self.compact_start = time.monotonic()
        self.compact_phase = "已提交，等待 Pi 整理上下文"
        self.compact_instructions = brief(instructions, 300) if instructions else ""
        try:
            self.compact_card = await self.show_compact_card()
        except BaseException:
            self.compacting = False
            self.compact_id = ""
            self.compact_card = 0
            raise
        self.db.start(
            self.compact_id,
            self.project.name,
            self.sid,
            self.compact_card,
            scope=self.scope,
        )
        pi = self.pi
        self.compact_task = asyncio.create_task(
            self._run_compact(pi, self.compact_id, self.compact_instructions)
        )

    async def _run_compact(self, pi, compact_id, instructions):
        start = self.compact_start
        err_text = ""
        result = None
        try:
            kwargs = {"customInstructions": instructions} if instructions else {}
            result = await pi.ask("compact", timeout=180, **kwargs)
        except asyncio.CancelledError:
            return
        except (Refused, OSError) as exc:
            err_text = friendly_compact_error(str(exc))
        except Exception as exc:
            log.warning("压缩上下文异常：%s", type(exc).__name__)
            err_text = "上下文压缩失败，请核实状态。"
        async with self.lock:
            self.compacting = False
            self.compact_task = None
            card = self.compact_card
            self.compact_card = 0
            self.compact_id = ""
            if card:
                self.ui.forget(card)
            if self.pi is not pi:
                self.db.end(compact_id, "中断，待核实", cleanup="interrupt")
                if card:
                    await self.retire(compact_id, card, "interrupt")
                return
            if err_text or not isinstance(result, dict):
                notice = err_text or "上下文压缩未返回结果。"
                self.db.end(compact_id, "未压缩", cleanup="delete")
                try:
                    await self.tg.card(notice, mid=card or None)
                except TelegramError:
                    pass
                else:
                    self.db.process_cleared(self.scope, compact_id)
                return
            tokens_before = result.get("tokensBefore")
            tokens_after = result.get("estimatedTokensAfter")
            if type(tokens_after) is int and tokens_after >= 0:
                self.compacted_estimate = tokens_after
            with suppress(Refused, OSError):
                self.info = await pi.ask("get_state")
            await self.refresh_stats()
            ctx = self.current_context()
            before_s = (
                compact_tokens(tokens_before)
                if type(tokens_before) is int
                else "未知"
            )
            after_s = (
                f"~{compact_tokens(tokens_after)}"
                if type(tokens_after) is int
                else "待下轮更新"
            )
            self.recent_nodes.append(f"🗜 手动压缩上下文（{before_s} → {after_s}）")
            self.recent_nodes = self.recent_nodes[-36:]
            blocks = presentation.compaction_report(
                project=self.project.name,
                title=brief(self.info.get("sessionName") or "当前会话", 80),
                model=model_label(model_key(self.info.get("model"))),
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                elapsed=duration(time.monotonic() - start),
                ctx=ctx,
                summary=result.get("summary")
                if isinstance(result.get("summary"), str)
                else "",
                instructions=instructions,
            )
            try:
                await self.tg.send_blocks(blocks)
            except (TelegramError, ValueError):
                self.db.end(compact_id, "已压缩，结果投递未确认", cleanup="uncertain")
                if card:
                    await self.retire(compact_id, card, "uncertain")
                return
            self.db.end(compact_id, "已压缩", cleanup="delete")
            if card:
                await self.retire(compact_id, card, "delete")

    async def abort_compact(self):
        if not self.compacting:
            raise Refused("当前没有正在进行的上下文压缩。")
        self.compact_phase = "正在取消压缩..."
        with suppress(TelegramError):
            await self.show_compact_card()
        if self.pi and not self.pi.dead:
            await self.pi.ask("abort")

    async def models(self, page=0, mid=None):
        await self.ensure()
        try:
            data = await self.pi.ask("get_available_models")
        except Refused as e:
            return await self.panel(
                str(e), [[B("重试", "models"), B("返回", "home")]], mid
            )
        recent = [tuple(x) for x in self.db.get("recent", [])]
        options = sorted(
            {model_key(m) for m in data.get("models", []) if all(model_key(m))},
            key=lambda x: (recent.index(x) if x in recent else len(recent), *x),
        )
        selected = model_key((await self.pi.ask("get_state")).get("model"))
        opts, page, pages = paginate(options, page)
        rows = [
            [B(("✓ " if x == selected else "") + model_label(x), "model", x)]
            for x in opts
        ]
        nav = []
        if page:
            nav.append(B("‹ 上一页", "models", page - 1))
        if page + 1 < pages:
            nav.append(B("下一页 ›", "models", page + 1))
        return await self.panel(
            f"选择模型　{page + 1}/{pages}\n"
            + (
                "常用模型在前；✓ 是当前模型。"
                if opts
                else "Pi 未返回可用模型，请检查服务器上的模型配置。"
            ),
            rows + [nav, [B("刷新", "models"), B("返回", "home")]],
            mid,
        )

    async def levels(self, mid):
        await self.ensure()
        if "model" in self.deferred:
            raise Refused("已预约更换模型；新模型生效后再选择其推理档位。")
        levels = (await self.pi.ask("get_available_thinking_levels")).get("levels", [])
        info = await self.pi.ask("get_state")
        rows = [
            [
                B(
                    ("✓ " if v == info.get("thinkingLevel") else "") + v,
                    "level",
                    (model_key(info.get("model")), v),
                )
            ]
            for v in levels
        ]
        return await self.panel(
            "当前模型不支持可调推理强度。" if levels == ["off"] else "选择推理强度",
            rows + [[B("返回", "home")]],
            mid,
        )

    async def configure(self, kind, value):
        if kind == "model":
            provider, mid = value
            await self.pi.ask("set_model", provider=provider, modelId=mid)
            info = await self.pi.ask("get_state")
            if model_key(info.get("model")) != tuple(value):
                raise Refused("Pi 未确认切换，请刷新模型列表。")
            recent = self.db.get("recent", [])
            self.db.set(
                "recent", ([list(value)] + [x for x in recent if x != list(value)])[:12]
            )
        else:
            m, level = value
            if model_key((await self.pi.ask("get_state")).get("model")) != tuple(
                m
            ) or level not in (await self.pi.ask("get_available_thinking_levels")).get(
                "levels", []
            ):
                raise Refused("模型或档位已变更，请重新选择。")
            await self.pi.ask("set_thinking_level", level=level)
            info = await self.pi.ask("get_state")
            if info.get("thinkingLevel") != level:
                raise Refused("Pi 未确认推理强度。")
        self.info = info
        await self.refresh_stats()

    async def history(self, q="", page=0, mid=None):
        found = await asyncio.to_thread(
            self.catalog.list, self.cfg.projects.values(), q
        )
        opts, page, pages = paginate(found, page, 5)
        rows = []
        lines = [f"历史任务　·　{len(found)} 条　{page + 1}/{pages}"]
        for n, s in enumerate(opts, 1):
            lines.append(
                f"{n}. {s.title}　·　{s.project.name}\n{stamp(s.modified)}　{brief(s.last, 55)}"
            )
            rows.append(
                [
                    B(
                        f"{n}　{s.title} · {s.project.name}",
                        "peek",
                        (s.project.name, s.file, s.sid),
                    )
                ]
            )
        nav = []
        if page:
            nav.append(B("‹ 上一页", "history", (q, page - 1)))
        if page + 1 < pages:
            nav.append(B("下一页 ›", "history", (q, page + 1)))
        rows.extend([nav, [B("按任务名搜索", "search"), B("控制台", "home")]])
        return await self.panel(
            "\n\n".join(lines) if opts else "没有符合条件的已保存任务。", rows, mid
        )

    def saved(self, arg):
        name, file, sid = arg
        item = inspect(self.cfg.projects[name], file)
        if item.sid != sid:
            raise Refused("记录已改变，请重新查找。")
        return item

    async def peek(self, arg, mid):
        s = self.saved(arg)
        active = self.pi and self.file == s.file and not self.pi.dead
        if active:
            status = "手机已接手"
        elif (not self.pi or self.project != s.project) and self.db.busy(
            s.project.root
        ):
            status = "项目正被占用，只读预览"
        else:
            status = "已交接，可继续" if self.db.released(s) else "未确认释放，只读预览"
        return await self.panel(
            f"{s.title}\n{s.project.name} · {stamp(s.modified)} · {status}\n\n"
            + ("\n".join(s.nodes[-10:]) or "暂无节点"),
            [
                [B("继续此任务", "resume", arg, "primary"), B("刷新", "peek", arg)],
                [B("历史任务", "history")],
            ],
            mid,
        )

    async def action(self, b, mid):
        op, arg = b.op, b.arg
        if op == "home":
            self.input = None
            return await self.home(mid)
        if op == "context":
            return await self.context_view(mid)
        if op == "compact":
            return await self.start_compact()
        if op == "abort_compact":
            return await self.abort_compact()
        if op == "toggle_auto_compact":
            await self.ensure()
            if self.run or self.compacting:
                raise Refused("当前有任务或压缩正在运行，请稍后再调整自动压缩。")
            enabled = bool(arg)
            await self.pi.ask("set_auto_compaction", enabled=enabled)
            self.info = await self.pi.ask("get_state")
            return await self.context_view(
                mid, "自动压缩已" + ("开启。" if enabled else "关闭。")
            )
        if op == "history":
            return await self.history(*(arg or ("", 0)), mid=mid)
        if op == "peek":
            return await self.peek(arg, mid)
        if op == "resume":
            s = self.saved(arg)
            await self.connect(s.project, s)
            return await self.home(mid, "已在原会话继续，直接发下一句即可。")
        if op == "projects":
            return await self.panel(
                "在哪个项目新建任务？",
                [[B(n, "new", n)] for n in self.cfg.projects] + [[B("返回", "home")]],
                mid,
            )
        if op == "new":
            await self.connect(self.cfg.projects[arg])
            return await self.home(mid, "新会话已准备好。")
        if op == "models":
            return await self.models(arg or 0, mid)
        if op == "levels":
            return await self.levels(mid)
        if op in ("model", "level"):
            await self.ensure()
            if self.run:
                if op == "model":
                    self.deferred.pop("level", None)
                self.deferred[op] = arg
                return await self.home(mid, "已预约，下次任务生效。")
            await self.configure(op, arg)
            return await self.home(mid, "Pi 已确认设置。")
        if op == "search":
            self.input = ("search", None)
            return await self.panel(
                "请输入任务名或其中几个字。", [[B("取消", "home")]], mid
            )
        if op == "rename":
            await self.ensure()
            self.input = ("rename", self.sid)
            return await self.panel("新任务名是什么？", [[B("取消", "home")]], mid)
        if op == "release":
            await self.release()
            return await self.home(mid, "会话已释放，可以回到电脑继续。")
        if op == "simple":
            self.simple = not self.simple
            self.tg.simple = self.simple
            self.db.set("simple", self.simple)
            return await self.home(mid)
        if op in ("nodes", "run_nodes"):
            if arg and (not self.run or self.run.id != arg):
                raise Refused("该任务已结束。")
            nodes = self._session_nodes(24)
            name = brief(self.info.get("sessionName") or "当前会话", 64)
            return await self.panel(
                "会话节点\n" + ("\n".join(nodes) or "暂无记录。"),
                [[B("刷新", "nodes", arg), B("控制台", "home")]],
                None if op == "run_nodes" else mid,
                blocks=presentation.nodes_panel_blocks(
                    project=self.project.name,
                    name=name,
                    nodes=nodes,
                ),
            )
        if op == "last":
            await self.ensure()
            msgs = (await self.pi.ask("get_messages")).get("messages", [])
            last = next(
                (
                    visible_content(m)
                    for m in reversed(msgs)
                    if m.get("role") == "assistant" and visible_content(m)
                ),
                None,
            )
            return await self.tg.result(last or "这段会话还没有公开答复。", self.simple)
        if op == "steer":
            if not self.run or arg != self.run.id:
                raise Refused("任务已结束。")
            self.input = ("steer", arg)
            return await self.tg.card("请发一句纠正方向的话；不会撤销已经执行的操作。")
        if op == "stop":
            return await self.stop(arg)
        raise Refused("不支持的操作。")

    async def update(self, u):
        async with self.lock:
            cb = u.get("callback_query")
            msg = (cb or {}).get("message", {}) if cb else u.get("message", {})
            author = (cb or msg).get("from", {})
            chat = msg.get("chat", {})
            uid = author.get("id")
            cid = chat.get("id")
            if (
                uid not in self.cfg.allowlist
                or cid != uid
                or chat.get("type") != "private"
                or author.get("is_bot")
            ):
                return
            if (self.run or self.compacting) and cid != self.active_chat:
                if cb:
                    await self.tg.call(
                        "answerCallbackQuery",
                        callback_query_id=cb["id"],
                        text="当前有其他白名单用户的任务运行中，请稍后再试。",
                        show_alert=True,
                    )
                else:
                    await self.tg.call(
                        "sendMessage",
                        chat_id=cid,
                        text="当前有其他白名单用户的任务运行中，请稍后再试。",
                    )
                return
            if cid != self.active_chat:
                self.active_chat = cid
                self.tg.owner = cid
                self.scope = (self.bot_id, cid)
            if cb:
                try:
                    b = self.ui.resolve(
                        cb.get("data"), msg.get("message_id"), self.epoch
                    )
                except Refused as e:
                    return await self.tg.call(
                        "answerCallbackQuery",
                        callback_query_id=cb["id"],
                        text=str(e),
                        show_alert=True,
                    )
                await self.tg.call("answerCallbackQuery", callback_query_id=cb["id"])
                return await self.action(b, msg["message_id"])
            text = (msg.get("text") or "").strip()
            if not text:
                return
            cmd, cmd_arg = parse_command(text, self.bot_username)
            if cmd == "start":
                commands = {
                    "menu": "打开控制台（含上下文用量）",
                    "context": "查看上下文用量与统计",
                    "compact": "压缩当前会话上下文",
                    "nodes": "查看重要会话节点",
                    "history": "找历史任务",
                    "new": "新建任务",
                    "stop": "停止当前任务或压缩",
                    "release": "释放给电脑",
                    "richcheck": "验证 Telegram 原生富消息",
                }
                with suppress(TelegramError):
                    await self.tg.call(
                        "setMyCommands",
                        scope={"type": "chat", "chat_id": self.active_chat},
                        commands=[
                            {"command": k, "description": v}
                            for k, v in commands.items()
                        ],
                    )
            if cmd in ("start", "menu", "cancel"):
                self.input = None
                return await self.home()
            if cmd == "context":
                self.input = None
                return await self.context_view()
            if cmd == "compact":
                self.input = None
                return await self.start_compact(cmd_arg)
            if cmd == "nodes":
                self.input = None
                return await self.action(B("", "nodes"), None)
            if cmd == "richcheck":
                try:
                    verdict = (await self.tg.richcheck()).note
                except TelegramError as e:
                    verdict = f"自检未确认（Telegram {e.code}）；没有重发测试样本。"
                return await self.tg.card(verdict)
            if cmd in ("permissions", "grant"):
                self.input = None
                return await self.tg.card(
                    "当前为 Pi 原生权限模式，所有 Agent 可执行的操作均可直接运行，无需单独文件授权。"
                )
            if cmd == "stop":
                if self.compacting and not self.run:
                    return await self.abort_compact()
                return await self.stop(self.run.id if self.run else None)
            if cmd == "release":
                return await self.action(B("", "release"), None)
            if cmd == "new":
                return await self.action(B("", "projects"), None)
            if cmd == "history":
                self.input = None
                return await self.history(cmd_arg)
            if text.startswith(("继续：", "继续:")):
                self.input = None
                return await self.history(text[3:].strip())
            if self.input:
                op, key = self.input
                self.input = None
                if op == "search":
                    return await self.history(text)
                if op == "rename" and self.sid == key and self.pi:
                    await self.pi.ask("set_session_name", name=brief(text, 80))
                    self.info = await self.pi.ask("get_state")
                    return await self.home(note="任务名已更新。")
                if op == "steer" and self.run and self.run.id == key:
                    await self.pi.ask("steer", message=text)
                    self.run.add_milestone(f"↪ 纠正方向：{brief(text, 60)}", important=True)
                    self.run.nodes.append(f"纠正方向：{brief(text, 60)}")
                    await self.maybe_refresh_run(self.run, force=True)
                    return await self.tg.card(
                        "Pi 已接到纠正方向，将在下一个可介入的节点处理。"
                    )
                raise Refused("原输入已失效，不会投递到其他任务。")
            if self.compacting:
                raise Refused("上下文正在压缩中，请稍候完成后再发送新任务。")
            if self.run:
                if self.run.stopping or len(self.queue) >= 5:
                    raise Refused("任务正在停止或等待队列已满。")
                self.queue.append(text)
                await self.maybe_refresh_run(self.run)
                return await self.tg.card(
                    f"排在当前任务之后：第 {len(self.queue)} 条。"
                )
            await self.start_job(text)

    def _status_parts(self, r):
        now = time.monotonic()
        turn_text = f"第 {r.turns} 轮" if r.turns > 0 else "准备中"
        elapsed = duration(now - r.start)
        meta_parts = [self.project.name, turn_text, f"已用 {elapsed}"]
        if self.queue:
            meta_parts.append(f"排队 {len(self.queue)} 条")
        meta = " · ".join(meta_parts)
        phase = "正在停止" if r.stopping else r.phase
        count = r.usage.get("totalTokens")
        usage = "未上报" if count is None else f"{compact_tokens(count)} tokens"
        stats_parts = [f"用量 {usage}"]
        ctx = self.current_context(r)
        if ctx:
            stats_parts.append(f"上下文 {ctx['compact_line']}")
        stats_line = " · ".join(stats_parts)
        progress_info = None
        if r.progress:
            done, total = r.progress
            if type(done) is int and type(total) is int and total > 0:
                progress_info = (r.progress_label, done, total, len(r.active_tools))
        return meta, phase, progress_info, stats_line

    def status(self, r):
        meta, phase, progress_info, stats_line = self._status_parts(r)
        lines = [f"● {short_title(r.title, 24)}", meta, f"阶段：{phase}"]
        if progress_info:
            label, done, total, active_count = progress_info
            bar, pct = progress_bar(done, total, width=10, active=active_count > 0)
            if bar:
                suffix = f" {pct}% ({done}/{total})"
                if active_count > 1 and done < total:
                    suffix += f" · 并行 {active_count}"
                lines.append(f"{label}：{bar}{suffix}")
        lines.append(stats_line)
        return "\n".join(lines)

    async def show_run(self, r):
        meta, phase, progress_info, stats_line = self._status_parts(r)
        active_tool = None
        if r.active_tool_meta:
            _, act_label, act_target = next(reversed(r.active_tool_meta.values()))
            active_tool = (act_label, act_target)
        blocks = presentation.working(
            r.title,
            meta,
            phase,
            stats_line,
            progress=progress_info,
            summary=r.public_summary,
            public_update=r.public_update,
            milestones=r.milestones,
            stopping=r.stopping,
            active_tool=active_tool,
            active_keys=tuple(r.active_tools.keys()),
        )
        fallback = self.status(r)
        if r.public_summary:
            fallback += "\n思考摘要：" + r.public_summary
        if r.public_update:
            fallback += "\nPi 进展：" + r.public_update
        key_fallback = presentation.select_key_milestones(
            r.milestones, limit=4, exclude_keys=tuple(r.active_tools.keys())
        )
        if key_fallback:
            fallback += "\n\n最近关键动态：\n" + "\n".join(
                m["display"] for m in key_fallback
            )
        r.last_rendered = time.monotonic()
        r.dirty = False
        return await self.ui.show(
            self.epoch,
            fallback,
            [
                [
                    B("查看节点", "run_nodes", r.id),
                    B("纠正方向", "steer", r.id),
                    B("停止", "stop", r.id, "danger"),
                ]
            ],
            r.card or None,
            blocks=blocks,
        )

    async def maybe_refresh_run(self, r, *, force=False):
        r.dirty = True
        if not r.card:
            return
        now = time.monotonic()
        if not force and now - r.last_rendered < 0.8:
            return
        with suppress(TelegramError):
            await self.show_run(r)

    async def start_job(self, text):
        await self.ensure()
        settings, self.deferred = self.deferred, {}
        for k, v in settings.items():
            await self.configure(k, v)
        name = self.info.get("sessionName") or brief(text, 52) or "新任务"
        if not self.info.get("sessionName") and not self.info.get("messageCount"):
            await self.pi.ask("set_session_name", name=name)
            self.info["sessionName"] = name
        r = Run(
            secrets.token_hex(10),
            brief(name, 80),
            preview=self.cfg.preview and not self.simple,
            model=model_label(model_key(self.info.get("model"))),
        )
        r.card = await self.show_run(r)
        self.db.start(r.id, self.project.name, self.sid, r.card, scope=self.scope)
        self.run = r
        try:
            response = await self.pi.ask("prompt", message=text)
        except OSError:
            await self.finish("中断，待核实", with_stats=False)
            await self.release(False)
            raise
        except Refused:
            if not self.pi or self.pi.dead:
                await self.finish("中断，待核实", with_stats=False)
                await self.release(False)
            else:
                self.run = None
                self.db.end(r.id, "未启动", cleanup="delete")
                self.ui.forget(r.card)
                await self.retire(r.id, r.card, "delete")
            raise
        if response.get("disposition") == "handled":
            await self.finish("已处理（未启动模型）")

    async def stop(self, key):
        r = self.run
        if not r or key != r.id:
            raise Refused("没有对应的运行中任务。")
        r.stopping = True
        r.add_milestone("■ 收到停止请求，等待 Pi 确认", important=True)
        self.queue.clear()
        with suppress(TelegramError):
            await self.show_run(r)
        await self.pi.ask("abort")

    async def tool(self, e):
        """取消无交互终端无法应答的第三方扩展对话框，避免 Pi 进程卡死。"""
        rid = e.get("id")
        method = e.get("method")
        if not rid or method not in ("input", "confirm", "select", "editor"):
            return
        await self.pi.send(
            {"type": "extension_ui_response", "id": rid, "cancelled": True}
        )

    def _sync_tool_progress(self, r):
        if r.sub_progress:
            _, done, total = r.sub_progress
            r.progress = (done, total)
            r.progress_label = "工具进度"
        elif r.expected_tools:
            r.progress = (len(r.done_tools), len(r.expected_tools))
            r.progress_label = "本轮工具"
        else:
            r.progress = None

    async def events(self, pi):
        while True:
            e = await pi.events.get()
            if not isinstance(e, dict):
                continue
            kind = e.get("type")
            async with self.lock:
                if self.pi is not pi:
                    return
                try:
                    if kind == "disconnected":
                        if self.run:
                            await self.finish("中断，待核实", False)
                        return
                    if kind == "extension_ui_request":
                        await self.tool(e)
                        continue
                    if kind == "session_info_changed":
                        if isinstance(e.get("name"), str):
                            self.info["sessionName"] = e["name"]
                        continue
                    if kind == "thinking_level_changed":
                        if isinstance(e.get("level"), str):
                            self.info["thinkingLevel"] = e["level"]
                        continue
                    if self.compacting and not self.run:
                        if kind in ("compaction_start", "auto_compaction_start"):
                            self.compact_phase = "正在由模型生成上下文摘要"
                            with suppress(TelegramError):
                                await self.show_compact_card()
                        elif kind == "summarization_retry_scheduled":
                            attempt = e.get("attempt")
                            max_att = e.get("maxAttempts")
                            self.compact_phase = (
                                f"压缩摘要遇到波动，准备第 {attempt}/{max_att} 次重试"
                                if type(attempt) is int and type(max_att) is int
                                else "压缩摘要遇到波动，准备重试"
                            )
                            with suppress(TelegramError):
                                await self.show_compact_card()
                        elif kind == "summarization_retry_attempt_start":
                            self.compact_phase = "正在重试生成上下文摘要"
                            with suppress(TelegramError):
                                await self.show_compact_card()
                        continue
                    r = self.run
                    if not r:
                        continue
                    if kind == "turn_start":
                        r.turns += 1
                        r.phase = "等待模型响应"
                        r.draft = ""
                        r.public_summary = ""
                        r.progress = None
                        r.sub_progress = None
                        r.expected_tools.clear()
                        r.done_tools.clear()
                        r.active_tools.clear()
                        r.active_tool_meta.clear()
                        r.nodes.append(f"第 {r.turns} 轮开始")
                        await self.maybe_refresh_run(r)
                    elif kind == "thinking_started":
                        r.phase = "模型正在思考"
                        await self.maybe_refresh_run(r)
                    elif kind == "public_summary":
                        r.public_summary = brief(e.get("text", ""), 800)
                        if (
                            r.public_summary
                            and time.monotonic() - r.summary_rendered >= 2
                        ):
                            r.summary_rendered = time.monotonic()
                            await self.show_run(r)
                    elif kind == "preview":
                        r.draft = (r.draft + str(e.get("text", "")))[:9000]
                    elif kind in ("tool_execution_start", "tool_execution_end"):
                        tool = e.get("toolName") or ""
                        call_id = e.get("toolCallId") or ""
                        is_nested = bool(e.get("parentToolCallId"))
                        is_readonly = tool in READONLY_TOOLS
                        if kind.endswith("start"):
                            desc = tool_desc(tool, e.get("args"))
                            act = tool_short_label(tool)
                            target = tool_target(tool, e.get("args"))
                            if call_id:
                                r.tool_info[call_id] = desc
                                r.tool_meta[call_id] = (tool, act, target)
                                r.active_tools[call_id] = desc
                                r.active_tool_meta[call_id] = (tool, act, target)
                            r.phase = desc
                            r.nodes.append(desc)
                            r.add_milestone(
                                f"● {desc}",
                                key=call_id or None,
                                important=not is_readonly,
                                readonly=is_readonly,
                                status="running",
                                tool=tool,
                                action=act,
                                target=target,
                            )
                            if not is_nested:
                                self._sync_tool_progress(r)
                        else:
                            saved_meta = r.tool_meta.get(call_id)
                            act = (
                                saved_meta[1]
                                if saved_meta
                                else tool_short_label(tool)
                            )
                            target = (
                                saved_meta[2]
                                if saved_meta
                                else tool_target(tool, e.get("args"))
                            )
                            desc = (
                                r.tool_info.get(call_id)
                                or tool_desc(tool, e.get("args"))
                                or tool_label(tool)
                            )
                            if call_id:
                                r.active_tools.pop(call_id, None)
                                r.active_tool_meta.pop(call_id, None)
                                if r.sub_progress and r.sub_progress[0] == call_id:
                                    r.sub_progress = None
                            is_err = bool(e.get("isError"))
                            dur_ms = e.get("durationMs")
                            dur = format_duration_ms(dur_ms)
                            suffix = (
                                f" ({dur} · 失败)"
                                if dur and is_err
                                else "（失败）"
                                if is_err
                                else f" ({dur})"
                                if dur
                                else ""
                            )
                            mark = "✕" if is_err else "✓"
                            r.add_milestone(
                                f"{mark} {desc}{suffix}",
                                key=call_id or None,
                                important=is_err or (not is_readonly),
                                readonly=is_readonly,
                                status="error" if is_err else "ok",
                                tool=tool,
                                action=act,
                                target=target,
                                duration_ms=dur_ms
                                if type(dur_ms) in (int, float)
                                else None,
                            )
                            r.nodes.append(
                                f"{tool_label(tool)}：{'失败或被拒绝' if is_err else '结束'}"
                            )
                            if (
                                not is_nested
                                and call_id
                                and call_id in r.expected_tools
                            ):
                                r.done_tools.add(call_id)
                            if not is_nested:
                                if not call_id:
                                    r.sub_progress = None
                                self._sync_tool_progress(r)
                            if r.active_tools:
                                r.phase = next(reversed(r.active_tools.values()))
                            else:
                                r.phase = (
                                    f"{tool_label(tool)}：失败或被拒绝"
                                    if is_err
                                    else "工具已完成，等待模型继续"
                                )
                        await self.maybe_refresh_run(r)
                    elif kind == "tool_execution_update":
                        partial = e.get("partialResult")
                        details = (
                            partial.get("details")
                            if isinstance(partial, dict)
                            else None
                        )
                        if isinstance(details, dict):
                            done = details.get("completed")
                            total = details.get("total")
                            if (
                                type(done) is int
                                and type(total) is int
                                and 0 <= done <= total
                                and total > 0
                            ):
                                r.sub_progress = (
                                    e.get("toolCallId") or "",
                                    done,
                                    total,
                                )
                                self._sync_tool_progress(r)
                                await self.maybe_refresh_run(r)
                    elif kind == "message_end":
                        m = e.get("message")
                        if isinstance(m, dict) and m.get("role") == "assistant":
                            r.error = (
                                brief(m.get("errorMessage") or "模型返回错误", 200)
                                if m.get("stopReason") == "error"
                                else ""
                            )
                            if r.error:
                                r.add_milestone(f"⚠ {r.error}", important=True)
                            if m.get("model") and m.get("provider"):
                                r.model = model_label((m["provider"], m["model"]))
                            content = m.get("content")
                            has_tools = isinstance(content, list) and any(
                                isinstance(part, dict)
                                and part.get("type") == "toolCall"
                                for part in content
                            )
                            t, commentary = public_texts(m)
                            if commentary:
                                r.public_update = brief(commentary, 360)
                            if t:
                                if has_tools or m.get("stopReason") == "toolUse":
                                    r.public_update = brief(t, 360)
                                else:
                                    r.answer = t
                            if isinstance(content, list):
                                new_tools = {
                                    part["id"]
                                    for part in content
                                    if isinstance(part, dict)
                                    and part.get("type") == "toolCall"
                                    and isinstance(part.get("id"), str)
                                    and part.get("id")
                                }
                                if new_tools:
                                    r.expected_tools = new_tools
                                    r.done_tools.clear()
                                    r.sub_progress = None
                                    self._sync_tool_progress(r)
                            use = m.get("usage")
                            if isinstance(use, dict):
                                msg_total = use.get("totalTokens")
                                parts_sum = 0
                                has_parts = False
                                for k in (
                                    "input",
                                    "output",
                                    "cacheRead",
                                    "cacheWrite",
                                ):
                                    if type(use.get(k)) is int:
                                        r.usage[k] = r.usage.get(k, 0) + use[k]
                                        parts_sum += use[k]
                                        has_parts = True
                                if type(msg_total) is int:
                                    r.usage["totalTokens"] = (
                                        r.usage.get("totalTokens", 0) + msg_total
                                    )
                                elif has_parts:
                                    msg_total = parts_sum
                                    r.usage["totalTokens"] = (
                                        r.usage.get("totalTokens", 0) + parts_sum
                                    )
                                # 实时更新运行中的上下文占用估算
                                if (
                                    type(msg_total) is int
                                    and msg_total > 0
                                    and m.get("stopReason") not in ("error", "aborted")
                                ):
                                    self.compacted_estimate = None
                                    model_info = self.info.get("model")
                                    window = (
                                        model_info.get("contextWindow")
                                        if isinstance(model_info, dict)
                                        else None
                                    )
                                    if type(window) is int and window > 0:
                                        r.context_usage = {
                                            "tokens": msg_total,
                                            "contextWindow": window,
                                            "percent": msg_total * 100.0 / window,
                                        }
                            await self.maybe_refresh_run(r)
                    elif kind in (
                        "compaction_start",
                        "compaction_end",
                        "auto_compaction_start",
                        "auto_compaction_end",
                    ):
                        reason = COMPACT_REASON_LABELS.get(
                            e.get("reason", ""), "自动压缩上下文"
                        )
                        if kind.endswith("start"):
                            r.phase = f"正在{reason}"
                            r.nodes.append(r.phase)
                            r.add_milestone(
                                f"⏳ {reason}", key="compaction", important=True
                            )
                        else:
                            res = e.get("result") if isinstance(e.get("result"), dict) else {}
                            err = e.get("errorMessage")
                            if err:
                                desc = f"⚠ {reason}失败：{brief(err, 80)}"
                            elif e.get("aborted"):
                                desc = f"■ {reason}已取消"
                            else:
                                before = res.get("tokensBefore")
                                after = res.get("estimatedTokensAfter")
                                if type(before) is int and type(after) is int:
                                    desc = f"🗜 {reason}完成（{compact_tokens(before)} → ~{compact_tokens(after)}）"
                                    self.compacted_estimate = after
                                    model_info = self.info.get("model")
                                    window = (
                                        model_info.get("contextWindow")
                                        if isinstance(model_info, dict)
                                        else None
                                    )
                                    if type(window) is int and window > 0:
                                        r.context_usage = {
                                            "tokens": None,
                                            "contextWindow": window,
                                            "percent": None,
                                        }
                                elif type(before) is int:
                                    desc = f"🗜 {reason}完成（压缩前 {compact_tokens(before)}）"
                                else:
                                    desc = f"🗜 {reason}完成"
                            r.phase = desc
                            r.nodes.append(desc)
                            r.add_milestone(desc, key="compaction", important=True)
                        await self.maybe_refresh_run(r, force=True)
                    elif kind in ("auto_retry_start", "auto_retry_end"):
                        if kind.endswith("start"):
                            attempt = e.get("attempt")
                            max_att = e.get("maxAttempts")
                            detail = (
                                f"（第 {attempt}/{max_att} 次）"
                                if type(attempt) is int and type(max_att) is int
                                else ""
                            )
                            r.phase = f"自动重试中{detail}"
                            r.nodes.append(r.phase)
                            r.add_milestone(
                                f"↻ 自动重试{detail}", key="retry", important=True
                            )
                        else:
                            ok = bool(e.get("success"))
                            desc = "✓ 自动重试成功" if ok else "✗ 自动重试失败"
                            r.phase = desc
                            r.nodes.append(desc)
                            r.add_milestone(desc, key="retry", important=True)
                        await self.maybe_refresh_run(r, force=True)
                    elif kind == "summarization_retry_scheduled":
                        r.phase = "上下文摘要重试中"
                        r.add_milestone("↻ 上下文摘要遇到波动，准备重试", important=True)
                        await self.maybe_refresh_run(r)
                    elif kind == "agent_settled":
                        status = (
                            "已停止"
                            if e.get("aborted")
                            else "失败"
                            if r.error
                            else "已完成"
                        )
                        await self.finish(status)
                except (TelegramError, Refused, OSError) as exc:
                    log.warning("事件处理失败：%s", type(exc).__name__)
                    if kind == "disconnected":
                        return
                except Exception as exc:
                    log.exception("事件 %s 处理出现未预期异常：%s", kind, exc)
                    if kind == "disconnected":
                        return

    async def finish(self, status, with_stats=True):
        r = self.run
        if not r:
            return
        self.run = None
        self.db.end(r.id, status, cleanup="uncertain")
        self.ui.forget(r.card)
        r.public_summary = r.public_update = r.draft = r.last_draft = ""
        if self.input and self.input[0] == "steer":
            self.input = None
        stats = {}
        if with_stats and self.pi and not self.pi.dead:
            with suppress(Refused, OSError):
                self.info = await self.pi.ask("get_state")
            await self.refresh_stats()
            stats = self.stats if isinstance(self.stats, dict) else {}
        if status != "已完成":
            self.queue.clear()
        # 收尾尚未收到结束事件的工具节点，避免正式报告里遗留“进行中”图标
        for item in r.milestones:
            disp = item.get("display", "")
            is_pending = item.get("status") == "running" or disp.startswith(("⏳ ", "● "))
            if is_pending:
                body = disp[2:] if disp.startswith(("⏳ ", "● ")) else disp
                if status == "已停止":
                    item["display"] = f"■ {body}（已中止）"
                    item["status"] = "info"
                    item["action"] = ""
                elif status == "已完成":
                    item["display"] = f"• {body}"
                    item["status"] = "info"
                    item["action"] = ""
                else:
                    item["display"] = f"⚠ {body}（未确认结束）"
                    item["status"] = "info"
                    item["action"] = ""
        if r.milestones:
            key_recent = presentation.select_key_milestones(r.milestones, limit=36)
            picked = key_recent or r.milestones[-6:]
            self.recent_nodes.extend(m["display"] for m in picked)
            self.recent_nodes = self.recent_nodes[-36:]
        ctx = self.current_context(r if not stats.get("contextUsage") else None)
        blocks = presentation.report(
            status=status,
            title=r.title,
            project=self.project.name,
            model=r.model,
            answer=r.answer,
            error=r.error,
            turns=r.turns,
            elapsed=duration(time.monotonic() - r.start),
            waited="00:00",
            usage=r.usage,
            session=stats.get("tokens") if isinstance(stats.get("tokens"), dict) else {},
            milestones=r.milestones,
            ctx=ctx,
        )
        try:
            await self.tg.send_blocks(blocks)
        except (TelegramError, ValueError):
            self.queue.clear()
            self.db.end(r.id, status + "，结果投递未确认", cleanup="uncertain")
            await self.retire(r.id, r.card, "uncertain")
            return
        self.db.end(r.id, status, cleanup="delete")
        await self.retire(r.id, r.card, "delete")
        if self.queue:
            text = self.queue.popleft()
            try:
                await self.start_job(text)
            except Refused as e:
                self.queue.clear()
                await self.tg.card("下一条任务未确认启动，已停止队列：" + str(e))

    async def retire(self, run, mid, mode):
        try:
            await self.tg.clear_process(mid, mode)
        except TelegramError as e:
            log.warning("临时卡清理未确认 (%s)，稍后重试", e.code)
        else:
            self.db.process_cleared(self.scope, run)

    async def sweep_process_cards(self):
        active = self.run.id if self.run else self.compact_id
        for run, mid, mode in self.db.process_cleanup(self.scope, active):
            await self.retire(run, mid, mode)
        self.next_cleanup = time.monotonic() + 60

    async def tick(self):
        while True:
            await asyncio.sleep(2)
            try:
                async with self.lock:
                    if time.monotonic() >= self.next_cleanup:
                        await self.sweep_process_cards()
                    if self.compacting and self.compact_card:
                        with suppress(TelegramError):
                            await self.show_compact_card()
                        continue
                    r = self.run
                    if not r:
                        continue
                    if r.dirty or time.monotonic() - r.last_rendered >= 2.5:
                        with suppress(TelegramError):
                            await self.show_run(r)
                    if (
                        r.preview
                        and not self.simple
                        and r.draft
                        and r.draft != r.last_draft
                    ):
                        complete = r.draft.rpartition("\n")[0]
                        if complete:
                            try:
                                await self.tg.call(
                                    "sendRichMessageDraft",
                                    chat_id=self.active_chat,
                                    draft_id=r.card,
                                    rich_message=payload(
                                        [presentation.para(clean(complete)[:3000])],
                                        draft=True,
                                    ),
                                )
                            except TelegramError:
                                r.preview = False
                        r.last_draft = r.draft
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("定时刷新循环异常：%s", type(exc).__name__)

    async def shutdown(self):
        if self.timer:
            self.timer.cancel()
            with suppress(asyncio.CancelledError):
                await self.timer
        if self.compact_task and not self.compact_task.done():
            self.compact_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.compact_task
        async with self.lock:
            self.compacting = False
            if self.compact_card:
                card = self.compact_card
                cid = self.compact_id
                self.compact_card = 0
                self.compact_id = ""
                self.ui.forget(card)
                if cid:
                    self.db.end(cid, "中断，待核实", cleanup="interrupt")
                    await self.retire(cid, card, "interrupt")
                else:
                    with suppress(TelegramError):
                        await self.tg.clear_process(card, "interrupt")
            interrupted = self.run is not None
            if interrupted:
                r = self.run
                self.queue.clear()
                self.run = None
                self.db.end(r.id, "中断，待核实", cleanup="interrupt")
                self.ui.forget(r.card)
                await self.retire(r.id, r.card, "interrupt")
            await self.release(not interrupted and (not self.pi or not self.pi.dead))

    async def dispatch(self, update):
        ident = update.get("update_id")
        if type(ident) is not int or ident < self.db.get("offset", 0):
            return
        self.db.set("offset", ident + 1)
        try:
            await self.update(update)
        except Refused as e:
            await self.tg.card(str(e))
        except (OSError, ValueError, KeyError, TypeError):
            await self.tg.card("操作未完成，请刷新并核实状态。")

    async def serve(self):
        with self.db.lease("bridge-service"):
            me = await self.tg.call("getMe")
            self.bot_id = me["id"]
            self.bot_username = me.get("username") or ""
            self.scope = (self.bot_id, self.active_chat)
            if me["id"] in self.cfg.allowlist:
                raise Refused(
                    "白名单中包含了 Bot 自己的 ID。请在配置里改成个人 Telegram 账号的数字 ID，不是 Token 冒号前的数字。"
                )
            if (await self.tg.call("getWebhookInfo")).get("url"):
                raise Refused(
                    "此 Bot 已有 webhook。为避免接管其他服务，未清除或替换它。"
                )
            log.info(
                "已验证 @%s，准备接收消息。请在手机上私聊它，发送 /start；按 Ctrl+C 可停止。",
                me["username"],
            )
            for card in self.db.unresolved_cards():
                with suppress(TelegramError):
                    await self.tg.card(
                        "服务已重启，旧审批失效。若此前已点过批准，请核实文件；不会重做。",
                        mid=card,
                    )
                    self.db.untrack_card(card)
            for _, mid, is_widget in self.db.recover():
                if is_widget:
                    self.tg.widgets.add(mid)
                with suppress(TelegramError):
                    await self.tg.card(
                        "服务已重启：上次运行中断，待核实。没有自动重做。", mid=mid
                    )
            await self.sweep_process_cards()
            self.timer = asyncio.create_task(self.tick())
            delay = 1
            try:
                while True:
                    try:
                        batch = await self.tg.call(
                            "getUpdates",
                            offset=self.db.get("offset", 0),
                            timeout=24,
                            allowed_updates=["message", "callback_query"],
                        )
                        for u in batch:
                            await self.dispatch(u)
                        delay = 1
                    except TelegramError as e:
                        if e.code in (401, 409):
                            raise Refused(
                                "Bot 凭据无效或已有轮询进程/webhook；未改动现有配置。"
                            ) from None
                        log.warning("Telegram 暂不可用 (%s)", e.code)
                        await asyncio.sleep(max(delay, min(e.retry, 60)))
                        delay = min(30, delay * 2)
            finally:
                await self.shutdown()
