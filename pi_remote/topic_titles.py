"""Best-effort private sidebar names. Only explicitly watched work topics are eligible."""

import asyncio
import re
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from .backend import BACKEND_LABELS
from .telegram import TelegramError, _valid_id
from .text import clean, short_title

if TYPE_CHECKING:
    from .topic_session import TopicSession

_STATUS = {
    "idle": ("⚪", "空闲"),
    "running": ("🔵", "运行中"),
    "waiting": ("🟠", "待回答"),
    "stopping": ("🟡", "停止中"),
    "compacting": ("🟣", "压缩中"),
    "done": ("🟢", "已完成"),
    "failed": ("🔴", "失败"),
    "stopped": ("⚫", "已停止"),
    "interrupted": ("🟡", "待核实"),
    "unsent": ("🟡", "待核实"),
}
_PRIVATE = re.compile(
    r"[/\\@|<>;&$=~\x60]|\.\.|(?:^|\s)--?\S|\d{7,}|[a-f0-9]{16,}"
    r"|\b[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\b"
    r"|(?:\d+\.){3}\d+|(?:^|\s)\.\w|\w\.[a-z]\w*\b"
    r"|\b(?:sudo|sh|bash|zsh|git|curl|wget|ssh|scp|python\d*|npm|npx|cat|cd|rm|echo)\s",
    re.IGNORECASE,
)
# These are generated directory identity hints, not part of the project's short name.
_TAG = re.compile(r" · (?:[a-f0-9]{10}|WT-[a-f0-9]{12})$")
_POLL = 0.75
_GAP = 4.0


def _label(value, fallback, limit):
    if (not isinstance(value, str) or not value.strip() or not value.isprintable()
            or clean(value) != value or _PRIVATE.search(value)):
        return fallback
    return short_title(value, limit)


def topic_title(agent, project, title, status):
    """Render only the bound name and explicit logical title, never the task summary."""
    dot, state = _STATUS.get(status, _STATUS["interrupted"])
    label = BACKEND_LABELS.get(agent, "Agent")
    if isinstance(title, str):
        title = title.removeprefix(label + " · ")
    if agent == "claude":
        label = "Claude Code"
    if isinstance(project, str):
        project = _TAG.sub("", project)
    # 48 user code points at two UTF-16 units each plus <= 28 fixed units.
    return f"{dot} {label} · {_label(project, '项目', 20)} · {_label(title, '工作对话', 28)} · {state}"


@dataclass
class _Watch:
    session: "TopicSession"
    shown: str | None
    due: float
    failures: int = 0
    uncertain: str | None = None


class TopicTitles:
    """One outstanding edit per destination. No RPC runs on a topic's input lane."""

    def __init__(self, hub):
        self.hub = hub
        self._watched = {}
        self._jobs = {}

    def _eligible(self, s):
        if (not _valid_id(s.thread) or not _valid_id(s.active_chat, bits=52)
                or s.active_chat not in self.hub.cfg.allowlist
                or self.hub.sessions.get((s.active_chat, s.thread)) is not s
                or not s.selected or not s.selected_name or getattr(s, "title_paused", False)):
            return False
        center = self.hub.center(s.active_chat)
        return center.native and s.thread != center.dedicated

    def watch(self, session, *, initial=None):
        if not self._eligible(session):
            return
        key = session.active_chat, session.thread
        entry = self._watched.get(key)
        if not entry or entry.session is not session:
            self._watched[key] = _Watch(session, initial, monotonic() + _POLL)
        elif initial is not None:
            entry.shown = initial
            entry.uncertain = None

    def pause(self, session):
        key = session.active_chat, session.thread
        entry = self._watched.get(key)
        if entry and entry.session is session:
            del self._watched[key]

    @staticmethod
    def _name(s):
        return topic_title(s.backend_name, s.selected_name, s.topic_name, s.snapshot().status)

    def _tick(self):
        now = monotonic()
        for key, entry in tuple(self._watched.items()):
            if not self._eligible(entry.session):
                del self._watched[key]
                continue
            if key in self._jobs or entry.due > now:
                continue
            try:
                if self._name(entry.session) == (entry.uncertain or entry.shown):
                    continue
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                # A malformed legacy snapshot must not stop other users' updates.
                entry.due = now + 60
                continue
            # Keep the slot even if the old watch is paused and later re-enabled.
            self._jobs[key] = asyncio.create_task(self._edit(key, entry))

    async def _edit(self, key, entry):
        session = entry.session
        name = None
        try:
            # Recheck after scheduling. A user can rename or close a topic in the meantime.
            if self._watched.get(key) is not entry or not self._eligible(session):
                return
            name = self._name(session)
            if name == (entry.uncertain or entry.shown):
                return
            try:
                async with asyncio.timeout(20):
                    ok = await session.tg.call("editForumTopic", name=name)
                if ok is not True:
                    raise TelegramError(0, "未确认改名")
            except TelegramError as exc:
                if exc.code == 400 and "not modified" in str(exc).replace("_", " ").lower():
                    pass
                elif exc.code in (400, 401, 403, 404):
                    # Missing/deleted topics and revoked permissions are not transient.
                    entry.due = float("inf")
                    return
                else:
                    raise
            entry.shown = name
            entry.uncertain = None
            entry.failures = 0
            entry.due = monotonic() + _GAP
        except Exception as exc:
            # Even a lost acknowledgment may have changed the server's title. Only
            # reconcile the latest snapshot after backoff, never replay old states.
            retry = exc.retry if isinstance(exc, TelegramError) else 0
            if not isinstance(exc, TelegramError) or not exc.code:
                entry.uncertain = name
            entry.failures = min(7, entry.failures + 1)
            entry.due = monotonic() + max(retry, min(600, 5 * 2**entry.failures))
        finally:
            self._jobs.pop(key, None)

    async def run(self):
        try:
            while True:
                self._tick()
                await asyncio.sleep(_POLL)
        finally:
            jobs = tuple(self._jobs.values())
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            self._jobs.clear()
            self._watched.clear()
