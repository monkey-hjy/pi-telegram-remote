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


async def tidy(tg, chat, db, url):
    """Retire only this bot's two recorded kinds of dashboard, never a whole topic."""
    from .bridge import BRIDGE_COMMANDS
    from .telegram import _valid_id

    await configure(tg, chat, url, "verify")
    scope = {"type": "chat", "chat_id": chat}
    commands = await tg.call("getMyCommands", scope=scope)
    if not isinstance(commands, list) or any(
        not isinstance(c, dict) or c.get("command") not in BRIDGE_COMMANDS for c in commands
    ):
        raise Refused("存在其他来源的命令，未清理。")

    center_key = f"center:{tg.bot_id}:{chat}"
    monitor_key = f"dashboard:monitor:{tg.bot_id}:{chat}"
    center, monitor = db.get(center_key) or {}, db.get(monitor_key) or {}
    if not isinstance(center, dict) or not isinstance(monitor, dict):
        raise Refused("面板记录无效。")
    ids = [center.get("mid"), center.get("pinned"), monitor.get("message_id")]
    if any(mid is not None and not _valid_id(mid) for mid in ids):
        raise Refused("面板地址无效。")
    if any(mid and mid in (center.get("shortcut"), center.get("dedicated")) for mid in ids):
        raise Refused("面板编号冲突，未删除。")
    if commands:
        if await tg.call("deleteMyCommands", scope=scope) is not True:
            raise Refused("命令菜单清理未确认。")
        if await tg.call("getMyCommands", scope=scope) != []:
            raise Refused("仍有私聊命令，请核实。")

    removed = missing = 0
    for mid in dict.fromkeys(mid for mid in ids if mid):
        try:
            if await tg.call("deleteMessage", chat_id=chat, message_id=mid) is not True:
                raise Refused("面板删除未确认。")
            removed += 1
        except TelegramError as e:
            if e.code != 400 or "message to delete not found" not in str(e).lower():
                raise
            missing += 1
        if monitor.get("message_id") == mid:
            db.set(monitor_key, None)
        for field in ("mid", "pinned"):
            if center.get(field) == mid:
                center.pop(field)
        db.set(center_key, center)

    # Keep the reserved topic and its reply tombstones. Its messages must never
    # become prompts to the default backend just because a menu was retired.
    center.update(single_entry=True, widget=False)
    db.set(center_key, center)
    return len(commands), removed, missing


async def main():
    from .__main__ import configured_telegram

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enable", "verify", "restore", "tidy", "classic"))
    parser.add_argument("--url", required=True)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    cfg = load(args.config)
    tg = configured_telegram(cfg)
    if args.action in ("tidy", "classic"):
        from .state import State

        st = State(cfg.state)
        try:
            with st.lease("bridge-service"):
                for chat in cfg.allowlist:
                    if args.action == "classic":
                        key = f"center:{tg.bot_id}:{chat}"
                        saved = st.get(key) or {}
                        saved.pop("single_entry", None)
                        st.set(key, saved)
                    else:
                        count, removed, missing = await tidy(tg, chat, st, args.url)
                        print(f"移除命令 {count} 条，删除旧面板 {removed} 张，已不存在 {missing} 张。")
        finally:
            st.db.close()
        return
    for chat in cfg.allowlist:
        await configure(tg, chat, args.url, args.action)
    print(f"Telegram 私聊菜单核验成功，共 {len(cfg.allowlist)} 个白名单账号。")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (Refused, TelegramError, OSError, ValueError):
        raise SystemExit("菜单操作未确认，请核实地址、私聊和已有菜单，未自动重试。") from None
