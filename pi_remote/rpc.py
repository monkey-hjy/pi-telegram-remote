"""Pi JSONL RPC 子进程管理：放开 Pi 自身全部原生工具与扩展能力，仅保留控制面与思考摘要桥接。"""

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from pathlib import Path

from .config import Refused
from .text import brief

log = logging.getLogger(__name__)

EXT = Path(__file__).with_name("tools.ts").resolve()
REQUIRED_FLAGS = [
    "--mode",
    "--extension",
    "--session-id",
    "--session-dir",
]
STREAM_EVENTS = {
    "tool_execution_update",
}
IMPORTANT_EVENTS = {
    "agent_start",
    "agent_end",
    "agent_settled",
    "turn_start",
    "turn_end",
    "message_end",
    "tool_execution_start",
    "tool_execution_end",
    "extension_ui_request",
    "auto_retry_start",
    "auto_retry_end",
    "auto_compaction_start",
    "auto_compaction_end",
    "compaction_start",
    "compaction_end",
    "summarization_retry_scheduled",
    "summarization_retry_attempt_start",
    "summarization_retry_finished",
    "session_info_changed",
    "thinking_level_changed",
}


class Pi:
    def __init__(self):
        self.pending = {}
        self._prompt = None
        self._deferred_prompt = None
        self.events = asyncio.Queue(maxsize=1024)
        self.proc = None
        self.reader = None
        self.ready = None
        self.dead = False
        self.marker = "PI_REMOTE_READY_V3"

    async def start(self, config, project, sid, file, lease):
        env = {k: v for k, v in os.environ.items() if k not in ("TELEGRAM_BOT_TOKEN", "PI_REMOTE_CONFIG")}
        env.update(
            PI_SKIP_VERSION_CHECK="1",
            PI_CODING_AGENT_DIR=str(config.agent),
        )
        argv = [
            config.pi,
            "--mode",
            "rpc",
            "--extension",
            str(EXT),
            *config.pi_extra_args,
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
            await asyncio.wait_for(self.ready, 15)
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
            raise Refused("未收到 Pi RPC 扩展就绪握手，请检查 Pi 版本和配置。") from None
        except BaseException:
            await self.close()
            raise

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    # 忽略第三方扩展或子进程偶发写入 stdout 的非 JSON 行，避免误判 RPC 断连
                    log.debug("忽略非 JSON RPC 输出行")
                    continue
                if not isinstance(r, dict):
                    continue
                typ = r.get("type")
                if typ == "response":
                    if self._deferred_prompt and r.get("id") == self._deferred_prompt:
                        # An extension asked before Pi acknowledged the prompt.
                        # Only this original RPC can complete that admission.
                        self._deferred_prompt = None
                        data = r.get("data")
                        await self.events.put({
                            "type": "pi_prompt_reply", "id": r["id"],
                            "ok": r.get("success") is True,
                            "handled": isinstance(data, dict) and data.get("disposition") == "handled",
                            "error": brief(r.get("error") or "Pi 未接受任务。", 180),
                        })
                        continue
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
                        with contextlib.suppress(asyncio.QueueFull):
                            self.events.put_nowait(
                                {"type": "public_summary", "text": brief(text, 800)}
                            )
                elif typ == "message_update":
                    d = r.get("assistantMessageEvent")
                    if isinstance(d, dict):
                        if d.get("type") == "thinking_start" and self.events.qsize() < 64:
                            with contextlib.suppress(asyncio.QueueFull):
                                self.events.put_nowait({"type": "thinking_started"})
                        if d.get("type") == "text_delta" and self.events.qsize() < 64:
                            with contextlib.suppress(asyncio.QueueFull):
                                self.events.put_nowait(
                                    {
                                        "type": "preview",
                                        "text": str(d.get("delta", ""))[:3000],
                                    }
                                )
                elif typ in STREAM_EVENTS:
                    if self.events.qsize() < 128:
                        r["_received"] = time.monotonic()
                        with contextlib.suppress(asyncio.QueueFull):
                            self.events.put_nowait(r)
                elif typ in IMPORTANT_EVENTS:
                    r["_received"] = time.monotonic()
                    if (typ == "extension_ui_request" and self._prompt
                            and r.get("method") in ("select", "input", "editor", "confirm")):
                        # before_agent_start may wait for our UI response before
                        # returning from prompt. Let the topic lock go first.
                        f = self.pending.get(self._prompt)
                        if f and not f.done():
                            self._deferred_prompt = self._prompt
                            f.set_result({"disposition": "awaiting_ui", "pending_id": self._prompt})
                    await self.events.put(r)
        except (OSError, AttributeError):
            pass
        finally:
            self.dead = True
            if self.proc.returncode is None and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
            for f in [self.ready, *self.pending.values()]:
                if f and not f.done():
                    f.set_exception(Refused("Pi RPC 已断开；未确认的操作不会重试。"))
            if self.events.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self.events.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                self.events.put_nowait({"type": "disconnected"})

    async def send(self, d):
        if self.dead or not self.proc:
            raise Refused("Pi 未连接。")
        self.proc.stdin.write(json.dumps(d, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    async def ask(self, kind, *, timeout=12, **args):
        key = uuid.uuid4().hex
        f = asyncio.get_running_loop().create_future()
        self.pending[key] = f
        if kind == "prompt":
            self._prompt = key
        try:
            await self.send({"id": key, "type": kind, **args})
            return await asyncio.wait_for(f, timeout)
        except TimeoutError:
            raise Refused("Pi 请求超时；请核实状态，不自动重试。") from None
        finally:
            if self._prompt == key:
                self._prompt = None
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
