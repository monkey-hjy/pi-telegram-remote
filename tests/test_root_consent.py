"""root 执行必须显式确认，普通用户启动不要求交互。"""

import io
import unittest
from unittest.mock import AsyncMock, patch

from pi_remote import __main__ as cli


class RootStartup(unittest.TestCase):
    def invoke(self, *flags, uid=0):
        stderr = io.StringIO()
        with (
            patch.dict(cli.os.environ, {"PI_REMOTE_CONFIG": ""}),
            patch.object(cli.os, "geteuid", return_value=uid),
            patch.object(cli.os, "umask"),
            patch.object(cli.logging, "basicConfig"),
            patch.object(cli.sys, "stderr", stderr),
            patch.object(cli, "load") as load,
            patch.object(cli, "State") as state,
            patch.object(cli, "configured_telegram") as telegram,
            patch.object(cli, "_poll", new_callable=AsyncMock) as poll,
        ):
            code = cli.main(["run", *flags])
        if code == 0:
            load.assert_called_once_with("config.toml")
            telegram.assert_called_once_with(load.return_value, prompt_token=False)
            poll.assert_awaited_once_with(
                load.return_value, state.return_value, telegram.return_value
            )
            state.return_value.db.close.assert_called_once()
        else:
            load.assert_not_called()
            telegram.assert_not_called()
            state.assert_not_called()
            poll.assert_not_awaited()
        return code, stderr.getvalue()

    def test_non_root_starts_quietly(self):
        self.assertEqual(self.invoke(uid=1000), (0, ""))

    def test_root_requires_confirmation_before_loading_config(self):
        code, output = self.invoke(uid=0)
        self.assertEqual(code, 1)
        self.assertIn("--confirm-root", output)

    def test_confirm_root_flag_starts_with_notice(self):
        code, output = self.invoke("--confirm-root", uid=0)
        self.assertEqual(code, 0)
        self.assertIn("root", output)

    def test_abbreviated_confirmation_flag_is_not_accepted(self):
        with self.assertRaises(SystemExit) as err:
            self.invoke("--confirm-r", uid=0)
        self.assertEqual(err.exception.code, 2)

    def test_desktop_root_requires_explicit_confirmation(self):
        with (
            patch.object(cli.os, "geteuid", return_value=0),
            patch.object(cli.os, "umask"),
            patch.object(cli.logging, "basicConfig"),
            patch.object(cli.sys, "stderr", io.StringIO()) as stderr,
            patch.object(cli, "load") as load,
            patch.object(cli, "State") as state,
            patch.object(cli, "desktop") as desktop,
        ):
            cfg = load.return_value
            cfg.backends = ("pi",)
            cfg.projects = {"demo": object()}
            args = ["desktop", "demo", "--backend", "pi"]
            self.assertEqual(cli.main(args), 1)
            self.assertIn("--confirm-root", stderr.getvalue())
            desktop.assert_not_called()
            state.assert_not_called()
            self.assertEqual(cli.main([*args, "--confirm-root"]), 0)
            desktop.assert_called_once()
