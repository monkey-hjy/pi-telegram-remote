import json
import re

# Best effort at the display boundary; not a replacement for an isolated account.
PRIVATE = re.compile(
    r"-----BEGIN [^\n]*PRIVATE KEY-----.*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
SECRET = re.compile(
    r'(?i)\b(?:\d{6,14}:[A-Za-z0-9_-]{25,}|sk-[A-Za-z0-9_-]{10,}|(?:ghp_|github_pat_)[A-Za-z0-9_]{10,}|AKIA[A-Z0-9]{16}|Bearer\s+[A-Za-z0-9._~+/=-]+)|\b(?:password|api[_-]?key|access[_-]?token|bot[_-]?token|secret)\s*["\']?\s*[:=]\s*["\']?[^\s,;"\']+',
    re.IGNORECASE,
)
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def clean(text):
    return CONTROL.sub(
        "", SECRET.sub("[已脱敏]", PRIVATE.sub("[已脱敏]", str(text).replace("\r", "")))
    )


def brief(text, n=90):
    return " ".join(clean(text).split())[:n]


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
    "read": "读取文件",
    "write": "写入文件",
    "edit": "编辑文件",
    "grep": "搜索内容",
    "find": "查找文件",
    "ls": "列出目录",
    "web_search": "联网搜索",
    "fetch": "抓取网页",
    "tool_search": "检索工具",
}


def tool_label(tool):
    return TOOL_LABELS.get(tool) or brief(tool or "", 32) or "工具"


def tool_target(tool, args):
    if not isinstance(args, dict):
        return ""
    keys = (
        ("command", "path", "file_path", "pattern", "query", "url")
        if tool in ("bash", "powershell")
        else ("pattern", "path", "file_path", "query", "command", "url")
        if tool in ("grep", "find")
        else ("path", "file_path", "command", "pattern", "query", "url")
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
    """生成等宽块状进度条与百分比，仅在存在明确总数时使用。"""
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
    return ("█" * filled) + ("▓" * in_flight) + ("░" * rest), pct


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
                "bar": "░" * width,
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
