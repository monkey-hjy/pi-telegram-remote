"""Only the local operator, not the Telegram user or the model, defines these roots."""

import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path


class Refused(ValueError):
    """Safe, user-facing refusal (never put secrets or raw RPC records in it)."""


@dataclass(frozen=True)
class Project:
    name: str
    root: Path
    sessions: Path
    writable: bool = False  # legacy reviewed-worktree mode
    trusted: bool = False


@dataclass(frozen=True)
class Config:
    owner: int
    pi: str
    state: Path
    agent: Path
    projects: dict[str, Project]
    preview: bool = False
    protected_paths: tuple[Path, ...] = ()
    config_file: Path | None = None


def expanded(value):
    p = Path(value).expanduser()
    if not p.is_absolute():
        raise Refused("配置中的目录须为绝对路径或以 ~ 开头。")
    return p.resolve()


def linked_worktree(root):
    if not (root / ".git").is_file() or (root / ".git").is_symlink():
        return False
    try:
        # Query Git's own topology; a text file called .git is not sufficient.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
                "--git-dir",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            env=env,
        )
        top, gitdir, common = (Path(x).resolve() for x in result.stdout.splitlines())
        return (
            top == root and gitdir != common and gitdir.parent == common / "worktrees"
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def load(path):
    with open(path, "rb") as f:
        d = tomllib.load(f)
    owner = d.get("owner_id")
    if type(owner) is not int or owner <= 0:
        raise Refused("请配置自己的 Telegram 数字 owner_id。")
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
        if (
            not root.is_dir()
            or overlaps(root, state)
            or overlaps(root, agent)
            or any(overlaps(root, p.root) for p in projects.values())
        ):
            raise Refused(f"项目 {name} 不存在，或与其他项目、状态目录、Pi 配置重叠。")
        mode = entry.get("mode", "read-only")  # Older configs may omit the mode.
        if mode not in ("workspace", "read-only", "reviewed-worktree"):
            raise Refused(
                f"{name}：项目模式须为 workspace、read-only 或 reviewed-worktree。"
            )
        if mode == "reviewed-worktree" and not linked_worktree(root):
            raise Refused(f"{name}：reviewed-worktree 需要独立 Git linked worktree。")
        if mode == "workspace" and (root in (Path.home(), Path("/"))):
            raise Refused("受信工作区须为专用子目录，不能是主目录或整个文件系统。")
        encoded = "--" + re.sub(r"[/\\:]", "-", str(root).lstrip("/")) + "--"
        sessions = expanded(entry.get("session_dir", agent / "sessions" / encoded))
        if overlaps(root, sessions) or overlaps(state, sessions):
            raise Refused("会话目录须在工作区、桥接状态目录之外。")
        projects[name] = Project(
            name, root, sessions, mode == "reviewed-worktree", mode == "workspace"
        )
    if not projects or any(
        overlaps(p.root, q.sessions)
        for p in projects.values()
        for q in projects.values()
    ):
        raise Refused("需要至少一个项目，项目不能覆盖会话存储。")
    permissions = d.get("permissions", {})
    if not isinstance(permissions, dict) or set(permissions) - {"protected_paths"}:
        raise Refused(
            "permissions 只支持 protected_paths；项目外申请不需要预登记目录。"
        )
    protected = permissions.get("protected_paths", [])
    if not isinstance(protected, list) or not all(
        isinstance(v, str) and v for v in protected
    ):
        raise Refused("protected_paths 必须是绝对路径数组。")
    return Config(
        owner,
        d.get("pi_bin", "pi"),
        state,
        agent,
        projects,
        d.get("live_preview") is True,
        tuple(expanded(v) for v in protected),
        Path(path).resolve(),
    )
