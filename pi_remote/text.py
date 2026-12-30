import json
import re
import time

# Best effort at the display boundary; not a replacement for an isolated account.
PRIVATE = re.compile(
    r"-----BEGIN [^\n]*PRIVATE KEY-----.*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
SECRET = re.compile(
    r"(?<![a-z0-9])(?:bot)?[0-9]{6,14}:[a-z0-9_-]{20,}"
    r"|(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|glpat-)[a-z0-9_-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r'''|\b(?:Bearer|Authorization["']?[ \t]*[:=][ \t]*["']?Basic)[ \t]+[a-z0-9._~+/=-]+'''
    r"|(?<![a-z0-9])(?:password|passwd|api[_-]?key|(?:access|auth|bot|refresh)[_-]?token|token|secret)"
    r'''["']?[ \t]*[:=][ \t]*(?:"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?|(?:Bearer[ \t]+)?[^\s,;"']+)'''
    r"|\b[a-z][a-z0-9+.-]{0,15}://[^\s/@:]+:[^\s/@]+@",
    re.IGNORECASE,
)
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def clean(text):
    normalized = CONTROL.sub("", str(text))
    return SECRET.sub("[已脱敏]", PRIVATE.sub("[已脱敏]", normalized))


def brief(text, n=90):
    return " ".join(clean(text).split())[:n]


_TITLE_BREAKS = "。！？；，、,.!? "


def short_title(text, limit=24):
    """将长提示词或会话名净化为单行精简标题，优先按语义停顿处截断并附省略号。"""
    s = " ".join(clean(text).split())
    if not s or len(s) <= limit:
        return s
    cut = limit - 1
    floor = max(6, limit // 2)
    for idx in range(cut, floor - 1, -1):
        if s[idx] in _TITLE_BREAKS:
            cut = idx
            break
    head = s[:cut].rstrip("。！？；，、,.!?：:-—· ")
    if not head:
        head = s[: limit - 1].rstrip()
    return head if head.endswith("…") else head + "…"


def short_target(text, limit=46):
    """精简单行路径或命令片段，超出长度时附省略号而非硬截断。"""
    s = " ".join(clean(text).split())
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


def extract_common_dir(paths):
    """从一组相对路径中提取共享目录前缀（至少 2 条命中才提取），减少重复刷屏。"""
    dir_parts = []
    for raw in paths:
        if not isinstance(raw, str):
            continue
        p = raw.strip().lstrip("./")
        if not p or " " in p or "/" not in p or p.startswith("/"):
            continue
        parts = [seg for seg in p.split("/")[:-1] if seg]
        if parts:
            dir_parts.append(parts)
    if len(dir_parts) < 2:
        return ""
    common = []
    for segs in zip(*dir_parts):
        if len(set(segs)) == 1:
            common.append(segs[0])
        else:
            break
    return ("/".join(common) + "/") if common else ""


def strip_dir_prefix(target, prefix, *, is_cmd=False):
    """去掉已上提至小标题的公共目录前缀或命令行中的 `cd <dir> && ` 前缀。"""
    text = clean(target).strip()
    if not prefix or not text:
        return text
    bare = prefix.rstrip("/")
    if is_cmd:
        cd_pat = re.compile(
            rf"^cd\s+[\"']?(?:\./)?{re.escape(bare)}/?[\"']?\s*(?:&&|;)\s*"
        )
        return cd_pat.sub("", text, count=1)
    norm = text[2:] if text.startswith("./") else text
    if norm.startswith(prefix) and len(norm) > len(prefix):
        return norm[len(prefix) :]
    return text


def public_texts(msg):
    """Return (final text, user-visible commentary); never interpret hidden thinking or signatures as text."""
    content = msg.get("content", [])
    if isinstance(content, str):
        return content, ""
    final = []
    interim = []
    for b in content if isinstance(content, list) else []:
        if (
            not isinstance(b, dict)
            or b.get("type") != "text"
            or not isinstance(b.get("text"), str)
        ):
            continue
        phase = b.get("phase")
        signature = b.get("textSignature")
        if (
            isinstance(signature, str)
            and len(signature) <= 2048
            and signature.startswith("{")
        ):
            try:
                tag = json.loads(signature)
                if isinstance(tag, dict) and tag.get("v") == 1:
                    phase = tag.get("phase", phase)
            except ValueError:
                pass
        (interim if phase == "commentary" else final).append(b["text"])
    return "\n".join(final), "\n".join(interim)


def visible_content(msg):
    return public_texts(msg)[0]


TOOL_LABELS = {
    "bash": "执行命令",
    "powershell": "执行命令",
    "commandExecution": "执行命令",
    "read": "读取文件",
    "write": "写入文件",
    "edit": "编辑文件",
    "fileChange": "修改文件",
    "grep": "搜索内容",
    "find": "查找文件",
    "ls": "列出目录",
    "web_search": "联网搜索",
    "webSearch": "联网搜索",
    "fetch": "抓取网页",
    "tool_search": "检索工具",
    "imageView": "查看图片",
    "imageGeneration": "生成图片",
    "collabAgentToolCall": "协作代理",
    "subAgentActivity": "子代理",
}


TOOL_SHORT_LABELS = {
    "bash": "运行",
    "powershell": "运行",
    "commandExecution": "运行",
    "read": "读取",
    "write": "写入",
    "edit": "编辑",
    "fileChange": "修改",
    "grep": "搜索",
    "find": "查找",
    "ls": "列目录",
    "web_search": "搜网",
    "webSearch": "搜网",
    "fetch": "抓取",
    "tool_search": "检索",
    "imageView": "看图",
    "imageGeneration": "生图",
    "collabAgentToolCall": "协作",
    "subAgentActivity": "子代理",
}


def tool_label(tool):
    return TOOL_LABELS.get(tool) or brief(tool or "", 32) or "工具"


def tool_short_label(tool):
    return TOOL_SHORT_LABELS.get(tool) or brief(tool or "", 20) or "工具"


def tool_target(tool, args):
    if not isinstance(args, dict):
        return ""
    changes = args.get("changes")
    if isinstance(changes, list) and changes:
        paths = [
            c.get("path")
            for c in changes
            if isinstance(c, dict) and isinstance(c.get("path"), str) and c.get("path").strip()
        ]
        if paths:
            summary = paths[0] if len(paths) == 1 else f"{paths[0]} 等 {len(paths)} 个文件"
            return brief(summary, 60)
    keys = (
        ("command", "path", "file_path", "pattern", "query", "url")
        if tool in ("bash", "powershell", "commandExecution")
        else ("pattern", "path", "file_path", "query", "command", "url")
        if tool in ("grep", "find")
        else ("path", "file_path", "command", "pattern", "query", "url", "prompt")
    )
    for k in keys:
        value = args.get(k)
        if isinstance(value, str) and value.strip():
            return brief(value, 60)
    return ""


def tool_desc(tool, args):
    label = tool_label(tool)
    target = tool_target(tool, args)
    return f"{label} {target}".strip()


def format_duration_ms(ms):
    if type(ms) not in (int, float) or ms < 0:
        return ""
    secs = ms / 1000.0
    if secs < 10:
        return f"{secs:.1f}s"
    if secs < 60:
        return f"{int(round(secs))}s"
    mins, rem = divmod(int(round(secs)), 60)
    return f"{mins}m{rem:02d}s"


def compact_tokens(value):
    if type(value) is not int or value < 0:
        return "未上报"
    if value < 1000:
        return str(value)
    if value < 1_000_000:
        text = f"{value / 1000:.1f}"
        return (text[:-2] if text.endswith(".0") else text) + "k"
    text = f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".")
    return text + "M"


def progress_bar(done, total, *, width=10, active=False):
    """生成轻盈等宽细线进度条与百分比，仅在存在明确总数时使用。"""
    if type(total) is not int or total <= 0 or type(done) is not int:
        return "", 0
    clamped = max(0, min(done, total))
    pct = int(round(clamped * 100 / total))
    filled = int(round(clamped * width / total))
    if clamped > 0 and filled == 0:
        filled = 1
    elif clamped < total and filled == width:
        filled = width - 1
    in_flight = 1 if (active and clamped < total and filled < width) else 0
    rest = width - filled - in_flight
    return ("━" * filled) + ("╸" * in_flight) + ("─" * rest), pct


def context_summary(usage, *, estimated_after=None, width=10):
    """格式化 Pi 返回的 contextUsage，返回统一展示结构；数据不足时返回 None。"""
    if not isinstance(usage, dict):
        return None
    window = usage.get("contextWindow")
    if type(window) is not int or window <= 0:
        return None
    tokens = usage.get("tokens")
    raw_pct = usage.get("percent")
    estimated = False
    if type(tokens) is not int or tokens < 0:
        if type(estimated_after) is int and estimated_after >= 0:
            tokens = estimated_after
            raw_pct = tokens * 100 / window
            estimated = True
        else:
            win_text = compact_tokens(window)
            return {
                "bar": "─" * width,
                "percent": None,
                "percent_text": "待更新",
                "tokens": None,
                "window": window,
                "high": False,
                "estimated": False,
                "compact_line": f"已压缩（待下轮更新） / {win_text}",
                "detail_line": f"已压缩（待下轮更新） / {window:,}",
            }
    if type(raw_pct) in (int, float) and raw_pct >= 0:
        pct_val = float(raw_pct)
    else:
        pct_val = tokens * 100.0 / window
    pct_int = max(0, int(round(pct_val)))
    pct_text = "<1%" if (tokens > 0 and pct_val < 1.0) else f"{pct_int}%"
    bar, _ = progress_bar(min(tokens, window), window, width=width)
    prefix = "~" if estimated else ""
    win_compact = compact_tokens(window)
    tok_compact = compact_tokens(tokens)
    high = pct_val >= 80.0
    warn = "⚠ " if high else ""
    suffix = "（压缩后估算）" if estimated else ""
    return {
        "bar": bar,
        "percent": pct_val,
        "percent_text": prefix + pct_text,
        "tokens": tokens,
        "window": window,
        "high": high,
        "estimated": estimated,
        "compact_line": f"{warn}{prefix}{pct_text} ({prefix}{tok_compact}/{win_compact}){suffix}",
        "detail_line": f"{warn}{prefix}{pct_text} ({prefix}{tokens:,} / {window:,}){suffix}",
    }


_SUMMARY_BOUNDARY = re.compile(r"[\s\S]*[。！？\n]|[\s\S]*[.!?](?=\s)")


class PublicSummaryFilter:
    """对模型公开思考摘要做句末边界截取与节流，避免在片段边界泄露半截凭据或高频刷屏。"""

    def __init__(self, interval_ms: int = 1250):
        self.interval_ms = interval_ms
        self.key = ""
        self.text = ""
        self.published = ""
        self.last = 0.0

    def reset(self) -> None:
        self.key = ""
        self.text = ""
        self.published = ""
        self.last = 0.0

    def accept_delta(
        self, key: str, delta: str, *, now_ms: float | None = None
    ) -> str | None:
        if not isinstance(delta, str) or not delta:
            return None
        if now_ms is None:
            now_ms = time.monotonic() * 1000.0
        if key != self.key:
            self.reset()
            self.key = key
        self.text = (self.text + delta)[:4096]
        if now_ms - self.last < self.interval_ms:
            return None
        match = _SUMMARY_BOUNDARY.match(self.text)
        if not match:
            return None
        display = match.group(0)
        if not display.strip() or self.published == display:
            return None
        self.last = now_ms
        self.published = display
        return display

    def accept_done(self, key: str, text: str, *, now_ms: float | None = None) -> str | None:
        if not isinstance(text, str) or not text.strip():
            return None
        if now_ms is None:
            now_ms = time.monotonic() * 1000.0
        if key != self.key:
            self.reset()
            self.key = key
        self.text = text[:4096]
        if self.published == self.text:
            return None
        self.last = now_ms
        self.published = self.text
        return self.text


def format_reset_time(ts, *, now=None) -> str:
    """将重置时间戳格式化为相对倒计时 + 本地时间，例如 '2h15m 后 (18:30)'。"""
    if type(ts) is not int or ts <= 0:
        return ""
    cur = time.time() if now is None else now
    diff = int(ts - cur)
    local_s = time.strftime("%m-%d %H:%M", time.localtime(ts))
    if diff <= 0:
        return f"即将重置 ({local_s})"
    mins = (diff + 59) // 60
    if mins < 60:
        rel = f"{mins}m 后"
    elif mins < 24 * 60:
        h, m = divmod(mins, 60)
        rel = f"{h}h{m:02d}m 后" if m else f"{h}h 后"
    else:
        d, rem_m = divmod(mins, 24 * 60)
        h = rem_m // 60
        rel = f"{d}天{h}h 后" if h else f"{d}天 后"
    return f"{rel} ({local_s})"


def quota_summary(quota, *, now=None) -> dict | None:
    """将 Codex / Agy 账户额度结构格式化为控制台与详情面板可用的统一摘要。"""
    if not isinstance(quota, dict):
        return None
    windows = quota.get("windows") or []
    credits = quota.get("credits") if isinstance(quota.get("credits"), dict) else None
    err = quota.get("error") or ""
    if not windows and not credits and not err:
        return None

    compact_parts = []
    grouped_parts: dict[str, list[str]] = {}
    group_order: list[str] = []
    detail_rows = []
    for w in windows:
        if not isinstance(w, dict):
            continue
        rem = w.get("remainingPercent")
        if type(rem) is not int:
            continue
        label = str(w.get("label") or "额度")
        short = str(w.get("short_label") or label)
        part = f"{short} 剩 {rem}%"
        compact_parts.append(part)
        grp = short.split(" ", 1)[0] if " " in short else ""
        if grp not in grouped_parts:
            grouped_parts[grp] = []
            group_order.append(grp)
        grouped_parts[grp].append(part)
        bar, _ = progress_bar(rem, 100, width=10)
        reset_s = format_reset_time(w.get("resetsAt"), now=now)
        val = f"{bar} 剩 {rem}%"
        if reset_s:
            val += f" · {reset_s}"
        detail_rows.append((label, val))

    credit_part = ""
    if credits:
        if credits.get("unlimited"):
            credit_part = "Credits 无限"
            compact_parts.append(credit_part)
            detail_rows.append(("Credits 余额", "无限"))
        elif credits.get("hasCredits") and credits.get("balance") is not None:
            bal = str(credits["balance"]).strip()
            credit_part = f"余额 {bal}"
            compact_parts.append(credit_part)
            detail_rows.append(("Credits 余额", bal))

    compact_lines = []
    for grp in group_order:
        items = grouped_parts[grp]
        if len(items) <= 3:
            compact_lines.append(" · ".join(items))
        else:
            for i in range(0, len(items), 2):
                compact_lines.append(" · ".join(items[i : i + 2]))
    if credit_part:
        if (
            len(group_order) == 1
            and len(grouped_parts[group_order[0]]) <= 2
            and len(compact_lines) == 1
        ):
            compact_lines[0] = f"{compact_lines[0]} · {credit_part}"
        else:
            compact_lines.append(credit_part)

    return {
        "compact_line": " · ".join(compact_parts),
        "compact_lines": compact_lines,
        "rows": detail_rows,
        "plan": str(quota.get("planType") or ""),
        "ordinary_allowed": quota.get("ordinaryAllowed"),
        "error": str(err),
    }
