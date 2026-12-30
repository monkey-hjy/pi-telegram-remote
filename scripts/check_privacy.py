"""Check the proposed source tree, or local Git blobs, without printing matching text."""

import argparse
import ipaddress
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_BYTES = 5 * 1024 * 1024
PRIVATE_NAMES = {"config.toml", "bot.env", "auth.json", "credentials.json", "id_rsa", "id_ed25519"}
PRIVATE_DIRS = {".state", ".ccg", "artifacts", "sessions", ".codex", ".claude"}
PRIVATE_FILES = re.compile(
    r"\.(?:db|sqlite3?)(?:-\w+)?$|\.(?:diff|patch|env|key|pem|p12|session|log|agy|pb|jsonl|toml\.bak)$",
    re.IGNORECASE,
)
ID_LITERAL = r'''["']?[+-]?[0-9](?:_?[0-9]){6,}\b'''
ALLOWLIST = re.compile(r'''\ballowed_user_ids["']?\s*[:=]\s*\[''', re.IGNORECASE)
LIST_ITEM = re.compile(rf"(?:^|,)\s*{ID_LITERAL}")
PATTERNS = {
    "bot-token": re.compile(r"[0-9]{6,14}:[\w-]{20,}", re.ASCII),
    "credential": re.compile(r"(?<![a-zA-Z0-9])(?:sk-|gh[pousr]_|github_pat_|glpat-)[\w-]{16,}|(?:AKIA|ASIA)[A-Z0-9]{16}", re.ASCII),
    "key-block": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    "credential-url": re.compile(r"[\w+.-]{1,16}://[^\s/@:]+:[^\s/@]+@"),
    "credential-assignment": re.compile(
        r'''(?:password|passwd|api[_-]?key|token|secret)\b["']?\s*[:=]\s*["']?[a-z0-9+._/-]{24,}''',
        re.IGNORECASE,
    ),
    "authorization": re.compile(
        r'''\bauthorization["']?\s*[:=]\s*["']?(?:bearer|basic)\s+[a-z0-9+._~/=-]{8,}''',
        re.IGNORECASE | re.ASCII,
    ),
    "user-directory": re.compile(r'''/(?:Users|home)/(?!(?:piagent|user)(?:/|[\s"']|$))[\w.-]+'''),
    "personal-id": re.compile(rf'''\b(?:allowed_user_ids|owner_id)["']?\s*[:=]\s*{ID_LITERAL}''', re.IGNORECASE),
    "email": re.compile(r"[\w.+-]{1,64}@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b"),
}
ADDRESS = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")


def private_path(name):
    p = Path(name.lower())
    return (bool(PRIVATE_DIRS.intersection(p.parts)) or p.name in PRIVATE_NAMES
            or p.name.startswith(".env") or bool(PRIVATE_FILES.search(p.name))
            or (p.match("config.*.toml") and p.name != "config.example.toml"))


def findings(data):
    if b"\x00" in data:
        yield 0, "binary-review-required"
        return
    try:
        source = data.decode("utf-8")
    except UnicodeError:
        yield 0, "binary-review-required"
        return
    in_allowlist = False
    for n, line in enumerate(source.splitlines(), 1):
        # Carry only the array state across lines. An unrelated number after ']' is not an ID.
        parts = ALLOWLIST.split(line)
        if not in_allowlist:
            parts = parts[1:]
        has_id = False
        for part in parts:
            items, end, _ = part.partition("#")[0].partition("]")
            in_allowlist = not end
            has_id |= LIST_ITEM.search(items) is not None
        for label, pattern in PATTERNS.items():
            if pattern.search(line) or (label == "personal-id" and has_id):
                yield n, label
        for candidate in ADDRESS.findall(line):
            try:
                addr = ipaddress.IPv4Address(candidate)
            except ValueError:
                continue
            if not addr.is_loopback and not addr.is_unspecified:
                yield n, "network-address"


def git(*argv):
    return subprocess.check_output(["git", *argv], cwd=ROOT)


def sources():
    if (ROOT / ".git").exists():
        raw = git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
        files = (ROOT / os.fsdecode(name) for name in raw.split(b"\0") if name)
    else:
        # Extracted source distribution. Do not descend into virtual environments.
        def walk():
            for folder, dirs, names in os.walk(ROOT):
                dirs[:] = [d for d in dirs if d not in {".venv", "__pycache__", "build", "dist", ".ruff_cache"}]
                for name in names:
                    yield Path(folder) / name

        files = walk()
    for file in files:
        if not file.exists() and not file.is_symlink():
            continue
        name = file.relative_to(ROOT).as_posix()
        if (private_path(name) or file.is_symlink() or not file.is_file()
                or not file.resolve().is_relative_to(ROOT) or file.stat().st_size > MAX_BYTES):
            yield name, None
        else:
            yield name, file.read_bytes()


def history():
    if not (ROOT / ".git").exists():
        raise SystemExit("History checks require a Git checkout")
    # Report short object IDs only. Old paths may themselves contain private data.
    objects = git("rev-list", "--objects", "--all", "--no-object-names")
    info = subprocess.check_output(["git", "cat-file", "--batch-check"], cwd=ROOT, input=objects)
    for line in info.splitlines():
        oid, kind, size = line.decode("ascii").split()
        if kind == "blob":
            yield oid[:12], git("cat-file", "blob", oid) if int(size) <= MAX_BYTES else None


def check_example(data):
    try:
        cfg = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    for section in (cfg, cfg.get("telegram", {})):
        if not isinstance(section, dict):
            return False
        if any(section.get(key) for key in ("bot_token", "owner_id", "allowed_user_ids")):
            return False
    return cfg.get("bot_token") == "" and cfg.get("allowed_user_ids") == []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", action="store_true", help="scan reachable local Git blobs only")
    args = parser.parse_args()
    issues = count = 0
    example = False
    for name, data in (history() if args.history else sources()):
        count += 1
        if data is None:
            print(f"{name}: excluded, linked or oversized file requires review", file=sys.stderr)
            issues += 1
            continue
        if name == "config.example.toml":
            example = check_example(data)
        for n, label in findings(data):
            print(f"{name}:{n}: {label}", file=sys.stderr)
            issues += 1
    if not args.history and not example:
        print("Expected empty credentials and allowlist in config.example.toml", file=sys.stderr)
        issues += 1
    print(f"Checked {count} {'Git blobs' if args.history else 'source files'}, {issues} findings.")
    return int(bool(issues) or count == 0)


if __name__ == "__main__":
    sys.exit(main())
