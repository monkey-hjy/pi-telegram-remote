"""One topic's non-blocking question cards. All entry points run under its Bridge lock."""

import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from inspect import iscoroutine

from .backend import question_text
from .config import Refused
from .text import clean, short_target
from .ui import Button, paginate

_TITLE = "💬 任务问答 · "
_CANCEL = "本次问答已取消。"
_STALE = "这道问题已失效，回复不会作为新任务发送。"
_LIFETIME = 1800  # Panels' callback lifetime; edits must not extend a native deadline.
_OPTION_BUDGET = 1200  # plus 600 for the question, even with two UTF-16 units per character
_EVENT_FIELDS = {"type", "questions", "respond", "valid", "timeout"}
_PANEL_TIMEOUT = 5
_WRITE_TIMEOUT = 2
_NOTICE_TIMEOUT = 1.5


@dataclass(frozen=True, repr=False)
class _Question:
    text: str
    options: tuple[tuple[str, str], ...]  # original answer, public caption
    multiple: bool
    free_text: bool
    page_size: int


@dataclass(eq=False, repr=False)
class _Request:
    run_id: str
    questions: list[_Question]
    respond: Callable[[list[list[str]] | None], Awaitable[None]]
    valid: Callable[[], bool] | None
    deadline: float
    mid: int = 0
    reply_mid: int = 0
    receipt: str = ""
    answers: list[list[str]] = field(default_factory=list)
    selected: set[int] = field(default_factory=set)
    page: int = 0
    buttons: list[Button] = field(default_factory=list)

    @property
    def current(self):
        return self.questions[len(self.answers)]


def _questions(raw):
    """Bound work under the lock and validate every field before showing question one."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
        return None
    remaining = 65536
    result = []
    for q in raw:
        if not isinstance(q, dict) or q.keys() != {"text", "options", "multiple", "free_text"}:
            return None
        text, options = q["text"], q["options"]
        if (not isinstance(text, str) or len(text) > remaining or not question_text(text)
                or type(q["multiple"]) is not bool
                or type(q["free_text"]) is not bool or not isinstance(options, list)
                or len(options) > 256 or not (options or q["free_text"])):
            return None
        remaining -= len(text)
        choices = []
        labels = set()
        for pair in options:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                return None
            label, desc = pair
            if not isinstance(label, str) or not isinstance(desc, str):
                return None
            remaining -= len(label) + len(desc)
            if remaining < 0 or not question_text(label) or not question_text(desc, optional=True):
                return None
            shown = " ".join(label.split())
            if shown in labels or (shown != label and not question_text(shown)):
                return None  # never submit an ambiguous or redacted label
            labels.add(shown)
            detail = short_target(desc, 120)
            choices.append((label, shown + (f" — {detail}" if detail else "")))
        # Buttons may abbreviate, but never hide a suffix of the selected value
        # in the card body. Reduce the page size for unusually long labels.
        width = max((len(caption) for _, caption in choices), default=1)
        if width > _OPTION_BUDGET:
            return None
        result.append(_Question(
            short_target(text, 600), tuple(choices), q["multiple"], q["free_text"],
            min(5, _OPTION_BUDGET // width),
        ))
    return result


def _valid(check):
    if check is None:
        return True
    try:
        result = check()
        if iscoroutine(result):  # the contract is synchronous; fail closed
            result.close()
        return result is True
    except (Exception, asyncio.CancelledError):
        return False


async def _write(respond, answers):
    try:
        async with asyncio.timeout(_WRITE_TIMEOUT):
            await respond(answers)
        return True
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
    except Exception:
        # A pipe write can fail after delivery. Do not retry or expose the error.
        pass
    return False


def _render(req):
    q = req.current
    opts, page, pages = paginate(q.options, req.page, q.page_size)
    mode = "文字回答" if not opts else "多选" if q.multiple else "单选"
    lines = [f"{_TITLE}第 {len(req.answers) + 1}/{len(req.questions)} 题 · {mode}", q.text]
    rows = []
    for i, (label, caption) in enumerate(opts, page * q.page_size):
        lines.append(f"{i + 1}. {caption}")
        mark = ("☑ " if i in req.selected else "☐ ") if q.multiple else ""
        rows.append([Button(f"{mark}{i + 1}. {short_target(label, 44)}", "question", i)])
    if pages > 1:
        lines.append(f"选项第 {page + 1}/{pages} 页")
        nav = []
        if page:
            nav.append(Button("‹ 上一页", "question", "prev"))
        if page + 1 < pages:
            nav.append(Button("下一页 ›", "question", "next"))
        rows.append(nav)
    if q.multiple and opts:
        lines.append("勾选后点「确认选择」，再次点击可取消勾选。")
        rows.append([Button(f"确认选择（{len(req.selected)}）", "question", "confirm", "primary")])
    if q.free_text:
        rows.append([Button("文字回答", "question", "text")])
        lines.append("回复这张卡；只有一张待答卡时，也可发 /answer 内容。" + ("文字会代替已选项。" if req.selected else ""))
    rows.append([Button("取消问答", "question", "cancel", "danger")])
    return "\n".join(lines), rows


def _marked(reply):
    # Also identify cards left by a restart or a send with a lost receipt. This
    # marker can only *reject* a reply, never authorize one.
    text = reply.get("text")
    if isinstance(text, str) and text.startswith(_TITLE):
        return True
    rich = reply.get("rich_message")
    blocks = rich.get("blocks") if isinstance(rich, dict) else None
    if isinstance(blocks, list) and blocks and isinstance(blocks[0], dict):
        title = blocks[0].get("text")
        return isinstance(title, str) and title.startswith(_TITLE)
    return False


class QuestionInbox:
    def __init__(self, bridge):
        self.bridge = bridge
        self._pending: list[_Request] = []
        self._consumed = deque(maxlen=64)
        # The existing topic-scoped KV stores only a bounded deny-list of IDs.
        # Never persist the questions, replies, native handles or button tickets.
        self._cards = deque(maxlen=256)
        self._db = getattr(bridge, "db", None)
        if self._db is not None:
            with suppress(Exception):
                saved = self._db.get("question_cards", [])
                if isinstance(saved, list):
                    self._cards.extend(i for i in saved if type(i) is int and i > 0)

    @property
    def waiting(self) -> bool:
        return bool(self._pending)

    def _run_id(self):
        run = self.bridge.run
        return run.id if run and not getattr(run, "stopping", False) else None

    def _find(self, mid):
        if type(mid) is int and mid > 0:
            return next((r for r in self._pending if mid in (r.mid, r.reply_mid)), None)
        return None

    def _own_card(self, reply):
        # Bridge already verified the update's author and route. If the nested
        # original also carries metadata, it must describe this bot's card.
        tg = self.bridge.tg
        for name, attr in (("chat", "owner"), ("from", "bot_id")):
            if name in reply:
                obj = reply[name]
                ident = obj.get("id") if isinstance(obj, dict) else None
                if type(ident) is not int or ident != getattr(tg, attr, None):
                    return False
        thread = reply.get("message_thread_id")
        return "message_thread_id" not in reply or (
            type(thread) is int and thread == getattr(tg, "thread_id", 0)
        )

    async def _notice(self, text, mid=None):
        with suppress(Exception):
            async with asyncio.timeout(_NOTICE_TIMEOUT):
                await self.bridge.tg.card(text, mid=mid)

    async def _settle(self, req, *, cancel=None, submit=False):
        """Check liveness or close the request. True means it can no longer be used."""
        if req not in self._pending:
            return True
        valid = _valid(req.valid)
        answers = None
        if time.monotonic() >= req.deadline:
            note = "问题已过期。"
        elif not valid:
            note = "原生请求已撤回或失效。"
        elif req.run_id != self._run_id():
            note = "任务已结束或正在停止，问答已取消。"
        elif cancel:
            note = cancel
        elif submit:
            note = "回答已提交。"
            answers = req.answers
        else:
            return False

        # Claim the request and retire the keyboard before the first await.
        self._pending.remove(req)
        if req.mid:
            self.bridge.ui.forget(req.mid)
        if valid and not await _write(req.respond, answers):
            note = "问答已关闭，投递未确认，请核实。不会重复提交。"
        req.receipt = note
        if req.mid:
            await self._notice(_TITLE + note, req.mid)
        return True

    async def _show(self, req, *, new=False):
        old = req.mid
        if new:
            req.reply_mid = 0
        # Panels otherwise reuses keys for unchanged buttons. A fresh keyboard
        # on every toggle/page makes even a double tap a single operation.
        if old:
            self.bridge.ui.forget(old)
            req.buttons.clear()
        text, rows = _render(req)
        try:
            async with asyncio.timeout(min(_PANEL_TIMEOUT, req.deadline - time.monotonic())):
                mid = await self.bridge.panel(text, rows, None if new else old)
            if (type(mid) is not int or mid <= 0 or (new and self._find(mid))
                    or (not new and mid != old)):
                raise ValueError
        except Exception:
            await self._settle(req, cancel="问题卡投递未确认，问答已取消。")
            return
        req.mid = mid
        req.buttons = [b for row in rows for b in row]
        if new:
            self._cards.append(mid)
            if self._db is not None:
                with suppress(Exception):
                    self._db.set("question_cards", list(self._cards))
            if old:
                await self._notice(_TITLE + "本题已记录，请继续回答下一题。", old)
        await self._settle(req)  # a native cancellation can race the Telegram call

    async def offer(self, event):
        if not isinstance(event, dict) or event.get("type") != "user_question":
            return
        respond, valid = event.get("respond"), event.get("valid")
        if not callable(respond) or any(r.respond is respond for r in self._pending):
            return
        run_id = self._run_id()
        timeout = event.get("timeout", _LIFETIME)
        if (not run_id or event.keys() - _EVENT_FIELDS
                or type(timeout) not in (int, float) or not 0 < timeout < math.inf):
            if _valid(valid):
                await _write(respond, None)
            return
        deadline = time.monotonic() + min(timeout, _LIFETIME)
        questions = _questions(event.get("questions"))
        if not _valid(valid):
            return
        if not questions or time.monotonic() >= deadline:
            await _write(respond, None)
            return
        req = _Request(run_id, questions, respond, valid, deadline)
        self._pending.append(req)
        await self._show(req, new=True)

    async def _answer(self, req, values):
        req.answers.append(values)
        if len(req.answers) == len(req.questions):
            await self._settle(req, submit=True)
            return
        req.selected.clear()
        req.page = 0
        # Telegram text replies only carry a message ID, not a keyboard version.
        # A new ID prevents a delayed reply to question N from answering N+1.
        await self._show(req, new=True)

    async def on_callback(self, button, mid) -> bool:
        if getattr(button, "op", None) != "question":
            return False
        req = self._find(mid)
        # Panels.resolve returns the exact server-side Button. Equality of
        # labels/indices across renders, topics or runs is not authorization.
        if not req or not any(b is button for b in req.buttons) or await self._settle(req):
            return True
        action = button.arg
        if action == "text" and req.current.free_text:
            tg = self.bridge.tg
            result = await tg.call("sendMessage", chat_id=tg.owner, text=_TITLE+"请回复这条消息作答。",
                                   reply_markup={"force_reply": True, "input_field_placeholder": "回答当前问题"})
            tg._check_receipt(result, None)
            req.reply_mid = result["message_id"]
            self._cards.append(req.reply_mid)
            if self._db is not None:
                self._db.set("question_cards", list(self._cards))
        elif action == "cancel":
            await self._settle(req, cancel=_CANCEL)
        elif action == "confirm":
            if req.selected:
                await self._answer(req, [req.current.options[i][0] for i in sorted(req.selected)])
            else:
                await self._notice("请至少选择一项，再点「确认选择」。")
        elif action in ("prev", "next"):
            req.page += 1 if action == "next" else -1
            await self._show(req)
        elif req.current.multiple:
            req.selected.symmetric_difference_update({action})
            await self._show(req)
        else:
            await self._answer(req, [req.current.options[action][0]])
        return True

    def targets_card(self, msg):
        reply = msg.get("reply_to_message", {})
        mid = reply.get("message_id")
        return bool(mid in self._cards or self._find(mid) or _marked(reply))

    async def on_message(self, msg, text) -> bool:
        if not isinstance(msg, dict) or not isinstance(text, str):
            return False
        text = text.strip()
        cmd = ""
        if text.startswith("/"):
            head, *rest = text.split(maxsplit=1)
            cmd, addressed, target = head[1:].casefold().partition("@")
            username = getattr(self.bridge, "bot_username", "") or ""
            if cmd not in ("answer", "cancel"):
                return False
            if addressed and (not target or target != username.casefold()):
                if cmd == "cancel":
                    return False
                await self._notice("这条回答不是发给本机器人的，未作为新任务发送。")
                return True
            text = rest[0] if rest else ""

        question_command = cmd == "answer" or (cmd == "cancel" and self.waiting)
        reply = msg.get("reply_to_message")
        # Telegram may attach the topic-creation service message as the parent
        # of an ordinary /answer. This is not a reply to a question card.
        if (isinstance(reply, dict) and isinstance(reply.get("forum_topic_created"), dict)
                and reply.get("message_id") == msg.get("message_thread_id")
                and msg.get("is_topic_message") is True):
            reply = None
        if isinstance(reply, dict):
            mid = reply.get("message_id")
            req = self._find(mid)
            if not req and not question_command and not _marked(reply):
                if type(mid) is not int or mid not in self._cards:
                    return False
            if not req or not self._own_card(reply):
                await self._notice(_STALE)
                return True
        elif not question_command:
            return False
        elif not self._pending:
            await self._notice("本话题没有待回答的问题，消息不会作为新任务发送。")
            return True
        elif len(self._pending) != 1 or reply is not None:
            await self._notice("请回复对应的问题卡，或在卡片上操作。")
            return True
        else:
            req = self._pending[0]

        if await self._settle(req):
            return True
        incoming = msg.get("message_id")
        if incoming is not None:
            # Bare commands have no target ID. A message predating the card
            # must not answer (or cancel) a later question.
            if (type(incoming) is not int or incoming <= 0 or incoming in self._consumed
                    or (reply is None and incoming <= req.mid)):
                await self._notice(_STALE)
                return True
            self._consumed.append(incoming)
        if cmd == "cancel":
            await self._settle(req, cancel=_CANCEL)
        elif not req.current.free_text:
            await self._notice("本题只接受按钮选择，请在问题卡上操作。")
        elif not text:
            await self._notice("请回复问题卡，或发送 /answer 内容。")
        elif clean(text) != text:
            await self._notice("回答含敏感信息或控制字符，未提交。请重新回答或取消。")
        else:
            await self._answer(req, [text])
        return True

    def web_cards(self):
        cards = []
        for req in self._pending:
            if (req.mid and req.run_id == self._run_id() and time.monotonic() < req.deadline
                    and _valid(req.valid) and len(req.answers) < len(req.questions)):
                q = req.current
                cards.append(dict(id=req.mid, index=len(req.answers), total=len(req.questions),
                                  text=q.text, choices=[caption for _, caption in q.options],
                                  multiple=q.multiple, free=q.free_text, selected=sorted(req.selected)))
        return cards

    async def web_answer(self, data):
        # Caller holds this topic's lock and already validated the run ticket.
        req = self._find(data.get("id"))
        if (not req or req.mid != data.get("id") or type(data.get("index")) is not int
                or len(req.answers) != data["index"] or await self._settle(req)):
            raise Refused(_STALE)
        if data.get("cancel") is True:
            await self._settle(req, cancel=_CANCEL)
            return req.receipt
        q = req.current
        text = data.get("text")
        indices = data.get("choices")
        if q.free_text and isinstance(text, str) and text.strip() and not indices:
            if len(text) > 4000 or clean(text) != text:
                raise Refused("回答过长或含敏感信息。")
            values = [text.strip()]
        elif (not text and isinstance(indices, list) and indices and (q.multiple or len(indices) == 1)
              and all(type(i) is int and 0 <= i < len(q.options) for i in indices)
              and len(set(indices)) == len(indices)):
            values = [q.options[i][0] for i in sorted(indices)]
        else:
            raise Refused("请按当前问题允许的方式回答。")
        await self._answer(req, values)
        return req.receipt or "已记录，请回答下一题。"

    async def expire(self):
        if self._pending:
            await asyncio.gather(*(self._settle(r) for r in self._pending))

    async def cancel(self):
        if self._pending:
            await asyncio.gather(*(self._settle(r, cancel=_CANCEL) for r in self._pending))
