"""Private-topic navigation using only native Telegram messages, links and keyboards."""
import asyncio
import time
from contextlib import suppress
from datetime import datetime

from . import workspaces
from .backend import backend_label
from .config import Refused
from .dashboard import _STATUS
from .telegram import TelegramError
from .text import brief
from .ui import paginate


def stamp(when):
    if not when:
        return "—"
    value = datetime.fromtimestamp(when)
    return value.strftime("%H:%M" if value.date() == datetime.now().date() else "%m-%d %H:%M")


class Dialogs:
    """One current navigation message per private chat, protected by Center.lock."""
    def __init__(self, center):
        self.c = center
        self.screen = None
        self.rendered = None
        self.last = 0
        self.pending = None

    def button(self, label, *route):
        return self.c._button(label, "dialog", route)

    def list(self, agent="", project="", query="", status=""):
        items = []
        for s in self.c.sessions():
            row = s.snapshot()
            if (agent and agent != s.backend_name) or (project and row.project != project):
                continue
            title = s.topic_name or row.title or row.project
            if query and query.casefold() not in (title+" "+row.project+" "+row.backend).casefold():
                continue
            if status and row.status != status:
                continue
            updated = max(s.touched, row.updated)
            items.append((int(updated), s.thread, title, row))
        return sorted(items, reverse=True)

    def pages(self, route, page, count):
        return ([self.button("‹ 上页", *route, page-1)] if page else []) + (
            [self.button("下一页 ›", *route, page+1)] if page+1 < count else [])

    def topics(self, agent="", project="", query="", status="", page=0):
        b = self.button
        listing = self.list(agent, project, query, status)
        batch, page, count = paginate(listing, page, 5)
        title = f"{backend_label(agent)}  ›  {project}" if agent else "对话中心"
        lines = [title]
        rows = []
        if not agent:
            rows.extend(self.engines("projects"))
        if query:
            lines.append("搜索 · " + brief(query, 48))
        lines.append(f"最近对话 · {len(listing)} 条" + (f" · {page+1}/{count} 页" if count > 1 else ""))
        for i, (updated, thread, label, snap) in enumerate(batch, page*5+1):
            name = brief(label, 28)
            info = _STATUS.get(snap.status, "待核实")
            when = stamp(updated)
            if snap.queued:
                info += f" · 排队 {snap.queued}"
            path = "" if agent else f" · {snap.backend} / {brief(snap.project, 22)}"
            lines.append(f"{i}. {name}{path}\n{info} · {when}")
            rows.append([self.c._button(f"{i}  {name}  ›", "url", thread)])
        if not batch:
            lines.append("暂无匹配的对话。")
        route = ("topics", agent, project, query, status)
        rows.append(self.pages(route, page, count))
        rows.append([b("＋ 新建对话", "confirm", agent, project) if project else b("＋ 新建对话", "new"),
                     b("筛选", "filter", agent, project, query), b("刷新", *route, page)])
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

    async def open(self, thread, arg="", pending=None):
        # A regular message in a navigation-only chat is never dispatched by itself.
        self.c.tickets.clear()
        self.screen = None
        self.pending = (pending, time.monotonic()+600) if pending is not None else None
        self.c.prompts.clear()
        if pending is not None or arg == "new":
            route = ("new",)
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
        if self.pending and time.monotonic() >= self.pending[1]:
            self.pending = None
            raise Refused("待发送内容已过期，请重新发送。")
        if op == "topics":
            self.pending = None
            text, rows = self.topics(*args)
        elif op == "filter":
            agent, project, query = args
            text = "按状态筛选"
            rows = [[b(label, "topics", agent, project, query, state)]
                    for state, label in (("", "全部"), *_STATUS.items())]
        elif op == "new":
            text = "新建对话 · 选择 Agent"
            rows = self.engines("choose")
            rows.append([b("取消", "topics")])
        elif op in ("choose", "projects", "folders"):
            agent = args[0]
            page = args[1] if len(args) > 1 else 0
            known = dict.fromkeys(self.c.cfg.projects)
            for s in self.c.sessions():
                if s.selected_name and (op != "projects" or s.backend_name == agent):
                    known[s.selected_name] = None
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
                    rows.append([b(f"{label} · {len(self.list(agent, name))}", "topics", agent, name)])
                else:
                    rows.append([b(label, "confirm", agent, name)])
            rows.append(self.pages((op, agent), page, count))
            if op != "folders":
                rows.append([b("打开服务器项目", "folders", agent)])
            rows.append([b("‹ 返回", "choose", agent) if op == "folders" else
                         b("‹ 返回", "topics" if op == "projects" else "new"), b("取消", "topics")])
        elif op == "confirm":
            agent, name = args[:2]
            p = self.c.cfg.projects.get(name)
            if not p:
                p = (await asyncio.to_thread(workspaces.discover, self.c.cfg)).get(name)
            if not p:
                raise Refused("项目已变化。请发 /center 重新选择目录。")
            title = args[2] if len(args) > 2 else f"{backend_label(agent)} · {time.strftime('%m-%d %H:%M')}"
            text = f"新建对话\n\n{backend_label(agent)} / {brief(name, 60)}\n{title}"
            rows = [[b("创建并发送" if self.pending else "创建对话", "create", agent, p, title),
                     b("修改名称", "name", agent, name)],
                    [b("‹ 重选项目", "choose", agent), b("取消", "topics")]]
            if self.c.hub.db.busy(p.root):
                text += "\n\n这个目录正被使用。请先在原话题释放，或选择其他项目。"
                rows.pop(0)
                for s in self.c.sessions():
                    if s.lease and s.project.root == p.root:
                        rows.insert(0, [self.c._button("打开占用对话", "url", s.thread)])
        elif op == "name":
            await self.c.request_name(thread, (args[0], args[1], old))
            return
        elif op == "create":
            agent, p, title = args
            p = await asyncio.to_thread(workspaces.revalidate, self.c.cfg, p)
            if self.c.hub.db.busy(p.root) or agent not in self.c.cfg.backends:
                raise Refused("目录正被占用或引擎不可用，请重新选择。")
            if self.pending and time.monotonic() >= self.pending[1]:
                self.pending = None
                raise Refused("首条消息已过期，请重新发送。")
            pending, self.pending = self.pending, None
            tid = await self.c.create(thread, title)
            s = self.c.hub.session(self.c.chat, tid)
            async with s.lock:
                if s.backend or s.selected_name or s.run:
                    raise Refused("新话题已被使用，未覆盖，未发送任务。")
                self.c.bind_project(s, p, agent, title)
                if pending:
                    self.c.hub.first_task(s, pending[0])
                else:
                    with suppress(TelegramError):
                        await s.tg.card(f"{title}\n{backend_label(agent)} · {brief(p.name, 52)}\n直接发文字、图片或文件。/menu 查看当前对话。")
            text = "已创建「" + title + "」"
            rows = [[self.c._button("进入对话 ›", "url", tid)], [b("返回对话中心", "topics")]]
        else:
            raise Refused("导航已过期，请发 /center。")
        if self.pending:
            text += f"\n\n首条消息 · {brief(self.pending[0], 60)}\n暂存最多 10 分钟，点「创建并发送」后才会交给 Agent。"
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
            self.pending = None
            self.c.tickets.clear()
        if self.screen and self.screen[0] == "topics" and time.monotonic()-self.last >= 12:
            try:
                await self.display(self.c.saved["nav_thread"], self.screen, tick=True)
            except (Refused, TelegramError):
                self.screen = None
