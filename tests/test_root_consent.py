"""Exercise the run CLI without root privileges, a real token, or Telegram traffic."""

import io
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pi_remote import __main__ as cli


class Stream(io.StringIO):
    def __init__(self, text="", *, tty):
        super().__init__(text)
        self.tty = tty

    def isatty(self):
        return self.tty


class RootConsent(unittest.TestCase):
    def invoke(self, *flags, uid=0, answer="", tty=True, visible=True, interrupt=False):
        stdin, stderr = Stream(answer, tty=tty), Stream(tty=visible)
        if interrupt:
            stdin.readline = Mock(side_effect=KeyboardInterrupt)
        with (
            patch.object(cli.os, "geteuid", return_value=uid),
            patch.object(cli.os, "umask"),
            patch.object(cli.logging, "basicConfig"),
            patch.object(cli.sys, "stdin", stdin),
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
        else:
            load.assert_not_called()
            state.assert_not_called()
            telegram.assert_not_called()
            poll.assert_not_awaited()
        return code, stderr.getvalue(), stdin.tell()

    def test_non_root_does_not_prompt(self):
        self.assertEqual(self.invoke(uid=1000, tty=False, visible=False), (0, "", 0))

    def test_root_may_confirm_in_terminal(self):
        code, output, read = self.invoke(answer="ALLOW ROOT\n")
        self.assertEqual(code, 0)
        self.assertIn("警告", output)
        self.assertIn("ALLOW ROOT", output)
        self.assertGreater(read, 0)

    def test_root_wrong_empty_or_eof_never_starts(self):
        for answer in ("yes\n", "allow root\n", "ALLOW ROOT something\n", "\n", ""):
            with self.subTest(answer=answer):
                self.assertEqual(self.invoke(answer=answer)[0], 1)

    def test_pipes_and_hidden_prompt_do_not_grant_consent(self):
        for tty, visible in ((False, True), (True, False), (False, False)):
            with self.subTest(tty=tty, visible=visible):
                code, output, read = self.invoke(
                    answer="ALLOW ROOT\n", tty=tty, visible=visible
                )
                self.assertEqual(code, 1)
                self.assertEqual(read, 0)
                self.assertIn("--confirm-root", output)

    def test_root_interrupted_prompt_cancels(self):
        self.assertEqual(self.invoke(interrupt=True)[0], 1)

    def test_explicit_root_flag_works_without_terminal_for_one_invocation(self):
        code, output, read = self.invoke("--confirm-root", tty=False, visible=False)
        self.assertEqual(code, 0)
        self.assertIn("--confirm-root", output)
        self.assertEqual(read, 0)
        self.assertEqual(self.invoke(tty=False, visible=False)[0], 1)

    def test_abbreviated_confirmation_flag_is_not_accepted(self):
        with self.assertRaises(SystemExit) as err:
            self.invoke("--confirm-r", tty=False, visible=False)
        self.assertEqual(err.exception.code, 2)
