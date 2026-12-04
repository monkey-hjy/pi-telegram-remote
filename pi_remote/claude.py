"""Claude Code 桥接适配层，对接 `claude -p --input-format stream-json --output-format stream-json`。"""

import asyncio
import json
import logging
import os
import shlex
import subprocess
import time
from pathlib import Path
from dataclasses import dataclass

from .backend import PI_CAPABILITIES
from .config import Refused
from .text import PublicSummaryFilter, brief

log = logging.getLogger(__name__)

# 使用 Pi 的 capabilities，因为 Claude Code 也支持 auto-compaction 且不需要账户额度展示
CLAUDE_CAPABILITIES = PI_CAPABILITIES

class Claude:
    capabilities = CLAUDE_CAPABILITIES

    def __init__(self):
        self.proc = None
        self.events = asyncio.Queue(maxsize=1024)
        self.dead = False
        self._next_id = 1
        self.session_id = None
        self.session_file = None
        self.model = "sonnet"
        self.session_name = "未命名会话"

    async def start(self, config, project, sid, file, lease):
        # 使用 Claude CLI 的 stream-json 协议
        argv = [
            "claude", "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--permission-mode", "bypassPermissions",
        ]
        if sid:
            argv.extend(["--session-id", sid])

        env = {**os.environ}
        # 强制开启 bypass 模式
        env["IS_SANDBOX"] = "1"
        # 移除可能干扰的变量
        env.pop("TELEGRAM_BOT_TOKEN", None)

        self.proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=project.root,
            env=env,
            pass_fds=(lease.fd,),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024,
        )
        self.reader = asyncio.create_task(self._read())

        # 发送 initialize
        await self._send_control("initialize")
        return await self.get_state()

    async def _send_control(self, subtype, params=None):
        req_id = str(self._next_id)
        self._next_id += 1
        payload = {"type": "control_request", "request_id": req_id, "request": {"subtype": subtype, **(params or {})}}
        self.proc.stdin.write(json.dumps(payload).encode() + b"\n")
        await self.proc.stdin.drain()

    async def _send(self, payload):
        self.proc.stdin.write(json.dumps(payload).encode() + b"\n")
        await self.proc.stdin.drain()

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                msg = json.loads(line)
                etype = msg.get("type")
                if etype == "system":
                    if msg.get("subtype") == "init":
                        self.session_id = msg.get("session_id")
                        self.events.put_nowait({"type": "init", "data": msg})
                elif etype == "stream_event":
                    ev = msg.get("event")
                    if ev.get("type") == "content_block_delta":
                        self.events.put_nowait({"type": "preview", "text": ev["delta"].get("text", "")})
                elif etype == "result":
                    self.events.put_nowait({"type": "result", "usage": msg.get("usage")})
        except Exception:
            self.dead = True
        finally:
            self.dead = True

    async def get_state(self):
        return {
            "sessionId": self.session_id,
            "sessionName": self.session_name,
            "model": {"id": self.model},
            "backend": "claude",
        }

    async def get_available_models(self):
        return [("claude", "sonnet"), ("claude", "opus")]

    async def get_available_thinking_levels(self):
        return ["0", "1"]

    async def set_model(self, provider, model_id):
        self.model = model_id
        return await self.get_state()

    async def set_thinking_level(self, level):
        return await self.get_state()

    async def set_session_name(self, name: str):
        self.session_name = name

    async def steer(self, text: str):
        await self._send({"type": "steer", "message": text})

    async def abort(self):
        await self._send_control("abort")

    async def compact(self, instructions: str = "", *, timeout: int = 180):
        return {"summary": "Claude Code 自动管理会话上下文"}

    async def get_messages(self):
        return []

    async def handle_ui_request(self, event: dict):
        pass

    async def get_stats(self):
        return {"contextUsage": None}

    async def get_account_quota(self, *, refresh=True):
        return None

    async def start_turn(self, text):
        await self._send({"type": "user", "message": {"role": "user", "content": text}})
        return {"handled": True}

    async def close(self):
        if self.proc:
            try:
                self.proc.terminate()
                await self.proc.wait()
            except:
                pass
        return True
