import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import uuid

from .bridge import Bridge
from .config import BACKEND_ALIASES, Refused, load
from .rpc import REQUIRED_FLAGS
from .sessions import Catalog
from .state import State
from .telegram import Telegram, TelegramError


def _run_info(argv, *, cwd=None):
    res = subprocess.run(
        argv,
        cwd=cwd,
        env={k: v for k, v in os.environ.items() if k != "TELEGRAM_BOT_TOKEN"},
        capture_output=True,
        text=True,
        timeout=8,
        check=True,
    )
    return (res.stdout or "") + (res.stderr or "")


def doctor(cfg):
    cwd = cfg.state.parent if cfg.state.parent.is_dir() else None
    if "pi" in cfg.backends:
        helptext = _run_info([cfg.pi, "--offline", "--help"], cwd=cwd)
        missing = [k for k in REQUIRED_FLAGS if k not in helptext]
        if missing:
            raise Refused("Pi 缺少所需选项：" + ", ".join(missing))
        ver = _run_info([cfg.pi, "--offline", "--version"], cwd=cwd).strip()
        print(f"Pi {ver} · 必需 RPC 选项齐备（直接开放 Pi 原生工具与扩展）")
    if "codex" in cfg.backends:
        app_help = _run_info([cfg.codex, "app-server", "--help"], cwd=cwd)
        if "--stdio" not in app_help:
            raise Refused("Codex CLI 缺少 app-server --stdio 支持，请升级 Codex。")
        ver = _run_info([cfg.codex, "--version"], cwd=cwd).strip()
        print(
            f"{ver} · app-server --stdio 就绪"
            f"（approval={cfg.codex_approval_policy}, sandbox={cfg.codex_sandbox}）"
        )
    if "agy" in cfg.backends:
        acp_help = _run_info([cfg.agy, "acp", "--help"], cwd=cwd)
        if "--stdio" not in acp_help:
            raise Refused("Agy CLI 缺少 acp --stdio 支持，请升级 Antigravity CLI。")
        ver = _run_info([cfg.agy, "--version"], cwd=cwd).strip()
        print(f"Agy {ver} · acp --stdio 就绪（skip_permissions={cfg.agy_skip_permissions}）")
    print(f"默认后端：{cfg.backend} · 已启用：{', '.join(cfg.backends)}")
    print(
        "项目："
        + ", ".join(
            f"{p.name}（{p.backend or cfg.backend}）" for p in cfg.projects.values()
        )
    )
    print("白名单用户 ID：" + ", ".join(str(uid) for uid in cfg.allowlist))
    if "pi" in cfg.backends and cfg.pi_extra_args:
        print("Pi 附加参数：" + " ".join(cfg.pi_extra_args))
    if "codex" in cfg.backends and cfg.codex_extra_args:
        print("Codex 附加参数：" + " ".join(cfg.codex_extra_args))
    if "agy" in cfg.backends and cfg.agy_extra_args:
        print("Agy 附加参数：" + " ".join(cfg.agy_extra_args))
    token_state = (
        "已在配置文件设置，未联网验证"
        if cfg.bot_token
        else "已通过环境变量设置，未联网验证"
        if os.getenv("TELEGRAM_BOT_TOKEN")
        else "未设置（离线检查无需 token）"
    )
    print("Telegram token：" + token_state)


def configured_telegram(cfg):
    token = cfg.bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise Refused(
            "请在配置文件中设置 bot_token，或配置 TELEGRAM_BOT_TOKEN 环境变量。"
        )
    return Telegram(token, cfg.owner)


async def check_rich(cfg):
    tg = configured_telegram(cfg)
    me = await tg.call("getMe")
    if me["id"] in cfg.allowlist:
        raise Refused("白名单不能填 Bot 自己的 ID，请填允许私聊的个人 Telegram 数字 ID。")
    result = await tg.richcheck()
    print(result.note)
    return 0 if result.passed else 1


def warn_if_root() -> None:
    if os.geteuid() != 0:
        return
    print(
        "提示：桥接服务与 Pi 将以 root 权限直接运行，Pi 可直接执行当前账号允许的全部命令与文件操作。",
        file=sys.stderr,
    )


def run_bridge(config_path, *, confirmed_root=False):
    del confirmed_root  # 保留参数兼容旧启动命令
    warn_if_root()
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


def desktop(cfg, st, p, sid=None, *, backend=None):
    # 本机人工操作的原生 Pi / Codex 终端，用于与手机端协调会话互斥与交接。
    catalog = Catalog()
    with st.lease(p.root) as lease:
        item = None
        if sid:
            item = catalog.by_id(p, sid, cfg=cfg, backend=backend)
            st.claim(item)
            engine = item.backend
        else:
            engine = backend or p.backend or cfg.backend
        if engine not in cfg.backends:
            raise Refused(f"当前配置未启用 {engine} 后端。")

        if engine == "codex":
            env = dict(os.environ, CODEX_HOME=str(cfg.codex_home))
            env.pop("TELEGRAM_BOT_TOKEN", None)
            before_ids = (
                {s.sid for s in catalog.list([p], cfg=cfg, backend="codex")}
                if not item
                else set()
            )
            cmd = [
                cfg.codex,
                "--no-daemon",
                "-C",
                str(p.root),
                *cfg.codex_extra_args,
            ]
            if item:
                print("Codex 会话 ID：" + item.sid, flush=True)
                cmd.extend(["resume", item.sid])
            ret = subprocess.run(
                cmd,
                cwd=p.root,
                env=env,
                pass_fds=(lease.fd,),
                check=False,
            ).returncode
            if ret:
                raise Refused("Codex 未正常退出；没有自动交接。")
            if item:
                matches = [
                    s
                    for s in catalog.list([p], cfg=cfg, backend="codex")
                    if s.sid == item.sid
                ]
            else:
                after = [
                    s
                    for s in catalog.list([p], cfg=cfg, backend="codex")
                    if s.sid not in before_ids
                ]
                matches = after[:1]
            if len(matches) == 1:
                st.grant(matches[0])
                print(f"已释放（{matches[0].sid}），可以从手机按任务名继续。")
            else:
                print("没有持久化此 Codex 会话，本次未交接。")
            return

        if engine == "agy":
            env = {k: v for k, v in os.environ.items() if k != "TELEGRAM_BOT_TOKEN"}
            before_ids = (
                {
                    s.sid
                    for s in asyncio.run(catalog.list_async([p], cfg=cfg, backend="agy"))
                }
                if not item
                else set()
            )
            cmd = [cfg.agy]
            if cfg.agy_skip_permissions:
                cmd.append("--dangerously-skip-permissions")
            cmd.extend(cfg.agy_extra_args)
            if item:
                print("Agy 会话 ID：" + item.sid, flush=True)
                cmd.extend(["-r", item.sid])
            ret = subprocess.run(
                cmd,
                cwd=p.root,
                env=env,
                pass_fds=(lease.fd,),
                check=False,
            ).returncode
            if ret:
                raise Refused("Agy 未正常退出；没有自动交接。")
            all_agy = asyncio.run(catalog.list_async([p], cfg=cfg, backend="agy"))
            if item:
                matches = [s for s in all_agy if s.sid == item.sid]
            else:
                matches = [s for s in all_agy if s.sid not in before_ids][:1]
            if len(matches) == 1:
                st.grant(matches[0])
                print(f"已释放（{matches[0].sid}），可以从手机按任务名继续。")
            else:
                print("没有检测到可交接的 Agy 会话，本次未交接。")
            return

        if item:
            args = ["--session", str(item.file)]
        else:
            sid = str(uuid.uuid4())
            args = ["--session-id", sid]
        env = dict(os.environ, PI_CODING_AGENT_DIR=str(cfg.agent))
        env.pop("TELEGRAM_BOT_TOKEN", None)
        print("会话 ID：" + sid, flush=True)
        ret = subprocess.run(
            [cfg.pi, "--session-dir", str(p.sessions), *cfg.pi_extra_args, *args],
            cwd=p.root,
            env=env,
            pass_fds=(lease.fd,),
            check=False,
        ).returncode
        if ret:
            raise Refused("Pi 未正常退出；没有自动交接。")
        matches = [
            s for s in catalog.list([p], cfg=cfg, backend="pi") if s.sid == sid
        ]
        if len(matches) == 1:
            st.grant(matches[0])
            print("已释放，可以从手机按任务名继续。")
        else:
            print("没有持久化此会话，本次未交接。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pi / Codex × Telegram 遥控器")
    parser.add_argument(
        "--config",
        default=os.getenv("PI_REMOTE_CONFIG", "config.toml"),
        help="配置文件路径（默认读取 PI_REMOTE_CONFIG 或当前目录的 config.toml）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser(
        "richcheck", help="向首个白名单私聊发送并验证原生消息示例，不轮询、不调用模型"
    )
    run = sub.add_parser("run", help="启动 Telegram 长轮询", allow_abbrev=False)
    run.add_argument(
        "--confirm-root",
        action="store_true",
        help="兼容旧版启动参数（当前 root 账号已默认可直接启动）",
    )
    sub.add_parser("doctor", help="离线检查环境，不调用模型")
    ls = sub.add_parser("sessions", help="本地查找历史及完整 ID")
    ls.add_argument("query", nargs="?", default="")
    ls.add_argument("--backend", choices=("pi", "codex", "agy", "gemini"), default=None)
    hand = sub.add_parser("handoff", help="确认普通终端已退出，将原会话交给手机")
    hand.add_argument("project")
    hand.add_argument("session_id")
    hand.add_argument("--backend", choices=("pi", "codex", "agy", "gemini"), default=None)
    hand.add_argument("--confirm-closed", action="store_true", required=True)
    term = sub.add_parser("desktop", help="用互斥锁启动桌面 Pi / Codex / Agy，正常退出后自动交接")
    term.add_argument("project")
    term.add_argument("session_id", nargs="?")
    term.add_argument("--backend", choices=("pi", "codex", "agy", "gemini"), default=None)
    args = parser.parse_args(argv)
    if getattr(args, "backend", None):
        args.backend = BACKEND_ALIASES.get(args.backend, args.backend)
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
            if args.cmd == "sessions":
                items = (
                    asyncio.run(
                        catalog.list_async(
                            cfg.projects.values(),
                            args.query,
                            cfg=cfg,
                            backend=args.backend,
                        )
                    )
                    if "agy" in cfg.backends and args.backend in (None, "agy")
                    else catalog.list(
                        cfg.projects.values(),
                        args.query,
                        cfg=cfg,
                        backend=args.backend,
                    )
                )
                for s in items:
                    print(f"{s.project.name}\t{s.backend}\t{s.sid}\t{s.title}")
            else:
                if args.project not in cfg.projects:
                    raise Refused("项目未在配置中登记。")
                p = cfg.projects[args.project]
                if args.cmd == "handoff":
                    with st.lease(p.root):
                        st.grant(
                            catalog.by_id(
                                p, args.session_id, cfg=cfg, backend=args.backend
                            )
                        )
                    print("已登记交接；请勿再用普通终端同时打开此会话。")
                elif args.cmd == "desktop":
                    desktop(cfg, st, p, args.session_id, backend=args.backend)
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
