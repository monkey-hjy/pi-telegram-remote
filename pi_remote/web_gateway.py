"""Optional SCGI gateway. Nginx terminates TLS and forwards a single bounded request."""

import asyncio
import grp
import json
import logging
import os
import stat
from http import HTTPStatus
from pathlib import Path

from .config import Refused
from .miniapp import MiniApp, Unauthorized
from .telegram import TelegramError
from .text import brief

log = logging.getLogger(__name__)
TYPES = {"/": ("miniapp.html", "text/html"), "/app.js": ("miniapp.js", "text/javascript"),
         "/app.css": ("miniapp.css", "text/css")}


class Gateway:
    def __init__(self, app):
        self.app = app
        self.clients = set()
        self.native_only = all((app.hub.db.get(f"center:{app.hub.tg.bot_id}:{uid}") or {}).get("native_dialogs")
                               for uid in app.cfg.allowlist)
        if self.native_only:
            self.assets = {"/": (200, "text/plain", "对话已迁回 Telegram 私聊，请直接发送 /center。".encode())}
            return
        self.assets = {url: (200, mime, Path(__file__).with_name(name).read_bytes())
                       for url, (name, mime) in TYPES.items()}

    @staticmethod
    def response(code, payload):
        return code, "application/json", json.dumps(payload, ensure_ascii=False).encode()

    async def route(self, reader):
        async with asyncio.timeout(6):
            head = await reader.readuntil(b":")
            if len(head) > 6 or not head[:-1].isdigit() or not 1 <= int(head[:-1]) <= 4096:
                raise ValueError
            fields = await reader.readexactly(int(head[:-1])+1)
            if not fields.endswith(b"\0,"):
                raise ValueError
            items = fields[:-2].split(b"\0")
            params = dict(zip(items[::2], items[1::2], strict=True))
            size = int(params[b"CONTENT_LENGTH"])
            method = params[b"REQUEST_METHOD"]
            path = params[b"PATH_INFO"].decode("ascii")
            if method in (b"GET", b"HEAD") and not size:
                return self.assets.get(path, self.response(404, {}))
            if self.native_only:
                return self.response(410, {"error": "请在 Telegram 私聊发送 /center。"})
            if (method != b"POST" or path != "/api" or not 0 < size <= 65536
                    or params.get(b"CONTENT_TYPE") != b"application/json"
                    or not params.get(b"HOST") or params.get(b"ORIGIN") != b"https://"+params[b"HOST"]):
                return self.response(403, {"error": "请求来源不符"})
            data = json.loads((await reader.readexactly(size)).decode())
        try:
            return self.response(200, await self.app.handle(data))
        except Unauthorized:
            return self.response(401, {"error": "请从 Telegram 白名单私聊菜单重新打开。"})
        except Refused as e:
            return self.response(409, {"error": brief(e, 180)})
        except (TelegramError, OSError):
            return self.response(502, {"error": "未取得完整回执，请核对原话题。没有自动重发。"})

    async def serve(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            try:
                code, mime, body = await self.route(reader)
            except (KeyError, ValueError, RecursionError, asyncio.IncompleteReadError,
                    asyncio.LimitOverrunError, TimeoutError):
                code, mime, body = self.response(400, {"error": "无效请求"})
            except Exception as e:
                log.error("网页请求未完成：%s", type(e).__name__)
                code, mime, body = self.response(500, {"error": "操作未确认，请核实状态。"})
            writer.write((f"Status: {code} {HTTPStatus(code).phrase}\r\n"
                          f"Content-Type: {mime}; charset=utf-8\r\n"
                          f"Content-Length: {len(body)}\r\n\r\n").encode()+body)
            await asyncio.wait_for(writer.drain(), 8)
        except (TimeoutError, OSError):
            pass
        finally:
            writer.close()
            self.clients.discard(task)

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        if self.clients:
            await asyncio.gather(*list(self.clients), return_exceptions=True)


async def start(hub):
    path = os.environ.get("PI_REMOTE_MINIAPP_SOCKET")
    if not path:
        return None
    token = hub.cfg.bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise Refused("网页入口需要使用外置配置或环境变量提供 Bot 凭据。")
    parent = Path(path).parent.stat()
    if (not Path(path).is_absolute() or parent.st_uid != os.getuid()
            or stat.S_IMODE(parent.st_mode) & 0o022):
        raise Refused("网页套接字目录不安全。")
    gateway = Gateway(MiniApp(hub, token))
    gateway.server = await asyncio.start_unix_server(gateway.serve, path, limit=8192, start_serving=False)
    try:
        group = os.environ.get("PI_REMOTE_MINIAPP_GROUP")
        if group:
            os.chown(path, -1, grp.getgrnam(group).gr_gid)
        os.chmod(path, 0o660)
        await gateway.server.start_serving()
    except BaseException:
        await gateway.close()
        raise
    log.info("Mini App 本机接口已就绪。")
    return gateway
