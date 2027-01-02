import secrets
import time
from dataclasses import dataclass

from .config import Refused
from .text import brief


@dataclass(frozen=True)
class Button:
    text: str
    op: str
    arg: object = None
    style: str | None = None


class Panels:
    def __init__(self, tg):
        self.tg = tg
        self.keys = {}

    async def show(self, epoch, text, rows=(), mid=None, *, blocks=None):
        now = time.monotonic()
        fresh = {}
        keys = []
        for row in rows:
            cells = []
            for b in row:
                if b.op == "topic_url":
                    cells.append({"text": brief(b.text, 64), "url": b.arg})
                    continue
                key = next(
                    (
                        k
                        for k, v in self.keys.items()
                        if mid
                        and v[0] == mid
                        and v[1] == epoch
                        and v[2] > now
                        and v[3] == b
                    ),
                    None,
                ) or secrets.token_urlsafe(12)
                fresh[key] = b
                cells.append(
                    dict(
                        text=brief(b.text, 64),
                        callback_data=key,
                        **({"style": b.style} if b.style else {}),
                    )
                )
            if cells:
                keys.append(cells)
        result = await self.tg.card(text, keys, mid, blocks=blocks)
        self.keys = {
            k: v
            for k, v in self.keys.items()
            if v[0] != result and v[1] == epoch and v[2] > now
        }
        for k, b in fresh.items():
            self.keys[k] = (result, epoch, now + 1800, b)
        return result

    def forget(self, mid):
        self.keys = {k: v for k, v in self.keys.items() if v[0] != mid}

    def resolve(self, key, mid, epoch):
        item = self.keys.get(key)
        if (
            not item
            or mid != item[0]
            or epoch != item[1]
            or time.monotonic() >= item[2]
        ):
            raise Refused("这张卡已失效，请发 /menu 重新打开控制台。")
        return item[3]


def paginate(items, page=0, size=6):
    pages = max(1, (len(items) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    return items[page * size : (page + 1) * size], page, pages
