import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import uuid

from . import file_access
from .bridge import Bridge
from .config import Refused, load
from .rpc import FLAGS
from .sessions import Catalog
from .state import State
from .telegram import Telegram, TelegramError


def doctor(cfg):
    def info(flag):
        return subprocess.run(
            [cfg.pi, "--offline", flag],
            cwd=cfg.state.parent if cfg.state.parent.is_dir() else None,
            env={k: v for k, v in os.environ.items() if k != "TELEGRAM_BOT_TOKEN"},
            capture_output=True,
            text=True,
            timeout=8,
            check=True,
        ).stdout

    helptext = info("--help")
    missing = [
        k for k in FLAGS + ["--session-id", "--session-dir"] if k not in helptext
    ]
    if missing:
        raise Refused("Pi 缺少所需选项：" + ", ".join(missing))
    print(
        "Pi "
        + info("--version").strip()
        + " · 必需启动选项齐备（实际启动还会做工具握手）"
    )
    print(
        "项目："
        + ", ".join(
            f"{p.name}（"
            + (
                "受信工作区"
                if p.trusted
                else "修改需审批"
                if p.writable
                else "项目内只读"
            )
            + "）"
            for p in cfg.projects.values()
        )
    )
    print(
        "Telegram token："
        + (
            "已设置，未联网验证"
            if os.getenv("TELEGRAM_BOT_TOKEN")
            else "未设置（离线检查无需 token）"
        )
    )


def configured_telegram(cfg):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise Refused("请在本机配置 TELEGRAM_BOT_TOKEN，不要把 token 发到聊天里。")
    return Telegram(token, cfg.owner)


async def check_rich(cfg):
    tg = configured_telegram(cfg)
    me = await tg.call("getMe")
    if me["id"] == cfg.owner:
        raise Refused("请先配置本人的 Telegram 数字 ID，不是 Bot ID。")
    result = await tg.richcheck()
    print(result.note)
    return 0 if result.passed else 1


def require_root_consent(*, confirmed: bool) -> None:
    if os.geteuid() != 0:
        return
    print(
        "警告：桥接服务和它启动的 Pi 将以 root 权限运行。请确认程序、配置和工作目录均可信；推荐使用专用低权限账号。",
        file=sys.stderr,
    )
    if confirmed:
        print("已通过 --confirm-root 确认本次 root 启动。", file=sys.stderr)
        return
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise Refused(
            "无法在终端确认 root 启动。若已核实安全，请显式使用 run --confirm-root。"
        )
    phrase = "ALLOW ROOT"
    print(
        f"确认承担风险请输入 {phrase} 并回车，直接回车取消：",
        end="",
        file=sys.stderr,
        flush=True,
    )
    try:
        answer = sys.stdin.readline()
    except (KeyboardInterrupt, EOFError):
        raise Refused("已取消 root 启动。") from None
    if answer.rstrip("\r\n") != phrase:
        raise Refused("未确认，桥接服务未启动。")


def run_bridge(config_path, *, confirmed_root=False):
    # Confirm before the event loop, config loading, state creation or network access.
    require_root_consent(confirmed=confirmed_root)
    cfg = load(config_path)
    tg = configured_telegram(cfg)
    st = State(cfg.state)
    try:
        asyncio.run(_poll(cfg, st, tg))
    finally:
        st.db.close()


async def _poll(cfg, st, tg):
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await Bridge(cfg, st, tg).serve()
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def desktop(cfg, st, p, sid=None):
    # This is a local, human-operated Pi terminal, not a Telegram execution endpoint.
    catalog = Catalog()
    with st.lease(p.root) as lease:
        if sid:
            item = catalog.by_id(p, sid)
            st.claim(item)
            args = ["--session", str(item.file)]
        else:
            sid = str(uuid.uuid4())
            args = ["--session-id", sid]
        env = dict(os.environ, PI_CODING_AGENT_DIR=str(cfg.agent))
        env.pop("TELEGRAM_BOT_TOKEN", None)
        print("会话 ID：" + sid, flush=True)
        ret = subprocess.run(
            [cfg.pi, "--session-dir", str(p.sessions), *args],
            cwd=p.root,
            env=env,
            pass_fds=(lease.fd,),
            check=False,
        ).returncode
        if ret:
            raise Refused("Pi 未正常退出；没有自动交接。")
        matches = [s for s in catalog.list([p]) if s.sid == sid]
        if len(matches) == 1:
            st.grant(matches[0])
            print("已释放，可以从手机按任务名继续。")
        else:
            print("没有持久化此会话，本次未交接。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pi × Telegram 单用户遥控器")
    parser.add_argument("--config", default="config.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser(
        "richcheck", help="向本人私聊发送并验证原生消息示例，不轮询、不调用 Pi"
    )
    run = sub.add_parser("run", help="启动 Telegram 长轮询", allow_abbrev=False)
    run.add_argument(
        "--confirm-root",
        action="store_true",
        help="明确接受本次以 root 运行的风险（适用于无交互终端的服务；不提权）",
    )
    sub.add_parser("doctor", help="离线检查环境，不调用模型")
    ls = sub.add_parser("sessions", help="本地查找历史及完整 ID")
    ls.add_argument("query", nargs="?", default="")
    hand = sub.add_parser("handoff", help="确认普通终端已退出，将原会话交给手机")
    hand.add_argument("project")
    hand.add_argument("session_id")
    hand.add_argument("--confirm-closed", action="store_true", required=True)
    sub.add_parser("trash-list", help="本机列出回收记录")
    recover = sub.add_parser("restore", help="本机还原回收对象，不覆盖原路径上的新文件")
    recover.add_argument("receipt_id")
    term = sub.add_parser("desktop", help="用互斥锁启动桌面 Pi，正常退出后自动交接")
    term.add_argument("project")
    term.add_argument("session_id", nargs="?")
    args = parser.parse_args(argv)
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.cmd == "run":
            run_bridge(args.config, confirmed_root=args.confirm_root)
            return 0
        cfg = load(args.config)
        if args.cmd == "doctor":
            doctor(cfg)
            return 0
        if args.cmd == "richcheck":
            return asyncio.run(check_rich(cfg))
        st = State(cfg.state)
        catalog = Catalog()
        try:
            if args.cmd == "trash-list":
                for key, status, path in st.trash_items():
                    print(f"{key}\t{status}\t{path}")
            elif args.cmd == "restore":
                print("已还原：" + str(file_access.restore(st, args.receipt_id)))
            elif args.cmd == "sessions":
                for s in catalog.list(cfg.projects.values(), args.query):
                    print(f"{s.project.name}\t{s.sid}\t{s.title}")
            else:
                if args.project not in cfg.projects:
                    raise Refused("项目未在配置中登记。")
                p = cfg.projects[args.project]
                if args.cmd == "handoff":
                    with st.lease(p.root):
                        st.grant(catalog.by_id(p, args.session_id))
                    print("已登记交接；请勿再用普通 Pi 同时打开此会话。")
                elif args.cmd == "desktop":
                    desktop(cfg, st, p, args.session_id)
        finally:
            st.db.close()
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    except (
        Refused,
        TelegramError,
        ValueError,
        OSError,
        KeyError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
