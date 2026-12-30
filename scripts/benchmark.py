"""Offline benchmarks on synthetic sessions. No config, credentials or CLI needed."""

import argparse
import json
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pi_remote import sessions
from pi_remote.claude import Claude
from pi_remote.config import Config, Project


def timed(fn, *args):
    start = time.perf_counter()
    fn(*args)
    return (time.perf_counter() - start) * 1000


def samples(values):
    return {"median_ms": round(statistics.median(values), 2), "runs_ms": [round(x, 2) for x in values]}


def history(root, count, rounds, *, metadata_bytes=0):
    home = root / "codex"
    folder = home / "sessions" / "example"
    folder.mkdir(parents=True)
    projects = {}
    for i in range(20):
        name = f"project-{i}"
        directory = root / name
        directory.mkdir()
        projects[name] = Project(name, directory, root / "pi-sessions" / name)
    cfg = Config(1, "pi", root / "state", root / "agent", projects,
                 backend="codex", backends=("codex",), codex_home=home)
    for i in range(count):
        cwd = root / f"project-{i % 40}"
        header = {"type": "session_meta", "payload": {"id": f"s{i}", "cwd": str(cwd)}}
        row = {"type": "event_msg", "payload": {"type": "user_message", "message": f"query {i}"}}
        (folder / f"rollout-{i}.jsonl").write_text(
            json.dumps(header) + "\n" + json.dumps(row) + "\n", encoding="utf-8"
        )
    if metadata_bytes:
        # Use the same history API as the JSONL-only case so this script can
        # measure an older checkout without importing any new cache internals.
        prompt = ("example " * ((metadata_bytes + 7) // 8))[:metadata_bytes]
        with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, name, title, first_user_message, archived)")
            db.executemany(
                "INSERT INTO threads VALUES(?, ?, ?, ?, 0)",
                ((f"s{i}", f"query from SQLite s{i}", "thread", prompt) for i in range(count)),
            )
            db.commit()
    expected = {f"s{i}" for i in range(count) if i % 40 < 20}

    def read(catalog):
        items = catalog.list(projects.values(), "query", cfg=cfg)
        if len(items) != len(expected) or {s.sid for s in items} != expected:
            raise SystemExit("Incorrect session set")
        if metadata_bytes and any(s.title != f"query from SQLite {s.sid}" for s in items):
            raise SystemExit("SQLite titles not applied")

    cold, warm = [], []
    for _ in range(rounds):
        catalog = sessions.Catalog()
        cold.append(timed(read, catalog))
        warm.append(timed(read, catalog))
    with patch.object(sessions, "_open_safe_jsonl", wraps=sessions._open_safe_jsonl) as opened:
        read(catalog)
    return {"files": count, "matches": len(expected), "cold": samples(cold),
            "warm": samples(warm), "warm_jsonl_opens": opened.call_count}


def usage(count):
    client = Claude()
    for index in range(count):
        mid = str(index)
        client._update_usage(mid, {"input_tokens": 10, "output_tokens": 1})
        client._update_usage(mid, {"input_tokens": 10, "output_tokens": 3})
        while not client.events.empty():
            client.events.get_nowait()
    if client._usage_total().get("totalTokens") != count * 13:
        raise SystemExit("Incorrect usage total")


def positive(s):
    value = int(s)
    if value < 1:
        raise argparse.ArgumentTypeError("a positive number is required")
    return value


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=positive, default=5)
    parser.add_argument("--files", type=positive, default=800)
    parser.add_argument("--messages", type=positive, default=2000)
    parser.add_argument("--metadata-bytes", type=positive, default=8192,
                        help="bytes per first_user_message in the SQLite benchmark")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="session benchmark ") as tmp:
        print(json.dumps({
            "python": platform.python_version(), "system": platform.system(),
            "catalog": history(Path(tmp).resolve(), args.files, args.rounds),
            "catalog_with_metadata": {
                "first_user_message_bytes": args.metadata_bytes,
                **history(Path(tmp).resolve() / "with SQLite", args.files, args.rounds,
                          metadata_bytes=args.metadata_bytes),
            },
            "usage": {"messages": args.messages,
                      **samples([timed(usage, args.messages) for _ in range(args.rounds)])},
        }, indent=2))
