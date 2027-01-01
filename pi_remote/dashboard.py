"""Private-chat task snapshots and a single, opt-in, editable host monitor."""

import asyncio
import logging
import re
import secrets
from contextlib import suppress
from dataclasses import dataclass
from time import localtime, monotonic, strftime

from .config import Refused
from .load import HostLoad
from .telegram import TelegramError, private_route
from .text import brief, short_title
from .ui import paginate

log = logging.getLogger(__name__)


@dataclass
class TaskView:
    thread_id: int
    project: str
    backend: str
    status: str
    title: str = ""
    phase: str = ""
    elapsed: int = 0
    queued: int = 0
    run_id: str = ""
    updated: float = 0


_STATUS = {
    "running": "运行中",
    "waiting": "等待回答",
    "stopping": "停止中",
    "done": "已完成",
    "failed": "失败",
    "interrupted": "中断，待核实",
    "idle": "空闲",
    "compacting": "压缩中",
    "stopped": "已停止",
    "unsent": "结果投递未确认",
}
_ACTIVE = {"running", "waiting", "stopping", "compacting"}
_INTERVAL = 20


def _topic(thread):
    return type(thread) is int and 0 <= thread < 2**31


def _positive(n, bits=31):
    return type(n) is int and 0 < n < 2**bits


def _where(thread):
    return f"话题 #{thread}" if thread else "普通私聊"


def _stoppable(task):
    return (task.status in ("running", "waiting")
            and isinstance(task.run_id, str) and bool(task.run_id))


def _order(task):
    # Keep active topics in a stable order across pages; recent outcomes before idle.
    if task.status in _ACTIVE:
        return 0, 0, task.thread_id
    return (2 if task.status == "idle" else 1), -task.updated, task.thread_id


def _pinned_label(value):
    label = brief(value)
    if not re.fullmatch(r"[\w .()·-]+", label) or re.search(r"\d+(?:\.\d+){3}", label):
        return "—"
    return short_title(label, 24)


def _item(task, *, pinned=False):
    state = _STATUS.get(task.status, "状态未知")
    if pinned:
        # A pinned message must not repeat prompts, tool arguments or paths.
        project, backend = _pinned_label(task.project), _pinned_label(task.backend)
        phase = task.phase.partition(" ")[0]
        if not re.fullmatch(r"[\u4e00-\u9fff]{1,18}", phase):
            phase = ""
    else:
        project, backend = short_title(task.project, 28), short_title(task.backend, 20)
        phase = short_title(task.phase, 50)
    lines = [f"{_where(task.thread_id)} · {project or '未绑定'} · {backend or '—'}"]
    meta = [state]
    if task.status in _ACTIVE or task.elapsed:
        minutes, seconds = divmod(max(0, int(task.elapsed)), 60)
        meta.append(f"用时 {minutes:02d}:{seconds:02d}")
    if task.status in _ACTIVE or task.queued:
        meta.append(f"排队 {task.queued}")
    if task.updated > 0 and task.status not in _ACTIVE:
        with suppress(OSError, OverflowError, ValueError):
            meta.append(strftime("%m-%d %H:%M", localtime(task.updated)))
    lines.append(" · ".join(meta))
    if phase and phase != state:
        lines.append(f"阶段：{phase}")
    if not pinned and task.title:
        lines.append(short_title(task.title, 48))
    return "\n".join(lines)


@dataclass(frozen=True)
class _Action:
    op: str
    page: int
    target: int = 0
    run_id: str = ""


class _Keyboard:
    def __init__(self):
        self.rows = []
        self.actions = {}

    def button(self, label, op, page, task=None):
        data = "dash:" + secrets.token_urlsafe(12)
        # Copy the identity at render time, never resolve a mutable row number.
        self.actions[data] = (
            _Action(op, page, task.thread_id, task.run_id) if task else _Action(op, page)
        )
        return {"text": label, "callback_data": data}


class Dashboard:
    def __init__(self, db, bot_id, chat_id, client, snapshot, stop, *, username=""):
        if not _positive(chat_id, 52) or not _positive(bot_id, 52):
            raise Refused("任务看板仅限私聊。")
        self.db = db
        self.chat_id = chat_id
        self.client = client
        self.snapshot = snapshot
        self.stop = stop
        username = username.removeprefix("@")
        self.username = username if re.fullmatch(r"[A-Za-z0-9_]{1,32}", username) else ""
        self._panels = {}

        # The only durable state is the exact address of the opt-in monitor.
        self._key = f"dashboard:monitor:{bot_id}:{chat_id}"
        try:
            saved = db.get(self._key)
        except ValueError:  # An unreadable JSON address must not block other sessions.
            saved = None
        self._position = None
        if (isinstance(saved, dict) and _topic(saved.get("thread_id"))
                and _positive(saved.get("message_id"))):
            self._position = saved["thread_id"], saved["message_id"]
        self._monitor_lock = asyncio.Lock()
        self._page = 0
        self._due = self._backoff = 0
        self._host = HostLoad()
        self._sample_lock = asyncio.Lock()
        self._sample_due = 0
        self._metrics = ""

    async def _load(self):
        # Both surfaces use the same sample. Reading /proc or the filesystem must
        # not stall the Telegram event loop, nor reset the CPU baseline per click.
        async with self._sample_lock:
            if monotonic() >= self._sample_due:
                try:
                    self._metrics = await asyncio.to_thread(self._host.sample)
                except Exception as exc:
                    log.warning("主机指标不可用：%s", type(exc).__name__)
                    self._metrics = "主机指标暂不可用"
                self._sample_due = monotonic() + _INTERVAL
            return self._metrics

    async def _overview(self, page, *, pinned=False, note=""):
        metrics = await self._load()
        tasks = sorted((t for t in self.snapshot() if _topic(t.thread_id)), key=_order)
        visible, page, pages = paginate(tasks, page, size=5)
        active = sum(t.status in _ACTIVE for t in tasks)
        waiting = sum(t.status == "waiting" for t in tasks)
        queued = sum(t.queued for t in tasks)
        title = "主机监控" if pinned else "全局任务看板"
        lines = [f"{title} · 第 {page + 1}/{pages} 页 · {strftime('%H:%M:%S')}"]
        if note:
            lines.append(note)
        lines.extend([metrics, ""])
        lines.append(f"共 {len(tasks)} 个话题 · 活跃 {active} · 待答 {waiting} · 排队 {queued}")
        if not tasks:
            lines.append("暂无任务。")

        keys = _Keyboard()
        for task in visible:
            lines.extend(["", _item(task, pinned=pinned)])
            if pinned:
                continue
            label = _where(task.thread_id)
            if self.username and task.thread_id:
                url = f"https://t.me/{self.username}/{task.thread_id}"
                view = {"text": "查看" + label, "url": url}
            else:
                view = keys.button("查看" + label, "view", page, task)
            row = [view]
            if _stoppable(task):
                row.append(keys.button("停止" + label, "ask", page, task))
            keys.rows.append(row)

        nav = []
        op = "monitor" if pinned else "tasks"
        if page:
            nav.append(keys.button("‹ 上一页", op, page - 1))
        if not pinned:
            nav.append(keys.button("刷新", op, page))
        if page + 1 < pages:
            nav.append(keys.button("下一页 ›", op, page + 1))
        if nav:
            keys.rows.append(nav)
        if pinned:
            lines.extend(["", f"约每 {_INTERVAL} 秒更新 · /tasks 管理 · /monitor off 关闭"])
        return "\n".join(lines), keys, page

    async def _publish(self, thread, mid, text, keys, *, ttl=1800):
        result = await self.client(thread).card(text, keys.rows, mid=mid)
        if not _positive(result) or (mid is not None and result != mid):
            raise TelegramError(0, "看板消息编号未确认，不重复发送")
        now = monotonic()
        self._panels = {k: v for k, v in self._panels.items() if v[0] > now}
        self._panels.pop((thread, result), None)
        if keys.actions:
            self._panels[thread, result] = now + ttl, keys.actions
        return result

    async def _tasks(self, thread, mid=None, page=0, note=""):
        text, keys, _ = await self._overview(page, note=note)
        return await self._publish(thread, mid, text, keys)

    async def command(self, thread_id, cmd, arg=""):
        if not _topic(thread_id):
            raise Refused("无法确认话题。")
        if cmd == "tasks":
            return await self._tasks(thread_id)
        if cmd == "monitor":
            arg = arg.strip().casefold()
            if arg == "off":
                text = await self._off()
                return await self.client(thread_id).card(text)
            if arg in ("", "on"):
                sent = await self._monitor(create_at=thread_id)
                if self._position and self._position[0] != thread_id:
                    where = _where(self._position[0])
                    return await self.client(thread_id).card(f"监控已在{where} 常驻。换位置请先 /monitor off。")
                return sent
            raise Refused("用 /monitor 开启常驻监控，用 /monitor off 关闭。")

    def _take(self, thread, cb):
        # Validate the card's original topic with the same rules as the router.
        if private_route({"callback_query": cb}, (self.chat_id,)) != (self.chat_id, thread):
            return None
        mid = cb["message"]["message_id"]
        address = thread, mid
        panel = self._panels.get(address)
        if not panel or panel[0] <= monotonic() or cb["data"] not in panel[1]:
            return None
        # Claim this version before the first await, including the callback ACK.
        del self._panels[address]
        return mid, panel[1][cb["data"]]

    async def callback(self, thread_id, cb) -> bool:
        data = cb.get("data") if isinstance(cb, dict) else None
        if not isinstance(data, str) or not data.startswith("dash:"):
            return False
        if not _topic(thread_id) or not cb.get("id"):
            return True
        taken = self._take(thread_id, cb)
        answer = {} if taken else {"text": "按钮已失效，请重新打开 /tasks。", "show_alert": True}
        with suppress(TelegramError):
            await self.client(thread_id).call(
                "answerCallbackQuery", callback_query_id=cb["id"], **answer
            )
        if taken:
            mid, action = taken
            # A failed edit must not create another card or replay a stop.
            with suppress(TelegramError):
                try:
                    await self._act(thread_id, mid, action)
                except Refused as exc:
                    await self._tasks(thread_id, mid, action.page, brief(exc, 120))
        return True

    async def _act(self, thread, mid, action):
        op, page = action.op, action.page
        if op == "monitor":
            return await self._monitor(page=page, expected=(thread, mid))
        if op == "tasks":
            return await self._tasks(thread, mid, page)

        task = next((t for t in self.snapshot() if _topic(t.thread_id)
                     and t.thread_id == action.target), None)
        if not task or (op != "view" and (not _stoppable(task) or task.run_id != action.run_id)):
            raise Refused("任务已变化或已结束，请重新核对。")
        if op == "confirm":
            # stop takes the target topic lock and validates the ID again. Never
            # hold a dashboard lock here: a topic menu can itself open this board.
            await self.stop(action.target, action.run_id)
            return await self._tasks(thread, mid, page, f"已请求停止{_where(action.target)}的任务。")

        keys = _Keyboard()
        if op == "ask":
            text = (f"确认停止任务？\n\n{_item(task)}\n\n"
                    "将清空该话题的排队输入，不会撤销已完成的修改。确认按钮 60 秒内有效。")
            keys.rows.append([keys.button("取消", "tasks", page),
                              keys.button("确认停止", "confirm", page, task)])
            return await self._publish(thread, mid, text, keys, ttl=60)

        keys.rows.append([keys.button("返回看板", "tasks", page)])
        return await self._publish(thread, mid, "任务详情\n\n" + _item(task), keys)

    def _defer(self, retry=0):
        self._backoff = min(600, max(30, self._backoff * 2))
        self._due = monotonic() + max(self._backoff, retry)

    def _forget(self):
        self._panels.pop(self._position, None)
        self._position = None
        self._page = 0
        if not self._backoff:
            self._due = 0
        self.db.set(self._key, None)

    async def _pin(self, thread, mid, enabled):
        method = "pinChatMessage" if enabled else "unpinChatMessage"
        extra = {"disable_notification": True} if enabled else {}
        try:
            result = await self.client(thread).call(
                method, chat_id=self.chat_id, message_id=mid, **extra
            )
            return result is True
        except TelegramError as exc:
            # Pinning is optional. Never re-pin on a tick, a restart or another /monitor.
            if exc.code == 429:
                self._defer(exc.retry)
            return False

    async def _off(self):
        async with self._monitor_lock:
            if not self._position:
                return "当前未开启常驻监控。"
            thread, mid = self._position
            self._forget()  # Disable even if Telegram refuses cleanup.
            unpinned = False
            if not self._backoff or monotonic() >= self._due:
                self._due = self._backoff = 0
                unpinned = await self._pin(thread, mid, False)
                if not self._backoff:
                    with suppress(TelegramError):
                        await self.client(thread).card("常驻监控已关闭。用 /monitor 可重新开启。", mid=mid)
            return "常驻监控已关闭。" + ("" if unpinned else "若原卡仍置顶，请手动取消。")

    async def _monitor(self, *, create_at=None, page=None, expected=None):
        async with self._monitor_lock:
            if expected is not None and self._position != expected:
                return
            if self._position is None and create_at is None:
                return
            now = monotonic()
            if now < self._due and (self._backoff or page is None):
                return
            thread, mid = self._position or (create_at, None)
            try:
                selected = self._page if page is None else page
                text, keys, page = await self._overview(selected, pinned=True)
                sent = await self._publish(thread, mid, text, keys)
            except TelegramError as exc:
                if mid and exc.code in (400, 403, 404):
                    self._forget()  # Missing/closed/uneditable: never auto-create another message.
                else:
                    self._defer(exc.retry)
                return
            except Exception as exc:
                self._defer()
                log.warning("监控刷新未完成：%s", type(exc).__name__)
                return
            self._page = page
            self._backoff = 0
            if now >= self._due:
                self._due = monotonic() + _INTERVAL
            if mid is None:
                self._position = thread, sent
                self.db.set(self._key, {"thread_id": thread, "message_id": sent})
                await self._pin(thread, sent, True)
            return sent

    async def tick(self):
        # Ticks only edit a known message. They never send, pin, or wait behind another edit.
        if self._position and monotonic() >= self._due and not self._monitor_lock.locked():
            await self._monitor()
