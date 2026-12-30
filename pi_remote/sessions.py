"""Index saved Pi, Codex, and Agy sessions whose cwd matches an exact authorized project."""

import asyncio
import hashlib
import json
import os
import sqlite3
import stat
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .agy import list_agy_sessions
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
    backend: str = "pi"


@dataclass(frozen=True)
class _CodexEntry:
    signature: str
    root: Path
    sid: str
    metadata: tuple = ()
    saved: Saved | None = None


def sig(st):
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def _open_safe_jsonl(file: Path):
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    f = os.fdopen(fd, "rb")
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_size > 64 * 1024 * 1024
        ):
            raise Refused("无法安全预览此会话（非普通文件或超过 64 MiB）。")
        return f, fd, st
    except BaseException:
        f.close()
        raise


def inspect(project, file):
    if (
        file.parent != project.sessions
        or file.suffix != ".jsonl"
        or file.resolve() != file
    ):
        raise Refused("会话不在已授权的会话目录。")
    f, fd, st = _open_safe_jsonl(file)
    with f:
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
                            tool_calls[part["id"]] = tool_desc(part.get("name") or "", part.get("arguments"))
                if kind == "工具":
                    call_id = m.get("toolCallId")
                    call = tool_calls.get(call_id) if isinstance(call_id, str) else None
                    mark = "✗" if m.get("isError") else "✓"
                    text = f"{mark} {call or tool_desc(m.get('toolName') or '', None)}"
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
        backend="pi",
    )


def _codex_db_meta(codex_home: Path, *, sid: str = "") -> dict[str, dict]:
    """只读读取 Codex 本地 state_*.sqlite 中的线程标题与归档标记。"""
    out: dict[str, dict] = {}
    if not codex_home.is_dir():
        return out
    dbs = []
    for path in codex_home.glob("state_*.sqlite"):
        version = path.stem.removeprefix("state_")
        if version.isascii() and version.isdigit() and not path.is_symlink() and path.is_file():
            dbs.append((int(version), path))
    # Newer schemas take precedence. Ignore links before limiting the search
    # so they cannot displace the current and previous database versions.
    for _, db_path in sorted(dbs, reverse=True)[:2]:
        try:
            conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0.5)
        except sqlite3.Error:
            continue
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
            want = [c for c in ("id", "name", "title", "first_user_message", "archived") if c in cols]
            if "id" not in want:
                continue
            sql = f"SELECT {', '.join(want)} FROM threads"
            rows = (
                conn.execute(sql + " WHERE id=?", (sid,))
                if sid
                else conn.execute(sql)
            )
            for row in rows:
                rec = dict(zip(want, row))
                tid = rec.get("id")
                if isinstance(tid, str) and tid and tid not in out:
                    out[tid] = rec
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    return out


def _codex_text_parts(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    texts = []
    for part in content:
        if (isinstance(part, dict) and part.get("type") in ("input_text", "output_text", "text")
                and isinstance(part.get("text"), str)):
            texts.append(part["text"])
    return "\n".join(texts)


def _codex_tool_description(call):
    name = call.get("name")
    if not isinstance(name, str) or not name:
        return "工具"
    args = call.get("arguments") or call.get("input")
    if isinstance(args, str):
        with suppress(ValueError, RecursionError):
            args = json.loads(args)
    # A custom call may contain a complete patch or arbitrary text. Never
    # substitute that raw input for a missing structured display target.
    if not isinstance(args, dict):
        args = {}
    if name in ("shell", "shell_command", "exec_command"):
        name = "commandExecution"
        if isinstance(args.get("cmd"), str):
            args = {"command": args["cmd"]}
    elif name == "apply_patch":
        name = "fileChange"
    return tool_desc(name, args)


def _codex_tool_mark(result):
    # Returning text is not confirmation of success. Do not parse command
    # output for status markers or expose the output in the history preview.
    code = result.get("exit_code", result.get("exitCode"))
    status = result.get("status")
    if (
        result.get("is_error") is True or result.get("isError") is True
        or result.get("error") or result.get("success") is False
        or status in ("failed", "error", "declined", "rejected")
        or (type(code) is int and code != 0)
    ):
        return "✗"
    if status in ("cancelled", "canceled", "interrupted", "aborted"):
        return "■"
    if (type(code) is int and code == 0) or result.get("success") is True or status in ("success", "succeeded"):
        return "✓"
    return "•"


def inspect_codex(project: Project, file: Path, codex_home: Path, *, meta_map=None):
    entry = _read_codex({project.root.resolve(): project}, file, codex_home, meta_map)
    if entry.saved is None:
        if entry.root != project.root.resolve():
            raise Refused("会话的原工作目录与所选项目不符。")
        raise Refused("会话已归档。")
    return entry.saved


def _metadata_key(meta):
    if not meta:
        return ()
    # A warm search checks every matching row. Compare fixed-size fingerprints
    # and sanitize only when constructing a preview. Do not retain raw prompts.
    return tuple(
        hashlib.sha256(value.encode("utf-8")).digest() if isinstance(value, str) else None
        for value in (meta.get("name"), meta.get("title"), meta.get("first_user_message"))
    )


def _read_codex(projects, file: Path, codex_home: Path, meta_map) -> _CodexEntry:
    """Match the header and read the body through one validated descriptor."""
    sessions_root = codex_home / "sessions"
    if (
        file.suffix != ".jsonl"
        or file.resolve() != file
        or not file.is_relative_to(sessions_root)
    ):
        raise Refused("会话不在已授权的 Codex 会话目录。")
    f, fd, st = _open_safe_jsonl(file)
    with f:
        head_raw = f.readline(256 * 1024)
        if not head_raw:
            raise Refused("Codex 会话文件为空。")
        h = json.loads(head_raw)
        if h.get("type") != "session_meta" or not isinstance(h.get("payload"), dict):
            raise Refused("不是有效的 Codex 会话文件。")
        payload = h["payload"]
        sid = payload.get("id") or payload.get("session_id")
        cwd = payload.get("cwd")
        if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not Path(cwd).is_absolute():
            raise Refused("Codex 会话头缺少必要标识。")
        root = Path(cwd).resolve()
        project = projects.get(root)
        if meta_map is None:
            meta_map = _codex_db_meta(codex_home, sid=sid)
        meta = meta_map.get(sid, {})
        if project is None or meta.get("archived"):
            if sig(os.fstat(fd)) != sig(st):
                raise Refused("会话正在更新，请刷新。")
            return _CodexEntry(sig(st), root, sid)

        name = ""
        first = ""
        last = ""
        nodes = deque(maxlen=36)
        calls = {}
        while line := f.readline(8 * 1024 * 1024 + 1):
            if len(line) > 8 * 1024 * 1024:
                raise Refused("会话含过长记录。")
            if not line.strip():
                continue
            e = json.loads(line)
            etype = e.get("type")
            pl = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            if etype == "event_msg":
                ev_type = pl.get("type")
                if ev_type == "user_message" and isinstance(pl.get("message"), str):
                    txt = brief(pl["message"], 100)
                    if txt:
                        if not first:
                            first = txt
                        last = txt
                        nodes.append(f"你：{txt}")
                elif ev_type == "agent_message" and isinstance(pl.get("message"), str):
                    txt = brief(pl["message"], 100)
                    if txt:
                        last = txt
                        nodes.append(f"Codex：{txt}")
                elif ev_type == "context_compacted":
                    nodes.append("压缩：上下文压缩")
                elif ev_type in ("thread_name", "session_name") and isinstance(pl.get("name"), str):
                    name = brief(pl["name"], 90)
            elif etype == "response_item":
                rtype = pl.get("type")
                if rtype == "message":
                    role = pl.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    txt = brief(_codex_text_parts(pl.get("content")), 100)
                    if role == "user" and txt:
                        if not first:
                            first = txt
                        last = txt
                        nodes.append(f"你：{txt}")
                    elif role == "assistant" and txt:
                        last = txt
                        nodes.append(f"Codex：{txt}")
                elif rtype in ("function_call", "custom_tool_call"):
                    cid = pl.get("call_id")
                    if isinstance(cid, str) and cid:
                        calls[cid] = _codex_tool_description(pl)
                elif rtype in ("function_call_output", "custom_tool_call_output"):
                    cid = pl.get("call_id")
                    description = calls.pop(cid, "工具") if isinstance(cid, str) else "工具"
                    nodes.append(f"工具：{_codex_tool_mark(pl)} {description}")
            elif etype == "compacted":
                nodes.append("压缩：上下文压缩")
        if sig(os.fstat(fd)) != sig(st):
            raise Refused("会话正在更新，请刷新。")

    if meta:
        if isinstance(meta.get("name"), str) and meta["name"].strip():
            name = brief(meta["name"], 90)
        elif not name and isinstance(meta.get("title"), str) and meta["title"].strip():
            name = brief(meta["title"], 90)
        if not first and isinstance(meta.get("first_user_message"), str):
            first = brief(meta["first_user_message"], 90)
            if not last:
                last = first

    saved = Saved(
        project,
        file,
        sid,
        name or first or "未命名会话",
        last,
        st.st_mtime,
        sig(st),
        tuple(nodes),
        backend="codex",
    )
    return _CodexEntry(saved.signature, root, sid, _metadata_key(meta), saved)


def inspect_agy(
    project: Project,
    file: Path,
    agy_home: Path,
    *,
    sid: str = "",
    title: str = "",
    modified: float = 0.0,
    updated_raw: str = "",
):
    resolved_home = agy_home.resolve()
    resolved_file = file.resolve(strict=False)
    if resolved_file != file or not resolved_file.is_relative_to(resolved_home):
        raise Refused("会话不在已授权的 Agy 会话目录。")
    session_id = sid or file.stem
    if not session_id or session_id != file.stem or session_id in (".", ".."):
        raise Refused("缺少 Agy 会话标识。")
    signature = f"agy:{session_id}:{updated_raw}" if updated_raw and modified > 0 else ""
    mtime = modified
    if file.exists():
        f, _, st = _open_safe_jsonl(file)
        with f:
            signature = sig(st)
            if not mtime:
                mtime = st.st_mtime
    return Saved(
        project,
        file,
        session_id,
        brief(title, 90) or "Agy 会话",
        "",
        mtime,
        signature,
        (),
        backend="agy",
    )


class Catalog:
    def __init__(self):
        self.cache = {}
        self._codex_cache: dict[Path, _CodexEntry] = {}
        self.agy_cache = {}

    def _agy_file(self, cfg, sid: str) -> Path:
        if not sid or Path(sid).name != sid or sid in (".", "..") or "\x00" in sid:
            raise Refused("Agy 返回的会话标识无效。")
        conv = cfg.agy_home / "conversations" / f"{sid}.pb"
        if conv.exists():
            return conv
        return cfg.agy_home / "sessions" / f"{sid}.agy"

    async def list_async(self, projects, query="", *, cfg=None, backend=None):
        projects = list(projects)
        allowed_backends = set(cfg.backends) if cfg else {"pi"}
        if backend:
            allowed_backends &= {backend}
        out = []
        if allowed_backends.intersection(("pi", "codex")):
            out = await asyncio.to_thread(
                self.list, projects, query, cfg=cfg, backend=backend, include_agy_cache=False
            )
        if "agy" in allowed_backends and cfg is not None:
            rows = await list_agy_sessions(cfg, projects, query)
            new_agy = {}
            for row in rows:
                p = row["project"]
                sid = row["sid"]
                s = inspect_agy(
                    p,
                    self._agy_file(cfg, sid),
                    cfg.agy_home,
                    sid=sid,
                    title=row["title"],
                    modified=row["modified"],
                    updated_raw=row["updated_raw"],
                )
                new_agy[(p.name, sid)] = s
                out.append(s)
            names = {p.name for p in projects}
            self.agy_cache = {
                key: s for key, s in self.agy_cache.items()
                if key[0] not in names or query.casefold() not in s.title.casefold()
            }
            self.agy_cache.update(new_agy)
        return sorted(out, key=lambda s: (-s.modified, s.project.name, str(s.file)))

    def list(self, projects, query="", *, cfg=None, backend=None, include_agy_cache=True):
        projects = list(projects)
        out = []
        keep = {}
        allowed_backends = set(cfg.backends) if cfg else {"pi"}
        if backend:
            allowed_backends &= {backend}

        if "pi" in allowed_backends:
            for p in projects:
                if p.sessions.resolve() != p.sessions:
                    continue
                for file in p.sessions.glob("*.jsonl"):
                    try:
                        s = self.cache.get(("pi", p.name, file))
                        if not s or s.project != p or s.signature != sig(file.lstat()):
                            s = inspect(p, file)
                        keep["pi", p.name, file] = s
                        if query.casefold() in s.title.casefold():
                            out.append(s)
                    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                        continue

        if "codex" in allowed_backends and cfg is not None:
            codex_keep = {}
            codex_sessions = cfg.codex_home / "sessions"
            has_codex_dir = False
            with suppress(OSError):
                has_codex_dir = (
                    codex_sessions.is_dir() and codex_sessions.resolve() == codex_sessions
                )
            if has_codex_dir:
                proj_by_root = {p.root.resolve(): p for p in projects}
                meta_map = _codex_db_meta(cfg.codex_home)
                for file in codex_sessions.rglob("rollout-*.jsonl"):
                    try:
                        entry = self._codex_cache.get(file)
                        if entry is not None and entry.signature == sig(file.lstat()):
                            project = proj_by_root.get(entry.root)
                            meta = meta_map.get(entry.sid, {})
                            if project is None or meta.get("archived"):
                                # Never reuse a preview outside its project or after archival.
                                codex_keep[file] = _CodexEntry(entry.signature, entry.root, entry.sid)
                                continue
                            if (entry.saved is None or entry.saved.project != project
                                    or _metadata_key(meta) != entry.metadata):
                                entry = None
                        else:
                            entry = None
                        if entry is None:
                            entry = _read_codex(proj_by_root, file, cfg.codex_home, meta_map)
                        codex_keep[file] = entry
                        matched = entry.saved
                        if matched and query.casefold() in matched.title.casefold():
                            out.append(matched)
                    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                        continue
            self._codex_cache = codex_keep

        if include_agy_cache and "agy" in allowed_backends and self.agy_cache:
            by_name = {p.name: p for p in projects}
            for (pname, _), s in self.agy_cache.items():
                if (by_name.get(pname) == s.project and s.file.is_relative_to(cfg.agy_home)
                        and query.casefold() in s.title.casefold()):
                    out.append(s)

        if "pi" in allowed_backends:
            self.cache = keep
        return sorted(out, key=lambda s: (-s.modified, s.project.name, str(s.file)))

    def by_id(self, project, sid, *, cfg=None, backend=None):
        if cfg is not None and "agy" in cfg.backends and backend in (None, "agy"):
            items = asyncio.run(self.list_async([project], cfg=cfg, backend=backend))
        else:
            items = self.list([project], cfg=cfg, backend=backend)
        hits = [s for s in items if s.sid == sid]
        if len(hits) != 1:
            raise Refused("该项目下找不到唯一的已保存会话。")
        return hits[0]
