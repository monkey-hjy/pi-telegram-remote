"""Release checks must fail closed on incomplete source archives or test discovery."""

import hashlib
import io
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from scripts import check_privacy, check_release


class PrivacyChecks(unittest.TestCase):
    def test_binary_files_require_review_even_if_they_decode_as_text(self):
        for data in (b"sample\x00data", b"\xff"):
            self.assertEqual(list(check_privacy.findings(data)), [(0, "binary-review-required")])

    def test_literal_authorization_headers_and_templates(self):
        secret = "s" * 16
        for header in (
            f"Authorization: Bearer {secret}.payload.signature",
            f'''"Authorization": "Basic {secret}=="''',
            f"'AUTHORIZATION' = 'basic\t{secret}'",
        ):
            self.assertEqual(list(check_privacy.findings(header.encode())), [(1, "authorization")])
        for template in (
            "Authorization: Bearer $TOKEN",
            '"Authorization": "Basic " + value',
            "Authorization: Basic {encoded_credentials}",
            "Authorization: Bearer <your-token>",
            "Basic authentication and Bearer tokens",
        ):
            self.assertEqual(list(check_privacy.findings(template.encode())), [])

    def test_ids_in_quoted_fields_and_later_array_entries(self):
        user_id = "7" * 9
        source = f'''owner_id = "{user_id}"
"owner_id": '{user_id}'
allowed_user_ids = [101, 202, {user_id}]
"allowed_user_ids": [101, "{user_id}"]
allowed_user_ids = [
    101, # ] comment
    '{user_id}',
    {user_id[:3]}_{user_id[3:]},
]
'''
        self.assertEqual(
            list(check_privacy.findings(source.encode())),
            [(n, "personal-id") for n in (1, 2, 3, 4, 7, 8)],
        )

    def test_non_ids_outside_allowlist_or_in_comments(self):
        number = "7" * 9
        source = f'''owner_id = 101
other_owner_id = {number}
allowed_user_ids = [
    1, 2, 3, # {number}
    4, 5, 6,
]
{number}
{{"allowed_user_ids": [], "times": [1, {number}]}}
'''
        self.assertEqual(list(check_privacy.findings(source.encode())), [])

    def test_home_directories_include_unicode_names(self):
        for root, user in (("Users", "测试用户"), ("home", "élève"), ("Users", "例 子")):
            path = f'path = "/{root}/{user}/work"'
            self.assertEqual(list(check_privacy.findings(path.encode())), [(1, "user-directory")])
        for user in ("piagent", "user", "$USER", "<username>"):
            self.assertEqual(list(check_privacy.findings(f"/home/{user}/work".encode())), [])

    def test_malformed_example_cannot_pass(self):
        for invalid in (b"\xff", b"bot_token =", b'bot_token = ""\nallowed_user_ids = []\ntelegram = 0'):
            self.assertFalse(check_privacy.check_example(invalid))

    def test_cli_reports_only_locations_and_skips_private_file_contents(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="privacy fixture ")))
        scanner = root / "scripts" / "check_privacy.py"
        scanner.parent.mkdir()
        shutil.copy2(check_privacy.__file__, scanner)
        (root / "config.example.toml").write_text('bot_token = ""\nallowed_user_ids = []')
        secret = "synthetic" * 2
        content = f"\nAuthorization: Bearer {secret}"
        (root / "bad.txt").write_text(content)
        (root / "config.toml").write_text(content)
        result = subprocess.run(
            [sys.executable, "-I", str(scanner)], cwd=root, text=True, capture_output=True, timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertIn("bad.txt:2: authorization", result.stderr)
        self.assertIn("config.toml: excluded", result.stderr)
        self.assertIn("2 findings", result.stdout)


class ReleaseChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="release fixture ")))

    def test_only_named_artifacts_are_saved_and_previous_checks_are_preserved(self):
        output = self.root / "new release"
        artifact = self.root / "example.whl"
        artifact.write_bytes(b"sample")
        (self.root / "local.log").touch()
        check_release.save_distribution(output, [artifact])
        self.assertEqual({p.name for p in output.iterdir()}, {artifact.name, "SHA256SUMS"})
        self.assertEqual((output / "SHA256SUMS").read_text(),
                         f"{hashlib.sha256(b'sample').hexdigest()}  {artifact.name}\n")
        artifact.write_bytes(b"another version")
        with self.assertRaisesRegex(SystemExit, "already exists"):
            check_release.save_distribution(output, [artifact])
        self.assertEqual((output / artifact.name).read_bytes(), b"sample")

    def test_packaging_fixtures_exercise_private_paths(self):
        for name in check_release.PRIVATE_FIXTURES:
            with self.subTest(name=name):
                self.assertTrue(check_privacy.private_path(name))
                self.assertNotIn(name, check_release.REQUIRED | check_release.ASSETS)

    def test_unexpected_duplicate_and_missing_sdist_files_are_rejected(self):
        archive = self.root / "fixture.tar.gz"
        for index, names in enumerate((("code.py", "config.toml"), ("code.py", "code.py"), ())):
            with self.subTest(names=names):
                with tarfile.open(archive, "w:gz") as tar:
                    for name in names:
                        member = tarfile.TarInfo(f"fixture/{name}")
                        member.size = 1
                        tar.addfile(member, io.BytesIO(b"x"))
                dest = self.root / str(index)
                with self.assertRaisesRegex(SystemExit, "(Unexpected|Missing) sdist"):
                    check_release.unpack_sdist(archive, dest, {"code.py"})
                self.assertFalse((dest / "config.toml").exists())

    def test_missing_empty_and_all_skipped_tests_cannot_pass(self):
        runner = self.root / "scripts" / "check_release.py"
        runner.parent.mkdir()
        shutil.copy2(check_release.__file__, runner)
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "__init__.py").touch()
        skipped = """import unittest

@unittest.skip("skip")
class Tests(unittest.TestCase):
    def test_one(self):
        pass
"""
        for body, error in (
            (None, "Incomplete test discovery"),
            ("", "Incomplete test discovery"),
            (skipped, "No tests ran"),
        ):
            with self.subTest(body=body):
                if body is not None:
                    (tests / "test_one.py").write_text(body)
                result = subprocess.run(
                    [sys.executable, "-I", str(runner), "--tests-only"],
                    cwd=self.root,
                    text=True,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
