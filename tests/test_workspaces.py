"""R04: only synthetic repositories, including all Git metadata and hooks."""

import asyncio
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pi_remote.config import Config, Project, Refused, load
from pi_remote.workspaces import create_worktree, discover, revalidate
from tests.support import isolated_home


class Workspaces(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="并行 Git ")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.enterContext(isolated_home(self.base))
        self.root = self.base / "总 项目"
        self.root.mkdir()
        self.parent = Project("项目组", self.root, self.base / "history", "codex")
        self.cfg = Config(
            1, "pi", self.base / "state", self.base / "agent", {self.parent.name: self.parent},
            codex_home=self.base / "codex", agy_home=self.base / "agy", backends=("pi", "codex"),
        )

    def git(self, root, *args):
        self.assertTrue(root.resolve().is_relative_to(self.base))
        result = subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=test@localhost", *args],
            cwd=root, env={"HOME": str(self.base), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1"},
            check=True, capture_output=True, timeout=10,
        )
        return result.stdout.decode().rstrip("\n")

    def repo(self, path, *, commit=False):
        path.mkdir(parents=True, exist_ok=True)
        self.git(path, "init", "-q", "-b", "main")
        if commit:
            (path / "tracked").write_text("base")
            self.git(path, "add", "tracked")
            self.git(path, "commit", "-qm", "base")
        return path

    def test_only_direct_physical_repositories_and_native_pi_sessions(self):
        self.repo(self.root)  # invalid children must not fall back to the parent repository
        child = self.repo(self.root / "中文 子项目:甲")
        configured = self.repo(self.root / "already configured")
        explicit = Project("second", configured, self.base / "other sessions")
        alias = replace(self.parent, name="alias")
        cfg = replace(self.cfg, projects={p.name: p for p in (self.parent, alias, explicit)})
        self.repo(self.root / ".hidden")
        self.repo(self.root / "folder" / "nested")
        unrelated = self.repo(self.base / "elsewhere")
        (self.root / "alias").symlink_to(child)
        (self.root / "escape").symlink_to(unrelated)
        (self.root / "plain file").touch()
        (self.root / "empty marker" / ".git").mkdir(parents=True)
        for name in ("linked marker", "gitfile"):
            (self.root / name).mkdir()
        (self.root / "linked marker" / ".git").symlink_to(unrelated / ".git")
        (self.root / "gitfile" / ".git").write_text(f"gitdir: {unrelated / '.git'}\n")
        self.git(self.repo(self.root / "redirected"), "config", "core.worktree", str(unrelated))
        ambient = {"GIT_DIR": str(unrelated / ".git"), "GIT_WORK_TREE": str(unrelated)}
        with patch.dict(os.environ, ambient):
            found = discover(cfg)
        self.assertEqual(len(found), 1)
        project, = found.values()
        self.assertEqual(project.root, child)
        self.assertEqual(project.backend, self.parent.backend)
        self.assertIn("中文", project.name)
        self.assertNotIn(str(self.base), project.name)
        self.assertLessEqual(len(project.name), 40)
        self.assertEqual(found, {project.name: revalidate(cfg, project)})
        self.assertEqual(len(cfg.projects), 3)
        self.assertFalse(cfg.state.exists())
        self.assertFalse(cfg.agent.exists())
        fixture = self.base / "example.toml"
        fixture.write_text(
            f'owner_id=1\nagent_dir="{cfg.agent}"\n[[projects]]\nname="native"\npath="{child}"\n'
        )
        self.assertEqual(project.sessions, load(fixture).projects["native"].sessions)

    def test_excludes_private_ancestors_and_does_not_overwrite_names_or_sessions(self):
        cfg = replace(
            self.cfg, state=self.repo(self.root / "data"), agent=self.repo(self.root / "native"),
            codex_home=self.repo(self.root / "cli1"), agy_home=self.repo(self.root / "cli2"),
            config_file=self.repo(self.root / "settings") / "private.toml",
        )
        parent = replace(self.parent, sessions=self.repo(self.root / "logs") / "sessions")
        cfg = replace(cfg, projects={parent.name: parent})
        good = self.repo(self.root / "app")
        (self.root / "settings" / "private.toml").touch()
        project, = discover(cfg).values()
        self.assertEqual(project.root, good)
        other = self.base / "other"
        other.mkdir()
        for collision in (
            Project(project.name, other, self.base / "different"),
            Project("other", other, project.sessions),
        ):
            updated = replace(cfg, projects={**cfg.projects, collision.name: collision})
            self.assertEqual(discover(updated), {})
            with self.assertRaises(Refused):
                revalidate(updated, project)

    def test_names_are_short_stable_and_distinct_across_roots(self):
        second = replace(self.parent, name="B", root=self.base / "B", sessions=self.base / "B-log")
        cfg = replace(self.cfg, projects={self.parent.name: self.parent, second.name: second})
        for parent in cfg.projects.values():
            self.repo(parent.root / ("重复" * 22))
        found = discover(cfg)
        self.assertEqual(len(found), 2)
        self.assertTrue(all(len(p.name) <= 40 and p.name == n for n, p in found.items()))
        reversed_cfg = replace(cfg, projects=dict(reversed(cfg.projects.items())))
        self.assertEqual(discover(reversed_cfg), found)

    def test_changed_private_targets_and_noncanonical_roots(self):
        private = self.repo(self.root / "moved")
        kept = self.repo(self.root / "kept")
        self.cfg.state.symlink_to(private)
        self.assertEqual([p.root for p in discover(self.cfg).values()], [kept])
        self.root.rename(self.base / "prior")
        self.root.symlink_to(self.base / "prior")
        self.assertEqual(discover(self.cfg), {})

    def test_private_labels_and_redirected_native_sessions(self):
        self.repo(self.root / "control\nline")
        self.repo(self.root / "token=fixture")
        project, = discover(self.cfg).values()
        self.assertNotIn("fixture", project.name)
        project.sessions.parent.mkdir(parents=True)
        project.sessions.symlink_to(self.base)
        self.assertEqual(discover(self.cfg), {})
        with self.assertRaises(Refused):
            revalidate(self.cfg, project)

    async def test_rejects_unrelated_forged_or_changed_selections(self):
        child = self.repo(self.root / "inside", commit=True)
        unrelated = self.repo(self.base / "outside", commit=True)
        project, = discover(self.cfg).values()
        self.assertEqual(revalidate(self.cfg, self.parent), self.parent)  # plain configured project
        for fake in (
            replace(project, root=unrelated), replace(self.parent, root=unrelated),
            replace(project, name="different"), replace(project, backend="pi"),
            replace(project, sessions=self.cfg.state),
        ):
            with self.assertRaises(Refused):
                revalidate(self.cfg, fake)
            with self.assertRaises(Refused):
                await create_worktree(self.cfg, fake)
        child.rename(self.base / "old")
        child.symlink_to(unrelated)
        with self.assertRaises(Refused):
            revalidate(self.cfg, project)
        with self.assertRaises(Refused) as caught:
            await create_worktree(self.cfg, project)
        self.assertNotIn(str(self.base), str(caught.exception))
        self.assertEqual(self.git(unrelated, "branch", "--list"), "* main")
        child.unlink()
        self.repo(child, commit=True)
        with self.assertRaises(Refused):
            revalidate(self.cfg, project)

    async def test_checkout_from_head_ignores_index_local_changes_hooks_and_ambient_git(self):
        child = self.repo(self.root / "服务 甲;测试", commit=True)
        unrelated = await asyncio.to_thread(self.repo, self.base / "other", commit=True)
        tracked = child / "tracked"
        tracked.write_text("staged")
        self.git(child, "add", "tracked")
        tracked.write_text("unstaged")
        (child / "local").write_text("untracked")
        hooks = self.base / "hooks"
        hooks.mkdir()
        for name in ("post-checkout", "reference-transaction"):
            hook = hooks / name
            hook.write_text('#!/bin/sh\ntouch "$(dirname "$0")/called"\nexit 1\n')
            hook.chmod(0o700)
        self.git(child, "config", "core.hooksPath", str(hooks))
        self.git(child, "config", "submodule.recurse", "true")
        project, = (await asyncio.to_thread(discover, self.cfg)).values()
        before = self.git(child, "status", "--porcelain")
        with patch.dict(os.environ, {"GIT_INDEX_FILE": str(unrelated / ".git" / "index")}):
            tree = await create_worktree(self.cfg, project)
        self.assertFalse((hooks / "called").exists())
        self.assertFalse(tree.root.is_relative_to(child))
        self.assertFalse(tree.root.is_relative_to(self.cfg.state))
        self.assertTrue((tree.root / ".git").is_file())
        self.assertNotEqual(tree.sessions, project.sessions)
        self.assertEqual(tree.backend, project.backend)
        self.assertEqual(
            self.git(tree.root, "rev-parse", "HEAD"), self.git(child, "rev-parse", "HEAD")
        )
        self.assertNotEqual(self.git(tree.root, "branch", "--show-current"), "main")
        self.assertEqual((tree.root / "tracked").read_text(), "base")
        self.assertFalse((tree.root / "local").exists())
        self.assertEqual(self.git(tree.root, "status", "--porcelain"), "")
        self.assertEqual(self.git(child, "status", "--porcelain"), before)
        self.assertEqual(self.git(child, "show", ":tracked"), "staged")
        self.assertEqual(tracked.read_text(), "unstaged")
        self.assertEqual(self.git(unrelated, "status", "--porcelain"), "")
        self.git(child, "config", "--unset", "core.hooksPath")
        (tree.root / "tracked").write_text("new branch")
        await asyncio.to_thread(self.git, tree.root, "commit", "-qam", "worktree only")
        (tree.root / "local").write_text("new local")
        restarted = replace(self.cfg, projects=dict(self.cfg.projects))
        restored = await asyncio.to_thread(discover, restarted)
        self.assertEqual(restored, {p.name: p for p in (project, tree)})
        self.assertEqual(await asyncio.to_thread(revalidate, restarted, tree), tree)
        self.assertEqual(self.git(child, "show", "HEAD:tracked"), "base")
        self.assertEqual((child / "local").read_text(), "untracked")
        with self.assertRaises(Refused):
            await create_worktree(restarted, tree)

    async def test_configured_source_parallel_trees_and_no_clobber(self):
        self.repo(self.root, commit=True)
        first, second = await asyncio.gather(
            create_worktree(self.cfg, self.parent), create_worktree(self.cfg, self.parent),
        )
        self.assertNotEqual(first.root, second.root)
        self.assertNotEqual(first.name, second.name)
        self.assertNotEqual(
            self.git(first.root, "branch", "--show-current"),
            self.git(second.root, "branch", "--show-current"),
        )
        self.assertEqual(first.root.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(discover(self.cfg), {p.name: p for p in (first, second)})
        (first.root / "local").write_text("keep")
        self.assertFalse((second.root / "local").exists())
        with patch("pi_remote.workspaces.secrets.token_hex", return_value=first.root.name[3:]):
            with self.assertRaises(Refused):
                await create_worktree(self.cfg, self.parent)
        first.root.parent.chmod(0o755)
        self.assertEqual(discover(self.cfg), {})
        with self.assertRaises(Refused):
            await create_worktree(self.cfg, self.parent)
        self.assertEqual((first.root / "local").read_text(), "keep")

    async def test_no_recursive_submodule_checkout_or_local_filter_drivers(self):
        self.repo(self.root, commit=True)
        lib = self.repo(self.base / "合成依赖", commit=True)
        await asyncio.to_thread(
            self.git, self.root, "-c", "protocol.file.allow=always",
            "submodule", "add", "-q", str(lib), "lib",
        )
        (self.root / ".gitattributes").write_text("tracked filter=fixture\n")
        self.git(self.root, "add", ".gitattributes")
        self.git(self.root, "commit", "-qm", "synthetic gitlink")
        self.git(self.root, "config", "submodule.recurse", "true")
        tree = await create_worktree(self.cfg, self.parent)
        self.assertTrue((self.root / "lib" / "tracked").exists())
        self.assertFalse((tree.root / "lib" / "tracked").exists())
        self.git(self.root, "config", "filter.fixture.smudge", "touch filter-ran; cat")
        with self.assertRaises(Refused):
            await create_worktree(self.cfg, self.parent)
        self.assertFalse(list(self.base.rglob("filter-ran")))

    async def test_worktree_container_cannot_be_redirected(self):
        self.repo(self.root, commit=True)
        tree = await create_worktree(self.cfg, self.parent)
        container = tree.root.parent
        container.rename(self.base / "saved")
        unrelated = self.base / "unrelated"
        unrelated.mkdir(mode=0o700)
        container.symlink_to(unrelated)
        self.assertEqual(discover(self.cfg), {})
        with self.assertRaises(Refused):
            revalidate(self.cfg, tree)
        with self.assertRaises(Refused):
            await create_worktree(self.cfg, self.parent)
        self.assertEqual(list(unrelated.iterdir()), [])

    async def test_uncertain_result_does_not_publish_or_delete_tree(self):
        self.repo(self.root, commit=True)
        run = subprocess.run
        created = []

        def lose_result(argv, **kw):
            result = run(argv, **kw)
            if "worktree" in argv and "add" in argv:
                created.append(Path(argv[-2]))
                raise subprocess.TimeoutExpired(argv, 1, stderr=b"private Git diagnostic")
            return result

        with patch("pi_remote.workspaces.subprocess.run", side_effect=lose_result):
            with self.assertRaises(Refused) as caught:
                await create_worktree(self.cfg, self.parent)
        self.assertNotIn("private", str(caught.exception))
        self.assertNotIn(str(self.base), str(caught.exception))
        self.assertEqual(discover(self.cfg), {})
        self.assertEqual((created[0] / "tracked").read_text(), "base")
        self.assertIn(created[0].name, self.git(self.root, "branch", "--list"))

    async def test_unborn_head_and_redirected_metadata_cannot_create(self):
        self.repo(self.root)
        with self.assertRaises(Refused) as caught:
            await create_worktree(self.cfg, self.parent)
        self.assertNotIn(str(self.base), str(caught.exception))
        self.repo(self.root, commit=True)
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        (self.root / ".git" / "worktrees").symlink_to(elsewhere)
        with self.assertRaises(Refused):
            await create_worktree(self.cfg, self.parent)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual(self.git(self.root, "branch", "--list"), "* main")

    async def test_no_adoption_of_foreign_tree_or_tampered_gitfile(self):
        self.repo(self.root, commit=True)
        tree = await create_worktree(self.cfg, self.parent)
        foreign = tree.root.parent / "pi-0123456789ab"
        self.git(self.root, "worktree", "add", "-qb", foreign.name, str(foreign), "HEAD")
        foreign.chmod(0o700)
        self.assertEqual(discover(self.cfg), {tree.name: tree})
        (tree.root / ".git").write_bytes((foreign / ".git").read_bytes())
        self.assertEqual(discover(self.cfg), {})
        with self.assertRaises(Refused):
            revalidate(self.cfg, tree)
        self.assertTrue((foreign / "tracked").exists())
