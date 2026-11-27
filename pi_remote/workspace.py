"""Small, bounded tools; no shell, filesystem-wide search or executable plugins."""

import contextlib
import difflib
import hashlib
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import PurePosixPath

from .config import Refused, linked_worktree
from .text import CONTROL, PRIVATE, SECRET, clean

MAX_FILE = 128 * 1024
DENY = {
    "node_modules",
    "__pycache__",
    "vendor",
    "dist",
    "build",
    "credentials",
    "secrets",
    "auth.json",
    "models.json",
    "config.toml",
    "id_rsa",
    "id_ed25519",
    "shadow",
    "passwd",
}


def allowed(s):
    v = s.casefold()
    return (
        bool(s)
        and not s.startswith(".")
        and not CONTROL.search(s)
        and not ("\n" in s or "\t" in s or "\\" in s)
        and v not in DENY
        and not any(
            x in v
            for x in ("credential", "secret", "token", "private_key", "private-key")
        )
        and not v.endswith(
            (
                ".pem",
                ".key",
                ".p12",
                ".pfx",
                ".kdbx",
                ".env",
                ".sqlite",
                ".sqlite3",
                ".db",
                ".jsonl",
            )
        )
    )


def parts(path, *, directory=False):
    if not isinstance(path, str) or len(path) > 512:
        raise Refused("路径无效。")
    if directory and path in (".", ""):
        return []
    if PurePosixPath(path).is_absolute() or not all(
        allowed(s) for s in path.split("/")
    ):
        raise Refused("仅支持项目内非隐藏的普通文件；敏感路径禁止访问。")
    return path.split("/")


@contextlib.contextmanager
def subdir(root, names):
    if root.resolve() != root:
        raise Refused("项目目录已改变。")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for name in names:
            nxt = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


def read_at(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_FILE:
            raise Refused("拒绝链接、设备或大文件。")
        raw = f.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE or b"\x00" in raw:
        raise Refused("仅支持小型 UTF-8 文本文件。")
    text = raw.decode("utf-8")
    if PRIVATE.search(text) or SECRET.search(text):
        raise Refused("文件含疑似密钥，不发送也不编辑。")
    return text, st


def browse(project, tool, req):
    names = parts(req.get("path", "."), directory=tool == "list")
    with subdir(project.root, names if tool == "list" else names[:-1]) as fd:
        if tool == "list":
            with os.scandir(fd) as it:
                result = []
                for ent in it:
                    if (
                        allowed(ent.name)
                        and not ent.is_symlink()
                        and (
                            ent.is_dir(follow_symlinks=False)
                            or ent.is_file(follow_symlinks=False)
                        )
                    ):
                        result.append(
                            ent.name
                            + ("/" if ent.is_dir(follow_symlinks=False) else "")
                        )
                    if len(result) >= 200:
                        break
            return "\n".join(sorted(result))[:6000] or "（空）"
        text, _ = read_at(fd, names[-1])
        start = req.get("line", 1)
        if type(start) != int or start < 1:
            raise Refused("行号无效。")
        return (
            clean(
                "\n".join(
                    f"{i}: {v}"
                    for i, v in enumerate(
                        text.splitlines()[start - 1 : start + 119], start
                    )
                )
            )[:9000]
            or "（没有更多行）"
        )


@dataclass(frozen=True)
class Edit:
    path: str
    digest: str
    after: str
    diff: str


def prepare(project, req):
    if not project.writable or not linked_worktree(project.root):
        raise Refused("该目录不是已授权的隔离 worktree。")
    names = parts(req.get("path"))
    old = req.get("old")
    new = req.get("new")
    if (
        not isinstance(old, str)
        or not isinstance(new, str)
        or not old
        or old == new
        or max(len(old), len(new)) > 4000
    ):
        raise Refused("仅支持小段、唯一的原文替换。")
    with subdir(project.root, names[:-1]) as fd:
        text, _ = read_at(fd, names[-1])
    if text.count(old) != 1:
        raise Refused("旧文本必须恰好匹配一处。")
    after = text.replace(old, new, 1)
    if (
        len(after.encode()) > MAX_FILE
        or PRIVATE.search(after)
        or SECRET.search(after)
        or CONTROL.search(new)
        or "\r" in new
    ):
        raise Refused("改动含敏感内容、控制字符或超过大小限制。")
    diff = "".join(
        difflib.unified_diff(
            text.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile="当前",
            tofile="拟议",
            n=2,
        )
    )
    # Exact old/new JSON ensures e.g. a changed trailing newline is visible when reviewing.
    import json

    diff += "\n精确替换：" + json.dumps({"old": old, "new": new}, ensure_ascii=False)
    if len(diff.encode("utf-16-le")) // 2 > 2800:
        raise Refused("差异过长，不能完整审批。请拆成更小的修改。")
    return Edit(req["path"], hashlib.sha256(text.encode()).hexdigest(), after, diff)


def apply(project, plan):
    if not project.writable or not linked_worktree(project.root):
        raise Refused("写入权限已失效。")
    names = parts(plan.path)
    with subdir(project.root, names[:-1]) as fd:
        before, st = read_at(fd, names[-1])
        name = ".pi-remote-" + secrets.token_hex(12)
        if hashlib.sha256(before.encode()).hexdigest() != plan.digest:
            raise Refused("审批期间文件已改变，须重新申请。")
        tmp = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        try:
            with os.fdopen(tmp, "wb") as f:
                f.write(plan.after.encode())
                f.flush()
                os.fchmod(f.fileno(), st.st_mode & 0o777)
                os.fsync(f.fileno())
            now = os.stat(names[-1], dir_fd=fd, follow_symlinks=False)
            if (now.st_dev, now.st_ino, now.st_ctime_ns) != (
                st.st_dev,
                st.st_ino,
                st.st_ctime_ns,
            ):
                raise Refused("写入前文件发生变化。")
            os.replace(name, names[-1], src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass
