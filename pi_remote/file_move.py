"""A move is one transaction with two independently authorized path endpoints."""

import contextlib
import hashlib
import os
import sqlite3
import uuid
from dataclasses import replace
from pathlib import Path

from . import file_access as fs
from .config import Refused

MAX_CROSS = 32 * 1024 * 1024
CHUNK = 256 * 1024


def cross_volume(source, dest):
    def parent_mount(p):
        return dict(p.anchors)[Path(p.path).parent].rsplit(":", 1)[-1]

    return parent_mount(source) != parent_mount(dest)


def preflight(cfg, project, source):
    path = Path(source.path)
    dst = Path(source.req.destination)
    if dst == path or (source.is_dir and fs.denied_within(dst, path)):
        raise Refused("源和目标相同，或目标在源目录内部。")
    dest = fs.preflight(cfg, project, fs.Request(str(dst), "move_in"))
    src_id = dict(source.anchors)[path]
    parent_id = dict(source.anchors)[path.parent]
    if src_id.rsplit(":", 1)[-1] != parent_id.rsplit(":", 1)[-1]:
        raise Refused("不能移动挂载点。")
    if cross_volume(source, dest):
        if source.is_dir:
            raise Refused("跨卷只支持普通文件，不递归复制目录。")
        if source.stamp[2] > MAX_CROSS:
            raise Refused("跨卷移动上限为 32 MiB；请在本机处理更大的文件。")
        reading = fs.preflight(cfg, project, replace(source.req, op="read"))
        if reading.anchors != source.anchors:
            raise Refused("源文件已改变。")
    return dest


def _copy_verified(src, dst, size):
    read_hash = hashlib.sha256()
    written = 0
    while written < size:
        chunk = os.read(src, min(CHUNK, size - written))
        if not chunk:
            raise Refused("复制时源文件变短；未移走原文件。")
        read_hash.update(chunk)
        remaining = memoryview(chunk)
        while remaining:
            n = os.write(dst, remaining)
            if n <= 0:
                raise OSError("short write")
            remaining = remaining[n:]
        written += len(chunk)
    os.fsync(dst)
    os.lseek(dst, 0, os.SEEK_SET)
    check = hashlib.sha256()
    while chunk := os.read(dst, CHUNK):
        check.update(chunk)
    if check.digest() != read_hash.digest():
        raise Refused("跨卷复制校验失败，未移走原文件。")


def execute(
    cfg,
    project,
    db,
    source,
    dest,
    manifest=None,
    *,
    fully_authorized=False,
    trash_root=None,
):
    path = Path(source.path)
    dst = Path(dest.path)
    with (
        fs.opened(cfg, project, source.req) as (s, parent, fd),
        fs.opened(cfg, project, dest.req) as (d, outdir, _),
    ):
        fs.same(source, s)
        fs.same(dest, d)
        if source.req.destination != dest.path:
            raise Refused("目标与批准的移动请求不一致。")
        if (
            os.fstat(fd).st_mode & 0o111
            and not s.is_dir
            and not fs.within(dst, project.root)
        ):
            raise Refused("不向工作区外转移可执行文件。")
        if cross_volume(s, d):
            if s.is_dir or s.stamp[2] > MAX_CROSS:
                raise Refused("跨卷不支持此目录或文件大小。")
            tmp = ".pi-remote-move-" + uuid.uuid4().hex
            with fs.opened(cfg, project, replace(s.req, op="read")) as (rd, _, reader):
                if rd.anchors != s.anchors:
                    raise Refused("源文件已改变。")
                copyfd = os.open(
                    tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=outdir
                )
                try:
                    _copy_verified(reader, copyfd, s.stamp[2])
                    fs.check_name(parent, path.name, fd)
                    if fs.stamp(os.fstat(fd), fs.fdid(fd), True) != s.stamp:
                        raise Refused("复制期间源文件发生变化，未移走。")
                    fs.same(d, fs.preflight(cfg, project, d.req))
                    fs.check_name(outdir, tmp, copyfd)
                    fs.rename_new(outdir, tmp, outdir, dst.name)
                    copied = fs.stamp(os.fstat(copyfd), fs.fdid(copyfd), True)
                finally:
                    os.close(copyfd)
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(tmp, dir_fd=outdir)
            # Published destination first. Only the originally approved inode may then enter trash.
            try:
                reading_dest = replace(d.req, op="read")
                with fs.opened(cfg, project, reading_dest) as (received, _, copyfd):
                    if (
                        received.anchors[:-1] != d.anchors
                        or fs.stamp(os.fstat(copyfd), fs.fdid(copyfd), True) != copied
                    ):
                        raise Refused("目标已变化")
                original = replace(s, req=replace(s.req, op="trash", destination=None))
                notice, _, _ = fs.execute(
                    cfg, project, db, original, trash_root=trash_root
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise Refused(
                    "目标已复制，但原文件移出未确认。请核实两处，勿重试。"
                ) from exc
            result = "跨卷移动已完成；原文件" + notice
            return result, result, None
        info = None
        if s.is_dir:
            info = fs.tree_info(cfg, project, path, fd, destination=dst)
            if not fully_authorized and info != manifest:
                raise Refused("目录内容或批准范围已改变。")
        obj = fs.fdid(fd)
        fs.check_name(parent, path.name, fd)
        if fs.stamp(os.fstat(fd), obj, True) != s.stamp:
            raise Refused("移动前源对象已改变。")
        fs.same(s, fs.preflight(cfg, project, s.req))
        fs.same(d, fs.preflight(cfg, project, d.req))
        fs.rename_new(parent, path.name, outdir, dst.name)
        try:
            valid = fs.named_id(outdir, dst.name) == obj
            if valid and s.is_dir:
                valid = fs.tree_info(cfg, project, path, fd, destination=dst) == info
        except (OSError, ValueError):
            valid = False
        if not valid:
            # Never rename an unrelated replacement back over the source.
            try:
                fs.check_name(outdir, dst.name, fd)
                fs.rename_new(outdir, dst.name, parent, path.name)
            except (OSError, ValueError):
                raise Refused(
                    "移动后对象发生变化。请核实源和目标，不自动重试。"
                ) from None
            raise Refused("目录内容变化，已退回原位置。")
        return "已移动到 " + str(dst), "已移动到 " + str(dst), None
