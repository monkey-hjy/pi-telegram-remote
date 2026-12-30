"""Exercise real urllib POST serialization against a loopback Bot API contract, not Telegram production."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener

from pi_remote.telegram import Telegram


class BotAPI(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        m = self.path.rsplit("/", 1)[-1]
        p = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((m, p, self.headers["Content-Type"]))
        if m == "deleteMessage":
            result = self.server.messages.pop(p["message_id"], None) is not None
        elif (
            m not in ("sendRichMessage", "editMessageText")
            or "text" in p
            or "parse_mode" in p
            or not isinstance(p.get("rich_message", {}).get("blocks"), list)
        ):
            self.send_error(400)
            return
        else:
            if m == "sendRichMessage":
                mid = self.server.next_id
                self.server.next_id += 1
            else:
                mid = p["message_id"]
            self.server.messages[mid] = {
                "message_id": mid,
                "chat": {"type": "private", "id": p["chat_id"]},
                "rich_message": {"blocks": p["rich_message"]["blocks"]},
            }
            result = self.server.messages[mid]
        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Wire(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_shape_without_production_credentials(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), BotAPI)
        server.messages = {}
        server.requests = []
        server.next_id = 91
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        try:
            bot = Telegram("123:fixture", 777)
            bot.url = f"http://127.0.0.1:{server.server_port}/bot123:fixture/"
            # Force the loopback request to stay local even when a shell exports HTTP_PROXY.
            direct = build_opener(ProxyHandler({}))
            with patch("urllib.request.urlopen", direct.open):
                probe = await bot.richcheck()
            self.assertTrue(probe.passed, probe.note)
            self.assertEqual(
                [m for m, _, _ in server.requests],
                [
                    "sendRichMessage",
                    "editMessageText",
                    "sendRichMessage",
                    "deleteMessage",
                ],
            )
            self.assertTrue(
                all(
                    body["chat_id"] == 777 and content_type == "application/json"
                    for _, body, content_type in server.requests
                )
            )
            self.assertEqual(list(server.messages), [92])
            for method, body, _ in server.requests:
                if method == "sendRichMessage":
                    self.assertIs(body["protect_content"], False)
            self.assertEqual(
                server.requests[2][1]["reply_markup"]["inline_keyboard"],
                [[{"text": "📋 复制", "copy_text": {"text": "ok = 0 < n and a & b"}}]],
            )
            self.assertNotIn("临时过程卡", str(server.messages))
            self.assertEqual(
                server.requests[1][1]["message_id"], server.requests[3][1]["message_id"]
            )
            self.assertTrue(
                all(
                    set(body["rich_message"]) == {"blocks", "skip_entity_detection"}
                    for _, body, _ in server.requests[:-1]
                )
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
