"""A single private topic, including its project choice and verified idle handoff."""

import asyncio
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from . import workspaces
from .center import _title
from .backend import model_label
from .bridge import Bridge
from .config import Refused
from .dashboard import TaskView, _STATUS
from .telegram import TelegramError
from .text import brief
from .ui import Button as B, paginate


class TopicSession(Bridge):
    def __init__(self, hub, thread, cfg, state, tg, **factories):
        super().__init__(cfg, state, tg, **factories)
        self.hub = hub
        self.base = cfg
        self.thread = thread
        self.scope = (self.bot_id, cfg.owner, thread)
        self.bot_username = hub.username
        self.selected_name = state.get("project")
        self.selected = not thread and not self.selected_name
        self.topic_name = state.get("topic_name", "")
        self.title_paused = state.get("title_paused") is True
        self.touched = state.get("touched", 0)
        self.result_note = ""
        self._prepared = False
        self._settings_mid = None
        self.suggested_title = ""
        self._preserve = False
        self.link = state.get("link")
        self.last_result = state.get("last_result")

    def record_name(self, name):
        self.topic_name = _title(name)
        self.touched = time.time()
        self.db.set("topic_name", name)
        self.db.set("touched", self.touched)

    def delivery_guard(self):
        """Logical destination, current lease incarnation and turn at confirmation time."""
        link = self.link or {}
        return (self.scope, self.epoch, self.backend_name, self.selected_name, self.topic_name,
                self.db.get("project_root"), self.sid, link.get("state"), link.get("signature"),
                self.run.id if self.run else None, bool(self.run and self.run.stopping),
                self.last_result[3] if self.last_result else None, bool(self.compacting))

    def manual_title(self, name):
        # A user edit in the official client wins. Keep only a safe logical label.
        self.title_paused = True
        self.db.set("title_paused", True)
        self.hub.titles.pause(self)
        try:
            label = _title(name)
        except Refused:
            label = "自定义话题"
        self.record_name(label)

    def remember_choice(self):
        center = self.hub.center(self.active_chat)
        if center.native and self.thread and self.selected and self.thread != center.dedicated:
            center.dialogs.remember(self)
            self.hub.titles.watch(self)

    async def _projects(self):
        extra = await asyncio.to_thread(workspaces.discover, self.base)
        self.cfg = replace(self.base, projects={**extra, **self.base.projects})

    async def prepare(self):
        # Only re-scan a dynamically selected child on its first incoming update.
        if self._prepared:
            return
        if self.selected_name:
            if self.selected_name not in self.base.projects:
                await self._projects()
            project = self.cfg.projects.get(self.selected_name)
            if project and self.db.get("project_root", str(project.root)) == str(project.root):
                self.project = project
                self.selected = True
        self._prepared = True

    async def connect(self, project, item=None, *, backend_name=None):
        project = await asyncio.to_thread(workspaces.revalidate, self.base, project)
        prior = self.backend
        await super().connect(project, item, backend_name=backend_name)
        self.selected_name, self.selected = project.name, True
        self.db.set("project_root", str(project.root))
        if prior is not self.backend:
            if not self.link or self.link.get("sid") != self.sid:
                self.transcript.clear()
            self.last_result = None
            self.db.set("last_result", None)
        if self.thread:
            # Until the process exits cleanly this session cannot be resumed.
            self.link = {"state": "open", "backend": self.backend_name}
            self.db.set("link", self.link)
            self.remember_choice()

    async def release(self, clean_exit=True, *, keep_lease=False):
        previous = self.backend
        sid, file = self.sid, self.file
        result = await super().release(clean_exit, keep_lease=keep_lease)
        if self.thread and previous:
            if self._preserve and result and file:
                self.link = {
                    "state": "saved", "backend": self.backend_name, "file": str(file),
                    "sid": sid, "signature": self.db.release_signature(file),
                    "mode": getattr(previous, "collaboration_mode", None),
                }
            elif not self._preserve and clean_exit:
                self.link = None
            # An interrupted, unsupported or unverified close stays blocked.
            self.db.set("link", self.link)
        return result

    async def ensure(self):
        if not self.selected:
            raise Refused("本话题还未绑定可用项目。请用 /new 选项目或 /history 接续旧会话。")
        if self.backend or not self.link:
            return await super().ensure()
        if self.link.get("state") != "saved" or self.link.get("backend") != self.backend_name:
            raise Refused("上次会话未确认可恢复，不会另开任务。请核实 /history 或明确选择 /new。")
        link = self.link
        try:
            saved = await self._verified_saved(
                self.project, Path(link["file"]), link["backend"], link["sid"]
            )
            if (saved.signature != link["signature"] or saved.file != Path(link["file"])
                    or not self.db.released(saved)):
                raise Refused("会话已被接手或发生变化。")
        except (OSError, KeyError, TypeError, ValueError):
            raise Refused("原会话已变更或无法验证，不会新开任务。请重新核对 /history。") from None
        await self.connect(self.project, saved)
        if self.backend_name == "codex" and link.get("mode") in ("plan", "default"):
            self.backend.collaboration_mode = link["mode"]

    async def switch_backend(self, target_backend, mid=None):
        if self.link and not self.backend:
            raise Refused("仍有上次的会话记录，请先用 /release 解除绑定或通过 /new 选择新会话。")
        return await super().switch_backend(target_backend, mid)

    async def maintenance(self):
        await super().maintenance()
        idle = self.cfg.idle_release_minutes
        if (not self.thread or not idle or not self.backend or self.backend.dead or not self.file
                or not self._backend_caps().supports_handoff or self.run or self.queue
                or self.compacting or self.input or self.deferred or self.questions.waiting
                or time.monotonic() - self.last_activity < idle * 60):
            return
        self.last_activity = time.monotonic()
        # Don't close a live session when it has no readable history yet.
        await self._verified_saved(self.project, self.file, self.backend_name, self.sid)
        self._preserve = True
        try:
            await self.release()
        finally:
            self._preserve = False

    async def shutdown(self):
        self._preserve = True
        await super().shutdown()

    async def finish(self, status, with_stats=True):
        previous = self.run
        await super().finish(status, with_stats)
        self.result_note = ""
        if (previous and self.last_result and self.last_result[0] == "已完成"
                and self.hub.center(self.active_chat).saved.get("summary")):
            note = brief(previous.answer, 28)
            if not any(c in note for c in ("/", "\\", "@", "`", "已脱敏")):
                self.result_note = note
        if self.last_result:
            state, _, elapsed, updated = self.last_result
            # Store no question, answer or prompt body for the overview.
            self.db.set("last_result", [state, "", elapsed, updated])

    def snapshot(self):
        name = self.selected_name or (self.project.name if self.selected else "未绑定")
        base = dict(thread_id=self.thread, project=name, backend=self._backend_label())
        r = self.run
        if r:
            waiting = self.questions.waiting
            status = "stopping" if r.stopping else "waiting" if waiting else "running"
            elapsed = max(0, int(time.monotonic() - r.start))
            return TaskView(**base, status=status, title=r.title, run_id=r.id,
                            phase="等待回答" if waiting else r.phase, queued=len(self.queue),
                            elapsed=elapsed, updated=time.time() - elapsed)
        if self.compacting:
            return TaskView(**base, status="compacting", phase=self.compact_phase,
                            elapsed=max(0, int(time.monotonic() - self.compact_start)))
        if self.link and not self.backend and self.link.get("state") != "saved":
            return TaskView(**base, status="interrupted", phase="核对历史后再继续")
        if self.last_result:
            state, title, elapsed, updated = self.last_result
            status = {"已完成": "done", "已处理（未启动模型）": "done",
                      "已停止": "stopped", "失败": "failed"}.get(state, "interrupted")
            if "投递未确认" in state:
                status = "unsent"
            return TaskView(**base, status=status, title=title, elapsed=elapsed, updated=updated)
        return TaskView(**base, status="idle")

    def home_actions(self):
        center = self.hub.center(self.active_chat)
        url = center.link(center.dedicated) if not center.native else None
        if url:
            return [B("全部对话", "topic_url", url)]
        if self.hub.username:
            return [B("对话中心", "center")]
        return [B("任务总览", "tasks")]

    def project_actions(self):
        return [[B("查找子项目", "discover"), B("新建工作树", "trees")]]

    def more_actions(self):
        if self.hub.center(self.active_chat).native:
            return []
        return [[B("话题设置", "topics"), B("开启常驻监控", "monitor")]]

    async def native_settings(self, mid=None, note=""):
        """One user-requested settings card. Reading it never starts a backend."""
        center = self.hub.center(self.active_chat)
        if not self.thread or self.thread == center.dedicated:
            return await center.entry(self.thread)
        if not self.selected or not self.selected_name:
            return await self.tg.card("这个话题还没有绑定项目。直接发文字、图片或文件，再选择 Agent 和项目。", mid=mid)
        snap = self.snapshot()
        label = brief(self.topic_name or "工作对话", 48)
        lines = [f"本话题设置 · {label}", f"{snap.backend} / {brief(snap.project, 48)} · {_STATUS.get(snap.status, '待核实')}"]
        idle = not self.run and not self.compacting
        blocked = not self.backend and self.link and self.link.get("state") != "saved"
        if self.backend:
            model = model_label(self.info.get("model"))
            lines.append("模型 · " + brief(model, 72))
            if self.info.get("thinkingLevel"):
                lines.append("推理 · " + brief(self.info["thinkingLevel"], 28))
        elif blocked:
            lines.append("上次连接未确认关闭，请先核对历史。")
        elif self.link:
            lines.append("已保存。继续发送前会核对原会话。")
        else:
            lines.append("发送第一条消息后启动 Agent。")
        if self.title_paused:
            lines.append("保留手动名称。发 /title 新名称 可恢复状态标题。")
        else:
            lines.append("发 /title 新名称 可更改标题。")
        if note:
            lines.extend(["", note])
        rows = []
        if not blocked and not self.compacting:
            rows.append(self._model_choices())
        if idle:
            row = []
            if self._backend_caps().supports_handoff or len(self.cfg.backends) > 1:
                row.append(B("历史会话", "history"))
            if self.backend:
                row.append(B("释放目录", "release_check"))
            elif self.link:
                row.append(B("解除绑定", "unlink_check"))
            if row:
                rows.append(row)
        rows.append([B("项目管理", "manage_projects"), B("更多设置", "more")])
        rows.append([B("对话中心", "center"), B("收起", "dismiss_settings")])
        sent = await self.panel("\n".join(lines), rows, mid)
        previous = self._settings_mid
        self._settings_mid = sent
        if not mid and previous and previous != sent:
            self.ui.forget(previous)
            with suppress(TelegramError):
                await self.tg.call("deleteMessage", message_id=previous)
        return sent

    async def home(self, mid=None, note=""):
        center = self.hub.center(self.active_chat)
        if center.native:
            return await self.native_settings(mid, note)
        if center.single_entry:
            if note:
                return await self.tg.card(note, mid=mid)
            return await center.launch(self.thread)
        saved = False
        if not self.selected:
            text = "本话题还没有绑定可用的项目。\n先选择项目，再发送任务。之前的消息不会自动执行。"
        elif self.link and not self.backend:
            text = f"{self._backend_label()} 控制台 · {self.project.name}\n"
            if self.link.get("state") == "saved" and self.link.get("backend") == self.backend_name:
                saved = True
                text += "会话已保存。发消息时先核对记录，验证通过后才会继续原会话。"
                if self.link.get("mode") == "plan":
                    text += "\n原会话为计划模式。"
            else:
                text += "原会话无法自动恢复。请核对历史任务，或明确新建任务。"
        else:
            return await super().home(mid, note)
        if note:
            text += "\n" + note
        rows = [self._project_choices("选择项目" if not self.selected else "新建任务")]
        if saved:
            rows.append(self._model_choices())
        rows.append([*self.home_actions(), B("话题设置", "topics")])
        return await self.panel(text, rows, mid)

    async def topics(self, mid=None):
        me = await self.tg.call("getMe")
        enabled = me.get("has_topics_enabled") is True
        text = "私聊话题已开启。" if enabled else "私聊话题未开启。也可以在 BotFather 中开启。"
        rows = []
        if self.active_chat == self.hub.cfg.owner and not (
            enabled and me.get("allows_users_to_create_topics") and me.get("has_topic_sidebar")
        ):
            text += "\n确认后将为整个 Bot 开启私聊话题、用户建话题和话题侧栏，不更改群权限。"
            rows.append([B("确认开启私聊话题和侧栏", "enable_topics")])
        text += "\n\n/topic 名称 新建话题\n/new 选择项目和引擎\n/projects 查找 Git 子项目\n/tasks 查看总览\n/monitor 开启常驻监控"
        return await self.panel(text, [*rows, [B("控制台", "home")]], mid)

    async def create_topic(self, name):
        if not name or not name.isprintable() or len(name) > 128 or brief(name, 128) != name:
            raise Refused("请发 /topic 名称，使用 1–128 个普通字符，名称中不要填写敏感内容。")
        try:
            result = await self.tg.call("createForumTopic", chat_id=self.active_chat, name=name)
        except TelegramError as e:
            if e.code == 400:
                raise Refused("无法创建话题，请用 /topics 检查 Telegram 的话题设置与名称。") from None
            raise Refused("创建话题结果未知，请先查看话题列表，不会自动重试。") from None
        thread = result.get("message_thread_id") if isinstance(result, dict) else None
        if type(thread) is not int or thread <= 0 or thread == self.thread:
            raise Refused("未收到有效话题编号，请先核实 Telegram 中的话题列表。")
        target = self.hub.session(self.active_chat, thread)
        async with target.lock:
            if not target.selected_name and len(name) <= 48:
                try:
                    target.record_name(name)
                except Refused:
                    pass
            await target.home()

    async def _tree_menu(self, page=0, mid=None):
        if self.run or self.compacting:
            raise Refused("请在新话题里创建工作树，或等本话题任务完成。")
        choices, page, pages = paginate(list(self.cfg.projects.values()), page, 7)
        rows = [[B(p.name, "tree_check", p)] for p in choices]
        nav = []
        if page:
            nav.append(B("‹ 上一页", "trees_page", page - 1))
        if page + 1 < pages:
            nav.append(B("下一页 ›", "trees_page", page + 1))
        return await self.panel("从哪个 Git 项目的 HEAD 创建独立工作树？",
                                [*rows, nav, [B("取消", "home")]], mid)

    async def action(self, b, mid):
        center = self.hub.center(self.active_chat)
        if center.dedicated and self.thread in (0, center.dedicated) and b.op not in (
                "topics", "enable_topics", "release", "tasks", "monitor"):
            return await center.entry(self.thread)
        if center.native and b.op in ("center", "manage_projects", "dismiss_settings"):
            self.ui.forget(mid)
            if mid and mid == self._settings_mid:
                self._settings_mid = None
                with suppress(TelegramError):
                    await self.tg.call("deleteMessage", message_id=mid)
            if b.op == "dismiss_settings":
                return
            return await center.entry(self.thread, "projects" if b.op == "manage_projects" else "")
        if center.native and b.op in ("unlink_check", "unlink_saved"):
            if self.run or self.backend or self.compacting or not self.link:
                raise Refused("会话状态已变化，请重新打开设置。")
            if b.op == "unlink_check":
                return await self.panel(
                    "解除已保存的会话绑定？后续消息将开启新上下文。原话题和记录保留。",
                    [[B("取消", "home"), B("确认解除", "unlink_saved", self.delivery_guard(), "danger")]], mid)
            if b.arg != self.delivery_guard():
                raise Refused("会话状态已变化，未解除绑定。")
            return await self.action(B("解除", "release"), mid)
        if b.op == "center":
            return await self.hub.center(self.active_chat).entry(self.thread)
        if b.op in ("tasks", "monitor"):
            return await self.hub.dashboard(self.active_chat).command(self.thread, b.op)
        if b.op == "topics":
            return await self.topics(mid)
        if b.op == "enable_topics":
            if self.active_chat != self.hub.cfg.owner:
                raise Refused("仅 Bot 所有者可以修改设置。")
            self.ui.forget(mid)
            try:
                ok = await self.tg.call("setMySettings", has_topics_enabled=True,
                                        allows_users_to_create_topics=True, has_topic_sidebar=True)
            except TelegramError:
                raise Refused("无法确认设置，请用 /topics 刷新或在 BotFather 中核对。") from None
            if ok is not True:
                raise Refused("未确认话题设置，请用 /topics 刷新。")
            return await self.topics(mid)
        if b.op == "discover":
            await self._projects()
            return await super().action(B("", "projects"), mid)
        if b.op == "trees":
            await self._projects()
            return await self._tree_menu(mid=mid)
        if b.op == "trees_page":
            return await self._tree_menu(b.arg, mid)
        if b.op == "tree_check":
            return await self.panel(
                f"为 {b.arg.name} 从 HEAD 新建分支和工作树？不含未提交修改，不会自动合并或删除。",
                [[B("确认新建工作树", "tree_create", b.arg), B("取消", "home")]], mid,
            )
        if b.op == "tree_create":
            if self.run or self.compacting:
                raise Refused("当前话题仍有任务，请在新话题中操作。")
            self.ui.forget(mid)
            project = await workspaces.create_worktree(self.base, b.arg)
            self.cfg = replace(self.cfg, projects={**self.cfg.projects, project.name: project})
            op = "pick_project" if len(self.cfg.backends) > 1 else "new"
            return await super().action(B("", op, project.name), mid)
        if b.op == "release" and self.link and not self.backend:
            self.link = None
            self.db.set("link", None)
            self.epoch += 1
            return await self.home(mid, "已解除话题记录，未改变原生会话交接状态。")
        return await super().action(b, mid)

    async def submit_task(self, text):
        center = self.hub.center(self.active_chat)
        if center.native and (not self.selected or self.thread in (0, center.dedicated)):
            return await center.entry(self.thread, pending=text)
        result = await super().submit_task(text)
        if center.native:
            self.touched = time.time()
            self.db.set("touched", self.touched)
            self.remember_choice()
        return result

    async def command(self, cmd, cmd_arg, text):
        center = self.hub.center(self.active_chat)
        if cmd == "app" and self.hub.web and not center.native:
            return await center.launch(self.thread)
        if cmd in ("start", "app"):
            return await center.entry(self.thread)
        if center.native and not cmd and not self.input and not text.startswith(("继续：", "继续:")):
            return await self.submit_task(text)
        if center.dedicated and self.thread in (0, center.dedicated) and cmd not in ("topics", "release"):
            return await center.entry(self.thread, "new" if cmd == "new" else "")
        if cmd == "title":
            if not self.thread:
                raise Refused("请进入要改名的话题，发送 /title 新名称。")
            name = _title(cmd_arg)
            if center.native and self.selected and self.selected_name:
                self.record_name(name)
                self.title_paused = False
                self.db.set("title_paused", False)
                self.hub.titles.watch(self)
                return await self.tg.card("对话名称已保存，侧栏将随状态更新。")
            ok = await self.tg.call("editForumTopic", chat_id=self.active_chat,
                                    message_thread_id=self.thread, name=name)
            if ok is not True:
                raise Refused("话题改名未确认，请核对侧栏。")
            self.record_name(name)
            return await self.home(note="对话名称已更新。")
        if cmd in ("projects", "worktree", "topics"):
            self.input = None
            op = {"projects": "discover", "worktree": "trees", "topics": "topics"}[cmd]
            return await self.action(B("", op), None)
        if cmd == "topic":
            return await self.create_topic(cmd_arg)
        if not self.selected and not cmd and not self.input and not text.startswith(("继续：", "继续:")):
            return await self.home()
        return await super().command(cmd, cmd_arg, text)
