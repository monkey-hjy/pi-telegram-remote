"""读取本地配置，校验项目、白名单和各后端的原生权限选项。"""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

VALID_BACKENDS = ("pi", "codex", "agy", "claude")
BACKEND_ALIASES = {"gemini": "agy", "cc": "claude"}
VALID_CODEX_APPROVALS = ("untrusted", "on-failure", "on-request", "never")
VALID_CODEX_SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
VALID_CLAUDE_PERMISSIONS = ("default", "acceptEdits", "plan", "dontAsk", "bypassPermissions")


class Refused(ValueError):
    """面向用户的安全拒绝提示（不包含凭据或原始 RPC 数据）。"""


@dataclass(frozen=True)
class Project:
    name: str
    root: Path
    sessions: Path
    backend: str | None = None


@dataclass(frozen=True)
class Config:
    owner: int = field(repr=False)
    pi: str
    state: Path
    agent: Path
    projects: dict[str, Project]
    preview: bool = False
    pi_extra_args: tuple[str, ...] = field(default=(), repr=False)
    config_file: Path | None = None
    bot_token: str = field(default="", repr=False)
    allowed_users: tuple[int, ...] = field(default=(), repr=False)
    backend: str = "pi"
    backends: tuple[str, ...] = ("pi",)
    codex: str = "codex"
    codex_home: Path = field(default_factory=lambda: Path.home() / ".codex")
    codex_extra_args: tuple[str, ...] = field(default=(), repr=False)
    codex_approval_policy: str = "on-request"
    codex_sandbox: str = "workspace-write"
    agy: str = "agy"
    agy_home: Path = field(default_factory=lambda: Path.home() / ".gemini" / "antigravity-cli")
    agy_extra_args: tuple[str, ...] = field(default=(), repr=False)
    agy_skip_permissions: bool = False
    claude: str = "claude"
    claude_permission_mode: str = "default"
    idle_release_minutes: int = 0

    @property
    def allowlist(self) -> tuple[int, ...]:
        if not self.allowed_users:
            return (self.owner,)
        return (
            self.allowed_users
            if self.owner in self.allowed_users
            else (self.owner, *self.allowed_users)
        )


def _expanduser(value):
    try:
        return Path(value).expanduser()
    except RuntimeError:
        raise Refused("无法展开配置中的用户主目录。") from None


def expanded(value):
    if not isinstance(value, (str, Path)) or "\x00" in str(value):
        raise Refused("配置中的目录须为路径字符串。")
    p = _expanduser(value)
    if not p.is_absolute():
        raise Refused("配置中的目录须为绝对路径或以 ~ 开头。")
    return p.resolve()


def overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def _binary(data, name, section):
    value = data.get(f"{name}_bin", section.get("bin", name))
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise Refused(f"{name} bin 必须是非空字符串。")
    value = value.strip()
    # doctor 和后端的工作目录不同。保留 current 等符号链接，以便自动更新。
    if "/" in value:
        if value.startswith("~/"):
            value = str(_expanduser(value))
        if not Path(value).is_absolute():
            raise Refused(f"{name} bin 请使用可执行文件名、绝对路径或以 ~/ 开头的路径。")
    return value


def _extra_args(data, top_key="pi_extra_args", section_key="pi"):
    raw = data.get(top_key)
    section = data.get(section_key)
    if raw is None and isinstance(section, dict):
        raw = section.get("extra_args")
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(
        isinstance(v, str) and v.strip() and "\x00" not in v for v in raw
    ):
        raise Refused(f"{top_key} / [{section_key}].extra_args 必须是非空字符串数组。")
    return tuple(raw)


def _backend_name(value, *, allow_none=False):
    if value is None and allow_none:
        return None
    raw = value.strip().lower() if isinstance(value, str) else ""
    norm = BACKEND_ALIASES.get(raw, raw)
    if norm not in VALID_BACKENDS:
        raise Refused("backend 只能是 pi、codex、agy 或 claude。")
    return norm


def _backends(data, project_backends):
    # 仅显式选择后端才能启用它。保留未使用的 CLI 路径不应触发 doctor 检查。
    raw = data.get("backends")
    if raw is None:
        default = _backend_name(data.get("backend", "pi"))
        return default, tuple(dict.fromkeys((default, *project_backends)))
    if not isinstance(raw, list) or not raw:
        raise Refused("backends 必须是非空数组（可选 pi、codex、agy、claude）。")
    enabled = tuple(dict.fromkeys(_backend_name(item) for item in raw))
    default = _backend_name(data.get("backend", enabled[0]))
    for name in (default, *project_backends):
        if name not in enabled:
            raise Refused(f"默认或项目后端 {name} 未在 backends 中启用。")
    return default, enabled


def _bot_token(data):
    tg = data.get("telegram", {})
    raw = data.get("bot_token") if "bot_token" in data else tg.get("bot_token", "")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise Refused("bot_token 必须是字符串。")
    return raw.strip()


def _allowed_users(data):
    tg = data.get("telegram", {})
    raw_owner = data.get("owner_id") if "owner_id" in data else tg.get("owner_id")
    raw_list = (
        data.get("allowed_user_ids") if "allowed_user_ids" in data else tg.get("allowed_user_ids")
    )
    ids = []
    if raw_owner is not None:
        if type(raw_owner) is not int or not 0 <= raw_owner < 2**52:
            raise Refused("owner_id 必须是正整数 Telegram 数字用户 ID。")
        if raw_owner > 0:
            ids.append(raw_owner)
    if raw_list is not None:
        if not isinstance(raw_list, list) or not all(
            type(v) is int and 0 < v < 2**52 for v in raw_list
        ):
            raise Refused("allowed_user_ids 必须是正整数 Telegram 数字用户 ID 数组。")
        ids.extend(raw_list)
    if not ids:
        raise Refused(
            "请在配置文件中设置 allowed_user_ids（或 owner_id），填写允许私聊的 Telegram 数字用户 ID。"
        )
    return ids[0], tuple(dict.fromkeys(ids))


def load(path):
    path = _expanduser(path)
    try:
        with path.open("rb") as f:
            d = tomllib.load(f)
    except FileNotFoundError:
        raise Refused(
            "未找到配置文件，请检查 --config、PI_REMOTE_CONFIG 或当前目录的 config.toml。"
        ) from None
    except (IsADirectoryError, PermissionError):
        raise Refused("无法读取配置文件，请检查文件路径与读取权限。") from None
    for name in ("telegram", *VALID_BACKENDS, "gemini"):
        if name in d and not isinstance(d[name], dict):
            raise Refused(f"[{name}] 必须是 TOML 表。")
    owner, allowed_users = _allowed_users(d)
    bot_token = _bot_token(d)
    state = expanded(d.get("state_dir", "~/.local/state/pi-telegram-remote"))
    pi_section = d.get("pi", {})
    agent = expanded(d.get("agent_dir", pi_section.get("agent_dir", "~/.pi/agent")))
    codex_section = d.get("codex", {})
    codex_home = expanded(d.get("codex_home", codex_section.get("home", "~/.codex")))
    codex_approval = d.get(
        "codex_approval_policy", codex_section.get("approval_policy", Config.codex_approval_policy)
    )
    if codex_approval not in VALID_CODEX_APPROVALS:
        raise Refused("codex approval_policy 无效。")
    codex_sandbox = d.get("codex_sandbox", codex_section.get("sandbox", Config.codex_sandbox))
    if codex_sandbox not in VALID_CODEX_SANDBOXES:
        raise Refused("codex sandbox 模式无效。")
    agy_section = d.get("agy", d.get("gemini", {}))
    agy_home = expanded(d.get("agy_home", agy_section.get("home", "~/.gemini/antigravity-cli")))
    agy_skip_perm = d.get(
        "agy_skip_permissions", agy_section.get("skip_permissions", Config.agy_skip_permissions)
    )
    if type(agy_skip_perm) is not bool:
        raise Refused("agy skip_permissions 必须是布尔值 true 或 false。")
    agy_extra = _extra_args(d, "agy_extra_args", "agy") or _extra_args(
        d, "gemini_extra_args", "gemini"
    )
    agy_args = {arg.partition("=")[0] for arg in agy_extra}
    if "--app-data-dir" in agy_args:
        raise Refused("请用 [agy].home 指定数据目录，勿在 extra_args 中重复设置 --app-data-dir。")
    if "--dangerously-skip-permissions" in agy_args:
        raise Refused("请在 [agy] 定义 skip_permissions，勿在 extra_args 中重复设置权限。")
    claude_section = d.get("claude", {})
    claude_permission = d.get(
        "claude_permission_mode",
        claude_section.get("permission_mode", Config.claude_permission_mode),
    )
    if claude_permission not in VALID_CLAUDE_PERMISSIONS:
        raise Refused("claude permission_mode 无效。")
    projects = {}
    project_backends = []
    if not isinstance(d.get("projects", []), list):
        raise Refused("请用 [[projects]] 配置项目列表。")
    for index, entry in enumerate(d.get("projects", []), 1):
        if not isinstance(entry, dict) or not {"name", "path"} <= entry.keys():
            raise Refused("每个 [[projects]] 必须包含 name 和 path。")
        name, root = entry["name"], expanded(entry["path"])
        proj_backend = _backend_name(entry.get("backend"), allow_none=True)
        if proj_backend:
            project_backends.append(proj_backend)
        if (
            not isinstance(name, str)
            or not name.strip()
            or not name.isprintable()
            or len(name) > 40
            or name in projects
        ):
            raise Refused(f"第 {index} 个项目名为空、过长、含控制符或重复。")
        if not root.is_dir():
            raise Refused(f"第 {index} 个项目的目录不存在，请检查 [[projects]] 中的 path。")
        if root == state or root == agent or root == codex_home or root == agy_home:
            raise Refused(f"第 {index} 个项目不能直接指向状态目录或 Agent 配置目录。")
        encoded = "--" + re.sub(r"[/\\:]", "-", str(root).lstrip("/")) + "--"
        sessions = expanded(entry.get("session_dir", agent / "sessions" / encoded))
        if root == sessions or overlaps(state, sessions):
            raise Refused("会话目录不能与项目根相同，也不能与桥接状态目录重叠。")
        projects[name] = Project(name, root, sessions, backend=proj_backend)
    if not projects:
        raise Refused("需要至少配置一个项目。")
    if overlaps(state, codex_home) or overlaps(state, agy_home):
        raise Refused("状态目录不能与 Agent 目录重叠。")
    default_backend, backends = _backends(d, project_backends)
    idle = d.get("idle_release_minutes", 0)
    if type(idle) is not int or idle < 0:
        raise Refused("idle_release_minutes 必须是非负整数，0 表示不自动释放。")
    return Config(
        owner,
        _binary(d, "pi", pi_section),
        state,
        agent,
        projects,
        d.get("live_preview") is True,
        _extra_args(d, "pi_extra_args", "pi"),
        path.resolve(),
        bot_token,
        allowed_users,
        backend=default_backend,
        backends=backends,
        codex=_binary(d, "codex", codex_section),
        codex_home=codex_home,
        codex_extra_args=_extra_args(d, "codex_extra_args", "codex"),
        codex_approval_policy=codex_approval,
        codex_sandbox=codex_sandbox,
        agy=_binary(d, "agy", agy_section),
        agy_home=agy_home,
        agy_extra_args=agy_extra,
        agy_skip_permissions=agy_skip_perm,
        claude=_binary(d, "claude", claude_section),
        claude_permission_mode=claude_permission,
        idle_release_minutes=idle,
    )
