import asyncio
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException, HTTPSConnection
from typing import NamedTuple

from .attachments import media
from .config import Refused
from .presentation import panel_blocks, probe_blocks
from .rich import RichFormatError, batches, flat, payload, plain, rich_blocks, split_units
from .text import brief, clean

log = logging.getLogger(__name__)


def _valid_id(value, *, bits=31, minimum=1):
    # Bot API Integer is signed 32-bit by default; private chat IDs use up to 52 bits.
    return type(value) is int and minimum <= value < 2**bits


def _valid_text(value, *, max_bytes=None):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        size = len(value.encode())
    except UnicodeEncodeError:
        return False
    return max_bytes is None or size <= max_bytes


def _private_chat_id(msg):
    chat = msg.get("chat")
    if (
        not isinstance(chat, dict)
        or chat.get("type") != "private"
        or not _valid_id(chat.get("id"), bits=52)
        or chat.get("is_direct_messages")
        or "business_connection_id" in msg
        or "direct_messages_topic" in msg
    ):
        return None
    return chat["id"]


def _message_thread(msg):
    # An explicit ID is sufficient without is_topic_message. Zero is only an
    # internal sentinel; contradictory or incomplete topic metadata is unsafe.
    if "message_thread_id" not in msg:
        return 0 if msg.get("is_topic_message", False) is False else None
    thread = msg["message_thread_id"]
    if not _valid_id(thread) or msg.get("is_topic_message", True) is not True:
        return None
    return thread


def private_route(update, allowlist, *, topic_event=None) -> tuple[int, int] | None:
    """Return (chat, topic) for a private text or click; topic 0 is unthreaded."""
    if not isinstance(update, dict) or not allowlist:
        return None
    if "callback_query" in update:
        query = update["callback_query"]
        if (
            "message" in update
            or not isinstance(query, dict)
            or "inline_message_id" in query
            or "game_short_name" in query
            or not _valid_text(query.get("id"))
            or not _valid_text(query.get("data"), max_bytes=64)
        ):
            return None
        msg = query.get("message")
        if not isinstance(msg, dict) or not _valid_id(msg.get("message_id")):
            return None
        author = query.get("from")  # The card itself is normally authored by the bot.
    else:
        msg = update.get("message")
        if not isinstance(msg, dict):
            return None
        if topic_event:
            if topic_event not in ("forum_topic_edited", "forum_topic_created"):
                return None
            edit = msg.get(topic_event)
            if (not isinstance(edit, dict) or not _valid_text(edit.get("name"), max_bytes=512)
                    or "text" in msg or media(msg) or not _valid_id(msg.get("message_thread_id"))
                    or not _valid_id(msg.get("message_id"))):
                return None
        elif media(msg):
            if ("text" in msg or ("photo" in msg and "document" in msg)
                    or not _valid_id(msg.get("message_id"))):
                return None
        elif not _valid_text(msg.get("text")):
            return None
        if "message_id" in msg and not _valid_id(msg["message_id"]):
            return None
        author = msg.get("from")

    chat_id = _private_chat_id(msg)
    if (
        chat_id is None
        or not isinstance(author, dict)
        or type(author.get("id")) is not int
        or author["id"] != chat_id
        or author.get("is_bot", False) is not False
        or not any(type(uid) is int and uid == chat_id for uid in allowlist)
        or "sender_chat" in msg
        or "sender_business_bot" in msg
        or "via_bot" in msg
    ):
        return None
    # InaccessibleMessage has date=0 and cannot establish the card's original topic.
    if "date" in msg and (type(msg["date"]) is not int or msg["date"] <= 0):
        return None
    thread = _message_thread(msg)
    if thread is None:
        return None
    # A reply's target message_id is not a topic ID. reply_to_message is in the
    # same thread; never infer a missing route from it (or from external_reply).
    if "reply_to_message" in msg:
        reply = msg["reply_to_message"]
        if not isinstance(reply, dict) or not _valid_id(reply.get("message_id")):
            return None
        if "chat" in reply and _private_chat_id(reply) != chat_id:
            return None
        if "message_thread_id" in reply or "is_topic_message" in reply:
            if _message_thread(reply) != thread:
                return None
    return chat_id, thread


def widget_data(text, progress=None):
    # Telegram constrains serialized state in UTF-8 bytes, including JSON escapes.
    while True:
        raw = json.dumps(
            {"text": text, "progress": progress},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if len(raw.encode()) <= 1024:
            return raw
        text = text[: len(text) * 3 // 4]


class ProbeResult(NamedTuple):
    passed: bool
    note: str


class TelegramError(RuntimeError):
    def __init__(self, code, description="", retry=0):
        self.code = code if type(code) is int else 0
        self.retry = retry if type(retry) is int and retry > 0 else 0
        super().__init__(f"Telegram {self.code}：" + brief(description, 180))


def copy_keyboard(blocks):
    """Copy only literal pre blocks, never interpret model text as callback markup."""

    def snippets(group):
        for block in group:
            if block["type"] == "pre":
                yield clean(flat(block["text"]))
            elif block["type"] in ("details", "blockquote"):
                yield from snippets(block["blocks"])

    texts = list(snippets(blocks))
    buttons = []
    for i, text in enumerate(texts, 1):
        # CopyTextButton accepts at most 256 characters. Count UTF-16 units
        # conservatively for clients; longer blocks retain native pre controls.
        if not text or len(text.encode("utf-16-le")) > 512:
            continue
        label = "📋 复制" if len(texts) == 1 else f"📋 复制第 {i} 块"
        buttons.append([{"text": label, "copy_text": {"text": text}}])
        if len(buttons) == 8:
            break
    return buttons


class Telegram:
    def __init__(self, token, owner):
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise ValueError("无效的 TELEGRAM_BOT_TOKEN 格式。")
        self.url = "https://api.telegram.org/bot" + token + "/"
        self.bot_id = int(token.split(":", 1)[0])
        self._init_view(owner)

    def _init_view(self, owner):
        self.owner = owner
        self.widgets = set()
        self.simple = False
        self._warned_receipt = False

    def for_topic(self, chat_id: int, thread_id: int = 0) -> "Telegram":
        """Create independent presentation state over this client's transport."""
        if not _valid_id(chat_id, bits=52) or not _valid_id(thread_id, minimum=0):
            raise ValueError("无效的私聊或话题编号。")
        return _TopicTelegram(self, chat_id, thread_id)

    def _file_bytes(self, path, limit):
        # Only Telegram's API host. Do not follow redirects or report the private URL.
        client = HTTPSConnection("api.telegram.org", timeout=25)
        try:
            url = "/file" + urllib.parse.urlsplit(self.url).path + urllib.parse.quote(path, safe="/")
            client.request("GET", url)
            response = client.getresponse()
            if response.status != 200 or (response.length is not None and response.length > limit):
                raise Refused("Telegram 附件不可用或超过 20 MB。")
            return response.read(limit + 1)
        finally:
            client.close()

    async def download(self, item, limit):
        try:
            info = await self.call("getFile", file_id=item.file_id)
            path = info.get("file_path") if isinstance(info, dict) else None
            if (not isinstance(path, str) or not path.isprintable() or len(path) > 2048
                    or any(part in ("", ".", "..") for part in path.split("/"))
                    or info.get("file_unique_id") != item.unique):
                raise Refused("Telegram 附件信息无法核实。")
            size = info.get("file_size", item.size)
            if type(size) is not int or not 0 <= size <= limit:
                raise Refused("Telegram 单个文件不能超过 20 MB。")
            async with asyncio.timeout(45):
                data = await asyncio.to_thread(self._file_bytes, path, limit)
            if (not data or len(data) > limit or (size and size != len(data))
                    or (item.size and item.size != len(data))):
                raise Refused("附件下载不完整或过大，未发给 Agent。")
            return data
        except (TelegramError, OSError, HTTPException, UnicodeError):
            raise Refused("Telegram 附件下载失败。请确认文件不超过 20 MB 后重发。") from None

    def _post(self, method, payload):
        request = urllib.request.Request(
            self.url + method,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            try:
                with urllib.request.urlopen(
                    request, timeout=40 if method == "getUpdates" else 12
                ) as r:
                    d = json.load(r)
            except urllib.error.HTTPError as e:
                try:
                    d = json.loads(e.read(16384))
                except (ValueError, UnicodeError):
                    raise TelegramError(e.code, "服务拒绝请求") from None
            if not isinstance(d, dict) or type(d.get("ok")) is not bool:
                raise TelegramError(0, "服务回执异常，结果未知")
            if not d["ok"]:
                params = d.get("parameters")
                raise TelegramError(
                    d.get("error_code", 0),
                    d.get("description", "请求失败"),
                    params.get("retry_after") if isinstance(params, dict) else 0,
                )
            result = d.get("result")
            valid = result is not None
            if method == "getMe":
                valid = (isinstance(result, dict) and type(result.get("id")) is int and result["id"] > 0
                         and isinstance(result.get("username"), str) and bool(result["username"]))
            elif method == "getWebhookInfo":
                valid = isinstance(result, dict) and isinstance(result.get("url"), str)
            elif method == "getUpdates":
                valid = isinstance(result, list) and all(
                    isinstance(u, dict) and type(u.get("update_id")) is int and u["update_id"] >= 0
                    for u in result
                )
            if not valid:
                raise TelegramError(0, "服务回执缺少有效结果，投递未确认")
            return result
        except (OSError, HTTPException, ValueError):
            # Exceptions from urllib may contain the secret URL. Never propagate them.
            raise TelegramError(0, "网络错误，发送结果未知") from None

    async def call(self, method, **payload):
        for attempt in range(2):
            try:
                return await asyncio.to_thread(self._post, method, payload)
            except TelegramError as e:
                if e.code == 429 and method != "editForumTopic" and attempt == 0 and 0 < e.retry <= 20:
                    await asyncio.sleep(e.retry)
                    continue
                raise

    async def _text_card(
        self, text, keyboard=None, mid=None, *, preformatted=False, language=None
    ):
        text = clean(text)
        first = next(split_units(text, 3980), "")
        if len(first) < len(text):
            text = first + "\n…"
        payload = {
            "chat_id": self.owner,
            "text": text,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {"inline_keyboard": keyboard or []},
        }
        if mid:
            payload["message_id"] = mid
        else:
            payload["protect_content"] = False
        if preformatted:
            entity = {
                "type": "pre",
                "offset": 0,
                "length": len(text.encode("utf-16-le")) // 2,
            }
            if language:
                entity["language"] = language
            payload["entities"] = [entity]
        try:
            try:
                r = await self.call("editMessageText" if mid else "sendMessage", **payload)
            except TelegramError as e:
                if not (preformatted and keyboard and mid is None and e.code == 400):
                    raise
                # A definite rejection can safely retry without optional buttons.
                payload.pop("reply_markup", None)
                r = await self.call("sendMessage", **payload)
        except TelegramError as e:
            if mid and e.code == 400 and "not modified" in str(e).lower():
                return mid
            raise
        self._check_receipt(r, mid)
        return r["message_id"]

    @staticmethod
    def _check_receipt(receipt, expected):
        # A missing or unusable ID cannot identify an editable process card.
        mid = receipt.get("message_id") if isinstance(receipt, dict) else None
        if type(mid) is not int or mid <= 0 or (expected is not None and mid != expected):
            raise TelegramError(0, "消息编号未获确认，不重复发送")

    async def native(self, blocks, keyboard=None, mid=None):
        req = {"chat_id": self.owner, "rich_message": payload(blocks)}
        if keyboard or mid is not None:
            req["reply_markup"] = {"inline_keyboard": keyboard or []}
        if mid is None:
            req["protect_content"] = False
        else:
            req["message_id"] = mid
        r = await self.call(
            "sendRichMessage" if mid is None else "editMessageText", **req
        )
        self._check_receipt(r, mid)
        rich = r.get("rich_message")
        if not self._warned_receipt and not (
            isinstance(rich, dict) and isinstance(rich.get("blocks"), list)
        ):
            self._warned_receipt = True
            log.warning(
                "Telegram 已接受消息，但没有返回 rich_message.blocks；可用 /richcheck 核实。"
            )
        return r

    async def card(self, text, keyboard=None, mid=None, *, blocks=None):
        text = clean(text)
        if mid in self.widgets:
            # Only reached while recovering a card left by the pre-rich build.
            await self.call(
                "editMessageCaption",
                chat_id=self.owner,
                message_id=mid,
                caption=text[:500],
                reply_markup={"inline_keyboard": keyboard or []},
            )
            await self.call(
                "editMessageWidgetData",
                chat_id=self.owner,
                message_id=mid,
                chat_data=widget_data(text),
            )
            self.widgets.discard(mid)
            return mid
        if not self.simple:
            try:
                return (await self.native(blocks or panel_blocks(text), keyboard, mid))[
                    "message_id"
                ]
            except TelegramError as e:
                if mid is not None and e.code == 400 and "not modified" in str(e).lower():
                    return mid
                if e.code not in (400, 404):
                    raise
            except RichFormatError:
                pass
        return await self._text_card(text, keyboard, mid)

    async def send_blocks(self, blocks, *, simple=False):
        async def fallback(group):
            pending = []

            async def flush():
                for part in split_units("\n\n".join(pending), 3800):
                    await self._text_card(part)
                pending.clear()

            async def visit(block):
                kind = block["type"]
                if kind == "pre":
                    await flush()
                    for part in split_units(clean(flat(block["text"])), 3800):
                        await self._text_card(
                            part,
                            copy_keyboard([{"type": "pre", "text": part}]),
                            preformatted=True,
                            language=block.get("language"),
                        )
                elif kind in ("details", "blockquote"):
                    if kind == "details":
                        pending.append(flat(block["summary"]))
                    for child in block["blocks"]:
                        await visit(child)
                    if kind == "blockquote" and block.get("credit"):
                        pending.append("— " + flat(block["credit"]))
                else:
                    pending.append(plain(block))

            for block in group:
                await visit(block)
            await flush()

        async def deliver(group):
            try:
                keyboard = copy_keyboard(group)
                try:
                    await self.native(group, keyboard=keyboard)
                except TelegramError as e:
                    if not keyboard or e.code != 400:
                        raise
                    await self.native(group)
            except RichFormatError:
                await fallback(group)
            except TelegramError as e:
                if e.code not in (400, 404):
                    raise
                if e.code == 400 and len(group) > 1:
                    pivot = len(group) // 2
                    await deliver(group[:pivot])
                    await deliver(group[pivot:])
                    return
                await fallback(group)

        for batch in batches(blocks):
            if self.simple or simple:
                await fallback(batch)
            else:
                await deliver(batch)

    async def result(self, text, simple=False):
        await self.send_blocks(rich_blocks(text), simple=simple)

    async def clear_process(self, mid, mode):
        """Only a persisted, bot/chat-scoped process card ID is passed here. Never delete a result or approval."""
        if mode == "delete":
            try:
                if (
                    await self.call("deleteMessage", chat_id=self.owner, message_id=mid)
                    is True
                ):
                    return
                raise TelegramError(0, "删除未确认")
            except TelegramError as e:
                if e.code == 400 and "not found" in str(e).lower():
                    return
                # An edit is safe even after an ambiguous delete. No new message is created.
            notice = "任务已结束，临时过程已收起。"
        elif mode == "uncertain":
            notice = (
                "任务已结束，结果投递未确认，不会自动重发。请先查看聊天记录，支持的引擎可用 /last。"
            )
        else:
            notice = "本次任务中断，待核实；临时过程已收起，没有自动重做。"
        try:
            await self.card(notice, mid=mid)
        except TelegramError as e:
            if not (e.code == 400 and "not found" in str(e).lower()):
                raise

    async def richcheck(self) -> ProbeResult:
        """A user-triggered live round trip; never poll for updates, call a model, or count fallback text as success."""
        mid = None
        deleted = False

        def returned(reply):
            content = reply.get("rich_message")
            blocks = content.get("blocks") if isinstance(content, dict) else None
            if not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks):
                return []
            return blocks

        try:
            first = await self.native(panel_blocks("自检中\n临时过程卡"))
            mid = first["message_id"]
            if not returned(first):
                return ProbeResult(
                    False, "未通过：发送回执没有原生 rich_message.blocks。"
                )
            phase = "模拟进度：正在核对表格。"
            edited = await self.native(panel_blocks("自检中\n" + phase), mid=mid)
            edit_blocks = returned(edited)
            try:
                edited_ok = any(
                    b.get("type") == "paragraph" and flat(b.get("text", "")) == phase
                    for b in edit_blocks
                )
            except (TypeError, AttributeError, RecursionError):
                edited_ok = False
            if not edited_ok:
                return ProbeResult(
                    False, "未通过：相同消息编号的编辑回执没有预期的原生内容。"
                )
            sample_blocks = probe_blocks("正式结果示例 · 不调用模型")
            sample = await self.native(sample_blocks, keyboard=copy_keyboard(sample_blocks))
            blocks = returned(sample)
            try:
                correct = (
                    [b["type"] for b in blocks]
                    == ["heading", "paragraph", "divider", "table", "pre", "details"]
                    and flat(blocks[3]["cells"][1][1]["text"]) == "通过"
                    and flat(blocks[4]["text"]) == "ok = 0 < n and a & b"
                    and blocks[5]["blocks"][0]["type"] == "table"
                )
            except (KeyError, IndexError, TypeError, AttributeError):
                correct = False
            if not correct:
                return ProbeResult(
                    False,
                    "未通过：结果已经投递，但回执未确认表格、代码和折叠详情；不重复发送。",
                )
            deleted = (
                await self.call("deleteMessage", chat_id=self.owner, message_id=mid)
                is True
            )
            if not deleted:
                return ProbeResult(
                    False, "原生发送和编辑已验证，但临时消息删除未获确认。"
                )
            return ProbeResult(
                True,
                "已验证：Telegram 的发送和编辑回执均为原生 Rich Messages；表格、代码、折叠表格一致，临时过程卡删除成功。请在手机上展开示例并点击「📋 复制」，确认显示和复制。",
            )
        except TelegramError as e:
            return ProbeResult(
                False,
                f"自检未通过或未确认（Telegram {e.code}）。普通文本和无回执投递都不算通过。",
            )
        finally:
            if mid is not None and not deleted:
                # A diagnostic sample, not a live job. On an incomplete probe scrub it in place.
                try:
                    await self.card("本次富消息自检已结束。", mid=mid)
                except TelegramError:
                    pass


# Bot API 10.5: not every send* method supports a private forum destination.
_THREAD_SENDS = {
    "sendMessage", "sendRichMessage", "sendMessageDraft", "sendRichMessageDraft",
    "sendChatAction", "copyMessage", "copyMessages", "forwardMessage", "forwardMessages",
    "sendPhoto", "sendLivePhoto", "sendAudio", "sendDocument", "sendVideo", "sendAnimation",
    "sendVoice", "sendVideoNote", "sendWidget", "sendSharedWidget", "sendPaidMedia",
    "sendMediaGroup", "sendLocation", "sendVenue", "sendContact", "sendPoll", "sendDice",
    "sendSticker", "sendInvoice", "sendGame",
}


class _TopicTelegram(Telegram):
    def __init__(self, transport, chat_id, thread_id):
        # Do not stack bindings: a fresh plain-chat view must not inherit a topic.
        self._transport = transport._transport if isinstance(transport, _TopicTelegram) else transport
        self._destination = chat_id, thread_id
        self._init_view(chat_id)

    @property
    def bot_id(self):
        return self._transport.bot_id

    @property
    def thread_id(self):
        return self._destination[1]

    async def download(self, item, limit):
        return await self._transport.download(item, limit)

    async def call(self, method, **body):
        chat_id, thread_id = self._destination
        for target in (body, body.get("scope"), body.get("reply_parameters")):
            if isinstance(target, dict) and "chat_id" in target:
                if type(target["chat_id"]) is not int or target["chat_id"] != chat_id:
                    raise TelegramError(0, "拒绝跨私聊操作。")
        if (
            "inline_message_id" in body
            or "business_connection_id" in body
            or "direct_messages_topic_id" in body
            or "ephemeral_message_parameters" in body
        ):
            raise TelegramError(0, "目标不是绑定的私聊。")
        requested = body.pop("message_thread_id", thread_id)
        if type(requested) is not int or requested != thread_id:
            raise TelegramError(0, "拒绝跨话题操作。")

        if method in _THREAD_SENDS:
            body["chat_id"] = chat_id
            if thread_id:
                body["message_thread_id"] = thread_id
        elif method == "editForumTopic":
            if not thread_id:
                raise TelegramError(0, "普通私聊没有话题编号。")
            body.update(chat_id=chat_id, message_thread_id=thread_id)
        elif method.startswith(("editMessage", "deleteMessage")) or method in (
            "pinChatMessage", "unpinChatMessage"
        ):
            # Existing messages are addressed by chat_id + message_id, not by topic.
            body["chat_id"] = chat_id
        elif method.lower().startswith(("send", "copy", "forward")):
            raise TelegramError(0, "无法确认该发送方法支持绑定的话题。")
        return await self._transport.call(method, **body)
