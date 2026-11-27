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
