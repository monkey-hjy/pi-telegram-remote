import argparse
import asyncio
import getpass
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import uuid
import warnings
from dataclasses import replace

from .agy import agy_data_args
from .backend import backend_label
from .bridge import Bridge
from .config import BACKEND_ALIASES, VALID_BACKENDS, Refused, load
from .rpc import REQUIRED_FLAGS
from .sessions import Catalog
from .state import State, check_state_directory
from .telegram import Telegram, TelegramError

log = logging.getLogger(__name__)


def _cli_env(**settings):
    env = dict(os.environ, **settings)
    env.pop("TELEGRAM_BOT_TOKEN", None)
    env.pop("PI_REMOTE_CONFIG", None)
    return env


def _run_info(argv, *, cwd=None, env):
    res = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=8,
        check=True,
    )
    return (res.stdout or "") + (res.stderr or "")


def _check_cli(cfg, name, help_args, required, *, version_args=("--version",), **settings):
    label = backend_label(name)
    binary = getattr(cfg, name)
    cwd = cfg.state.parent if cfg.state.parent.is_dir() else None
    env = _cli_env(**settings)
    try:
        helptext = _run_info([binary, *help_args], cwd=cwd, env=env)
        # 比如 --model 不能代替 --mode。
        missing = [
            flag
            for flag in required
            if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", helptext)
        ]
        if missing:
            raise Refused(f"{label} CLI 缺少必需选项：" + ", ".join(missing))
        version = _run_info([binary, *version_args], cwd=cwd, env=env)
    except OSError:
        raise Refused(f"无法启动 {label} CLI，请检查 [{name}].bin、PATH 和文件权限。") from None
    except subprocess.SubprocessError:
        raise Refused(f"{label} CLI 的帮助或版本检查失败，请在终端单独检查。") from None
    # CLI 的诊断信息可能含账号、路径或环境变量。只输出版本号。
    match = re.search(r"(?<![\w.])[vV]?(\d+\.\d+(?:\.\d+)?)(?![\w.])", version)
    return match.group(1) if match else "版本号未识别"


def doctor(cfg):
    if cfg.state.exists():
        check_state_directory(cfg.state)
    if "pi" in cfg.backends:
        ver = _check_cli(
            cfg,
            "pi",
            ("--offline", "--help"),
            REQUIRED_FLAGS,
            version_args=("--offline", "--version"),
            PI_CODING_AGENT_DIR=str(cfg.agent),
        )
        print(f"Pi {ver} · 必需 RPC 选项齐备（沿用原生工具和扩展权限）")
    if "codex" in cfg.backends:
        ver = _check_cli(
            cfg, "codex", ("app-server", "--help"), ("--stdio",), CODEX_HOME=str(cfg.codex_home)
        )
        print(
            f"Codex {ver} · app-server --stdio 就绪"
            f"（approval={cfg.codex_approval_policy}, sandbox={cfg.codex_sandbox}）"
        )
    if "agy" in cfg.backends:
        required = ["--stdio"]
        if agy_data_args(cfg):
            required.append("--app-data-dir")
        ver = _check_cli(cfg, "agy", ("acp", "--help"), required)
        print(f"Agy {ver} · acp --stdio 就绪（skip_permissions={cfg.agy_skip_permissions}）")
    if "claude" in cfg.backends:
        ver = _check_cli(
            cfg,
            "claude",
            ("--help",),
            (
                "--input-format",
                "--output-format",
                "stream-json",
                "--verbose",
                "--include-partial-messages",
                "--replay-user-messages",
                "--permission-mode",
                "--permission-prompt-tool",
                "--session-id",
            ),
        )
        print(f"Claude {ver} · stream-json 就绪（permission_mode={cfg.claude_permission_mode}）")
    print(f"默认后端：{cfg.backend} · 已启用：{', '.join(cfg.backends)}")
    print(f"项目数：{len(cfg.projects)} · 白名单用户数：{len(cfg.allowlist)}")
    if cfg.bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
        tg = configured_telegram(cfg)
        if tg.bot_id in cfg.allowlist:
            raise Refused("白名单不能填 Bot 自己的 ID，请填允许私聊的个人 Telegram 数字 ID。")
        source = "配置文件" if cfg.bot_token else "环境变量"
        print(f"Telegram token：已通过{source}设置，未联网验证")
    else:
        print("Telegram token：未设置（离线检查无需 token）")


def configured_telegram(cfg, *, prompt_token=False):
    token = cfg.bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token and prompt_token and sys.stdin.isatty() and sys.stderr.isatty():
        try:
            with warnings.catch_warnings():
                # getpass 默认可能降级到可见输入。宁可退出也不要回显凭据。
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Telegram Bot Token（粘贴后按回车，不回显）：").strip()
        except (EOFError, OSError, getpass.GetPassWarning):
            raise Refused("终端无法安全读取 Token，请在配置文件中设置 bot_token。") from None
    if not token:
        raise Refused("请在配置文件中设置 bot_token，或配置 TELEGRAM_BOT_TOKEN 环境变量。")
    return Telegram(token, cfg.owner)


async def check_rich(cfg, *, prompt_token=False):
    tg = configured_telegram(cfg, prompt_token=prompt_token)
    me = await tg.call("getMe")
    if me["id"] in cfg.allowlist:
        raise Refused("白名单不能填 Bot 自己的 ID，请填允许私聊的个人 Telegram 数字 ID。")
    result = await tg.richcheck()
    print(result.note)
    return 0 if result.passed else 1


def _check_root(confirmed):
    if os.geteuid() != 0:
        return
    if not confirmed:
        raise Refused(
            "请用专用非 root 账号启动。确需以 root 执行时，请在子命令后显式添加 --confirm-root。"
        )
    print("警告：Agent 将以 root 身份运行，可能改动系统文件。", file=sys.stderr)


def _warn_permissions(cfg):
    if "pi" in cfg.backends:
        log.warning("Pi 沿用本机工具和扩展权限，项目目录不提供系统隔离。")
    if "codex" in cfg.backends and cfg.codex_sandbox == "danger-full-access":
        log.warning("已显式启用 Codex danger-full-access。")
    if "agy" in cfg.backends and cfg.agy_skip_permissions:
        log.warning("已显式启用 Agy skip_permissions。")
    if "claude" in cfg.backends and cfg.claude_permission_mode == "bypassPermissions":
        log.warning("已显式启用 Claude bypassPermissions。")


def run_bridge(config_path, *, confirmed_root=False, prompt_token=False):
    _check_root(confirmed_root)
    cfg = load(config_path)
    _warn_permissions(cfg)
    tg = configured_telegram(cfg, prompt_token=prompt_token)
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


def _check_session_backend(cfg, engine):
    if engine == "claude" or (engine is None and cfg.backends == ("claude",)):
        raise Refused("Claude 暂不支持本地历史查询、桌面启动或会话交接。")
    if engine is not None and engine not in cfg.backends:
        raise Refused(f"当前配置未启用 {engine} 后端。")


def _list_sessions(catalog, cfg, projects, backend, query=""):
    if "agy" in cfg.backends and backend in (None, "agy"):
        return asyncio.run(catalog.list_async(projects, query, cfg=cfg, backend=backend))
    return catalog.list(projects, query, cfg=cfg, backend=backend)


def desktop(cfg, st, p, sid=None, *, backend=None):
    # 不指定后端接续会话时，以本地历史记录为准。新建会话才使用项目默认值。
    engine = backend if sid else (backend or p.backend or cfg.backend)
    _check_session_backend(cfg, engine)
    catalog = Catalog()
    with st.lease(p.root) as lease:
        item = None
        if sid:
            item = catalog.by_id(p, sid, cfg=cfg, backend=backend)
            engine = item.backend
            _check_session_backend(cfg, engine)
        before_ids = set()
        if engine == "codex":
            env = _cli_env(CODEX_HOME=str(cfg.codex_home))
            cmd = [
                cfg.codex,
                "--no-daemon",
                "-C",
                str(p.root),
                "--sandbox",
                cfg.codex_sandbox,
                "--ask-for-approval",
                cfg.codex_approval_policy,
                *cfg.codex_extra_args,
            ]
            if item:
                cmd.extend(["resume", item.sid])
        elif engine == "agy":
            env = _cli_env()
            cmd = [cfg.agy, *agy_data_args(cfg, desktop=True)]
            if cfg.agy_skip_permissions:
                cmd.append("--dangerously-skip-permissions")
            cmd.extend(cfg.agy_extra_args)
            if item:
                cmd.extend(["-r", item.sid])
        elif engine == "pi":
            env = _cli_env(PI_CODING_AGENT_DIR=str(cfg.agent))
            cmd = [cfg.pi, "--session-dir", str(p.sessions), *cfg.pi_extra_args]
            if item:
                cmd.extend(["--session", str(item.file)])
            else:
                sid = str(uuid.uuid4())
                cmd.extend(["--session-id", sid])
        else:
            raise Refused("此后端不支持桌面启动。")

        if item:
            st.claim(item)
        elif not sid:
            before_ids = {s.sid for s in _list_sessions(catalog, cfg, [p], engine)}
        if sid:
            print(f"{backend_label(engine)} 会话 ID：{sid}", flush=True)
        try:
            ret = subprocess.run(
                cmd,
                cwd=p.root,
                env=env,
                pass_fds=(lease.fd,),
                check=False,
            ).returncode
        except (FileNotFoundError, PermissionError):
            # exec 之前失败时没有客户端持有会话，可以恢复原签名的登记。
            if item:
                st.grant(item)
            raise Refused(
                f"无法启动 {backend_label(engine)}，请检查 CLI 路径和执行权限。"
            ) from None
        if ret:
            raise Refused(f"{backend_label(engine)} 未正常退出，没有自动交接。")
        after = _list_sessions(catalog, cfg, [p], engine)
        if sid:
            matches = [s for s in after if s.sid == sid]
        else:
            matches = [s for s in after if s.sid not in before_ids]
        if len(matches) == 1:
            st.grant(matches[0])
            print(f"已释放（{matches[0].sid}），可以从手机按任务名继续。")
        elif matches:
            print("检测到多个候选会话，未自动交接。请用 sessions 核对 ID 后手动 handoff。")
        else:
            print("没有找到持久化的会话，本次未交接。")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Pi / Codex / Agy / Claude × Telegram 遥控器", allow_abbrev=False
    )
    parser.add_argument(
        "--config",
        default=os.getenv("PI_REMOTE_CONFIG") or "config.toml",
        help="配置文件路径（默认读取 PI_REMOTE_CONFIG 或当前目录的 config.toml）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    richcheck = sub.add_parser(
        "richcheck",
        help="向首个白名单私聊发送并验证原生消息示例，不轮询、不调用模型",
        allow_abbrev=False,
    )
    run = sub.add_parser("run", help="启动 Telegram 长轮询", allow_abbrev=False)
    sub.add_parser("doctor", help="离线检查环境，不调用模型")
    ls = sub.add_parser("sessions", help="本地查找历史及完整 ID")
    ls.add_argument("query", nargs="?", default="")
    hand = sub.add_parser(
        "handoff", help="确认普通终端已退出，将原会话交给手机", allow_abbrev=False
    )
    hand.add_argument("project")
    hand.add_argument("session_id")
    hand.add_argument("--confirm-closed", action="store_true", required=True)
    term = sub.add_parser(
        "desktop", help="用互斥锁启动桌面 Pi / Codex / Agy，正常退出后自动交接", allow_abbrev=False
    )
    term.add_argument("project")
    term.add_argument("session_id", nargs="?")
    for command in (ls, hand, term):
        command.add_argument(
            "--include-workspaces", action="store_true",
            help="同时查找 /projects 中的 Git 子项目和本工具登记的独立工作树",
        )
        command.add_argument(
            "--backend",
            choices=(*VALID_BACKENDS, *BACKEND_ALIASES),
            help="可交接 Pi、Codex、Agy 会话。Claude 暂不支持本地历史与交接。",
        )
    for command in (run, term):
        command.add_argument(
            "--confirm-root", action="store_true", help="明确同意以 root 权限启动 Agent（高风险）"
        )
    for command in (run, richcheck):
        command.add_argument(
            "--prompt-token", action="store_true", help="未配置 Token 时在交互式终端中隐藏输入"
        )
    args = parser.parse_args(argv)
    if getattr(args, "backend", None):
        args.backend = BACKEND_ALIASES.get(args.backend, args.backend)
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.cmd == "run":
            run_bridge(
                args.config, confirmed_root=args.confirm_root, prompt_token=args.prompt_token
            )
            return 0
        cfg = load(args.config)
        if args.cmd == "doctor":
            doctor(cfg)
            return 0
        if args.cmd == "richcheck":
            return asyncio.run(check_rich(cfg, prompt_token=args.prompt_token))
        _check_session_backend(cfg, args.backend)
        if args.include_workspaces:
            from .workspaces import discover

            cfg = replace(cfg, projects={**discover(cfg), **cfg.projects})
        if args.cmd == "sessions":
            items = _list_sessions(Catalog(), cfg, cfg.projects.values(), args.backend, args.query)
            for s in items:
                print(f"{s.project.name}\t{s.backend}\t{s.sid}\t{s.title}")
            return 0
        if args.project not in cfg.projects:
            raise Refused("项目未在配置中登记。")
        p = cfg.projects[args.project]
        if args.cmd == "desktop":
            if not args.session_id:
                _check_session_backend(cfg, args.backend or p.backend or cfg.backend)
            _check_root(args.confirm_root)
        st = State(cfg.state)
        try:
            if args.cmd == "handoff":
                with st.lease(p.root):
                    item = Catalog().by_id(p, args.session_id, cfg=cfg, backend=args.backend)
                    _check_session_backend(cfg, item.backend)
                    st.grant(item)
                print("已登记交接，请勿再用普通终端同时打开此会话。")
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
