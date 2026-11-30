"""Index only saved Pi JSONL files whose header matches an exact authorized cwd."""

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .config import Project, Refused
from .text import brief, compact_tokens, tool_desc, visible_content


@dataclass(frozen=True)
class Saved:
    project: Project
    file: Path
    sid: str
    title: str
    last: str
    modified: float
    signature: str
    nodes: tuple


def sig(st):
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def inspect(project, file):
    if (
        file.parent != project.sessions
        or file.suffix != ".jsonl"
        or file.resolve() != file
    ):
        raise Refused("会话不在已授权的会话目录。")
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_size > 64 * 1024 * 1024
        ):
            raise Refused("无法安全预览此会话（非普通文件或超过 64 MiB）。")
        h = json.loads(f.readline(65536))
        if (
            h.get("type") != "session"
            or h.get("cwd") != str(project.root)
            or not isinstance(h.get("id"), str)
        ):
            raise Refused("会话的原工作目录与所选项目不符。")
        name = ""
        first = ""
        nodes = {}
        tool_calls = {}
        leaf = None
        while line := f.readline(8 * 1024 * 1024 + 1):
            if len(line) > 8 * 1024 * 1024:
                raise Refused("会话含过长记录。")
            if not line.strip():
                continue
            e = json.loads(line)
            key = e.get("id")
            kind = e.get("type")
            if not isinstance(key, str):
                continue
            text = ""
            if kind == "session_info" and isinstance(e.get("name"), str):
                name = brief(e["name"], 90)
            if kind == "message":
                m = e.get("message")
                if not isinstance(m, dict):
                    m = {}
                role = m.get("role")
                kind = {"user": "你", "assistant": "Pi", "toolResult": "工具"}.get(
                    role, ""
                )
                if role == "assistant" and isinstance(m.get("content"), list):
                    for part in m["content"]:
                        if (
                            isinstance(part, dict)
                            and part.get("type") == "toolCall"
                            and isinstance(part.get("id"), str)
                        ):
                            tool_calls[part["id"]] = (
                                part.get("name") or "",
                                part.get("arguments")
                                if isinstance(part.get("arguments"), dict)
                                else None,
                            )
                if kind == "工具":
                    call_id = m.get("toolCallId")
                    call = tool_calls.get(call_id) if isinstance(call_id, str) else None
                    tname = (call[0] if call else "") or m.get("toolName") or ""
                    targs = call[1] if call else None
                    mark = "✗" if m.get("isError") else "✓"
                    text = f"{mark} {tool_desc(tname, targs)}"
                elif kind:
                    text = brief(visible_content(m), 100)
                if kind == "你" and not first:
                    first = text
            elif kind == "compaction":
                kind = "压缩"
                before = e.get("tokensBefore")
                text = (
                    f"上下文压缩（压缩前 {compact_tokens(before)} tokens）"
                    if type(before) is int and before > 0
                    else "上下文压缩"
                )
            elif kind == "branch_summary":
                kind = "摘要"
                text = "分支摘要"
            elif kind == "model_change":
                provider = e.get("provider")
                model_id = e.get("modelId")
                if isinstance(provider, str) and isinstance(model_id, str) and provider and model_id:
                    kind = "模型"
                    text = brief(f"切换为 {provider} / {model_id}", 80)
            children = nodes.get(e.get("parentId"))
            if children:
                children[3] += 1
            nodes[key] = [e.get("parentId"), kind, text, 0]
            leaf = key
        if sig(os.fstat(fd)) != sig(st):
            raise Refused("会话正在更新，请刷新。")
    chain = []
    seen = set()
    last = ""
    while leaf in nodes and leaf not in seen:
        seen.add(leaf)
        parent, kind, text, n = nodes[leaf]
        if text:
            if not last and kind in ("你", "Pi"):
                last = text
            if len(chain) < 36:
                chain.append(f"{kind}：{text}" + ("（分支点）" if n > 1 else ""))
        leaf = parent
    return Saved(
        project,
        file,
        h["id"],
        name or first or "未命名会话",
        last,
        st.st_mtime,
        sig(st),
        tuple(reversed(chain)),
    )


class Catalog:
    def __init__(self):
        self.cache = {}

    def list(self, projects, query=""):
        out = []
        keep = {}
        for p in projects:
            if p.sessions.resolve() != p.sessions:
                continue
            for file in p.sessions.glob("*.jsonl"):
                try:
                    s = self.cache.get((p.name, file))
                    if not s or s.signature != sig(file.lstat()):
                        s = inspect(p, file)
                    keep[p.name, file] = s
                    if query.casefold() in s.title.casefold():
                        out.append(s)
                except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                    continue
        self.cache = keep
        return sorted(out, key=lambda s: (-s.modified, s.project.name, str(s.file)))

    def by_id(self, project, sid):
        hits = [s for s in self.list([project]) if s.sid == sid]
        if len(hits) != 1:
            raise Refused("该项目下找不到唯一的已保存会话。")
        return hits[0]
