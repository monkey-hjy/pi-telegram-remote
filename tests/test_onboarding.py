"""离线验证启动配置和会话交接，不访问用户的 CLI、凭据或状态目录。"""

import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pi_remote import __main__ as cli
from pi_remote.config import Refused, load
from pi_remote.sessions import Catalog
from pi_remote.state import State
from tests.support import save

ROOT = Path(__file__).resolve().parents[1]
CLAUDE_FLAGS = (
    "--input-format --output-format stream-json --verbose --include-partial-messages "
    "--permission-mode --permission-prompt-tool --session-id --replay-user-messages"
)


class Onboarding(unittest.TestCase):
    def setUp(self):
        self.base = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="config tests "))
        ).resolve()
        self.project = self.base / "sample project"
        self.project.mkdir()
        self.path = self.base / "custom settings.toml"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.base),
                    "PI_REMOTE_CONFIG": str(self.path),
                },
                clear=True,
            )
        )
        self.enterContext(patch.object(cli.os, "umask"))
        self.enterContext(patch.object(cli.os, "geteuid", return_value=1000))
        self.enterContext(patch.object(cli.logging, "basicConfig"))

    def config(self, settings="", project_settings=""):
        self.path.write_text(
            f"allowed_user_ids = [10101]\n{settings}\n"
            f'[[projects]]\nname = "sample"\npath = "{self.project}"\n{project_settings}\n'
        )
        return load(self.path)

    def test_example_rejects_empty_allowlist_and_enables_only_selected_backend(self):
        example = (ROOT / "config.example.toml").read_text()
        with self.assertRaisesRegex(Refused, "allowed_user_ids"):
            load(ROOT / "config.example.toml")
        for engine in ("pi", "codex", "agy", "claude"):
            with self.subTest(engine=engine):
                self.path.write_text(
                    example.replace("allowed_user_ids = []", "allowed_user_ids = [101]")
                    .replace('backend = "pi"', f'backend = "{engine}"')
                    .replace("/srv/workspaces/demo", str(self.project))
                )
                self.assertEqual(load(self.path).backends, (engine,))

    def test_only_explicit_backends_are_enabled(self):
        cfg = self.config(
            'backend = "cc"\npi_bin = "pi"\nagent_dir = "~/.pi/agent"\n[codex]\nbin = "codex"',
            'backend = "gemini"',
        )
        self.assertEqual(cfg.backends, ("claude", "agy"))
        cfg = self.config('backends = ["cc", "claude", "pi"]')
        self.assertEqual(cfg.backends, ("claude", "pi"))
        self.assertEqual(cfg.backend, "claude")
        with self.assertRaisesRegex(Refused, "backends"):
            self.config('backend = "codex"\nbackends = ["pi"]')
        with self.assertRaisesRegex(Refused, "backends"):
            self.config('backends = ["pi"]', 'backend = "cc"')

    def test_permission_defaults_and_explicit_overrides(self):
        cfg = self.config()
        self.assertEqual(cfg.codex_approval_policy, "on-request")
        self.assertEqual(cfg.codex_sandbox, "workspace-write")
        self.assertFalse(cfg.agy_skip_permissions)
        self.assertEqual(cfg.claude_permission_mode, "default")
        cfg = self.config("""
backends = ["claude", "codex", "agy"]
[claude]
bin = "~/custom bin/claude"
permission_mode = "bypassPermissions"
[codex]
sandbox = "danger-full-access"
approval_policy = "never"
[agy]
skip_permissions = true
""")
        self.assertEqual(cfg.claude, str(self.base / "custom bin/claude"))
        self.assertEqual(cfg.claude_permission_mode, "bypassPermissions")
        self.assertEqual(cfg.codex_sandbox, "danger-full-access")
        self.assertEqual(cfg.codex_approval_policy, "never")
        self.assertTrue(cfg.agy_skip_permissions)
        with self.assertLogs(level="WARNING") as log:
            cli._warn_permissions(cfg)
        self.assertEqual(len(log.records), 3)

    def test_config_rejects_ambiguous_and_invalid_values(self):
        for setting in (
            'agy_skip_permissions = "false"',
            "[agy]\nskip_permissions = 0",
            'agy_extra_args = ["--app-data-dir", "profile"]',
            'agy_extra_args = ["--dangerously-skip-permissions"]',
            '[gemini]\nextra_args = ["--app-data-dir=profile"]',
            'claude_permission_mode = "unknown"',
            "codex_approval_policy = false",
            'codex_sandbox = ""',
            "state_dir = 1",
            f"owner_id = {2**52}",
            'claude_bin = "./bin/claude"',
            'pi = "hidden"',
            "backends = []",
        ):
            with self.subTest(setting=setting), self.assertRaises(Refused):
                self.config(setting)
        for invalid in ("projects = 1", "projects = [false]", '[[projects]]\nname = "missing"'):
            self.path.write_text(f"owner_id = 101\n{invalid}")
            with self.assertRaisesRegex(Refused, "projects"):
                load(self.path)

    def test_invalid_config_fails_before_starting_cli_or_creating_state(self):
        for contents, reason in (
            (None, "未找到配置文件"),
            ("owner_id = 101", "至少配置一个项目"),
            (
                'owner_id = 101\n[[projects]]\nname = "private-project"\npath = "~/missing"',
                "第 1 个项目",
            ),
        ):
            with (
                self.subTest(reason=reason),
                patch.object(cli.subprocess, "run") as run,
                patch.object(cli, "State") as state,
                redirect_stderr(io.StringIO()) as err,
            ):
                if contents:
                    self.path.write_text(contents)
                self.assertEqual(cli.main(["doctor"]), 1)
                self.assertEqual(cli.main(["run"]), 1)
                self.assertIn(reason, err.getvalue())
                self.assertNotIn(str(self.path), err.getvalue())
                self.assertNotIn("private-project", err.getvalue())
                run.assert_not_called()
                state.assert_not_called()

    def test_doctor_and_run_use_same_custom_config_without_disclosing_details(self):
        binary = self.base / "stub cli"
        binary.write_text(
            "#!/bin/sh\n"
            'test -z "$TELEGRAM_BOT_TOKEN$PI_REMOTE_CONFIG" || exit 1\n'
            'case "$1" in\n'
            f'  --help) echo "{CLAUDE_FLAGS}" ;;\n'
            '  --version) echo "1.2.3 private-diagnostic" ;;\n'
            "  *) exit 1 ;;\n"
            "esac\n"
        )
        binary.chmod(0o700)
        cfg = self.config(
            f'backend = "claude"\nclaude_bin = "{binary}"\nbot_token = "202:dummy"\n'
            'pi_extra_args = ["private-argument"]'
        )
        os.environ["TELEGRAM_BOT_TOKEN"] = "303:unused"
        with (
            redirect_stdout(io.StringIO()) as output,
            patch.object(cli, "_poll", AsyncMock()) as poll,
        ):
            self.assertEqual(cli.main(["doctor"]), 0)
            self.assertFalse(cfg.state.exists())
            self.assertEqual(cli.main(["run"]), 0)
            self.assertEqual(poll.await_args.args[0], cfg)
            self.assertEqual(poll.await_args.args[2].bot_id, 202)
            os.environ["PI_REMOTE_CONFIG"] = str(self.base / "missing")
            self.assertEqual(cli.main(["--config", str(self.path), "doctor"]), 0)
        self.assertIn("Claude 1.2.3", output.getvalue())
        for private in (
            "10101",
            "202:dummy",
            "303:unused",
            "private-diagnostic",
            "private-argument",
        ):
            self.assertNotIn(private, output.getvalue())
            self.assertNotIn(private, repr(cfg))
        self.assertNotIn(str(self.base), output.getvalue())

    def test_doctor_uses_native_config_dirs_and_omits_extra_args(self):
        cfg = self.config('backends = ["pi", "codex", "agy"]\ncodex_extra_args = ["do-not-log"]')
        help_text = " ".join([*cli.REQUIRED_FLAGS, "--stdio", "1.2.3"])
        with (
            patch.object(cli, "_run_info", return_value=help_text) as probe,
            redirect_stdout(io.StringIO()) as output,
        ):
            cli.doctor(cfg)
        self.assertEqual(probe.call_count, 6)
        for call in probe.call_args_list:
            args, env = call.args[0], call.kwargs["env"]
            self.assertNotIn("do-not-log", args)
            if args[0] == "pi":
                self.assertEqual(env["PI_CODING_AGENT_DIR"], str(cfg.agent))
            if args[0] == "codex":
                self.assertEqual(env["CODEX_HOME"], str(cfg.codex_home))
        self.assertNotIn("do-not-log", output.getvalue())

    def test_prompt_token_requires_explicit_opt_in_and_no_terminal_echo(self):
        cfg = self.config('backend = "claude"')
        with (
            patch.object(cli.sys, "stdin") as stdin,
            patch.object(cli.sys, "stderr") as stderr,
            patch.object(cli.getpass, "getpass", return_value="202:temporary") as prompt,
            patch.object(cli, "_poll", AsyncMock()) as poll,
        ):
            stdin.isatty.return_value = False
            stderr.isatty.return_value = True
            with self.assertRaises(Refused):
                cli.configured_telegram(cfg, prompt_token=True)
            stdin.isatty.return_value = True
            with self.assertRaises(Refused):
                cli.configured_telegram(cfg)
            prompt.assert_not_called()
            self.assertEqual(cli.main(["run", "--prompt-token"]), 0)
            prompt.assert_called_once()
            self.assertEqual(poll.await_args.args[2].bot_id, 202)
            self.assertNotIn("TELEGRAM_BOT_TOKEN", os.environ)
            prompt.side_effect = lambda _: warnings.warn("unsafe input", cli.getpass.GetPassWarning)
            with self.assertRaisesRegex(Refused, "安全读取"):
                cli.configured_telegram(cfg, prompt_token=True)
            os.environ["TELEGRAM_BOT_TOKEN"] = "303:fixture"
            self.assertEqual(cli.configured_telegram(cfg, prompt_token=True).bot_id, 303)

    def test_doctor_rejects_incompatible_cli_and_invalid_local_setup(self):
        pi = self.config()
        pi_flags = " ".join(cli.REQUIRED_FLAGS).replace("--mode", "--model")
        with (
            patch.object(cli, "_run_info", return_value=pi_flags),
            self.assertRaisesRegex(Refused, "--mode"),
        ):
            cli.doctor(pi)
        cfg = self.config('backend = "claude"')
        with (
            patch.object(cli, "_run_info", return_value="--input-format"),
            self.assertRaisesRegex(Refused, "--output-format"),
        ):
            cli.doctor(cfg)
        with patch.object(cli, "_run_info", side_effect=FileNotFoundError("private path")):
            with self.assertRaisesRegex(Refused, "Claude CLI") as rejected:
                cli.doctor(cfg)
            self.assertNotIn("private path", str(rejected.exception))
        with (
            patch.object(cli, "_run_info", return_value=CLAUDE_FLAGS),
            redirect_stdout(io.StringIO()),
        ):
            os.environ["TELEGRAM_BOT_TOKEN"] = "10101:dummy"
            with self.assertRaisesRegex(Refused, "Bot"):
                cli.doctor(cfg)
            cfg.state.mkdir(parents=True)
            cfg.state.chmod(0o755)
            with self.assertRaisesRegex(Refused, "0700"):
                cli.doctor(cfg)

    def test_unusable_private_state_directory_rejected_by_doctor_and_runtime(self):
        cfg = self.config()
        cfg.state.mkdir(parents=True)
        cfg.state.chmod(0o500)
        self.addCleanup(cfg.state.chmod, 0o700)
        with patch.object(cli, "_check_cli") as probe, redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(Refused, "0700"):
                cli.doctor(cfg)
            probe.assert_not_called()
        with self.assertRaisesRegex(Refused, "0700"):
            State(cfg.state)
        self.assertFalse((cfg.state / "bridge.sqlite3").exists())

    def test_unsupported_claude_commands_never_start_pi_or_claim_a_session(self):
        cfg = self.config('backend = "claude"')
        with patch.object(cli.subprocess, "run") as run, patch.object(cli, "State") as state:
            for args in (
                ["desktop", "sample"],
                ["desktop", "sample", "--backend", "cc"],
                ["handoff", "sample", "sid", "--confirm-closed"],
                ["sessions"],
                ["sessions", "--backend", "claude"],
            ):
                with self.subTest(args=args), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(cli.main(args), 1)
                    self.assertIn("Claude 暂不支持", err.getvalue())
            state.assert_not_called()
            with self.assertRaisesRegex(Refused, "Claude"):
                cli.desktop(cfg, state, cfg.projects["sample"])
            state.lease.assert_not_called()
            run.assert_not_called()

    def test_desktop_grants_only_one_unambiguous_new_session(self):
        previous, first, second = (SimpleNamespace(sid=s) for s in ("old", "one", "two"))
        for engine in ("agy", "codex"):
            cfg = self.config(f'backend = "{engine}"')
            for new in ([first], [first, second]):
                with (
                    self.subTest(engine=engine, count=len(new)),
                    patch.object(cli, "_list_sessions", side_effect=[[previous], [previous, *new]]),
                    patch.object(
                        cli.subprocess, "run", return_value=SimpleNamespace(returncode=0)
                    ) as run,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    state = MagicMock()
                    os.environ["TELEGRAM_BOT_TOKEN"] = "202:dummy"
                    cli.desktop(cfg, state, cfg.projects["sample"])
                    self.assertNotIn("TELEGRAM_BOT_TOKEN", run.call_args.kwargs["env"])
                    self.assertNotIn("PI_REMOTE_CONFIG", run.call_args.kwargs["env"])
                    argv = run.call_args.args[0]
                    self.assertNotIn("--dangerously-skip-permissions", argv)
                    if engine == "codex":
                        self.assertIn(cfg.codex_sandbox, argv)
                        self.assertIn(cfg.codex_approval_policy, argv)
                    if len(new) == 1:
                        state.grant.assert_called_once_with(first)
                    else:
                        state.grant.assert_not_called()
                        self.assertIn("未自动交接", output.getvalue())

    def test_desktop_rejects_unsupported_agy_dir_before_claim(self):
        cfg = self.config('backend = "agy"\nagy_home = "~/.gemini/custom"')
        state = MagicMock()
        with patch.object(cli, "Catalog") as catalog, patch.object(cli.subprocess, "run") as run:
            catalog.return_value.by_id.return_value = SimpleNamespace(sid="id", backend="agy")
            run.return_value = SimpleNamespace(stdout=b"no data option", stderr=b"")
            with self.assertRaisesRegex(Refused, "自定义数据目录"):
                cli.desktop(cfg, state, cfg.projects["sample"], "id")
            state.claim.assert_not_called()
            self.assertEqual(run.call_args.args[0], [cfg.agy, "--help"])

    def test_pi_desktop_preserves_release_on_exec_failure_and_rechecks_after_exit(self):
        cfg = self.config(project_settings='session_dir = "~/sessions"')
        state = State(cfg.state)
        self.addCleanup(state.db.close)
        project = cfg.projects["sample"]
        save(project, sid="test-session")
        item = Catalog().by_id(project, "test-session", cfg=cfg)
        state.grant(item)

        def run_cli(argv, **kwargs):
            self.assertTrue(state.busy(project.root))
            self.assertFalse(state.released(item))
            self.assertEqual(argv[-2:], ["--session", str(item.file)])
            self.assertEqual(kwargs["env"]["PI_CODING_AGENT_DIR"], str(cfg.agent))
            with item.file.open("a") as stream:
                stream.write("\n")
            return SimpleNamespace(returncode=0)

        with patch.object(cli.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            run.side_effect = FileNotFoundError
            with self.assertRaisesRegex(Refused, "无法启动 Pi"):
                cli.desktop(cfg, state, project, item.sid)
            self.assertTrue(state.released(item))
            run.side_effect = run_cli
            cli.desktop(cfg, state, project, item.sid)
            self.assertFalse(state.busy(project.root))
            self.assertFalse(state.released(item))
            updated = Catalog().by_id(project, item.sid, cfg=cfg)
            self.assertTrue(state.released(updated))
            run.side_effect = None
            run.return_value = SimpleNamespace(returncode=1)
            with self.assertRaisesRegex(Refused, "未正常退出"):
                cli.desktop(cfg, state, project, item.sid)
            self.assertFalse(state.released(updated))

    def test_mac_launcher_uses_same_config_path_for_every_step(self):
        folder = self.base / "checkout dir"
        folder.mkdir()
        launcher = folder / "start-mac.command"
        shutil.copyfile(ROOT / launcher.name, launcher)
        stub = self.base / "python3.12"
        stub.write_text(f"""#!/bin/sh
case "$1" in
    -I) exec {shlex.quote(sys.executable)} "$@" ;;
    -m) [ "$4" = "$EXPECTED" ] || exit 21
        [ "$5" = doctor ] || [ "$6" = --prompt-token ] || exit 20
        echo "step=$5" ;;
    *) exit 22 ;;
esac
""")
        stub.chmod(0o700)
        self.path.touch()
        default = folder / "config.toml"
        default.touch()
        for path, args in (
            ("", []),
            (self.path.name, []),
            (str(self.path), []),
            ("~/" + self.path.name, ["--richcheck"]),
        ):
            with self.subTest(path=path):
                result = subprocess.run(
                    ["/bin/sh", str(launcher), *args],
                    cwd=self.base,
                    env={
                        "PATH": f"{self.base}:/bin:/usr/bin",
                        "HOME": str(self.base),
                        "EXPECTED": str(self.path if path else default),
                        "PI_REMOTE_CONFIG": path,
                    },
                    text=True,
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                steps = [line for line in result.stdout.splitlines() if line.startswith("step=")]
                self.assertEqual(steps, ["step=richcheck"] if args else ["step=doctor", "step=run"])
        for args in (["--richcheck", "extra"], ["--invalid"]):
            result = subprocess.run(
                ["/bin/sh", str(launcher), *args],
                cwd=self.base,
                env={"PATH": "/bin:/usr/bin"},
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("用法", result.stderr)
