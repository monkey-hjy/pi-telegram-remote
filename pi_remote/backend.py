"""统一 Agent 后端抽象与 Pi 后端适配，兼容现有 Pi / FakePi 接口与双引擎切换。"""

import asyncio
import re
import time
from contextlib import suppress
from dataclasses import dataclass

from .attachments import image_parts
from .config import Refused
from .text import clean


@dataclass(frozen=True)
class BackendCapabilities:
    name: str
    label: str
    supports_auto_compaction_toggle: bool = False
    supports_compact_cancel: bool = False
    supports_session_name: bool = True
    supports_steer: bool = True
    supports_account_quota: bool = False
    supports_quota_display: bool = False
    supports_compact: bool = True
    completed_label: str = "✓ 任务完成"
    supports_compact_instructions: bool = False
    supports_handoff: bool = True
    supports_recent_answer: bool = True


PI_CAPABILITIES = BackendCapabilities(
    name="pi",
    label="Pi",
    supports_auto_compaction_toggle=True,
    supports_compact_cancel=True,
    supports_compact_instructions=True,
    supports_session_name=True,
    supports_steer=True,
    supports_account_quota=False,
    supports_quota_display=False,
    supports_compact=True,
)


CODEX_CAPABILITIES = BackendCapabilities(
    name="codex",
    label="Codex",
    supports_auto_compaction_toggle=False,
    supports_compact_cancel=False,
    supports_session_name=True,
    supports_steer=True,
    supports_account_quota=True,
    supports_quota_display=True,
    supports_compact=True,
)


AGY_CAPABILITIES = BackendCapabilities(
    name="agy",
    label="Agy",
    supports_auto_compaction_toggle=False,
    supports_compact_cancel=False,
    supports_session_name=False,
    supports_steer=True,
    supports_account_quota=True,
    supports_quota_display=True,
    supports_compact=False,
)

CLAUDE_CAPABILITIES = BackendCapabilities(
    name="claude",
    label="Claude",
    supports_auto_compaction_toggle=False,
    supports_compact_cancel=False,
    supports_session_name=True,
    supports_steer=True,
    supports_account_quota=False,
    supports_quota_display=False,
    supports_compact=False,
    completed_label="✓ 本轮回复结束",
    supports_handoff=False,
    supports_recent_answer=False,
)

BACKEND_LABELS = {"pi": "Pi", "codex": "Codex", "agy": "Agy", "claude": "Claude"}


def backend_label(name: str) -> str:
    return BACKEND_LABELS.get(name, name)


def model_key(m):
    """将模型信息规范化为 (provider, id) 二元组。"""
    if isinstance(m, (list, tuple)) and len(m) == 2:
        return (str(m[0] or ""), str(m[1] or ""))
    if isinstance(m, dict):
        return (str(m.get("provider") or ""), str(m.get("id") or m.get("model") or ""))
    if isinstance(m, str) and m:
        return ("", m)
    return ("", "")


def model_label(m):
    key = model_key(m) if not isinstance(m, tuple) else m
    return " / ".join(filter(None, key)) or "未选择"


# Some extensions (and even Codex app tools) use choice dialogs for consent.
# In addition to checking each protocol's fields, refuse obvious credential
# and permission prompts, including those disguised as ordinary options.
_PRIVATE_DIALOG = re.compile(
    r"(?<![a-z0-9])(?:password|passwd|passphrase|passcode|otp|pin|credentials?|secrets?|"
    r"(?:api|private|access|secret)[ _-]?key|(?:access|refresh|auth|bot)?[ _-]?token|"
    r"verification code|permissions?|approv(?:al|e)|authori[sz](?:e|ation)|consent|allow|grant access|"
    r"sudo|(?:run|execute) (?:the |this )?(?:shell |bash )?(?:command|tool|script))(?![a-z0-9])"
    r"|^\s*(?:accept|decline|deny|同意|拒绝)\s*$"
    r"|密码|口令|密钥|秘钥|私钥|令牌|凭据|凭证|验证码|助记词|权限|审批|批准|授权|允许|提权"
    r"|(?:是否|确认)(?:执行|运行|调用|写入|删除)|(?:执行|运行)(?:命令|脚本)|调用工具",
    re.IGNORECASE,
)


def question_text(value, *, optional=False) -> bool:
    # Never present a redacted label and then send its hidden original value.
    return (isinstance(value, str) and (optional or bool(value.strip()))
            and clean(value) == value and not _PRIVATE_DIALOG.search(value))


def tool_question(data: dict, *, multiple=False, free_text=False) -> dict | None:
    """The shared display subset of Codex and Claude tool questions."""
    text = data.get("question")
    if not question_text(text) or not question_text(data.get("header", ""), optional=True):
        return None
    if type(multiple) is not bool or type(free_text) is not bool or data.get("isSecret", False) is not False:
        return None
    choices = data.get("options")
    if choices is None and free_text:
        choices = []
    if not isinstance(choices, list) or len(choices) > 256 or not (choices or free_text):
        return None
    options = []
    labels = set()
    for choice in choices:
        if not isinstance(choice, dict) or choice.keys() - {"label", "description", "preview"}:
            return None
        label, desc = choice.get("label"), choice.get("description", "")
        if (not question_text(label) or label.strip() in labels
                or not question_text(desc, optional=True)
                or not question_text(choice.get("preview", ""), optional=True)):
            return None
        labels.add(label.strip())
        options.append((label, desc))
    return {"text": text, "options": options, "multiple": multiple, "free_text": free_text}


def _valid_answers(questions, answers):
    if not isinstance(answers, list) or len(answers) != len(questions):
        return False
    for question, values in zip(questions, answers):
        if not isinstance(values, list) or not values or (not question["multiple"] and len(values) != 1):
            return False
        if not all(isinstance(v, str) and v.strip() and clean(v) == v for v in values):
            return False
        if len(set(values)) != len(values):
            return False
        if question["free_text"] and len(values) == 1:
            continue
        if set(values) - {label for label, _ in question["options"]}:
            return False
    return True


@dataclass(repr=False)
class _PendingQuestion:
    source: dict
    item_id: str | None
    timer: asyncio.Task | None = None


class QuestionRequests:
    """One backend's inbound requests, independent of its outgoing RPC IDs."""

    def __init__(self):
        # Keep consumed IDs (not answers) until the next turn to ignore replays.
        self._requests: dict[str | int, _PendingQuestion | None] = {}

    def __contains__(self, rid):
        return type(rid) in (str, int) and rid in self._requests

    def replayed(self, rid, source):
        """Ignore exact replays. A conflicting use of a live ID must fail closed."""
        request = self._requests[rid]
        if request is None or request.source == source:
            return True
        self.revoke(rid)
        return False

    def revoke(self, rid):
        if rid in self:
            request = self._requests[rid]
            self._requests[rid] = None
            if request and request.timer:
                request.timer.cancel()

    def revoke_item(self, item_id):
        if item_id:
            for rid, request in self._requests.items():
                if request and request.item_id == item_id:
                    self.revoke(rid)

    def clear(self):
        for rid in self._requests:
            self.revoke(rid)
        self._requests.clear()

    def event(self, rid, questions, send, active, *, source, item_id=None, timeout=None, auto_cancel=False):
        request = _PendingQuestion(source, item_id)
        self._requests[rid] = request
        deadline = time.monotonic() + timeout if timeout is not None else None

        def current():
            # Object identity prevents a stale closure answering a reused ID.
            return self._requests.get(rid) is request and active()

        def valid() -> bool:
            return current() and (deadline is None or time.monotonic() < deadline)

        async def respond(answers: list[list[str]] | None):
            if not valid():
                return
            self.revoke(rid)  # claim before the first await, even if the write fails
            await send(answers if _valid_answers(questions, answers) else None)

        async def expire():
            await asyncio.sleep(deadline - time.monotonic())
            if current():
                self._requests[rid] = None
                with suppress(Refused, OSError):
                    async with asyncio.timeout(2):
                        await send(None)

        event = {
            "type": "user_question", "valid": valid, "respond": respond,
            "questions": [{**q, "options": list(q["options"])} for q in questions],
        }
        if timeout is not None:
            event["timeout"] = timeout
            if auto_cancel:  # Codex expects the host to resolve; Pi expires its own dialogs.
                request.timer = asyncio.create_task(expire())
        return event


class PiBackend:
    """将原生 Pi（或测试用 FakePi）适配为统一的 Backend 接口。"""

    capabilities = PI_CAPABILITIES

    def __init__(self, client):
        self.raw = client
        self._questions = QuestionRequests()
        self._turn_started = 0.0

    @property
    def events(self):
        return self.raw.events

    @property
    def dead(self) -> bool:
        return bool(self.raw.dead)

    async def start(self, config, project, sid, file, lease):
        self._questions.clear()
        data = await self.raw.start(config, project, sid, file, lease)
        if isinstance(data, dict):
            data.setdefault("backend", "pi")
        return data

    async def get_state(self):
        data = await self.raw.ask("get_state")
        if isinstance(data, dict):
            data.setdefault("backend", "pi")
        return data

    async def get_stats(self):
        return await self.raw.ask("get_session_stats")

    async def get_account_quota(self, *, refresh: bool = True):
        del refresh
        return None

    async def get_available_models(self):
        data = await self.raw.ask("get_available_models")
        models = data.get("models", []) if isinstance(data, dict) else []
        return sorted({model_key(m) for m in models if all(model_key(m))})

    async def get_available_thinking_levels(self):
        data = await self.raw.ask("get_available_thinking_levels")
        levels = data.get("levels", []) if isinstance(data, dict) else []
        return [str(v) for v in levels if isinstance(v, str) and v]

    async def set_model(self, provider, model_id):
        await self.raw.ask("set_model", provider=provider, modelId=model_id)
        info = await self.get_state()
        if model_key(info.get("model")) != (provider, model_id):
            raise Refused("Pi 未确认切换，请刷新模型列表。")
        return info

    async def set_thinking_level(self, level):
        await self.raw.ask("set_thinking_level", level=level)
        info = await self.get_state()
        if info.get("thinkingLevel") != level:
            raise Refused("Pi 未确认推理强度。")
        return info

    async def set_auto_compaction(self, enabled: bool):
        await self.raw.ask("set_auto_compaction", enabled=enabled)
        return await self.get_state()

    async def set_session_name(self, name: str):
        await self.raw.ask("set_session_name", name=name)

    async def start_turn(self, text: str):
        self._questions.clear()
        self._turn_started = time.monotonic()
        images = image_parts(text)
        res = await self.raw.ask("prompt", message=str(text), **({"images": images} if images else {}))
        if isinstance(res, dict) and res.get("disposition") == "awaiting_ui":
            return {"pending_id": res["pending_id"]}
        handled = isinstance(res, dict) and res.get("disposition") == "handled"
        return {"handled": handled}

    async def steer(self, text: str):
        images = image_parts(text)
        await self.raw.ask("steer", message=str(text), **({"images": images} if images else {}))

    async def abort(self):
        self._questions.clear()
        await self.raw.ask("abort")

    async def compact(self, instructions: str = "", *, timeout: int = 180):
        kwargs = {"customInstructions": instructions} if instructions else {}
        return await self.raw.ask("compact", timeout=timeout, **kwargs)

    async def get_messages(self):
        data = await self.raw.ask("get_messages")
        return data.get("messages", []) if isinstance(data, dict) else []

    def user_question(self, event: dict) -> dict | None:
        """Normalize RPC extension dialogs, never a confirm or a status event."""
        if not isinstance(event, dict) or event.get("type") != "extension_ui_request" or self.dead:
            return None
        rid, method, title = event.get("id"), event.get("method"), event.get("title")
        if not isinstance(rid, str) or not rid.strip() or rid in self._questions or not question_text(title):
            return None
        if method not in ("select", "input", "editor") or event.get("isSecret", False) is not False:
            return None
        field = {"select": "options", "input": "placeholder", "editor": "prefill"}[method]
        if event.keys() - {"type", "method", "id", "title", "timeout", "_received", "isSecret", field}:
            return None
        options = []
        if method == "select":
            labels = event.get("options")
            if not isinstance(labels, list) or not 1 <= len(labels) <= 256 or not all(question_text(s) for s in labels):
                return None
            if len({s.strip() for s in labels}) != len(labels):
                return None
            options = [(s, "") for s in labels]
        elif not question_text(event.get(field, ""), optional=True):
            return None  # Do not copy editor contents or placeholder data to Telegram.

        now = time.monotonic()
        received = event.get("_received", now)
        if type(received) not in (int, float) or not self._turn_started <= received <= now:
            return None
        timeout = event.get("timeout")
        if timeout is not None:
            if type(timeout) not in (int, float) or not 0 < timeout <= 2**31 - 1:
                return None
            timeout = timeout / 1000 - (now - received)
            if timeout <= 0:
                return None

        client = self.raw

        async def reply(answers):
            result = {"value": answers[0][0]} if answers else {"cancelled": True}
            await client.send({"type": "extension_ui_response", "id": rid, **result})

        question = {"text": title, "options": options, "multiple": False, "free_text": method != "select"}
        return self._questions.event(rid, [question], reply, lambda: self.raw is client and not self.dead,
                                     source=event, timeout=timeout)

    async def handle_ui_request(self, event: dict):
        rid = event.get("id")
        method = event.get("method")
        if not rid or self.dead or method not in ("input", "confirm", "select", "editor"):
            return
        if rid in self._questions and self._questions.replayed(rid, event):
            return
        await self.raw.send(
            {"type": "extension_ui_response", "id": rid, "cancelled": True}
        )

    async def close(self) -> bool:
        self._questions.clear()
        return await self.raw.close()
