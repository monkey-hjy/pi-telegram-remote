"""One Bot API consumer. Independent FIFO lanes and CLI sessions for private topics."""

import asyncio
import logging
from collections import deque
from contextlib import suppress
from dataclasses import replace

from .center import Center, widget_owner
from .attachments import media
from .bridge import parse_command
from .config import Refused
from .dashboard import Dashboard
from .telegram import TelegramError, private_route
from .topic_session import TopicSession

log = logging.getLogger(__name__)


class TopicHub:
    def __init__(self, bridge):
        self.cfg = bridge.cfg
        self.db = bridge.db
        self.tg = bridge.tg
        self.username = ""
        self.factories = dict(
            pi_factory=bridge.make_pi, codex_factory=bridge.make_codex, agy_factory=bridge.make_agy
        )
        self.centers = {}
        self.sessions = {}
        self.dashboards = {}
        self.lanes = {}
        self.tasks = set()
        self.web = None

    def session(self, chat, thread):
        key = (chat, thread)
        if key not in self.sessions:
            # Narrow the actor's authority even if several users are allowlisted.
            scoped = self.db.for_topic(self.tg.bot_id, chat, thread, legacy=chat == self.cfg.owner)
            cfg = replace(self.cfg, owner=chat, allowed_users=(chat,))
            self.sessions[key] = TopicSession(
                self, thread, cfg, scoped, self.tg.for_topic(chat, thread), **self.factories
            )
        return self.sessions[key]

    def center(self, chat):
        if chat not in self.centers:
            self.centers[chat] = Center(self, chat)
        return self.centers[chat]

    def dashboard(self, chat):
        if chat not in self.dashboards:
            async def stop(thread, run_id):
                target = self.sessions.get((chat, thread))
                if not target or not run_id:
                    raise Refused("任务已结束，请刷新任务总览。")
                async with target.lock:
                    # Bridge.stop checks the ID again under the target's lock.
                    await target.stop(run_id)

            def snapshot():
                return [s.snapshot() for (owner, _), s in self.sessions.items() if owner == chat]

            self.dashboards[chat] = Dashboard(
                self.db, self.tg.bot_id, chat, lambda t: self.tg.for_topic(chat, t),
                snapshot, stop, username=self.username,
            )
        return self.dashboards[chat]

    def submit(self, update):
        """Claim only once, before side effects. Never wait on a CLI in the poller."""
        if not self.db.accept(update):
            return
        if "widget_query" in update:
            chat = widget_owner(update, self.cfg.allowlist)
            if not chat:
                return
            thread = self.center(chat).saved.get("thread", 0)
            cmd, arg, target = None, "", "center"
        else:
            route = private_route(update, self.cfg.allowlist)
            if not route:
                return
            chat, thread = route
            cb = update.get("callback_query")
            msg = update.get("message")
            cmd, arg = (None, "") if cb or media(msg) else parse_command(msg["text"].strip(), self.username)
            if (not cb and self.center(chat).native and cmd in ("start", "app", "new", "projects")):
                cmd, arg = "center", "new" if cmd == "new" else ""
            target = thread
            if cmd in ("tasks", "monitor") or (cb and cb["data"].startswith("dash:")):
                target = None
            if (cmd == "center" or (cb and cb["data"].startswith("cc:"))
                    or (not cb and self.center(chat).is_reply(update["message"]))):
                target = "center"
        # No CLI waits on the overview lane, and vice versa.
        self._enqueue((chat, target), (thread, update, cmd, arg))

    def first_task(self, session, text):
        # The caller just bound a new topic under its lock, with explicit confirmation.
        # Enter its FIFO before the first await. Never hold the navigation lock for a download.
        route = (session.active_chat, session.thread)
        self._enqueue(route, (session.thread, None, session, text))

    def _enqueue(self, lane, request):
        if lane not in self.lanes:
            self.lanes[lane] = deque([request])
            self._spawn(self._drain(lane))
        else:
            self.lanes[lane].append(request)

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _drain(self, lane):
        queue = self.lanes[lane]
        chat, target = lane
        try:
            while queue:
                thread, update, cmd, arg = queue.popleft()
                try:
                    if update is None:
                        session = self.sessions.get((chat, thread))
                        if (session is None or session is not cmd or not thread
                                or session.thread == self.center(chat).dedicated):
                            raise Refused("新话题已变化，首条任务未发送。")
                        async with session.lock:
                            if not session.selected or session.backend or session.run or session.link:
                                raise Refused("话题已被使用，首条任务未自动重发。")
                            if not session.timer:
                                session.timer = asyncio.create_task(session.tick())
                            await session.start_job(arg)
                    elif (target in ("center", None) or cmd in ("start", "menu")) and self.center(chat).single_entry:
                        if "widget_query" in update:
                            await self.tg.call("answerWidgetQuery", widget_query_id=update["widget_query"]["id"],
                                               data="请从私聊菜单打开对话中心。")
                        elif "callback_query" in update:
                            await self.tg.call("answerCallbackQuery", callback_query_id=update["callback_query"]["id"],
                                               text="旧面板已停用，请从私聊菜单打开对话中心。")
                        else:
                            await self.center(chat).launch(thread)
                    elif target == "center":
                        center = self.center(chat)
                        if "widget_query" in update:
                            await center.click(thread, update["widget_query"], widget=True)
                        elif "callback_query" in update:
                            await center.click(thread, update["callback_query"])
                        elif center.is_reply(update["message"]):
                            await center.reply(thread, update["message"])
                        else:
                            await center.entry(thread, arg)
                    elif target is None:
                        board = self.dashboard(chat)
                        if cmd:
                            await board.command(thread, cmd, arg)
                        else:
                            await board.callback(thread, update["callback_query"])
                    else:
                        if self.center(chat).installing:
                            raise Refused("正在启用对话中心，本条消息未执行。请稍后重新发送。")
                        session = self.session(chat, thread)
                        if not session.timer:
                            session.timer = asyncio.create_task(session.tick())
                        await session.prepare()
                        album = []
                        msg = update.get("message", {})
                        group = msg.get("media_group_id")
                        if media(msg) and isinstance(group, str) and group:
                            # Only this topic lane waits for the remaining album updates.
                            await asyncio.sleep(0.85)
                            while queue:
                                part = (queue[0][1] or {}).get("message", {})
                                if not media(part) or part.get("media_group_id") != group:
                                    break
                                album.append(queue.popleft()[1]["message"])
                        await session.update(update, album)
                except TelegramError as exc:
                    # Unknown delivery is never repeated in another topic.
                    log.warning("话题消息投递未确认（%s）", exc.code)
                except Exception as exc:
                    if isinstance(exc, Refused):
                        text = str(exc)
                    else:
                        log.error("话题操作失败：%s", type(exc).__name__)
                        text = "操作未完成，请刷新并核实状态。"
                    with suppress(TelegramError):
                        await self.tg.for_topic(chat, thread).card(text)
        finally:
            self.lanes.pop(lane, None)

    async def _refresh_center(self, chat):
        while True:
            try:
                await self.center(chat).tick()
            except Exception as exc:
                log.warning("对话中心刷新未完成：%s", type(exc).__name__)
            await asyncio.sleep(3)

    async def _monitor(self, board):
        while True:
            try:
                await board.tick()
            except Exception as exc:
                log.warning("监控刷新未完成：%s", type(exc).__name__)
            await asyncio.sleep(3)

    async def _recover(self):
        # Legacy, pre-topic cards were always owned by the first private chat.
        for card in self.db.unresolved_cards():
            with suppress(TelegramError):
                await self.tg.card(
                    "服务已重启，旧审批失效。若此前已点过批准，请核实文件；不会重做。", mid=card,
                )
                self.db.untrack_card(card)
        for _, mid, is_widget in self.db.recover():
            if is_widget:
                self.tg.widgets.add(mid)
            with suppress(TelegramError):
                await self.tg.card("服务已重启：上次运行中断，待核实。没有自动重做。", mid=mid)
        for chat, thread in self.db.cleanup_scopes(self.tg.bot_id):
            if chat in self.cfg.allowlist:
                actor = self.session(chat, thread)
                await actor.sweep_process_cards()
                actor.timer = asyncio.create_task(actor.tick())
        for chat in self.cfg.allowlist:
            for thread in self.db.known_topics(self.tg.bot_id, chat):
                self.session(chat, thread)  # preferences only, no CLI start or prompt replay
            self._spawn(self._monitor(self.dashboard(chat)))
            self._spawn(self._refresh_center(chat))

    async def shutdown(self):
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.lanes.clear()
        results = await asyncio.gather(
            *(s.shutdown() for s in self.sessions.values()), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                log.error("话题关闭未确认：%s", type(result).__name__)

    async def serve(self):
        with self.db.lease("bridge-service"):
            me = await self.tg.call("getMe")
            if me["id"] in self.cfg.allowlist:
                raise Refused("白名单中包含了 Bot 自己的 ID。请填写个人 Telegram 账号的数字 ID。")
            if (await self.tg.call("getWebhookInfo")).get("url"):
                raise Refused("此 Bot 已有 webhook。为避免接管其他服务，未清除或替换它。")
            self.tg.bot_id = me["id"]
            self.username = me.get("username") or ""
            try:
                await self._recover()
                from .web_gateway import start
                self.web = await start(self)
                ready = False
                delay = 1
                while True:
                    try:
                        batch = await self.tg.call(
                            "getUpdates", offset=self.db.get("offset", 0), timeout=24 if ready else 0,
                            allowed_updates=["message", "callback_query", "widget_query"],
                        )
                        for update in batch:
                            self.submit(update)
                        if not ready:
                            # A live PID/getMe alone doesn't rule out a competing poller.
                            log.info("已验证 Telegram Bot，首次轮询成功，准备接收消息。请私聊发送 /start。")
                            ready = True
                        delay = 1
                        await asyncio.sleep(0)
                    except TelegramError as e:
                        if e.code in (401, 409):
                            raise Refused("Bot 凭据无效或已有轮询进程/webhook；未改动现有配置。") from None
                        log.warning("Telegram 暂不可用 (%s)", e.code)
                        await asyncio.sleep(max(delay, min(e.retry, 60)))
                        delay = min(30, delay * 2)
            finally:
                if self.web:
                    await self.web.close()
                await self.shutdown()
