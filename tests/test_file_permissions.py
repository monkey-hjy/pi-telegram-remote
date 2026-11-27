"""Exercise real file descriptors, real owner callbacks, and SQLite; only temp fixtures."""

import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pi_remote import file_access as fs
from pi_remote.bridge import Bridge
from pi_remote.config import Refused
from pi_remote.state import State
from tests.support import FakePi, FakeTelegram, click, config, message


class Permissions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        cfg, p = config(self.base)
        self.project = replace(p, trusted=True)
        self.cfg = replace(cfg, projects={p.name: self.project})
        self.state = State(cfg.state)
        self.addCleanup(self.state.db.close)
        self.t = FakeTelegram()
        self.b = Bridge(self.cfg, self.state, self.t, FakePi)
        self.addAsyncCleanup(self.b.shutdown)
        self.data = self.base / "data"
        self.logs = self.data / "log"
        self.logs.mkdir(parents=True)
        self.log = self.logs / "xxx.log"
        self.log.write_text("outside fixture")
        self.n = 0
        await self.b.update(message("检查日志"))

    async def tool(self, op, args):
        self.n += 1
        rid = f"tool-{self.n}"
        await self.b.tool(
            {
                "type": "extension_ui_request",
                "id": rid,
                "method": "input",
                "title": "PI_REMOTE_TOOL_V1",
                "placeholder": json.dumps({"op": op, "args": args}, ensure_ascii=False),
            }
        )
        return rid

    async def ask(self, action, path, **kw):
        return await self.tool("fs", dict(action=action, path=str(path), **kw))

    async def use(self, rid):
        positive, nonce = self.b.pi.responses[rid]
        self.assertTrue(positive, nonce)
        rid2 = await self.tool("apply", {"grant": nonce})
        return self.b.pi.responses[rid2]

    async def button(self, mid, op, condition=lambda arg: True, owner=123):
        key = next(
            k
            for k, (msg, _, __, btn) in self.b.ui.keys.items()
            if msg == mid and btn.op == op and condition(btn.arg)
        )
        await self.b.update(click(key, mid, owner=owner))

    async def remember(self, rid, target, *, only_current=False):
        card = self.b.pending[rid].card
        await self.button(card, "fs-pick", lambda arg: arg[1] == target)
        self.assertIn(str(target), self.t.visible(card))
        if only_current:
            await self.button(card, "fs-scope")
        await self.button(card, "fs-remember")
        return await self.use(rid)

    async def test_trusted_workspace_all_normal_operations_without_asking(self):
        for op, path, extra in [
            ("mkdir", ".github", {}),
            ("write", ".github/.env.example", {"content": "one"}),
            ("write", ".github/.env.example", {"content": "two"}),
            ("read", self.project.root / ".github/.env.example", {}),
            ("list", ".github", {}),
            ("trash", ".github", {}),
        ]:
            r = await self.ask(op, path, **extra)
            self.assertNotIn(r, self.b.pending)
            ok, value = await self.use(r)
            self.assertTrue(ok, value)
            if op == "read":
                self.assertEqual(value, "two")
        key = self.state.trash_items()[0][0]
        self.assertFalse((self.project.root / ".github").exists())
        fs.restore(self.state, key)
        self.assertEqual(
            (self.project.root / ".github/.env.example").read_text(), "two"
        )
        self.assertEqual(len(self.t.messages), 1)

    async def test_external_once_no_disclosure_before_live_redemption(self):
        with patch.object(fs, "safe_read", wraps=fs.safe_read) as reader:
            r = await self.ask("read", self.log)
            card = self.b.pending[r].card
            reader.assert_not_called()
            self.assertNotIn("outside fixture", self.t.visible(card))
            opts = [
                v[3].arg[1]
                for v in self.b.ui.keys.values()
                if v[0] == card and v[3].op == "fs-pick"
            ]
            self.assertIn(self.log, opts)
            self.assertIn(self.logs, opts)
            self.assertIn(self.data, opts)
            await self.button(card, "allow", owner=456)
            self.assertNotIn(r, self.b.pi.responses)
            await self.button(card, "allow")
            reader.assert_not_called()
            self.assertEqual(await self.use(r), (True, "outside fixture"))
            reader.assert_called_once()
            self.assertFalse((await self.use(r))[0])
            self.assertIn(await self.ask("read", self.log), self.b.pending)
        self.assertNotIn("outside fixture", str(self.t.messages))
        self.assertNotIn(
            "outside fixture",
            str(self.state.db.execute("SELECT * FROM decisions").fetchall()),
        )

    async def test_permanent_file_not_sibling_or_replaced_file(self):
        r = await self.ask("read", self.log)
        self.assertTrue((await self.remember(r, self.log))[0])
        self.log.write_text("later")
        r = await self.ask("read", self.log)
        self.assertEqual(await self.use(r), (True, "later"))
        other = self.logs / "other.log"
        other.write_text("other")
        self.assertIn(await self.ask("read", other), self.b.pending)
        self.log.rename(self.logs / "rotated")
        self.log.write_text("new inode")
        self.assertIn(await self.ask("read", self.log), self.b.pending)

    async def test_parent_grant_is_component_scoped_and_restart_safe(self):
        r = await self.ask("read", self.log)
        await self.remember(r, self.data, only_current=True)
        scope = self.b.files.scope()
        db2 = State(self.cfg.state)
        try:
            self.assertEqual(db2.file_permissions(scope)[0][2], str(self.data))
        finally:
            db2.db.close()
        child = self.data / "more"
        child.mkdir()
        (child / "x.log").write_text("x")
        self.assertEqual(
            (await self.use(await self.ask("read", child / "x.log"))), (True, "x")
        )
        sib = self.base / "data-old"
        sib.mkdir()
        (sib / "x.log").write_text("other")
        self.assertIn(await self.ask("read", sib / "x.log"), self.b.pending)
        self.assertIn(await self.ask("trash", self.log), self.b.pending)
        self.assertIn(await self.ask("write", self.log, content="new"), self.b.pending)
        self.assertFalse(
            self.state.file_permissions((scope[0], scope[1] + 1, *scope[2:]))
        )
        self.assertFalse(self.state.file_permissions((*scope[:2], "other", scope[3])))

    async def test_proactive_grant_and_immediate_revoke(self):
        await self.b.update(message("/grant"))
        await self.b.update(message(str(self.logs)))
        card = self.t.counter
        await self.button(card, "fs-direct", lambda a: a[1] == "view")
        await self.button(card, "fs-save")
        self.assertIn(str(self.logs), self.t.visible(card))
        r = await self.ask("read", self.log)
        self.assertNotIn(r, self.b.pending)
        await self.b.update(message("/permissions"))
        await self.button(self.t.counter, "fs-revoke")
        self.assertFalse((await self.use(r))[0])
        self.assertIn(await self.ask("read", self.log), self.b.pending)

    @unittest.skipIf(os.geteuid() == 0, "root normally bypasses POSIX mode bits")
    async def test_os_denial_does_not_send_card_even_after_remembering(self):
        r = await self.ask("read", self.log)
        await self.remember(r, self.logs)
        n = self.t.counter
        self.log.chmod(0)
        try:
            r = await self.ask("read", self.log)
            ok, why = self.b.pi.responses[r]
            self.assertFalse(ok)
            self.assertIn("无权", why)
            self.assertNotIn(r, self.b.pending)
            self.assertEqual(self.t.counter, n)
        finally:
            self.log.chmod(0o600)

    async def test_permission_revoked_by_os_between_approval_and_use(self):
        r = await self.ask("read", self.log)
        await self.button(self.b.pending[r].card, "allow")
        with patch.object(fs, "opened", side_effect=PermissionError(13, "not allowed")):
            ok, msg = await self.use(r)
            self.assertFalse(ok)
            self.assertIn("无权", msg)

    async def test_denied_expired_and_swapped_before_click(self):
        r = await self.ask("read", self.log)
        await self.button(self.b.pending[r].card, "deny")
        self.assertFalse(self.b.pi.responses[r][0])
        r = await self.ask("read", self.log)
        self.b.pending[r].expiry = time.monotonic() - 1
        await self.button(self.b.pending[r].card, "allow")
        self.assertFalse(self.b.pi.responses[r][0])
        r = await self.ask("read", self.log)
        card = self.b.pending[r].card
        self.log.rename(self.logs / "old")
        self.log.write_text("different")
        await self.button(card, "allow")
        self.assertFalse((await self.use(r))[0])
        self.assertFalse(self.state.file_permissions(self.b.files.scope()))

    async def test_read_grant_does_not_authorize_writes_or_destruction(self):
        await self.b.update(message("/grant " + str(self.data)))
        mid = self.t.counter
        await self.button(mid, "fs-direct", lambda a: a[1] == "view")
        await self.button(mid, "fs-save")
        r = await self.ask("write", self.log, content="changed")
        self.assertEqual(self.log.read_text(), "outside fixture")
        await self.button(self.b.pending[r].card, "allow")
        self.assertEqual(self.log.read_text(), "outside fixture")
        self.assertTrue((await self.use(r))[0])
        self.assertEqual(self.log.read_text(), "changed")
        self.assertIn(await self.ask("trash", self.log), self.b.pending)

    async def test_external_trash_tree_requires_current_bounded_preview(self):
        target = self.logs / "archive"
        target.mkdir()
        file = target / "a.log"
        file.write_text("one")
        r = await self.ask("trash", target)
        card = self.b.pending[r].card
        self.assertNotIn("仅这次回收目录", str(self.t.messages[card]))
        await self.button(card, "fs-tree")
        self.assertIn("1 项", self.t.visible(card))
        await self.button(card, "allow")
        file.write_text("changed after preview")
        self.assertFalse((await self.use(r))[0])
        self.assertTrue(file.is_file())
        r = await self.ask("trash", target)
        card = self.b.pending[r].card
        await self.button(card, "fs-tree")
        await self.button(card, "allow")
        self.assertTrue((await self.use(r))[0])
        key = self.state.trash_items()[0][0]
        self.assertFalse(target.exists())
        target.mkdir()
        with self.assertRaises(Refused):
            fs.restore(self.state, key)
        target.rmdir()
        fs.restore(self.state, key)
        self.assertEqual(file.read_text(), "changed after preview")

    async def test_protected_paths_links_git_and_explicit_readonly(self):
        path = self.logs / "alias"
        path.symlink_to(self.log)
        link = self.logs / "hard.log"
        os.link(self.log, link)
        protected = self.logs / "reserved"
        protected.mkdir()
        (protected / "note.txt").write_text("fixture")
        self.b.cfg = replace(self.cfg, protected_paths=(protected,))
        n = self.t.counter
        for op, f in [
            ("read", path),
            ("read", link),
            ("list", self.cfg.state),
            ("read", protected / "note.txt"),
            ("trash", self.project.root),
        ]:
            with self.subTest(path=f):
                r = await self.ask(op, f)
                self.assertFalse(self.b.pi.responses[r][0])
                self.assertEqual(self.t.counter, n)
        p = replace(self.project, trusted=False)
        cfg = replace(self.cfg, projects={p.name: p})
        with self.assertRaises(Refused):
            fs.preflight(
                cfg,
                p,
                fs.request(
                    p, {"action": "write", "path": "sample.txt", "content": "x"}
                ),
            )
        (self.data / ".git").mkdir()
        r = await self.ask("write", self.data / "file.txt", content="no")
        self.assertFalse(self.b.pi.responses[r][0])
        self.assertFalse((self.data / "file.txt").exists())

    async def test_large_log_tail_and_credential_redaction_fail_closed(self):
        log = self.project.root / "big.log"
        log.write_text("普通记录\n" * 25000 + "最后一行\n")
        r = await self.ask("read", log)
        ok, txt = await self.use(r)
        self.assertTrue(ok)
        self.assertIn("最后一行", txt)
        self.assertLessEqual(len(txt), 9050)
        log.write_text("api_key = fixture-sensitive-value")
        r = await self.ask("read", log)
        ok, txt = await self.use(r)
        self.assertFalse(ok)
        self.assertNotIn("fixture-sensitive-value", txt)

    async def grant_directory(self, directory):
        await self.b.update(message("/grant " + str(directory)))
        card = self.t.counter
        await self.button(card, "fs-direct", lambda a: a[1] == "manage")
        self.assertIn("完整文件管理", self.t.visible(card))
        self.assertIn(str(directory), self.t.visible(card))
        await self.button(card, "fs-save")
        return self.state.file_permissions(self.b.files.scope())[0][0]

    async def automatic(self, op, path, **kw):
        rid = await self.ask(op, path, **kw)
        self.assertNotIn(rid, self.b.pending)
        ok, result = await self.use(rid)
        self.assertTrue(ok, result)
        return result

    async def test_all_operations_after_one_directory_grant(self):
        await self.grant_directory(self.logs)
        cards = self.t.counter
        folder = self.logs / "draft"
        await self.automatic("mkdir", folder)
        file = folder / ".notes.md"
        await self.automatic("create", file, content="草稿")
        r = await self.ask("create", file, content="重复创建")
        self.assertFalse(self.b.pi.responses[r][0])
        self.assertEqual(await self.automatic("read", file), "草稿")
        await self.automatic("write", file, content="修订" * 1800)
        self.assertEqual(file.read_text(), "修订" * 1800)
        await self.automatic("move", file, destination=str(folder / "final.md"))
        self.assertIn("final.md", await self.automatic("list", folder))
        await self.automatic("trash", folder / "final.md")
        child_receipt = self.state.trash_items()[0][0]
        await self.automatic("move", folder, destination=str(self.logs / "archive"))
        await self.automatic("move", self.logs / "archive", destination=str(folder))
        await self.automatic("trash", folder)
        self.assertFalse(folder.exists())
        fs.restore(self.state, self.state.trash_items()[0][0])
        fs.restore(self.state, child_receipt)
        self.assertEqual((folder / "final.md").read_text(), "修订" * 1800)
        self.assertEqual(cards, self.t.counter)
        self.assertIn(
            await self.ask("create", self.data / "outside", content="x"), self.b.pending
        )

    async def test_full_grant_from_request_and_scoped_movement(self):
        rid = await self.ask("read", self.log)
        card = self.b.pending[rid].card
        await self.button(card, "fs-pick", lambda a: a[1] == self.data)
        self.assertIn("完整文件管理", self.t.visible(card))
        self.assertNotIn(
            "manage", str(self.state.file_permissions(self.b.files.scope()))
        )
        await self.button(card, "fs-remember")
        self.assertEqual(await self.use(rid), (True, "outside fixture"))
        binary = self.project.root / "image.bin"
        import base64

        payload = base64.b64encode(bytes(range(256))).decode()
        await self.automatic("create", binary, encoding="base64", content=payload)
        self.assertEqual(
            await self.automatic("read", binary, encoding="base64"), payload
        )
        await self.automatic("move", binary, destination=str(self.data / "image.bin"))
        await self.automatic("move", self.data / "image.bin", destination="later.bin")
        self.assertEqual(
            (self.project.root / "later.bin").read_bytes(), bytes(range(256))
        )

    async def test_move_approves_exact_pair_and_each_endpoint(self):
        out = self.base / "inbox"
        out.mkdir()
        dst = out / "entry"
        rid = await self.ask("move", self.log, destination=str(dst))
        mid = self.b.pending[rid].card
        for path in (self.log, dst):
            self.assertIn(str(path), self.t.visible(mid))
        self.assertEqual(self.t.visible(mid).count("待确认"), 2)
        await self.button(mid, "allow")
        self.assertTrue(self.log.is_file())
        self.assertFalse(dst.exists())
        self.assertTrue((await self.use(rid))[0])
        self.assertFalse((await self.use(rid))[0])
        gid = await self.grant_directory(self.logs)
        # Only the destination is covered. Approval of the source cannot outlive revocation.
        rid = await self.ask("move", dst, destination=str(self.log))
        mid = self.b.pending[rid].card
        self.assertIn("目标（已授权）", self.t.visible(mid))
        self.assertIn("来源（待确认）", self.t.visible(mid))
        await self.button(mid, "allow")
        self.state.revoke_file_permission(self.b.files.scope(), gid)
        self.assertFalse((await self.use(rid))[0])
        self.assertTrue(dst.exists())
        self.assertFalse(self.log.exists())
        await self.grant_directory(out)
        rid = await self.ask("move", dst, destination=str(self.log))
        mid = self.b.pending[rid].card
        self.assertIn("来源（已授权）", self.t.visible(mid))
        self.assertIn("目标（待确认）", self.t.visible(mid))
        await self.button(mid, "deny")
        self.assertFalse(self.b.pi.responses[rid][0])

    async def test_move_after_both_grants_revoked_or_destination_replaced(self):
        await self.grant_directory(self.logs)
        dst_dir = self.base / "other"
        dst_dir.mkdir()
        dst = dst_dir / "item"
        gid = await self.grant_directory(dst_dir)
        r = await self.ask("move", self.log, destination=str(dst))
        await self.b.update(message("/permissions"))
        await self.button(self.t.counter, "fs-revoke", lambda choice: choice == gid)
        self.assertFalse((await self.use(r))[0])
        await self.grant_directory(dst_dir)
        r = await self.ask("move", self.log, destination=str(dst))
        dst_dir.rename(self.base / "previous")
        dst_dir.mkdir()
        self.assertFalse((await self.use(r))[0])
        self.assertTrue(self.log.is_file())
        self.assertFalse(dst.exists())
        dst.write_text("other")
        r = await self.ask("move", self.log, destination=str(dst))
        self.assertFalse(self.b.pi.responses[r][0])
        self.assertEqual(dst.read_text(), "other")

    async def test_both_move_paths_enforce_os_before_asking(self):
        target = self.base / "target"
        target.mkdir()
        if os.geteuid() == 0:
            self.skipTest("requires non-root account")
        target.chmod(0o500)
        try:
            n = self.t.counter
            r = await self.ask("move", self.log, destination=str(target / "x"))
            self.assertFalse(self.b.pi.responses[r][0])
            self.assertIn("无权", self.b.pi.responses[r][1])
            self.assertEqual(self.t.counter, n)
        finally:
            target.chmod(0o700)

    async def test_directory_moves_recheck_tree_and_protect_roots(self):
        await self.grant_directory(self.logs)
        folder = self.logs / "src"
        folder.mkdir()
        child = folder / "file"
        child.write_text("one")
        for src, dst in (
            (folder, folder / "sub"),
            (self.project.root, self.data / "demo"),
        ):
            rid = await self.ask("move", src, destination=str(dst))
            self.assertFalse(self.b.pi.responses[rid][0])
        dst = self.base / "fresh"
        r = await self.ask("move", folder, destination=str(dst))
        mid = self.b.pending[r].card
        await self.button(mid, "fs-tree")
        await self.button(mid, "allow")
        child.write_text("changed")
        self.assertFalse((await self.use(r))[0])
        self.assertFalse(dst.exists())
        cfg = replace(self.cfg, protected_paths=(self.logs / "protected" / child.name,))
        self.b.cfg = cfg
        r = await self.ask("move", folder, destination=str(self.logs / "protected"))
        self.assertFalse(self.b.pi.responses[r][0])
        self.assertTrue(child.exists())

    async def test_cross_volume_copy_recovery(self):
        from pi_remote import file_move

        dst = self.project.root / "copy.bin"
        self.log.write_bytes(b"\x00\xff" * 300)
        await self.grant_directory(self.logs)
        with patch.object(file_move, "cross_volume", return_value=True):
            with patch.object(
                file_move, "_copy_verified", side_effect=OSError("disk full")
            ):
                r = await self.ask("move", self.log, destination=str(dst))
                self.assertFalse((await self.use(r))[0])
                self.assertTrue(self.log.is_file())
                self.assertFalse(dst.exists())
                self.assertEqual(list(dst.parent.glob(".pi-remote-move-*")), [])
            with patch.object(
                fs, "execute", side_effect=PermissionError("source locked")
            ):
                r = await self.ask("move", self.log, destination=str(dst))
                ok, msg = await self.use(r)
                self.assertFalse(ok)
                self.assertIn("目标已复制", msg)
                self.assertEqual(self.log.read_bytes(), dst.read_bytes())
                self.assertFalse((await self.use(r))[0])
            final = dst.with_name("final.bin")
            await self.automatic("move", self.log, destination=str(final))
            self.assertEqual(final.read_bytes(), dst.read_bytes())
            self.assertFalse(self.log.exists())
            fs.restore(self.state, self.state.trash_items()[0][0])
            self.assertEqual(self.log.read_bytes(), dst.read_bytes())

    def test_linux_systemd_writable_mount_keeps_original_path(self):
        mounts = [
            "1 0 8:1 / / ro - ext4 /dev/root ro",
            "2 1 8:1 /data/log /data/log rw - ext4 /dev/root rw",
            "3 1 8:1 /unrelated /data/alias rw - ext4 /dev/root rw",
            "4 1 8:2 / /archive rw - ext4 /dev/data rw",
            "5 1 0:5 / /other rw - proc proc rw",
        ]
        for mid in ("2", "4"):
            fs.verify_linux_mount(mid, mounts)
        for mid in ("3", "5"):
            with self.assertRaises(Refused):
                fs.verify_linux_mount(mid, mounts)

    async def test_remember_created_file_is_bound_to_created_object(self):
        new = self.logs / "one.md"
        r = await self.ask("create", new, content="first")
        self.assertTrue((await self.remember(r, new))[0])
        await self.automatic("write", new, content="second")
        new.rename(self.logs / "old.md")
        new.write_text("another object")
        self.assertIn(await self.ask("write", new, content="third"), self.b.pending)
        self.assertEqual(new.read_text(), "another object")

    async def test_directory_grant_covers_hidden_and_executable_descendants(self):
        data = self.base / "home"
        data.mkdir()
        await self.grant_directory(data)
        cards = self.t.counter
        for name in (".github", ".config", ".local"):
            folder = data / name
            await self.automatic("mkdir", folder)
            item = folder / ".env.example"
            await self.automatic("create", item, content="MODE=test")
            item.chmod(0o700)
            self.assertEqual(await self.automatic("read", item), "MODE=test")
            await self.automatic("write", item, content="MODE=checked")
            self.assertIn(name, await self.automatic("list", data))
        await self.grant_directory(data / ".github")
        cards = self.t.counter
        await self.automatic(
            "move", data / ".github", destination=str(data / "archive")
        )
        await self.automatic("trash", data / "archive")
        self.assertEqual(self.t.counter, cards)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses POSIX mode bits")
    async def test_grant_traversable_parent_still_checks_each_mutation(self):
        self.data.chmod(0o500)
        self.addCleanup(self.data.chmod, 0o700)
        await self.grant_directory(self.data)
        self.assertEqual(await self.automatic("read", self.log), "outside fixture")
        await self.automatic("create", self.logs / "new.log", content="fixture")
        cards = self.t.counter
        rid = await self.ask("create", self.data / "denied", content="fixture")
        self.assertFalse(self.b.pi.responses[rid][0])
        self.assertIn("无权", self.b.pi.responses[rid][1])
        self.assertEqual(self.t.counter, cards)

    async def test_filesystem_root_is_an_explicit_directory_grant(self):
        path = Path("/")
        rid = await self.ask("list", path)
        self.assertIn(rid, self.b.pending)
        await self.button(self.b.pending[rid].card, "deny")
        # Only signed owner clicks can change this fixture database. The probe reads no files.
        await self.grant_directory(path)
        self.assertEqual(await self.automatic("read", self.log), "outside fixture")
        rid = await self.ask("list", self.cfg.state)
        self.assertFalse(self.b.pi.responses[rid][0])
        rid = await self.ask("trash", path)
        self.assertFalse(self.b.pi.responses[rid][0])

    async def test_directory_alias_uses_real_scope_for_approval(self):
        target = self.base / "elsewhere"
        target.mkdir()
        file = target / "sample.txt"
        file.write_text("fixture")
        alias = self.logs / "alias"
        alias.symlink_to(target, target_is_directory=True)
        await self.grant_directory(self.logs)
        rid = await self.ask("read", alias / file.name)
        card = self.b.pending[rid].card
        self.assertIn(str(file), self.t.visible(card))
        self.assertEqual(await self.remember(rid, target), (True, "fixture"))
        self.assertEqual(await self.automatic("read", alias / file.name), "fixture")
