"""Translate Claude Code's native stream-json protocol into bridge events."""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from contextlib import suppress

from .attachments import claude_parts
from .backend import CLAUDE_CAPABILITIES, QuestionRequests, question_text, tool_question
from .config import Refused
from .text import PublicSummaryFilter, brief

log = logging.getLogger(__name__)

# Only normalize names used by the progress UI; native tool calls are untouched.
TOOL_NAMES = {
    "Read": "read", "Write": "write", "Edit": "edit", "Bash": "bash",
    "Grep": "grep", "Glob": "find", "WebSearch": "webSearch",
    "WebFetch": "fetch", "ToolSearch": "tool_search", "Agent": "subAgentActivity",
}
USAGE_FIELDS = {
    "input_tokens": "input", "output_tokens": "output",
    "cache_read_input_tokens": "cacheRead", "cache_creation_input_tokens": "cacheWrite",
}

# Only the first-party tool on the current query can ask a question. Fail
# closed on extra permission, safety-check, provenance or subagent fields.
ASK_FIELDS = {
    "subtype", "tool_name", "tool_use_id", "input", "permission_suggestions", "blocked_path",
    "agent_id", "mcp_server", "auto_mode_unchecked", "title", "display_name", "description",
    "decision_reason", "decision_reason_type", "default_to_no", "suppress_always_allow_rule",
    "requires_user_interaction",
}

# Match a cancellation acknowledgement, never an unrelated error mentioning
# the command (e.g. "Cannot interrupt: permission denied").
INTERRUPT_ERROR = re.compile(
    r"(?:(?:AbortError|Error):\s*)?(?:(?:The )?(?:request|operation|query|task) (?:was |has been )?)?"
    r"(?:aborted|interrupted|cancelled|canceled)(?: by (?:the )?user)?[.!]?",
    re.IGNORECASE,
)


class Claude:
    capabilities = CLAUDE_CAPABILITIES

    def __init__(self):
        self.proc = None
        self.reader = None
        self.events = asyncio.Queue(maxsize=1024)
        self.dead = False
        self._next_id = 1
        self._pending = {}
        self._questions = QuestionRequests()
        self._models = []
        self._settings_supported = True
        self._active = False
        self._aborting = False
        self._background_stopped = False
        self._steer_id = None
        self._steer_timer = None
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
        self._progress_filter = PublicSummaryFilter()
        self._thinking_visible = False
        self._stream_message_id = None
        self._usage_completed = {}
        self._usage_messages = {}
        self._usage_current = {}
        self._context_usage = None
        self._context_supported = True
        self._context_lock = asyncio.Lock()
        self._context_task = None
        self.session_id = None
        self.session_name = "未命名会话"
        self.model = ""
        self.thinking_level = None
        self.backend = "claude"

    async def start(self, config, project, sid, file, lease):
        argv = [
            config.claude, "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose", "--include-partial-messages", "--replay-user-messages",
            "--permission-mode", config.claude_permission_mode,
            # Route dialogs to can_use_tool without changing native permissions.
            "--permission-prompt-tool", "stdio",
        ]
        if sid:
            argv.extend(["--session-id", sid])
        self.session_id = sid
        env = {k: v for k, v in os.environ.items() if k not in ("TELEGRAM_BOT_TOKEN", "PI_REMOTE_CONFIG")}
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

    def _question_event(self, msg):
        rid, req = msg.get("request_id"), msg.get("request")
        if not isinstance(rid, str) or not rid.strip() or not isinstance(req, dict):
            return None
        if msg.keys() - {"type", "request_id", "request", "session_id", "parent_tool_use_id", "uuid"}:
            return None
        if (req.keys() - ASK_FIELDS or req.get("subtype") != "can_use_tool" or req.get("tool_name") != "AskUserQuestion"
                or msg.get("parent_tool_use_id") or req.get("agent_id") is not None or req.get("mcp_server") is not None
                or req.get("blocked_path") is not None or req.get("permission_suggestions") not in (None, [])
                or req.get("auto_mode_unchecked")
                or req.get("decision_reason_type") not in (None, "other", "permissionPromptTool")):
            return None
        session, tool_id = msg.get("session_id", self.session_id), req.get("tool_use_id")
        if not isinstance(tool_id, str) or not tool_id.strip():
            return None
        proc = self.proc

        def active():
            tool = self._tools.get(tool_id)
            return (self.proc is proc and not self.dead and self._active and self._query_running and not self._aborting
                    and self.session_id == session
                    and (tool is None or (not tool["done"] and tool["event"]["toolName"] == "AskUserQuestion")))

        data = req.get("input")
        if (not active() or not isinstance(data, dict)
                or data.keys() - {"questions", "metadata", "answers", "annotations"}
                or data.get("answers", {}) != {} or data.get("annotations", {}) != {}):
            return None
        metadata = data.get("metadata", {})
        if (not isinstance(metadata, dict) or metadata.keys() - {"source"}
                or not question_text(metadata.get("source", ""), optional=True)):
            return None
        raw = data.get("questions")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 4:
            return None
        questions, keys = [], []
        for q in raw:
            if not isinstance(q, dict) or q.keys() - {"question", "header", "options", "multiSelect"}:
                return None
            question = tool_question(q, multiple=q.get("multiSelect", False), free_text=True)
            if not question or not 2 <= len(question["options"]) <= 4 or question["text"] in keys:
                return None
            keys.append(question["text"])
            questions.append(question)

        async def reply(answers):
            result = {"behavior": "deny", "message": "未提供有效回答。"}
            if answers:
                # Only this built-in, with its original questions and the user's
                # answers. Never forward permission suggestions or arbitrary input.
                result = {"behavior": "allow", "updatedInput": {
                    "questions": raw,
                    "answers": {key: ", ".join(values) for key, values in zip(keys, answers)},
                }}
            await self._send({"type": "control_response", "response": {
                "subtype": "success", "request_id": rid, "response": result,
            }})

        return self._questions.event(rid, questions, reply, active, source=msg, item_id=tool_id)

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
                        if response.get("subtype") == "success" and not response.get("error"):
                            future.set_result(response.get("response") or {})
                        else:
                            future.set_exception(Refused(
                                "Claude：" + brief(response.get("error") or "控制请求失败", 180)
                            ))
                elif msg.get("type") == "control_request":
                    rid = msg.get("request_id")
                    if rid in self._questions:
                        if self._questions.replayed(rid, msg):
                            continue
                    elif not self.events.full() and (event := self._question_event(msg)):
                        self.events.put_nowait(event)
                        continue
                    # Keep the existing refusal for all other tools and controls.
                    await self._send({
                        "type": "control_response",
                        "response": {
                            "subtype": "error", "request_id": rid,
                            "error": "当前 Telegram 会话无法回答此交互请求。",
                        },
                    })
                elif msg.get("type") == "control_cancel_request":
                    if msg.get("session_id", self.session_id) == self.session_id:
                        self._questions.revoke(msg.get("request_id"))
                else:
                    self._event(msg)
        except Exception as exc:
            log.warning("Claude 输出流中断：%s", type(exc).__name__)
        finally:
            self.dead = True
            self._clear_steer()
            self._questions.clear()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(Refused("Claude 连接已断开。"))
            # If even critical events overflow, fail the run instead of losing
            # its terminal event or blocking the reader behind a control RPC.
            if self.events.full():
                self.events.get_nowait()
            self.events.put_nowait({"type": "disconnected"})

    def _event(self, msg):
        kind = msg.get("type")
        if kind == "system" and msg.get("subtype") == "init":
            if msg.get("session_id") and msg["session_id"] != self.session_id:
                self._questions.clear()
            self.session_id = msg.get("session_id") or self.session_id
            self.model = msg.get("model") or self.model
        if not self._active or msg.get("parent_tool_use_id"):
            return
        if kind == "error" or (kind == "assistant" and msg.get("error")):
            self._questions.clear()
        if kind == "system":
            subtype = msg.get("subtype")
            task_id = msg.get("task_id")
            if (isinstance(task_id, str) and task_id and subtype in
                    ("task_started", "task_updated", "task_notification", "task_progress")):
                patch = msg.get("patch") or {}
                self.events.put_nowait({"type": "subtask", "key": task_id,
                    "label": msg.get("description"), "state": msg.get("status") or
                    (patch.get("status") if isinstance(patch, dict) else None) or "running"})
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
                    elif self._aborting:
                        self._background_stopped = True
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
                message = event.get("message") or {}
                self._stream_message_id = message.get("id")
                self._model_turn(self._stream_message_id)
                self._update_usage(self._stream_message_id, message.get("usage"))
            elif event.get("type") == "message_delta":
                self._update_usage(self._stream_message_id, event.get("usage"))
            elif event.get("type") == "content_block_start":
                if (event.get("content_block") or {}).get("type") in ("thinking", "redacted_thinking"):
                    self._thinking_started()
            elif event.get("type") == "content_block_delta":
                if delta.get("type") == "thinking_delta":
                    # Only report the phase; never forward private reasoning.
                    self._thinking_started()
                elif delta.get("type") == "text_delta":
                    text = delta.get("text", "")
                    if self.events.qsize() < 64 and isinstance(text, str):
                        self.events.put_nowait({"type": "preview", "text": text[:3000]})
                    visible = self._progress_filter.accept_delta(self._stream_message_id or "current", text)
                    if visible and self.events.qsize() < 128:
                        self.events.put_nowait({"type": "public_update", "text": brief(visible, 800)})
        elif kind == "assistant":
            message = msg.get("message") or {}
            mid = message.get("id")
            self._model_turn(mid)
            self._update_usage(mid, message.get("usage"))
            if mid != self._assistant_id:
                self._answer = []
                self._assistant_id = mid
            self.model = message.get("model") or self.model
            for block in message.get("content", []):
                if block.get("type") in ("thinking", "redacted_thinking"):
                    self._thinking_started()
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    self._answer.append(block["text"])
                    visible = self._progress_filter.accept_done(mid or "current", "\n\n".join(self._answer))
                    if visible and self.events.qsize() < 128:
                        self.events.put_nowait({"type": "public_update", "text": brief(visible, 800)})
                elif block.get("type") == "tool_use":
                    tool_id = block.get("id")
                    if not isinstance(tool_id, str) or tool_id in self._tools:
                        continue
                    name = block.get("name") or ""
                    tool = {
                        "toolCallId": tool_id,
                        "toolName": TOOL_NAMES.get(name, name),
                        # Only the validated control request can expose a question.
                        "args": {} if name == "AskUserQuestion" else block.get("input") or {},
                    }
                    self._tools[tool_id] = {"event": tool, "start": time.monotonic(), "done": False}
                    self.events.put_nowait({"type": "tool_execution_start", **tool})
        elif kind == "user":
            if (self._steer_id and msg.get("uuid") == self._steer_id
                    and msg.get("session_id", self.session_id) == self.session_id):
                self._clear_steer()
                self.events.put_nowait({"type": "supplement", "state": "引擎已接收"})
            for block in (msg.get("message") or {}).get("content", []):
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                self._questions.revoke_item(block.get("tool_use_id"))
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
            self._questions.clear()  # Also applies to a query with background work left.
            errors = msg.get("errors") or msg.get("error") or []
            if not isinstance(errors, list):
                errors = [errors]
            failed = (bool(msg.get("is_error") or errors)
                      or msg.get("subtype") != "success"
                      or msg.get("stop_reason") in ("error", "failed"))
            # An interrupt can cross a successful end_turn or an unrelated
            # backend error. A request alone is not evidence of cancellation.
            interrupted = msg.get("stop_reason") in ("aborted", "interrupted", "cancelled", "canceled") or (
                self._aborting and failed and bool(errors)
                and all(INTERRUPT_ERROR.fullmatch(str(error).strip()) for error in errors)
            )
            answer = msg.get("result")
            if not isinstance(answer, str) or not answer:
                answer = "\n\n".join(self._answer)
            self._complete_usage(msg.get("usage"))
            message = {
                "role": "assistant", "provider": "claude", "model": self.model,
                "content": [{"type": "text", "text": answer}] if answer else [],
                # usage_updated is authoritative; adding it again here doubles
                # tokens already displayed during streaming.
                "usage": {},
                "stopReason": "aborted" if interrupted else "error" if failed else "stop",
            }
            if failed:
                message["errorMessage"] = "\n".join(map(str, errors)) or answer or "Claude 执行失败。"
            turns = msg.get("num_turns")
            if type(turns) is not int or turns < 0:
                turns = max(1, len(self._turn_messages) - self._reported_messages)
            self._result_turns += turns
            self._reported_messages = len(self._turn_messages)
            self._query_running = False
            self._have_result = True
            if self._steer_id and not (failed or interrupted or self._aborting):
                # Claude may return the first result before reading a supplement.
                # Keep the run open until the echoed UUID and the following result.
                self._query_running = True
                if not self._steer_timer:
                    self._steer_timer = asyncio.get_running_loop().call_later(30, self._steer_unknown)
                self.events.put_nowait({"type": "message_end", "message": message})
                return
            tool_results = sum(t["done"] for t in self._tools.values())
            # Record protocol boundaries, never prompts, tool arguments or credentials.
            log.info(
                "Claude result subtype=%s stop_reason=%s turns=%s tools=%s tool_results=%s error=%s background=%s pending_notifications=%s",
                brief(msg.get("subtype"), 48), brief(msg.get("stop_reason"), 48),
                turns, len(self._tools), tool_results, failed,
                len(self._background_tasks), len(self._pending_notifications),
            )
            self.events.put_nowait({"type": "message_end", "message": message})
            if failed or interrupted:
                self._settle(aborted=interrupted)
            else:
                self._settle_if_idle()

    def _clear_steer(self):
        self._steer_id = None
        if self._steer_timer:
            self._steer_timer.cancel()
            self._steer_timer = None

    def _steer_unknown(self):
        if self._steer_id and self._active:
            self._clear_steer()
            self.dead = True
            self._active = False
            self.events.put_nowait({"type": "disconnected"})

    def _settle(self, *, aborted):
        self._clear_steer()
        self.events.put_nowait({
            "type": "agent_settled", "aborted": aborted, "turns": self._result_turns,
        })
        self._active = False
        self._aborting = False
        if self._context_task:
            self._context_task.cancel()

    def _settle_if_idle(self):
        if not self._active or self._query_running or not self._have_result:
            return
        if self._background_tasks or self._task_updates or self._pending_notifications:
            self.events.put_nowait({"type": "background_wait", "count": len(self._background_tasks)})
        else:
            self._settle(aborted=self._background_stopped)

    def _model_turn(self, message_id):
        if not isinstance(message_id, str) or not message_id or message_id in self._turn_messages:
            return
        self._turn_messages.add(message_id)
        self._thinking_visible = False
        if len(self._turn_messages) > 1:
            self.events.put_nowait({"type": "turn_start"})

    def _thinking_started(self):
        if not self._thinking_visible:
            self._thinking_visible = True
            self.events.put_nowait({"type": "thinking_started"})

    @staticmethod
    def _usage_values(usage):
        if not isinstance(usage, dict):
            return {}
        return {dest: usage[src] for src, dest in USAGE_FIELDS.items()
                if type(usage.get(src)) is int and usage[src] >= 0}

    def _usage_total(self):
        total = dict(self._usage_completed)
        for key, value in self._usage_current.items():
            total[key] = total.get(key, 0) + value
        if total:
            total["totalTokens"] = sum(total.values())
        return total

    def _emit_usage(self, *, final=False):
        if not final and self.events.qsize() >= 128:
            return
        self.events.put_nowait({
            "type": "usage_updated", "total": self._usage_total(),
            "contextUsage": self._context_usage,
        })

    def _update_usage(self, message_id, usage):
        values = self._usage_values(usage)
        if not isinstance(message_id, str) or not message_id or not values:
            return
        current = self._usage_messages.setdefault(message_id, {})
        # Stream deltas and final assistant blocks repeat cumulative counters
        # for the same message. Older snapshots must not reset newer values.
        changed = False
        for key, value in values.items():
            if key in current and current[key] >= value:
                continue
            self._usage_current[key] = self._usage_current.get(key, 0) + value - current.get(key, 0)
            current[key] = value
            changed = True
        if changed:
            self._emit_usage()

    def _complete_usage(self, usage):
        values = self._usage_current
        values.update(self._usage_values(usage))
        for key, value in values.items():
            self._usage_completed[key] = self._usage_completed.get(key, 0) + value
        self._usage_messages.clear()
        self._usage_current.clear()
        self._stream_message_id = None
        self._emit_usage(final=True)

    async def _refresh_context(self):
        if not self.proc or self.dead or not self._context_supported:
            return
        async with self._context_lock:
            if self.dead or not self._context_supported:
                return
            try:
                context = await self._send_control("get_context_usage", timeout=3)
            except (Refused, OSError) as exc:
                if "Unsupported control request subtype" in str(exc):
                    self._context_supported = False
                return
            if not isinstance(context, dict):
                return
            tokens = context.get("totalTokens")
            window = context.get("rawMaxTokens") or context.get("maxTokens")
            if type(tokens) is int and tokens >= 0 and type(window) is int and window > 0:
                # Native /context counts the current context, not cumulative
                # billed tokens across the entire tool loop.
                self._context_usage = {
                    "tokens": tokens, "contextWindow": window,
                    "percent": tokens * 100.0 / window,
                }
                if self._active:
                    self._emit_usage()

    async def _poll_context(self):
        while self._active and not self.dead and self._context_supported:
            await self._refresh_context()
            await asyncio.sleep(5)

    async def get_state(self, *, require_setting=None):
        applied = {}
        if self.proc and not self.dead and self._settings_supported:
            try:
                settings = await self._send_control("get_settings")
            except Refused as exc:
                if "Unsupported control request subtype" not in str(exc):
                    raise
                self._settings_supported = False
                self.thinking_level = None
            else:
                # Use the CLI's applied values, including native defaults and caps.
                if isinstance(settings, dict) and isinstance(settings.get("applied"), dict):
                    applied = settings["applied"]
                if isinstance(applied.get("model"), str) and applied["model"]:
                    self.model = applied["model"]
                self.thinking_level = applied.get("effort")
        if require_setting and not (isinstance(applied.get(require_setting), str) and applied[require_setting]):
            raise Refused("Claude 未返回实际设置，请刷新后核实。")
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
        if not self._settings_supported:
            return []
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
        if not self._settings_supported:
            raise Refused("当前 Claude 版本无法确认实际模型，请升级 CLI。")
        await self._send_control("set_model", {"model": model_id})
        state = await self.get_state(require_setting="model")
        expected = {model_id}
        expected.update(m.get("resolvedModel") for m in self._models if m["value"] == model_id)
        if not self._settings_supported or not self.model or self.model not in expected:
            raise Refused("Claude 未确认切换，请刷新模型列表。")
        return state

    async def set_thinking_level(self, level):
        if level not in await self.get_available_thinking_levels():
            raise Refused("Claude 当前模型不支持该推理档位，请刷新菜单。")
        await self._send_control("apply_flag_settings", {"settings": {"effortLevel": level}})
        state = await self.get_state(require_setting="effort")
        if state.get("thinkingLevel") != level:
            raise Refused(f"Claude 未确认该推理档位，实际为 {state.get('thinkingLevel', '未知')}。")
        return state

    async def set_session_name(self, name: str):
        self.session_name = name

    async def steer(self, text: str):
        if not self._active or not self._query_running or self._aborting or self._steer_id or self.dead:
            raise Refused("当前轮次已结束或仍在等待上条补充指令的回执。")
        self._steer_id = str(uuid.uuid4())
        await self._send({"type": "user", "uuid": self._steer_id,
                          "message": {"role": "user", "content": claude_parts(text)}})
        return "已提交，等待 Claude 回执"

    async def abort(self):
        if not self._active:
            return
        self._aborting = True
        self._questions.clear()
        try:
            for task_id in list(self._background_tasks):
                await self._send_control("stop_task", {"task_id": task_id})
                if not self._active:
                    return
            await self._send_control("interrupt")
            # An idle CLI acknowledges interrupt without emitting another result.
            if self._active and self._have_result and not self._query_running and not self._background_tasks:
                self._settle(aborted=True)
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
        await self._refresh_context()
        tokens = self._usage_total()
        if "totalTokens" in tokens:
            tokens["total"] = tokens.pop("totalTokens")
        return {"tokens": tokens, "contextUsage": self._context_usage}

    async def get_account_quota(self, *, refresh=True):
        return None

    async def start_turn(self, text):
        if self._active:
            raise Refused("Claude 仍在处理上一条消息。")
        self._questions.clear()
        self._active = True
        self._aborting = False
        self._background_stopped = False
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
        self._progress_filter.reset()
        self._thinking_visible = False
        self._stream_message_id = None
        self.events.put_nowait({"type": "turn_start"})
        try:
            await self._send({"type": "user", "message": {"role": "user", "content": claude_parts(text)}})
        except BaseException:
            self._active = False
            self._questions.clear()
            raise
        self._context_task = asyncio.create_task(self._poll_context())
        return {"handled": False}

    async def close(self):
        self._clear_steer()
        self._active = False
        self._questions.clear()
        if self._context_task:
            self._context_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._context_task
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
