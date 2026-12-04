"""配置加载与基本校验：工具与文件系统权限完全交由底层 Pi / Codex 控制。"""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

VALID_BACKENDS = ("pi", "codex", "agy", "claude")
BACKEND_ALIASES = {"gemini": "agy", "cc": "claude"}
VALID_CODEX_APPROVALS = ("untrusted", "on-failure", "on-request", "never")
VALID_CODEX_SANDBOXES = ("read-only", "workspace-write", "danger-full-access")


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
    owner: int
    pi: str
    state: Path
    agent: Path
    projects: dict[str, Project]
    preview: bool = False
    pi_extra_args: tuple[str, ...] = ()
    config_file: Path | None = None
    bot_token: str = ""
    allowed_users: tuple[int, ...] = ()
    backend: str = "pi"
    backends: tuple[str, ...] = ("pi",)
    codex: str = "codex"
    codex_home: Path = Path("~/.codex").expanduser()
    codex_extra_args: tuple[str, ...] = ()
    codex_approval_policy: str = "never"
    codex_sandbox: str = "danger-full-access"
    agy: str = "agy"
    agy_home: Path = Path("~/.gemini/antigravity-cli").expanduser()
    agy_extra_args: tuple[str, ...] = ()
    agy_skip_permissions: bool = True

    @property
    def allowlist(self) -> tuple[int, ...]:
        if not self.allowed_users:
            return (self.owner,)
        return (
            self.allowed_users
            if self.owner in self.allowed_users
            else (self.owner, *self.allowed_users)
        )


def expanded(value):
    p = Path(value).expanduser()
    if not p.is_absolute():
        raise Refused("配置中的目录须为绝对路径或以 ~ 开头。")
    return p.resolve()


def overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def _extra_args(data, top_key="pi_extra_args", section_key="pi"):
    raw = data.get(top_key)
    section = data.get(section_key)
    if raw is None and isinstance(section, dict):
        raw = section.get("extra_args")
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(v, str) and v for v in raw):
        raise Refused(f"{top_key} / [{section_key}].extra_args 必须是非空字符串数组。")
    return tuple(raw)


def _backend_name(value, *, allow_none=False):
    if value is None and allow_none:
        return None
    if not isinstance(value, str):
        raise Refused("backend 只能是 pi、codex 或 agy。")
    norm = BACKEND_ALIASES.get(value.strip().lower(), value.strip().lower())
    if norm not in VALID_BACKENDS:
        raise Refused("backend 只能是 pi、codex 或 agy。")
    return norm


def _backends_list(data, default_backend, project_backends):
    raw = data.get("backends")
    if raw is not None:
        if not isinstance(raw, list) or not raw:
            raise Refused("backends 必须是非空数组（可选 pi、codex、agy）。")
        out = []
        for item in raw:
            name = _backend_name(item)
            if name not in out:
                out.append(name)
    else:
        out = [default_backend]
        has_codex_cfg = (
            isinstance(data.get("codex"), dict)
            or "codex_bin" in data
            or "codex_home" in data
            or "codex_extra_args" in data
        )
        has_agy_cfg = (
            isinstance(data.get("agy"), dict)
            or isinstance(data.get("gemini"), dict)
            or "agy_bin" in data
            or "agy_home" in data
            or "agy_extra_args" in data
        )
        has_pi_cfg = (
            isinstance(data.get("pi"), dict)
            or "pi_bin" in data
            or "agent_dir" in data
            or "pi_extra_args" in data
        )
        if has_codex_cfg and "codex" not in out:
            out.append("codex")
        if has_agy_cfg and "agy" not in out:
            out.append("agy")
        if has_pi_cfg and "pi" not in out:
            out.append("pi")
    for b in project_backends:
        if b and b not in out:
            out.append(b)
    return tuple(out)


def _bot_token(data):
    tg = data.get("telegram") if isinstance(data.get("telegram"), dict) else {}
    raw = data.get("bot_token") if "bot_token" in data else tg.get("bot_token", "")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise Refused("bot_token 必须是字符串。")
    return raw.strip()


def _allowed_users(data):
    tg = data.get("telegram") if isinstance(data.get("telegram"), dict) else {}
    raw_owner = data.get("owner_id") if "owner_id" in data else tg.get("owner_id")
    raw_list = (
        data.get("allowed_user_ids")
        if "allowed_user_ids" in data
        else tg.get("allowed_user_ids")
    )
    ids = []
    if raw_owner is not None:
        if type(raw_owner) is not int or raw_owner < 0:
            raise Refused("owner_id 必须是正整数 Telegram 数字用户 ID。")
        if raw_owner > 0:
            ids.append(raw_owner)
    if raw_list is not None:
        if not isinstance(raw_list, list) or not all(
            type(v) is int and v > 0 for v in raw_list
        ):
            raise Refused("allowed_user_ids 必须是正整数 Telegram 数字用户 ID 数组。")
        for uid in raw_list:
            if uid not in ids:
                ids.append(uid)
    if not ids:
        raise Refused(
            "请在配置文件中设置 allowed_user_ids（或 owner_id），填写允许私聊的 Telegram 数字用户 ID。"
        )
    return ids[0], tuple(ids)


def load(path):
    with open(path, "rb") as f:
        d = tomllib.load(f)
    owner, allowed_users = _allowed_users(d)
    bot_token = _bot_token(d)
    default_backend = _backend_name(d.get("backend", "pi"))
    state = expanded(d.get("state_dir", "~/.local/state/pi-telegram-remote"))
    pi_section = d.get("pi") if isinstance(d.get("pi"), dict) else {}
    agent = expanded(d.get("agent_dir", pi_section.get("agent_dir", "~/.pi/agent")))
    codex_section = d.get("codex") if isinstance(d.get("codex"), dict) else {}
    codex_bin = str(d.get("codex_bin") or codex_section.get("bin") or "codex").strip() or "codex"
    codex_home = expanded(d.get("codex_home", codex_section.get("home", "~/.codex")))
    codex_approval = str(
        d.get("codex_approval_policy")
        or codex_section.get("approval_policy")
        or "never"
    ).strip()
    if codex_approval not in VALID_CODEX_APPROVALS:
        raise Refused("codex approval_policy 无效。")
    codex_sandbox = str(
        d.get("codex_sandbox")
        or codex_section.get("sandbox")
        or "danger-full-access"
    ).strip()
    if codex_sandbox not in VALID_CODEX_SANDBOXES:
        raise Refused("codex sandbox 模式无效。")
    agy_section = (
        d.get("agy")
        if isinstance(d.get("agy"), dict)
        else d.get("gemini")
        if isinstance(d.get("gemini"), dict)
        else {}
    )
    agy_bin = str(d.get("agy_bin") or agy_section.get("bin") or "agy").strip() or "agy"
    agy_home = expanded(d.get("agy_home", agy_section.get("home", "~/.gemini/antigravity-cli")))
    agy_skip_perm = agy_section.get("skip_permissions", d.get("agy_skip_permissions", True)) is not False
    agy_extra = _extra_args(d, "agy_extra_args", "agy") or _extra_args(d, "gemini_extra_args", "gemini")
    projects = {}
    project_backends = []
    for entry in d.get("projects", []):
        name, root = entry["name"], expanded(entry["path"])
        proj_backend = _backend_name(entry.get("backend"), allow_none=True)
        if proj_backend:
            project_backends.append(proj_backend)
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > 40
            or name in projects
        ):
            raise Refused("项目名为空、过长或重复。")
        if not root.is_dir():
            raise Refused(f"项目 {name} 的目录不存在。")
        if root == state or root == agent or root == codex_home or root == agy_home:
            raise Refused(f"项目 {name} 不能直接指向状态目录或 Agent 配置目录。")
        encoded = "--" + re.sub(r"[/\\:]", "-", str(root).lstrip("/")) + "--"
        sessions = expanded(entry.get("session_dir", agent / "sessions" / encoded))
        if root == sessions or overlaps(state, sessions):
            raise Refused("会话目录不能与项目根相同，也不能与桥接状态目录重叠。")
        projects[name] = Project(name, root, sessions, backend=proj_backend)
    if not projects:
        raise Refused("需要至少配置一个项目。")
    if overlaps(state, codex_home) or overlaps(state, agy_home):
        raise Refused("状态目录不能与 Agent 目录重叠。")
    backends = _backends_list(d, default_backend, project_backends)
    pi_bin = str(d.get("pi_bin") or pi_section.get("bin") or "pi").strip() or "pi"
    return Config(
        owner,
        pi_bin,
        state,
        agent,
        projects,
        d.get("live_preview") is True,
        _extra_args(d, "pi_extra_args", "pi"),
        Path(path).resolve(),
        bot_token,
        allowed_users,
        backend=default_backend,
        backends=backends,
        codex=codex_bin,
        codex_home=codex_home,
        codex_extra_args=_extra_args(d, "codex_extra_args", "codex"),
        codex_approval_policy=codex_approval,
        codex_sandbox=codex_sandbox,
        agy=agy_bin,
        agy_home=agy_home,
        agy_extra_args=agy_extra,
        agy_skip_permissions=agy_skip_perm,
    )
