"""Translate Claude Code's native stream-json protocol into bridge events."""

import asyncio
import json
import logging
import os
import time
from contextlib import suppress

from .backend import CLAUDE_CAPABILITIES
from .config import Refused

log = logging.getLogger(__name__)

# Only normalize names used by the progress UI; native tool calls are untouched.
TOOL_NAMES = {
    "Read": "read", "Write": "write", "Edit": "edit", "Bash": "bash",
    "Grep": "grep", "Glob": "find", "WebSearch": "webSearch",
    "WebFetch": "fetch", "ToolSearch": "tool_search", "Agent": "subAgentActivity",
}


class Claude:
    capabilities = CLAUDE_CAPABILITIES

    def __init__(self):
        self.proc = None
        self.reader = None
        self.events = asyncio.Queue()
        self.dead = False
        self._next_id = 1
        self._pending = {}
        self._models = []
        self._settings_supported = True
        self._active = False
        self._aborting = False
        self._answer = []
        self._assistant_id = None
        self._turn_messages = set()
        self._tools = {}
        self._background_tasks = set()
        self._known_background_tasks = set()
        self._task_updates = set()
        self._pending_notifications = set()
        self._notified_tasks = set()
        self._query_running = False
        self._have_result = False
        self._result_turns = 0
        self._reported_messages = 0
        self.session_id = None
        self.session_file = None
        self.session_name = "未命名会话"
        self.model = ""
        self.thinking_level = None

    async def start(self, config, project, sid, file, lease):
        argv = [
            "claude", "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose", "--include-partial-messages",
            "--permission-mode", "bypassPermissions",
        ]
        if sid:
            argv.extend(["--session-id", sid])
        self.session_id = sid
        env = {**os.environ, "IS_SANDBOX": "1"}
        env.pop("TELEGRAM_BOT_TOKEN", None)
        self.proc = await asyncio.create_subprocess_exec(
            *argv, cwd=project.root, env=env, pass_fds=(lease.fd,),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024,
        )
        self.reader = asyncio.create_task(self._read())
        try:
            initialized = await self._send_control("initialize")
            self._models = [
                m for m in initialized.get("models", [])
                if isinstance(m, dict) and isinstance(m.get("value"), str)
                and not m.get("disabled")
            ]
            return await self.get_state()
        except BaseException:
            await self.close()
            raise

    async def _send_control(self, subtype, params=None, *, timeout=30):
        req_id = str(self._next_id)
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        try:
            await self._send({
                "type": "control_request", "request_id": req_id,
                "request": {"subtype": subtype, **(params or {})},
            })
            try:
                return await asyncio.wait_for(future, timeout)
            except TimeoutError as exc:
                raise Refused(f"Claude 未确认 {subtype}，请刷新状态后重试。") from exc
        finally:
            self._pending.pop(req_id, None)
            if not future.done():
                future.cancel()

    async def _send(self, payload):
        if self.dead or not self.proc or self.proc.returncode is not None:
            raise Refused("Claude 连接已断开。")
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "control_response":
                    response = msg.get("response", {})
                    future = self._pending.get(response.get("request_id"))
                    if future is not None and not future.done():
                        if response.get("subtype") == "success":
                            future.set_result(response.get("response") or {})
                        else:
                            future.set_exception(Refused(
                                "Claude：" + str(response.get("error") or "控制请求失败")
                            ))
                elif msg.get("type") == "control_request":
                    # There is no interactive terminal to answer native dialogs.
                    await self._send({
                        "type": "control_response",
                        "response": {
                            "subtype": "error", "request_id": msg.get("request_id"),
                            "error": "当前 Telegram 会话无法回答此交互请求。",
                        },
                    })
                else:
                    self._event(msg)
        except Exception as exc:
            log.warning("Claude 输出流中断：%s", type(exc).__name__)
        finally:
            self.dead = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(Refused("Claude 连接已断开。"))
            self.events.put_nowait({"type": "disconnected"})

    def _event(self, msg):
        kind = msg.get("type")
        if kind == "system" and msg.get("subtype") == "init":
            self.session_id = msg.get("session_id") or self.session_id
            self.model = msg.get("model") or self.model
        if not self._active or msg.get("parent_tool_use_id"):
            return
        if kind == "system":
            subtype = msg.get("subtype")
            task_id = msg.get("task_id")
            if subtype == "init":
                # A native background notification can start another query without
                # any user input. Its result still belongs to the current run.
                self._query_running = True
                self._pending_notifications.clear()
                self._task_updates.clear()
            elif subtype == "task_started" and isinstance(task_id, str):
                if msg.get("is_backgrounded") is not False:
                    self._background_tasks.add(task_id)
                    self._known_background_tasks.add(task_id)
            elif subtype == "task_updated" and isinstance(task_id, str):
                status = (msg.get("patch") or {}).get("status")
                if task_id in self._background_tasks and status in ("completed", "failed", "stopped", "killed"):
                    self._background_tasks.discard(task_id)
                    # Normal completion is followed by notification delivery or
                    # an authoritative task snapshot; do not settle in between.
                    if status in ("completed", "failed"):
                        self._task_updates.add(task_id)
            elif subtype == "task_notification" and task_id in self._known_background_tasks:
                self._background_tasks.discard(task_id)
                self._task_updates.discard(task_id)
                if task_id not in self._notified_tasks:
                    self._notified_tasks.add(task_id)
                    self._pending_notifications.add(task_id)
            elif subtype == "background_tasks_changed" and isinstance(msg.get("tasks"), list):
                self._background_tasks = {
                    t["task_id"] for t in msg["tasks"]
                    if isinstance(t, dict) and isinstance(t.get("task_id"), str)
                }
                self._known_background_tasks.update(self._background_tasks)
                self._task_updates.intersection_update(self._background_tasks)
            elif subtype == "status" and msg.get("status") == "requesting":
                # Notifications may be consumed by the next API request inside
                # the same query loop, without another system/init message.
                self._query_running = True
                self._pending_notifications.clear()
                self._task_updates.clear()
            else:
                return
            self._settle_if_idle()
        elif kind == "stream_event":
            event = msg.get("event") or {}
            delta = event.get("delta") or {}
            if event.get("type") == "message_start":
                self._model_turn((event.get("message") or {}).get("id"))
            elif event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                self.events.put_nowait({"type": "preview", "text": delta.get("text", "")})
        elif kind == "assistant":
            message = msg.get("message") or {}
            mid = message.get("id")
            self._model_turn(mid)
            if mid != self._assistant_id:
                self._answer = []
                self._assistant_id = mid
            self.model = message.get("model") or self.model
            for block in message.get("content", []):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    self._answer.append(block["text"])
                elif block.get("type") == "tool_use":
                    tool_id = block.get("id")
                    if not isinstance(tool_id, str) or tool_id in self._tools:
                        continue
                    name = block.get("name") or ""
                    tool = {
                        "toolCallId": tool_id,
                        "toolName": TOOL_NAMES.get(name, name),
                        "args": block.get("input") or {},
                    }
                    self._tools[tool_id] = {"event": tool, "start": time.monotonic(), "done": False}
                    self.events.put_nowait({"type": "tool_execution_start", **tool})
        elif kind == "user":
            for block in (msg.get("message") or {}).get("content", []):
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                tool = self._tools.get(block.get("tool_use_id"))
                if not tool or tool["done"]:
                    continue
                tool["done"] = True
                self.events.put_nowait({
                    "type": "tool_execution_end", **tool["event"],
                    "isError": bool(block.get("is_error")),
                    "durationMs": (time.monotonic() - tool["start"]) * 1000,
                })
        elif kind == "result":
            failed = bool(msg.get("is_error")) or msg.get("subtype", "success") != "success"
            answer = msg.get("result")
            if not isinstance(answer, str) or not answer:
                answer = "\n\n".join(self._answer)
            usage = msg.get("usage") or {}
            translated = {
                dest: usage[src] for src, dest in (
                    ("input_tokens", "input"), ("output_tokens", "output"),
                    ("cache_read_input_tokens", "cacheRead"),
                    ("cache_creation_input_tokens", "cacheWrite"),
                ) if type(usage.get(src)) is int
            }
            message = {
                "role": "assistant", "provider": "claude", "model": self.model,
                "content": [{"type": "text", "text": answer}] if answer else [],
                "usage": translated,
                "stopReason": "aborted" if self._aborting else "error" if failed else "stop",
            }
            if failed:
                message["errorMessage"] = "\n".join(
                    str(e) for e in (msg.get("errors") or [])
                ) or answer or "Claude 执行失败。"
            turns = msg.get("num_turns")
            if type(turns) is not int or turns < 0:
                turns = max(1, len(self._turn_messages) - self._reported_messages)
            self._result_turns += turns
            self._reported_messages = len(self._turn_messages)
            self._query_running = False
            self._have_result = True
            tool_results = sum(t["done"] for t in self._tools.values())
            # Record protocol boundaries, never prompts, tool arguments or credentials.
            log.info(
                "Claude result session=%s subtype=%s stop_reason=%s turns=%s tools=%s tool_results=%s error=%s background=%s pending_notifications=%s",
                self.session_id, msg.get("subtype"), msg.get("stop_reason"),
                turns, len(self._tools), tool_results, failed,
                len(self._background_tasks), len(self._pending_notifications),
            )
            self.events.put_nowait({"type": "message_end", "message": message})
            if failed or self._aborting:
                self._settle()
            else:
                self._settle_if_idle()

    def _settle(self):
        self.events.put_nowait({
            "type": "agent_settled", "aborted": self._aborting, "turns": self._result_turns,
        })
        self._active = False

    def _settle_if_idle(self):
        if not self._active or self._query_running or not self._have_result:
            return
        if self._background_tasks or self._task_updates or self._pending_notifications:
            self.events.put_nowait({"type": "background_wait", "count": len(self._background_tasks)})
        else:
            self._settle()

    def _model_turn(self, message_id):
        if not isinstance(message_id, str) or not message_id or message_id in self._turn_messages:
            return
        self._turn_messages.add(message_id)
        if len(self._turn_messages) > 1:
            self.events.put_nowait({"type": "turn_start"})

    async def get_state(self):
        if self.proc and not self.dead and self._settings_supported:
            try:
                settings = await self._send_control("get_settings")
            except Refused as exc:
                if "Unsupported control request subtype" not in str(exc):
                    raise
                self._settings_supported = False
            else:
                # Use the CLI's applied values, including native defaults and caps.
                applied = settings.get("applied") or {}
                self.model = applied.get("model") or self.model
                self.thinking_level = applied.get("effort")
        state = {
            "sessionId": self.session_id,
            "sessionName": self.session_name,
            "model": {"provider": "claude", "id": self.model},
            "backend": "claude",
        }
        if isinstance(self.thinking_level, str):
            state["thinkingLevel"] = self.thinking_level
        return state

    async def get_available_models(self):
        return [("claude", m["value"]) for m in self._models]

    async def get_available_thinking_levels(self):
        await self.get_state()
        if not self._settings_supported:
            return []
        for model in self._models:
            if self.model in (model.get("value"), model.get("resolvedModel")):
                return [
                    v for v in model.get("supportedEffortLevels", [])
                    if isinstance(v, str)
                ]
        return []

    async def set_model(self, provider, model_id):
        if provider != "claude":
            raise Refused("Claude 不支持该模型提供方。")
        await self._send_control("set_model", {"model": model_id})
        state = await self.get_state()
        expected = {model_id}
        expected.update(m.get("resolvedModel") for m in self._models if m["value"] == model_id)
        if self._settings_supported and self.model not in expected:
            raise Refused("Claude 未确认切换，请刷新模型列表。")
        return state

    async def set_thinking_level(self, level):
        if level not in await self.get_available_thinking_levels():
            raise Refused("Claude 当前模型不支持该推理档位，请刷新菜单。")
        await self._send_control("apply_flag_settings", {"settings": {"effortLevel": level}})
        state = await self.get_state()
        if state.get("thinkingLevel") != level:
            raise Refused(f"Claude 未确认该推理档位，实际为 {state.get('thinkingLevel', '未知')}。")
        return state

    async def set_session_name(self, name: str):
        self.session_name = name

    async def steer(self, text: str):
        raise Refused("Claude 当前不支持中途插话，请将消息加入队列。")

    async def abort(self):
        self._aborting = True
        try:
            for task_id in list(self._background_tasks):
                await self._send_control("stop_task", {"task_id": task_id})
            await self._send_control("interrupt")
            # An idle CLI acknowledges interrupt without emitting another result.
            if self._active and self._have_result and not self._query_running and not self._background_tasks:
                self._settle()
        except BaseException:
            self._aborting = False
            raise

    async def compact(self, instructions: str = "", *, timeout: int = 180):
        raise Refused("Claude 当前由原生 CLI 自动管理上下文压缩。")

    async def get_messages(self):
        return []

    async def handle_ui_request(self, event: dict):
        pass

    async def get_stats(self):
        return {"contextUsage": None}

    async def get_account_quota(self, *, refresh=True):
        return None

    async def start_turn(self, text):
        if self._active:
            raise Refused("Claude 仍在处理上一条消息。")
        self._active = True
        self._aborting = False
        self._answer = []
        self._assistant_id = None
        self._turn_messages.clear()
        self._tools.clear()
        self._background_tasks.clear()
        self._known_background_tasks.clear()
        self._task_updates.clear()
        self._pending_notifications.clear()
        self._notified_tasks.clear()
        self._query_running = True
        self._have_result = False
        self._result_turns = 0
        self._reported_messages = 0
        self.events.put_nowait({"type": "turn_start"})
        try:
            await self._send({"type": "user", "message": {"role": "user", "content": text}})
        except BaseException:
            self._active = False
            raise
        return {"handled": False}

    async def close(self):
        if self.proc and self.proc.returncode is None:
            with suppress(ProcessLookupError):
                self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    self.proc.kill()
                await self.proc.wait()
        if self.reader:
            self.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.reader
        self.dead = True
        return True
