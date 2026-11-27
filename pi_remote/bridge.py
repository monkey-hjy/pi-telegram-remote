import asyncio
import json
import logging
import secrets
import time
import uuid
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from . import file_access as fs
from . import presentation, workspace
from .config import Refused
from .file_controls import FileControls, Ticket
from .rich import payload
from .rpc import Pi
from .sessions import Catalog, inspect
from .telegram import TelegramError
from .text import PRIVATE, SECRET, brief, clean, public_texts, visible_content
from .ui import Button as B
from .ui import Panels, paginate

log = logging.getLogger(__name__)


def stamp(t):
    return time.strftime("%m-%d %H:%M", time.localtime(t))


def duration(s):
    return f"{int(s) // 60:02d}:{int(s) % 60:02d}"


def model_key(m):
    return (m.get("provider", ""), m.get("id", "")) if isinstance(m, dict) else ("", "")


def model_label(m):
    return " / ".join(filter(None, m)) or "未选择"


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
    nodes: deque = field(default_factory=lambda: deque(maxlen=24))
    seen: set = field(default_factory=set)
    waiting_since: float = 0
    waited: float = 0
    progress: tuple | None = None
    progress_label: str = "工具进度"
    expected_tools: set = field(default_factory=set)
    done_tools: set = field(default_factory=set)
    model: str = ""
    public_summary: str = ""
    public_update: str = ""
    summary_rendered: float = 0.0


@dataclass
class Pending:
    run_id: str
    plan: workspace.Edit
    expiry: float
    card: int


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
        self.file = None
        self.lease = None
        self.pump = None
        self.timer = None
        self.lock = asyncio.Lock()
        self.run = None
        self.input = None
        self.pending = {}
        self.authorized = {}
        self.queue = deque()
        self.deferred = {}
        self.simple = state.get("simple", False)
        self.tg.simple = self.simple
        self.scope = (self.tg.bot_id, self.cfg.owner)
        self.next_cleanup = 0.0
        self.files = FileControls(self)

    async def panel(self, text, rows=(), mid=None, *, blocks=None):
        return await self.ui.show(self.epoch, text, rows, mid, blocks=blocks)

    async def release(self, clean_exit=True):
        if self.run:
            raise Refused("请先停止当前任务，等 Pi 确认后再释放或切换。")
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
        self.file = Path(data["sessionFile"])
        self.db.set("project", project.name)
        self.pump = asyncio.create_task(self.events(pi))

    async def ensure(self):
        if self.pi and self.pi.dead:
            raise Refused("Pi RPC 已断开，请先释放会话并核实状态。")
        if not self.pi:
            await self.connect(self.project)

    async def home(self, mid=None, note=""):
        model = model_label(model_key(self.info.get("model")))
        name = brief(self.info.get("sessionName") or "新任务", 64)
        mode = (
            "受信工作区"
            if self.project.trusted
            else "审批后可改工作树"
            if self.project.writable
            else "项目内只读"
        )
        text = f"Pi 控制台　·　{self.project.name}\n{name}　｜　{self.run.phase if self.run else '空闲'}\n模型：{model}\n推理：{self.info.get('thinkingLevel', '—')}　｜　{mode}"
        if self.deferred:
            text += "\n有设置将在下个任务生效。"
        if note:
            text += "\n\n" + note
        return await self.panel(
            text,
            [
                [B("模型", "models"), B("推理强度", "levels")],
                [B("历史任务", "history"), B("会话节点", "nodes")],
                [B("新建任务", "projects"), B("任务改名", "rename")],
                [B("最近答复", "last"), B("释放给电脑", "release")],
                [B("文件权限", "fs-manage")],
                [B("切换为富消息" if self.simple else "切换为简洁模式", "simple")],
            ],
            mid,
        )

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
            + ("\n".join(s.nodes[-8:]) or "暂无节点"),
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
        if op == "nodes":
            if arg and (not self.run or self.run.id != arg):
                raise Refused("该任务已结束。")
            if self.run:
                nodes = list(self.run.nodes)
            elif self.file and self.file.exists():
                nodes = inspect(self.project, self.file).nodes
            else:
                nodes = []
            return await self.panel(
                "会话节点\n" + ("\n".join(nodes[-18:]) or "暂无记录。"),
                [[B("控制台", "home")]],
                None if arg else mid,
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
        if op.startswith("fs-"):
            return await self.files.action(op, arg, mid)
        if op == "approval-detail":
            a = self.pending.get(arg[1])
            if not self.run or not a or a.run_id != self.run.id or a.card != mid:
                raise Refused("审批已失效。")
            return await self.approval_view(arg, a, True)
        if op in ("allow", "deny"):
            return await self.decision(arg, op == "allow")
        raise Refused("不支持的操作。")

    async def update(self, u):
        async with self.lock:
            cb = u.get("callback_query")
            msg = (cb or {}).get("message", {}) if cb else u.get("message", {})
            author = (cb or msg).get("from", {})
            chat = msg.get("chat", {})
            if (
                author.get("id") != self.cfg.owner
                or chat.get("id") != self.cfg.owner
                or chat.get("type") != "private"
                or author.get("is_bot")
            ):
                return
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
                # Do not authorize an approval if Telegram can no longer confirm this interaction.
                await self.tg.call("answerCallbackQuery", callback_query_id=cb["id"])
                return await self.action(b, msg["message_id"])
            text = (msg.get("text") or "").strip()
            if not text:
                return
            if text == "/start":
                commands = {
                    "menu": "打开控制台",
                    "history": "找历史任务",
                    "new": "新建任务",
                    "stop": "停止当前任务",
                    "release": "释放给电脑",
                    "richcheck": "验证 Telegram 原生富消息",
                    "permissions": "管理或撤销文件权限",
                    "grant": "主动授权目录",
                }
                with suppress(TelegramError):
                    await self.tg.call(
                        "setMyCommands",
                        scope={"type": "chat", "chat_id": self.cfg.owner},
                        commands=[
                            {"command": k, "description": v}
                            for k, v in commands.items()
                        ],
                    )
            if text in ("/start", "/menu", "/cancel"):
                self.input = None
                return await self.home()
            if text == "/richcheck":
                try:
                    verdict = (await self.tg.richcheck()).note
                except TelegramError as e:
                    verdict = f"自检未确认（Telegram {e.code}）；没有重发测试样本。"
                return await self.tg.card(verdict)
            if text == "/permissions":
                self.input = None
                return await self.files.management()
            if text == "/grant":
                return await self.files.action("fs-new", None, None)
            if text.startswith("/grant "):
                self.input = None
                return await self.files.direct(text[7:].strip())
            if text == "/stop":
                return await self.stop(self.run.id if self.run else None)
            if text == "/release":
                return await self.action(B("", "release"), None)
            if text == "/new":
                return await self.action(B("", "projects"), None)
            if text == "/history" or text.startswith("/history "):
                return await self.history(text[8:].strip())
            if text.startswith(("继续：", "继续:")):
                self.input = None
                return await self.history(text[3:].strip())
            if SECRET.search(text) or PRIVATE.search(text):
                raise Refused("内容中含疑似凭据；没有转发给 Pi。请先移除。")
            if self.input and self.input[0] == "fs-path":
                _, scope = self.input
                self.input = None
                if scope != self.files.scope():
                    raise Refused("项目已切换，请重新授权。")
                return await self.files.direct(text)
            if text.startswith(("/", "!")):
                raise Refused("不转发终端命令；请用 /menu 或发送自然语言任务。")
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
                    return await self.tg.card(
                        "Pi 已接到纠正方向，将在下一个可介入的节点处理。"
                    )
                raise Refused("原输入已失效，不会投递到其他任务。")
            if self.run:
                if self.run.stopping or len(self.queue) >= 5:
                    raise Refused("任务正在停止或等待队列已满。")
                self.queue.append(text)
                return await self.tg.card(
                    f"排在当前任务之后：第 {len(self.queue)} 条。"
                )
            await self.start_job(text)

    def status(self, r):
        now = time.monotonic()
        waiting = r.waited + (now - r.waiting_since if r.waiting_since else 0)
        phase = "正在停止" if r.stopping else "等待审批" if self.pending else r.phase
        count = r.usage.get("totalTokens")
        usage = "未上报" if count is None else f"{count:,}"
        bar = ""
        if r.progress:
            done, total = r.progress
            n = done * 8 // total
            bar = f"　{r.progress_label} {done}/{total} " + ("━" * n + "░" * (8 - n))
        text = f"● {r.title}\n{self.project.name}　·　第 {r.turns} 轮\n{phase}{bar}\n耗时 {duration(now - r.start)}　·　tokens {usage}"
        if waiting:
            text += "　·　等审批 " + duration(waiting)
        return text

    async def show_run(self, r):
        status = self.status(r)
        blocks = presentation.working(r.title, status, r.public_summary, list(r.nodes))
        if r.public_update:
            blocks.append(presentation.para("Pi 进展：" + r.public_update))
        fallback = (
            status
            + (("\n思考摘要：" + r.public_summary) if r.public_summary else "")
            + (("\nPi 进展：" + r.public_update) if r.public_update else "")
        )
        return await self.ui.show(
            self.epoch,
            fallback,
            [
                [
                    B("查看节点", "nodes", r.id),
                    B("纠正方向", "steer", r.id),
                    B("停止", "stop", r.id, "danger"),
                ]
            ],
            r.card or None,
            blocks=blocks,
        )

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
        except (Refused, OSError):
            # Acceptance is ambiguous on a lost response. Do not reuse this worker or replay the prompt.
            await self.finish("中断，待核实", with_stats=False)
            await self.release(False)
            raise
        if response.get("disposition") == "handled":
            await self.finish("已处理（未启动模型）")

    async def stop(self, key):
        r = self.run
        if not r or key != r.id:
            raise Refused("没有对应的运行中任务。")
        r.stopping = True
        self.queue.clear()
        await self.expire_grants(True)
        for aid in list(self.pending):
            await self.decision((r.id, aid), False, "停止任务")
        with suppress(TelegramError):
            await self.show_run(r)
        await self.pi.ask("abort")  # Only agent_settled confirms termination.

    async def tool(self, e):
        rid = e.get("id")
        method = e.get("method")
        r = self.run
        if not rid or method not in ("input", "confirm", "select", "editor"):
            return
        if method != "input" or e.get("title") != "PI_REMOTE_TOOL_V1":
            await self.pi.send(
                {"type": "extension_ui_response", "id": rid, "cancelled": True}
            )
            return
        if not r or r.stopping or rid in r.seen:
            return await self.pi.answer(rid, False, "过期或重复请求。")
        r.seen.add(rid)
        deadline = e.get("_received", time.monotonic()) + 300
        try:
            src = e.get("placeholder", "")
            if not isinstance(src, str) or len(src) > 65536:
                raise Refused("工具参数过长。")
            req = json.loads(src)
            op = req["op"]
            args = req["args"]
            if not isinstance(args, dict):
                raise Refused("工具参数无效。")
            if op == "fs":
                return await self.files.begin(rid, args, deadline)
            if op == "apply":
                await self.expire_grants()
                grant = self.authorized.pop(args.get("grant"), None)
                if (
                    not grant
                    or grant.run_id != r.id
                    or time.monotonic() >= grant.expiry
                    or self.pi.dead
                ):
                    raise Refused("授权已失效，未写入。")
                if isinstance(grant, Ticket):
                    return await self.files.redeem(rid, grant)
                ok = False
                try:
                    fs.policy(
                        self.cfg,
                        self.project,
                        fs.canonical(self.project, grant.plan.path),
                        "write",
                        reviewed=True,
                    )
                    workspace.apply(self.project, grant.plan)
                    ok = True
                    result = "已批准并写入隔离工作树"
                except (ValueError, OSError) as exc:
                    result = (
                        str(exc)
                        if isinstance(exc, Refused)
                        else "写入结果待核实，不重试"
                    )
                self.db.decision(r.id, result)
                self.db.untrack_card(grant.card)
                r.nodes.append(result + "：" + brief(grant.plan.path, 60))
                try:
                    await self.pi.answer(rid, ok, result)
                finally:
                    with suppress(TelegramError):
                        await self.panel(
                            f"{result}\n{self.project.name} · {grant.plan.path}",
                            [],
                            grant.card,
                        )
                return
            if op != "replace" or len(self.pending) >= 4:
                raise Refused("不允许的工具或待审批过多。")
            target = fs.canonical(self.project, args.get("path"))
            fs.policy(self.cfg, self.project, target, "write", reviewed=True)
            plan = workspace.prepare(self.project, args)
            key = (r.id, rid)
            a = Pending(r.id, plan, deadline, 0)
            a.card = await self.approval_view(key, a)
            self.pending[rid] = a
            self.db.track_card(a.card)
            if not r.waiting_since:
                r.waiting_since = time.monotonic()
            r.nodes.append("等待审批：" + brief(plan.path, 65))
        except (OSError, ValueError, KeyError, TypeError, TelegramError) as exc:
            await self.pi.answer(
                rid,
                False,
                str(exc)
                if isinstance(exc, Refused)
                else "无法安全读取、展示或审批该请求。",
            )

    async def approval_view(self, key, a, expanded=False):
        remaining = max(0, int(a.expiry - time.monotonic()))
        if not remaining:
            raise Refused("审批已过期。")
        diff = a.plan.diff
        short = len(diff) < 480
        body = (
            f"🟠 等你批准　·　修改一个文件\n{self.project.name}　｜　{self.run.title}\n目标：{a.plan.path}\n"
            f"仅改隔离工作树；不提交、不推送、不部署。剩余 {duration(remaining)}。"
        )
        blocks = presentation.panel_blocks(body)
        actions = []
        if short or expanded:
            blocks.append({"type": "pre", "language": "diff", "text": clean(diff)})
            body += "\n\n" + diff
            actions.append(B("仅允许这一次", "allow", key, "success"))
        else:
            body += "\n有较长差异；请先查看完整改动，再决定是否允许。"
            blocks = presentation.panel_blocks(body)
            actions.append(B("查看完整差异", "approval-detail", key, "primary"))
        actions.append(B("拒绝", "deny", key, "danger"))
        return await self.panel(
            body,
            [actions, [B("停止任务", "stop", key[0])]],
            a.card or None,
            blocks=blocks,
        )

    async def decision(self, key, allow, reason="拒绝"):
        run_id, rid = key
        a = self.pending.get(rid)
        r = self.run
        if not a or not r or a.run_id != run_id or r.id != run_id:
            raise Refused("审批已处理或属于其他任务。")
        if allow and isinstance(a, Ticket) and a.needs_preview and not a.manifest:
            raise Refused("请先检查本次操作的目录范围。")
        del self.pending[
            rid
        ]  # Consume before side effects, even if reply delivery fails.
        if not self.pending and r.waiting_since:
            r.waited += time.monotonic() - r.waiting_since
            r.waiting_since = 0
        grant = None
        result = reason
        if time.monotonic() >= a.expiry:
            result = "已超时，未执行"
        elif self.pi.dead or r.stopping:
            result = "运行已停止，不执行"
        elif allow:
            # Second phase: only the still-live, waiting extension can redeem this nonce.
            # A delayed tap after a Pi-side cancellation can never write by itself.
            grant = secrets.token_urlsafe(24)
            a.expiry = min(a.expiry, time.monotonic() + 30)
            self.authorized[grant] = a
            result = "已批准，等待 Pi 确认"
        self.db.decision(r.id, result)
        if not grant:
            self.db.untrack_card(a.card)
        r.nodes.append(result + "：" + brief(a.plan.path, 60))
        try:
            if not self.pi.dead:
                await self.pi.answer(rid, bool(grant), grant or result)
        finally:
            with suppress(TelegramError):
                await self.panel(
                    f"{result}\n{self.project.name} · {a.plan.path}", [], a.card
                )

    async def expire_grants(self, all_grants=False):
        for nonce, a in list(self.authorized.items()):
            if all_grants or time.monotonic() >= a.expiry:
                del self.authorized[nonce]
                if a.card:
                    self.db.untrack_card(a.card)
                    with suppress(TelegramError):
                        await self.panel("授权已失效，未执行。", [], a.card)

    async def events(self, pi):
        while True:
            e = await pi.events.get()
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
                    r = self.run
                    if not r:
                        continue
                    if kind == "turn_start":
                        r.turns += 1
                        r.phase = "生成答复"
                        r.draft = ""
                        r.public_summary = ""
                        r.progress = None
                        r.expected_tools.clear()
                        r.done_tools.clear()
                        r.nodes.append(f"第 {r.turns} 轮开始")
                    elif kind == "thinking_started":
                        r.phase = "模型正在思考"
                    elif kind == "public_summary":
                        r.public_summary = brief(e.get("text", ""), 800)
                        if (
                            r.public_summary
                            and time.monotonic() - r.summary_rendered >= 2
                        ):
                            r.summary_rendered = time.monotonic()
                            await self.show_run(r)
                    elif kind == "preview":
                        r.draft = (r.draft + e.get("text", ""))[:9000]
                    elif kind in ("tool_execution_start", "tool_execution_end"):
                        tool = e.get("toolName", "")
                        label = {
                            "project_list": "列出目录",
                            "project_read": "读取文件",
                            "project_replace": "拟议修改",
                            "project_fs": "文件操作",
                        }.get(tool, "项目工具")
                        r.phase = (
                            (
                                label
                                + " "
                                + brief((e.get("args") or {}).get("path", ""), 60)
                            )
                            if kind.endswith("start")
                            else label
                            + ("：失败或被拒绝" if e.get("isError") else "：结束")
                        )
                        r.phase = r.phase.strip()
                        r.nodes.append(r.phase)
                        if r.expected_tools:
                            if (
                                kind.endswith("end")
                                and e.get("toolCallId") in r.expected_tools
                            ):
                                r.done_tools.add(e["toolCallId"])
                            r.progress = (len(r.done_tools), len(r.expected_tools))
                            r.progress_label = "本轮工具"
                        else:
                            r.progress = None
                    elif kind == "tool_execution_update":
                        progress = (e.get("partialResult") or {}).get("details", {})
                        done = progress.get("completed")
                        total = progress.get("total")
                        if (
                            type(done) is int
                            and type(total) is int
                            and 0 <= done <= total
                            and total > 0
                        ):
                            r.progress = (done, total)
                            r.progress_label = "工具进度"
                    elif kind == "message_end":
                        m = e.get("message", {})
                        if m.get("role") == "assistant":
                            r.error = (
                                brief(m.get("errorMessage") or "模型返回错误", 200)
                                if m.get("stopReason") == "error"
                                else ""
                            )
                            if m.get("model") and m.get("provider"):
                                r.model = model_label((m["provider"], m["model"]))
                            has_tools = isinstance(m.get("content"), list) and any(
                                isinstance(part, dict)
                                and part.get("type") == "toolCall"
                                for part in m["content"]
                            )
                            t, commentary = public_texts(m)
                            if commentary:
                                r.public_update = brief(commentary, 360)
                            if t:
                                if has_tools or m.get("stopReason") == "toolUse":
                                    r.public_update = brief(t, 360)
                                else:
                                    r.answer = t
                            if isinstance(m.get("content"), list):
                                r.expected_tools = {
                                    part["id"]
                                    for part in m["content"]
                                    if isinstance(part, dict)
                                    and part.get("type") == "toolCall"
                                    and part.get("id")
                                }
                                r.done_tools.clear()
                            use = m.get("usage") or {}
                            for k in (
                                "input",
                                "output",
                                "cacheRead",
                                "cacheWrite",
                                "totalTokens",
                            ):
                                if type(use.get(k)) is int:
                                    r.usage[k] = r.usage.get(k, 0) + use[k]
                    elif kind.startswith(("auto_compaction_", "auto_retry_")):
                        r.phase = (
                            "上下文压缩" if "compaction" in kind else "自动重试"
                        ) + ("开始" if kind.endswith("start") else "结束")
                        r.nodes.append(r.phase)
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

    async def finish(self, status, with_stats=True):
        r = self.run
        if not r:
            return
        for rid in list(self.pending):
            with suppress(Refused, OSError):
                await self.decision((r.id, rid), False, "任务结束，审批失效")
        await self.expire_grants(True)
        self.run = None
        self.db.end(r.id, status, cleanup="uncertain")
        self.ui.forget(r.card)
        r.public_summary = r.public_update = r.draft = r.last_draft = ""
        if self.input and self.input[0] == "steer":
            self.input = None
        stats = {}
        if with_stats and self.pi and not self.pi.dead:
            with suppress(Refused, OSError):
                stats = await self.pi.ask("get_session_stats")
        if status != "已完成":
            self.queue.clear()
        blocks = presentation.report(
            status=status,
            title=r.title,
            project=self.project.name,
            model=r.model,
            answer=r.answer,
            error=r.error,
            turns=r.turns,
            elapsed=duration(time.monotonic() - r.start),
            waited=duration(r.waited),
            usage=r.usage,
            session=stats.get("tokens") or {},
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
        active = self.run.id if self.run else ""
        for run, mid, mode in self.db.process_cleanup(self.scope, active):
            await self.retire(run, mid, mode)
        self.next_cleanup = time.monotonic() + 60

    async def tick(self):
        while True:
            await asyncio.sleep(3)
            async with self.lock:
                if time.monotonic() >= self.next_cleanup:
                    await self.sweep_process_cards()
                r = self.run
                if not r:
                    continue
                await self.expire_grants()
                for rid, a in list(self.pending.items()):
                    if time.monotonic() >= a.expiry:
                        with suppress(Refused, OSError):
                            await self.decision((r.id, rid), False, "超时")
                with suppress(TelegramError):
                    await self.show_run(r)
                if (
                    r.preview
                    and not self.simple
                    and not self.pending
                    and r.draft
                    and r.draft != r.last_draft
                ):
                    # Do not send a partial line: it might split a credential in the middle.
                    complete = r.draft.rpartition("\n")[0]
                    if complete:
                        try:
                            await self.tg.call(
                                "sendRichMessageDraft",
                                chat_id=self.cfg.owner,
                                draft_id=r.card,
                                rich_message=payload(
                                    [presentation.para(clean(complete)[:3000])],
                                    draft=True,
                                ),
                            )
                        except TelegramError:
                            r.preview = False
                    r.last_draft = r.draft

    async def shutdown(self):
        if self.timer:
            self.timer.cancel()
            with suppress(asyncio.CancelledError):
                await self.timer
        async with self.lock:
            interrupted = self.run is not None
            if interrupted:
                r = self.run
                self.queue.clear()
                for a in self.pending.values():
                    with suppress(TelegramError):
                        await self.panel("服务已停止，本次审批失效。", [], a.card)
                        self.db.untrack_card(a.card)
                self.pending.clear()
                await self.expire_grants(True)
                self.run = None
                self.db.end(r.id, "中断，待核实", cleanup="interrupt")
                self.ui.forget(r.card)
                await self.retire(r.id, r.card, "interrupt")
            await self.release(not interrupted and (not self.pi or not self.pi.dead))

    async def dispatch(self, update):
        ident = update.get("update_id")
        if type(ident) is not int or ident < self.db.get("offset", 0):
            return
        # At-most-once across crashes; never replay a possibly accepted prompt/approval.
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
            self.scope = (me["id"], self.cfg.owner)
            if me["id"] == self.cfg.owner:
                raise Refused(
                    "owner_id 填成了 Bot 自己的 ID。请在配置里改成你本人 Telegram 账号的数字 ID，不是 Token 冒号前的数字。"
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
