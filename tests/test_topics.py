"""Replay Telegram and CLI interleavings without a Bot token or a model account."""

import asyncio
import json
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from pi_remote.bridge import Bridge
from pi_remote.config import Project, Refused, load
from pi_remote.state import State
from pi_remote.topics import TopicHub
from tests.support import FakePi, FakeTelegram, click, config, message, mock_cli, until


def routed(thread, update):
    msg = update.get("callback_query", update)["message"]
    if thread:
        msg.update(message_thread_id=thread, is_topic_message=True)
    return update


class TopicWire(FakeTelegram):
    def __init__(self):
        super().__init__()
        self.bot_id = 901234
        self.topics = False

    async def call(self, method, **payload):
        result = await super().call(method, **payload)
        if method == "getMe":
            result["has_topics_enabled"] = self.topics
        elif method == "setMySettings":
            self.topics = payload["has_topics_enabled"]
        elif method == "createForumTopic":
            return {"message_thread_id": 42}
        elif method == "getWebhookInfo":
            return {"url": ""}
        return result


class Topics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="topic test "))).resolve()
        self.cfg, self.p = config(self.base)
        for i in range(1, 6):
            name = f"仓库{i}"
            root = self.base / name
            root.mkdir()
            self.cfg.projects[name] = Project(name, root, self.base / f"log{i}")
        self.db = State(self.cfg.state)
        self.addCleanup(self.db.db.close)
        self.tg = TopicWire()
        self.counter = 0
        self.hub = self.new_hub()

    def new_hub(self, cfg=None, pi=FakePi):
        h = TopicHub(Bridge(cfg or self.cfg, self.db, self.tg, pi))
        self.addAsyncCleanup(h.shutdown)
        return h

    def post(self, thread, update):
        if isinstance(update, str):
            update = message(update)
        self.counter += 1
        u = dict(update_id=self.counter, **routed(thread, update))
        self.hub.submit(u)
        return u

    async def send(self, thread, update):
        self.post(thread, update)
        await until(lambda: not self.hub.lanes)
        return self.tg.counter

    async def bind(self, thread, name="demo"):
        card = await self.send(thread, "/new")
        await self.send(thread, click(self.tg.button(card, name), card))
        session = self.hub.session(123, thread)
        self.assertTrue(session.backend, self.tg.visible(self.tg.counter))
        return session

    def keyboard(self, mid):
        return [[button["text"] for button in row]
                for row in self.tg.messages[mid]["reply_markup"]["inline_keyboard"]]

    async def test_home_navigation_keeps_one_card_and_confirms_release(self):
        mid = await self.send(18, "not a prompt")
        actor = self.hub.session(123, 18)

        async def tap(label):
            await self.send(18, click(self.tg.button(mid, label), mid))
            self.assertEqual(self.tg.counter, mid)
            self.assertEqual(self.tg.messages[mid]["message_thread_id"], 18)

        self.assertEqual(self.keyboard(mid), [["选择项目", "历史任务"], ["任务总览", "话题设置"]])
        await tap("选择项目")
        self.assertIn(["查找子项目", "新建工作树"], self.keyboard(mid))
        self.assertIsNone(actor.backend)
        await tap("demo")
        home = [["新建任务", "历史任务"], ["模型", "推理强度"], ["任务总览", "更多操作"]]
        self.assertEqual(self.keyboard(mid), home)
        self.assertIn("直接发消息", self.tg.visible(mid))
        pi = actor.pi
        self.assertFalse(any(k == "prompt" for k, _ in pi.calls))
        await tap("更多操作")
        await tap("释放给电脑")
        stale = self.tg.button(mid, "确认释放")
        await tap("取消")
        await tap("返回控制台")
        self.assertEqual(self.keyboard(mid), home)
        await self.send(18, click(stale, mid))
        self.assertIn("/menu", self.tg.calls[-1][1]["text"])
        self.assertIs(actor.pi, pi)
        await tap("更多操作")
        await tap("释放给电脑")
        await tap("确认释放")
        self.assertIsNone(actor.backend)
        self.assertIn("已释放", self.tg.visible(mid))

    async def test_busy_menu_refreshes_queue_and_respects_question_card(self):
        actor = await self.bind(19)
        await self.send(19, "first")
        mid = await self.send(19, "/menu")
        self.assertIn("已排队 0/5", self.tg.visible(mid))
        self.assertNotIn("新建任务", str(self.keyboard(mid)))
        self.assertIn("下个任务的模型", str(self.keyboard(mid)))
        await self.send(19, "second")
        await self.send(19, click(self.tg.button(mid, "刷新进度"), mid))
        self.assertIn("已排队 1/5", self.tg.visible(mid))
        await self.send(19, click(self.tg.button(mid, "更多操作"), mid))
        self.assertNotIn("释放给电脑", str(self.keyboard(mid)))
        actor.pi.events.put_nowait({"type": "extension_ui_request", "id": "food", "method": "input",
                                    "title": "请填写水果"})
        await until(lambda: actor.questions.waiting)
        await self.send(19, click(self.tg.button(mid, "返回控制台"), mid))
        self.assertIn("问题卡", self.tg.visible(mid))
        self.assertNotIn("纠正方向", str(self.keyboard(mid)))
        self.assertTrue(actor.questions.waiting)
        await self.send(19, "/answer apple")
        self.assertFalse(actor.questions.waiting)
        self.assertEqual(list(actor.queue), ["second"])

    async def test_unbound_topic_requires_selection_and_only_owner_enables_sidebar(self):
        self.hub = self.new_hub(replace(self.cfg, allowed_users=(123, 456)))
        first = await self.send(10, "first input should not run")
        self.assertIn("还没有绑定", self.tg.visible(first))
        self.assertIsNone(self.hub.session(123, 10).backend)
        other = await self.send(10, message("/topics", owner=456, chat=456))
        with self.assertRaises(StopIteration):
            self.tg.button(other, "确认开启")
        settings = await self.send(0, "/topics")
        self.assertFalse(self.tg.topics)
        await self.send(0, click(self.tg.button(settings, "确认开启"), settings))
        self.assertTrue(self.tg.topics)
        new = await self.send(0, "/topic 开发")
        self.assertEqual(self.tg.messages[new]["message_thread_id"], 42)
        self.assertIn("选择项目", str(self.tg.messages[new]))
        self.assertIsNone(self.hub.session(123, 42).backend)

    async def test_multiple_sessions_keep_separate_input_queue_buttons_and_cards(self):
        a, b = await self.bind(21), await self.bind(22, "仓库1")
        self.assertIsNot(a.pi, b.pi)
        self.assertNotEqual(a.sid, b.sid)
        for thread, text in [(21, "alpha"), (22, "bravo"), (21, "second"), (22, "other")]:
            self.post(thread, text)
        await until(lambda: not self.hub.lanes)
        self.assertEqual(list(a.queue), ["second"])
        self.assertEqual(list(b.queue), ["other"])
        ra, rb = a.run, b.run
        self.assertEqual(self.tg.messages[ra.card]["message_thread_id"], 21)
        self.assertEqual(self.tg.messages[rb.card]["message_thread_id"], 22)
        await a.sweep_process_cards()
        self.assertIn(rb.card, self.tg.messages)
        await self.send(22, click(self.tg.button(ra.card, "停止"), ra.card))
        self.assertEqual(self.tg.calls[-1][0], "answerCallbackQuery")
        self.assertTrue(self.tg.calls[-1][1]["show_alert"])
        self.assertFalse(ra.stopping or rb.stopping)
        await self.send(21, "/stop")
        self.assertTrue(ra.stopping)
        self.assertFalse(a.queue)
        self.assertFalse(rb.stopping)
        a.pi.events.put_nowait({"type": "agent_settled", "aborted": True})
        await until(lambda: a.run is None)
        self.assertEqual(a.snapshot().status, "stopped")
        self.assertIs(b.run, rb)
        mid = self.tg.counter
        self.assertNotEqual(mid, ra.card)
        self.assertIn("已停止", self.tg.visible(mid))
        self.assertFalse(self.tg.messages[mid].get("disable_notification"))
        self.assertEqual(self.tg.messages[mid]["message_thread_id"], 21)
        b.pi.events.put_nowait({"type": "agent_settled"})
        await until(lambda: b.run and b.run != rb)
        self.assertEqual([v["message"] for k, v in b.pi.calls if k == "prompt"], ["bravo", "other"])
        self.assertFalse(self.db.process_cleanup(a.scope))
        self.assertEqual(len(self.db.process_cleanup(b.scope)), 1)

    async def test_a_blocked_start_does_not_hold_up_other_topics_or_dashboard(self):
        gate, entered = asyncio.Event(), asyncio.Event()

        class SlowPi(FakePi):
            async def start(self, cfg, p, sid, file, lease):
                if p.name == "demo":
                    entered.set()
                    await gate.wait()
                return await super().start(cfg, p, sid, file, lease)

        self.hub = self.new_hub(pi=SlowPi)
        # Five more agents can all be in flight while the first awaits a handshake.
        sessions = [await self.bind(i, f"仓库{i}") for i in range(1, 6)]
        mid = await self.send(100, "/new")
        self.post(100, click(self.tg.button(mid, "demo"), mid))
        await asyncio.wait_for(entered.wait(), 2)
        u = self.post(100, "next in same lane")
        self.hub.submit(u)  # duplicate update
        for i in range(1, 6):
            self.post(i, f"job {i}")
        await until(lambda: all(s.run for s in sessions))
        before = self.tg.counter
        self.post(100, "/tasks")
        await until(lambda: self.tg.counter > before)
        self.assertEqual(self.tg.messages[self.tg.counter]["message_thread_id"], 100)
        self.assertIn("仓库", self.tg.visible(self.tg.counter))
        self.assertEqual(len(self.hub.lanes), 1)
        gate.set()
        await until(lambda: not self.hub.lanes)
        late = self.hub.session(123, 100)
        self.assertEqual([v["message"] for k, v in late.pi.calls if k == "prompt"], ["next in same lane"])
        self.assertFalse(late.queue)
        self.assertEqual(self.db.get("offset"), self.counter + 1)
        await self.hub.shutdown()
        self.assertFalse(self.hub.tasks)
        for p in self.cfg.projects.values():
            self.assertFalse(self.db.busy(p.root))
        self.assertFalse(self.db.cleanup_scopes(self.tg.bot_id))

    async def test_same_project_lock_not_overridden_by_new_topic(self):
        first = await self.bind(13)
        mid = await self.send(14, "/new")
        refused = await self.send(14, click(self.tg.button(mid, "demo"), mid))
        self.assertIn("项目正在使用", self.tg.visible(refused))
        self.assertEqual(self.tg.messages[refused]["message_thread_id"], 14)
        self.assertFalse(first.pi.dead)
        self.assertIsNone(self.hub.session(123, 14).backend)
        await self.send(13, "/release")
        await self.bind(14)

    async def test_explicit_git_discovery_and_side_by_side_worktree(self):
        # FakePi makes the project leaf like a CLI with an initialized data home.
        (self.cfg.agent / "sessions").mkdir(parents=True)
        repo = self.p.root / "demo child"
        repo.mkdir()
        for args in (("init", "--quiet"), ("-c", "user.name=Tester", "-c", "user.email=git-test",
                                          "commit", "--allow-empty", "-qm", "test")):
            subprocess.run(["git", *args], cwd=repo, check=True)
        card = await self.send(36, "/projects")
        await self.send(36, click(self.tg.button(card, "demo child"), card))
        a = self.hub.session(123, 36)
        self.assertEqual(a.project.root, repo)
        await self.send(36, "keep this busy")
        card = await self.send(37, "/worktree")
        await self.send(37, click(self.tg.button(card, "demo child"), card))
        confirm = self.tg.button(card, "确认新建工作树")
        await self.send(37, click(confirm, card))
        b = self.hub.session(123, 37)
        self.assertTrue(b.backend, self.tg.visible(self.tg.counter))
        self.assertNotEqual(a.project.root, b.project.root)
        self.assertTrue((b.project.root / ".git").is_file())
        await self.send(37, "edit in isolation")
        self.assertTrue(a.run and b.run)
        await self.send(37, click(confirm, card))
        self.assertTrue(self.tg.calls[-1][1].get("show_alert"))

    async def test_invalid_idle_policy_rejected(self):
        path = self.base / "options.toml"
        for value in ("true", "-1", "0.5"):
            path.write_text(f'owner_id=123\nidle_release_minutes={value}\n'
                            f'[[projects]]\nname="demo"\npath="{self.p.root}"\n')
            with self.assertRaisesRegex(Refused, "idle_release_minutes"):
                load(path)

    async def test_pi_pending_question_deadline_is_not_a_task_deadline(self):
        a = await self.bind(23)
        await self.send(23, "first")
        a.run.pending_prompt = "pending"
        a.run.prompt_deadline = 0
        a.pi.events.put_nowait({"type": "extension_ui_request", "id": "color", "method": "input",
                                "title": "请填写颜色"})
        await until(lambda: a.questions.waiting)
        await a.maintenance()
        self.assertGreater(a.run.prompt_deadline, time.monotonic())
        await self.send(23, "/answer blue")
        await self.send(23, "do not replay")
        a.pi.events.put_nowait({"type": "pi_prompt_reply", "id": "different", "ok": True})
        a.pi.events.put_nowait({"type": "pi_prompt_reply", "id": "pending", "ok": False,
                                "error": "refused"})
        await until(lambda: a.run is None)
        self.assertEqual(a.snapshot().status, "failed")
        self.assertFalse(a.queue)
        self.assertEqual([args["message"] for kind, args in a.pi.calls if kind == "prompt"], ["first"])

    async def test_restart_only_resumes_released_unmodified_sessions_and_never_replays(self):
        a = await self.bind(31)
        b = await self.bind(32, "仓库2")
        c = await self.bind(33, "仓库3")
        old = a.sid
        file = b.file
        await self.send(31, "first")
        a.pi.events.put_nowait({"type": "agent_settled"})
        await until(lambda: a.run is None)
        await self.send(33, "running job")
        await self.send(33, "queued job")
        await self.hub.shutdown()
        self.assertTrue(c.run is None and not self.db.busy(c.project.root))
        with file.open("a") as f:
            f.write("{}\n")
        self.hub = self.new_hub()
        self.assertEqual(set(self.db.known_topics(self.tg.bot_id, 123)), {31, 32, 33})
        saved = await self.send(31, "/menu")
        self.assertIn("验证通过", self.tg.visible(saved))
        blocked = await self.send(33, "/menu")
        self.assertIn("无法自动恢复", self.tg.visible(blocked))
        self.assertNotIn("直接发消息", self.tg.visible(blocked))
        resumed = self.hub.session(123, 31)
        self.assertIsNone(resumed.backend)
        await self.send(31, "new input")
        self.assertEqual(resumed.sid, old)
        self.assertEqual([v["message"] for k, v in resumed.pi.calls if k == "prompt"], ["new input"])
        for thread in (32, 33):
            mid = await self.send(thread, "not replayed")
            self.assertIn("/history", self.tg.visible(mid))
            self.assertIsNone(self.hub.session(123, thread).backend)

    async def test_idle_release_is_optional_and_never_interrupts_a_running_user(self):
        self.hub = self.new_hub(replace(self.cfg, idle_release_minutes=1))
        a = await self.bind(101)
        old = a.sid
        await self.send(101, "first")
        a.last_activity = time.monotonic() - 90
        await a.maintenance()
        self.assertEqual(a.sid, old)
        a.pi.events.put_nowait({"type": "agent_settled"})
        await until(lambda: a.run is None)
        a.last_activity = time.monotonic() - 90
        await a.maintenance()
        self.assertIsNone(a.backend)
        self.assertFalse(self.db.busy(a.project.root))
        await self.send(101, "second")
        self.assertEqual(a.sid, old)

    async def test_migration_keeps_private_settings_and_never_sweeps_another_topic(self):
        self.db.set("simple", True)
        self.db.set("project", "仓库1")
        owner = self.hub.session(123, 0)
        other = self.hub.session(123, 7)
        self.assertTrue(owner.tg.simple)
        self.assertFalse(other.tg.simple)
        self.assertIsNot(owner.tg, other.tg)
        self.assertIsNone(other.db.get("project"))
        self.db.start("primary", "demo", "demo", 60, scope=owner.scope[:2])
        self.db.start("other", "demo", "demo", 61, scope=other.scope)
        self.db.process_cleared(owner.scope, "other")
        self.assertEqual(self.db.process_cleanup(owner.scope), [("primary", 60, "interrupt")])
        self.assertEqual(self.db.process_cleanup(other.scope), [("other", 61, "interrupt")])

    async def test_old_dashboard_stop_cannot_stop_replacement_run(self):
        a = await self.bind(91)
        await self.send(91, "first")
        mid = await self.send(0, "/tasks")
        await self.send(0, click(self.tg.button(mid, "停止话题 #91"), mid))
        key = self.tg.button(mid, "确认停止")
        a.pi.events.put_nowait({"type": "agent_settled"})
        await until(lambda: a.run is None)
        await self.send(91, "other")
        await self.send(0, click(key, mid))
        self.assertIn("已变化", self.tg.visible(mid))
        self.assertFalse(a.run.stopping)

    async def test_dashboard_in_a_separate_topic_stops_only_its_target(self):
        a, b = await self.bind(71), await self.bind(72, "仓库1")
        await self.send(71, "first")
        await self.send(72, "other")
        await self.send(72, "queued")
        pinned = await self.send(70, "/monitor")
        self.assertIn("主机监控", self.tg.visible(pinned))
        self.assertEqual(self.tg.messages[pinned]["message_thread_id"], 70)
        self.assertNotIn("first", self.tg.visible(pinned))
        self.assertEqual([body["message_id"] for method, body in self.tg.calls
                          if method == "pinChatMessage"], [pinned])
        mid = await self.send(70, "/tasks")
        self.assertNotIn((123, 70), self.hub.sessions)
        await self.send(70, click(self.tg.button(mid, "停止话题 #71"), mid))
        await self.send(70, click(self.tg.button(mid, "确认停止"), mid))
        self.assertTrue(a.run.stopping)
        self.assertFalse(b.run.stopping)
        self.assertEqual(list(b.queue), ["queued"])
        await self.send(70, "/monitor off")
        self.assertIn("已关闭", self.tg.visible(pinned))

    async def test_two_live_cli_processes_answer_only_their_own_questions(self):
        # The protocol script runs in each selected repo, not in the bridge process.
        fixture, launcher = self.base / "fake.py", self.base / "fake codex"
        fixture.write_text(QUESTION_SERVER)
        mock_cli(launcher, fixture)
        cfg = replace(self.cfg, backend="codex", backends=("codex",),
                      codex=str(launcher), codex_home=self.base / "home")
        self.hub = self.new_hub(cfg)
        a, b = await self.bind(110), await self.bind(220, "仓库1")
        self.assertNotEqual(a.backend.proc.pid, b.backend.proc.pid)
        plan = await self.send(220, "/plan on")
        self.assertIn("计划模式", self.tg.visible(plan))
        self.assertNotIn("直接执行", self.tg.visible(plan))
        self.post(110, "start A")
        self.post(220, "start B")
        await until(lambda: a.questions.waiting and b.questions.waiting)
        self.assertEqual(a.snapshot().status, "waiting")
        self.assertFalse((a.project.root / "mode.json").exists())
        mode = json.loads((b.project.root / "mode.json").read_text())
        self.assertEqual(mode["mode"], "plan")
        self.assertIsNone(mode["settings"]["developer_instructions"])
        answer = message("/answer beta")
        answer["message"]["reply_to_message"] = {"message_id": 220, "forum_topic_created": {"name": "demo"}}
        await self.send(220, answer)
        await until(lambda: b.run is None)
        await self.send(220, "/plan off")
        self.assertEqual(b.backend.collaboration_mode, "default")
        self.assertTrue(a.questions.waiting)
        self.assertFalse((a.project.root / "answer.json").exists())
        self.assertEqual(b.snapshot().status, "done")
        await self.send(110, "/answer alpha")
        await until(lambda: a.run is None)
        for actor, tid, text in ((a, 110, "alpha"), (b, 220, "beta")):
            data = json.loads((actor.project.root / "answer.json").read_text())
            self.assertEqual(data, {"answers": {"which": {"answers": [text]}}})
            notices = [m for mid, m in self.tg.messages.items()
                       if m.get("message_thread_id") == tid and "done:" in self.tg.visible(mid)]
            self.assertEqual(len(notices), 1)
            self.assertFalse(notices[0].get("disable_notification"))
            self.assertIn("done:" + actor.project.root.name, str(notices[0]))


QUESTION_SERVER = r'''
import json
import sys
from pathlib import Path

def emit(**body):
    print(json.dumps(body), flush=True)

repo = Path.cwd()
thread = repo.name
# Deliberately reuse the same native question id in both processes.
for line in sys.stdin:
    req = json.loads(line)
    method, ident = req.get('method'), req.get('id')
    if method == 'initialized':
        continue
    if method == 'model/list':
        emit(id=ident, result={'data': [], 'nextCursor': None})
    elif method == 'thread/start':
        emit(id=ident, result={'model': 'mock', 'thread': {'id': thread, 'cwd': str(repo)}})
    elif method == 'turn/start':
        if 'collaborationMode' in req['params']:
            Path('mode.json').write_text(json.dumps(req['params']['collaborationMode']))
        turn = {'id': 'turn', 'status': 'inProgress'}
        emit(id=ident, result={'turn': turn})
        emit(method='turn/started', params={'threadId': thread, 'turn': turn})
        emit(id=71, method='item/tool/requestUserInput', params={
            'threadId': thread, 'turnId': 'turn', 'itemId': 'id', 'questions': [{
                'id': 'which', 'header': '文件名', 'question': '请指定文件名',
                'isSecret': False, 'isOther': True, 'options': None,
            }]
        })
    elif ident == 71 and not method:
        Path('answer.json').write_text(json.dumps(req['result']))
        emit(method='item/completed', params={'threadId': thread, 'item': {
            'type': 'agentMessage', 'text': 'done:' + thread, 'id': 'answer'}})
        emit(method='turn/completed', params={'threadId': thread, 'turn': {'id': 'turn', 'status': 'completed'}})
    else:
        emit(id=ident, result={})
'''
