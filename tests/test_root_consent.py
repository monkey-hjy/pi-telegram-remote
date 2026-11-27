"""验证 root 与普通用户启动行为：不再阻塞要求输入 ALLOW ROOT，保留 --confirm-root 兼容。"""

import io
import unittest
from unittest.mock import AsyncMock, patch

from pi_remote import __main__ as cli


class RootStartup(unittest.TestCase):
    def invoke(self, *flags, uid=0):
        stderr = io.StringIO()
        with (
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
            telegram.assert_called_once_with(load.return_value)
            poll.assert_awaited_once_with(
                load.return_value, state.return_value, telegram.return_value
            )
            state.return_value.db.close.assert_called_once()
        return code, stderr.getvalue()

    def test_non_root_starts_quietly(self):
        self.assertEqual(self.invoke(uid=1000), (0, ""))

    def test_root_starts_directly_with_notice(self):
        code, output = self.invoke(uid=0)
        self.assertEqual(code, 0)
        self.assertIn("root", output)

    def test_legacy_confirm_root_flag_still_accepted(self):
        code, output = self.invoke("--confirm-root", uid=0)
        self.assertEqual(code, 0)
        self.assertIn("root", output)

    def test_abbreviated_confirmation_flag_is_not_accepted(self):
        with self.assertRaises(SystemExit) as err:
            self.invoke("--confirm-r", uid=0)
        self.assertEqual(err.exception.code, 2)
