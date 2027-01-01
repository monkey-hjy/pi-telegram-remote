"""显式选择的本地 Git 项目。所有入口只信任加载时的原始 Config。"""

import asyncio
import hashlib
import os
import re
import secrets
import stat
import subprocess
from pathlib import Path

from .config import Config, Project, Refused, overlaps
from .text import clean


_INVALID = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)
_TREE = re.compile(r"pi-[0-9a-f]{12}")


def _require(condition):
    if not condition:
        raise ValueError("invalid workspace")


def _digest(*parts):
    return hashlib.sha256(b"\0".join(os.fsencode(str(p)) for p in parts)).hexdigest()[:16]


def _identity(root):
    # 同名目录被换成另一个仓库时，不复用旧按钮。提交、分支和脏文件不影响名称。
    info = root.lstat()
    return _digest(root, info.st_dev, info.st_ino, (root / ".git").lstat().st_ino)


def _directory(path, *, private=False):
    info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode) and path.resolve(strict=True) == path)
    if private:
        _require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_size <= 8192)
        return os.read(fd, 8193)
    finally:
        os.close(fd)


def _session_dir(path):
    _require(path.resolve() == path)
    try:
        _require(stat.S_ISDIR(path.lstat().st_mode))
    except FileNotFoundError:
        pass  # 新项目的原生会话目录由 Pi 首次启动时创建


def _git(root, *args, timeout=6):
    # 不继承 GIT_DIR、索引、配置注入、凭据、全局驱动或终端交互；不透传 Git 诊断。
    return subprocess.run(
        [
            "git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
            "-c", "submodule.recurse=false", "-c", "fetch.recurseSubmodules=false",
            "-c", "worktree.useRelativePaths=false", "-c", "maintenance.auto=false", *args,
        ],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={
            "PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "",
            "GIT_NO_LAZY_FETCH": "1", "GIT_CEILING_DIRECTORIES": str(root.parent),
        },
        timeout=timeout, check=True,
    ).stdout


def _git_layout(root, gitdir, common):
    # 仅 --is-inside-work-tree 会误认父仓库；还须核实真实工作区和两层元数据。
    actual = _git(
        root, "rev-parse", "--is-inside-work-tree", "--is-bare-repository", "--show-toplevel",
        "--absolute-git-dir", "--path-format=absolute", "--git-common-dir",
    )
    _require(actual == os.fsencode(f"true\nfalse\n{root}\n{gitdir}\n{common}\n"))


def _repository(root):
    _directory(root)
    gitdir = root / ".git"
    _directory(gitdir)  # 不采纳任意 gitfile（含外部工作树、子模块）
    for name in ("HEAD", "config"):
        _require(stat.S_ISREG((gitdir / name).lstat().st_mode))
    for name in ("objects", "refs"):
        _require(stat.S_ISDIR((gitdir / name).lstat().st_mode))
    for name in ("objects/info", "refs/heads", "logs", "logs/refs", "logs/refs/heads",
                 "worktrees", "packed-refs", "config.worktree"):
        _require(not (gitdir / name).is_symlink())
    for name in ("commondir", "objects/info/alternates"):
        _require(not os.path.lexists(gitdir / name))
    identity = _identity(root)
    _git_layout(root, gitdir, gitdir)
    _require(_identity(root) == identity)
    return identity


def _head(root):
    oid = _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
    _require(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid))
    return oid


def _record(parent, leaf, source, root):
    # 只记录配置项指纹、单个目录名及物理身份；不能借记录指定任意工作目录。
    key = _digest(parent.name, parent.root)
    return os.fsencode(f"{key}\n{leaf}\n{_identity(source.root)}:{_identity(root)}")


def _verify_tree(source, root):
    _directory(root, private=True)
    common = source.root / ".git"
    gitdir = common / "worktrees" / root.name
    _directory(gitdir)
    _require(not (gitdir / "config.worktree").is_symlink())
    # 在目标目录运行 Git 之前先核对双向链接，拒绝移植、篡改或指向第三方的 gitfile。
    _require(_read(root / ".git") == os.fsencode(f"gitdir: {gitdir}\n"))
    _require(_read(gitdir / "gitdir") == os.fsencode(f"{root / '.git'}\n"))
    _require(_read(gitdir / "commondir") == b"../..\n")
    _require(_read(gitdir / "HEAD") == os.fsencode(f"ref: refs/heads/{root.name}\n"))
    _git_layout(root, gitdir, common)
    return _head(root)


class _Scope:
    """逐次从原始配置构造选择范围；不缓存目录权限或用户的选择。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.parents = {}
        self.owners = {}
        protected = {cfg.state, cfg.codex_home, cfg.agy_home}
        if cfg.config_file:
            protected.add(cfg.config_file)
        for p in cfg.projects.values():
            self.parents.setdefault(p.root, p)
            self.owners[_digest(p.name, p.root)] = p
            protected.add(p.sessions)
        # 加载后私有路径也可能被换成链接，原路径和现目标都不开放给派生项目。
        self.reserved = protected | {p.resolve() for p in protected}
        self.private = self.reserved | {cfg.agent, cfg.agent.resolve()}
        self.store = cfg.state.parent / (".pi-worktrees-" + _digest(cfg.state))

    def _project(self, root, label, tag, backend):
        token = self.cfg.bot_token
        if "/" in label or "\\" in label or clean(label) != label or (token and token in label):
            label = "Git"
        name = f"{label.strip()[:20]} · {tag}"
        _require(name not in self.cfg.projects)
        # 与 config.load 中的原生 Pi 编码保持一致，不沿用父项目的自定义会话目录。
        encoded = "--" + re.sub(r"[/\\:]", "-", str(root).lstrip("/")) + "--"
        sessions = self.cfg.agent / "sessions" / encoded
        _session_dir(sessions)
        _require(not any(overlaps(sessions, p) for p in self.reserved))
        return Project(name, root, sessions, backend)

    def source(self, parent, leaf):
        """只接受配置项和至多一个直接子目录，不接受任意路径或嵌套工作树。"""
        _require(parent is not None)
        root = parent.root
        if leaf:
            _require(leaf == Path(leaf).name and not leaf.startswith("."))
            _require(leaf.strip() and leaf.isprintable())
            root = parent.root / leaf
            _require(root not in self.parents)
        _require(not any(overlaps(root, p) for p in self.private))
        identity = _repository(root)
        if not leaf:
            return parent
        return self._project(root, leaf, identity[:10], parent.backend)

    def check_store(self, *, create=False):
        # 状态目录的私有同级目录；不得落入现有 Git 项目、数据库、锁或会话目录。
        _require(not any(overlaps(self.store, p) for p in self.private))
        _require(not any(
            self.store.is_relative_to(r) and os.path.lexists(r / ".git") for r in self.parents
        ))
        if create:
            _directory(self.store.parent)
            self.store.mkdir(mode=0o700, exist_ok=True)
        _directory(self.store, private=True)

    def tree(self, source, root):
        _require(root.parent == self.store and _TREE.fullmatch(root.name))
        _require(root not in self.parents and not overlaps(root, source.root))
        label = source.name if source.name in self.cfg.projects else source.root.name
        return self._project(root, label, "WT-" + root.name[3:], source.backend)

    def extra(self, root):
        if root.parent != self.store:
            return self.source(self.parents.get(root.parent), root.name)
        _require(_TREE.fullmatch(root.name))
        self.check_store()
        _directory(root, private=True)
        record = _read(root.with_name("." + root.name))
        key, leaf, _ = os.fsdecode(record).split("\n")
        parent = self.owners.get(key)
        source = self.source(parent, leaf)
        _require(record == _record(parent, leaf, source, root))
        tree = self.tree(source, root)
        _verify_tree(source, root)
        return tree


def discover(cfg: Config) -> dict[str, Project]:
    """只读、按需发现增量；不可访问的单个目录不影响其余项目。"""
    found = {}
    sessions = set()
    try:
        scope = _Scope(cfg)
    except _INVALID:
        return found
    for base in (*scope.parents, scope.store):
        try:
            if base == scope.store:
                scope.check_store()
            else:
                _require(not any(base.is_relative_to(p) for p in scope.private))
                _directory(base)
            with os.scandir(base) as entries:
                paths = sorted(
                    Path(e.path) for e in entries
                    if not e.name.startswith(".") and e.is_dir(follow_symlinks=False)
                )
        except _INVALID:
            continue
        for path in paths:
            try:
                project = scope.extra(path)
            except _INVALID:
                continue
            if project.name not in found and project.sessions not in sessions:
                found[project.name] = project
                sessions.add(project.sessions)
    return found


def revalidate(cfg: Config, project: Project) -> Project:
    """连接前只复核所选条目，不重新枚举目录。配置项本身仍允许是普通目录。"""
    try:
        _require(isinstance(project, Project) and isinstance(project.root, Path))
        current = cfg.projects.get(project.name)
        if current is not None:
            _require(current == project)
            _directory(current.root)
            _session_dir(current.sessions)
        else:
            current = _Scope(cfg).extra(project.root)
            _require(project == current)
        return current
    except _INVALID:
        raise Refused("项目已变化或不可用，请重新选择。") from None


def _create(cfg, project):
    _require(isinstance(project, Project) and isinstance(project.root, Path))
    scope = _Scope(cfg)
    parent = cfg.projects.get(project.name)
    leaf = ""
    if parent is None:
        parent = scope.parents.get(project.root.parent)
        leaf = project.root.name
    else:
        _require(parent == project)
    source = scope.source(parent, leaf)
    _require(project == source)
    identity = _identity(source.root)
    # 禁用钩子不足以禁用 checkout 驱动；不执行本地 smudge/process 或条件导入的程序。
    keys = _git(source.root, "config", "--no-includes", "--name-only", "--null", "--list")
    _require(not any(
        k.startswith((b"filter.", b"include.", b"includeif.")) for k in keys.lower().split(b"\0")
    ))
    commit = _head(source.root)
    root = scope.store / ("pi-" + secrets.token_hex(6))
    tree = scope.tree(source, root)
    scope.check_store(create=True)
    marker = root.with_name("." + root.name)
    _require(not os.path.lexists(marker))
    for subdir in ("worktrees", "refs/heads", "logs/refs/heads"):
        _require(not os.path.lexists(source.root / ".git" / subdir / root.name))
    root.mkdir(mode=0o700)  # 独占全新目录，禁止复用、覆盖、强制更新或自动清理
    _directory(root, private=True)
    _require(identity == _identity(source.root))
    try:
        _git(
            source.root, "worktree", "add", "--quiet", "--no-track", "-b", root.name,
            "--", root, commit, timeout=120,
        )
        _require(identity == _identity(source.root) and _verify_tree(source, root) == commit)
        # 最后才登记；未通过复核的结果留给操作者核对，不自动删树、删分支或合并。
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(_record(parent, leaf, source, root))
    except _INVALID:
        raise Refused("无法确认创建结果，请先在本地核对工作树和分支，不会自动清理或重试。") from None
    return tree


async def create_worktree(cfg: Config, project: Project) -> Project:
    """仅供调用方在本人明确确认后使用。此函数不切换会话，也不修改配置。"""
    try:
        return await asyncio.to_thread(_create, cfg, project)
    except Refused:
        raise
    except _INVALID:
        raise Refused("请选择有 HEAD 提交的独立 Git 仓库，并核对仓库设置和目录权限。") from None
