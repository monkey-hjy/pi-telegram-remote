"""Antigravity CLI (agy) ACP JSON-RPC 2.0 客户端与 Backend 适配层。"""

import asyncio
import contextlib
import json
import logging
import os
import re
import select
import shlex
import signal
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

try:
    import fcntl
    import pty
    import termios
except ImportError:  # pragma: no cover
    fcntl = pty = termios = None  # type: ignore[assignment]

from .attachments import image_parts
from .backend import AGY_CAPABILITIES, QuestionRequests
from .agy_forms import parse_form
from .config import Refused
from .text import PublicSummaryFilter, brief

log = logging.getLogger(__name__)

_QUOTA_MIN_VALID_TS = 946684800  # 2000-01-01T00:00:00Z，用于过滤 1970-01-01 占位时间戳
_QUOTA_GROUP_MAP = {
    "gemini": ("gemini", "Gemini", 0),
    "gemini-pro": ("gemini", "Gemini Pro", 0),
    "gemini-flash": ("gemini", "Gemini Flash", 0),
    "3p": ("3p", "3P", 1),
    "third-party": ("3p", "3P", 1),
    "partner": ("3p", "3P", 1),
    "claude": ("3p", "Claude", 1),
    "gpt": ("3p", "GPT", 1),
    "openai": ("3p", "GPT", 1),
}
_QUOTA_PERIOD_SUFFIXES = (
    (re.compile(r"(?:^|[-_])5h$"), "5h", 300, 0),
    (re.compile(r"(?:^|[-_])(weekly|week|7d)$"), "周", 10080, 1),
    (re.compile(r"(?:^|[-_])(daily|24h|1d)$"), "日", 1440, 0),
    (re.compile(r"(?:^|[-_])(\d+)h$"), None, None, 0),
    (re.compile(r"(?:^|[-_])(\d+)d$"), None, None, 1),
)


def _is_number(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _active_quota_group(model_id: str) -> str:
    low = (model_id or "").strip().lower()
    if not low:
        return ""
    if any(tok in low for tok in ("claude", "gpt", "openai", "3p")):
        return "3p"
    if "gemini" in low or "orchestrator" in low:
        return "gemini"
    return ""


def _parse_bucket_meta(bucket_id: str) -> tuple[str, str, str, int | None, int, int]:
    """解析 Agy 配额桶名，返回 (group_id, label, short_label, duration_mins, group_rank, period_rank)。"""
    raw = (bucket_id or "").strip()
    low = raw.lower()
    period_label = ""
    duration_mins: int | None = None
    period_rank = 2
    prefix = low

    for pat, fixed_label, fixed_mins, rank in _QUOTA_PERIOD_SUFFIXES:
        m = pat.search(low)
        if not m:
            continue
        prefix = low[: m.start()].rstrip("-_")
        period_rank = rank
        if fixed_label is not None:
            period_label = fixed_label
            duration_mins = fixed_mins
        elif low.endswith("h"):
            n = int(m.group(1))
            period_label = f"{n}h"
            duration_mins = n * 60
        else:
            n = int(m.group(1))
            period_label = f"{n}天"
            duration_mins = n * 1440
        break

    if prefix in _QUOTA_GROUP_MAP:
        group_id, group_label, group_rank = _QUOTA_GROUP_MAP[prefix]
    elif prefix:
        group_id, group_label, group_rank = prefix, prefix, 2
    else:
        group_id, group_label, group_rank = "", "", 2

    if group_label and period_label:
        label = (
            f"{group_label} {period_label}额度"
            if period_label == "周"
            else f"{group_label} {period_label} 额度"
        )
        short = f"{group_label} {period_label}"
    elif period_label:
        label = "周额度" if period_label == "周" else f"{period_label} 额度"
        short = period_label
    elif group_label:
        label = f"{group_label} 额度"
        short = group_label
    else:
        label = raw or "额度"
        short = raw or "额度"

    return group_id, label, short, duration_mins, group_rank, period_rank


def _parse_reset_ts(raw_reset_time, reset_in_seconds=None, *, now: float | None = None) -> int | None:
    if _is_number(raw_reset_time):
        ts = int(raw_reset_time)
        if ts >= _QUOTA_MIN_VALID_TS:
            return ts
    elif isinstance(raw_reset_time, str) and raw_reset_time.strip():
        ts = int(_parse_iso_ts(raw_reset_time))
        if ts >= _QUOTA_MIN_VALID_TS:
            return ts
    if _is_number(reset_in_seconds) and float(reset_in_seconds) > 0:
        base = time.time() if now is None else now
        return int(round(base + float(reset_in_seconds)))
    return None


def _extract_tier_name(tier) -> str:
    if isinstance(tier, dict):
        return str(tier.get("name") or tier.get("id") or "").strip()
    if isinstance(tier, str):
        return tier.strip()
    return ""


def format_agy_quota_buckets(
    raw: dict,
    *,
    plan_tier: str = "",
    active_model: str = "",
    now: float | None = None,
) -> dict | None:
    """将 Agy 配额字典（兼容 ACP primary/secondary 与 CLI statusLine 桶结构）标准化为桥接额度结构。"""
    if not isinstance(raw, dict):
        return None

    active_group = _active_quota_group(active_model)
    windows: list[tuple[tuple, dict]] = []
    credits = raw.get("credits") if isinstance(raw.get("credits"), dict) else None
    handled_keys: set[str] = set()

    # 1. 优先兼容 ACP _meta 中可能出现的 primary / fiveHour / secondary / weekly 结构
    for idx, (key, label, short, default_mins) in enumerate(
        (
            ("primary", "5h 额度", "5h", 300),
            ("fiveHour", "5h 额度", "5h", 300),
            ("secondary", "周额度", "周", 10080),
            ("weekly", "周额度", "周", 10080),
        )
    ):
        w = raw.get(key)
        if not isinstance(w, dict):
            continue
        rem = w.get("remainingPercent")
        used = w.get("usedPercent")
        rem_frac = w.get("remaining_fraction")
        if _is_number(rem):
            rem_val = max(0, min(100, int(round(float(rem)))))
            used_val = 100 - rem_val
        elif _is_number(used):
            used_val = max(0, min(100, int(round(float(used)))))
            rem_val = 100 - used_val
        elif _is_number(rem_frac):
            rem_val = max(0, min(100, int(round(max(0.0, min(1.0, float(rem_frac))) * 100.0))))
            used_val = 100 - rem_val
        else:
            continue
        handled_keys.add(key)
        mins = w.get("windowDurationMins")
        resets_at = _parse_reset_ts(
            w.get("resetsAt") if w.get("resetsAt") is not None else w.get("reset_time"),
            w.get("reset_in_seconds"),
            now=now,
        )
        windows.append(
            (
                (0, 0, idx, label),
                {
                    "label": label,
                    "short_label": short,
                    "usedPercent": used_val,
                    "remainingPercent": rem_val,
                    "resetsAt": resets_at,
                    "durationMins": mins if type(mins) is int else default_mins,
                    "_group": "",
                },
            )
        )

    # 2. 解析 Agy CLI statusLine 上报的配额桶（如 gemini-5h / gemini-weekly / 3p-5h / 3p-weekly）
    skip_meta_keys = {"credits", "planType", "ordinaryUsageAllowed", "tier"}
    for key, w in raw.items():
        if key in handled_keys or key in skip_meta_keys or not isinstance(w, dict):
            continue
        if w.get("disabled") is True:
            continue
        rem_frac = w.get("remaining_fraction")
        rem_pct = w.get("remainingPercent")
        used_pct = w.get("usedPercent")
        rem_amount = w.get("remaining_amount")

        if _is_number(rem_frac):
            rem_val = max(0, min(100, int(round(max(0.0, min(1.0, float(rem_frac))) * 100.0))))
            used_val = 100 - rem_val
        elif _is_number(rem_pct):
            rem_val = max(0, min(100, int(round(float(rem_pct)))))
            used_val = 100 - rem_val
        elif _is_number(used_pct):
            used_val = max(0, min(100, int(round(float(used_pct)))))
            rem_val = 100 - used_val
        elif _is_number(rem_amount):
            if credits is None:
                amt = float(rem_amount)
                bal = str(int(amt)) if amt.is_integer() else f"{amt:g}"
                credits = {"hasCredits": True, "unlimited": False, "balance": bal}
            continue
        else:
            continue

        group_id, label, short, default_mins, group_rank, period_rank = _parse_bucket_meta(
            str(key)
        )
        mins = w.get("windowDurationMins")
        duration = mins if type(mins) is int and mins > 0 else default_mins
        resets_at = _parse_reset_ts(
            w.get("reset_time") if w.get("reset_time") is not None else w.get("resetsAt"),
            w.get("reset_in_seconds"),
            now=now,
        )
        active_priority = 0 if (active_group and group_id == active_group) else 1
        sort_key = (
            active_priority,
            group_rank,
            period_rank,
            duration if duration is not None else 10**9,
            label,
        )
        windows.append(
            (
                sort_key,
                {
                    "label": label,
                    "short_label": short,
                    "usedPercent": used_val,
                    "remainingPercent": rem_val,
                    "resetsAt": resets_at,
                    "durationMins": duration,
                    "_group": group_id,
                },
            )
        )

    if not windows and credits is None:
        return None

    windows.sort(key=lambda item: item[0])
    ordered = [item[1] for item in windows]

    ordinary = raw.get("ordinaryUsageAllowed")
    if not isinstance(ordinary, bool):
        scoped = [w for w in ordered if active_group and w.get("_group") == active_group]
        target = scoped or ordered
        if target:
            ordinary = all(w["remainingPercent"] > 0 for w in target)
        else:
            ordinary = None

    clean_windows = [{k: v for k, v in w.items() if k != "_group"} for w in ordered]
    plan = str(raw.get("planType") or plan_tier or "").strip()
    return {
        "planType": plan,
        "ordinaryAllowed": ordinary,
        "windows": clean_windows,
        "credits": credits,
        "error": "",
    }


def _agy_env():
    return {k: v for k, v in os.environ.items() if k not in ("TELEGRAM_BOT_TOKEN", "PI_REMOTE_CONFIG")}


def agy_data_args(cfg, *, desktop=False) -> list[str]:
    """ACP resolves --app-data-dir relative to ~/.gemini, even for absolute arguments."""
    base = (Path.home() / ".gemini").resolve()
    if cfg.agy_home.resolve() == (base / "antigravity-cli").resolve():
        return []
    if desktop:
        # Some versions accept this flag only in ACP. Do not silently query a
        # different profile in the interactive CLI or its statusLine probe.
        try:
            result = subprocess.run(
                [cfg.agy, "--help"], env=_agy_env(), stdin=subprocess.DEVNULL,
                capture_output=True, timeout=5, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise Refused("无法确认 Agy 桌面 CLI 支持自定义数据目录。") from None
        if b"--app-data-dir" not in result.stdout + result.stderr:
            raise Refused("当前 Agy 桌面 CLI 不支持自定义数据目录，已跳过桌面或额度操作。")
    return ["--app-data-dir", os.path.relpath(cfg.agy_home, base)]


def probe_agy_cli_quota(
    agy_bin: str,
    *,
    cwd: Path | str | None = None,
    env: dict | None = None,
    data_args: tuple[str, ...] = (),
    total_timeout: float = 12.0,
    startup_timeout: float = 2.5,
    cancel_event: threading.Event | None = None,
) -> dict:
    """通过 `agy --settings` 临时 statusLine 钩子在 PTY 中读取一次实时配额快照。"""
    if pty is None or not agy_bin:
        return {"ok": False, "reason": "unsupported", "error": ""}

    run_env = dict(os.environ if env is None else env)
    run_env.pop("TELEGRAM_BOT_TOKEN", None)
    run_env.pop("PI_REMOTE_CONFIG", None)
    if not run_env.get("TERM") or run_env.get("TERM") == "dumb":
        run_env["TERM"] = "xterm-256color"

    with tempfile.TemporaryDirectory(prefix="agy-quota-") as tmp:
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o700)
        latest = os.path.join(tmp, "latest.json")
        script = os.path.join(tmp, "capture.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/sh\n"
                f"t={shlex.quote(tmp)}/tmp.$$\n"
                f"cat > \"$t\" && mv -f \"$t\" {shlex.quote(latest)}\n"
            )
        os.chmod(script, 0o700)
        settings = json.dumps(
            {"statusLine": {"type": "command", "command": shlex.quote(script), "enabled": True}},
            ensure_ascii=False,
        )

        master, slave = pty.openpty()
        if fcntl is not None and termios is not None:
            with contextlib.suppress(OSError):
                fcntl.ioctl(
                    slave,
                    termios.TIOCSWINSZ,
                    struct.pack("HHHH", 24, 80, 0, 0),
                )

        proc = None
        try:
            proc = subprocess.Popen(
                [agy_bin, *data_args, "--settings", settings],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
                start_new_session=True,
                env=run_env,
                cwd=str(cwd) if cwd else None,
            )
        except OSError as exc:
            os.close(slave)
            os.close(master)
            return {"ok": False, "reason": "error", "error": f"无法启动 Agy 读取额度（{type(exc).__name__}）。"}

        os.close(slave)
        t0 = time.monotonic()
        saw_activity = False
        last_state = ""
        found: dict | None = None

        def _read_latest() -> dict | None:
            if not os.path.exists(latest):
                return None
            try:
                with open(latest, encoding="utf-8") as f:
                    obj = json.load(f)
                return obj if isinstance(obj, dict) else None
            except (OSError, ValueError):
                return None

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return {"ok": False, "reason": "cancelled", "error": ""}
                elapsed = time.monotonic() - t0
                if elapsed >= total_timeout:
                    break
                if not saw_activity and elapsed >= startup_timeout:
                    break
                try:
                    ready, _, _ = select.select([master], [], [], 0.08)
                except (OSError, ValueError):
                    break
                if ready:
                    try:
                        chunk = os.read(master, 4096)
                        if chunk:
                            saw_activity = True
                    except OSError:
                        break
                snap = _read_latest()
                if snap is not None:
                    saw_activity = True
                    st = snap.get("agent_state")
                    if isinstance(st, str) and st:
                        last_state = st
                    q = snap.get("quota")
                    if isinstance(q, dict) and q:
                        found = snap
                        break
                if proc.poll() is not None:
                    snap = _read_latest()
                    if snap is not None and isinstance(snap.get("quota"), dict) and snap["quota"]:
                        found = snap
                    break
        finally:
            if proc is not None:
                for sig, wait_s in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
                    if proc.poll() is not None:
                        break
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(proc.pid, sig)
                    try:
                        proc.wait(timeout=wait_s)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                with contextlib.suppress(OSError):
                    proc.wait(timeout=1.0)
            with contextlib.suppress(OSError):
                os.close(master)

        if found is not None:
            return {
                "ok": True,
                "quota": found["quota"],
                "plan_tier": str(found.get("plan_tier") or ""),
                "snapshot": found,
            }
        if last_state == "authenticating":
            return {
                "ok": False,
                "reason": "auth",
                "error": "Agy 尚未登录，无法读取账户额度；请先在终端运行 agy 登录。",
            }
        if not saw_activity:
            return {"ok": False, "reason": "no_activity", "error": ""}
        return {
            "ok": False,
            "reason": "timeout",
            "error": "读取 Agy 账户额度超时，请稍后点击刷新重试。",
        }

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


def _usage_tokens(usage) -> dict[str, int] | None:
    """Ignore malformed optional counters without losing the prompt's terminal event."""
    if not isinstance(usage, dict):
        return None
    values = {}
    for field, key in (
        ("inputTokens", "input"), ("outputTokens", "output"),
        ("cachedReadTokens", "cacheRead"), ("cachedWriteTokens", "cacheWrite"),
        ("totalTokens", "totalTokens"),
    ):
        value = usage.get(field)
        if type(value) is int and 0 <= value < 2**63:
            values[key] = value
    if not values:
        return None
    values.setdefault("totalTokens", sum(values.values()))
    return {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, **values}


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

        self._skip_permissions = False
        self._models: list[dict] = []
        self._config_options: list[dict] = []
        self._thinking_config_id: str = ""
        self._model_config_id: str = ""

        self._prompt_task: asyncio.Task | None = None
        self._forms = QuestionRequests()
        self._supplements = {}
        self._closing_turn = False
        self._loading_history = False
        self._turn_text: list[str] = []
        self._turn_thought_started = False
        self._tool_meta: dict[str, dict] = {}
        self._tool_started_ms: dict[str, float] = {}
        # The bridge only reads the last public answer. ACP owns full history.
        self._history_messages: deque[dict] = deque(maxlen=2)
        self._last_stats: dict = {}
        self._session_tokens: dict[str, int] = {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "total": 0,
        }
        self._turn_active = False
        self._turn_live_total = 0
        self._turn_usage_reported: dict[str, int] | None = None
        self._last_quota_refresh_mid_turn: float = 0.0
        self._raw_quota: dict | None = None
        self._quota_buckets: dict | None = None
        self._plan_tier: str = ""
        self._acp_quota_seen = False
        self._agy_bin: str = ""
        self._quota_data_args: tuple[str, ...] | None = None
        self._agy_env: dict[str, str] | None = None
        self._quota_error: str = ""
        self._quota_cooldown_until: float = 0.0
        self._last_quota_probe_ts: float = 0.0
        self._quota_task: asyncio.Task | None = None
        self._quota_cancel = threading.Event()

    async def start(self, config, project, sid, file, lease):
        env = _agy_env()
        argv = [config.agy, "acp", "--stdio"]
        if config.agy_skip_permissions:
            argv.append("--dangerously-skip-permissions")
        argv.extend(agy_data_args(config))
        argv.extend(config.agy_extra_args)

        self.project_root = project.root
        self._agy_bin = config.agy
        self._config = config
        self._quota_data_args = None
        self._agy_env = env
        self._quota_cancel.clear()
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
            hello = await self.rpc(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {"elicitation": {"form": {}}},
                },
                timeout=15,
            )
            caps = hello.get("agentCapabilities") if isinstance(hello, dict) else None
            prompt_caps = caps.get("promptCapabilities") if isinstance(caps, dict) else None
            self.image_input = isinstance(prompt_caps, dict) and prompt_caps.get("image") is True
            base_params = {
                "cwd": str(project.root),
                "mcpServers": [],
            }
            if file is not None:
                res = await self._resume_or_load(sid, base_params)
            else:
                res = await self.rpc("session/new", base_params, timeout=20)
            self._ingest_session_response(res, fallback_sid=sid if file is not None else "")
            if file is not None and self.session_id != sid:
                raise Refused("Agy 返回了不同的会话，已停止接手。")
            if not self._acp_quota_seen and self._agy_bin:
                self._schedule_quota_refresh(emit_event=True)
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
        if (not isinstance(sid, str) or not sid or Path(sid).name != sid
                or sid in (".", "..") or "\x00" in sid):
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
        self._model_config_id = self._thinking_config_id = ""
        self.thinking_level = "default"
        for opt in self._config_options:
            cid = str(opt.get("configId") or opt.get("id") or "")
            cat = str(opt.get("category") or "").lower()
            cur = opt.get("currentValue")
            if cat == "model" or cid == "model":
                self._model_config_id = cid
                if isinstance(cur, str) and cur:
                    self.model = cur
                if isinstance(opt.get("options"), list):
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
        if method == "elicitation/create":
            if type(req_id) not in (str, int) or not isinstance(params, dict):
                return
            if req_id in self._forms:
                if self._forms.replayed(req_id, params):
                    return
                form = None
            else:
                form = parse_form(params)
            task = self._prompt_task

            def active():
                return (task is not None and task is self._prompt_task and self._turn_active
                        and not self.dead and not self._loading_history and not self._closing_turn
                        and self.session_id and params.get("sessionId") == self.session_id)

            async def respond(answers):
                result = {"action": "cancel"} if answers is None else {
                    "action": "accept", "content": form[1](answers)}
                await self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

            if not form or not active() or self.events.full():
                return await respond(None)
            self._enqueue(self._forms.event(req_id, form[0], respond, active, source=params,
                          item_id=params.get("toolCallId"), timeout=1800, auto_cancel=True))
            return
        if method == "session/request_permission":
            options = params.get("options") if isinstance(params.get("options"), list) else []
            chosen = ""
            if self._skip_permissions and options:
                for preferred in ("allow_once", "allow", "allow_always"):
                    for opt in options:
                        if (isinstance(opt, dict) and opt.get("kind") == preferred
                                and isinstance(opt.get("optionId"), str) and opt["optionId"]):
                            chosen = opt["optionId"]
                            break
                    if chosen:
                        break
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
                    if type(msg["id"]) is not int:
                        continue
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
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
            log.warning("Agy 输出流中断：%s", type(exc).__name__)
        finally:
            self.dead = True
            self._forms.clear()
            if self.proc and self.proc.returncode is None and self.proc.stdin and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(Refused("Agy ACP 已断开；未确认的操作不会重试。"))
            self._enqueue({"type": "disconnected"})

    def _handle_notification(self, method: str, params: dict):
        if params.get("sessionId") and self.session_id and params["sessionId"] != self.session_id:
            return
        if method in ("$/cancelRequest", "notifications/cancelled"):
            self._forms.revoke(params.get("requestId", params.get("id")))
            return
        if method != "session/update":
            return
        upd = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = upd.get("sessionUpdate") or upd.get("type")
        if self._loading_history and kind != "config_option_update":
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

        if kind == "plan" and self._turn_active:
            self._enqueue({"type": "task_plan", "steps": upd.get("entries")}, drop_if_full=True)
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
            if upd.get("status") in ("completed", "failed", "cancelled"):
                self._forms.revoke_item(upd.get("toolCallId"))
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
                self._maybe_refresh_quota_mid_turn()
            return

        if kind == "usage_update":
            used = upd.get("used")
            size = upd.get("size")
            payload = {}
            if type(used) is int and type(size) is int and 0 <= used < 2**63 and 0 < size < 2**63:
                self.context_window = size
                ctx_usage = {
                    "tokens": used,
                    "contextWindow": size,
                    "percent": used * 100.0 / size,
                }
                self._last_stats["contextUsage"] = ctx_usage
                payload["contextUsage"] = ctx_usage
            step_tok = _usage_tokens(upd.get("usage"))
            if step_tok:
                self._turn_usage_reported = step_tok
                cum_tok = {
                    "input": self._session_tokens["input"] + step_tok["input"],
                    "output": self._session_tokens["output"] + step_tok["output"],
                    "cacheRead": self._session_tokens["cacheRead"] + step_tok["cacheRead"],
                    "cacheWrite": self._session_tokens["cacheWrite"] + step_tok["cacheWrite"],
                    "totalTokens": self._session_tokens["total"] + step_tok["totalTokens"],
                }
                payload["total"] = cum_tok
                self._last_stats["tokens"] = {**cum_tok, "total": cum_tok["totalTokens"]}
            elif self._turn_active and type(used) is int and 0 < used < 2**63:
                # 真实 agy acp 在轮次进行中每完成一步模型调用都会上报当前步的 used，
                # 累加每步 used 即可实时反映本任务已消耗 tokens，避免运行卡一直显示“未上报”。
                self._turn_live_total += used
                live_total = self._session_tokens["total"] + self._turn_live_total
                payload["total"] = {"totalTokens": live_total}
                self._last_stats["tokens"] = {
                    **self._session_tokens,
                    "total": live_total,
                    "totalTokens": live_total,
                }
            if payload:
                self._enqueue({"type": "usage_updated", **payload})
            if self._maybe_ingest_quota(upd):
                self._enqueue({"type": "quota_updated"}, drop_if_full=True)
            else:
                self._maybe_refresh_quota_mid_turn()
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
        tier_name = _extract_tier_name(agy_meta.get("tier"))
        if tier_name:
            self._plan_tier = tier_name
        raw = (
            container.get("quota")
            or container.get("rateLimits")
            or agy_meta.get("quota")
            or agy_meta.get("rateLimits")
        )
        if not isinstance(raw, dict):
            return False
        formatted = format_agy_quota_buckets(
            raw,
            plan_tier=self._plan_tier,
            active_model=self.model,
        )
        if formatted is None:
            return False
        self._acp_quota_seen = True
        self._quota_buckets = dict(raw)
        self._raw_quota = formatted
        self._quota_error = ""
        return True

    def _schedule_quota_refresh(self, *, emit_event: bool = False) -> asyncio.Task:
        if self._quota_task and not self._quota_task.done():
            return self._quota_task
        self._quota_task = asyncio.create_task(
            self._refresh_cli_quota(emit_event=emit_event)
        )
        return self._quota_task

    def _maybe_refresh_quota_mid_turn(self) -> None:
        if (
            not self._turn_active
            or self.dead
            or self._acp_quota_seen
            or not self._agy_bin
            or self._raw_quota is None
        ):
            return
        now = time.monotonic()
        if now - self._last_quota_refresh_mid_turn < 45.0:
            return
        self._last_quota_refresh_mid_turn = now
        self._schedule_quota_refresh(emit_event=True)

    async def _probe_cli_quota(self) -> dict:
        if self._quota_data_args is None:
            try:
                args = await asyncio.to_thread(agy_data_args, self._config, desktop=True)
            except Refused as exc:
                return {"ok": False, "reason": "unsupported", "error": str(exc)}
            self._quota_data_args = tuple(args)
        return await asyncio.to_thread(
            probe_agy_cli_quota,
            self._agy_bin,
            cwd=self.project_root,
            env=self._agy_env,
            data_args=self._quota_data_args,
            cancel_event=self._quota_cancel,
        )

    async def _refresh_cli_quota(self, *, emit_event: bool = False) -> None:
        if self.dead or not self._agy_bin:
            return
        try:
            res = await self._probe_cli_quota()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - 防御性兜底
            log.debug("Agy CLI 额度探测异常: %s", type(exc).__name__)
            return
        self._last_quota_probe_ts = time.monotonic()
        if not isinstance(res, dict):
            return
        if res.get("ok") and isinstance(res.get("quota"), dict):
            plan = str(res.get("plan_tier") or self._plan_tier or "").strip()
            if plan:
                self._plan_tier = plan
            formatted = format_agy_quota_buckets(
                res["quota"],
                plan_tier=self._plan_tier,
                active_model=self.model,
            )
            if formatted is not None:
                self._quota_buckets = dict(res["quota"])
                self._raw_quota = formatted
                self._quota_error = ""
                self._quota_cooldown_until = 0.0
                if emit_event and not self.dead:
                    self._enqueue({"type": "quota_updated"}, drop_if_full=True)
            return
        reason = str(res.get("reason") or "")
        if reason in ("no_activity", "unsupported", "error") and self._raw_quota is None:
            self._quota_cooldown_until = time.monotonic() + 60.0
        err = str(res.get("error") or "").strip()
        if err:
            self._quota_error = err

    def _build_current_quota(self) -> dict | None:
        if self._quota_buckets is not None:
            rebuilt = format_agy_quota_buckets(
                self._quota_buckets,
                plan_tier=self._plan_tier,
                active_model=self.model,
            )
            if rebuilt is not None:
                self._raw_quota = rebuilt
                return rebuilt
        return self._raw_quota

    async def get_account_quota(self, *, refresh: bool = True):
        if refresh and not self.dead and not self._acp_quota_seen and self._agy_bin:
            now = time.monotonic()
            if self._quota_task and not self._quota_task.done():
                await asyncio.shield(self._quota_task)
            elif now >= self._quota_cooldown_until and (
                self._raw_quota is None or now - self._last_quota_probe_ts >= 2.0
            ):
                await asyncio.shield(self._schedule_quota_refresh(emit_event=True))

        current = self._build_current_quota()
        if current is not None:
            return current
        if not refresh and not self._quota_error:
            return None
        return {
            "windows": [],
            "credits": None,
            "error": self._quota_error
            or "Agy ACP 协议暂未上报账户 5h / 周余额（请确认本机 agy 已登录，或在交互终端用 /usage 查看）。",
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
            return await self._set_config_option(self._model_config_id, model_id, "模型")
        previous = self._config_options
        res = await self.rpc(
            "session/set_model",
            {"sessionId": self.session_id, "modelId": model_id},
        )
        models = res.get("models") if isinstance(res, dict) else None
        current = models.get("currentModelId") if isinstance(models, dict) else None
        if isinstance(current, str) and current:
            self.model = current
        else:
            current = self._read_config_value(previous, res, self._model_config_id)
        if current != model_id:
            raise Refused("Agy 未确认模型切换，请核实会话设置。")
        return await self.get_state()

    async def set_thinking_level(self, level):
        if not self._thinking_config_id:
            raise Refused("当前 Agy 会话未提供可调推理档位。")
        return await self._set_config_option(self._thinking_config_id, level, "推理档位")

    def _read_config_value(self, previous, res, config_id):
        # A fresh response or a config_option_update notification can confirm a
        # change. Reading our pre-request cache would only echo stale settings.
        if isinstance(res, dict) and isinstance(res.get("configOptions"), list):
            self._ingest_config_options(res["configOptions"])
        if self._config_options is not previous:
            for opt in self._config_options:
                if (opt.get("configId") or opt.get("id")) == (config_id or self._model_config_id):
                    return opt.get("currentValue")
        return None

    async def _set_config_option(self, config_id, value, label):
        previous = self._config_options
        res = await self.rpc(
            "session/set_config_option",
            {"sessionId": self.session_id, "configId": config_id, "value": value},
        )
        actual = self._read_config_value(previous, res, config_id)
        if actual != value:
            detail = f"实际为 {brief(actual, 80)}" if isinstance(actual, str) and actual else "未返回实际值"
            raise Refused(f"Agy 未确认{label}切换，{detail}。请核实会话设置。")
        return await self.get_state()

    async def set_auto_compaction(self, enabled: bool):
        del enabled
        raise Refused("Agy 不支持手动开关自动压缩。")

    async def set_session_name(self, name: str):
        self.session_name = name

    async def start_turn(self, text: str):
        if self._turn_active:
            raise Refused("Agy 仍在处理上一条消息。")
        self._turn_text = []
        self._turn_thought_started = False
        self._forms.clear()
        self._closing_turn = False
        self._turn_active = True
        self._turn_live_total = 0
        self._turn_usage_reported = None
        self._last_quota_refresh_mid_turn = time.monotonic()
        self._tool_meta.clear()
        self._tool_started_ms.clear()
        self._summary_filter.reset()
        self.message_count += 1
        self._history_messages.append({"role": "user", "content": [{"type": "text", "text": str(text)}]})
        self._enqueue({"type": "turn_start", "_received": time.monotonic()})
        self._prompt_task = asyncio.create_task(self._run_prompt(text))
        return {"handled": False}

    def _commit_turn_usage(self, usage: dict | None) -> None:
        rep = _usage_tokens(usage) or self._turn_usage_reported
        if rep is not None:
            self._session_tokens["input"] += rep["input"]
            self._session_tokens["output"] += rep["output"]
            self._session_tokens["cacheRead"] += rep["cacheRead"]
            self._session_tokens["cacheWrite"] += rep["cacheWrite"]
            self._session_tokens["total"] += rep["totalTokens"]
        elif self._turn_live_total > 0:
            self._session_tokens["total"] += self._turn_live_total
        else:
            return

        tot = {
            "input": self._session_tokens["input"],
            "output": self._session_tokens["output"],
            "cacheRead": self._session_tokens["cacheRead"],
            "cacheWrite": self._session_tokens["cacheWrite"],
            "totalTokens": self._session_tokens["total"],
        }
        self._last_stats["tokens"] = {**tot, "total": tot["totalTokens"]}
        self._enqueue({"type": "usage_updated", "total": tot})

    def _prompt_parts(self, text):
        images = image_parts(text) if getattr(self, "image_input", False) else []
        return [{"type": "text", "text": str(text)}, *images]

    async def _run_prompt(self, text: str):
        err_msg = ""
        stop_reason = None
        result_usage = None
        try:
            res = await self.rpc(
                "session/prompt",
                {
                    "sessionId": self.session_id,
                    "prompt": self._prompt_parts(text),
                },
                timeout=3600,
            )
            # A second prompt may complete after the first one. Its response
            # belongs to this run and must never settle a subsequent queue item.
            if self._supplements:
                for future in tuple(self._supplements.values()):
                    reply = await asyncio.wait_for(future, 3600)
                    if not isinstance(reply, dict) or reply.get("stopReason") not in ("end_turn", "cancelled"):
                        err_msg = "Agy 补充指令结果未确认，请检查原会话。"
                    elif reply["stopReason"] == "cancelled":
                        self._enqueue({"type": "supplement", "state": "已取消"})
                        if not self._closing_turn:
                            err_msg = "Agy 已取消补充指令，请核实会话。"
                    else:
                        self._enqueue({"type": "supplement", "state": "已收到引擎回执"})
            if isinstance(res, dict):
                stop_reason = res.get("stopReason")
                if isinstance(res.get("usage"), dict):
                    result_usage = res["usage"]
            if stop_reason not in ("end_turn", "cancelled"):
                err_msg = "Agy 未确认任务成功完成，请核实会话状态。"
        except asyncio.CancelledError:
            self._turn_active = False
            self._turn_live_total = 0
            self._turn_usage_reported = None
            return
        except Refused as exc:
            err_msg = brief(str(exc), 200) or "Agy 执行失败。"
        except OSError:
            err_msg = "Agy 通信失败，请核实会话状态。"
        except TimeoutError:
            err_msg = "Agy 补充指令结果未确认，不会重试。"
        finally:
            self._forms.clear()
            for rid, future in self._supplements.items():
                self.pending.pop(rid, None)
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    future.exception()
            self._supplements.clear()
            self._prompt_task = None

        self._commit_turn_usage(result_usage)
        self._turn_active = False
        self._turn_live_total = 0
        self._turn_usage_reported = None

        final_text = "".join(self._turn_text).strip()
        self._turn_text.clear()
        if final_text or err_msg:
            msg_obj = {
                "role": "assistant",
                "provider": "",
                "model": self.model,
                "content": [{"type": "text", "text": final_text}] if final_text else [],
            }
            if err_msg:
                msg_obj.update(stopReason="error", errorMessage=err_msg)
            if final_text:
                self.message_count += 1
                self._history_messages.append(msg_obj)
            self._enqueue(
                {
                    "type": "message_end",
                    "message": msg_obj,
                    "_received": time.monotonic(),
                }
            )
        self._summary_filter.reset()
        self._enqueue(
            {
                "type": "agent_settled",
                "aborted": stop_reason == "cancelled",
                "_received": time.monotonic(),
            }
        )
        now = time.monotonic()
        if (not self.dead and not self._acp_quota_seen and self._agy_bin
                and now >= self._quota_cooldown_until and now - self._last_quota_probe_ts >= 2):
            self._schedule_quota_refresh(emit_event=True)

    async def steer(self, text: str):
        if not self._turn_active or not self._prompt_task or self._closing_turn or self._supplements:
            raise Refused("当前轮次已结束或已有补充指令，请等待回执。")
        # Register before writing, without yielding to a competing end_turn.
        rid = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[rid] = self._supplements[rid] = future
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": "session/prompt",
                              "params": {"sessionId": self.session_id,
                                         "prompt": self._prompt_parts(text)}})
        except (Refused, OSError):
            if not future.done():
                future.set_exception(Refused("Agy 补充指令提交未确认。"))
            raise
        return "已提交，等待 Agy 回执"

    async def abort(self):
        if not self.session_id or self.dead or not self._turn_active:
            raise Refused("Agy 没有可停止的活动轮次，请等待执行结果。")
        self._closing_turn = True
        self._forms.clear()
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
        self._quota_cancel.set()
        if self._quota_task and not self._quota_task.done():
            self._quota_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._quota_task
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
    env = _agy_env()
    argv = [cfg.agy, "acp", "--stdio", *agy_data_args(cfg), *cfg.agy_extra_args]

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
        raise Refused("无法启动 Agy 读取历史，请检查 CLI 路径。") from None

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
                raise Refused("Agy 在历史读取完成前断开连接。")
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("id") == rid and "method" not in obj:
                if obj.get("error") is not None or not isinstance(obj.get("result"), dict):
                    raise Refused("Agy 未确认历史查询，请稍后刷新。")
                return obj["result"]

    results: list[dict] = []
    try:
        await call_acp(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
            },
        )
        seen: set[tuple[Path, str]] = set()
        for root, proj in proj_by_root.items():
            params = {"cwd": str(root)}
            cursors = set()
            for _ in range(100):
                res = await call_acp("session/list", params)
                items = res.get("sessions")
                if not isinstance(items, list):
                    raise Refused("Agy 历史列表格式无效。")
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    sid, cwd = item.get("sessionId"), item.get("cwd")
                    if (not isinstance(sid, str) or not sid or Path(sid).name != sid
                            or sid in (".", "..") or "\x00" in sid or (root, sid) in seen):
                        continue
                    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or Path(cwd).resolve() != root:
                        continue
                    title = brief(item.get("title") or "未命名会话", 90)
                    if query and query.casefold() not in title.casefold():
                        continue
                    seen.add((root, sid))
                    updated_raw = item.get("updatedAt") or ""
                    results.append({
                        "project": proj, "sid": sid, "title": title,
                        "modified": _parse_iso_ts(updated_raw), "updated_raw": str(updated_raw),
                    })
                cursor = res.get("nextCursor")
                if cursor is None or cursor == "":
                    break
                if not isinstance(cursor, str) or cursor in cursors:
                    raise Refused("Agy 历史分页异常，无法确认完整列表。")
                cursors.add(cursor)
                params["cursor"] = cursor
            else:
                raise Refused("Agy 历史分页过多，无法确认完整列表。")
    except Refused:
        raise
    except (OSError, TimeoutError, ValueError):
        raise Refused("Agy 历史查询失败，未使用不完整的结果。") from None
    finally:
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 1.5)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
    return results

