import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import time
from pathlib import Path

from .config import Refused


def check_state_directory(directory):
    info = directory.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o777 != 0o700):
        raise Refused("状态目录必须归当前账号所有且权限为 0700。")


class Lease:
    """Keep fd open in the child too: a crashed parent cannot transfer a live lease."""

    def __init__(self, directory, key):
        name = hashlib.sha256(str(key).encode()).hexdigest() + ".lock"
        self.fd = os.open(
            directory / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd)
            raise Refused("项目正在使用中；仅可预览，释放后再接手。") from None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class State:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        check_state_directory(self.directory)
        self.db = sqlite3.connect(self.directory / "bridge.sqlite3", timeout=5)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS releases(path TEXT PRIMARY KEY, signature TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, project TEXT, sid TEXT, state TEXT, started REAL, card INTEGER, widget INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS file_permissions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot INTEGER, owner INTEGER, project TEXT, project_root TEXT,
            action TEXT, directory TEXT, identity TEXT, created REAL,
            UNIQUE(bot,owner,project,project_root,action,directory));
        CREATE TABLE IF NOT EXISTS trash_receipts(id TEXT PRIMARY KEY, original TEXT NOT NULL, parent_id TEXT NOT NULL, object_id TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL, vault_parent TEXT);
        CREATE TABLE IF NOT EXISTS approval_cards(id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS process_cards(run TEXT PRIMARY KEY, bot INTEGER NOT NULL, chat INTEGER NOT NULL, mid INTEGER NOT NULL, action TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS decisions(run TEXT, time REAL, result TEXT);
        """)

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {
                row[1] for row in self.db.execute("PRAGMA table_info(trash_receipts)")
            }
            if "vault_parent" not in columns:
                self.db.execute(
                    "ALTER TABLE trash_receipts ADD COLUMN vault_parent TEXT"
                )

    def get(self, k, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, k, v):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v))
            )

    def lease(self, key):
        return Lease(self.directory, key)

    def busy(self, key):
        try:
            with self.lease(key):
                return False
        except Refused:
            return True

    def grant(self, item):
        if not item.signature:
            raise Refused("无法确认会话版本，未登记交接。请刷新历史后重试。")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO releases VALUES (?,?)",
                (str(item.file), item.signature),
            )

    def released(self, item):
        return bool(
            self.db.execute(
                "SELECT 1 FROM releases WHERE path=? AND signature=?",
                (str(item.file), item.signature),
            ).fetchone()
        )

    def claim(self, item):
        with self.db:
            if not self.db.execute(
                "DELETE FROM releases WHERE path=? AND signature=?",
                (str(item.file), item.signature),
            ).rowcount:
                raise Refused(
                    "占用状态未知：请先在电脑退出对应 CLI 并执行本地 handoff；手机不会抢写。"
                )

    def start(self, run, project, sid, card, widget=False, *, scope=None):
        with self.db:
            self.db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
                (run, project, sid, "运行中", time.time(), card, int(widget)),
            )

            if scope:
                self.db.execute(
                    "INSERT INTO process_cards VALUES (?,?,?,?,?)",
                    (run, *scope, card, "interrupt"),
                )

    def end(self, run, status, *, cleanup=None):
        with self.db:
            self.db.execute("UPDATE runs SET state=? WHERE id=?", (status, run))
            if cleanup:
                self.db.execute(
                    "UPDATE process_cards SET action=? WHERE run=?", (cleanup, run)
                )

    def process_cleanup(self, scope, active=""):
        return self.db.execute(
            "SELECT run,mid,action FROM process_cards WHERE bot=? AND chat=? AND run!=?",
            (*scope, active),
        ).fetchall()

    def process_cleared(self, scope, run):
        with self.db:
            self.db.execute(
                "DELETE FROM process_cards WHERE bot=? AND chat=? AND run=?",
                (*scope, run),
            )

    def recover(self):
        with self.db:
            rows = self.db.execute(
                "SELECT id,card,widget FROM runs WHERE state='运行中' AND id NOT IN (SELECT run FROM process_cards)"
            ).fetchall()
            self.db.execute("UPDATE runs SET state='中断，待核实' WHERE state='运行中'")
        return rows

    def decision(self, run, result):
        with self.db:
            self.db.execute(
                "INSERT INTO decisions VALUES (?,?,?)", (run, time.time(), result)
            )

    def track_card(self, mid):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO approval_cards VALUES (?)", (mid,))

    def untrack_card(self, mid):
        with self.db:
            self.db.execute("DELETE FROM approval_cards WHERE id=?", (mid,))

    def unresolved_cards(self):
        return [r[0] for r in self.db.execute("SELECT id FROM approval_cards")]

    def file_permissions(self, scope):
        # Return only rows for this exact bot, owner, project name and physical project root.
        return self.db.execute(
            "SELECT id,action,directory,identity FROM file_permissions WHERE bot=? AND owner=? AND project=? AND project_root=? ORDER BY id DESC",
            scope,
        ).fetchall()

    def remember_file_permission(self, scope, action, directory, identity):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO file_permissions(bot,owner,project,project_root,action,directory,identity,created) VALUES(?,?,?,?,?,?,?,?)",
                (*scope, action, str(directory), identity, time.time()),
            )

    def revoke_file_permission(self, scope, permission_id):
        with self.db:
            return bool(
                self.db.execute(
                    "DELETE FROM file_permissions WHERE bot=? AND owner=? AND project=? AND project_root=? AND id=?",
                    (*scope, permission_id),
                ).rowcount
            )

    def trash_prepare(self, key, path, parent, identity, vault_parent):
        with self.db:
            self.db.execute(
                "INSERT INTO trash_receipts(id,original,parent_id,object_id,status,created,vault_parent) VALUES (?,?,?,?,?,?,?)",
                (
                    key,
                    str(path),
                    parent,
                    identity,
                    "待核实",
                    time.time(),
                    str(vault_parent),
                ),
            )

    def trash_status(self, key, status):
        with self.db:
            self.db.execute(
                "UPDATE trash_receipts SET status=? WHERE id=?", (status, key)
            )

    def trash_item(self, key):
        row = self.db.execute(
            "SELECT original,parent_id,object_id,status,vault_parent FROM trash_receipts WHERE id=?",
            (key,),
        ).fetchone()
        if not row:
            raise Refused("没有这个回收编号。")
        return row

    def trash_items(self):
        return self.db.execute(
            "SELECT id,status,original FROM trash_receipts WHERE status!='已还原' ORDER BY created DESC"
        ).fetchall()
