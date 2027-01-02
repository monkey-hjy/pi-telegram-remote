import asyncio
import json
import os
import shlex
import shutil
import sys
import unittest
import uuid
from unittest.mock import patch

from pi_remote.config import Config, Project
from pi_remote.telegram import Telegram


def requires_cli(name, *, quota=False):
    """Opt in before looking up installed binaries or using a signed-in account."""
    cli_enabled = os.getenv("PI_REMOTE_TEST_REAL_CLI") == "1"
    if quota and (not cli_enabled or os.getenv("PI_REMOTE_TEST_REAL_QUOTA") != "1"):
        return unittest.skip(
            "set PI_REMOTE_TEST_REAL_CLI=1 and PI_REMOTE_TEST_REAL_QUOTA=1 to query the signed-in account"
        )
    if not cli_enabled:
        return unittest.skip("set PI_REMOTE_TEST_REAL_CLI=1 to run installed CLI tests")
    return unittest.skipUnless(shutil.which(name), f"{name} CLI is not installed")


def isolated_home(base):
    return patch.dict(os.environ, {"HOME": str(base), "PATH": os.environ["PATH"]}, clear=True)


def mock_cli(wrapper, script, *args):
    """Run a Python fixture even when the workspace or interpreter path has spaces."""
    command = shlex.join([sys.executable, str(script), *map(str, args)])
    wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    wrapper.chmod(0o700)


def config(base, write=False):
    root = base / "demo"
    root.mkdir(exist_ok=True)
    if write:
        (root / "sample.txt").write_text("value=old\n")
    p = Project("demo", root, base / "sessions")
    return Config(123, "pi", base / "state", base / "agent", {"demo": p}), p


def save(p, sid=None, title="桌面任务", text="上次失败的是 alpha", filename=None):
    sid = sid or str(uuid.uuid4())
    p.sessions.mkdir(exist_ok=True)
    path = p.sessions / (filename or f"{sid}.jsonl")
    entries = [
        {"type": "session", "version": 3, "id": sid, "cwd": str(p.root)},
        {
            "type": "message",
            "id": "u1",
            "parentId": None,
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        },
        {"type": "session_info", "id": "n1", "parentId": "u1", "name": title},
    ]
    path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    return path


class FakeTelegram(Telegram):
    def __init__(self):
        super().__init__("123:dummy", 123)
        self.calls = []
        self.counter = 100
        self.messages = {}
        self.fail = None

    async def call(self, method, **body):
        self.calls.append((method, body))
        if self.fail:
            self.fail(method, body)
        if method == "getMe":
            return {"id": 901234, "is_bot": True, "username": "test_fixture_bot"}
        if method == "deleteMessage":
            self.messages.pop(body["message_id"], None)
            return True
        if method == "sendRichMessageDraft":
            return True
        if method.startswith("send"):
            self.counter += 1
            self.messages[self.counter] = dict(body)
            return self.receipt(self.counter)
        if method == "editForumTopic":
            return True
        if method.startswith("edit"):
            mid = body["message_id"]
            msg = self.messages[mid]
            if "rich_message" in body:
                msg.pop("text", None)
            if "text" in body:
                msg.pop("rich_message", None)
            msg.update(body)
            return True if method == "editMessageWidgetData" else self.receipt(mid)
        return True

    def receipt(self, mid):
        msg = self.messages[mid]
        r = {"message_id": mid, "chat": {"id": self.owner, "type": "private"}}
        if "rich_message" in msg:
            r["rich_message"] = {"blocks": msg["rich_message"]["blocks"]}
        if "text" in msg:
            r["text"] = msg["text"]
        return r

    def visible(self, mid):
        from pi_remote.rich import plain

        m = self.messages[mid]
        if "rich_message" in m:
            return "\n".join(plain(b) for b in m["rich_message"]["blocks"])
        return m.get("text") or m.get("caption", "")

    def button(self, mid, label):
        return next(
            b["callback_data"]
            for row in self.messages[mid]["reply_markup"]["inline_keyboard"]
            for b in row
            if label in b["text"]
        )


class FakePi:
    def __init__(self):
        self.events = asyncio.Queue()
        self.dead = False
        self.calls = []
        self.responses = {}
        self.context_usage = None
        self.compact_handler = None

    async def start(self, cfg, p, sid, file, lease):
        self.file = file or save(p, sid, "初始化", "")
        self.state = {
            "sessionId": sid,
            "sessionFile": str(self.file),
            "model": {"provider": "demo", "id": "alpha"},
            "thinkingLevel": "off",
            "autoCompactionEnabled": True,
            "messageCount": 0,
        }
        return self.state.copy()

    async def ask(self, kind, *, timeout=12, **args):
        self.calls.append((kind, args))
        if kind == "get_state":
            return self.state.copy()
        if kind == "get_available_models":
            return {
                "models": [
                    {"provider": "demo", "id": v}
                    for v in ["alpha", "beta", "very-long-model-id-" * 5]
                ]
            }
        if kind == "get_available_thinking_levels":
            return {
                "levels": ["off", "high"]
                if self.state["model"]["id"] == "beta"
                else ["off"]
            }
        if kind == "set_session_name":
            self.state["sessionName"] = args["name"]
        if kind == "set_model":
            self.state["model"] = {"provider": args["provider"], "id": args["modelId"]}
            self.state["thinkingLevel"] = "off"
        if kind == "set_thinking_level":
            self.state["thinkingLevel"] = args["level"]
        if kind == "set_auto_compaction":
            self.state["autoCompactionEnabled"] = bool(args["enabled"])
        if kind == "get_session_stats":
            stats = {"tokens": {"total": 99, "input": 60, "output": 39}, "totalMessages": 4}
            if self.context_usage is not None:
                stats["contextUsage"] = dict(self.context_usage)
            return stats
        if kind == "compact":
            if self.compact_handler:
                return await self.compact_handler(timeout=timeout, **args)
            if self.context_usage is not None:
                self.context_usage = {
                    "tokens": None,
                    "contextWindow": self.context_usage["contextWindow"],
                    "percent": None,
                }
            return {
                "summary": "已汇总当前会话核心改动与待办事项。",
                "firstKeptEntryId": "u1",
                "tokensBefore": 82000,
                "estimatedTokensAfter": 14500,
            }
        if kind == "get_messages":
            return {"messages": []}
        if kind == "prompt":
            return {"disposition": "started"}
        return {}

    async def send(self, payload):
        self.calls.append(("send", payload))

    async def answer(self, key, ok, msg):
        self.responses[key] = (ok, msg)

    async def close(self):
        self.dead = True
        return True


def message(text, owner=123, chat=123, kind="private"):
    return {
        "message": {
            "from": {"id": owner},
            "chat": {"id": chat, "type": kind},
            "text": text,
        }
    }


def click(key, mid, owner=123):
    return {
        "callback_query": {
            "id": "qid",
            "from": {"id": owner},
            "message": {"message_id": mid, "chat": {"id": 123, "type": "private"}},
            "data": key,
        }
    }


async def until(predicate, timeout=6):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)
