"""配置加载与基本校验：工具与文件系统权限完全交由底层 Pi 控制。"""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path


class Refused(ValueError):
    """面向用户的安全拒绝提示（不包含凭据或原始 RPC 数据）。"""


@dataclass(frozen=True)
class Project:
    name: str
    root: Path
    sessions: Path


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


def _extra_args(data):
    raw = data.get("pi_extra_args")
    pi_section = data.get("pi")
    if raw is None and isinstance(pi_section, dict):
        raw = pi_section.get("extra_args")
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(v, str) and v for v in raw):
        raise Refused("pi_extra_args / [pi].extra_args 必须是非空字符串数组。")
    return tuple(raw)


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
    state = expanded(d.get("state_dir", "~/.local/state/pi-telegram-remote"))
    agent = expanded(d.get("agent_dir", "~/.pi/agent"))
    projects = {}
    for entry in d.get("projects", []):
        name, root = entry["name"], expanded(entry["path"])
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > 40
            or name in projects
        ):
            raise Refused("项目名为空、过长或重复。")
        if not root.is_dir():
            raise Refused(f"项目 {name} 的目录不存在。")
        if root == state or root == agent:
            raise Refused(f"项目 {name} 不能直接指向状态目录或 Pi 配置目录。")
        encoded = "--" + re.sub(r"[/\\:]", "-", str(root).lstrip("/")) + "--"
        sessions = expanded(entry.get("session_dir", agent / "sessions" / encoded))
        if root == sessions or overlaps(state, sessions):
            raise Refused("会话目录不能与项目根相同，也不能与桥接状态目录重叠。")
        projects[name] = Project(name, root, sessions)
    if not projects:
        raise Refused("需要至少配置一个项目。")
    return Config(
        owner,
        d.get("pi_bin", "pi"),
        state,
        agent,
        projects,
        d.get("live_preview") is True,
        _extra_args(d),
        Path(path).resolve(),
        bot_token,
        allowed_users,
    )
