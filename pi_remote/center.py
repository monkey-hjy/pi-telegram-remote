"""One private conversation index per chat. No prompt dispatch or CLI RPC here."""

import asyncio
import json
import re
import secrets
import time
from collections import deque
from dataclasses import replace
from pathlib import Path

from . import workspaces
from .backend import backend_label
from .config import Refused
from .dialogs import Dialogs
from .dashboard import _STATUS, _pinned_label
from .topic_titles import topic_title
from .telegram import TelegramError, _private_chat_id, _valid_id, _valid_text
from .text import brief, short_title
from .ui import paginate

HTML = Path(__file__).with_name("center.html").read_text(encoding="utf-8")
GROUPS = ("等你回答", "进行中", "最近结果", "其他对话")
ACTIONS = {"new", "filter", "prev", "next", "refresh"}
MARKER = "对话中心 · 请回复"


def widget_owner(update, allowlist):
    # WidgetQuery has a message ID and chat, but no topic ID. Only a locally
    # recorded message in this chat can establish its destination.
    q = update.get("widget_query")
    if not isinstance(q, dict) or update.keys() - {"widget_query", "update_id"}:
        return None
    chat = _private_chat_id(q)
    user = q.get("from")
    if (
        not chat
        or chat not in allowlist
        or not isinstance(user, dict)
        or user.get("is_bot", False) is not False
        or type(user.get("id")) is not int
        or user["id"] != chat
        or not _valid_id(q.get("message_id"))
        or not _valid_text(q.get("id"), max_bytes=256)
        or not _valid_text(q.get("data"), max_bytes=64)
        or q.get("type") != {"type": "data"}
        or {"inline_message_id", "widget_id", "message_thread_id", "chat_type"} & q.keys()
    ):
        return None
    return chat


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _group(status):
    if status == "waiting":
        return 0
    if status in ("running", "stopping", "compacting"):
        return 1
    return 3 if status == "idle" else 2


def _title(name):
    if (
        not name
        or not name.isprintable()
        or brief(name, 48) != name
        or re.search(r"[/\\]|https?:|\d{7,}", name)
    ):
        raise Refused("名称请用 1–48 个普通字符，不含路径、长编号或敏感信息。")
    return name


class Center:
    def __init__(self, hub, chat):
        self.hub = hub
        self.cfg = hub.cfg
        self.chat = chat
        self.key = f"center:{hub.tg.bot_id}:{chat}"
        self.saved = hub.db.get(self.key, {})
        self.lock = asyncio.Lock()
        self.tickets = {}
        self.seen = deque(maxlen=128)
        self.prompts = {}
        self.generation = secrets.token_urlsafe(6)
        self.page = 0
        self.filter = None
        self.last = ""
        self.next_edit = 0
        self.disabled = False
        self.renew = 0
        self.dialogs = Dialogs(self)
        self.installing = False

    def save(self, **changes):
        self.saved.update(changes)
        self.hub.db.set(self.key, self.saved)

    @property
    def native(self):
        return self.saved.get("native_dialogs") is True

    @property
    def single_entry(self):
        return bool(not self.native and self.hub.web and self.saved.get("single_entry"))

    async def launch(self, thread):
        """A requested shortcut to the configured app, never a second control panel."""
        async with self.lock:
            menu = await self.tg(thread).call("getChatMenuButton", chat_id=self.chat)
            app = menu.get("web_app") if isinstance(menu, dict) and menu.get("type") == "web_app" else None
            if not isinstance(app, dict) or not str(app.get("url", "")).startswith("https://"):
                raise Refused("网页菜单不可用，请核对私聊菜单设置。")
            sent = await self.tg(thread).call(
                "sendMessage", chat_id=self.chat, text="Pi Remote · 对话中心",
                reply_markup={"inline_keyboard": [[{"text": "打开对话中心", "web_app": app}]]},
            )
            self.tg(thread)._check_receipt(sent, None)
            if self.single_entry:
                previous = self.saved.get("shortcut")
                self.save(shortcut=sent["message_id"])
                if _valid_id(previous) and previous != sent["message_id"]:
                    try:
                        await self.tg(thread).call("deleteMessage", message_id=previous)
                    except TelegramError:
                        pass  # The previous shortcut may have expired or been deleted.

    @property
    def dedicated(self):
        return self.saved.get("dedicated", 0)

    def tg(self, thread):
        return self.hub.tg.for_topic(self.chat, thread)

    def link(self, thread):
        if _valid_id(thread) and re.fullmatch(r"[A-Za-z0-9_]{3,64}", self.hub.username):
            return f"https://t.me/{self.hub.username}/{thread}"
        return None

    def sessions(self):
        return [
            s
            for (chat, t), s in self.hub.sessions.items()
            if chat == self.chat
            and t
            and t != self.dedicated
            and (s.selected_name or s.topic_name or s.run or s.link or s.last_result)
        ]

    def rows(self):
        items = []
        for s in self.sessions():
            snap = s.snapshot()
            name = s.topic_name or _pinned_label(snap.project)
            group = _group(snap.status)
            if self.filter:
                kind, value = self.filter
                if kind == "group" and group != value:
                    continue
                if kind == "agent" and s.backend_name != value:
                    continue
                if kind == "project" and snap.project != value:
                    continue
                if kind == "search" and value.casefold() not in (name + " " + snap.project).casefold():
                    continue
            label = _STATUS.get(snap.status, "未知")
            if snap.queued:
                label += f" · 排队 {snap.queued}"
            if self.saved.get("summary") and group == 2 and s.result_note:
                label += " · " + s.result_note
            row = [s.thread, group, short_title(name, 24), snap.backend, label]
            items.append((group, -max(snap.updated, s.touched), -s.thread, row))
        return [x[-1] for x in sorted(items)]

    def snapshot(self):
        items = self.rows()
        pages = [[]]
        # Leave room for metadata even for escaped labels and four-byte UTF-8.
        for item in items:
            if len(pages[-1]) >= 5 or len(_dump([*pages[-1], item]).encode()) > 820:
                pages.append([])
            pages[-1].append(item)
        self.page = max(0, min(len(pages) - 1, self.page))
        return {
            "t": pages[self.page],
            "p": self.page,
            "n": len(pages),
            "u": self.hub.username,
            "count": len(items),
            "f": "已筛选" if self.filter else "",
        }

    def _button(self, label, op, arg=None):
        return (brief(label, 54), op, arg)

    async def panel(self, thread, text, rows, mid=None):
        tickets = {}
        markup = []
        now = time.monotonic()
        for row in rows:
            keys = []
            for label, op, arg in row:
                if op == "url":
                    if url := self.link(arg):
                        keys.append({"text": label, "url": url})
                    continue
                key = "cc:" + secrets.token_urlsafe(12)
                tickets[key] = (op, arg)
                keys.append({"text": label, "callback_data": key})
            if keys:
                markup.append(keys)
        sent = await self.tg(thread).card(text, markup, mid)
        self.tickets = {k: v for k, v in self.tickets.items() if v[2] > now and v[:2] != (thread, sent)}
        for key, (op, arg) in tickets.items():
            self.tickets[key] = (thread, sent, now + 1800, op, arg)
        while len(self.tickets) > 512:
            del self.tickets[next(iter(self.tickets))]
        return sent

    async def render(self, thread, *, fresh=False, force=False, plain=False):
        snap = self.snapshot()
        digest = _dump(snap)
        if (
            not fresh
            and not force
            and digest == self.last
            and (self.saved.get("widget") or time.monotonic() < self.renew)
        ):
            return
        tg = self.tg(thread)
        mid = None if fresh else self.saved.get("mid")
        widget = not plain and bool(self.link(1)) and (fresh or self.saved.get("widget"))
        version = secrets.token_urlsafe(6)
        if widget:
            raw = _dump(dict(snap, v=version))
            if len(raw.encode()) > 1024:
                raise Refused("本页超出消息容量，请发 /center plain。")
            try:
                if mid:
                    ok = await tg.call("editMessageWidgetData", message_id=mid, chat_data=raw)
                    if ok is not True:
                        raise TelegramError(0)
                else:
                    result = await tg.call(
                        "sendWidget",
                        html=HTML,
                        chat_data=raw,
                        allow_queries=True,
                        caption="对话中心 · /center plain 兼容版 · /center setup 置顶",
                        reply_markup={
                            "inline_keyboard": [
                                [
                                    {"text": "新对话", "callback_data": "cc:new"},
                                    {"text": "兼容版", "callback_data": "cc:plain"},
                                ]
                            ]
                        },
                    )
                    tg._check_receipt(result, None)
                    mid = result["message_id"]
            except TelegramError as exc:
                if mid or exc.code not in (400, 404):
                    raise
                widget = False
        if not widget:
            b = self._button
            text = [f"对话中心 · {snap['count']} 个对话"]
            rows = [[b("＋ 新对话", "new"), b("筛选", "filter"), b("刷新", "refresh")]]
            for tid, g, name, agent, label in snap["t"]:
                text.append(f"{GROUPS[g]}　{name} · {agent} · {label}")
                rows.append([b(f"进入  {name} · {agent}", "url", tid)])
            if not snap["t"]:
                text.append("暂无匹配的对话。可新建对话或重置筛选。")
            nav = []
            if snap["p"]:
                nav.append(b("‹ 上页", "prev"))
            if snap["p"] + 1 < snap["n"]:
                nav.append(b("下页 ›", "next"))
            rows.extend([nav, [b("中心设置", "setup"), b("任务与主机", "tasks")]])
            text.append(f"第 {snap['p'] + 1}/{snap['n']} 页 · /center 刷新")
            mid = await self.panel(thread, "\n\n".join(text), rows, mid)
        previous = self.saved.get("mid")
        if previous and previous != mid:
            self.tickets = {k: v for k, v in self.tickets.items() if v[1] != previous}
        if self.saved.get("thread") != thread or previous != mid or self.saved.get("widget") != widget:
            self.save(thread=thread, mid=mid, widget=bool(widget))
        self.renew = time.monotonic() + 1500
        self.generation, self.last = version, digest
        self.disabled = False
        self.next_edit = time.monotonic() + 3

    async def tick(self):
        if self.native:
            if not self.lock.locked():
                async with self.lock:
                    await self.dialogs.tick()
            return
        if (
            self.single_entry
            or self.lock.locked()
            or self.disabled
            or not self.saved.get("mid")
            or time.monotonic() < self.next_edit
        ):
            return
        async with self.lock:
            self.next_edit = time.monotonic() + 3
            try:
                await self.render(self.saved["thread"])
            except TelegramError as exc:
                self.next_edit = time.monotonic() + max(30, exc.retry)
                self.disabled = exc.code in (400, 403, 404)

    async def entry(self, thread, arg="", *, pending=None):
        if self.native:
            async with self.lock:
                return await self.dialogs.open(thread, arg, pending)
        if self.single_entry:
            return await self.launch(thread)
        async with self.lock:
            if arg == "setup":
                return await self.setup(thread)
            if arg.startswith("find "):
                self.filter = ("search", brief(arg[5:], 48))
                self.page = 0
            elif arg not in ("", "plain", "widget", "new", "all"):
                raise Refused("用 /center、/center find 关键词、/center plain 或 /center setup。")
            else:
                self.filter, self.page = None, 0
            if arg == "new":
                return await self.action(thread, "new")
            dest = self.dedicated or thread
            if self.dedicated and thread != dest:
                await self.panel(
                    thread,
                    "对话中心已在独立话题中。",
                    [[self._button("全部对话", "url", dest), self._button("新对话", "new")]],
                )
                if arg == "" and self.saved.get("mid") and not self.disabled:
                    return
            fresh = (
                not self.saved.get("mid")
                or self.saved.get("thread") != dest
                or arg in ("plain", "widget")
                or self.disabled
                or (not self.dedicated and arg in ("", "all"))
            )
            if not fresh:
                try:
                    return await self.render(dest, force=True)
                except TelegramError as exc:
                    if exc.code != 400:
                        raise
            await self.render(dest, fresh=True, plain=arg == "plain")
            if self.dedicated:
                await self.pin(dest)

    async def pin(self, thread):
        tg = self.tg(thread)
        try:
            ok = await tg.call("pinChatMessage", message_id=self.saved["mid"], disable_notification=True)
            if ok is not True:
                raise TelegramError(0)
            previous = self.saved.get("pinned")
            self.save(pinned=self.saved["mid"])
            if previous and previous != self.saved["mid"]:
                try:
                    await tg.call("unpinChatMessage", message_id=previous)
                except TelegramError:
                    await tg.card("新中心已置顶，请手动核对旧中心的置顶状态。")
        except TelegramError:
            await tg.card("对话中心已创建，置顶未确认。请用 Telegram 的置顶菜单核对。")

    async def setup(self, thread):
        b = self._button
        rows = []
        if not self.dedicated:
            rows.append([b("确认创建并置顶", "install")])
        else:
            rows.extend([[b("全部对话", "url", self.dedicated)], [b("停用专用入口", "off")]])
        rows.append([b("关闭结果短句" if self.saved.get("summary") else "显示结果短句", "summary")])
        rows.append([b("取消", "cancel")])
        await self.panel(
            thread,
            "对话中心设置\n\n先用 /topics 检查私聊话题。启用后将在新话题置顶总览，"
            "普通私聊只作入口。停用后保留原话题和历史，不自动删除消息。"
            "\n结果短句仅限本次启动后收到的公开结果，可能出现在通知中。",
            rows,
        )

    def unbound(self, thread):
        """Only a genuine unconfigured work topic may be bound in place."""
        if not self.native or not _valid_id(thread) or thread == self.dedicated:
            return None
        s = self.hub.sessions.get((self.chat, thread))
        if not s or s.selected or s.selected_name or s.link or s.lease or s.backend or s.run:
            return None
        return s

    async def create(self, thread, name, *, agent=None, project=None):
        _title(name)
        if self.native and agent and project:
            name = topic_title(agent, project, name, "idle")
        try:
            result = await self.tg(thread).call("createForumTopic", chat_id=self.chat, name=name)
        except TelegramError as exc:
            if exc.code == 400:
                raise Refused("未能创建话题。请用 /topics 检查设置与名称。") from None
            raise Refused("创建结果未知，请核对侧栏。不会自动重试。") from None
        tid = result.get("message_thread_id") if isinstance(result, dict) else None
        if not _valid_id(tid) or tid in (thread, self.dedicated) or (self.chat, tid) in self.hub.sessions:
            raise Refused("未确认新话题编号，请核对侧栏。不会覆盖已有话题。")
        return tid

    async def install(self, thread):
        old = self.hub.sessions.get((self.chat, 0))
        if self.dedicated:
            raise Refused("已创建专用入口。")
        if old and (
            old.lock.locked()
            or old.backend
            or old.run
            or old.compacting
            or old.queue
            or old.questions.waiting
        ):
            raise Refused("普通私聊仍占用会话，请先完成工作，再用 /release 释放。")
        if any(
            s.lock.locked() or s.run or s.queue or s.compacting or s.questions.waiting
            for s in self.sessions()
        ):
            raise Refused("请等任务和问答全部结束后再启用。")
        tid = await self.create(thread, "对话中心")
        self.save(dedicated=tid, thread=tid, mid=None)
        await self.render(tid, fresh=True)
        await self.pin(tid)
        await self.panel(thread, "已创建对话中心。", [[self._button("进入对话中心", "url", tid)]])

    async def projects(self, thread, page=0):
        projects = {**self.cfg.projects, **await asyncio.to_thread(workspaces.discover, self.cfg)}
        batch, page, pages = paginate(list(projects.values()), page, 7)
        b = self._button
        rows = [[b(p.name, "project", p)] for p in batch]
        nav = []
        if page:
            nav.append(b("‹ 上页", "projects", page - 1))
        if page + 1 < pages:
            nav.append(b("下页 ›", "projects", page + 1))
        await self.panel(
            thread,
            f"新对话　1/3 · 选择项目　{page + 1}/{pages}\n只列出已配置项目和可用的 Git 子项目。",
            [*rows, nav, [b("取消", "cancel")]],
        )

    async def confirm(self, thread, project, agent, name):
        b = self._button
        args = (project, agent, _title(name))
        await self.panel(
            thread,
            f"新对话　3/3 · 确认名称\n\n{name}\n{project.name} · {backend_label(agent)}"
            "\n创建后，在新话题发第一条任务才会启动引擎。",
            [
                [b("创建对话", "create", args), b("修改名称", "name", args)],
                [b("重选项目", "new"), b("取消", "cancel")],
            ],
        )

    @staticmethod
    def bind_project(target, p, agent, name, *, created=True):
        target.cfg = replace(target.cfg, projects={**target.cfg.projects, p.name: p})
        target.project, target.backend_name = p, agent
        target.selected_name, target.selected, target._prepared = p.name, True, True
        target.record_name(name)
        for key, value in (("project_root", str(p.root)), ("backend", agent), ("project", p.name)):
            target.db.set(key, value)
        center = target.hub.center(target.active_chat)
        if center.native:
            center.dialogs.remember(target)
            initial = topic_title(agent, p.name, name, "idle") if created else None
            target.hub.titles.watch(target, initial=initial)

    async def bind(self, thread, project, agent, name):
        p = await asyncio.to_thread(workspaces.revalidate, self.cfg, project)
        b = self._button
        if agent not in self.cfg.backends:
            raise Refused("引擎不可用。")
        if self.hub.db.busy(p.root):
            actions = [
                [b("进入占用话题", "url", s.thread)]
                for s in self.sessions()
                if s.lease and s.project.root == p.root
            ]
            return await self.panel(
                thread,
                "项目正被占用。可在原话题释放，或从另一空闲话题用 /worktree 新建工作树。",
                [*actions, [b("重选项目", "new")]],
            )
        tid = await self.create(thread, name)
        target = self.hub.session(self.chat, tid)
        async with target.lock:
            if target.backend or target.selected_name or target.run:
                raise Refused("话题已被使用，没有覆盖原设置。")
            self.bind_project(target, p, agent, name)
            await target.home(note=f"{name} · {backend_label(agent)}\n直接在这里发任务。")
        await self.panel(thread, f"已创建「{name}」。", [[b("进入对话", "url", tid)]])

    async def request_name(self, thread, arg):
        tg = self.tg(thread)
        r = await tg.call(
            "sendMessage",
            text=MARKER + "这条消息，输入对话名称。用 /cancel 放弃。",
            reply_markup={"force_reply": True, "input_field_placeholder": "对话名称"},
        )
        tg._check_receipt(r, None)
        mid = r["message_id"]
        self.prompts = {k: v for k, v in self.prompts.items() if v[1] > time.monotonic() and k[0] != thread}
        self.prompts[thread, mid] = (arg, time.monotonic() + 600)
        self.save(prompts=[*self.saved.get("prompts", [])[-63:], mid])

    def is_reply(self, msg):
        reply = msg.get("reply_to_message", {})
        return reply.get("message_id") in self.saved.get("prompts", []) or str(
            reply.get("text", "")
        ).startswith(MARKER)

    async def reply(self, thread, msg):
        async with self.lock:
            req = self.prompts.pop((thread, msg["reply_to_message"]["message_id"]), None)
            if not req or req[1] < time.monotonic():
                raise Refused("名称输入已过期，未提交任务。请重新新建对话。")
            if self.native:
                if req[0][2] != self.saved.get("nav_mid") or not isinstance(msg.get("text"), str):
                    raise Refused("请直接回复名称提示并填写文字。")
                value = msg["text"].strip()
                route = ("topics",) if value == "/cancel" else ("confirm", *req[0][:2], _title(value))
                return await self.dialogs.display(thread, route)
            if msg["text"].strip() == "/cancel":
                return await self.tg(thread).card("已取消。")
            await self.confirm(thread, *req[0][:2], msg["text"].strip())

    async def filters(self, thread, page=0):
        b = self._button
        rows = [
            [b("全部", "select"), b("设置", "setup")],
            [b(name, "select", ("group", i)) for i, name in enumerate(GROUPS[:3])],
            [b(backend_label(a), "select", ("agent", a)) for a in self.cfg.backends],
        ]
        batch, page, pages = paginate(sorted({s.snapshot().project for s in self.sessions()}), page, 5)
        rows += [[b(p, "select", ("project", p))] for p in batch]
        nav = []
        if page:
            nav.append(b("‹ 上页", "filter", page - 1))
        if page + 1 < pages:
            nav.append(b("下页 ›", "filter", page + 1))
        await self.panel(thread, "按状态、引擎或项目筛选。搜索可发 /center find 关键词。", [*rows, nav])

    async def action(self, thread, op, arg=None):
        b = self._button
        if op in ("new", "projects"):
            return await self.projects(thread, arg or 0)
        if op == "project":
            return await self.panel(
                thread,
                f"新对话　2/3 · {arg.name}\n选择执行引擎。",
                [
                    [b(backend_label(a), "agent", (arg, a)) for a in self.cfg.backends],
                    [b("取消", "cancel")],
                ],
            )
        if op == "agent":
            p, agent = arg
            name = _pinned_label(p.name)
            return await self.confirm(thread, p, agent, name if name != "—" else "新对话")
        if op == "name":
            return await self.request_name(thread, arg)
        if op == "create":
            return await self.bind(thread, *arg)
        if op == "cancel":
            return await self.tg(thread).card("已取消。")
        if op == "tasks":
            return await self.hub.dashboard(self.chat).command(thread, "tasks")
        if op == "setup":
            return await self.setup(thread)
        if op == "install":
            self.installing = True
            try:
                return await self.install(thread)
            finally:
                self.installing = False
        if op == "off":
            if self.saved.get("pinned") and self.dedicated:
                try:
                    await self.tg(self.dedicated).call("unpinChatMessage", message_id=self.saved["pinned"])
                except TelegramError:
                    await self.tg(thread).card("取消置顶未确认，请核对原话题。")
            self.save(dedicated=0, mid=None, pinned=None)
            return await self.tg(thread).card("已停用专用入口。")
        if op == "summary":
            self.save(summary=not self.saved.get("summary"))
            for s in self.sessions():
                s.result_note = ""
            await self.tg(thread).card("结果短句已开启。" if self.saved["summary"] else "结果短句已关闭。")
        if op == "filter":
            return await self.filters(thread, arg or 0)
        if op == "select":
            self.filter, self.page = arg, 0
        if op in ("prev", "next"):
            self.page += 1 if op == "next" else -1
        dest = self.dedicated or self.saved.get("thread", thread)
        await self.render(
            dest, force=True, fresh=op == "plain" or not self.saved.get("mid"), plain=op == "plain"
        )
        if op == "plain" and self.dedicated:
            await self.pin(dest)

    async def click(self, thread, query, *, widget=False):
        async with self.lock:
            mid = query["message_id"] if widget else query["message"]["message_id"]
            key = query["data"]
            current = self.saved.get("mid") == mid and self.saved.get("thread") == thread
            op = arg = None
            if widget and current and self.saved.get("widget"):
                prefix, sep, candidate = key.partition(f"cc:{self.generation}:")
                if sep and not prefix and candidate in ACTIONS:
                    op = candidate
            elif not widget and current and self.saved.get("widget") and key in ("cc:new", "cc:plain"):
                op = key[3:]
            elif not widget:
                ticket = self.tickets.get(key)
                if ticket and ticket[:2] == (thread, mid) and ticket[2] > time.monotonic():
                    op, arg = ticket[3:]
            identity = (widget, query["id"])
            valid = bool(op) and identity not in self.seen
            if self.native:
                valid = (valid and op == "dialog" and mid == self.saved.get("nav_mid")
                         and thread == self.saved.get("nav_thread"))
            if valid:
                self.seen.append(identity)
                if not widget and key in self.tickets:
                    self.tickets = {k: v for k, v in self.tickets.items() if v[:2] != (thread, mid)}
            text = "" if valid else "入口已更新，请发 /center。"
            if widget:
                await self.tg(thread).call(
                    "answerWidgetQuery", widget_query_id=query["id"], data=text or "已收到"
                )
            else:
                await self.tg(thread).call("answerCallbackQuery", callback_query_id=query["id"], text=text)
            if valid:
                try:
                    if self.native:
                        return await self.dialogs.display(thread, arg)
                    await self.action(thread, op, arg)
                except TelegramError as exc:
                    if exc.code in (400, 403, 404) and op in ("next", "prev", "select", "refresh"):
                        self.disabled = True
                        raise Refused("总览无法更新。请发 /center 重建，或用 /center plain。") from None
                    raise
