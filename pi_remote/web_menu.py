"""Explicitly set, inspect or restore the private Mini App button. Never sends chat messages."""

import argparse
import asyncio
from pathlib import Path
from urllib.parse import urlsplit

from .config import Refused, load
from .telegram import TelegramError


async def configure(tg, chat, url, action):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or parts.path not in ("/", "")):
        raise Refused("需要独立的 HTTPS 根地址。")
    web = {"type": "web_app", "text": "对话中心", "web_app": {"url": url}}
    default = {"type": "default"}
    before, after = (web, default) if action == "restore" else (default, web)
    current = await tg.call("getChatMenuButton", chat_id=chat)
    if current == after:
        return
    if action == "verify" or current != before:
        raise Refused("菜单与预期不符，未覆盖其他入口。")
    try:
        await tg.call("setChatMenuButton", chat_id=chat, menu_button=after)
    except TelegramError:
        pass  # resolve unknown delivery by reading, not resending
    if await tg.call("getChatMenuButton", chat_id=chat) != after:
        raise Refused("未能核实菜单变更。")


async def main():
    from .__main__ import configured_telegram

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enable", "verify", "restore"))
    parser.add_argument("--url", required=True)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    cfg = load(args.config)
    tg = configured_telegram(cfg)
    for chat in cfg.allowlist:
        await configure(tg, chat, args.url, args.action)
    print(f"Telegram 私聊菜单核验成功，共 {len(cfg.allowlist)} 个白名单账号。")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (Refused, TelegramError, OSError, ValueError):
        raise SystemExit("菜单操作未确认，请核实地址、私聊和已有菜单，未自动重试。") from None
