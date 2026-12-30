# pi-telegram-remote

[中文](README.md) · [Example configuration](config.example.toml) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)

Run a coding agent on a Mac or Linux host and control it from a private Telegram chat. Start a task, watch tool progress, inspect the result, or continue a saved desktop session on the same host. One configured CLI is enough. The bot interface is primarily in Chinese.

**Use a dedicated non-root account and a disposable project first.** The project path sets the working directory. The agent can perform actions allowed by its CLI and OS account. All allowed chat users share the same projects, sessions and service state. Use one personal ID unless everyone is trusted with the same access.

## Quick start from source

You need Python 3.11 or later, outbound access to Telegram and the chosen model service, and one working agent CLI under the service account. The bridge uses the Python standard library at runtime and polls Telegram without opening an inbound port. Run these commands from the source directory. The examples use Python 3.12.

1. Create a dedicated bot through @BotFather. Obtain your own numeric Telegram user ID. Keep the token private. An existing webhook prevents startup and is left in place. Only one process should poll the bot.
2. Copy the example if you do not already have a configuration. Print the absolute path of the smoke test project.

```sh
(umask 077 && cp -n config.example.toml config.toml)
chmod 600 config.toml
python3.12 -c 'from pathlib import Path; print(Path("examples/mac-smoke").resolve())'
```

3. In `config.toml` add your numeric ID to `allowed_user_ids` without quotes. Set `backend` to one of `pi`, `codex`, `agy` or `claude`. Set `path` under `[[projects]]` to the directory printed above. Leave `bot_token` empty for hidden terminal input. Keep long-term configuration outside your projects.
4. Check the enabled backend, permissions and user count. The check reads CLI help and version information. It does not validate a Telegram login or invoke a model.

```sh
python3.12 -m pi_remote --config config.toml doctor
python3.12 -m pi_remote --config config.toml run --prompt-token
```

5. Send `/start` and `/permissions` in the bot's private chat. Send “Read 验收样例.md without editing it and report the failing row.” The fixture has two passing rows and one failure named 空值校验. Use `Ctrl+C` to stop the service.

On macOS, run `./start-mac.command` or double-click it in Finder. It checks the configuration next to the launcher and prompts privately for a missing token. Set an absolute CLI `bin` path if Finder has a different PATH. Optionally install the console entry point with `python -m pip install .` in a virtual environment. Then use `pi-telegram` in place of `python -m pi_remote`. Keep the source package for examples, deployment templates and tests.

## Choose a backend

| CLI checked locally | Native interface | Saved history, handoff and `/last` | Steer a running task | Manual compaction | Quota |
| --- | --- | --- | --- | --- | --- |
| Pi 1.1.0 | RPC and bundled extension | Yes | Yes | Instructions, cancellation and auto-compaction setting | No |
| Codex 0.180.0 | `app-server --stdio` | Yes | Yes | Plain `/compact` only | When available |
| Agy 1.6.5 | `acp --stdio` | Handoff requires a verifiable version | No | No | ACP or local CLI probe |
| Claude Code 2.1.352 | `-p` with `stream-json` | No, `/release` closes the session | No | CLI managed | No |

The versions identify the local test environment. Coverage varies by CLI. See the [test record](docs/release-checks.md) for limits. Claude tracks reported background work and distinguishes a successful end of turn from completion of the user's objective. Agy desktop actions and CLI quota probes are skipped if a custom data directory cannot be honored.

- Enable several engines with a top-level `backends = ["pi", "codex"]`. Include the default and every project override. Without a list, the default and explicit project backends are enabled. Setting only a CLI path does not enable it. Switch with `/backend` while idle. The next message starts a new conversation on that backend.
- Use `/new` to choose a project and `/menu` to set model or reasoning options. Changes during a run apply to the next task. Up to five ordinary messages can wait. `/stop` clears pending work and requests cancellation. It cannot undo actions already taken.
- `/context` and `/nodes` show usage and important events. `/quota` requests an update on supported backends. Reports may show cached values. `/richcheck` sends a live sample without contacting a model. Check the table and paste the copy button's text to verify `ok = 0 < n and a & b`. A network error may leave delivery uncertain. Check the chat before retrying.

## Continue on the same host

Use the same OS account, CLI data directories, configuration and `state_dir` on both sides. Run `python3.12 -m pi_remote desktop demo --backend pi`, complete a turn and exit normally. Verify that release was confirmed. Use `python3.12 -m pi_remote sessions --backend pi` to locate the full ID.

For an existing session created outside the wrapper, first close the original CLI, including any detached terminal. Only then run `python3.12 -m pi_remote handoff demo SESSION_ID --backend pi --confirm-closed` with the actual ID. Unwrapped processes do not take the bridge's project lock.

Use `/history` on the phone, check the project and recent messages, and choose 继续此任务. After a turn send `/release`. Once confirmed, run `python3.12 -m pi_remote desktop demo SESSION_ID --backend pi` to resume. Verify that the previous reply is present.

## Upgrading and deploying

- Put `--config` before the subcommand. It takes precedence over `PI_REMOTE_CONFIG` and then the working directory's `config.toml`. The token comes from `bot_token`, then `TELEGRAM_BOT_TOKEN`, then optional hidden input. Legacy `owner_id` is merged into the allowlist. Remove stale entries.
- Pi inherits native tools and extensions. Codex defaults to `workspace-write` and `on-request`, and the bridge declines interactive approvals. Agy defaults to `skip_permissions = false` and cancels interactive permission requests. Claude defaults to `permission_mode = "default"`. Review existing overrides, CLI settings and `extra_args`. Set Agy's data directory and permission choice under `[agy]`. Legacy `mode` and `[permissions]` do not constrain file access.
- The bridge does not provide per-file approvals. Running `run` or `desktop` as root requires explicit `--confirm-root` after the subcommand. Keep the state directory private to the service account with mode `0700`.
- For systemd, check out the reviewed Git revision, configure the non-root service account and review the [unit template](deploy/pi-telegram-remote.service.example). Match its working directory, Python interpreter, HOME, PATH and config path. Set the token in the private config or a restricted environment file. Run `doctor` as that user before installing the unit. Run `sudo systemctl daemon-reload` and `sudo systemctl enable --now pi-telegram-remote.service`. Check `systemctl is-active pi-telegram-remote.service` and confirm `/start` on the phone.

## Local checks

```sh
python3.12 scripts/check_release.py --tests-only
python3.12 scripts/check_privacy.py
python3.12 scripts/benchmark.py
```

The default suite needs no real bot, agent executable or account. `PI_REMOTE_TEST_REAL_CLI=1` opts into installed CLI tests with temporary homes and local fixtures. The signed-in Agy quota check additionally requires `PI_REMOTE_TEST_REAL_QUOTA=1`. See [Contributing](CONTRIBUTING.md) for build checks and [Security](SECURITY.md) before sharing logs.
