"""OS-first filesystem broker. A permission is an upper bound, never an OS capability.

Probes open ordinary objects without reading, truncating or creating them. At use we
walk again with no-follow directory FDs and act on those same verified handles.
"""

import base64
import binascii
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import itertools
import os
import stat
import struct
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import Refused
from .text import CONTROL, PRIVATE, SECRET, brief, clean
from .workspace import MAX_FILE

CATEGORIES = {
    "read": "view",
    "list": "view",
    "write": "write",
    "create": "write",
    "move": "move",
    "move_in": "move",
    "mkdir": "write",
    "trash": "trash",
}
LABEL = {
    "manage": "完整文件管理（读、建、改、回收、移动）",
    "move": "移动和重命名",
    "view": "查看（读取文件、列目录）",
    "write": "写入（创建或更新）",
    "trash": "回收文件",
}
OPS = {
    "read": "读取文件",
    "create": "新建文件",
    "move": "移动",
    "move_in": "移入",
    "list": "列目录",
    "write": "写入文件",
    "mkdir": "创建目录",
    "trash": "移入回收站",
}
LIBC = ctypes.CDLL(None, use_errno=True)
DIRECTORY_ID_PREFIX = f"{stat.S_IFDIR}:"
VAULT = ".pi-remote-trash"
DIR = os.O_DIRECTORY | os.O_NOFOLLOW
SEARCH = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY)) | DIR
NOFOLLOW = os.O_NOFOLLOW | os.O_NONBLOCK
PRIVATE_NAMES = {
    ".ssh",
    ".aws",
    ".azure",
    ".gnupg",
    ".kube",
    ".docker",
    ".config",
    ".codex",
    ".pi",
    ".git",
    ".github",
    ".git-credentials",
    ".gitconfig",
    ".gitmodules",
    ".envrc",
    ".netrc",
    "sudoers",
    "keychain",
    "credentials.json",
    ".bashrc",
    ".zshrc",
    ".profile",
    ".bash_profile",
    ".npmrc",
    ".pypirc",
    "auth.json",
    "models.json",
    "shadow",
    "gshadow",
    "passwd",
    "keychains",
    "cookies",
    "login data",
    ".mozilla",
    ".local",
    ".zshenv",
    ".zlogin",
    "launchagents",
    "launchdaemons",
    "autostart",
    "crontabs",
    "authorized_keys",
    VAULT,
}
SYSTEM = tuple(
    map(
        Path,
        (
            "/proc",
            "/sys",
            "/dev",
            "/run",
            "/private/var/db",
            "/System",
            "/etc/ssl/private",
            "/etc/ssh",
            "/etc/sudoers.d",
        ),
    )
)
NO_MUTATION = tuple(
    map(
        Path,
        (
            "/etc",
            "/bin",
            "/boot",
            "/sbin",
            "/lib",
            "/lib64",
            "/usr",
            "/opt",
            "/var/lib",
            "/var/spool",
            "/var/log",
            "/private/etc",
            "/private/var/log",
            "/Applications",
            "/Library",
        ),
    )
)


def within(path, root):
    # Positive authority always uses exact path components (also on case-sensitive APFS).
    return path.is_relative_to(root)


def denied_within(path, root):
    if sys.platform == "darwin":
        return Path(str(path).casefold()).is_relative_to(Path(str(root).casefold()))
    return path.is_relative_to(root)


def canonical(project, value):
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode()) > 1000
        or not value.isprintable()
        or CONTROL.search(value)
        or "\\" in value
        or value.startswith(("~", "//"))
        or ".." in value.split("/")
        or len(Path(value).parts) > 48
    ):
        raise Refused("路径无效；请给出无 .. 和控制字符的真实路径。")
    return project.root / Path(value)


def secret_name(name):
    s = name.casefold()
    return (
        not name.isprintable()
        or CONTROL.search(name)
        or s in PRIVATE_NAMES
        or s.startswith((".env", "id_rsa", "id_ed25519", ".pi-remote-"))
        or s.endswith(
            (
                ".env",
                ".pem",
                ".key",
                ".p12",
                ".pfx",
                ".kdbx",
                "_history",
            )
        )
        or s.split(".", 1)[0]
        in {
            "token",
            "tokens",
            "secret",
            "secrets",
            "credentials",
            "private-key",
            "private_key",
        }
    )


def policy(cfg, project, path, category, *, reviewed=False, grant_scope=False):
    protected = (
        *SYSTEM,
        cfg.state,
        cfg.agent,
        *(p.sessions for p in cfg.projects.values()),
        *cfg.protected_paths,
    )
    if (
        any(secret_name(n) for n in path.parts)
        or any(denied_within(path, q) for q in protected)
        or (cfg.config_file and denied_within(path, cfg.config_file))
    ):
        raise Refused("受保护的系统、配置或凭据路径，不能从手机放行。")
    if category == "view":
        return
    if (
        path == Path("/")
        or any(denied_within(path, q) for q in NO_MUTATION)
        or (
            not grant_scope
            and any(
                denied_within(q, path)
                for q in (*protected, *(p.root for p in cfg.projects.values()))
            )
        )
    ):
        raise Refused("不能修改系统目录、工作区根或包含受保护对象的目录。")
    for p in cfg.projects.values():
        if denied_within(path, p.root) and (
            p != project or not (p.trusted or (p.writable and reviewed))
        ):
            raise Refused(
                "该项目不允许直接写入；只读设置或已有工作树审批规则不能被外部授权覆盖。"
            )
    installed = Path(__file__).resolve().parent.parent
    demo = installed / "examples" / "mac-smoke"
    if (denied_within(path, installed) or denied_within(installed, path)) and not (
        project.root == demo and within(path, demo)
    ):
        raise Refused("不能远程修改正在使用的桥接程序。")


def os_error(exc):
    if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return "运行 Bot 的系统账号无权执行本次操作，或文件系统只读。"
    if exc.errno == errno.ENOENT:
        return "目标或父目录不存在。"
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        return "路径经过链接或非目录；请使用真实路径。"
    if exc.errno == errno.EEXIST:
        return "目标已存在，未覆盖。"
    return "系统未允许或未确认该文件操作，请在本机核实。"


def mount(fd):
    if sys.platform.startswith("linux"):
        # st_dev alone does not distinguish bind mounts on Linux.
        with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as f:
            for line in f:
                if line.startswith("mnt_id:"):
                    return line.split(":", 1)[1].strip()
        raise Refused("无法验证文件挂载边界。")
    return str(os.fstat(fd).st_dev)


def verify_linux_mount(mid, lines):
    # Reject ambiguous aliases/subtree bind mounts and kernel interfaces, not an ordinary /data volume.
    mounts = {}
    for line in lines:
        left, sep, right = line.partition(" - ")
        fields = left.split()
        tail = right.split()
        if sep and len(fields) >= 5 and tail:
            mounts[fields[0]] = (
                fields[2],
                Path(fields[3]),
                tail[0],
                Path(fields[4]),
                fields[1],
            )
    entry = mounts.get(mid)
    virtual = {
        "proc",
        "sysfs",
        "devtmpfs",
        "devpts",
        "cgroup",
        "cgroup2",
        "bpf",
        "securityfs",
        "tracefs",
        "debugfs",
        "mqueue",
        "configfs",
        "pstore",
        "autofs",
    }
    if entry and entry[2] not in virtual:
        device, root, _, point, parent_id = entry
        parent = mounts.get(parent_id)
        # systemd ProtectSystem/ReadWritePaths mounts a path back onto itself.
        # Distinguish that from mounting an unrelated subtree at an approved name.
        if (
            parent
            and device == parent[0]
            and point.is_relative_to(parent[3])
            and root == parent[1] / point.relative_to(parent[3])
        ):
            return
        if root == Path("/") and all(
            other[3] == point for other in mounts.values() if other[:2] == entry[:2]
        ):
            return
    raise Refused("不能通过子树别名、重复挂载或内核虚拟文件系统访问。")


def check_transition(before, after):
    if sys.platform.startswith("linux") and before != after:
        with open(
            "/proc/self/mountinfo", encoding="ascii", errors="surrogateescape"
        ) as lines:
            verify_linux_mount(after, lines)


def linux_metadata(fd):
    # linux/stat.h: 256-byte statx ABI, using AT_EMPTY_PATH on the already pinned fd.
    # Birth time distinguishes an unlinked inode from a later reuse of its number.
    query = getattr(LIBC, "statx", None)
    data = ctypes.create_string_buffer(256)
    if not query or query(fd, b"", 0x1000, 0xFFF, data) != 0:
        raise Refused("无法核对 Linux 文件标识和属性。")
    (mask,) = struct.unpack_from("=I", data, 0)
    seconds, nanos = struct.unpack_from("=qI", data, 0x50)
    (attrs,) = struct.unpack_from("=Q", data, 0x08)
    (supported,) = struct.unpack_from("=Q", data, 0x38)
    return seconds * 10**9 + nanos if mask & 0x800 else 0, attrs & supported


def fdid(fd):
    st = os.fstat(fd)
    if sys.platform.startswith("linux"):
        birth = linux_metadata(fd)[0]
    else:
        birth = getattr(st, "st_birthtime_ns", None)
        if birth is None:
            birth = round(getattr(st, "st_birthtime", 0) * 10**9)
    return f"{stat.S_IFMT(st.st_mode)}:{st.st_dev}:{st.st_ino}:{birth}:{mount(fd)}"


def named_id(parent, name):
    flags = getattr(os, "O_PATH", getattr(os, "O_EVTONLY", os.O_RDONLY))
    fd = os.open(name, flags | NOFOLLOW, dir_fd=parent)
    try:
        return fdid(fd)
    finally:
        os.close(fd)


def check_flags(fd, *, removing=True):
    if sys.platform.startswith("linux"):
        flags = linux_metadata(fd)[1]
        immutable, append_only = 0x10, 0x20
    else:
        flags = getattr(os.fstat(fd), "st_flags", 0)
        immutable = getattr(stat, "UF_IMMUTABLE", 0) | getattr(stat, "SF_IMMUTABLE", 0)
        append_only = getattr(stat, "UF_APPEND", 0) | getattr(stat, "SF_APPEND", 0)
    if flags & immutable or removing and flags & append_only:
        raise PermissionError(errno.EPERM, "immutable or append-only")


def permitted(fd, name, mode):
    if os.access not in os.supports_effective_ids and (
        os.getuid() != os.geteuid() or os.getgid() != os.getegid()
    ):
        raise Refused("不能可靠判断有效账号权限。")
    if not os.access(
        name, mode, dir_fd=fd, effective_ids=os.access in os.supports_effective_ids
    ):
        raise PermissionError(errno.EACCES, "access")


@contextlib.contextmanager
def directory(path, *, forbid_git=False):
    fd = os.open("/", SEARCH)
    chain = {Path("/"): fdid(fd)}
    here = Path("/")
    try:
        for name in path.parts[1:]:
            child = os.open(name, SEARCH, dir_fd=fd)
            os.close(fd)
            fd = child
            ident = fdid(fd)
            check_transition(chain[here].rsplit(":", 1)[-1], ident.rsplit(":", 1)[-1])
            here = here / name
            chain[here] = ident
            if forbid_git:
                try:
                    os.stat(".git", dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise Refused(
                        "项目外的 Git 检出不可直接修改；请在隔离工作区修改并通过 Git 部署。"
                    )
        yield fd, chain
    finally:
        os.close(fd)


def writable_dir(fd, *, removing=False):
    check_flags(fd, removing=removing)
    permitted(fd, ".", os.W_OK | os.X_OK)
    if os.fstatvfs(fd).f_flag & os.ST_RDONLY:
        raise OSError(errno.EROFS, "readonly")


@dataclass(frozen=True)
class Request:
    path: str
    op: str
    line: int = 1
    content: str = ""
    reason: str = ""
    destination: str | None = None
    encoding: str = "utf-8"

    def data(self):
        return (
            base64.b64decode(self.content, validate=True)
            if self.encoding == "base64"
            else self.content.encode()
        )

    @property
    def category(self):
        return CATEGORIES[self.op]


@dataclass(frozen=True)
class Plan:
    req: Request
    anchors: tuple  # (absolute path, physical identity), from root to the target
    stamp: tuple | None
    is_dir: bool

    @property
    def path(self):
        return self.req.path

    @property
    def category(self):
        return self.req.category


def request(project, args):
    op = args.get("action")
    path = canonical(project, args.get("path"))
    line = args.get("line", 1)
    data = args.get("content", "")
    if op not in CATEGORIES or op == "move_in" or type(line) != int or line < 1:
        raise Refused("不支持的文件操作或起始行。")
    encoding = args.get("encoding", "utf-8")
    if (
        encoding not in ("utf-8", "base64")
        or encoding == "base64"
        and op not in ("create", "read", "write")
    ):
        raise Refused("读写文件可选择 utf-8 或 base64。")
    if op in ("write", "create"):
        if not isinstance(data, str) or "content" not in args:
            raise Refused("请提供要写入的完整内容。")
        try:
            raw = (
                base64.b64decode(data, validate=True)
                if encoding == "base64"
                else data.encode()
            )
        except (ValueError, binascii.Error):
            raise Refused("文件编码无效。") from None
        visible = raw.decode("utf-8", errors="replace")
        if len(raw) > 16384 or PRIVATE.search(visible) or SECRET.search(visible):
            raise Refused("单次写入最多 16 KiB，不能包含凭据。")
        if encoding == "utf-8" and CONTROL.search(data):
            raise Refused("文本含控制字符。二进制文件请使用 base64。")
    return Request(
        str(path),
        op,
        line,
        data if op in ("write", "create") else "",
        brief(args.get("reason", ""), 120),
        str(canonical(project, args.get("destination"))) if op == "move" else None,
        encoding,
    )


def stamp(st, ident, mutating):
    return (ident, st.st_ctime_ns, st.st_size) if mutating else (ident,)


@contextlib.contextmanager
def opened(cfg, project, req, *, scope_dir=False):
    """Yield a metadata-only preflight and pinned handles. Never open a special file."""
    path = Path(req.path)
    cat = req.category
    op = req.op
    write = cat != "view"
    inside = within(path, project.root)
    policy(cfg, project, path, cat, grant_scope=scope_dir)
    with (
        directory(path.parent, forbid_git=write and not inside) as (parent, chain),
        contextlib.ExitStack() as stack,
    ):
        name = path.name or "."
        fd = None
        try:
            st = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if scope_dir or op not in ("write", "create", "mkdir", "move_in"):
                raise
            st = None
        is_dir = bool(st and stat.S_ISDIR(st.st_mode))
        ident = None
        if st and not is_dir and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1):
            raise Refused("不访问符号链接、硬链接或设备等特殊对象。")
        if scope_dir and not is_dir:
            raise Refused("请选择已存在的真实目录。")
        if not scope_dir:
            if op in ("mkdir", "create", "move_in") and st:
                raise Refused("目标已存在，不覆盖。")
            if (
                op == "list"
                and not is_dir
                or is_dir
                and op in ("read", "write", "create")
            ):
                raise Refused("请求操作与对象类型不匹配。")
        if st:
            if (
                write
                and not is_dir
                and (
                    st.st_mode & (stat.S_ISUID | stat.S_ISGID)
                    or (not inside and st.st_mode & 0o111)
                )
            ):
                raise Refused("不修改特权或外部可执行文件。")
            if is_dir:
                flags = (
                    (os.O_RDONLY | DIR)
                    if cat == "view" or (op in ("trash", "move") and not scope_dir)
                    else SEARCH
                )
            elif op == "read":
                flags = os.O_RDONLY | NOFOLLOW
            elif op == "write":
                flags = (
                    os.O_WRONLY | NOFOLLOW
                )  # no O_TRUNC: zero data changes during preflight
            else:
                flags = (
                    getattr(os, "O_PATH", getattr(os, "O_EVTONLY", os.O_RDONLY))
                    | NOFOLLOW
                )
            fd = os.open(name, flags, dir_fd=parent)
            stack.callback(os.close, fd)
            actual = os.fstat(fd)
            if (actual.st_dev, actual.st_ino, actual.st_mode, actual.st_nlink) != (
                st.st_dev,
                st.st_ino,
                st.st_mode,
                st.st_nlink,
            ):
                raise Refused("对象已改变，请重新申请。")
            ident = fdid(fd)
            check_transition(
                chain[path.parent].rsplit(":", 1)[-1], ident.rsplit(":", 1)[-1]
            )
            chain[path] = ident
            if is_dir and cat == "view":
                permitted(fd, ".", os.R_OK | os.X_OK)
            if write and not inside and is_dir:
                try:
                    os.stat(".git", dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise Refused("不直接修改外部 Git 检出。")
        if write:
            if is_dir and scope_dir:
                writable_dir(fd)
            elif op == "write" and st is not None:
                if os.fstatvfs(fd).f_flag & os.ST_RDONLY:
                    raise OSError(errno.EROFS, "readonly")
            else:
                writable_dir(parent, removing=op in ("trash", "move"))
                if (
                    st
                    and os.fstat(parent).st_mode & stat.S_ISVTX
                    and os.geteuid() not in (0, st.st_uid, os.fstat(parent).st_uid)
                ):
                    raise PermissionError(errno.EPERM, "sticky directory")
            if fd is not None:
                check_flags(fd)
        if inside and write and project.root in chain:
            volume = chain[project.root].rsplit(":", 1)[-1]
            if any(
                v.rsplit(":", 1)[-1] != volume
                for q, v in chain.items()
                if within(q, project.root)
            ):
                raise Refused("工作区内不能通过嵌套挂载修改其他卷。")
        plan = Plan(
            req, tuple(chain.items()), stamp(st, ident, write) if st else None, is_dir
        )
        yield plan, parent, fd


def preflight(cfg, project, req, *, scope_dir=False):
    try:
        with opened(cfg, project, req, scope_dir=scope_dir) as (plan, _, __):
            return plan
    except OSError as exc:
        raise Refused(os_error(exc)) from None


def scope_key(bot_scope, project):
    with directory(project.root) as (fd, _):
        return (
            *bot_scope,
            project.name,
            f"{project.root}|{os.geteuid()}|{stable(fdid(fd))}",
        )


def rememberable(path, category):
    # An actual /data directory is valid. The entire host, system/account roots are not.
    return path not in {
        Path("/"),
        Path.home(),
        *map(
            Path,
            (
                "/root",
                "/home",
                "/Users",
                "/private",
                "/var",
                "/tmp",
                "/private/tmp",
                "/private/var",
                "/Volumes",
                "/mnt",
                "/media",
            ),
        ),
    } and not any(
        denied_within(path, p)
        for p in (*SYSTEM, *(NO_MUTATION if category != "view" else ()))
    )


def stable(ident):
    return ident.rsplit(":", 1)[0]


def choices(plan):
    # A directory grant never flows across a nested mount, even if both have the same st_dev.
    result = []
    m = None
    for p, i in reversed(plan.anchors):
        here = i.rsplit(":", 1)[-1]
        if m is not None and m != here:
            break
        m = here
        if rememberable(p, plan.category) and i.split(":")[3] != "0":
            result.append((p, stable(i)))
    return result


def scope_probe(cfg, project, path, category, is_dir=True):
    if category not in LABEL or not rememberable(path, category):
        raise Refused("不能为这个范围建立长期授权。")
    if category == "manage":
        if not is_dir:
            raise Refused("完整管理只能授给目录。")
        # Verify listing and namespace modification on the directory itself. Child ACLs are never inferred.
        # Both checks must observe the same physical directory.
        view = scope_probe(cfg, project, path, "view", True)
        write = scope_probe(cfg, project, path, "write", True)
        if view != write:
            raise Refused("目录已改变，未授权。")
        return view
    op = {
        "view": "list" if is_dir else "read",
        "write": "write",
        "trash": "trash",
        "move": "move",
    }[category]
    plan = preflight(cfg, project, Request(str(path), op), scope_dir=is_dir)
    ident = dict(plan.anchors)[path]
    if ident.split(":")[3] == "0":
        raise Refused("文件系统未提供创建时间，只能单次授权。")
    return stable(ident)


def matching(rows, plan):
    by_path = dict(choices(plan))
    for key, category, target, ident in rows:
        if (
            category not in (plan.category, "manage")
            or by_path.get(Path(target)) != ident
        ):
            continue
        if (
            plan.is_dir
            and plan.req.op in ("trash", "move")
            and (target == plan.path or category != "manage")
        ):
            continue
        return key
    return None


def safe_read(fd, plan):
    size = os.fstat(fd).st_size
    if plan.req.encoding == "base64":
        limit = 16 * 1024
        if size > limit:
            raise Refused("二进制内容预览最多 16 KiB。")
        raw = os.pread(fd, limit + 1, 0)
        visible = raw.decode("utf-8", errors="replace")
        if len(raw) > limit or PRIVATE.search(visible) or SECRET.search(visible):
            raise Refused("文件片段过长或含疑似凭据。")
        return base64.b64encode(raw).decode("ascii")
    tail = size > MAX_FILE
    if tail and not plan.path.casefold().endswith(".log"):
        raise Refused("大文件只支持 .log 尾部预览。")
    with os.fdopen(os.dup(fd), "rb") as f:
        if tail:
            f.seek(-65536, os.SEEK_END)
            f.readline(65536)
        raw = f.read(MAX_FILE + 1)
    if b"\x00" in raw or len(raw) > MAX_FILE:
        raise Refused("仅支持有界的 UTF-8 文本预览。")
    text = raw.decode("utf-8")
    if PRIVATE.search(text) or SECRET.search(text):
        raise Refused("文件片段含疑似凭据，不转发给模型。")
    lines = text.splitlines()
    lines = lines[-80:] if tail else lines[plan.req.line - 1 : plan.req.line + 118]
    return ("日志尾部（最多 80 行）：\n" if tail else "") + (
        clean("\n".join(lines))[-9000:] if tail else clean("\n".join(lines))[:9000]
    ) or "（空）"


def same(plan, other):
    if (
        plan.req != other.req
        or plan.anchors != other.anchors
        or plan.stamp != other.stamp
        or plan.is_dir != other.is_dir
    ):
        raise Refused("目标、目录或文件已改变，旧审批不能使用。")


def auto_workspace(project, plan):
    if not within(Path(plan.path), project.root):
        return False
    anchors = dict(plan.anchors)
    rootid = anchors.get(project.root)
    if not rootid or any(
        v.rsplit(":", 1)[-1] != rootid.rsplit(":", 1)[-1]
        for p, v in plan.anchors
        if within(p, project.root)
    ):
        return False
    return project.trusted or plan.category == "view"


def listing(cfg, project, path, fd):
    rows = []
    with os.scandir(fd) as entries:
        for e in itertools.islice(entries, 3000):
            try:
                policy(cfg, project, path / e.name, "view")
            except Refused:
                continue
            if not e.is_symlink() and (
                e.is_dir(follow_symlinks=False) or e.is_file(follow_symlinks=False)
            ):
                rows.append(e.name + ("/" if e.is_dir(follow_symlinks=False) else ""))
            if len(rows) >= 200:
                break
    return clean("\n".join(sorted(rows)))[:6000] or "（空）"


def tree_info(cfg, project, path, fd, *, destination=None):
    """Metadata only; for external directories this is called after the owner requests a preview."""
    digest = hashlib.sha256()
    count = size = 0
    volume = mount(fd)
    base = path
    inside = within(path, project.root) and (
        destination is None or within(destination, project.root)
    )

    def walk(path, fd, depth):
        nonlocal count, size
        if depth > 24:
            raise Refused("目录层级过深，请拆分回收。")
        with os.scandir(fd) as entries:
            names = sorted(e.name for e in itertools.islice(entries, 1002 - count))
        for name in names:
            count += 1
            if count > 1000:
                raise Refused("目录超过 1000 项，请拆分回收。")
            sub = path / name
            policy(cfg, project, sub, "trash")
            if destination is not None:
                policy(cfg, project, destination / sub.relative_to(base), "move")
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                flags = DIR | os.O_RDONLY
            elif (
                stat.S_ISREG(st.st_mode)
                and st.st_nlink == 1
                and not st.st_mode & (stat.S_ISUID | stat.S_ISGID)
                and (inside or not st.st_mode & 0o111)
            ):
                flags = (
                    getattr(os, "O_PATH", getattr(os, "O_EVTONLY", os.O_RDONLY))
                    | NOFOLLOW
                )
                size += st.st_size
            else:
                raise Refused(
                    "目录含受保护对象、链接、外部非数据文件或特殊文件，请拆分回收。"
                )
            child = os.open(name, flags, dir_fd=fd)
            try:
                got = os.fstat(child)
                if (got.st_dev, got.st_ino, got.st_mode) != (
                    st.st_dev,
                    st.st_ino,
                    st.st_mode,
                ) or mount(child) != volume:
                    raise Refused("目录内容已变更或含独立挂载。")
                digest.update(
                    repr(
                        (
                            str(sub),
                            got.st_dev,
                            got.st_ino,
                            got.st_mode,
                            got.st_size,
                            got.st_ctime_ns,
                        )
                    ).encode()
                )
                if stat.S_ISDIR(st.st_mode):
                    walk(sub, child, depth + 1)
            finally:
                os.close(child)

    walk(path, fd, 0)
    return digest.hexdigest(), count, size


def preview_tree(cfg, project, plan):
    with opened(cfg, project, plan.req) as (now, _, fd):
        same(plan, now)
        return tree_info(
            cfg,
            project,
            Path(plan.path),
            fd,
            destination=Path(plan.req.destination) if plan.req.destination else None,
        )


def rename_new(srcfd, src, dstfd, dst):
    """Atomic no-overwrite rename on Ubuntu and macOS; never fall back to a racy overwrite."""
    if sys.platform.startswith("linux"):
        fn = getattr(LIBC, "renameat2", None)
        flag = 1
    elif sys.platform == "darwin":
        fn = getattr(LIBC, "renameatx_np", None)
        flag = 4
    else:
        fn = None
        flag = 0
    if fn is None:
        raise Refused("当前平台不支持安全的无覆盖移动。")
    if fn(srcfd, os.fsencode(src), dstfd, os.fsencode(dst), flag) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


@contextlib.contextmanager
def vault(parent, create):
    if create:
        try:
            os.mkdir(VAULT, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(VAULT, DIR | os.O_RDONLY, dir_fd=parent)
    try:
        st = os.fstat(fd)
        if (
            st.st_uid != os.geteuid()
            or st.st_mode & 0o077
            or mount(fd) != mount(parent)
        ):
            raise Refused("回收站必须为本账号私有、且在同一挂载内。")
        yield fd
    finally:
        os.close(fd)


def check_name(parent, name, fd):
    s = os.stat(name, dir_fd=parent, follow_symlinks=False)
    p = os.fstat(fd)
    if (s.st_dev, s.st_ino, s.st_ctime_ns) != (p.st_dev, p.st_ino, p.st_ctime_ns):
        raise Refused("对象刚刚被替换，请重新申请。")


@contextlib.contextmanager
def trash_location(db, plan, parent, preferred):
    # Keep receipts out of the tree the owner may move or delete next.
    candidates = [db.directory]
    if preferred and within(Path(plan.path).parent, preferred):
        candidates.append(preferred)
    for target in dict.fromkeys(candidates):
        with contextlib.ExitStack() as stack:
            try:
                fd, _ = stack.enter_context(directory(target))
                if mount(fd) != mount(parent):
                    continue
                if target != db.directory and dict(plan.anchors).get(target) != fdid(
                    fd
                ):
                    raise Refused("回收目录位置已改变。")
                vfd = stack.enter_context(vault(fd, True))
            except PermissionError:
                continue
            yield target, vfd
            return
    with vault(parent, True) as vfd:
        yield Path(plan.path).parent, vfd


def execute(cfg, project, db, plan, manifest=None, *, full=False, trash_root=None):
    """Re-open using current OS credentials. Never put file contents into the audit/approval receipt."""
    path = Path(plan.path)
    name = path.name
    op = plan.req.op
    with opened(cfg, project, plan.req) as (now, parent, fd):
        same(plan, now)
        if op == "read":
            return safe_read(fd, plan), "已读取文件", None
        if op == "list":
            return listing(cfg, project, path, fd), "已列出目录", None
        if op == "mkdir":
            os.mkdir(name, 0o700, dir_fd=parent)
            return "已创建目录", "已创建目录", None
        if op in ("write", "create"):
            data = plan.req.data()
            if fd is not None:
                # Write through the verified inode, not a path replacement: preserve owner/ACLs
                # and support a writable file in a directory that only permits traversal.
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                check_name(parent, name, fd)
                if stamp(os.fstat(fd), dict(plan.anchors)[path], True) != plan.stamp:
                    raise Refused("文件内容已改变，未写入。")
                try:
                    if os.pwrite(fd, data, 0) != len(data):
                        raise OSError("short write")
                    os.ftruncate(fd, len(data))
                    os.fsync(fd)
                except OSError:
                    raise Refused("写入结果待核实，请不要自动重做。") from None
                written = stable(fdid(fd))
            else:
                tmp = ".pi-remote-write-" + uuid.uuid4().hex
                f = os.open(
                    tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent
                )
                try:
                    with os.fdopen(f, "wb") as out:
                        out.write(data)
                        out.flush()
                        os.fsync(out.fileno())
                        written = stable(fdid(out.fileno()))
                    rename_new(parent, tmp, parent, name)
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(tmp, dir_fd=parent)
            return "已写入文件", "已写入文件", written
        if op != "trash":
            raise Refused("不支持的操作。")
        if mount(fd) != mount(parent):
            raise Refused("不回收挂载点。")
        if plan.is_dir:
            info = tree_info(cfg, project, path, fd)
            if not (auto_workspace(project, plan) or full) and (
                not manifest or info != manifest
            ):
                raise Refused("整目录回收需要当前范围的单次确认。")
        key = uuid.uuid4().hex
        obj = fdid(fd)
        with trash_location(db, plan, parent, trash_root) as (vault_parent, binfd):
            db.trash_prepare(key, path, stable(fdid(parent)), stable(obj), vault_parent)
            check_name(parent, name, fd)
            if stamp(os.fstat(fd), obj, True) != plan.stamp:
                raise Refused("回收前目标发生变化。")
            rename_new(parent, name, binfd, key)
            unchanged = named_id(binfd, key) == obj
            if unchanged and plan.is_dir:
                try:
                    unchanged = tree_info(cfg, project, path, fd) == info
                except (ValueError, OSError):
                    unchanged = False
            if not unchanged:
                try:
                    check_name(binfd, key, fd)
                    rename_new(binfd, key, parent, name)
                except (OSError, Refused):
                    raise Refused(
                        "移动对象发生变化，请在本机核实回收编号 " + key
                    ) from None
                db.trash_status(key, "已还原")
                raise Refused("移动对象发生变化，已退回原位置。")
            db.trash_status(key, "已回收")
        receipt = "已移入回收站，编号 " + key
        return receipt, receipt, None


def restore(db, key):
    """Local operator only. Never restore over a newly-created file, or into a replaced parent."""
    if len(key) != 32 or not all(c in "0123456789abcdef" for c in key):
        raise Refused("回收编号无效。")
    raw, pid, obj, status, vault_parent = db.trash_item(key)
    path = Path(raw)
    if status == "已还原":
        raise Refused("已还原。")
    with (
        directory(path.parent) as (parent, _),
        directory(Path(vault_parent) if vault_parent else path.parent) as (vparent, _),
        vault(vparent, False) as binfd,
    ):
        if stable(fdid(parent)) != pid:
            raise Refused("原父目录已被替换。")
        if stable(named_id(binfd, key)) != obj:
            raise Refused("回收对象已改变，请人工核实。")
        try:
            rename_new(binfd, key, parent, path.name)
        except FileExistsError:
            raise Refused("原路径已被占用，未覆盖。") from None
        db.trash_status(key, "已还原")
    return path
