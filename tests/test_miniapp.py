"""Synthetic signed launches and a real in-process topic bridge, without a live Bot."""
import asyncio
import hmac
import json
import secrets
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode

from pi_remote.bridge import Bridge
from pi_remote.config import Refused
from pi_remote.miniapp import MiniApp, Unauthorized
from pi_remote.state import State
from pi_remote.topics import TopicHub
from pi_remote.web_gateway import Gateway
from tests.support import FakePi, config
from tests.test_topics import TopicWire


def signed(token, user=123, age=0, **extra):
    data = dict(auth_date=str(int(time.time())-age), user=json.dumps({"id": user}),
                query_id=secrets.token_hex(8), **extra)
    body = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
    data["hash"] = hmac.digest(secret, body.encode(), "sha256").hex()
    return urlencode(data)


class MiniReplay(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cfg, self.p = config(base)
        self.db = State(cfg.state)
        self.addCleanup(self.db.db.close)
        self.hub = TopicHub(Bridge(replace(cfg, allowed_users=(123, 456)), self.db, TopicWire(), FakePi))
        self.addAsyncCleanup(self.hub.shutdown)
        self.token = secrets.token_hex(16)
        self.app = MiniApp(self.hub, self.token)
        self.hub.web = self.app
        self.key = self.app.authenticate(signed(self.token))["key"]
        self.seq = 0

    async def act(self, op, **fields):
        self.seq += 1
        return await self.app.handle(dict(dict(key=self.key, seq=self.seq, op=op), **fields))

    def guard(self):
        return self.app.guard(self.s)

    async def create(self):
        data = await self.act("read")
        pid = data["projects"][0]["id"]
        item = await self.act("create", project=pid, agent="pi", title="测试 对话")
        self.t = item["thread"]
        self.s = self.hub.session(123, self.t)
        self.assertIsNone(self.s.backend)

    async def begin(self):
        await self.create()
        await self.act("send", guard=self.guard(), thread=self.t, text="请检查页面")
        self.assertIsNotNone(self.s.run)

    async def test_identity_expiry_unique_and_replay(self):
        raw = signed(self.token)
        self.app.authenticate(raw)
        for bad in (raw, signed(self.token, 789), signed(self.token, True),
                    signed(self.token, age=400), signed(self.token, age=-100),
                    signed(self.token, chat_type="group"), signed(self.token)+"&user={}",
                    signed("different"), "", None):
            with self.assertRaises(Unauthorized):
                self.app.authenticate(bad)
        self.app.sessions[self.key]["until"] = 0
        with self.assertRaises(Unauthorized):
            await self.act("read")

    async def test_binding_replay_and_isolation(self):
        for project, agent in (("/not-a-project", "pi"), (self.app.project_id(self.p.name), "unknown")):
            with self.assertRaises(Refused):
                await self.act("create", project=project, agent=agent, title="测试")
        await self.create()
        with self.assertRaises(Refused):
            await self.act("create", seq=self.seq)
        other = self.app.authenticate(signed(self.token, 456))["key"]
        self.assertIsNone((await self.act("read", thread=self.t, key=other))["detail"])
        with self.assertRaises(Refused):
            await self.act("send", thread=self.t, guard=self.guard(), key=other, text="wrong")
        self.assertIsNone(self.s.backend)
        self.assertEqual(sum(k == "createForumTopic" for k, _ in self.hub.tg.calls), 1)

    async def test_fifo_promote_once_stale_stop_result(self):
        await self.begin()
        old = self.guard()
        for i in range(5):
            await self.act("queue", guard=old, thread=self.t, text=f"task-{i}")
        with self.assertRaises(Refused):
            await self.act("queue", guard=old, thread=self.t, text="overflow")
        rows = (await self.act("read", thread=self.t))["detail"]["queue"]
        for op, index in (("promote", 2), ("cancel", 3)):
            await self.act(op, thread=self.t, guard=old, id=rows[index]["id"])
            with self.assertRaises(Refused):
                await self.act(op, thread=self.t, guard=old, id=rows[index]["id"])
        self.s.run.answer = "检查完成"
        async with self.s.lock:
            await self.s.finish("已完成")
        self.assertEqual([a["message"] for k,a in self.s.pi.calls if k in ("prompt","steer")],
                         ["请检查页面", "task-2", "task-0"])
        self.assertEqual([m["text"] for m in self.s.transcript][-2:], ["检查完成","task-0"])
        with self.assertRaises(Refused):
            await self.act("stop", guard=old, thread=self.t)
        await self.act("stop", guard=self.guard(), thread=self.t)
        self.assertFalse(self.s.queue)
        self.assertTrue(self.s.run.stopping)

    async def test_structured_input_and_cancel(self):
        await self.begin()
        received = []

        async def reply(answer):
            received.append(answer)

        questions = [dict(text="选哪些颜色？", multiple=True, free_text=False,
                          options=[("黄","偏暖"), ("蓝","偏冷")]),
                     dict(text="补充要求", multiple=False, free_text=True, options=[])]
        await self.s.questions.offer(dict(type="user_question", questions=questions, respond=reply))
        guard = self.guard()
        first = (await self.act("read", thread=self.t))["detail"]["questions"][0]
        args = dict(thread=self.t, guard=guard, id=first["id"], index=0)
        with self.assertRaises(Refused):
            await self.act("answer", **args, text="not offered")
        with self.assertRaises(Refused):
            await self.act("steer", **args, text="new")
        await self.act("answer", **args, choices=[1,0])
        with self.assertRaises(Refused):
            await self.act("answer", **args, choices=[1])
        second = self.s.questions.web_cards()[0]
        await self.act("answer", thread=self.t, guard=guard, id=second["id"], index=1, text="线条更细")
        self.assertEqual(received, [[["黄","蓝"],["线条更细"]]])
        self.assertNotIn("线条更细", str(self.s.transcript))
        self.assertFalse(self.s.queue)

    async def test_gateway_assets_and_auth(self):
        gateway = Gateway(self.app)

        async def call(path, body=None, origin="https://example.org"):
            reader = asyncio.StreamReader()
            raw = json.dumps(body).encode() if body else b""
            params = dict(CONTENT_LENGTH=str(len(raw)), SCGI="1", HOST="example.org", ORIGIN=origin,
                          PATH_INFO=path, REQUEST_METHOD="POST" if body else "GET", CONTENT_TYPE="application/json")
            header = "".join(f"{k}\0{v}\0" for k,v in params.items()).encode()
            reader.feed_data(str(len(header)).encode()+b":"+header+b","+raw)
            reader.feed_eof()
            return await gateway.route(reader)

        for path in ("/","/app.js","/app.css"):
            status, _, content = await call(path)
            self.assertEqual(status, 200)
            self.assertNotIn(self.token.encode(), content)
        self.assertEqual((await call("/api", {"op":"read"}))[0], 401)
        self.assertEqual((await call("/api", {"op":"read"}, "https://example.net"))[0], 403)
        self.assertEqual((await call("/api", {"op":"auth","init":signed(self.token)}))[0], 200)
        self.assertEqual((await call("/other"))[0], 404)


    async def test_scoped_menu_enable_verify_restore(self):
        from pi_remote.web_menu import configure

        class Menu:
            value = {"type": "default"}
            writes = 0

            async def call(self, method, **kwargs):
                if kwargs.get("chat_id") != 123:
                    raise AssertionError
                if method == "getChatMenuButton":
                    return self.value
                if method != "setChatMenuButton":
                    raise AssertionError
                self.value = kwargs["menu_button"]
                self.writes += 1
                return True

        tg = Menu()
        for action in ("enable", "enable", "verify", "restore"):
            await configure(tg, 123, "https://example.org/", action)
        self.assertEqual(tg.writes, 2)
        tg.value = {"type": "commands"}
        with self.assertRaises(Refused):
            await configure(tg, 123, "https://example.org/", "enable")
        self.assertEqual(tg.writes, 2)

    async def test_native_launch_command_and_unavailable_path(self):
        await self.create()
        tg = self.hub.tg
        call = tg.call

        async def menu(method, **body):
            if method == "getChatMenuButton":
                return {"type":"web_app","web_app":{"url":"https://example.org/"}}
            return await call(method, **body)

        tg.call = menu
        await self.s.command("app", "", "/app")
        msg = tg.messages[tg.counter]
        self.assertEqual(msg["message_thread_id"], self.t)
        self.assertIn("web_app", msg["reply_markup"]["inline_keyboard"][0][0])
        self.p.root.rmdir()
        with self.assertRaises(Refused):
            await self.act("send", thread=self.t, guard=self.guard(), text="不会执行")
        self.assertIsNone(self.s.backend)

    async def test_tidy_only_recorded_bot_cards_and_chat_menu(self):
        from pi_remote.web_menu import tidy
        from tests.support import message, until

        tg = self.hub.tg
        mock_call = tg.call
        url = "https://example.org/"
        commands = [{"command": "new"}, {"command": "menu"}]

        async def menu(method, **body):
            if method == "getChatMenuButton":
                return {"type": "web_app", "text": "对话中心", "web_app": {"url": url}}
            if method in ("getMyCommands", "deleteMyCommands"):
                self.assertEqual(body["scope"], {"type": "chat", "chat_id": 123})
                if method == "getMyCommands":
                    return commands.copy()
                commands.clear()
                return True
            return await mock_call(method, **body)

        tg.call = menu
        key = f"center:{tg.bot_id}:123"
        other = f"center:{tg.bot_id}:456"
        monitor = f"dashboard:monitor:{tg.bot_id}:123"
        self.db.set(key, {"dedicated": 12, "mid": 54, "pinned": 54, "prompts": [55]})
        self.db.set(other, {"mid": 56})
        self.db.set(monitor, {"thread_id": 10, "message_id": 57})
        self.assertEqual(await tidy(tg, 123, self.db, url), (2, 2, 0))
        self.assertEqual(await tidy(tg, 123, self.db, url), (0, 0, 0))
        self.assertEqual(self.db.get(other), {"mid": 56})
        self.assertIsNone(self.db.get(monitor))
        self.assertEqual(self.db.get(key)["prompts"], [55])
        self.assertEqual(self.hub.center(123).dedicated, 12)
        self.assertEqual(tg.calls, [
            ("deleteMessage", {"chat_id": 123, "message_id": 54}),
            ("deleteMessage", {"chat_id": 123, "message_id": 57}),
        ])
        for i, text in enumerate(("/start", "/menu", "/center", "/monitor", "/tasks", "/app"), 1):
            self.hub.submit(dict(message(text), update_id=i))
            await until(lambda: not self.hub.lanes)
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("web_app", str(tg.messages[tg.counter]["reply_markup"]))
        self.assertFalse(any(k in ("deleteForumTopic", "sendWidget", "setMyCommands", "pinChatMessage")
                             for k, _ in tg.calls))
        self.assertFalse(self.hub.center(456).single_entry)

    async def test_tidy_refuses_other_menu_or_unknown_commands(self):
        from pi_remote.web_menu import tidy
        url = "https://example.org/"
        tg = self.hub.tg
        seen = []

        async def menu(method, **body):
            seen.append(method)
            if method == "getChatMenuButton":
                return {"type":"web_app", "text":"对话中心", "web_app":{"url":url}}
            if method == "getMyCommands":
                return [{"command": "unrelated"}]
            raise AssertionError(method)

        tg.call = menu
        for target in (url, "https://other.example.org/"):
            with self.assertRaises(Refused):
                await tidy(tg, 123, self.db, target)
        self.assertEqual(seen, ["getChatMenuButton", "getMyCommands", "getChatMenuButton"])
