"""Check a clean source tree, its sdist and an installed wheel without publishing."""

import argparse
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import venv
import zipfile
from contextlib import redirect_stdout
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = {"pi_remote/public-summary.ts", "pi_remote/tools.ts", "pi_remote/status.html", "pi_remote/center.html",
          "pi_remote/miniapp.html", "pi_remote/miniapp.css", "pi_remote/miniapp.js"}
REQUIRED = {
    "pyproject.toml",
    "MANIFEST.in",
    "LICENSE",
    "README.md",
    "README.en.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "开源推进计划.md",
    "config.example.toml",
    "start-mac.command",
    "deploy/pi-telegram-remote.service.example",
    "examples/mac-smoke/验收样例.md",
    "AGENTS.md",
    "docs/release-checks.md",
    "docs/native-workspace.md",
    "docs/native-development.md",
    "docs/native-acceptance.md",
    "docs/topic-development.md",
    "docs/topic-replay.md",
    "scripts/benchmark.py",
    "scripts/check_center.cjs",
    "scripts/check_miniapp.cjs",
    "deploy/miniapp.nginx.conf",
    "deploy/miniapp.service.conf",
    "deploy/miniapp-renew",
    "scripts/check_privacy.py",
    "scripts/check_release.py",
    "tests/__init__.py",
    "tests/support.py",
}
SDIST_METADATA = {"PKG-INFO", "setup.cfg"} | {
    f"pi_telegram_remote.egg-info/{name}"
    for name in (
        "PKG-INFO",
        "SOURCES.txt",
        "dependency_links.txt",
        "entry_points.txt",
        "top_level.txt",
    )
}
WHEEL_METADATA = {
    "METADATA",
    "WHEEL",
    "RECORD",
    "top_level.txt",
    "entry_points.txt",
    "licenses/LICENSE",
}
PRIVATE_FIXTURES = (
    "config.toml",
    "config.local.toml",
    ".env",
    ".state/session.sqlite3",
    "artifacts/run.jsonl",
    "deploy/bot.env",
    "pi_remote/config.toml",
    "pi_remote/sessions/output.jsonl",
    "tests/debug.log",
)


def check(condition, description):
    if not condition:
        raise SystemExit(description)


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def run_tests(work):
    # Only temporary homes and fake Agent binaries are available, even on a developer laptop.
    marker = work / "unexpected-cli"
    for name in ("pi", "codex", "agy", "claude"):
        stub = work / name
        stub.write_text(f"#!/bin/sh\necho invoked >> {shlex.quote(str(marker))}\nexit 1\n")
        stub.chmod(0o700)
    os.environ.clear()
    os.environ.update(
        HOME=str(work),
        TMPDIR=str(work),
        PATH=f"{work}:{os.defpath}",
        PI_REMOTE_CONFIG=str(work / "unused config.toml"),
    )
    tempfile.tempdir = str(work)
    os.chdir(ROOT)
    with redirect_stdout(sys.stderr):
        suite = unittest.defaultTestLoader.discover(".")
        modules = {case.__class__.__module__ for case in cases(suite)}
        expected = {f"tests.{p.stem}" for p in (ROOT / "tests").glob("test_*.py")}
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    check(result.wasSuccessful(), "Offline tests failed")
    check(
        expected and expected <= modules,
        f"Incomplete test discovery: {sorted(expected - modules)}",
    )
    check(result.testsRun > len(result.skipped), "No tests ran")
    check(
        all("PI_REMOTE_TEST_REAL_CLI=1" in reason for _, reason in result.skipped),
        "Unexpected skipped test",
    )
    check(not marker.exists(), "A test attempted to run an installed CLI")
    print(f"{result.testsRun} tests, {len(result.skipped)} skipped")


def unpack_sdist(archive, project, files):
    """Extract only known regular files and reject links, duplicates and private extras."""
    prefix = archive.name.removesuffix(".tar.gz") + "/"
    allowed = files | SDIST_METADATA
    with tarfile.open(archive) as tar:
        for entry in tar:
            if entry.isdir():
                continue
            name = entry.name.removeprefix(prefix)
            check(
                entry.isfile() and name in allowed and entry.name.startswith(prefix),
                f"Unexpected sdist member: {entry.name}",
            )
            allowed.remove(name)
            dest = project / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(entry) as source:
                dest.write_bytes(source.read())
            dest.chmod(entry.mode & 0o755)
    check(not (files & allowed), f"Missing sdist files: {sorted(files & allowed)}")


def save_distribution(output, artifacts):
    """Save the exact checked files, without overwriting an earlier build."""
    try:
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
    except FileExistsError:
        raise SystemExit("Output directory already exists. Choose a new directory.") from None
    sums = []
    for artifact in artifacts:
        dest = output / artifact.name
        with artifact.open("rb") as src, dest.open("xb") as target:
            shutil.copyfileobj(src, target)
        with dest.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        sums.append(f"{digest}  {dest.name}\n")
    with (output / "SHA256SUMS").open("x", encoding="ascii") as manifest:
        manifest.writelines(sums)


def check_distribution(work, output=None):
    # Stage only the intended public files. Never copy a checkout's config.toml or build caches.
    src = work / "source"
    package = ASSETS | {p.relative_to(ROOT).as_posix() for p in (ROOT / "pi_remote").glob("*.py")}
    files = package | REQUIRED | {p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").glob("test_*.py")}
    for name in sorted(files):
        original = ROOT / name
        check(
            original.is_file() and original.resolve() == original,
            f"Missing or linked file: {name}",
        )
        target = src / name
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(original, target)

    def test(root):
        return subprocess.check_output(
            [sys.executable, "-I", "scripts/check_release.py", "--tests-only"],
            cwd=root,
            text=True,
        ).strip()

    summary = test(src)
    # Challenge the actual manifest in the temporary copy, after tests have run.
    # The exact sdist and wheel file lists below must reject any of these extras.
    for name in PRIVATE_FIXTURES:
        fixture = src / name
        fixture.parent.mkdir(exist_ok=True, parents=True)
        with fixture.open("xb") as stream:
            stream.write(b"# Synthetic private file for release checks\n")

    # By default build creates the wheel from the generated sdist. Build tools must be preinstalled.
    dist = work / "dist"
    subprocess.run(
        [sys.executable, "-I", "-m", "build", "--no-isolation", "--outdir", dist],
        cwd=src,
        check=True,
    )
    (archive,) = dist.glob("*.tar.gz")
    (wheel,) = dist.glob("*.whl")
    project = work / "unpacked"
    unpack_sdist(archive, project, files)
    for name in files:
        check(
            (project / name).read_bytes() == (src / name).read_bytes(),
            f"Changed sdist file: {name}",
        )
    check(
        os.access(project / "start-mac.command", os.X_OK),
        "Mac launcher is not executable",
    )
    subprocess.run([sys.executable, "-I", "scripts/check_privacy.py"], cwd=project, check=True)
    check(test(project) == summary, "Different test counts in source and sdist")
    with zipfile.ZipFile(wheel) as z:
        prefix = archive.name.removesuffix(".tar.gz") + ".dist-info/"
        expected = package | {prefix + name for name in WHEEL_METADATA}
        contents = z.namelist()
        check(
            sorted(contents) == sorted(expected),
            f"Unexpected wheel contents: {sorted(set(contents) ^ expected)}",
        )
        check(
            z.read(prefix + "licenses/LICENSE") == (src / "LICENSE").read_bytes(),
            "Wrong wheel license",
        )
        metadata = BytesParser().parsebytes(z.read(prefix + "METADATA"), headersonly=True)
        check(metadata["License-Expression"] == "MIT", "Wrong license in wheel metadata")
        for name in package:
            check(z.read(name) == (src / name).read_bytes(), f"Changed wheel file: {name}")

    env = work / "wheel install"
    venv.create(env, with_pip=True)
    python = env / "bin/python"
    subprocess.run(
        [
            python,
            "-I",
            "-m",
            "pip",
            "--isolated",
            "install",
            "--no-index",
            "--no-deps",
            wheel,
        ],
        cwd=work,
        check=True,
    )
    subprocess.run(
        [env / "bin/pi-telegram", "--help"],
        cwd=work,
        check=True,
        env={"HOME": str(work), "PATH": os.defpath},
    )
    verify_resources = (
        "from importlib.resources import files; import sys; "
        "sys.exit(not all((files('pi_remote') / n).read_bytes() for n in sys.argv[1:]))"
    )
    subprocess.run(
        [python, "-I", "-c", verify_resources, *(Path(name).name for name in ASSETS)],
        cwd=work,
        check=True,
    )
    print(f"Source and sdist: {summary}. Installed wheel, entry point and resources OK.")
    if output is not None:
        save_distribution(output, (archive, wheel))
        print("Saved the verified sdist, wheel and SHA256SUMS.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--tests-only", action="store_true", help="run only isolated offline tests")
    options.add_argument("--output-dir", type=Path, help="save verified packages in a new directory")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="pi remote checks ") as tmp:
        if args.tests_only:
            run_tests(Path(tmp).resolve())
        else:
            check_distribution(Path(tmp).resolve(), args.output_dir)
