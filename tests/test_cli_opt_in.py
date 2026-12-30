"""Test integration-test opt-ins without invoking a CLI or a real account."""

import os
import unittest
from unittest.mock import patch

from tests.support import requires_cli


class IntegrationOptIn(unittest.TestCase):
    def test_installed_cli_alone_never_enables_real_tests(self):
        for switches in (
            {},
            {"PI_REMOTE_TEST_REAL_QUOTA": "1"},
            {"PI_REMOTE_TEST_REAL_CLI": "0"},
        ):
            with (
                self.subTest(switches=switches),
                patch.dict(os.environ, switches, clear=True),
                patch("shutil.which", return_value="fixture") as lookup,
            ):
                with self.assertRaisesRegex(
                    unittest.SkipTest, "PI_REMOTE_TEST_REAL_CLI"
                ):
                    requires_cli("agy")(lambda: None)()
                with self.assertRaisesRegex(
                    unittest.SkipTest, "PI_REMOTE_TEST_REAL_CLI"
                ):
                    requires_cli("agy", quota=True)(lambda: None)()
                lookup.assert_not_called()

    def test_quota_requires_an_additional_switch_and_a_cli(self):
        with (
            patch.dict(os.environ, {"PI_REMOTE_TEST_REAL_CLI": "1"}, clear=True),
            patch("shutil.which", return_value="fixture") as lookup,
        ):
            self.assertTrue(requires_cli("agy")(lambda: True)())
            with self.assertRaisesRegex(unittest.SkipTest, "PI_REMOTE_TEST_REAL_QUOTA"):
                requires_cli("agy", quota=True)(lambda: None)()
            os.environ["PI_REMOTE_TEST_REAL_QUOTA"] = "1"
            self.assertTrue(requires_cli("agy", quota=True)(lambda: True)())
            lookup.return_value = None
            with self.assertRaisesRegex(unittest.SkipTest, "not installed"):
                requires_cli("agy", quota=True)(lambda: None)()
