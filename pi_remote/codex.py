"""Codex app-server JSON-RPC 2.0 客户端与 Backend 适配层。"""

import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path

from .backend import CODEX_CAPABILITIES
from .config import Refused
from .text import PublicSummaryFilter, brief, tool_desc, tool_label, tool_short_label, tool_target

log = logging.getLogger(__name__)

CODEX_REQUIRED_SUBCMD = "app-server"


class Codex:
    """管理 `codex app-server --stdio` 子进程并将 JSON-RPC 2.0 协议适配为桥接标准事件。"""

    capabilities = CODEX_CAPABILITIES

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
        self.thread_id = ""
        self.session_file = ""
        self.thread_name = ""
        self.model = ""
        self.model_provider = ""
        self.reasoning_effort = ""
        self.approval_policy = "never"
        self.sandbox = "danger-full-access"
        self.context_window: int | None = None
        self.message_count = 0

        self.models_cache: dict[str, dict] = {}
        self.active_turn_id = ""
        self._turn_aborted = False
        self._turn_error = ""
        self._item_meta: dict[str, dict] = {}
        self._item_started_ms: dict[str, int] = {}
        self._compact_future: asyncio.Future | None = None
        self._token_total: dict = {}
        self._token_last: dict = {}
        self._rate_limits_resp: dict = {}
        self._rate_limits_error: str = ""

    async def start(self, config, project, sid, file, lease):
        env = {k: v for k, v in os.environ.items() if k != "TELEGRAM_BOT_TOKEN"}
        env["CODEX_HOME"] = str(config.codex_home)
        argv = [
            config.codex,
            "app-server",
            "--stdio",
            *config.codex_extra_args,
        ]
        self.project_root = project.root
        self.approval_policy = config.codex_approval_policy
        self.sandbox = config.codex_sandbox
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
            initialized = await self.rpc(
                "initialize",
                {
                    "clientInfo": {
                        # Codex's non-originating backend handshake preserves its
                        # native originator/User-Agent without adding a suffix.
                        # Both name and version are required by the protocol.
                        "name": "codex-backend",
                        "version": "",
                    },
                    "capabilities": {"experimentalApi": True},
                },
                timeout=15,
            )
            if "codex-backend" in str(initialized.get("userAgent") or ""):
                raise Refused("当前 Codex 不支持保留原生客户端标识的握手，请升级 Codex。")
            await self._send({"jsonrpc": "2.0", "method": "initialized"})
            await self._refresh_models()

            if file or (sid and self._looks_like_existing_thread(sid, file)):
                params = {
                    "threadId": sid,
                    "cwd": str(project.root),
                    "approvalPolicy": self.approval_policy,
                    "sandbox": self.sandbox,
                }
                if file:
                    params["path"] = str(file)
                res = await self.rpc("thread/resume", params, timeout=20)
            else:
                res = await self.rpc(
                    "thread/start",
                    {
                        "cwd": str(project.root),
                        "approvalPolicy": self.approval_policy,
                        "sandbox": self.sandbox,
                    },
                    timeout=20,
                )
            self._ingest_thread_response(res, project.root)
            with contextlib.suppress(Refused, OSError):
                await self._refresh_rate_limits()
            return await self.get_state()
        except BaseException:
            await self.close()
            raise

    @staticmethod
    def _looks_like_existing_thread(sid: str, file) -> bool:
        return bool(file)

    def _ingest_thread_response(self, res: dict, expected_root: Path):
        if not isinstance(res, dict):
            raise Refused("Codex 返回了无效的会话响应。")
        thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
        tid = thread.get("id")
        cwd = thread.get("cwd") or res.get("cwd")
        if not isinstance(tid, str) or not tid:
            raise Refused("Codex 未返回有效的 threadId。")
        if isinstance(cwd, str) and cwd:
            if Path(cwd).resolve() != expected_root.resolve():
                raise Refused("Codex 返回了不同的工作目录，已停止接手。")
        self.thread_id = tid
        self.session_file = str(thread.get("path") or "")
        self.thread_name = str(thread.get("name") or "")
        self.model = str(res.get("model") or thread.get("model") or self.model or "")
        self.model_provider = str(
            res.get("modelProvider") or thread.get("modelProvider") or ""
        )
        self.reasoning_effort = str(
            res.get("reasoningEffort") or thread.get("reasoningEffort") or ""
        )
        turns = thread.get("turns")
        if isinstance(turns, list):
            self.message_count = sum(
                len(t.get("items") or [])
                for t in turns
                if isinstance(t, dict) and isinstance(t.get("items"), list)
            )

    async def _send(self, payload: dict):
        if self.dead or not self.proc or not self.proc.stdin:
            raise Refused("Codex 未连接。")
        self.proc.stdin.write(
            json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
        )
        await self.proc.stdin.drain()

    async def rpc(self, method: str, params=None, *, timeout=15):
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
            raise Refused(f"Codex 请求 {method} 超时；请核实状态，不自动重试。") from None
        finally:
            self.pending.pop(req_id, None)

    async def _reply_server_request(self, req_id, method: str, params: dict):
        """处理 Codex app-server 主动发来的审批/用户输入请求，避免无终端阻塞。"""
        if method in (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        ):
            result = {"decision": "decline"}
        elif method in ("execCommandApproval", "applyPatchApproval"):
            result = {"decision": "abort"}
        elif method == "item/permissions/requestApproval":
            result = {"permissions": {}}
        elif method == "item/tool/requestUserInput":
            result = {"answers": {}}
        else:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unsupported method: {method}"},
                }
            )
            return
        await self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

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
                    log.debug("忽略非 JSON Codex 输出行")
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" in msg:
                    # ServerRequest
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
                                Refused("Codex：" + brief(text or "请求被拒绝", 180))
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
                    fut.set_exception(Refused("Codex app-server 已断开；未确认的操作不会重试。"))
            if self._compact_future and not self._compact_future.done():
                self._compact_future.set_exception(Refused("Codex app-server 已断开。"))
            self._enqueue({"type": "disconnected"})

    def _handle_notification(self, method: str, params: dict):
        if params.get("threadId") and self.thread_id and params["threadId"] != self.thread_id:
            return
        if method == "thread/started":
            thread = params.get("thread")
            if isinstance(thread, dict):
                if thread.get("path"):
                    self.session_file = str(thread["path"])
                if isinstance(thread.get("name"), str) and thread["name"]:
                    self.thread_name = thread["name"]
            return
        if method == "thread/name/updated":
            name = params.get("threadName")
            if isinstance(name, str):
                self.thread_name = name
                self._enqueue({"type": "session_info_changed", "name": name})
            return
        if method == "thread/tokenUsage/updated":
            tu = params.get("tokenUsage")
            if isinstance(tu, dict):
                self._ingest_token_usage(tu)
            return
        if method == "account/rateLimits/updated":
            rl = params.get("rateLimits")
            if isinstance(rl, dict):
                self._merge_rate_limits_update(rl)
                self._enqueue({"type": "quota_updated"}, drop_if_full=True)
            return
        if method == "turn/started":
            turn = params.get("turn") or {}
            tid = turn.get("id")
            if isinstance(tid, str) and tid:
                self.active_turn_id = tid
            self._turn_aborted = False
            self._turn_error = ""
            self._summary_filter.reset()
            self._enqueue({"type": "turn_start", "_received": time.monotonic()})
            return
        if method == "item/started":
            self._on_item_started(params)
            return
        if method == "item/completed":
            self._on_item_completed(params)
            return
        if method == "item/reasoning/summaryTextDelta":
            delta = params.get("delta")
            key = f"{params.get('itemId', '')}:{params.get('summaryIndex', 0)}"
            if isinstance(delta, str):
                visible = self._summary_filter.accept_delta(key, delta)
                if visible:
                    self._enqueue(
                        {"type": "public_summary", "text": brief(visible, 800)},
                        drop_if_full=True,
                    )
            return
        if method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str) and delta:
                self._enqueue(
                    {"type": "preview", "text": delta[:3000]}, drop_if_full=True
                )
            return
        if method == "error":
            err = params.get("error") or {}
            msg_text = brief(err.get("message") or "Codex 执行错误", 200)
            if params.get("willRetry"):
                self._enqueue(
                    {
                        "type": "auto_retry_start",
                        "_received": time.monotonic(),
                    }
                )
            else:
                self._turn_error = msg_text
            return
        if method == "thread/compacted":
            if self._compact_future and not self._compact_future.done():
                self._compact_future.set_result({})
            self._enqueue(
                {"type": "compaction_end", "reason": "manual", "_received": time.monotonic()}
            )
            return
        if method == "turn/completed":
            turn = params.get("turn") or {}
            status = turn.get("status")
            err = turn.get("error")
            if isinstance(err, dict) and err.get("message"):
                self._turn_error = brief(err["message"], 200)
            if status == "failed" and self._turn_error:
                self._enqueue(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "stopReason": "error",
                            "errorMessage": self._turn_error,
                            "content": [],
                        },
                        "_received": time.monotonic(),
                    }
                )
            aborted = self._turn_aborted or status == "interrupted"
            self.active_turn_id = ""
            self._summary_filter.reset()
            self._enqueue(
                {
                    "type": "agent_settled",
                    "aborted": aborted,
                    "_received": time.monotonic(),
                }
            )

    def _ingest_token_usage(self, tu: dict):
        total = tu.get("total")
        last = tu.get("last")
        window = tu.get("modelContextWindow")
        if isinstance(total, dict):
            self._token_total = dict(total)
        if isinstance(last, dict):
            self._token_last = dict(last)
        if type(window) is int and window > 0:
            self.context_window = window
        usage_payload = {}
        if isinstance(last, dict):
            last_total = last.get("totalTokens")
            if type(last_total) is int and type(window) is int and window > 0:
                usage_payload["contextUsage"] = {
                    "tokens": last_total,
                    "contextWindow": window,
                    "percent": last_total * 100.0 / window,
                }
        if isinstance(total, dict):
            usage_payload["total"] = {
                "input": total.get("inputTokens", 0),
                "output": total.get("outputTokens", 0),
                "cacheRead": total.get("cachedInputTokens", 0),
                "cacheWrite": total.get("cacheWriteInputTokens", 0),
                "totalTokens": total.get("totalTokens", 0),
            }
        if usage_payload:
            self._enqueue({"type": "usage_updated", **usage_payload})

    @staticmethod
    def _extract_tool_args(item: dict) -> tuple[str, dict]:
        itype = item.get("type") or ""
        if itype == "commandExecution":
            return "commandExecution", {"command": item.get("command") or ""}
        if itype == "fileChange":
            return "fileChange", {"changes": item.get("changes") or []}
        if itype == "mcpToolCall":
            srv = item.get("server") or ""
            tool = item.get("tool") or ""
            name = f"mcp:{srv}/{tool}".strip("/") if srv else (tool or "mcpToolCall")
            args = item.get("arguments")
            return name, args if isinstance(args, dict) else {}
        if itype == "dynamicToolCall":
            name = item.get("tool") or "dynamicToolCall"
            args = item.get("arguments")
            return name, args if isinstance(args, dict) else {}
        if itype == "webSearch":
            return "webSearch", {"query": item.get("query") or ""}
        if itype == "imageView":
            return "imageView", {"path": item.get("path") or ""}
        if itype == "imageGeneration":
            return "imageGeneration", {"prompt": item.get("revisedPrompt") or item.get("savedPath") or ""}
        if itype == "collabAgentToolCall":
            return "collabAgentToolCall", {"prompt": item.get("prompt") or item.get("tool") or ""}
        return itype, item

    def _on_item_started(self, params: dict):
        item = params.get("item")
        if not isinstance(item, dict):
            return
        itype = item.get("type")
        iid = item.get("id") or ""
        if itype == "reasoning":
            self._enqueue({"type": "thinking_started"}, drop_if_full=True)
            return
        if itype == "contextCompaction":
            self._enqueue(
                {"type": "compaction_start", "reason": "manual", "_received": time.monotonic()}
            )
            return
        if itype in (
            "commandExecution",
            "fileChange",
            "mcpToolCall",
            "dynamicToolCall",
            "webSearch",
            "imageView",
            "imageGeneration",
            "collabAgentToolCall",
        ):
            name, args = self._extract_tool_args(item)
            self._item_meta[iid] = {"name": name, "args": args}
            if type(params.get("startedAtMs")) is int:
                self._item_started_ms[iid] = params["startedAtMs"]
            self._enqueue(
                {
                    "type": "tool_execution_start",
                    "toolName": name,
                    "toolCallId": iid,
                    "args": args,
                    "readonly": bool(item.get("readOnlyHint")) or itype in ("webSearch", "imageView"),
                    "_received": time.monotonic(),
                }
            )

    def _on_item_completed(self, params: dict):
        item = params.get("item")
        if not isinstance(item, dict):
            return
        itype = item.get("type")
        iid = item.get("id") or ""
        if itype == "reasoning":
            summary = item.get("summary")
            if isinstance(summary, list):
                text = " ".join(str(x) for x in summary if isinstance(x, str)).strip()
                if text:
                    visible = self._summary_filter.accept_done(f"{iid}:0", text)
                    if visible:
                        self._enqueue(
                            {"type": "public_summary", "text": brief(visible, 800)},
                            drop_if_full=True,
                        )
            return
        if itype == "contextCompaction":
            if self._compact_future and not self._compact_future.done():
                self._compact_future.set_result({})
            self._enqueue(
                {"type": "compaction_end", "reason": "manual", "_received": time.monotonic()}
            )
            return
        if itype == "agentMessage":
            self.message_count += 1
            text = item.get("text")
            if not isinstance(text, str) or not text:
                return
            phase = item.get("phase")
            block = {"type": "text", "text": text}
            if isinstance(phase, str) and phase:
                block["phase"] = phase
            self._enqueue(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "provider": "",
                        "model": self.model,
                        "content": [block],
                    },
                    "_received": time.monotonic(),
                }
            )
            return
        if itype in (
            "commandExecution",
            "fileChange",
            "mcpToolCall",
            "dynamicToolCall",
            "webSearch",
            "imageView",
            "imageGeneration",
            "collabAgentToolCall",
        ):
            meta = self._item_meta.pop(iid, None)
            name, args = self._extract_tool_args(item)
            if meta:
                name = meta["name"]
                if not args:
                    args = meta["args"]
            dur_ms = item.get("durationMs")
            if dur_ms is None and type(params.get("completedAtMs")) is int and iid in self._item_started_ms:
                dur_ms = max(0, params["completedAtMs"] - self._item_started_ms.pop(iid))
            else:
                self._item_started_ms.pop(iid, None)
            status = item.get("status")
            is_err = status in ("failed", "declined") or bool(item.get("error")) or item.get("success") is False
            if itype == "commandExecution" and type(item.get("exitCode")) is int and item["exitCode"] != 0:
                is_err = True
            self._enqueue(
                {
                    "type": "tool_execution_end",
                    "toolName": name,
                    "toolCallId": iid,
                    "args": args,
                    "isError": is_err,
                    "durationMs": dur_ms,
                    "readonly": bool(item.get("readOnlyHint")) or itype in ("webSearch", "imageView"),
                    "_received": time.monotonic(),
                }
            )

    async def _refresh_models(self):
        cursor = None
        cache = {}
        while True:
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            res = await self.rpc("model/list", params, timeout=12)
            data = res.get("data") if isinstance(res, dict) else []
            for m in data if isinstance(data, list) else []:
                if not isinstance(m, dict) or m.get("hidden"):
                    continue
                mid = m.get("model") or m.get("id")
                if isinstance(mid, str) and mid:
                    cache[mid] = m
                    if not self.model and m.get("isDefault"):
                        self.model = mid
                        if not self.reasoning_effort:
                            self.reasoning_effort = str(m.get("defaultReasoningEffort") or "")
            cursor = res.get("nextCursor") if isinstance(res, dict) else None
            if not cursor:
                break
        self.models_cache = cache

    @staticmethod
    def _merge_snapshot(base: dict, patch: dict) -> dict:
        merged = dict(base)
        for k, v in patch.items():
            if v is not None:
                merged[k] = v
        return merged

    def _merge_rate_limits_update(self, rl: dict):
        self._rate_limits_error = ""
        resp = dict(self._rate_limits_resp) if isinstance(self._rate_limits_resp, dict) else {}
        cur = resp.get("rateLimits") if isinstance(resp.get("rateLimits"), dict) else {}
        resp["rateLimits"] = self._merge_snapshot(cur, rl)
        by_id = resp.get("rateLimitsByLimitId")
        lid = rl.get("limitId")
        if isinstance(by_id, dict) and isinstance(lid, str) and lid:
            updated_map = dict(by_id)
            prev_bucket = updated_map.get(lid) if isinstance(updated_map.get(lid), dict) else {}
            updated_map[lid] = self._merge_snapshot(prev_bucket, rl)
            resp["rateLimitsByLimitId"] = updated_map
        self._rate_limits_resp = resp

    async def _refresh_rate_limits(self):
        try:
            res = await self.rpc("account/rateLimits/read", timeout=8)
            if isinstance(res, dict):
                self._rate_limits_resp = res
                self._rate_limits_error = ""
        except Refused as exc:
            self._rate_limits_error = str(exc)
            raise

    @staticmethod
    def _format_window(win: dict, fallback_label: str, fallback_short: str) -> dict | None:
        if not isinstance(win, dict):
            return None
        used = win.get("usedPercent")
        if type(used) is not int:
            return None
        used_clamped = max(0, min(100, used))
        rem = 100 - used_clamped
        mins = win.get("windowDurationMins")
        label, short = fallback_label, fallback_short
        if type(mins) is int and mins > 0:
            if mins < 60:
                label, short = f"{mins}m 额度", f"{mins}m"
            elif mins <= 24 * 60 and mins % 60 == 0 and mins < 1440:
                h = mins // 60
                label, short = f"{h}h 额度", f"{h}h"
            elif mins >= 10080 and mins % 10080 == 0:
                w = mins // 10080
                label = "周额度" if w == 1 else f"{w}周额度"
                short = "周" if w == 1 else f"{w}周"
            elif mins >= 1440 and mins % 1440 == 0:
                d = mins // 1440
                label, short = f"{d}天额度", f"{d}天"
            else:
                h = round(mins / 60)
                label, short = f"{h}h 额度", f"{h}h"
        resets_at = win.get("resetsAt")
        return {
            "label": label,
            "short_label": short,
            "usedPercent": used_clamped,
            "remainingPercent": rem,
            "resetsAt": resets_at if type(resets_at) is int else None,
            "durationMins": mins if type(mins) is int else None,
        }

    async def get_account_quota(self, *, refresh: bool = True):
        if refresh and not self.dead:
            with contextlib.suppress(Refused, OSError):
                await self._refresh_rate_limits()
        resp = self._rate_limits_resp
        if not isinstance(resp, dict) or not resp:
            if self._rate_limits_error:
                low = self._rate_limits_error.lower()
                msg = (
                    "仅 ChatGPT 账号登录支持读取额度；当前未登录或使用 API Key。"
                    if "authentication required" in low
                    else self._rate_limits_error
                )
                return {"windows": [], "credits": None, "error": msg}
            return None
        by_id = resp.get("rateLimitsByLimitId")
        snap = (
            by_id.get("codex")
            if isinstance(by_id, dict) and isinstance(by_id.get("codex"), dict)
            else resp.get("rateLimits")
        )
        if not isinstance(snap, dict):
            return None
        windows = []
        p_win = self._format_window(snap.get("primary"), "5h 额度", "5h")
        if p_win:
            windows.append(p_win)
        s_win = self._format_window(snap.get("secondary"), "周额度", "周")
        if s_win:
            windows.append(s_win)
        windows.sort(key=lambda w: w.get("durationMins") or 10**9)
        raw_credits = snap.get("credits")
        credits = None
        if isinstance(raw_credits, dict):
            credits = {
                "hasCredits": bool(raw_credits.get("hasCredits")),
                "unlimited": bool(raw_credits.get("unlimited")),
                "balance": raw_credits.get("balance"),
            }
        return {
            "planType": snap.get("planType") or "",
            "ordinaryAllowed": resp.get("ordinaryUsageAllowed"),
            "windows": windows,
            "credits": credits,
            "error": "",
        }

    async def get_state(self):
        return {
            "sessionId": self.thread_id,
            "sessionFile": self.session_file,
            "sessionName": self.thread_name,
            "model": {
                "provider": "",
                "id": self.model,
                **({"contextWindow": self.context_window} if self.context_window else {}),
            },
            "thinkingLevel": self.reasoning_effort or "default",
            "autoCompactionEnabled": None,
            "messageCount": self.message_count,
            "backend": "codex",
        }

    async def get_stats(self):
        total = self._token_total
        last = self._token_last
        tokens = {}
        if total:
            tokens = {
                "total": total.get("totalTokens"),
                "input": total.get("inputTokens"),
                "output": total.get("outputTokens"),
                "cacheRead": total.get("cachedInputTokens"),
                "cacheWrite": total.get("cacheWriteInputTokens", 0),
                "reasoning": total.get("reasoningOutputTokens", 0),
            }
        stats = {
            "tokens": tokens,
            "totalMessages": self.message_count,
        }
        if last and type(last.get("totalTokens")) is int and type(self.context_window) is int and self.context_window > 0:
            stats["contextUsage"] = {
                "tokens": last["totalTokens"],
                "contextWindow": self.context_window,
                "percent": last["totalTokens"] * 100.0 / self.context_window,
            }
        elif type(self.context_window) is int and self.context_window > 0:
            stats["contextUsage"] = {
                "tokens": None,
                "contextWindow": self.context_window,
                "percent": None,
            }
        return stats

    async def get_available_models(self):
        await self._refresh_models()
        # model/list returns picker order. Keep it across pages and deduplicate by ID.
        return [("", mid) for mid in self.models_cache]

    async def get_available_thinking_levels(self):
        if not self.models_cache:
            with contextlib.suppress(Refused, OSError):
                await self._refresh_models()
        entry = self.models_cache.get(self.model) or {}
        efforts = []
        for opt in entry.get("supportedReasoningEfforts") or []:
            if isinstance(opt, dict) and isinstance(opt.get("reasoningEffort"), str):
                efforts.append(opt["reasoningEffort"])
            elif isinstance(opt, str):
                efforts.append(opt)
        return efforts or ["off"]

    async def set_model(self, provider, model_id):
        del provider
        await self.rpc(
            "thread/settings/update",
            {"threadId": self.thread_id, "model": model_id},
        )
        self.model = model_id
        entry = self.models_cache.get(model_id) or {}
        efforts = await self.get_available_thinking_levels()
        if self.reasoning_effort and self.reasoning_effort not in efforts:
            default_effort = entry.get("defaultReasoningEffort")
            self.reasoning_effort = (
                default_effort
                if isinstance(default_effort, str) and default_effort in efforts
                else (efforts[0] if efforts else "")
            )
        return await self.get_state()

    async def set_thinking_level(self, level):
        await self.rpc(
            "thread/settings/update",
            {"threadId": self.thread_id, "effort": level},
        )
        self.reasoning_effort = level
        return await self.get_state()

    async def set_auto_compaction(self, enabled: bool):
        del enabled
        raise Refused("Codex 由服务端策略控制自动压缩，不支持手动开关。")

    async def set_session_name(self, name: str):
        await self.rpc(
            "thread/name/set",
            {"threadId": self.thread_id, "name": name},
        )
        self.thread_name = name

    async def start_turn(self, text: str):
        params: dict = {
            "threadId": self.thread_id,
            "input": [{"type": "text", "text": text}],
        }
        if self.model:
            params["model"] = self.model
        if self.reasoning_effort and self.reasoning_effort != "off":
            params["effort"] = self.reasoning_effort
        res = await self.rpc("turn/start", params, timeout=20)
        turn = res.get("turn") if isinstance(res, dict) else {}
        if isinstance(turn, dict) and isinstance(turn.get("id"), str):
            self.active_turn_id = turn["id"]
        return {"handled": False}

    async def steer(self, text: str):
        if not self.active_turn_id:
            raise Refused("当前没有正在执行的轮次，请等待完成或直接发送排队消息。")
        await self.rpc(
            "turn/steer",
            {
                "threadId": self.thread_id,
                "expectedTurnId": self.active_turn_id,
                "input": [{"type": "text", "text": text}],
            },
        )

    async def abort(self):
        self._turn_aborted = True
        if not self.active_turn_id:
            return
        await self.rpc(
            "turn/interrupt",
            {"threadId": self.thread_id, "turnId": self.active_turn_id},
        )

    async def compact(self, instructions: str = "", *, timeout: int = 180):
        del instructions
        before = self._token_last.get("totalTokens") if self._token_last else None
        fut = asyncio.get_running_loop().create_future()
        self._compact_future = fut
        try:
            await self.rpc("thread/compact/start", {"threadId": self.thread_id}, timeout=15)
            await asyncio.wait_for(fut, timeout)
            return {
                "tokensBefore": before if type(before) is int else None,
                "estimatedTokensAfter": None,
                "summary": "",
            }
        except TimeoutError:
            raise Refused("Codex 上下文压缩超时；请核实会话状态。") from None
        finally:
            if self._compact_future is fut:
                self._compact_future = None

    async def get_messages(self):
        res = await self.rpc(
            "thread/read",
            {"threadId": self.thread_id, "includeTurns": True},
            timeout=15,
        )
        thread = res.get("thread") if isinstance(res, dict) else {}
        turns = thread.get("turns") if isinstance(thread, dict) else []
        out = []
        for turn in turns if isinstance(turns, list) else []:
            if not isinstance(turn, dict):
                continue
            for item in turn.get("items") or []:
                if not isinstance(item, dict):
                    continue
                itype = item.get("type")
                if itype == "userMessage":
                    parts = []
                    for c in item.get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str):
                            parts.append({"type": "text", "text": c["text"]})
                    if parts:
                        out.append({"role": "user", "content": parts})
                elif itype == "agentMessage" and isinstance(item.get("text"), str):
                    blk = {"type": "text", "text": item["text"]}
                    if isinstance(item.get("phase"), str) and item["phase"]:
                        blk["phase"] = item["phase"]
                    out.append({"role": "assistant", "content": [blk]})
        return out

    async def handle_ui_request(self, event: dict):
        del event

    async def close(self) -> bool:
        if not self.proc:
            return False
        if not self.dead and self.thread_id:
            with contextlib.suppress(Refused, OSError, TimeoutError):
                await self.rpc(
                    "thread/unsubscribe", {"threadId": self.thread_id}, timeout=2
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
