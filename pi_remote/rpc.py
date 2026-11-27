"""Pi JSONL subprocess. Command replies and lifecycle events are separate channels."""

import asyncio
import contextlib
import json
import os
import time
import uuid
from pathlib import Path

from .config import Refused
from .text import brief

EXT = Path(__file__).with_name("tools.ts").resolve()
FLAGS = [
    "--offline",
    "--no-approve",
    "--no-builtin-tools",
    "--no-mcp",
    "--no-extensions",
    "--no-skills",
    "--no-prompt-templates",
    "--no-themes",
    "--no-context-files",
]


class Pi:
    def __init__(self):
        self.pending = {}
        self.events = asyncio.Queue(maxsize=1024)
        self.proc = None
        self.reader = None
        self.ready = None
        self.dead = False

    async def start(self, config, project, sid, file, lease):
        names = ["project_fs", "project_list", "project_read"] + (
            ["project_replace"] if project.writable else []
        )
        self.marker = "PI_REMOTE_READY_V2:" + ",".join(names)
        env = {
            k: v
            for k, v in os.environ.items()
            if k != "TELEGRAM_BOT_TOKEN"
            and not k.startswith(("PI_", "NODE_OPTIONS", "NODE_PATH"))
        }
        env.update(
            PI_OFFLINE="1",
            PI_SKIP_VERSION_CHECK="1",
            PI_CODING_AGENT_DIR=str(config.agent),
            PI_REMOTE_REVIEWED=str(int(project.writable)),
        )
        argv = [
            config.pi,
            "--mode",
            "rpc",
            *FLAGS,
            "--extension",
            str(EXT),
            "--tools",
            ",".join(names),
            "--append-system-prompt",
            "You are working through a single-owner mobile interface. Use only the listed tools. For absolute paths outside the workspace, request the actual operation via project_fs; the bridge checks OS access and asks the owner. Use project_fs for create/write/mkdir, reversible trash and no-overwrite move (destination includes the final name). Trusted workspaces and explicitly granted full-management directories do not need repeated approval; source and destination permissions are independent. Respect explicit project modes. No shell, elevation, Git push or deployment is available here. Never report running tests or making a change that has not actually completed. Ask for a smaller change if a file cannot be safely reviewed.",
            "--session-dir",
            str(project.sessions),
            *(["--session", str(file)] if file else ["--session-id", sid]),
        ]
        self.ready = asyncio.get_running_loop().create_future()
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
        try:
            await asyncio.wait_for(self.ready, 12)
            data = await self.ask("get_state")
            target = Path(data.get("sessionFile") or "/")
            if (
                data.get("sessionId") != sid
                or target.parent != project.sessions
                or target.resolve() != target
                or (file and target != file)
            ):
                raise Refused("Pi 返回了不同的会话或存储目录，已停止接手。")
            return data
        except TimeoutError:
            await self.close()
            raise Refused("未收到受限工具握手，请检查 Pi 版本和受信扩展。") from None
        except BaseException:
            await self.close()
            raise

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                r = json.loads(line)
                typ = r.get("type")
                if typ == "response":
                    f = self.pending.get(r.get("id"))
                    if f and not f.done():
                        if r.get("success"):
                            f.set_result(r.get("data") or {})
                        else:
                            f.set_exception(
                                Refused(
                                    "Pi：" + brief(r.get("error", "请求被拒绝"), 180)
                                )
                            )
                elif (
                    typ == "extension_ui_request"
                    and r.get("method") == "notify"
                    and r.get("message") == self.marker
                ):
                    if not self.ready.done():
                        self.ready.set_result(True)
                elif (
                    typ == "extension_ui_request"
                    and r.get("method") == "setStatus"
                    and r.get("statusKey") == "PI_REMOTE_PUBLIC_SUMMARY_V1"
                ):
                    text = r.get("statusText")
                    if isinstance(text, str) and self.events.qsize() < 64:
                        self.events.put_nowait(
                            {"type": "public_summary", "text": brief(text, 800)}
                        )
                elif typ == "message_update":
                    d = r.get("assistantMessageEvent", {})
                    if d.get("type") == "thinking_start" and self.events.qsize() < 64:
                        self.events.put_nowait({"type": "thinking_started"})
                    if d.get("type") == "text_delta" and self.events.qsize() < 64:
                        self.events.put_nowait(
                            {"type": "preview", "text": str(d.get("delta", ""))[:3000]}
                        )
                elif typ in {
                    "agent_start",
                    "agent_end",
                    "agent_settled",
                    "turn_start",
                    "message_end",
                    "tool_execution_start",
                    "tool_execution_update",
                    "tool_execution_end",
                    "extension_ui_request",
                    "auto_retry_start",
                    "auto_retry_end",
                    "auto_compaction_start",
                    "auto_compaction_end",
                }:
                    r["_received"] = time.monotonic()
                    self.events.put_nowait(r)
        except (OSError, ValueError, AttributeError, asyncio.QueueFull):
            pass
        finally:
            self.dead = True
            if self.proc.returncode is None and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
            for f in [self.ready, *self.pending.values()]:
                if f and not f.done():
                    f.set_exception(Refused("Pi RPC 已断开；未确认的操作不会重试。"))
            if self.events.full():
                self.events.get_nowait()
            self.events.put_nowait({"type": "disconnected"})

    async def send(self, d):
        if self.dead or not self.proc:
            raise Refused("Pi 未连接。")
        self.proc.stdin.write(json.dumps(d, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    async def ask(self, kind, **args):
        key = uuid.uuid4().hex
        f = asyncio.get_running_loop().create_future()
        self.pending[key] = f
        try:
            await self.send({"id": key, "type": kind, **args})
            return await asyncio.wait_for(f, 12)
        except TimeoutError:
            raise Refused("Pi 请求超时；请核实状态，不自动重试。") from None
        finally:
            self.pending.pop(key, None)

    async def answer(self, key, ok, message):
        await self.send(
            {
                "type": "extension_ui_response",
                "id": key,
                "value": json.dumps({"ok": ok, "message": message}, ensure_ascii=False),
            }
        )

    async def close(self):
        if not self.proc:
            return False
        forced = False
        self.proc.stdin.close()
        for wait, stop in ((2, self.proc.terminate), (2, self.proc.kill)):
            try:
                await asyncio.wait_for(self.proc.wait(), wait)
                break
            except TimeoutError:
                forced = True
                with contextlib.suppress(ProcessLookupError):
                    stop()
        await self.proc.wait()
        if self.reader:
            await self.reader
        return not forced and self.proc.returncode == 0
