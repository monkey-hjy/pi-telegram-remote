"""Antigravity CLI (agy) ACP JSON-RPC 2.0 客户端与 Backend 适配层。"""

import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path

from .backend import AGY_CAPABILITIES, MOBILE_INSTRUCTIONS
from .config import Refused
from .text import PublicSummaryFilter, brief

log = logging.getLogger(__name__)

_KIND_MAP = {
    "read": "read",
    "edit": "edit",
    "delete": "fileChange",
    "move": "fileChange",
    "execute": "bash",
    "search": "grep",
    "find": "find",
    "fetch": "fetch",
    "think": "thinking",
}

_READONLY_KINDS = {"read", "search", "find", "fetch", "think"}


def _extract_chunk_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("content"), str):
            return content["content"]
        return ""
    if isinstance(content, list):
        parts = []
        for item in content:
            t = _extract_chunk_text(item)
            if t:
                parts.append(t)
        return "".join(parts)
    return ""


class Agy:
    """管理 `agy acp --stdio` 子进程并将 ACP 协议适配为桥接标准事件。"""

    capabilities = AGY_CAPABILITIES

    def __init__(self):
        self.raw = self
        self.pending: dict[int, asyncio.Future] = {}
        self.events: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self.proc = None
        self.reader = None
        self.dead = False
        self._next_id = 1
        self._summary_filter = PublicSummaryFilter()

        self.project_root: Path | None = None
        self.session_id = ""
        self.session_file = ""
        self.session_name = ""
        self.model = ""
        self.thinking_level = "default"
        self.context_window: int | None = None
        self.message_count = 0

        self._skip_permissions = True
        self._models: list[dict] = []
        self._config_options: list[dict] = []
        self._thinking_config_id: str = ""
        self._model_config_id: str = ""

        self._prompt_task: asyncio.Task | None = None
        self._loading_history = False
        self._turn_text: list[str] = []
        self._turn_thought_started = False
        self._turn_aborted = False
        self._tool_meta: dict[str, dict] = {}
        self._tool_started_ms: dict[str, float] = {}
        self._history_messages: list[dict] = []
        self._last_stats: dict = {}
        self._raw_quota: dict | None = None

    async def start(self, config, project, sid, file, lease):
        env = {k: v for k, v in os.environ.items() if k != "TELEGRAM_BOT_TOKEN"}
        argv = [config.agy, "acp", "--stdio"]
        if config.agy_skip_permissions:
            argv.append("--dangerously-skip-permissions")
        if (
            config.agy_home
            and config.agy_home.parent.name == ".gemini"
            and config.agy_home.name != "antigravity-cli"
        ):
            argv.extend(["--app-data-dir", config.agy_home.name])
        argv.extend(config.agy_extra_args)

        self.project_root = project.root
        self._skip_permissions = config.agy_skip_permissions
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
            await self.rpc(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {
                        "name": "pi-telegram-remote",
                        "title": "Pi Telegram Remote",
                        "version": "0.1.0",
                    },
                },
                timeout=15,
            )
            base_params = {
                "cwd": str(project.root),
                "mcpServers": [],
                "_meta": {"antigravity": {"systemPrompt": {"append": MOBILE_INSTRUCTIONS}}},
            }
            if file is not None:
                res = await self._resume_or_load(sid, base_params)
            else:
                res = await self.rpc("session/new", base_params, timeout=20)
            self._ingest_session_response(res, fallback_sid=sid)
            return await self.get_state()
        except BaseException:
            await self.close()
            raise

    async def _resume_or_load(self, sid: str, base_params: dict) -> dict:
        params = {"sessionId": sid, **base_params}
        try:
            return await self.rpc("session/resume", params, timeout=20)
        except Refused:
            self._loading_history = True
            try:
                return await self.rpc("session/load", params, timeout=25)
            finally:
                self._loading_history = False

    def _ingest_session_response(self, res: dict, *, fallback_sid: str = ""):
        if not isinstance(res, dict):
            raise Refused("Agy 返回了无效的会话响应。")
        sid = res.get("sessionId") or fallback_sid
        if not isinstance(sid, str) or not sid:
            raise Refused("Agy 未返回有效的 sessionId。")
        self.session_id = sid
        if isinstance(res.get("title"), str) and res["title"]:
            self.session_name = res["title"]
        models_info = res.get("models")
        if isinstance(models_info, dict):
            cur = models_info.get("currentModelId")
            if isinstance(cur, str) and cur:
                self.model = cur
            avail = models_info.get("availableModels")
            if isinstance(avail, list):
                self._models = [m for m in avail if isinstance(m, dict)]
        opts = res.get("configOptions")
        if isinstance(opts, list):
            self._ingest_config_options(opts)
        self._maybe_ingest_quota(res)

    def _ingest_config_options(self, opts: list):
        self._config_options = [o for o in opts if isinstance(o, dict)]
        for opt in self._config_options:
            cid = str(opt.get("configId") or opt.get("id") or "")
            cat = str(opt.get("category") or "").lower()
            cur = opt.get("currentValue")
            if cat == "model" or cid == "model":
                self._model_config_id = cid
                if isinstance(cur, str) and cur:
                    self.model = cur
                if not self._models and isinstance(opt.get("options"), list):
                    self._models = [
                        {
                            "modelId": str(o.get("value") or ""),
                            "name": str(o.get("name") or o.get("value") or ""),
                        }
                        for o in opt["options"]
                        if isinstance(o, dict) and o.get("value")
                    ]
            elif cat in ("thought_level", "reasoning_effort", "effort") or cid in (
                "effort",
                "thought_level",
                "reasoning_effort",
                "thinking_level",
            ):
                self._thinking_config_id = cid
                if isinstance(cur, str) and cur:
                    self.thinking_level = cur

    async def _send(self, payload: dict):
        if self.dead or not self.proc or not self.proc.stdin:
            raise Refused("Agy 未连接。")
        self.proc.stdin.write(
            json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
        )
        await self.proc.stdin.drain()

    async def rpc(self, method: str, params=None, *, timeout=20):
        req_id = self._next_id
        self._next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[req_id] = fut
        body: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        try:
            await self._send(body)
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            raise Refused(f"Agy 请求 {method} 超时；请核实状态，不自动重试。") from None
        finally:
            self.pending.pop(req_id, None)

    async def _reply_server_request(self, req_id, method: str, params: dict):
        if method == "session/request_permission":
            options = params.get("options") if isinstance(params.get("options"), list) else []
            chosen = ""
            if self._skip_permissions and options:
                for preferred in ("allow_always", "allow_once", "allow"):
                    for opt in options:
                        if isinstance(opt, dict) and (
                            opt.get("kind") == preferred
                            or preferred in str(opt.get("optionId") or "").lower()
                        ):
                            chosen = str(opt.get("optionId") or "")
                            break
                    if chosen:
                        break
                if not chosen and isinstance(options[0], dict):
                    chosen = str(options[0].get("optionId") or "")
            if chosen:
                result = {"outcome": {"outcome": "selected", "optionId": chosen}}
            else:
                result = {"outcome": {"outcome": "cancelled"}}
            await self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
            return
        await self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported method: {method}"},
            }
        )

    def _enqueue(self, event: dict, *, drop_if_full: bool = False):
        if drop_if_full and self.events.qsize() >= 128:
            return
        if self.events.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.events.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self.events.put_nowait(event)

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    log.debug("忽略非 JSON Agy 输出行")
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" in msg:
                    with contextlib.suppress(Refused, OSError):
                        await self._reply_server_request(
                            msg["id"], msg["method"], msg.get("params") or {}
                        )
                    continue
                if "id" in msg:
                    fut = self.pending.get(msg["id"])
                    if fut and not fut.done():
                        if "error" in msg and msg["error"] is not None:
                            err = msg["error"]
                            text = (
                                err.get("message")
                                if isinstance(err, dict)
                                else str(err)
                            )
                            fut.set_exception(
                                Refused("Agy：" + brief(text or "请求被拒绝", 180))
                            )
                        else:
                            fut.set_result(msg.get("result") or {})
                    continue
                method = msg.get("method")
                params = msg.get("params") or {}
                if isinstance(method, str) and isinstance(params, dict):
                    self._handle_notification(method, params)
        except (OSError, AttributeError):
            pass
        finally:
            self.dead = True
            if self.proc and self.proc.returncode is None and self.proc.stdin and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(Refused("Agy ACP 已断开；未确认的操作不会重试。"))
            self._enqueue({"type": "disconnected"})

    def _handle_notification(self, method: str, params: dict):
        if params.get("sessionId") and self.session_id and params["sessionId"] != self.session_id:
            return
        if method != "session/update":
            return
        upd = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = upd.get("sessionUpdate") or upd.get("type")
        if self._loading_history:
            # 恢复历史重放时仅更新最新文本和配置，不推实时运行事件
            if kind == "agent_message_chunk":
                txt = _extract_chunk_text(upd.get("content"))
                if txt:
                    if self._history_messages and self._history_messages[-1]["role"] == "assistant":
                        self._history_messages[-1]["content"][0]["text"] += txt
                    else:
                        self._history_messages.append(
                            {"role": "assistant", "content": [{"type": "text", "text": txt}]}
                        )
            elif kind == "user_message_chunk":
                txt = _extract_chunk_text(upd.get("content"))
                if txt:
                    self._history_messages.append(
                        {"role": "user", "content": [{"type": "text", "text": txt}]}
                    )
            return

        if kind == "agent_thought_chunk":
            txt = _extract_chunk_text(upd.get("content"))
            if txt:
                if not self._turn_thought_started:
                    self._turn_thought_started = True
                    self._enqueue({"type": "thinking_started"}, drop_if_full=True)
                visible = self._summary_filter.accept_delta("thought:0", txt)
                if visible:
                    self._enqueue(
                        {"type": "public_summary", "text": brief(visible, 800)},
                        drop_if_full=True,
                    )
            return

        if kind == "agent_message_chunk":
            txt = _extract_chunk_text(upd.get("content"))
            if txt:
                self._turn_text.append(txt)
                self._enqueue({"type": "preview", "text": txt[:3000]}, drop_if_full=True)
            return

        if kind == "tool_call":
            cid = str(upd.get("toolCallId") or "")
            raw_kind = str(upd.get("kind") or "").lower()
            tname = _KIND_MAP.get(raw_kind, raw_kind or "tool")
            raw_in = upd.get("rawInput") if isinstance(upd.get("rawInput"), dict) else {}
            if not raw_in and isinstance(upd.get("title"), str) and upd["title"]:
                raw_in = {"command": upd["title"]} if tname == "bash" else {"path": upd["title"]}
            self._tool_meta[cid] = {
                "name": tname,
                "args": raw_in,
                "readonly": raw_kind in _READONLY_KINDS,
            }
            self._tool_started_ms[cid] = time.monotonic() * 1000.0
            self._enqueue(
                {
                    "type": "tool_execution_start",
                    "toolName": tname,
                    "toolCallId": cid,
                    "args": raw_in,
                    "readonly": raw_kind in _READONLY_KINDS,
                    "_received": time.monotonic(),
                }
            )
            return

        if kind == "tool_call_update":
            cid = str(upd.get("toolCallId") or "")
            status = str(upd.get("status") or "").lower()
            if status in ("completed", "failed", "cancelled", "error"):
                meta = self._tool_meta.pop(cid, {})
                raw_kind = str(upd.get("kind") or "").lower()
                tname = meta.get("name") or _KIND_MAP.get(raw_kind, raw_kind or "tool")
                args = meta.get("args") or (
                    upd.get("rawInput") if isinstance(upd.get("rawInput"), dict) else {}
                )
                started = self._tool_started_ms.pop(cid, None)
                dur_ms = int(max(0.0, time.monotonic() * 1000.0 - started)) if started else None
                self._enqueue(
                    {
                        "type": "tool_execution_end",
                        "toolName": tname,
                        "toolCallId": cid,
                        "args": args,
                        "isError": status in ("failed", "cancelled", "error"),
                        "durationMs": dur_ms,
                        "readonly": meta.get("readonly", raw_kind in _READONLY_KINDS),
                        "_received": time.monotonic(),
                    }
                )
            return

        if kind == "usage_update":
            used = upd.get("used")
            size = upd.get("size")
            payload = {}
            if type(used) is int and type(size) is int and size > 0:
                self.context_window = size
                payload["contextUsage"] = {
                    "tokens": used,
                    "contextWindow": size,
                    "percent": used * 100.0 / size,
                }
            tok = upd.get("usage") if isinstance(upd.get("usage"), dict) else {}
            if tok:
                total_tok = {
                    "input": tok.get("inputTokens", 0),
                    "output": tok.get("outputTokens", 0),
                    "cacheRead": tok.get("cachedReadTokens", 0),
                    "cacheWrite": tok.get("cachedWriteTokens", 0),
                    "totalTokens": tok.get("totalTokens")
                    or (tok.get("inputTokens", 0) + tok.get("outputTokens", 0)),
                }
                payload["total"] = total_tok
                self._last_stats = {"tokens": {**total_tok, "total": total_tok["totalTokens"]}}
            if payload:
                self._enqueue({"type": "usage_updated", **payload})
            if self._maybe_ingest_quota(upd):
                self._enqueue({"type": "quota_updated"}, drop_if_full=True)
            return

        if kind == "session_info_update":
            if isinstance(upd.get("title"), str):
                self.session_name = upd["title"]
                self._enqueue({"type": "session_info_changed", "name": upd["title"]})
            return

        if kind == "config_option_update" and isinstance(upd.get("configOptions"), list):
            self._ingest_config_options(upd["configOptions"])

    async def get_state(self):
        return {
            "sessionId": self.session_id,
            "sessionFile": self.session_file,
            "sessionName": self.session_name,
            "model": {
                "provider": "",
                "id": self.model,
                **({"contextWindow": self.context_window} if self.context_window else {}),
            },
            "thinkingLevel": self.thinking_level or "default",
            "autoCompactionEnabled": None,
            "messageCount": self.message_count,
            "backend": "agy",
        }

    async def get_stats(self):
        stats = dict(self._last_stats)
        stats.setdefault("tokens", {})
        stats["totalMessages"] = self.message_count
        if (
            isinstance(self._last_stats.get("contextUsage"), dict)
            and "contextUsage" not in stats
        ):
            stats["contextUsage"] = self._last_stats["contextUsage"]
        return stats

    def _maybe_ingest_quota(self, container: dict) -> bool:
        """兼容解析 Agy 在 _meta 或响应体中可能附带的 5h / 周额度信息。"""
        if not isinstance(container, dict):
            return False
        meta = container.get("_meta") if isinstance(container.get("_meta"), dict) else {}
        agy_meta = meta.get("antigravity") if isinstance(meta.get("antigravity"), dict) else {}
        raw = (
            container.get("quota")
            or container.get("rateLimits")
            or agy_meta.get("quota")
            or agy_meta.get("rateLimits")
        )
        if not isinstance(raw, dict):
            return False
        windows = []
        for key, label, short, default_mins in (
            ("primary", "5h 额度", "5h", 300),
            ("fiveHour", "5h 额度", "5h", 300),
            ("secondary", "周额度", "周", 10080),
            ("weekly", "周额度", "周", 10080),
        ):
            w = raw.get(key)
            if not isinstance(w, dict):
                continue
            rem = w.get("remainingPercent")
            used = w.get("usedPercent")
            if type(rem) is int:
                rem_val = max(0, min(100, rem))
                used_val = 100 - rem_val
            elif type(used) is int:
                used_val = max(0, min(100, used))
                rem_val = 100 - used_val
            else:
                continue
            mins = w.get("windowDurationMins")
            windows.append(
                {
                    "label": label,
                    "short_label": short,
                    "usedPercent": used_val,
                    "remainingPercent": rem_val,
                    "resetsAt": w.get("resetsAt") if type(w.get("resetsAt")) is int else None,
                    "durationMins": mins if type(mins) is int else default_mins,
                }
            )
        if not windows:
            return False
        self._raw_quota = {
            "planType": str(raw.get("planType") or agy_meta.get("tier") or ""),
            "ordinaryAllowed": raw.get("ordinaryUsageAllowed"),
            "windows": windows,
            "credits": raw.get("credits") if isinstance(raw.get("credits"), dict) else None,
            "error": "",
        }
        return True

    async def get_account_quota(self, *, refresh: bool = True):
        del refresh
        if self._raw_quota is not None:
            return self._raw_quota
        return {
            "windows": [],
            "credits": None,
            "error": "Agy ACP 协议暂未上报账户 5h / 周余额（交互终端可用 /usage 查看）。",
        }

    async def get_available_models(self):
        models = {
            ("", str(m.get("modelId") or ""))
            for m in self._models
            if m.get("modelId")
        }
        if self.model:
            models.add(("", self.model))
        return sorted(models)

    async def get_available_thinking_levels(self):
        if self._thinking_config_id:
            for opt in self._config_options:
                cid = str(opt.get("configId") or opt.get("id") or "")
                if cid == self._thinking_config_id and isinstance(opt.get("options"), list):
                    vals = [
                        str(o.get("value"))
                        for o in opt["options"]
                        if isinstance(o, dict) and o.get("value")
                    ]
                    if vals:
                        return vals
        return ["off"]

    async def set_model(self, provider, model_id):
        del provider
        if self._model_config_id:
            res = await self.rpc(
                "session/set_config_option",
                {
                    "sessionId": self.session_id,
                    "configId": self._model_config_id,
                    "value": model_id,
                },
            )
            if isinstance(res, dict) and isinstance(res.get("configOptions"), list):
                self._ingest_config_options(res["configOptions"])
        else:
            await self.rpc(
                "session/set_model",
                {"sessionId": self.session_id, "modelId": model_id},
            )
        self.model = model_id
        return await self.get_state()

    async def set_thinking_level(self, level):
        if not self._thinking_config_id:
            raise Refused("当前 Agy 会话未提供可调推理档位。")
        res = await self.rpc(
            "session/set_config_option",
            {
                "sessionId": self.session_id,
                "configId": self._thinking_config_id,
                "value": level,
            },
        )
        if isinstance(res, dict) and isinstance(res.get("configOptions"), list):
            self._ingest_config_options(res["configOptions"])
        self.thinking_level = level
        return await self.get_state()

    async def set_auto_compaction(self, enabled: bool):
        del enabled
        raise Refused("Agy 不支持手动开关自动压缩。")

    async def set_session_name(self, name: str):
        self.session_name = name

    async def start_turn(self, text: str):
        self._turn_text = []
        self._turn_thought_started = False
        self._turn_aborted = False
        self._tool_meta.clear()
        self._tool_started_ms.clear()
        self._summary_filter.reset()
        self.message_count += 1
        self._history_messages.append({"role": "user", "content": [{"type": "text", "text": text}]})
        self._enqueue({"type": "turn_start", "_received": time.monotonic()})
        self._prompt_task = asyncio.create_task(self._run_prompt(text))
        return {"handled": False}

    async def _run_prompt(self, text: str):
        err_msg = ""
        stop_reason = "end_turn"
        try:
            res = await self.rpc(
                "session/prompt",
                {
                    "sessionId": self.session_id,
                    "prompt": [{"type": "text", "text": text}],
                },
                timeout=3600,
            )
            if isinstance(res, dict):
                stop_reason = str(res.get("stopReason") or "end_turn")
                usage = res.get("usage")
                if isinstance(usage, dict):
                    tot = {
                        "input": usage.get("inputTokens", 0),
                        "output": usage.get("outputTokens", 0),
                        "cacheRead": usage.get("cachedReadTokens", 0),
                        "cacheWrite": usage.get("cachedWriteTokens", 0),
                        "totalTokens": usage.get("totalTokens")
                        or (usage.get("inputTokens", 0) + usage.get("outputTokens", 0)),
                    }
                    self._last_stats["tokens"] = {**tot, "total": tot["totalTokens"]}
                    self._enqueue({"type": "usage_updated", "total": tot})
        except asyncio.CancelledError:
            return
        except (Refused, OSError) as exc:
            err_msg = str(exc)
        finally:
            self._prompt_task = None

        final_text = "".join(self._turn_text).strip()
        if final_text:
            self.message_count += 1
            msg_obj = {
                "role": "assistant",
                "provider": "",
                "model": self.model,
                "content": [{"type": "text", "text": final_text}],
            }
            self._history_messages.append(msg_obj)
            self._enqueue(
                {
                    "type": "message_end",
                    "message": msg_obj,
                    "_received": time.monotonic(),
                }
            )
        elif err_msg:
            self._enqueue(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "error",
                        "errorMessage": brief(err_msg, 200),
                        "content": [],
                    },
                    "_received": time.monotonic(),
                }
            )
        aborted = self._turn_aborted or stop_reason == "cancelled"
        self._summary_filter.reset()
        self._enqueue(
            {
                "type": "agent_settled",
                "aborted": aborted,
                "_received": time.monotonic(),
            }
        )

    async def steer(self, text: str):
        del text
        raise Refused("Agy 当前不支持运行中插话，请等待本轮结束或发送排队消息。")

    async def abort(self):
        self._turn_aborted = True
        if self.session_id and not self.dead:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self.session_id},
                }
            )

    async def compact(self, instructions: str = "", *, timeout: int = 180):
        del instructions, timeout
        raise Refused("Agy 暂不支持手动触发上下文压缩。")

    async def get_messages(self):
        return list(self._history_messages)

    async def handle_ui_request(self, event: dict):
        del event

    async def close(self) -> bool:
        if not self.proc:
            return False
        if self._prompt_task and not self._prompt_task.done():
            self._prompt_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._prompt_task
        if not self.dead and self.session_id:
            with contextlib.suppress(Refused, OSError, TimeoutError):
                await self.rpc(
                    "session/close", {"sessionId": self.session_id}, timeout=2
                )
        forced = False
        if self.proc.stdin and not self.proc.stdin.is_closing():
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


def _parse_iso_ts(raw) -> float:
    if type(raw) in (int, float):
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        from datetime import datetime

        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    return 0.0


async def list_agy_sessions(cfg, projects, query: str = "") -> list[dict]:
    """通过短连接 `agy acp --stdio` 的 `session/list` 拉取与项目匹配的历史会话。"""
    proj_by_root = {p.root.resolve(): p for p in projects}
    if not proj_by_root:
        return []
    env = {k: v for k, v in os.environ.items() if k != "TELEGRAM_BOT_TOKEN"}
    argv = [cfg.agy, "acp", "--stdio"]
    if cfg.agy_skip_permissions:
        argv.append("--dangerously-skip-permissions")
    if (
        cfg.agy_home
        and cfg.agy_home.parent.name == ".gemini"
        and cfg.agy_home.name != "antigravity-cli"
    ):
        argv.extend(["--app-data-dir", cfg.agy_home.name])
    argv.extend(cfg.agy_extra_args)

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=next(iter(proj_by_root)),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=4 * 1024 * 1024,
        )
    except OSError:
        return []

    req_id = 1

    async def call_acp(method: str, params: dict, timeout: float = 6.0):
        nonlocal req_id
        rid = req_id
        req_id += 1
        proc.stdin.write(
            json.dumps(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )
        await proc.stdin.drain()
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError
            line = await asyncio.wait_for(proc.stdout.readline(), rem)
            if not line:
                return {}
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("id") == rid:
                if obj.get("error"):
                    return {}
                return obj.get("result") or {}

    results: list[dict] = []
    try:
        await call_acp(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "pi-telegram-remote", "version": "0.1.0"},
            },
        )
        seen: set[str] = set()
        for root, proj in proj_by_root.items():
            res = await call_acp("session/list", {"cwd": str(root)})
            items = res.get("sessions") if isinstance(res, dict) else []
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("sessionId") or "")
                icwd = str(item.get("cwd") or "")
                if not sid or sid in seen:
                    continue
                if icwd and Path(icwd).resolve() != root:
                    continue
                title = brief(item.get("title") or "未命名会话", 90)
                if query and query.casefold() not in title.casefold():
                    continue
                seen.add(sid)
                updated_raw = item.get("updatedAt") or ""
                results.append(
                    {
                        "project": proj,
                        "sid": sid,
                        "title": title,
                        "modified": _parse_iso_ts(updated_raw),
                        "updated_raw": str(updated_raw),
                    }
                )
    except (OSError, TimeoutError, ValueError):
        pass
    finally:
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
        with contextlib.suppress(ProcessLookupError, TimeoutError):
            proc.terminate()
            await asyncio.wait_for(proc.wait(), 1.5)
    return results

