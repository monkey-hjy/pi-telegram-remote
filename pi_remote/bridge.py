import asyncio
import logging
import secrets
import time
import uuid
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from . import attachments, presentation
from .agy import Agy
from .backend import (
    AGY_CAPABILITIES,
    CLAUDE_CAPABILITIES,
    CODEX_CAPABILITIES,
    PI_CAPABILITIES,
    PiBackend,
    backend_label,
    model_key,
    model_label,
)
from .claude import Claude
from .codex import Codex
from .config import BACKEND_ALIASES, Refused
from .questions import QuestionInbox
from .rich import payload, plain
from .rpc import Pi
from .sessions import Catalog, Saved, inspect, inspect_agy, inspect_codex, sig
from .telegram import TelegramError, private_route
from .text import (
    brief,
    clean,
    compact_tokens,
    context_summary,
    format_duration_ms,
    progress_bar,
    public_texts,
    quota_summary,
    short_title,
    tool_desc,
    tool_label,
    tool_short_label,
    tool_target,
    visible_content,
)
from .ui import Button as B
from .ui import Panels, paginate
from .activity import Activity

log = logging.getLogger(__name__)
QUEUE_LIMIT = 5

# 只读探测类工具默认重要度较低（执行失败时会自动提升为重要节点）
READONLY_TOOLS = {
    "read",
    "grep",
    "find",
    "ls",
    "tool_search",
    "webSearch",
    "imageView",
}
BRIDGE_COMMANDS = {
    "start",
    "center",
    "app",
    "title",
    "timeline",
    "queue",
    "menu",
    "cancel",
    "richcheck",
    "topics",
    "topic",
    "projects",
    "worktree",
    "tasks",
    "monitor",
    "answer",
    "plan",
    "permissions",
    "grant",
    "stop",
    "release",
    "new",
    "history",
    "last",
    "context",
    "compact",
    "nodes",
    "backend",
    "quota",
    "usage",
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
    activity: Activity = field(default_factory=Activity)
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
    usage_baseline: dict = field(default_factory=dict)
    quota: dict | None = None
    inputs: attachments.Inputs = field(default_factory=attachments.Inputs, repr=False)
    queue_card: int = 0  # Legacy /queue panel outside native-dialog mode.
    view: str = "progress"
    view_page: int = 0
    notice: str = ""
    stop_until: float = 0.0
    steer_prompt: int = 0
    pending_prompt: str = ""
    prompt_deadline: float = 0.0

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


class QueuedText(str):
    """Identity survives simultaneous identical pending inputs."""
    def __new__(cls, text, files=()):
        value = super().__new__(cls, text)
        value.files = files or getattr(text, "files", ())
        value.ref = secrets.token_hex(12)
        return value


class Bridge:
    def __init__(
        self,
        cfg,
        state,
        tg,
        pi_factory=Pi,
        *,
        codex_factory=Codex,
        agy_factory=Agy,
    ):
        self.cfg = cfg
        self.db = state
        self.tg = tg
        self.ui = Panels(tg)
        self.questions = QuestionInbox(self)
        self.last_timeline = []
        self.steer_prompts = {}
        self.old_steer = self.db.get("steer_cards", [])
        self.make_pi = pi_factory
        self.make_codex = codex_factory
        self.make_agy = agy_factory
        self.project = cfg.projects.get(state.get("project")) or next(
            iter(cfg.projects.values())
        )
        saved_backend = state.get("backend")
        default_backend = self.project.backend or cfg.backend
        self.backend_name = (
            saved_backend
            if saved_backend in cfg.backends
            else default_backend
            if default_backend in cfg.backends
            else cfg.backends[0]
        )
        self.catalog = Catalog()
        self._node_snapshot = None
        self.epoch = 0
        self.backend = None
        self.sid = None
        self.info = {}
        self.stats = {}
        self.quota_cache = None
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
        self.transcript = deque(maxlen=80)
        self.deferred = {}
        self.simple = state.get("simple", False)
        self.tg.simple = self.simple
        self.bot_id = self.tg.bot_id
        self.bot_username = ""
        self.active_chat = self.cfg.owner
        self.scope = (self.bot_id, self.active_chat)
        self.next_cleanup = 0.0
        self.last_activity = time.monotonic()
        self.last_result = None

    @property
    def pi(self):
        return getattr(self.backend, "raw", self.backend)

    def _active_backend_name(self) -> str:
        if self.backend:
            return self.backend.capabilities.name
        return self.backend_name

    def _backend_caps(self):
        if self.backend:
            return self.backend.capabilities
        if self.backend_name == "codex":
            return CODEX_CAPABILITIES
        if self.backend_name == "agy":
            return AGY_CAPABILITIES
        if self.backend_name == "claude":
            return CLAUDE_CAPABILITIES
        return PI_CAPABILITIES

    def _backend_label(self) -> str:
        return self._backend_caps().label

    def _new_backend(self, backend_name: str):
        if backend_name == "codex":
            return self.make_codex()
        if backend_name == "agy":
            return self.make_agy()
        if backend_name == "claude":
            return Claude()
        return PiBackend(self.make_pi())

    async def panel(self, text, rows=(), mid=None, *, blocks=None):
        return await self.ui.show(self.epoch, text, rows, mid, blocks=blocks)

    async def refresh_stats(self):
        if not self.backend or self.backend.dead:
            return
        with suppress(Refused, OSError):
            stats = await self.backend.get_stats()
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

    def _inspect_saved(self, project, file, backend_name, *, sid="", title=""):
        if backend_name == "codex":
            return inspect_codex(project, file, self.cfg.codex_home)
        if backend_name == "agy":
            return inspect_agy(
                project,
                file,
                self.cfg.agy_home,
                sid=sid,
                title=title or self.info.get("sessionName") or "",
            )
        return inspect(project, file)

    async def _session_nodes(self, limit=18, *, key_only=False):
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
        if self.file and self._active_backend_name() in ("pi", "codex"):
            with suppress(Refused, OSError, ValueError, TypeError, AttributeError, RecursionError):
                snapshot = self._node_snapshot
                if not (snapshot and snapshot.file == self.file and snapshot.sid == self.sid
                        and snapshot.project == self.project and snapshot.signature == sig(self.file.lstat())):
                    snapshot = await asyncio.to_thread(
                        self._inspect_saved, self.project, self.file, self._active_backend_name(),
                        sid=self.sid or "",
                    )
                    self._node_snapshot = snapshot
                if snapshot.sid == self.sid and snapshot.nodes:
                    return list(snapshot.nodes[-limit:])
        return list(self.recent_nodes)[-limit:]

    async def _verified_saved(self, project, file, backend_name, sid):
        """Read the current version for preview and recheck it under lease for grant/claim."""
        title = ""
        if backend_name == "agy":
            file = self.catalog._agy_file(self.cfg, sid)
            if not file.exists():
                rows = await self.catalog.list_async([project], cfg=self.cfg, backend="agy")
                matches = [row for row in rows if row.backend == "agy" and row.project == project and row.sid == sid]
                if len(matches) != 1 or not matches[0].signature:
                    raise Refused("无法确认 Agy 会话的最新版本，请刷新历史后重试。")
                return matches[0]
            cached = self.catalog.agy_cache.get((project.name, sid))
            if cached and cached.project == project and cached.file == file:
                title = cached.title
            else:
                title = "Agy 会话"
        current = await asyncio.to_thread(
            self._inspect_saved, project, file, backend_name, sid=sid, title=title
        )
        if current.sid != sid or not current.signature:
            raise Refused("无法确认原会话，请刷新历史后重试。")
        return current

    async def _check_handoff(self, item):
        current = await self._verified_saved(item.project, item.file, item.backend, item.sid)
        if (current.file, current.signature) != (item.file, item.signature):
            raise Refused("接手前会话已改变，请重新预览。")

    async def release(self, clean_exit=True, *, keep_lease=False):
        label = self._backend_label()
        if self.run:
            raise Refused(f"请先停止当前任务，等 {label} 确认后再释放或切换。")
        if self.compacting:
            raise Refused("正在压缩上下文，请等待完成或先取消压缩后再释放。")
        await self.questions.cancel()
        if self.pump and self.pump != asyncio.current_task():
            self.pump.cancel()
            with suppress(asyncio.CancelledError):
                await self.pump
        self.pump = None
        try:
            if self.backend:
                active_name = self._active_backend_name()
                safe = clean_exit and not self.backend.dead
                closed = await self.backend.close()
                if clean_exit and not (safe and closed):
                    raise Refused(f"{label} 未确认正常退出，未自动交接；请先核实历史。")
                if safe and closed and self.file and self._backend_caps().supports_handoff:
                    try:
                        item = await self._verified_saved(
                            self.project, self.file, active_name, self.sid
                        )
                    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                        log.warning("%s 会话已关闭，无法核实保存记录，未登记交接。", label)
                        return False
                    self.db.grant(item)
                    return True
            return False
        finally:
            if self.lease and not keep_lease:
                self.lease.close()
            self.backend = self.lease = self.file = self.sid = None
            self._node_snapshot = None
            self.info = {}
            self.stats = {}
            self.quota_cache = None
            self.compacted_estimate = None
            self.recent_nodes = []
            self.epoch += 1
            self.input = None
            self.deferred.clear()
            self.queue.clear()
            self.ui.keys.clear()

    async def connect(self, project, item=None, *, backend_name=None):
        if (
            item
            and self.backend
            and not self.backend.dead
            and self.project == project
            and self._active_backend_name() == item.backend
            and self.sid == item.sid
            and self.file == item.file
        ):
            return
        if self.run:
            raise Refused("运行中的任务不允许切换；可以只读查看历史。")
        if self.compacting:
            raise Refused("上下文正在压缩中，暂不允许切换会话。")
        target_backend = (
            item.backend
            if item
            else backend_name or project.backend or self.backend_name
        )
        if target_backend not in self.cfg.backends:
            raise Refused(f"当前配置未启用 {target_backend} 后端。")
        if item:
            if target_backend == "claude":
                raise Refused("Claude 暂不支持接手历史会话。")
            if item.project != project or not item.signature:
                raise Refused("会话已经变化，请重新预览。")
            if not self.db.released(item):
                raise Refused(
                    "尚未确认电脑已释放这段会话。请在电脑退出后执行 handoff，再点刷新。"
                )
        # Lock the destination before closing a healthy session. For a switch
        # within one project, keep the original descriptor across both CLIs.
        reuse = self.lease is not None and self.project.root == project.root
        lease = self.lease if reuse else self.db.lease(project.root)
        sid = item.sid if item else str(uuid.uuid4())
        try:
            if item and self.backend:
                await self._check_handoff(item)
            await self.release(keep_lease=reuse)
            backend = self._new_backend(target_backend)
            if item:
                # The previous CLI may have changed the target while closing.
                await self._check_handoff(item)
                self.db.claim(item)
            data = await backend.start(
                self.cfg, project, sid, item.file if item else None, lease
            )
        except BaseException:
            if lease is not self.lease:
                lease.close()
            raise
        self.backend = backend
        self.backend_name = target_backend
        self.lease = lease
        self.sid = str(data.get("sessionId") or sid)
        self.project = project
        self.info = data
        self.stats = {}
        self.quota_cache = None
        self.compacted_estimate = None
        self.recent_nodes = list(item.nodes[-8:]) if item else []
        sfile = data.get("sessionFile") or ""
        if sfile:
            self.file = Path(sfile)
        elif target_backend == "agy":
            self.file = self.catalog._agy_file(self.cfg, self.sid)
        else:
            self.file = None
        self.db.set("project", project.name)
        self.db.set("backend", target_backend)
        await self.refresh_stats()
        self.pump = asyncio.create_task(self.events(backend))

    async def ensure(self):
        if self.backend and self.backend.dead:
            raise Refused(f"{self._backend_label()} RPC 已断开，请先释放会话并核实状态。")
        if not self.backend:
            await self.connect(self.project, backend_name=self.backend_name)

    @property
    def _native_dialog(self):
        return hasattr(self, "hub") and self.hub.center(self.active_chat).native

    def _steer_label(self):
        if self._native_dialog:
            return "补充本轮"
        return "补充指令" if self._active_backend_name() in ("agy", "claude") else "纠正方向"

    def _home_status(self):
        if self.compacting:
            return "压缩上下文中", "压缩完成后才能发送新任务。"
        if self.run:
            if self.run.stopping:
                return "正在停止", "请等停止结果确认后再发消息。"
            if self.questions.waiting:
                return "等待回答", "请点问题卡上的选项，或按提示回复该卡。普通消息不会作为答案。"
            count = len(self.queue)
            hint = "队列已满，请稍后再发。" if count >= QUEUE_LIMIT else "新消息会排在当前任务之后。"
            return self.run.phase, f"已排队 {count}/{QUEUE_LIMIT} 条。{hint}\n/stop 请求停止并清空队列。"
        if self.backend and self.backend.dead:
            return "连接已断开", "请先用 /release 关闭会话，再核对历史记录。"
        if self.backend:
            return "空闲", "直接发消息继续对话。「新建任务」会另开会话。"
        return "空闲", "直接发消息，会在当前项目打开新会话。"

    def _project_choices(self, label):
        row = [B(label, "projects")]
        if self._backend_caps().supports_handoff:
            row.append(B("历史任务", "history"))
        elif len(self.cfg.backends) > 1:
            row.append(B("其他引擎历史", "history"))
        return row

    def _model_choices(self):
        prefix = "下个任务的" if self.run else ""
        return [B(prefix + "模型", "models"), B(prefix + "推理强度", "levels")]

    async def home(self, mid=None, note=""):
        if self.backend and not self.backend.dead and not self.run and not self.compacting:
            with suppress(Refused, OSError):
                self.info = await self.backend.get_state()
            await self.refresh_stats()
        state, hint = self._home_status()
        blocks = presentation.home_blocks(
            project=self.project.name,
            name=self.run.title if self.run else self.info.get("sessionName"),
            run_state=state,
            hint=hint,
            model=model_label(model_key(self.info.get("model"))) if self.backend else "",
            thinking=self.info.get("thinkingLevel"),
            plan=getattr(self.backend, "collaboration_mode", None) == "plan",
            ctx=self.current_context(self.run),
            deferred=bool(self.deferred),
            recent_nodes=await self._session_nodes(1, key_only=True),
            note=note,
            backend_label=self._backend_label(),
            quota=await self.current_quota(refresh=False),
        )
        rows = []
        if self.run:
            row = [B("刷新进度", "home")]
            if not self.run.stopping and not self.questions.waiting and self._backend_caps().supports_steer:
                row.append(B(self._steer_label(), "steer", self.run.id))
            rows.append(row)
        elif not self.compacting:
            rows.append(self._project_choices("新建任务"))
        if not self.compacting and not (self.backend and self.backend.dead):
            rows.append(self._model_choices())
        rows.append([*self.home_actions(), B("更多操作", "more")])
        text = "\n".join(plain(block) for block in blocks)
        return await self.panel(text, rows, mid, blocks=blocks)

    def home_actions(self):
        return []

    def project_actions(self):
        return []

    def more_actions(self):
        return []

    async def more(self, mid):
        caps = self._backend_caps()
        usage = [B("上下文用量", "context")]
        if caps.supports_account_quota:
            usage.append(B("账户额度", "quota"))
        rows = [usage]
        if self.backend:
            records = [B("会话节点", "nodes")]
            if caps.supports_recent_answer:
                records.append(B("最近答复", "last"))
            rows.append(records)
        idle = not self.run and not self.compacting
        if idle:
            settings = []
            if len(self.cfg.backends) > 1:
                settings.append(B(f"引擎：{caps.label}（切换）", "backends"))
            if self.backend and caps.supports_session_name:
                settings.append(B("任务改名" if caps.supports_handoff else "临时改名", "rename"))
            if settings:
                rows.append(settings)
        rows.extend(self.more_actions())
        display = [B("切换为富消息" if self.simple else "切换为简洁模式", "simple")]
        if idle and self.backend:
            display.append(B("释放给电脑" if caps.supports_handoff else "关闭会话", "release_check"))
        rows.extend([display, [B("返回控制台", "home")]])
        text = f"更多操作 · {self.project.name}\n当前引擎：{caps.label}。用 /permissions 查看执行权限。"
        if not idle:
            text += "\n任务结束后才能切换引擎或关闭会话。"
        return await self.panel(text, rows, mid)

    async def current_quota(self, *, refresh=False):
        if (
            not self.backend
            or self.backend.dead
            or not self.backend.capabilities.supports_account_quota
        ):
            return None
        with suppress(OSError, ValueError, TypeError, OverflowError, AttributeError):
            raw = await self.backend.get_account_quota(refresh=refresh)
            q = quota_summary(raw)
            if q is not None and (q.get("rows") or q.get("compact_line")):
                self.quota_cache = q
            return q
        return self.quota_cache

    async def quota_view(self, mid=None):
        if not self._backend_caps().supports_quota_display:
            enabled = [b for b in ("codex", "agy") if b in self.cfg.backends]
            if enabled:
                hint = " / ".join(f"/backend {b}" for b in enabled)
                raise Refused(f"当前引擎不支持 5h / 周额度；请先发 {hint} 切换后再查看。")
            raise Refused("当前配置未启用 Codex / Agy，不支持读取账户额度。")
        await self.ensure()
        quota = await self.current_quota(refresh=True)
        label = self._backend_label()
        lines = [f"{label} 账户额度 · {self.project.name}"]
        if not quota:
            lines.extend(["5h 额度：未上报", "周额度：未上报"])
        elif quota.get("error") and not quota.get("rows"):
            lines.extend(["5h 额度：未上报", "周额度：未上报", quota["error"]])
        else:
            if quota.get("plan"):
                lines.append(f"套餐：{quota['plan']}")
            for k, v in quota.get("rows") or []:
                lines.append(f"{k}：{v}")
        blocks = presentation.quota_panel_blocks(
            project=self.project.name,
            backend_label=label,
            quota=quota,
        )
        return await self.panel(
            "\n".join(lines),
            [[B("刷新额度", "quota"), B("控制台", "home")]],
            mid,
            blocks=blocks,
        )

    async def context_view(self, mid=None, note=""):
        if self.backend and not self.backend.dead:
            if not self.run and not self.compacting:
                with suppress(Refused, OSError):
                    self.info = await self.backend.get_state()
            await self.refresh_stats()
        caps = self._backend_caps()
        quota = (
            await self.current_quota(refresh=not self.run)
            if caps.supports_account_quota
            else None
        )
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
            else "由策略控制"
            if not caps.supports_auto_compaction_toggle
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
        ]
        if quota and quota.get("rows"):
            for k, v in quota["rows"]:
                lines.append(f"{k}：{v}")
        compact_hint = ""
        if caps.supports_compact:
            command = "/compact 或 /compact <保留重点>" if caps.supports_compact_instructions else "/compact"
            compact_hint = f"发送 {command} 可主动压缩上下文。"
            lines.append(compact_hint)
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
            quota=quota,
            compact_hint=compact_hint,
        )
        top_row = [B("刷新", "context")]
        if caps.supports_compact and not self.run and not self.compacting:
            top_row.insert(0, B("立即压缩上下文", "compact", style="primary"))
        if caps.supports_account_quota:
            top_row.append(B("账户额度", "quota"))
        rows = [top_row]
        if (
            caps.supports_auto_compaction_toggle
            and not self.run and not self.compacting
            and self.backend
            and not self.backend.dead
            and isinstance(auto_compact, bool)
        ):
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
        rows = (
            [[B("取消压缩", "abort_compact", style="danger")]]
            if self._backend_caps().supports_compact_cancel
            else []
        )
        return await self.ui.show(
            self.epoch,
            "\n".join(lines),
            rows,
            self.compact_card or None,
            blocks=blocks,
        )

    async def start_compact(self, instructions=""):
        if not self._backend_caps().supports_compact:
            raise Refused(f"{self._backend_label()} 暂不支持手动压缩上下文。")
        if instructions.strip() and not self._backend_caps().supports_compact_instructions:
            raise Refused(f"{self._backend_label()} 暂不支持自定义压缩指令，请直接发送 /compact。")
        if self.run:
            raise Refused("当前有任务运行中，请先等待完成或发送 /stop 后再压缩上下文。")
        if self.compacting:
            raise Refused("上下文正在压缩中，请稍候。")
        if not self.backend:
            raise Refused(
                "当前尚未连接任何会话，请先发消息开始任务或从「历史任务」继续已有会话后再压缩上下文。"
            )
        if self.backend.dead:
            raise Refused(f"{self._backend_label()} RPC 已断开，请先释放会话并核实状态。")
        with suppress(Refused, OSError):
            self.info = await self.backend.get_state()
        await self.refresh_stats()
        self.compacting = True
        self.compact_id = secrets.token_hex(10)
        self.compact_start = time.monotonic()
        self.compact_phase = f"已提交，等待 {self._backend_label()} 整理上下文"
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
        backend = self.backend
        self.compact_task = asyncio.create_task(
            self._run_compact(backend, self.compact_id, self.compact_instructions)
        )

    async def _run_compact(self, backend, compact_id, instructions):
        start = self.compact_start
        err_text = ""
        result = None
        try:
            result = await backend.compact(instructions, timeout=180)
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
            if self.backend is not backend:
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
                self.info = await backend.get_state()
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
        if not self._backend_caps().supports_compact_cancel:
            raise Refused(f"{self._backend_label()} 当前不支持中途取消压缩，请稍候完成。")
        if not self.backend or self.backend.dead:
            raise Refused("当前引擎已断开，无法确认压缩取消。")
        await self.backend.abort()
        self.compact_phase = "正在取消压缩..."
        with suppress(TelegramError):
            await self.show_compact_card()

    async def models(self, page=0, mid=None):
        await self.ensure()
        try:
            raw_models = await self.backend.get_available_models()
        except Refused as e:
            return await self.panel(
                str(e), [[B("重试", "models"), B("返回", "home")]], mid
            )
        recent = [tuple(x) for x in self.db.get("recent", [])]
        keep_order = self._active_backend_name() == "codex"
        options = sorted(
            raw_models,
            key=lambda x: (
                recent.index(x) if x in recent else len(recent),
                () if keep_order else x,
            ),
        )
        selected = model_key((await self.backend.get_state()).get("model"))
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
                else f"{self._backend_label()} 未返回可用模型，请检查服务器上的模型配置。"
            ),
            rows + [nav, [B("刷新", "models"), B("返回", "home")]],
            mid,
        )

    async def levels(self, mid):
        await self.ensure()
        if "model" in self.deferred:
            raise Refused("已预约更换模型；新模型生效后再选择其推理档位。")
        levels = await self.backend.get_available_thinking_levels()
        info = await self.backend.get_state()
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
            "当前模型不支持可调推理强度。" if not levels or levels == ["off"] else "选择推理强度",
            rows + [[B("返回", "home")]],
            mid,
        )

    async def configure(self, kind, value):
        if kind == "model":
            provider, mid = value
            info = await self.backend.set_model(provider, mid)
            recent = self.db.get("recent", [])
            self.db.set(
                "recent", ([list(value)] + [x for x in recent if x != list(value)])[:12]
            )
        else:
            m, level = value
            cur_info = await self.backend.get_state()
            if model_key(cur_info.get("model")) != tuple(
                m
            ) or level not in await self.backend.get_available_thinking_levels():
                raise Refused("模型或档位已变更，请重新选择。")
            info = await self.backend.set_thinking_level(level)
        self.info = info
        # A confirmed idle choice supersedes any pending choice for the next turn.
        self.deferred.clear()
        await self.refresh_stats()

    async def history(self, q="", page=0, mid=None):
        warning = ""
        if "claude" in self.cfg.backends:
            warning = "Claude 暂不支持历史会话查询和桌面交接。"
            if len(self.cfg.backends) == 1:
                return await self.panel(warning, [[B("控制台", "home")]], mid)
            warning += "以下仅列出其他引擎的会话。\n\n"
        try:
            found = await self.catalog.list_async(self.cfg.projects.values(), q, cfg=self.cfg)
        except Refused as exc:
            if not {"pi", "codex"}.intersection(self.cfg.backends):
                raise
            warning += f"部分历史暂不可用。{brief(exc)}\n\n"
            found = await asyncio.to_thread(
                self.catalog.list, self.cfg.projects.values(), q, cfg=self.cfg, include_agy_cache=False
            )
        multi = len(self.cfg.backends) > 1
        opts, page, pages = paginate(found, page, 5)
        rows = []
        lines = [f"历史任务　·　{len(found)} 条　{page + 1}/{pages}"]
        for n, s in enumerate(opts, 1):
            tag = f" [{backend_label(s.backend)}]" if multi else ""
            lines.append(
                f"{n}. {s.title}　·　{s.project.name}{tag}\n{stamp(s.modified)}　{brief(s.last, 55)}"
            )
            rows.append(
                [
                    B(
                        f"{n}　{s.title} · {s.project.name}{tag}",
                        "peek",
                        (s.project.name, s.file, s.sid, s.backend),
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
            warning + ("\n\n".join(lines) if opts else "没有符合条件的已保存任务。"), rows, mid
        )

    async def saved(self, arg):
        if len(arg) == 4:
            name, file, sid, backend = arg
        else:
            name, file, sid = arg
            backend = "pi"
        proj = self.cfg.projects[name]
        item = await self._verified_saved(proj, file, backend, sid)
        if item.file != file:
            raise Refused("记录已改变，请重新查找。")
        return item

    async def peek(self, arg, mid):
        s = await self.saved(arg)
        active = (self.backend and self.file == s.file and self.sid == s.sid
                  and self.project == s.project and not self.backend.dead)
        if active:
            status = "手机已接手"
        elif (not self.backend or self.project != s.project) and self.db.busy(
            s.project.root
        ):
            status = "项目正被占用，只读预览"
        else:
            status = "已交接，可继续" if self.db.released(s) else "未确认释放，只读预览"
        tag = f" · {backend_label(s.backend)}" if len(self.cfg.backends) > 1 else ""
        return await self.panel(
            f"{s.title}\n{s.project.name}{tag} · {stamp(s.modified)} · {status}\n\n"
            + ("\n".join(s.nodes[-10:]) or "暂无节点"),
            [
                # Keep the preview's signed version on the server-side button.
                [B("继续此任务", "resume", s, "primary"), B("刷新", "peek", arg)],
                [B("历史任务", "history")],
            ],
            mid,
        )

    async def switch_backend(self, target_backend, mid=None):
        norm = BACKEND_ALIASES.get(target_backend, target_backend)
        if norm not in self.cfg.backends:
            raise Refused(f"当前配置未启用 {target_backend} 后端。")
        if self.run:
            raise Refused("任务运行中，请先停止后再切换引擎。")
        if self.compacting:
            raise Refused("正在压缩上下文，请等待完成再切换引擎。")
        if self.backend and self._active_backend_name() == norm:
            return await self.home(mid)
        await self.release()
        self.backend_name = norm
        self.db.set("backend", norm)
        label = backend_label(norm)
        return await self.home(mid, f"已切换到 {label} 引擎，发消息即可新建会话。")

    async def action(self, b, mid):
        op, arg = b.op, b.arg
        if op == "home":
            self.input = None
            return await self.home(mid)
        if op == "more":
            return await self.more(mid)
        if op == "backends":
            if len(self.cfg.backends) < 2:
                return await self.home(mid)
            rows = [
                [
                    B(
                        ("✓ " if name == self._active_backend_name() else "")
                        + backend_label(name),
                        "set_backend",
                        name,
                    )
                ]
                for name in self.cfg.backends
            ]
            rows.append([B("返回", "home")])
            return await self.panel(
                "选择执行引擎。切换会关闭当前会话，新引擎不会继承对话上下文。",
                rows,
                mid,
            )
        if op == "set_backend":
            return await self.switch_backend(arg, mid)
        if op == "quota":
            return await self.quota_view(mid)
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
            self.info = await self.backend.set_auto_compaction(enabled)
            return await self.context_view(
                mid, "自动压缩已" + ("开启。" if enabled else "关闭。")
            )
        if op == "history":
            return await self.history(*(arg or ("", 0)), mid=mid)
        if op == "peek":
            return await self.peek(arg, mid)
        if op == "resume":
            s = arg if isinstance(arg, Saved) else await self.saved(arg)
            await self.connect(s.project, s)
            return await self.home(mid, "已接续原会话。")
        if op == "projects":
            if self.run or self.compacting:
                raise Refused("请等当前任务结束后再新建任务。")
            self.input = None
            page = int(arg) if type(arg) is int and arg >= 0 else 0
            names = list(self.cfg.projects.keys())
            opts, page, pages = paginate(names, page, 8)
            multi = len(self.cfg.backends) > 1
            start_idx = page * 8 + 1
            lines = [
                ("新建任务 1/2 · 选择项目" if multi else "新建任务 · 选择项目")
                + (f"　第 {page + 1}/{pages} 页" if pages > 1 else "")
            ]
            if self.backend:
                lines.append("新会话不会继承当前对话。若要继续，请返回控制台。")
            elif not multi:
                lines.append(f"点选项目后，用 {self._backend_label()} 打开新会话。")
            rows = []
            # Repeat the list only when Telegram may truncate a long button label.
            show_names = any(len(name) > 16 for name in opts)
            for offset, n in enumerate(opts):
                idx = start_idx + offset
                if show_names:
                    lines.append(f"{idx}. {n}")
                rows.append(
                    [
                        B(
                            f"{idx}. {n}",
                            "pick_project" if multi else "new",
                            n,
                        )
                    ]
                )
            nav = []
            if page:
                nav.append(B("‹ 上一页", "projects", page - 1))
            if page + 1 < pages:
                nav.append(B("下一页 ›", "projects", page + 1))
            if nav:
                rows.append(nav)
            rows.extend(self.project_actions())
            rows.append([B("返回控制台", "home")])
            return await self.panel("\n".join(lines), rows, mid)
        if op == "pick_project":
            pname = str(arg or "")
            if pname not in self.cfg.projects:
                raise Refused("项目未在配置中登记。")
            proj = self.cfg.projects[pname]
            default_b = proj.backend or self.backend_name
            rows = [
                [
                    B(
                        backend_label(bname) + ("（默认）" if bname == default_b else ""),
                        "new",
                        (pname, bname),
                        "primary" if bname == default_b else None,
                    )
                ]
                for bname in self.cfg.backends
            ]
            rows.append([B("返回项目", "projects"), B("控制台", "home")])
            return await self.panel(
                f"新建任务 2/2 · {pname}\n选择引擎后会打开新会话。",
                rows,
                mid,
            )
        if op == "new":
            if isinstance(arg, (list, tuple)) and len(arg) == 2:
                pname, bname = arg
                await self.connect(self.cfg.projects[pname], backend_name=bname)
            else:
                await self.connect(self.cfg.projects[arg])
            return await self.home(mid, "新会话已准备好。")
        if op == "models":
            return await self.models(arg or 0, mid)
        if op == "levels":
            return await self.levels(mid)
        if op in ("model", "level"):
            await self.ensure()
            if self.compacting:
                raise Refused("上下文正在压缩中，请完成后再调整设置。")
            if self.run:
                if op == "model":
                    self.deferred.pop("level", None)
                elif "model" in self.deferred:
                    raise Refused("已预约更换模型；新模型生效后再选择其推理档位。")
                self.deferred[op] = arg
                return await self.home(mid, "已预约，下次任务生效。")
            await self.configure(op, arg)
            return await self.home(mid, f"{self._backend_label()} 已确认设置。")
        if op == "search":
            self.input = ("search", None)
            return await self.panel(
                "请输入任务名或其中几个字。", [[B("取消", "home")]], mid
            )
        if op == "rename":
            if not self._backend_caps().supports_session_name:
                raise Refused(f"{self._backend_label()} 暂不支持任务改名。")
            await self.ensure()
            self.input = ("rename", self.sid)
            return await self.panel("新任务名是什么？", [[B("取消", "home")]], mid)
        if op == "release_check":
            if self.run or self.compacting or not self.backend:
                return await self.home(mid)
            handoff = self._backend_caps().supports_handoff
            detail = ("关闭后会核对保存记录，确认后才能在电脑接续。" if handoff
                      else "当前引擎不支持从历史接续，关闭后将无法继续这段对话。")
            return await self.panel(
                f"关闭 {self.project.name} 的当前会话？\n{detail}",
                [[B("取消", "more"), B("确认释放" if handoff else "确认关闭", "release", style="danger")]],
                mid,
            )
        if op == "release":
            self.input = None
            if not self.backend:
                return await self.home(mid, "当前没有需要关闭的会话。")
            caps = self._backend_caps()
            granted = await self.release()
            if granted:
                note = "会话已释放，可以回到电脑继续。"
            elif not caps.supports_handoff:
                note = f"{caps.label} 会话已关闭，暂不支持桌面交接。"
            else:
                note = "会话已关闭，无法核实保存记录，未登记交接。请检查历史任务。"
            return await self.home(mid, note)
        if op == "simple":
            self.simple = not self.simple
            self.tg.simple = self.simple
            self.db.set("simple", self.simple)
            return await self.home(mid)
        if op in ("nodes", "run_nodes"):
            if arg and (not self.run or self.run.id != arg):
                raise Refused("该任务已结束。")
            nodes = await self._session_nodes(24)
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
            if not self._backend_caps().supports_recent_answer:
                raise Refused(f"{self._backend_label()} 暂不支持读取最近答复，请查看原报告。")
            await self.ensure()
            msgs = await self.backend.get_messages()
            last = next(
                (
                    visible_content(m)
                    for m in reversed(msgs)
                    if m.get("role") == "assistant" and visible_content(m)
                ),
                None,
            )
            return await self.tg.result(last or "这段会话还没有公开答复。", self.simple)
        if op == "run_view":
            run_id, view, page = arg
            if not self.run or self.run.id != run_id or mid != self.run.card or self.run.stopping:
                raise Refused("本轮已结束或正在停止，请查看正式结果。")
            return await self._view_run(view, page)
        if op == "queue":
            return await self.queue_panel()
        if op in ("dequeue", "promote"):
            if self._native_dialog:
                r = self.run
                if not r or r.card != mid or r.id != arg[0] or r.view != "queue":
                    raise Refused("队列已变化，请重新查看。")
                try:
                    note = await self.take_queued(*arg, op == "promote")
                except Refused as exc:
                    return await self._view_run("queue", note=brief(exc, 120))
                if op == "promote":
                    return r.card  # supplement() already refreshed this very card
                return await self._view_run("queue", note=note)
            note = await self.take_queued(*arg, op == "promote")
            return await self.queue_panel(mid, note)
        if op == "timeline":
            if not self.run or self.run.id != arg:
                raise Refused("该轮任务已结束，请发 /timeline 查看最近操作。")
            return await self.timeline()
        if op == "steer":
            if not self.run or arg != self.run.id:
                raise Refused("任务已结束。")
            if (self.run.stopping or self.questions.waiting or not self._backend_caps().supports_steer
                    or (self._native_dialog and self.run.pending_prompt)):
                raise Refused("当前任务无法补充指令。")
            result = await self.tg.call("sendMessage", chat_id=self.active_chat,
                text="补充本轮 · 请回复这条消息。普通消息仍会排队，不会撤销已执行的操作。",
                reply_markup={"force_reply": True, "input_field_placeholder": "只补充当前任务"})
            self.tg._check_receipt(result, None)
            prompt = result["message_id"]
            self.old_steer = [*self.old_steer[-63:], prompt]
            self.db.set("steer_cards", self.old_steer)
            if self._native_dialog:
                await self._clear_steer_prompt(self.run)
                self.run.steer_prompt = prompt
            self.steer_prompts = {prompt: arg}
            return prompt
        if op == "stop" and self._native_dialog:
            if not self.run or self.run.id != arg or mid != self.run.card or self.run.stopping:
                raise Refused("本轮已结束或正在停止。")
            self.run.stop_until = time.monotonic() + 60
            return await self._view_run("confirm")
        if op == "confirm_stop":
            r = self.run
            run_id, deadline = arg
            if not r or r.id != run_id or mid != r.card or r.view != "confirm" or r.stop_until != deadline:
                raise Refused("停止确认已失效。")
            if time.monotonic() >= deadline:
                return await self._view_run("progress", note="停止确认已过期，任务继续运行。")
            return await self.stop(run_id)
        if op == "stop":
            return await self.stop(arg)
        raise Refused("不支持的操作。")

    async def update(self, u, album=()):
        target = private_route(u, self.cfg.allowlist)
        if not target:
            return
        cid, thread = target
        if thread != (self.scope[2] if len(self.scope) == 3 else 0):
            return
        cb = u.get("callback_query")
        msg = (cb or u)["message"]
        async with self.lock:
            self.last_activity = time.monotonic()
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
                # Telegram message IDs are scoped to a chat. Never reuse an
                # input prompt, deferred change or callback key across chats.
                self.input = None
                self.deferred.clear()
                self.queue.clear()
                self.ui.keys.clear()
                self.epoch += 1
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
                if await self.questions.on_callback(b, msg["message_id"]):
                    return
                return await self.action(b, msg["message_id"])
            if attachments.media(msg):
                return await self.media_message(msg, album)
            text = msg["text"].strip()
            reply = msg.get("reply_to_message", {})
            parent = reply.get("message_id")
            if parent in self.old_steer or str(reply.get("text", "")).startswith("补充本轮 ·"):
                key = self.steer_prompts.pop(parent, None)
                if (not self.run or self.run.id != key or self.run.stopping
                        or self.questions.waiting or not self.questions._own_card(reply)):
                    raise Refused("补充指令已失效，未作为新任务发送。")
                if text.startswith("/"):
                    if self._native_dialog:
                        await self._clear_steer_prompt(self.run)
                        return await self._view_run("progress", note="已取消补充。请单独发送命令。")
                    return await self.tg.card("已取消补充。请单独发送命令。")
                return await self._submit_supplement(text)
            if await self.questions.on_message(msg, text):
                return
            cmd, cmd_arg = parse_command(text, self.bot_username)
            if not cmd and self._native_dialog:
                text = attachments.with_quote(msg, text)
            if cmd == "start":
                commands = {"menu": "查看当前项目、任务状态和操作", "new": "选择项目，打开新会话"}
                if set(self.cfg.backends) - {"claude"}:
                    commands["history"] = "查找并接续历史任务（不含 Claude）"
                if getattr(getattr(self, "hub", None), "web", None):
                    commands["app"] = "打开网页对话中心"
                if hasattr(self, "hub"):
                    commands.update(center="打开对话中心，跨话题查看进度", title="修改当前对话名称")
                commands.update({
                    "timeline": "本轮计划、子任务与最近操作",
                    "tasks": "查看所有话题的任务和主机负载",
                    "stop": "请求停止当前任务并清空队列",
                    "answer": "回答本话题的当前问题",
                    "context": "查看上下文用量与统计",
                    "nodes": "查看重要会话节点",
                    "release": "关闭当前会话，支持交接时释放给电脑",
                    "monitor": "常驻监控卡，off 关闭",
                    "topics": "检查或开启私聊话题",
                    "topic": "创建话题：/topic 名称",
                    "projects": "选择项目或已发现的 Git 子项目",
                    "worktree": "为独立任务新建 Git 工作树",
                    "richcheck": "验证 Telegram 原生富消息",
                })
                if {"pi", "codex"}.intersection(self.cfg.backends):
                    commands["compact"] = "压缩当前会话上下文（Pi、Codex）"
                if set(self.cfg.backends) - {"claude"}:
                    commands["last"] = "最近答复（不含 Claude）"
                if "codex" in self.cfg.backends:
                    commands["plan"] = "Codex 计划模式，on 开启，off 恢复开发"
                if len(self.cfg.backends) > 1:
                    labels = " / ".join(backend_label(b) for b in self.cfg.backends)
                    commands["backend"] = f"切换执行引擎（{labels}）"
                if "codex" in self.cfg.backends or "agy" in self.cfg.backends:
                    commands["quota"] = "查看账户额度（5h / 周）"
                with suppress(TelegramError):
                    await self.tg.call(
                        "setMyCommands",
                        scope={"type": "chat", "chat_id": self.active_chat},
                        commands=[
                            {"command": k, "description": v}
                            for k, v in commands.items()
                        ],
                    )
            return await self.command(cmd, cmd_arg, text)

    async def media_message(self, msg, album):
        if not self._native_dialog:
            raise Refused("当前入口未启用附件接收。")
        if any(self.questions.targets_card(part) for part in (msg, *album)):
            raise Refused("问题卡只能使用原选项或文字作答，附件未提交。")
        if self.input or self.compacting:
            raise Refused("请先完成当前输入或压缩，附件未提交。")
        parents = {part.get("reply_to_message", {}).get("message_id") for part in (msg, *album)}
        parents.discard(None)
        if len(parents) > 1:
            raise Refused("附件的回复目标不一致，请分开发送。")
        text, files = attachments.collect([msg, *album])
        prompt = QueuedText(attachments.with_quote(msg, text), files)
        reply = msg.get("reply_to_message", {})
        parent = reply.get("message_id")
        if parent in self.old_steer or str(reply.get("text", "")).startswith("补充本轮 ·"):
            key = self.steer_prompts.pop(parent, None)
            if not self.can_supplement() or self.run.id != key or not self.questions._own_card(reply):
                raise Refused("本轮补充入口已失效，附件未发送。")
            return await self._submit_supplement(prompt)
        if any(m.get("reply_to_message", {}).get("message_id") in self.old_steer for m in album):
            raise Refused("附件的回复目标不一致，请重新选择。")
        # Captions, including slash-prefixed ones, never enter the command parser.
        return await self.submit_task(prompt)

    def can_supplement(self):
        return bool(self.run and not self.run.stopping and not self.run.pending_prompt
                    and not self.questions.waiting and self._backend_caps().supports_steer)

    def _queued_rows(self):
        lines = [f"后续任务 · {len(self.queue)}/{QUEUE_LIMIT}"]
        rows = []
        if self.run:
            for i, item in enumerate(self.queue, 1):
                lines.append(f"{i}. {brief(item, 110)}")
                if isinstance(item, QueuedText):
                    arg = (self.run.id, item.ref)
                    buttons = [B(f"取消第 {i} 条", "dequeue", arg)]
                    if self.can_supplement():
                        buttons.insert(0, B(f"提前补充第 {i} 条", "promote", arg))
                    rows.append(buttons)
        if not self.queue:
            lines.append("暂无排队消息。")
        return lines, rows

    async def queue_panel(self, mid=None, note=""):
        if self.run and self._native_dialog:
            return await self._view_run("queue", note=note)
        lines, rows = self._queued_rows()
        if note:
            lines.insert(1, note)
        prior = self.run.queue_card if self.run else None
        result = await self.panel("\n".join(lines), rows, mid or prior or None)
        if self.run:
            self.run.queue_card = result
        return result

    async def take_queued(self, run, ref, promote):
        if not self.run or self.run.id != run or self.run.stopping:
            raise Refused("本轮已结束或正在停止。")
        if promote and not self.can_supplement():
            raise Refused("请先完成问答或等待本轮回执。")
        index = next((i for i, q in enumerate(self.queue)
                      if isinstance(q, QueuedText) and q.ref == ref), None)
        if index is None:
            raise Refused("该消息已不在队列中。")
        item = self.queue[index]
        del self.queue[index]
        if not promote:
            return "已取消排队。"
        return await self.supplement(item)

    @staticmethod
    def _timeline_lines(r):
        return [*r.activity.lines(full=True), "最近操作",
                *(brief(m["display"], 110) for m in r.milestones)]

    async def timeline(self, page=0):
        if self.run and self._native_dialog:
            return await self._view_run("timeline", page)
        if self.run:
            lines = self._timeline_lines(self.run)
        else:
            lines = self.last_timeline or self.db.get("timeline", [])
        if not lines:
            return await self.tg.card("本话题暂无操作记录。")
        batch, index, count = paginate(lines, page, 14)
        return await self.tg.card(f"执行记录 · {index+1}/{count} 页\n" + "\n".join(batch)
                                  + (f"\n下一页 /timeline {index+2}" if index+1 < count else ""))

    async def command(self, cmd, cmd_arg, text):
        if cmd == "timeline":
            return await self.timeline(int(cmd_arg)-1 if cmd_arg.isdecimal() and len(cmd_arg) < 5 else 0)
        if cmd == "plan":
            if self._active_backend_name() != "codex":
                raise Refused("计划模式仅用于 Codex，请先选择 Codex 会话。")
            if self.run or self.compacting:
                raise Refused("本话题仍在运行，结束后再切换计划模式。")
            if cmd_arg not in ("on", "off"):
                return await self.tg.card(
                    "发送 /plan on 使用 Codex 原生计划模式，可接收结构化提问；确认计划后发 /plan off 恢复开发。"
                    "切换模式不会自动发送任务。"
                )
            await self.ensure()
            if not self.backend.model:
                raise Refused("请先在 /menu 选择一个 Codex 模型。")
            self.backend.collaboration_mode = "plan" if cmd_arg == "on" else "default"
            self.input = None
            return await self.home(note="下轮使用原生计划模式。" if cmd_arg == "on" else "下轮恢复默认开发模式。")
        if cmd in ("start", "menu", "cancel"):
            self.input = None
            return await self.home()
        if cmd == "backend":
            self.input = None
            if cmd_arg:
                return await self.switch_backend(cmd_arg.strip().lower())
            return await self.action(B("", "backends"), None)
        if cmd in ("quota", "usage"):
            self.input = None
            return await self.quota_view()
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
            mode = {
                "pi": "沿用本机工具和扩展权限，项目目录不提供系统隔离。",
                "codex": (
                    f"沙箱 {self.cfg.codex_sandbox}，审批策略 {self.cfg.codex_approval_policy}。"
                    "桥接层拒绝需要交互批准的请求。"
                ),
                "agy": "已开启跳过权限确认。" if self.cfg.agy_skip_permissions else "未开启跳过权限确认。",
                "claude": f"当前权限模式为 {self.cfg.claude_permission_mode}。",
            }[self._active_backend_name()]
            return await self.tg.card(
                f"当前为 {self._backend_label()} 原生权限模式。{mode}Telegram 不提供额外授权。"
            )
        if cmd == "queue":
            return await self.queue_panel()
        if cmd == "stop":
            if self.compacting and not self.run:
                return await self.abort_compact()
            return await self.stop(self.run.id if self.run else None)
        if cmd == "release":
            return await self.action(B("", "release"), None)
        if cmd == "last":
            self.input = None
            return await self.action(B("", "last"), None)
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
            if op == "rename" and self.sid == key and self.backend:
                new_name = brief(text, 80)
                await self.backend.set_session_name(new_name)
                self.info = await self.backend.get_state()
                return await self.home(note="任务名已更新。")
            raise Refused("原输入已失效，不会投递到其他任务。")
        return await self.submit_task(text)

    async def submit_task(self, text):
        if self.compacting:
            raise Refused("上下文正在压缩中，请稍候完成后再发送新任务。")
        if self.run:
            if self.run.stopping or len(self.queue) >= QUEUE_LIMIT:
                raise Refused("任务正在停止或等待队列已满。")
            self.queue.append(QueuedText(text))
            if self._native_dialog:
                r = self.run
                if r.view == "confirm":
                    # Never let a confirmation clear more inputs than were shown.
                    r.view = "progress"
                    r.notice = "队列已变化，停止操作需重新确认。"
                else:
                    r.notice = f"已排队 · 第 {len(self.queue)} 条，当前任务完成后依次处理。"
                await self.maybe_refresh_run(r, force=True)
                return r.card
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
        if getattr(self.backend, "collaboration_mode", None) == "plan":
            meta_parts.append("计划模式")
        if self.queue:
            meta_parts.append(f"排队 {len(self.queue)} 条")
        meta = " · ".join(meta_parts)
        phase = "正在停止" if r.stopping else "等待回答" if self.questions.waiting else r.phase
        count = r.usage.get("totalTokens")
        usage = "未上报" if count is None else f"{compact_tokens(count)} tokens"
        stats_lines = [f"用量 {usage}"]
        ctx = self.current_context(r)
        if ctx:
            stats_lines.append(f"上下文 {ctx['compact_line']}")
        if self._backend_caps().supports_quota_display:
            q = r.quota or self.quota_cache
            stats_lines.extend(presentation.quota_footer_lines(q))
        stats_line = "\n".join(stats_lines)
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

    async def _view_run(self, view, page=0, note=""):
        r = self.run
        if not r.stopping:
            r.view, r.view_page, r.notice = view, page, note
        return await self.show_run(r)

    def _native_rows(self, r):
        def view(label, name, page=0):
            return B(label, "run_view", (r.id, name, page))

        if r.stopping:
            return []
        if r.view == "confirm":
            return [[view("继续运行", "progress"),
                     B("确认停止", "confirm_stop", (r.id, r.stop_until), "danger")]]
        navigation = []
        if r.view != "progress":
            navigation.append(view("返回进度", "progress"))
        if r.view != "timeline":
            navigation.append(view("执行记录", "timeline"))
        if r.view != "queue" and self.queue:
            navigation.append(view(f"排队 {len(self.queue)} 条", "queue"))
        controls = []
        if (not self.questions.waiting and not r.pending_prompt
                and self._backend_caps().supports_steer):
            controls.append(B("补充本轮", "steer", r.id))
        controls.append(B("停止", "stop", r.id, "danger"))
        return [navigation, controls]

    async def _show_run_detail(self, r, meta, phase):
        # Telegram edits the original card. All periodic updates honour the
        # current view, and only the exact original run and queue IDs can mutate it.
        lines = [f"{self._backend_label()} · {phase}", meta]
        buttons = []
        if r.notice:
            lines.append(r.notice)
        if r.activity.supplement and r.view != "timeline":
            lines.append("补充指令 · " + r.activity.supplement)
        if r.view == "queue":
            queue_lines, buttons = self._queued_rows()
            lines.extend(queue_lines)
        elif r.view == "timeline":
            entries = self._timeline_lines(r)
            batch, page, count = paginate(entries, r.view_page, 12)
            lines.extend([f"执行记录 · {page + 1}/{count} 页", *batch])
            nav = []
            if page:
                nav.append(B("‹ 上页", "run_view", (r.id, "timeline", page-1)))
            if page+1 < count:
                nav.append(B("下页 ›", "run_view", (r.id, "timeline", page+1)))
            if nav:
                buttons.append(nav)
        else:
            lines.append(f"停止当前任务？将清空 {len(self.queue)} 条排队消息，已完成的操作不会撤销。")
        return await self.panel("\n".join(lines), buttons + self._native_rows(r), r.card)

    async def show_run(self, r):
        meta, phase, progress_info, stats_line = self._status_parts(r)
        native = self._native_dialog
        r.last_rendered = time.monotonic()
        r.dirty = False
        if native and r.card:
            if r.view == "confirm" and r.last_rendered >= r.stop_until:
                r.view = "progress"
                r.notice = "停止确认已过期，任务继续运行。"
            if r.view != "progress":
                return await self._show_run_detail(r, meta, phase)
        active_tool = None
        if r.active_tool_meta and not (native and self.questions.waiting):
            _, act_label, act_target = next(reversed(r.active_tool_meta.values()))
            active_tool = (act_label, act_target)
        label = self._backend_label()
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
            backend_label=label,
        )
        fallback = self.status(r)
        if progress := r.activity.lines():
            section = "\n".join(progress)
            blocks.insert(2, presentation.para(section))
            fallback += "\n\n" + section
        if r.public_summary:
            fallback += "\n思考摘要：" + r.public_summary
        if r.public_update:
            fallback += f"\n{label} 进展：" + r.public_update
        key_fallback = presentation.select_key_milestones(
            r.milestones, limit=4, exclude_keys=tuple(r.active_tools.keys())
        )
        if key_fallback:
            fallback += "\n\n最近关键动态：\n" + "\n".join(
                m["display"] for m in key_fallback
            )
        if native:
            if r.notice:
                blocks.insert(2, presentation.para(r.notice))
                fallback = r.notice + "\n" + fallback
            return await self.ui.show(
                self.epoch, fallback, self._native_rows(r), r.card or None, blocks=blocks,
            )
        run_btns = [B("查看节点", "run_nodes", r.id)]
        if not r.stopping:
            if self._backend_caps().supports_steer and not self.questions.waiting:
                run_btns.append(B(self._steer_label(), "steer", r.id))
            run_btns.append(B("停止", "stop", r.id, "danger"))
        details = [B("计划与操作记录", "timeline", r.id)]
        return await self.ui.show(
            self.epoch,
            fallback,
            [run_btns, details],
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

    def remember(self, who, text, receipt=""):
        # Volatile only. Never copy question requests, replies or raw tool events.
        if (getattr(getattr(self, "hub", None), "web", None) and text
                and not self.hub.center(self.active_chat).native):
            self.transcript.append(dict(who=who, text=clean(text)[:24000],
                                        at=time.time(), receipt=brief(receipt, 90)))

    async def _clear_steer_prompt(self, r):
        if r.steer_prompt:
            mid, r.steer_prompt = r.steer_prompt, 0
            self.steer_prompts.pop(mid, None)
            with suppress(TelegramError):
                await self.tg.call("deleteMessage", chat_id=self.active_chat, message_id=mid)

    async def _submit_supplement(self, text):
        if not self._native_dialog:
            return await self.tg.card(await self.supplement(text))
        r = self.run
        try:
            await self.supplement(text)
        except Refused as exc:
            await self._view_run("progress", note=brief(exc, 120))
        finally:
            await self._clear_steer_prompt(r)
        return r.card

    async def supplement(self, text):
        prompt = await self.run.inputs.prepare(self, text)
        if self._native_dialog:
            self.run.notice = ""
        try:
            receipt = await self.backend.steer(prompt)
        except (Refused, OSError):
            self.run.activity.supplement = "未确认，不重发"
            raise Refused("补充指令未确认，请核实原任务，不会自动重发。") from None
        note = receipt if isinstance(receipt, str) else "引擎已接收"
        self.run.activity.supplement = note
        self.run.add_milestone("↪ 补充指令 · " + note)
        self.remember("steer", text, note)
        await self.maybe_refresh_run(self.run, force=True)
        return note

    async def start_job(self, text):
        await self.ensure()
        settings, self.deferred = self.deferred, {}
        for k, v in settings.items():
            await self.configure(k, v)
        name = self.info.get("sessionName") or brief(text, 52) or "新任务"
        if not self.info.get("sessionName") and not self.info.get("messageCount"):
            with suppress(Refused, OSError):
                await self.backend.set_session_name(name)
            self.info["sessionName"] = name
        base_tokens = {}
        if isinstance(self.stats, dict) and isinstance(self.stats.get("tokens"), dict):
            raw_tok = self.stats["tokens"]
            base_tokens = {
                k: raw_tok[k]
                for k in ("input", "output", "cacheRead", "cacheWrite", "total")
                if type(raw_tok.get(k)) is int
            }
        # Quota probes run independently of prompts. Never stall task submission
        # or a terminal report on a separate CLI/network request.
        initial_quota = await self.current_quota(refresh=False)
        r = Run(
            secrets.token_hex(10),
            brief(name, 80),
            phase=f"已提交，等待 {self._backend_label()}",
            preview=self.cfg.preview and not self.simple,
            model=model_label(model_key(self.info.get("model"))),
            usage_baseline=base_tokens,
            quota=initial_quota,
        )
        if getattr(text, "files", ()):
            r.phase = f"接收 {len(text.files)} 个附件"
        r.card = await self.show_run(r)
        self.db.start(r.id, self.project.name, self.sid, r.card, scope=self.scope)
        self.run = r
        try:
            prompt = await r.inputs.prepare(self, text)
            if getattr(text, "files", ()):
                r.phase = f"已接收 {len(text.files)} 个附件，等待 {self._backend_label()}"
            response = await self.backend.start_turn(prompt)
        except OSError:
            await self.finish("中断，待核实", with_stats=False)
            await self.release(False)
            raise
        except Refused:
            if not self.backend or self.backend.dead:
                await self.finish("中断，待核实", with_stats=False)
                await self.release(False)
            else:
                r.inputs.close()
                self.run = None
                self.db.end(r.id, "未启动", cleanup="delete")
                self.ui.forget(r.card)
                await self.retire(r.id, r.card, "delete")
            raise
        self.remember("user", text, "已提交" if response.get("pending_id") else "请求已接收")
        if response.get("pending_id"):
            r.pending_prompt = response["pending_id"]
            r.prompt_deadline = time.monotonic() + 12
        elif response.get("handled"):
            await self.finish("已处理（未启动模型）")

    async def stop(self, key):
        r = self.run
        if not r or key != r.id:
            raise Refused("没有对应的运行中任务。")
        if r.stopping:
            raise Refused("停止请求已发出，请等待引擎确认。")
        r.stopping = True
        r.view, r.notice = "progress", ""
        self.steer_prompts.clear()
        r.add_milestone(f"■ 收到停止请求，等待 {self._backend_label()} 确认", key="stop")
        self.queue.clear()
        try:
            # Pi may be waiting inside an extension. Native Codex/Claude abort
            # revokes the question itself, so don't send an answer first.
            if self.questions.waiting and self._active_backend_name() == "pi":
                await self.questions.cancel()
            # Deliver the interruption before spending a network round trip on UI.
            await self.backend.abort()
        except (Refused, OSError):
            r.stopping = False
            r.add_milestone("⚠ 停止请求未确认，等待队列已清空。", key="stop")
            raise
        finally:
            if self.run is r:
                await self.questions.cancel()
                with suppress(TelegramError):
                    await self.show_run(r)

    async def tool(self, e):
        if not self.backend:
            return
        # Ordinary questions are separate from permission prompts.
        normalize = getattr(self.backend, "user_question", None)
        prompt = normalize(e) if normalize else None
        if prompt:
            await self.questions.offer(prompt)
        else:
            await self.backend.handle_ui_request(e)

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

    async def events(self, backend):
        while True:
            e = await backend.events.get()
            if not isinstance(e, dict):
                continue
            kind = e.get("type")
            async with self.lock:
                if self.backend is not backend:
                    return
                try:
                    if kind == "disconnected":
                        if self.run:
                            await self.finish("中断，待核实", False)
                        return
                    if kind == "pi_prompt_reply":
                        r = self.run
                        if r and r.pending_prompt and r.pending_prompt == e.get("id"):
                            r.pending_prompt = ""
                            if not e.get("ok"):
                                r.error = e["error"]
                                await self.finish("失败", False)
                            elif e.get("handled"):
                                await self.finish("已处理（未启动模型）")
                        continue
                    if kind == "user_question":
                        await self.questions.offer(e)
                        continue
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
                    if kind == "quota_updated":
                        q = await self.current_quota(refresh=False)
                        if self.run:
                            self.run.quota = q
                            await self.maybe_refresh_run(self.run)
                        continue
                    if kind == "usage_updated" and not self.run:
                        cu = e.get("contextUsage")
                        if isinstance(cu, dict):
                            self.compacted_estimate = None
                            if not isinstance(self.stats, dict):
                                self.stats = {}
                            self.stats["contextUsage"] = cu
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
                    if kind == "task_plan":
                        r.activity.steps(e.get("steps"))
                        r.dirty = True
                        await self.maybe_refresh_run(r)
                    elif kind == "subtask":
                        r.activity.worker(e.get("key"), e.get("label"), e.get("state"))
                        r.dirty = True
                        await self.maybe_refresh_run(r)
                    elif kind == "supplement":
                        r.activity.supplement = brief(e.get("state", ""), 40)
                        if self.transcript and self.transcript[-1]["who"] == "steer":
                            self.transcript[-1]["receipt"] = r.activity.supplement
                        r.dirty = True
                        await self.maybe_refresh_run(r)
                    elif kind == "turn_start":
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
                    elif kind == "background_wait":
                        count = e.get("count", 0)
                        r.phase = (
                            f"等待 {self._backend_label()} 后台任务（{count} 个）"
                            if count else f"等待 {self._backend_label()} 处理后台结果"
                        )
                        await self.maybe_refresh_run(r, force=True)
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
                    elif kind == "public_update":
                        r.public_update = brief(e.get("text", ""), 800)
                        if not r.active_tools:
                            r.phase = "正在生成回复"
                        await self.maybe_refresh_run(r)
                    elif kind == "preview":
                        if not r.active_tools and not r.stopping:
                            r.phase = "正在生成回复"
                        r.draft = (r.draft + str(e.get("text", "")))[:9000]
                    elif kind == "usage_updated":
                        had_total = r.usage.get("totalTokens") is not None
                        cu = e.get("contextUsage")
                        if isinstance(cu, dict):
                            self.compacted_estimate = None
                            r.context_usage = cu
                        tot = e.get("total")
                        if isinstance(tot, dict):
                            for src_k, base_k in (
                                ("input", "input"),
                                ("output", "output"),
                                ("cacheRead", "cacheRead"),
                                ("cacheWrite", "cacheWrite"),
                                ("totalTokens", "total"),
                            ):
                                if type(tot.get(src_k)) is int:
                                    r.usage[src_k] = max(
                                        0, tot[src_k] - r.usage_baseline.get(base_k, 0)
                                    )
                        first_total = (not had_total) and (
                            r.usage.get("totalTokens") is not None
                        )
                        await self.maybe_refresh_run(r, force=first_total)
                    elif kind in ("tool_execution_start", "tool_execution_end"):
                        tool = e.get("toolName") or ""
                        call_id = e.get("toolCallId") or ""
                        args = e.get("args") if isinstance(e.get("args"), dict) else {}
                        if kind.endswith("start") and tool in ("TodoWrite", "update_plan"):
                            r.activity.steps(args.get("todos", args.get("plan")))
                        if tool in ("subAgentActivity", "Agent", "Task") and call_id:
                            state = "running" if kind.endswith("start") else ("failed" if e.get("isError") else "completed")
                            r.activity.worker(call_id, args.get("description"), state)
                        is_nested = bool(e.get("parentToolCallId"))
                        is_readonly = bool(e.get("readonly")) or (tool in READONLY_TOOLS)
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
                                (brief(m.get("errorMessage") or "", 200) or "模型返回错误")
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
                        if type(e.get("turns")) is int and e["turns"] >= 0:
                            r.turns = e["turns"]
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
                    log.error("事件处理出现未预期异常：%s", type(exc).__name__)
                    if kind == "disconnected":
                        return

    async def finish(self, status, with_stats=True):
        r = self.run
        if not r:
            return
        await self.questions.cancel()
        await self._clear_steer_prompt(r)
        if r.queue_card:
            self.ui.forget(r.queue_card)
            with suppress(TelegramError):
                await self.tg.call("deleteMessage", chat_id=self.active_chat, message_id=r.queue_card)
        self.db.end(r.id, status, cleanup="uncertain")
        self.ui.forget(r.card)
        if status != "已完成":
            self.queue.clear()
        if r.stopping:
            if status == "已停止":
                note = "■ 引擎已确认停止。"
            elif status == "已完成":
                note = "停止请求送达时任务已正常结束。"
            else:
                note = "停止请求未获确认。"
            r.add_milestone(note, key="stop")
        r.public_summary = r.public_update = r.draft = r.last_draft = ""
        try:
            stats = {}
            if with_stats and self.backend and not self.backend.dead:
                with suppress(Refused, OSError):
                    self.info = await self.backend.get_state()
                    sfile = self.info.get("sessionFile") or ""
                    if sfile and not self.file:
                        self.file = Path(sfile)
                await self.refresh_stats()
                stats = self.stats if isinstance(self.stats, dict) else {}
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
            caps = self._backend_caps()
            quota = r.quota or self.quota_cache
            if with_stats and caps.supports_quota_display and self.backend and not self.backend.dead:
                refreshed = await self.current_quota(refresh=False)
                if refreshed is not None:
                    quota = refreshed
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
                quota=quota,
                show_quota=caps.supports_quota_display,
                completed_label=caps.completed_label,
                supports_compact=caps.supports_compact,
            )
            try:
                await self.tg.send_blocks(blocks)
            except (TelegramError, ValueError):
                self.queue.clear()
                status += "，结果投递未确认"
                self.db.end(r.id, status, cleanup="uncertain")
                await self.retire(r.id, r.card, "uncertain")
                return
            self.db.end(r.id, status, cleanup="delete")
            await self.retire(r.id, r.card, "delete")
        finally:
            if self.run is r:
                r.inputs.close()
                self.remember("agent", r.answer or r.error or status, status)
                self.run = None
                self.last_activity = time.monotonic()
                self.last_result = (status, r.title, int(self.last_activity - r.start), time.time())
                self.steer_prompts.clear()
                self.last_timeline = [status, *r.activity.lines(full=True),
                                      *(brief(m["display"], 110) for m in r.milestones)]
                self.db.set("timeline", r.activity.record(r.milestones, r.turns, status))
        if self.queue:
            text = self.queue.popleft()
            try:
                await self.start_job(text)
            except Refused as e:
                self.queue.clear()
                await self.tg.card("下一条任务未确认启动，已停止队列：" + str(e))
            except (OSError, TelegramError):
                self.queue.clear()
                await self.tg.card("下一条任务未确认启动，已停止队列，请核实状态。")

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

    async def maintenance(self):
        r = self.run
        if r and r.pending_prompt:
            if self.questions.waiting:
                # Human time is governed by the question's own deadline.
                r.prompt_deadline = time.monotonic() + 14
            elif time.monotonic() >= r.prompt_deadline:
                r.error = "Pi 未确认提问后的启动状态，不会重试。"
                await self.finish("中断，待核实", False)
                await self.release(False)
        await self.questions.expire()
        if time.monotonic() >= self.next_cleanup:
            await self.sweep_process_cards()

    async def tick(self):
        while True:
            await asyncio.sleep(2)
            try:
                async with self.lock:
                    await self.maintenance()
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
            await self.questions.cancel()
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
                await self._clear_steer_prompt(r)
                r.inputs.close()
                self.run = None
                self.db.end(r.id, "中断，待核实", cleanup="interrupt")
                self.ui.forget(r.card)
                await self.retire(r.id, r.card, "interrupt")
            await self.release(not interrupted and (not self.backend or not self.backend.dead))

    async def dispatch(self, update):
        if not self.db.accept(update):
            return
        try:
            await self.update(update)
        except Refused as e:
            await self.tg.card(str(e))
        except (OSError, ValueError, KeyError, TypeError):
            await self.tg.card("操作未完成，请刷新并核实状态。")

    async def serve(self):
        # Keep the public entry point; only this hub owns the Bot API offset.
        from .topics import TopicHub

        await TopicHub(self).serve()
