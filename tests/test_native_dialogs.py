"""Synthetic private messages, topic navigation, routed media and queue controls."""
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pi_remote import attachments
from pi_remote.bridge import Bridge
from pi_remote.config import Refused
from pi_remote.state import State
from pi_remote.topics import TopicHub
from pi_remote.web_menu import NATIVE_COMMANDS, native_menu
from tests.support import FakePi, click, config, message, until
from tests.test_topics import TopicWire


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


def upload(photo=True, caption="", group=None, size=None):
    result = message("")
    msg = result["message"]
    del msg["text"]
    msg["message_id"] = 80 if photo else 81
    msg["caption"] = caption
    blob = dict(file_id="photo-id" if photo else "file-id", file_unique_id="original",
                file_size=size if size is not None else len(PNG) if photo else 5)
    if photo:
        msg["photo"] = [dict(blob, width=10, height=10), dict(blob, width=1, height=1, file_id="thumb")]
    else:
        msg["document"] = dict(blob, file_name="../../月 报.csv")
    if group:
        msg["media_group_id"] = group
    return result


class Wire(TopicWire):
    def __init__(self):
        super().__init__()
        self.commands = []
        self.menu = {"type":"web_app", "text":"对话中心", "web_app":{"url":"https://example.org/"}}
        self.downloads = []

    async def call(self, method, **body):
        if method == "getFile":
            key = body["file_id"]
            self.downloads.append(key)
            return {"file_unique_id":"original", "file_path":"files/"+key}
        if method == "getChatMenuButton":
            return self.menu
        if method == "setChatMenuButton":
            self.menu = body["menu_button"]
        if method == "getMyCommands":
            return self.commands
        if method == "setMyCommands":
            self.commands = body["commands"]
        if method == "deleteMyCommands":
            self.commands = []
        return await super().call(method, **body)

    def _file_bytes(self, path, limit):
        return {"files/photo-id":PNG, "files/file-id":b"a,b\n1"}[path]


class DialogReplay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cfg, self.project = config(base)
        self.db = State(self.cfg.state)
        self.addCleanup(self.db.db.close)
        self.tg = Wire()
        self.seq = 0
        self.key = f"center:{self.tg.bot_id}:123"
        self.db.set(self.key, {"single_entry":True, "dedicated":7})
        await native_menu(self.tg,123,self.db,"https://example.org/",True)
        self.hub = TopicHub(Bridge(self.cfg, self.db, self.tg, FakePi))
        self.hub.username = "workspace_test_bot"
        self.addAsyncCleanup(self.hub.shutdown)
        self.c = self.hub.center(123)

    def bind(self, tid=21):
        actor = self.hub.session(123, tid)
        self.c.bind_project(actor, self.project, "pi", "演示 "+str(tid))
        return actor

    def post(self, data, tid=7):
        data = message(data) if isinstance(data,str) else data
        msg = data.get("callback_query",data)["message"]
        self.seq += 1
        msg["is_topic_message"] = True
        msg["message_thread_id"] = tid
        if "callback_query" in data:
            data["callback_query"]["id"] = f"cb-{self.seq}"
        self.hub.submit(dict(data,update_id=self.seq))

    async def send(self, data, tid=7):
        self.post(data,tid)
        await until(lambda:not self.hub.lanes)
        return self.tg.counter

    async def tap(self, mid, label, tid=7):
        return await self.send(click(self.tg.button(mid,label),mid),tid)

    async def test_order_filters_navigation_and_rollback(self):
        for tid in (22,25,23,26,24,21):
            self.bind(tid).touched = tid * 60
        mid = await self.send("/start")
        await self.tap(mid,"Pi")
        await self.tap(mid,"demo")
        text = self.tg.visible(mid)
        self.assertLess(text.index("演示 26"),text.index("演示 25"))
        self.assertNotIn("演示 21",text)
        self.assertIn("https://t.me/workspace_test_bot/26",str(self.tg.messages[mid]))
        await self.tap(mid,"下一页")
        self.assertIn("演示 21",self.tg.visible(mid))
        self.assertEqual(mid,self.tg.counter)
        self.assertEqual(self.tg.commands,NATIVE_COMMANDS)
        self.assertEqual(self.tg.menu,{"type":"commands"})
        self.assertNotIn("web_app",str(self.tg.messages))
        await native_menu(self.tg,123,self.db,"https://example.org/",False)
        self.assertEqual(self.tg.menu["type"],"web_app")
        self.assertEqual(self.tg.commands,[])

    async def test_create_from_caption_requires_explicit_confirm(self):
        mid = await self.send(upload(caption="解释这张图"))
        self.assertFalse(self.tg.downloads)
        await self.tap(mid,"Pi")
        await self.tap(mid,"demo")
        self.assertFalse(self.tg.downloads)
        old = self.tg.button(mid,"创建并发送")
        await self.tap(mid,"创建并发送")
        await self.send(click(old,mid))
        self.assertEqual(self.tg.downloads,["photo-id"])
        self.assertEqual(sum(k=="createForumTopic" for k,_ in self.tg.calls),1)
        s = self.hub.session(123,42)
        self.assertIsNotNone(s.run)
        self.assertEqual(self.tg.messages[s.run.card]["message_thread_id"],42)
        self.assertIn("进入对话",str(self.tg.messages[mid]))

    async def test_album_high_quality_caption_file_and_cleanup(self):
        s = self.bind()
        self.post(upload(caption="分析附件",group="g"),21)
        self.post(upload(False,group="g"),21)
        await self.send("/center",7)
        self.assertEqual(self.tg.downloads,["photo-id","file-id"])
        calls=[a for k,a in s.pi.calls if k=="prompt"]
        self.assertEqual(len(calls),1)
        self.assertEqual(base64.b64decode(calls[0]["images"][0]["data"]),PNG)
        self.assertIn("分析附件",calls[0]["message"])
        self.assertIn("月 报.csv",calls[0]["message"])
        self.assertNotIn("../",calls[0]["message"])
        folder=next(self.project.root.glob(".pi-input-*"))
        self.assertEqual((folder/"input-2.csv").read_bytes(),b"a,b\n1")
        self.assertEqual(folder.stat().st_mode&0o777,0o700)
        self.assertEqual((folder/"input-2.csv").stat().st_mode&0o777,0o600)
        await s.finish("已完成")
        self.assertFalse(folder.exists())
        self.assertNotIn("photo-id",str(list(self.db.db.execute("SELECT v FROM kv"))))

    async def test_queue_promote_cancel_and_no_caption_commands(self):
        s = self.bind()
        await self.send("先做原任务",21)
        mid = s.run.card
        await self.send(upload(False,caption="/stop"),21)
        await self.tap(mid, "排队", 21)
        self.assertFalse(self.tg.downloads)
        self.assertFalse(s.run.stopping)
        await self.tap(mid,"取消第 1",21)
        self.assertFalse(s.queue)
        self.assertFalse(self.tg.downloads)
        await self.send(upload(caption="补充一张截图"),21)
        key=self.tg.button(mid,"提前补充")
        await self.send(click(key,mid),21)
        await self.send(click(key,mid),21)
        self.assertEqual(self.tg.downloads,["photo-id"])
        self.assertFalse(s.queue)
        self.assertEqual(len([a for k,a in s.pi.calls if k=="steer" and a.get("images")]),1)
        await self.tap(mid,"停止",21)
        self.assertEqual(mid, s.run.card)
        self.assertFalse(s.run.stopping)
        await self.tap(mid,"确认停止",21)
        self.assertTrue(s.run.stopping)
        await s.finish("已停止")
        self.assertFalse(list(self.project.root.glob(".pi-input-*")))

    async def test_invalid_and_failed_attachments_never_submit(self):
        s=self.bind()
        bad=upload()
        bad["message"]["from"]["id"]=456
        await self.send(bad,21)
        await self.send(upload(size=attachments.LIMIT+1),21)
        self.assertFalse(self.tg.downloads)
        self.assertIsNone(s.backend)
        with patch.object(self.tg,"_file_bytes",return_value=b""):
            await self.send(upload(caption="这不应单独执行"),21)
        self.assertIsNone(s.run)
        self.assertFalse(any(k=="prompt" for k,_ in s.pi.calls))
        self.assertFalse(list(self.project.root.glob(".pi-input-*")))

    async def test_image_adapters_and_same_thread_quote(self):
        prompt = attachments.Prompt("task")
        prompt.images = (("input.png","image/png",base64.b64encode(PNG).decode()),)
        self.assertEqual(attachments.codex_parts(prompt)[1],{"type":"localImage","path":"input.png"})
        self.assertEqual(attachments.claude_parts(prompt)[0]["source"]["media_type"],"image/png")
        from pi_remote.agy import Agy
        agy=Agy()
        self.assertEqual(len(agy._prompt_parts(prompt)),1)
        agy.image_input=True
        self.assertEqual(agy._prompt_parts(prompt)[1]["mimeType"],"image/png")
        s=self.bind()
        follow=message("只改这一段")
        follow["message"].update(quote={"text":"小标题"},reply_to_message={
            "message_id":30,"message_thread_id":21,"text":"全部文本"})
        await self.send(follow,21)
        sent=next(a["message"] for k,a in s.pi.calls if k=="prompt")
        self.assertIn("小标题",sent)
        self.assertNotIn("全部文本",sent)


    async def test_open_server_project_and_rename(self):
        import subprocess
        path = self.project.root / "表格 工坊"
        path.mkdir()
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        mid = await self.send("/new")
        await self.tap(mid, "Pi")
        await self.tap(mid, "打开服务器项目")
        await self.tap(mid, "表格 工坊")
        prompt = await self.tap(mid, "修改名称")
        reply = message("核对字段")
        reply["message"]["reply_to_message"] = {"message_id": prompt}
        await self.send(reply)
        await self.tap(mid, "创建对话")
        actor = self.hub.session(123,42)
        self.assertEqual(actor.project.root, path)
        self.assertEqual(actor.topic_name, "核对字段")
        self.assertIsNone(actor.backend)

    async def test_question_card_rejects_media_without_turn_or_queue(self):
        s = self.bind()
        await self.send("开始",21)
        s.pi.events.put_nowait({"type":"extension_ui_request", "id":"fruit",
                                "method":"input", "title":"请填写水果"})
        await until(lambda:s.questions.waiting)
        update=upload(caption="梨")
        update["message"]["reply_to_message"] = self.tg.receipt(self.tg.counter)
        await self.send(update,21)
        self.assertFalse(self.tg.downloads)
        self.assertTrue(s.questions.waiting)
        self.assertFalse(s.queue)
        await self.send("/answer 苹果",21)
        self.assertFalse(s.questions.waiting)

    async def test_expired_confirm_does_not_reuse_pending_file(self):
        mid=await self.send(upload())
        await self.tap(mid,"Pi")
        await self.tap(mid,"demo")
        key=self.tg.button(mid,"创建并发送")
        await self.send(upload(False))
        await self.send(click(key,mid))
        self.assertFalse(self.tg.downloads)
        self.assertFalse(any(k=="createForumTopic" for k,_ in self.tg.calls))

    async def test_native_gateway_hides_old_web_entry(self):
        from pi_remote.miniapp import MiniApp, Unauthorized
        from pi_remote.web_gateway import Gateway
        from tests.test_miniapp import signed
        app = MiniApp(self.hub, "fixture")
        with self.assertRaises(Unauthorized):
            app.authenticate(signed("fixture"))
        gateway = Gateway(app)
        self.assertTrue(gateway.native_only)
        self.assertNotIn("/app.js", gateway.assets)
