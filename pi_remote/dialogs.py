"""Private-topic navigation using only native Telegram messages, links and keyboards."""
import asyncio
import hashlib
import os
import sqlite3
import time
from contextlib import suppress
from datetime import datetime

from . import workspaces
from .backend import backend_label
from .config import Refused
from .dashboard import _ACTIVE, _STATUS
from .telegram import TelegramError
from .text import brief
from .ui import paginate


def stamp(when):
    if not when:
        return "—"
    value = datetime.fromtimestamp(when)
    return value.strftime("%H:%M" if value.date() == datetime.now().date() else "%m-%d %H:%M")


def project_identity(project):
    """Configured roots can change in place while keeping the same name and path."""
    root = project.root
    parts = [os.fsencode(project.name), os.fsencode(root)]
    for path in (root, root / ".git"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path == root:
                raise
        else:
            parts.extend((str(info.st_dev).encode(), str(info.st_ino).encode()))
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


async def _verify(cfg, project, expected=None):
    def inspect():
        verified = workspaces.revalidate(cfg, project)
        return project_identity(verified)

    try:
        current = await asyncio.to_thread(inspect)
    except (OSError, Refused):
        current = None
    if not current or (expected is not None and current != expected):
        raise Refused("项目目录已变化。请重新选择。")
    return current


class Dialogs:
    """One current navigation message per private chat, protected by Center.lock."""

    def __init__(self, center):
        self.c = center
        self.screen = None
        self.rendered = None
        self.last = 0
        self.pending = None
        self.origin = None

    def button(self, label, *route):
        return self.c._button(label, "dialog", route)

    def remember(self, session):
        """This is a suggestion only. A failed preference write must not fail a bound turn."""
        if (not self.c.native or session.active_chat != self.c.chat or not session.thread
                or self.c.hub.sessions.get((self.c.chat, session.thread)) is not session
                or session.thread == self.c.dedicated or not session.selected
                or session.backend_name not in self.c.cfg.backends):
            return
        with suppress(OSError, sqlite3.Error):
            last = dict(thread=session.thread, agent=session.backend_name, identity=project_identity(session.project))
            if self.c.saved.get("native_last") != last:
                self.c.save(native_last=last)

    def _recent(self):
        previous = self.c.saved.get("native_last")
        if previous is None:
            # Upgrades have no preference record. Only a previously bound topic can be suggested.
            return max((s for s in self.c.sessions() if s.selected_name),
                       key=lambda s: (max(s.touched, s.snapshot().updated), s.thread), default=None)
        if not isinstance(previous, dict) or type(previous.get("thread")) is not int:
            return None
        return next((s for s in self.c.sessions() if s.thread == previous["thread"]), None)

    async def _lookup(self, name):
        p = self.c.cfg.projects.get(name)
        if not p:
            p = (await asyncio.to_thread(workspaces.discover, self.c.cfg)).get(name)
        if not p:
            raise Refused("项目已变化，请重新选择。")
        return p

    async def _recommend(self, s):
        previous = self.c.saved.get("native_last")
        if not s or not s.selected_name or s.backend_name not in self.c.cfg.backends:
            raise Refused("上次话题不可用，请重新选择。")
        agent = s.backend_name
        if (s.db.get("backend") != agent
                or (previous and (previous.get("agent") != agent or not previous.get("identity")))):
            raise Refused("上次 Agent 已变化，请重新选择。")
        p = await self._lookup(s.selected_name)
        identity = await _verify(self.c.cfg, p, previous["identity"] if previous else None)
        if (s.db.get("project_root") != str(p.root) or s.selected_name != p.name or agent != s.backend_name
                or self.c.saved.get("native_last") != previous):
            raise Refused("上次项目已变化，请重新选择。")
        return p, identity

    def list(self, agent="", project="", query="", status=""):
        items = []
        for s in self.c.sessions():
            row = s.snapshot()
            if (agent and agent != s.backend_name) or (project and row.project != project):
                continue
            title = s.topic_name or row.project
            if query and query.casefold() not in (title+" "+row.project+" "+row.backend).casefold():
                continue
            if status == "active":
                if row.status not in _ACTIVE:
                    continue
            elif status and row.status != status:
                continue
            updated = max(s.touched, row.updated)
            items.append((updated, s.thread, title, row))
        return sorted(items, reverse=True)

    def pages(self, route, page, count):
        return ([self.button("‹ 上页", *route, page-1)] if page else []) + (
            [self.button("下一页 ›", *route, page+1)] if page+1 < count else [])

    def topics(self, agent="", project="", query="", status="", page=0):
        b = self.button
        listing = self.list(agent, project, query, status)
        batch, page, count = paginate(listing, page, 5)
        home = not (agent or status or query)
        lines = [f"{backend_label(agent)}  ›  {brief(project, 60)}" if agent else "对话中心"]
        rows = []
        last = self._recent() if home else None
        if home:
            rows.append([b("＋ 新建对话", "new"), b("项目管理", "manage"),
                         b("运行中", "topics", "", "", "", "active")])
            rows.extend(self.engines("projects"))
        if query:
            lines.append("搜索 · " + brief(query, 48))
        section = "运行中和待处理" if status == "active" else _STATUS.get(status, "最近对话")
        lines.append(f"{section} · {len(listing)} 条" + (f" · {page+1}/{count} 页" if count > 1 else ""))
        for i, (updated, thread, label, snap) in enumerate(batch, page*5+1):
            name = brief(label, 28)
            info = _STATUS.get(snap.status, "待核实")
            if snap.queued:
                info += f" · 排队 {snap.queued}"
            path = "" if agent else f" · {snap.backend} / {brief(snap.project, 22)}"
            lines.append(f"{i}. {name}{path}\n{info} · {stamp(updated)}")
            prefix = "上次 · " if last and thread == last.thread else ""
            rows.append([self.c._button(f"{i}  {prefix}{name}  ›", "url", thread)])
        if not batch:
            lines.append("暂无运行中的任务。" if status == "active" else "暂无匹配的对话。")
        route = ("topics", agent, project, query, status)
        rows.append(self.pages(route, page, count))
        if status == "active":
            rows.append([b("‹ 返回", "topics"), b("刷新", *route, page)])
        else:
            controls = [b("筛选", "filter", agent, project, query), b("刷新", *route, page)]
            if project:
                controls.insert(0, b("＋ 新建对话", "confirm", agent, project))
            rows.append(controls)
            if agent:
                rows.append([b("‹ 项目", "projects", agent), b("全部对话", "topics")])
            elif query or status:
                rows.append([b("清除筛选", "topics")])
            else:
                lines.append("点 Agent 选项目，点对话进入原话题。可发 /center find 关键词。")
        return "\n\n".join(lines), rows

    def engines(self, op):
        buttons = [self.button(backend_label(a), op, a) for a in self.c.cfg.backends]
        return [buttons[i:i+2] for i in range(0, len(buttons), 2)]

    def _selection(self, notice=""):
        text = "新建对话 · 选择 Agent"
        if notice:
            text += "\n\n" + notice
        return text, [*self.engines("choose"), [self.button("取消", "topics")]]

    async def _projects(self, op, agent, page=0):
        b = self.button
        known = dict.fromkeys(self.c.cfg.projects)
        counts = {}
        for s in self.c.sessions():
            if s.selected_name and (op != "projects" or s.backend_name == agent):
                known[s.selected_name] = None
                counts[s.selected_name] = counts.get(s.selected_name, 0) + 1
        if op == "folders":
            extra = await asyncio.to_thread(workspaces.discover, self.c.cfg)
            names = [(p.name, p.root.parent.name + " / " + p.root.name) for p in extra.values()]
        else:
            names = [(name, name) for name in known]
        batch, page, count = paginate(names, page, 7)
        text = backend_label(agent) + "  ›  " + ("已授权的服务器目录" if op == "folders" else "选择项目")
        if not batch:
            text += "\n没有可选的 Git 子项目。"
        rows = []
        for name, label in batch:
            if op == "projects":
                rows.append([b(f"{brief(label, 42)} · {counts.get(name, 0)}", "topics", agent, name)])
            else:
                rows.append([b(label, "confirm", agent, name)])
        rows.append(self.pages((op, agent), page, count))
        if op != "folders":
            rows.append([b("打开服务器项目", "folders", agent)])
        if op == "projects":
            rows.append([b("‹ 项目管理", "manage"), b("全部对话", "topics")])
        else:
            rows.append([b("‹ 返回", "choose", agent) if op == "folders" else
                         b("‹ 重选 Agent", "select"), b("取消", "topics")])
        return text, rows

    def _confirm(self, thread, agent, p, identity, title="", recent=None):
        b = self.button
        here = self.c.unbound(thread) if self.pending else None
        title = title or (here and (here.topic_name or here.suggested_title)) or time.strftime("%m-%d %H:%M")
        action = "绑定本话题并发送" if here else "创建并发送" if self.pending else "创建对话"
        text = ("绑定本话题" if here else "新建对话") + f"\n\n{backend_label(agent)} / {brief(p.name, 60)}\n{title}"
        busy = self.c.hub.db.busy(p.root)
        rows = []
        if recent and not here:
            row = recent.snapshot()
            label = brief(recent.topic_name or p.name, 36)
            text += f"\n\n上次话题 · {label} · {_STATUS.get(row.status, '待核实')}"
            rows.append([self.c._button("打开上次话题 ›", "url", recent.thread)])
            if (self.pending and (not busy or recent.lease)
                    and row.status in ("done", "idle", "running", "waiting", "failed", "stopped")):
                rows.append([b("发送到上次话题 ›", "review", recent.thread, recent.delivery_guard(), p, identity)])
        if not busy:
            target = (here.thread, here.delivery_guard()) if here else None
            rows.append([b(action, "create", agent, p, identity, title, target), b("修改名称", "name", agent, p.name)])
        else:
            text += "\n\n目录正被使用。可以继续原话题，或先释放再创建。"
            for s in self.c.sessions():
                if s.lease and s.project.root == p.root and (here or s is not recent):
                    rows.append([self.c._button("打开占用对话 ›", "url", s.thread)])
        rows.append([b("重选项目", "choose", agent), b("重选 Agent", "select"), b("取消", "topics")])
        return text, rows

    async def _new(self, thread):
        recent = self._recent()
        if not recent and not self.c.saved.get("native_last"):
            return self._selection()
        try:
            p, identity = await self._recommend(recent)
        except Refused as exc:
            return self._selection(str(exc))
        return self._confirm(thread, recent.backend_name, p, identity, recent=recent)

    def _check_pending(self):
        if not self.pending:
            return
        if time.monotonic() >= self.pending[1]:
            reason = "待发送内容已过期，请重新发送。"
        elif self.origin and self.origin != self.c.unbound(self.origin.thread):
            reason = "话题已绑定，原输入未发送。请在当前话题重新发送。"
        else:
            return
        self.pending = self.origin = self.rendered = None
        self.c.prompts.clear()
        self.c.tickets.clear()
        raise Refused(reason)

    async def _continue(self, op, tid, guard, p, identity):
        b = self.button
        await _verify(self.c.cfg, p, identity)
        self._check_pending()
        s = next((s for s in self.c.sessions() if s.thread == tid), None)
        if not self.pending or not s or guard != s.delivery_guard() or s.selected_name != p.name:
            raise Refused("话题已变化，消息未发送。请重新选择。")
        label = brief(s.topic_name or p.name, 48)
        if op == "review":
            submit = "确认排队" if s.run else "确认发送"
            text = f"发送至已有话题\n\n{backend_label(s.backend_name)} / {brief(p.name, 60)}\n{label}"
            if s.run:
                text += "\n本轮正在运行，这条消息会排在本轮之后。"
            return text, [[b(submit, "deliver", tid, guard, p, identity)],
                          [b("‹ 返回", "new"), b("取消", "topics")]]
        pending, self.pending, self.origin = self.pending, None, None
        self.c.hub.continue_task(s, pending[0], guard, identity=identity)
        return f"已提交到「{label}」，请进入原话题核对回执。", [
            [self.c._button("进入对话 ›", "url", tid)], [b("返回对话中心", "topics")]]

    async def _create(self, thread, agent, p, identity, title, target):
        await _verify(self.c.cfg, p, identity)
        if self.c.hub.db.busy(p.root) or agent not in self.c.cfg.backends:
            raise Refused("目录正被占用或引擎不可用，请重新选择。")
        self._check_pending()
        current = self.c.unbound(thread) if self.pending else None
        actual = (current.thread, current.delivery_guard()) if current else None
        if target != actual:
            raise Refused("话题已变化，请重新选择。")
        pending, self.pending, self.origin = self.pending, None, None
        b = self.button
        if current:
            self.c.hub.bind_here(current, p, agent, title, pending[0], identity=identity)
            return "已提交绑定请求，请在本话题查看回执。", [[b("返回对话中心", "topics")]]
        tid = await self.c.create(thread, title, agent=agent, project=p.name)
        try:
            await _verify(self.c.cfg, p, identity)
        except Refused:
            raise Refused("新话题已创建，但目录有变化，未绑定或发送。请重新选择项目。") from None
        # Directory revalidation yielded. An incoming message could now have
        # claimed this new destination and be waiting for the navigation lock.
        if (self.c.chat, tid) in self.c.hub.sessions:
            raise Refused("新话题已有活动。请在该话题中确认绑定，首条输入未发送。")
        s = self.c.hub.session(self.c.chat, tid)
        async with s.lock:
            if s.backend or s.selected_name or s.run:
                raise Refused("新话题已被使用，未覆盖，未发送任务。")
            self.c.bind_project(s, p, agent, title)
            if pending:
                self.c.hub.first_task(s, pending[0], identity=identity)
            else:
                with suppress(TelegramError):
                    await s.tg.card(f"{title}\n{backend_label(agent)} · {brief(p.name, 52)}\n直接发文字、图片或文件。/menu 查看当前对话。")
        return f"已创建「{title}」", [[self.c._button("进入对话 ›", "url", tid)], [b("返回对话中心", "topics")]]

    async def open(self, thread, arg="", pending=None):
        # A regular message in a navigation-only chat is never dispatched by itself.
        self.c.tickets.clear()
        self.screen = None
        self.pending = (pending, time.monotonic()+600) if pending is not None else None
        self.origin = self.c.unbound(thread) if self.pending else None
        self.c.prompts.clear()
        if pending is not None or arg == "new":
            route = ("new",)
        elif arg == "projects":
            route = ("manage",)
        else:
            query = arg[5:].strip() if arg.startswith("find ") else ""
            route = ("topics", "", "", query)
        await self.display(thread, route, new=True)

    async def display(self, thread, route, *, new=False, tick=False):
        b = self.button
        op, *args = route
        old = self.c.saved.get("nav_mid")
        mid = old if not new else None
        if not new and (not mid or thread != self.c.saved.get("nav_thread")):
            raise Refused("导航已过期，请发 /center。")
        self._check_pending()
        if op == "topics":
            self.pending = self.origin = None
            text, rows = self.topics(*args)
        elif op == "filter":
            agent, project, query = args
            text = "按状态筛选"
            rows = [[b(label, "topics", agent, project, query, state)]
                    for state, label in (("", "全部"), *_STATUS.items())]
            rows.append([b("‹ 返回", "topics", agent, project, query)])
        elif op == "manage":
            text = "项目管理 · 选择 Agent"
            rows = [*self.engines("projects"), [b("‹ 返回对话中心", "topics")]]
        elif op == "new":
            text, rows = await self._new(thread)
        elif op == "select":
            text, rows = self._selection()
        elif op in ("choose", "projects", "folders"):
            text, rows = await self._projects(op, *args)
        elif op == "confirm":
            agent, name = args[:2]
            try:
                p = await self._lookup(name)
                identity = await _verify(self.c.cfg, p)
            except Refused as exc:
                text, rows = self._selection(str(exc))
            else:
                text, rows = self._confirm(thread, agent, p, identity, *args[2:])
        elif op == "name":
            await self.c.request_name(thread, (args[0], args[1], old))
            return
        elif op in ("review", "deliver"):
            text, rows = await self._continue(op, *args)
        elif op == "create":
            text, rows = await self._create(thread, *args)
        else:
            raise Refused("导航已过期，请发 /center。")
        if self.pending:
            self._check_pending()
            text += f"\n\n待发 · {brief(self.pending[0], 60)}\n最多暂存 10 分钟，明确确认后才发送。"
        if tick and text == self.rendered and time.monotonic()-self.last < 1500:
            return
        sent = await self.c.panel(thread, text, rows, mid)
        self.screen, self.rendered, self.last = route, text, time.monotonic()
        if new:
            self.c.save(nav_mid=sent, nav_thread=thread)
            if old and old != sent:
                with suppress(TelegramError):
                    await self.c.tg(thread).call("deleteMessage", message_id=old)

    async def tick(self):
        if self.pending and time.monotonic() >= self.pending[1]:
            self.pending = self.origin = self.rendered = None
            self.c.tickets.clear()
            self.c.prompts.clear()
            if self.screen:
                with suppress(Refused, TelegramError):
                    await self.display(self.c.saved["nav_thread"], ("topics",))
        if self.screen and self.screen[0] == "topics" and time.monotonic()-self.last >= 12:
            try:
                await self.display(self.c.saved["nav_thread"], self.screen, tick=True)
            except (Refused, TelegramError):
                self.screen = None
