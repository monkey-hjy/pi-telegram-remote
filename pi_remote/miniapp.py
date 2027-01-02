"""Telegram Mini App. Same process, topic lock, inbox and queue as the private chat."""

import asyncio
import hmac
import json
import re
import secrets
import time
from urllib.parse import parse_qsl

from . import workspaces
from .bridge import QUEUE_LIMIT, QueuedText
from .center import _title
from .config import Refused
from .telegram import TelegramError
from .text import brief, clean


class Unauthorized(Exception):
    pass


def principal(raw, key, allowlist):
    """Only trust Telegram-signed launch data, never a user ID from the client."""
    if not isinstance(raw, str) or len(raw) > 16384:
        raise Unauthorized
    try:
        pairs = parse_qsl(raw, strict_parsing=True, keep_blank_values=True,
                          max_num_fields=40, errors="strict")
        data = dict(pairs)
        if len(data) != len(pairs) or any(
                not re.fullmatch(r"[a-zA-Z_0-9]+", k) or "\n" in v for k, v in pairs):
            raise Unauthorized
        sig = data.pop("hash")
        body = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        want = hmac.digest(key, body.encode(), "sha256").hex()
        if not hmac.compare_digest(want, sig) or not -30 <= time.time()-int(data["auth_date"]) <= 300:
            raise Unauthorized
        user = json.loads(data["user"])
        if (not isinstance(user, dict) or user.get("is_bot", False) is not False
                or type(user.get("id")) is not int or user["id"] not in allowlist
                or data.get("chat_type", "private") not in ("private", "sender")):
            raise Unauthorized
        return user["id"], sig
    except (KeyError, ValueError, TypeError, RecursionError):
        raise Unauthorized from None


def require(condition, reason="页面状态已变化，请刷新后再操作。"):
    if not condition:
        raise Refused(reason)


def user_text(value):
    require(isinstance(value, str) and 0 < len(value.strip()) <= 12000 and clean(value) == value,
            "内容为空、过长或含敏感信息，请检查。")
    return value.strip()


def ms(value):
    return int(value * 1000)


class MiniApp:
    def __init__(self, hub, token):
        self.hub = hub
        self.cfg = hub.cfg
        self.key = hmac.digest(b"WebAppData", token.encode(), "sha256")
        self.nonce = secrets.token_bytes(32)
        self.sessions = {}
        self.used = {}
        self.projects = dict(self.cfg.projects)
        self.scanned = 0
        self.scanning = asyncio.Lock()
        self.creating = asyncio.Lock()

    def ticket(self, *values):
        return hmac.digest(self.nonce, json.dumps(values).encode(), "sha256").hex()[:32]

    def authenticate(self, raw):
        chat, sig = principal(raw, self.key, self.cfg.allowlist)
        now = time.monotonic()
        self.used = {k: v for k, v in self.used.items() if v > now}
        self.sessions = {k: v for k, v in self.sessions.items() if v["until"] > now}
        if sig in self.used or len(self.sessions) >= 256:
            raise Unauthorized
        self.used[sig] = now + 360
        key = secrets.token_urlsafe(32)
        self.sessions[key] = dict(chat=chat, seq=0, until=now+3600)
        return {"key": key}

    async def handle(self, data):
        if not isinstance(data, dict):
            raise Unauthorized
        if data.get("op") == "auth":
            return self.authenticate(data.get("init"))
        key = data.get("key")
        client = self.sessions.get(key) if isinstance(key, str) else None
        if not client or client["until"] <= time.monotonic():
            raise Unauthorized
        chat = client["chat"]
        op = data.get("op")
        if op == "read":
            await self.scan()
            return self.snapshot(chat, data.get("thread"))
        if op == "scan":
            await self.scan(force=True)
            return self.snapshot(chat, None)
        # Claim before the first await. Never repeat an uncertain dispatch.
        seq = data.get("seq")
        require(type(seq) is int and seq > client["seq"], "操作已提交，请核对结果。")
        client["seq"] = seq
        center = self.hub.center(chat)
        require(not center.installing, "正在切换对话中心，请稍后再试。")
        if op == "create":
            async with self.creating:
                return await self.create(chat, data)
        thread = data.get("thread")
        require(type(thread) is int and thread >= 0)
        s = self.hub.sessions.get((chat, thread))
        require(s is not None and self.visible(chat, s))
        async with s.lock:
            await s.prepare()
            require(data.get("guard") == self.guard(s) and self.visible(chat, s))
            require(s.selected and not s.compacting, "请先在原话题核实项目或等待压缩完成。")
            if not s.timer:
                s.timer = asyncio.create_task(s.tick())
            notice = await self.dispatch(s, op, data)
            s.touched = time.time()
            s.db.set("touched", s.touched)
        return {"notice": notice}

    async def scan(self, force=False):
        if not force and time.monotonic() < self.scanned:
            return
        async with self.scanning:
            if self.scanned and time.monotonic() < self.scanned - (55 if force else 0):
                return
            extra = await asyncio.to_thread(workspaces.discover, self.cfg)
            self.projects = {**self.cfg.projects, **extra}
            self.scanned = time.monotonic()+60

    def project_id(self, name):
        p = self.projects.get(name)
        return self.ticket(name, str(p.root) if p else None)

    def visible(self, chat, s):
        dedicated = self.hub.center(chat).dedicated
        return (s.active_chat == chat and bool(s.selected_name or s.selected)
                and not (dedicated and s.thread in (0, dedicated)))

    def guard(self, s):
        return self.ticket(s.scope, s.epoch, s.selected_name, s.backend_name,
                           s.run.id if s.run else None, s.last_result, s.sid)

    def describe(self, s, detail=False):
        row = s.snapshot()
        r = s.run
        last = s.transcript[-1] if s.transcript else {}
        elapsed = row.elapsed
        updated = max(s.touched, row.updated, last.get("at", 0))
        item = dict(thread=s.thread, title=s.topic_name or row.title or
                    ("普通私聊" if not s.thread else f"对话 {s.thread}"),
                    agent=s.backend_name, project=self.project_id(row.project),
                    status=row.status, phase=brief(row.phase, 140), updated=ms(updated),
                    queued=len(s.queue), held=bool(s.lease), preview=brief(last.get("text", ""), 100))
        if not detail:
            return item
        item.update(guard=self.guard(s), link=self.hub.center(s.active_chat).link(s.thread),
                    messages=list(s.transcript), elapsed=elapsed, questions=s.questions.web_cards(),
                    queue=[dict(id=q.ref, text=brief(q, 256)) for q in s.queue if isinstance(q, QueuedText)],
                    timeline=[], plan=[], workers=[], supplement="", context="", partial="",
                    ready=bool(s.backend), canSteer=False)
        if r:
            ctx = s.current_context(r)
            item.update(plan=r.activity.plan, workers=list(r.activity.workers.values()),
                        timeline=[brief(m["display"], 180) for m in r.milestones[-60:]],
                        supplement=r.activity.supplement, context=(ctx or {}).get("compact_line", ""),
                        partial=clean(r.draft if r.preview else r.public_update or r.public_summary)[:9000],
                        canSteer=bool(s._backend_caps().supports_steer and not r.stopping
                                      and not s.questions.waiting and not r.pending_prompt))
        else:
            item["timeline"] = s.last_timeline or s.db.get("timeline", [])
        return item

    def snapshot(self, chat, thread):
        actors = [s for (owner, _), s in self.hub.sessions.items()
                  if owner == chat and self.visible(chat, s)]
        projects = []
        names = set()
        for name, p in self.projects.items():
            base = self.cfg.projects.get(name)
            parent = next((b.name for b in self.cfg.projects.values() if p.root.parent == b.root), "")
            projects.append(dict(id=self.project_id(name), name=brief(name, 90),
                                 root=brief(parent, 90) or "已登记工作树",
                                 folder=brief(p.root.name, 140), configured=bool(base)))
            names.add(name)
        rows = []
        current = None
        for s in actors:
            row = self.describe(s)
            rows.append(row)
            name = s.snapshot().project
            if name not in names:
                names.add(name)
                projects.append(dict(id=row["project"], name=brief(name, 90), unavailable=True))
            if type(thread) is int and thread == s.thread:
                current = self.describe(s, True)
        return dict(agents=self.cfg.backends, default=self.cfg.backend, projects=projects,
                    rows=rows, detail=current, bot=self.hub.username)

    async def create(self, chat, data):
        agent = data.get("agent")
        require(agent in self.cfg.backends, "所选 Agent 未启用。")
        p = next((p for name, p in self.projects.items()
                  if self.project_id(name) == data.get("project")), None)
        require(p, "目录已不可用，请重新选择。")
        p = await asyncio.to_thread(workspaces.revalidate, self.cfg, p)
        name = data.get("title")
        require(isinstance(name, str))
        title = _title(name.strip() or f"{agent} · {time.strftime('%m-%d %H:%M')}")
        center = self.hub.center(chat)
        require(not center.installing)
        tid = await center.create(0, title)
        s = self.hub.session(chat, tid)
        async with s.lock:
            require(not s.backend and not s.selected_name and not s.run)
            center.bind_project(s, p, agent, title)
        return {"thread": tid, "notice": "已创建话题，发送第一条消息后开始执行。"}

    async def dispatch(self, s, op, data):
        r = s.run
        if op == "send":
            require(not r, "已开始其他任务，请刷新。")
            require(not s.input, "请先在原话题完成输入或发送 /cancel。")
            await s.start_job(user_text(data.get("text")))
            return "已提交"
        if op == "release":
            require(not r and not s.queue and not s.questions.waiting and s.backend,
                    "会话已变化，请核实后再释放。")
            await s.release()
            return "已关闭会话，目录已释放。"
        require(r and not r.stopping, "本轮已结束或正在停止。")
        if op == "stop":
            await s.stop(r.id)
            return "已请求停止，等待引擎确认。"
        if op == "answer":
            return await s.questions.web_answer(data)
        if op == "queue":
            require(len(s.queue) < QUEUE_LIMIT, "队列已满，请先取消一条。")
            s.queue.append(QueuedText(user_text(data.get("text"))))
            return f"已排队，第 {len(s.queue)} 条。"
        require(op in ("cancel", "promote", "steer"))
        if op != "cancel":
            require(s._backend_caps().supports_steer and not s.questions.waiting and not r.pending_prompt,
                    "当前不能补充，请先完成问答或等待回执。")
        if op == "steer":
            text = user_text(data.get("text"))
        else:
            index = next((i for i, q in enumerate(s.queue)
                          if getattr(q, "ref", None) and q.ref == data.get("id")), None)
            require(index is not None, "这条消息已不在队列。")
            text = s.queue[index]
            del s.queue[index]  # claim before dispatch, never replay an ambiguous steer
            if op == "cancel":
                return "已取消排队。"
        try:
            return await s.supplement(text)
        except (OSError, Refused, TelegramError):
            raise Refused("补充未确认，已停止重发，请核对原任务。") from None
