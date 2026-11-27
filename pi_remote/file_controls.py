"""Owner-only file permission UI. Callback data contains only opaque panel tokens."""

import os
import secrets
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from . import file_access as fs
from . import file_move, presentation
from .config import Refused
from .telegram import TelegramError
from .ui import Button as B
from .ui import paginate


@dataclass(frozen=True)
class Endpoint:
    plan: fs.Plan
    workspace: bool
    permission: int | None

    @property
    def covered(self):
        return self.workspace or self.permission is not None


@dataclass
class Ticket:
    run_id: str
    endpoints: tuple[Endpoint, ...]
    expiry: float
    scope: tuple
    card: int = 0
    remember: tuple | None = None
    manifest: tuple | None = None

    @property
    def plan(self):
        return self.endpoints[0].plan

    @property
    def needs_preview(self):
        return (
            self.plan.is_dir
            and self.plan.req.op in ("trash", "move")
            and not all(e.covered for e in self.endpoints)
        )

    @property
    def paths(self):
        return " → ".join(e.plan.path for e in self.endpoints)


class FileControls:
    def __init__(self, bridge):
        self.b = bridge

    def scope(self):
        return fs.scope_key(self.b.scope, self.b.project)

    async def begin(self, rid, args, deadline):
        b = self.b
        r = b.run
        now = time.monotonic()
        if now >= deadline or len(b.authorized) >= 32:
            raise Refused("请求过期或在途工具过多。")
        req = fs.request(b.project, args)
        scope = self.scope()
        rows = b.db.file_permissions(scope)
        source = fs.preflight(b.cfg, b.project, req)
        self.check_grant_roots(source, rows)
        plans = [source]
        if req.op == "move":
            plans.append(file_move.preflight(b.cfg, b.project, source))
        endpoints = tuple(
            Endpoint(p, fs.auto_workspace(b.project, p), fs.matching(rows, p))
            for p in plans
        )
        a = Ticket(r.id, endpoints, deadline, scope)
        if all(e.covered for e in endpoints):
            nonce = secrets.token_urlsafe(24)
            a.expiry = min(deadline, now + 30)
            b.authorized[nonce] = a
            await b.pi.answer(rid, True, nonce)
            return
        if (
            req.op in ("create", "write")
            and len(req.content.encode("utf-16-le")) > 3600
        ):
            raise Refused("请先用 /grant 授权目录，或提交能在审批卡上完整展示的文本。")
        if len(b.pending) >= 4:
            raise Refused("待审批过多，请稍后再试。")
        a.card = await self.approval((r.id, rid), a)
        b.pending[rid] = a
        b.db.track_card(a.card)
        if not r.waiting_since:
            r.waiting_since = time.monotonic()
        r.nodes.append("等待文件授权：" + fs.OPS[req.op])

    def check_grant_roots(self, plan, rows):
        if (
            plan.is_dir
            and plan.req.op in ("trash", "move")
            and any(
                fs.denied_within(Path(target), Path(plan.path))
                and ident.startswith(fs.DIRECTORY_ID_PREFIX)
                for _, _, target, ident in rows
            )
        ):
            raise Refused("请先撤销目录本身或其子目录的长期授权，再移动或回收。")

    def scope_options(self, a):
        options = {}
        for e in a.endpoints:
            if e.covered:
                continue
            p = e.plan
            if p.req.op in ("create", "write") and p.stamp is None:
                target = Path(p.path)
                options[target] = (target, None, False)
            for target, ident in fs.choices(p):
                if target == Path(p.path) and p.req.op in ("trash", "move"):
                    continue
                is_dir = target != Path(p.path) or p.is_dir
                try:
                    current = fs.scope_probe(
                        self.b.cfg, self.b.project, target, p.category, is_dir
                    )
                except Refused:
                    continue
                if current == ident:
                    options[target] = (target, ident, is_dir)
        return list(options.values())

    def check_remembered_scope(self, a, target, ident, isdir, category):
        b = self.b
        if ident is None:
            if not (
                target == Path(a.plan.path)
                and not isdir
                and category == "write"
                and a.plan.req.op in ("create", "write")
                and not a.plan.stamp
            ):
                raise Refused("创建目标与原申请不一致。")
            fs.same(a.plan, fs.preflight(b.cfg, b.project, a.plan.req))
        elif fs.scope_probe(b.cfg, b.project, target, category, isdir) != ident:
            raise Refused("要记住的文件或目录已改变。")

    async def approval(self, key, a, page=0):
        b = self.b
        p = a.plan
        path = Path(p.path)
        left = int(a.expiry - time.monotonic())
        if left <= 0:
            raise Refused("审批已过期。")
        text = f"申请工作区外权限 · {fs.OPS[p.req.op]}\n项目：{b.project.name}\n目标：{path}\n有效账号 UID：{os.geteuid()}　剩余 {left} 秒"
        if len(a.endpoints) == 2:
            text = f"移动审批 · {b.project.name}\n有效账号 UID：{os.geteuid()}　剩余 {left} 秒"
            for label, endpoint in zip(("来源", "目标"), a.endpoints):
                status = "已授权" if endpoint.covered else "待确认"
                text += f"\n{label}（{status}）：{endpoint.plan.path}"
        if p.req.reason:
            text += "\nPi 说明：" + p.req.reason
        if p.category == "view":
            text += "\n允许后，结果将交给当前模型，可能出现在 Telegram 答复中。"
        blocks = None
        if p.req.op in ("write", "create"):
            operation = (
                "\n"
                + ("将覆盖已有文件。" if p.stamp else "将创建新文件。")
                + (
                    "完整内容（Base64）：\n"
                    if p.req.encoding == "base64"
                    else "完整新文本：\n"
                )
            )
            blocks = presentation.panel_blocks(text + operation)
            blocks.append({"type": "pre", "text": p.req.content or "（空文件）"})
            text += operation + p.req.content
        if p.req.op == "trash":
            text += "\n移入可恢复的回收站；不做彻底删除。"
        rows = []
        if a.needs_preview and not a.manifest:
            rows.append([B("先检查目录范围", "fs-tree", key)])
        else:
            if a.manifest:
                _, n, size = a.manifest
                text += f"\n已预检：{n} 项，普通文件合计 {size} 字节。"
            rows.append([B("仅允许这一次", "allow", key, "primary")])
            options, page, pages = paginate(self.scope_options(a), page, 4)
            for t, ident, isdir in options:
                label = (
                    ("记住目录 " + (str(t) if len(str(t)) < 52 else "…" + str(t)[-50:]))
                    if isdir
                    else "记住此文件 · " + t.name
                )
                rows.append([B(label, "fs-pick", (key, t, ident, isdir))])
            nav = []
            if page:
                nav.append(B("‹ 上一页范围", "fs-page", (key, page - 1)))
            if page + 1 < pages:
                nav.append(B("更多上级目录 ›", "fs-page", (key, page + 1)))
            rows.append(nav)
        rows.append([B("拒绝", "deny", key, "danger")])
        return await b.panel(text, rows, a.card or None, blocks=blocks)

    def pending(self, key, mid):
        b = self.b
        a = b.pending.get(key[1])
        r = b.run
        if (
            not r
            or not isinstance(a, Ticket)
            or a.run_id != key[0]
            or r.id != key[0]
            or a.card != mid
            or a.expiry <= time.monotonic()
            or r.stopping
            or b.pi.dead
        ):
            raise Refused("本次申请已经失效。")
        return a

    async def redeem(self, rid, a):
        b = self.b
        p = a.plan
        ok = False
        saved = None
        try:
            if a.scope != self.scope():
                raise Refused("项目或服务账号发生变化。")
            rows = b.db.file_permissions(a.scope)
            self.check_grant_roots(p, rows)
            for e in a.endpoints:
                current = fs.preflight(b.cfg, b.project, e.plan.req)
                fs.same(e.plan, current)
                if e.workspace and not fs.auto_workspace(b.project, current):
                    raise Refused("工作区授权已改变。")
                if not e.workspace and e.permission is not None:
                    row = [r for r in rows if r[0] == e.permission]
                    if fs.matching(row, current) != e.permission:
                        raise Refused("长期权限已撤销或目标发生变化。")
                if not e.covered and not a.card:
                    raise Refused("本次操作没有授权。")
            if a.remember:
                target, ident, isdir, category = a.remember
                self.check_remembered_scope(a, target, ident, isdir, category)
                saved = a.remember
            origin = a.endpoints[0]
            trash_root = (
                b.project.root
                if origin.workspace
                else next(
                    (
                        Path(path)
                        for gid, _, path, ident in rows
                        if gid == origin.permission
                        and ident.startswith(fs.DIRECTORY_ID_PREFIX)
                    ),
                    None,
                )
            )
            full = all(e.covered for e in a.endpoints)
            written = None
            if p.req.op == "move":
                dest = a.endpoints[1].plan
                fs.same(dest, file_move.preflight(b.cfg, b.project, p))
                result, note, _ = file_move.execute(
                    b.cfg,
                    b.project,
                    b.db,
                    p,
                    dest,
                    a.manifest,
                    fully_authorized=full,
                    trash_root=trash_root,
                )
            else:
                result, note, written = fs.execute(
                    b.cfg,
                    b.project,
                    b.db,
                    p,
                    a.manifest,
                    full=full,
                    trash_root=trash_root,
                )
            ok = True
            if saved:
                target, ident, isdir, category = saved
                if ident is None:
                    ident = written
                if fs.scope_probe(b.cfg, b.project, target, category, isdir) != ident:
                    raise Refused("操作已完成，但范围已变，未保存长期授权。")
                b.db.remember_file_permission(a.scope, category, target, ident)
                note += "；已记住 " + str(target) + " 的" + fs.LABEL[category]
        except sqlite3.Error:
            note = "授权或回收记录未确认，请在本机核实；不自动重做。"
            if not ok:
                result = note
        except (ValueError, OSError) as exc:
            note = (
                str(exc)
                if isinstance(exc, Refused)
                else fs.os_error(exc)
                if isinstance(exc, OSError)
                else "文件不是支持的 UTF-8 文本。"
            )
            if not ok:
                result = note
        b.db.decision(a.run_id, fs.OPS[p.req.op] + " " + a.paths + "：" + note)
        b.run.nodes.append(note[:70])
        try:
            await b.pi.answer(rid, ok, result)
        finally:
            if a.card:
                b.db.untrack_card(a.card)
                with suppress(TelegramError):
                    await b.panel(note + "\n" + a.paths, [], a.card)

    async def management(self, mid=None, page=0):
        b = self.b
        entries, page, pages = paginate(b.db.file_permissions(self.scope()), page, 4)
        rows = []
        text = f"长期文件权限 · {b.project.name}\n第 {page + 1}/{pages} 页；只影响当前 Bot、项目和系统账号。"
        for gid, cat, path, _ in entries:
            text += f"\n\n#{gid}　{fs.LABEL[cat]}\n{path}"
            rows.append([B(f"撤销 #{gid}", "fs-revoke", gid, "danger")])
        if not entries:
            text += "\n尚无长期授权。"
        nav = []
        if page:
            nav.append(B("‹ 上一页", "fs-manage", page - 1))
        if page + 1 < pages:
            nav.append(B("下一页 ›", "fs-manage", page + 1))
        rows.extend([nav, [B("主动授权目录", "fs-new"), B("控制台", "home")]])
        return await b.panel(text, rows, mid)

    async def direct(self, value, mid=None):
        if not Path(value).is_absolute():
            raise Refused("请给出目录的完整绝对路径。")
        target = fs.canonical(self.b.project, value)
        available = []
        for cat, label in fs.LABEL.items():
            try:
                fs.scope_probe(self.b.cfg, self.b.project, target, cat)
            except Refused:
                continue
            available.append([B(label, "fs-direct", (target, cat))])
        if not available:
            raise Refused("系统账号无相应权限，或该目录受保护，不能授权。")
        return await self.b.panel(
            f"主动授权目录\n{target}\n请选择要记住的权限（不会自动包含其他权限）。",
            available + [[B("取消", "fs-manage")]],
            mid,
        )

    def confirm_text(self, path, cat, isdir):
        return (
            f"确认长期授权？\n项目：{self.b.project.name}\n范围：{path}\n"
            + ("目录及同一挂载内的子项" if isdir else "仅当前这个文件对象")
            + f"\n权限：{fs.LABEL[cat]}\n重启后保留。系统权限每次重查；可在 /permissions 撤销。"
        )

    async def action(self, op, arg, mid):
        b = self.b
        if op == "fs-manage":
            b.input = None
            return await self.management(mid, arg or 0)
        if op == "fs-new":
            b.input = ("fs-path", self.scope())
            return await b.panel(
                "请输入要授权的目录绝对路径，例如 /data/log。",
                [[B("取消", "fs-manage")]],
                mid,
            )
        if op == "fs-direct":
            path, cat = arg
            ident = fs.scope_probe(b.cfg, b.project, path, cat)
            return await b.panel(
                self.confirm_text(path, cat, True),
                [
                    [
                        B(
                            "确认永久授权",
                            "fs-save",
                            (self.scope(), path, cat, ident),
                            "primary",
                        ),
                        B("取消", "fs-manage"),
                    ]
                ],
                mid,
            )
        if op == "fs-save":
            scope, path, cat, ident = arg
            if (
                scope != self.scope()
                or fs.scope_probe(b.cfg, b.project, path, cat) != ident
            ):
                raise Refused("目录或项目已改变，未授权。")
            b.db.remember_file_permission(scope, cat, path, ident)
            return await self.management(mid)
        if op == "fs-revoke":
            scope = self.scope()
            row = next((x for x in b.db.file_permissions(scope) if x[0] == arg), None)
            if not row or not b.db.revoke_file_permission(scope, arg):
                raise Refused("权限已撤销或不属于当前项目。")
            for nonce, a in list(b.authorized.items()):
                if not isinstance(a, Ticket) or a.scope != scope:
                    continue
                if any(
                    e.permission == arg and not e.workspace for e in a.endpoints
                ) or (
                    a.remember
                    and a.remember[3] == row[1]
                    and fs.within(a.remember[0], Path(row[2]))
                ):
                    del b.authorized[nonce]
                    if a.card:
                        b.db.untrack_card(a.card)
                        with suppress(TelegramError):
                            await b.panel("权限已撤销，未执行。", [], a.card)
            return await self.management(mid)
        if op == "fs-tree":
            a = self.pending(arg, mid)
            a.manifest = fs.preview_tree(b.cfg, b.project, a.plan)
            return await self.approval(arg, a)
        if op == "fs-page":
            key, page = arg
            return await self.approval(key, self.pending(key, mid), page)
        if op in ("fs-pick", "fs-full", "fs-remember"):
            key, t, ident, isdir, *selection = arg
            a = self.pending(key, mid)
            if (t, ident, isdir) not in self.scope_options(a):
                raise Refused("范围已改变，请重新申请。")
            cat = selection[0] if selection else a.plan.category
            self.check_remembered_scope(a, t, ident, isdir, cat)
            if op != "fs-remember":
                rows = [
                    [
                        B(
                            "确认长期授权并继续",
                            "fs-remember",
                            (key, t, ident, isdir, cat),
                            "primary",
                        )
                    ]
                ]
                if isdir and cat != "manage":
                    try:
                        can_manage = (
                            fs.scope_probe(b.cfg, b.project, t, "manage") == ident
                        )
                    except Refused:
                        can_manage = False
                    if can_manage:
                        rows.append(
                            [
                                B(
                                    "改选完整文件管理",
                                    "fs-full",
                                    (key, t, ident, isdir, "manage"),
                                )
                            ]
                        )
                rows.append([B("返回", "fs-page", (key, 0)), B("拒绝", "deny", key)])
                return await b.panel(
                    self.confirm_text(t, cat, isdir) + "\n同时允许本次操作：" + a.paths,
                    rows,
                    mid,
                )
            a.remember = (t, ident, isdir, cat)
            return await b.decision(key, True)
        raise Refused("无效的权限操作。")
