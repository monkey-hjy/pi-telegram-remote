"""Translate Claude Code's native stream-json protocol into bridge events."""

import asyncio
import json
import logging
import os
from contextlib import suppress

from .backend import CLAUDE_CAPABILITIES
from .config import Refused

log = logging.getLogger(__name__)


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
        if kind == "stream_event":
            event = msg.get("event") or {}
            delta = event.get("delta") or {}
            if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                self.events.put_nowait({"type": "preview", "text": delta.get("text", "")})
        elif kind == "assistant":
            message = msg.get("message") or {}
            mid = message.get("id")
            if mid != self._assistant_id:
                self._answer = []
                self._assistant_id = mid
            self.model = message.get("model") or self.model
            for block in message.get("content", []):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    self._answer.append(block["text"])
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
            self.events.put_nowait({"type": "message_end", "message": message})
            self.events.put_nowait({"type": "agent_settled", "aborted": self._aborting})
            self._active = False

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
            await self._send_control("interrupt")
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
