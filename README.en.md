# pi-telegram-remote

[Native UI specification](docs/native-workspace.md) · [Build and development](docs/native-development.md) · [Tests and rollback](docs/native-acceptance.md)

[中文](README.md) · [Example configuration](config.example.toml) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)

Run a coding agent on a Mac or Linux host and control it from a private Telegram chat. Start a task, watch tool progress, inspect the result, or continue a saved desktop session on the same host. One configured CLI is enough. The bot interface is primarily in Chinese.

**Use a dedicated non-root account and a disposable project first.** The project path sets the working directory. The agent can perform actions allowed by its CLI and OS account. Conversations and queues are routed separately, but allowed users share host access, projects and native CLI history. Use one personal ID unless everyone is trusted with the same access.

## Native Telegram conversations

The native workspace shows status, engine, project and title in the topic list. A manual rename pauses updates when Telegram delivers the edit event. Use `/title New name` to re-enable them. The home screen provides recent conversations, projects and active tasks. New conversations suggest the last verified selection. Binding an empty topic or submitting a pending message to a previous one requires explicit confirmation. Progress, queue, execution history and stop confirmation share one message.

In native mode, use `/center` to browse engines, projects and the five most recently updated topics per page. Use `/new` to create a private topic, then send text, photos or documents directly to the bot. Unbound messages require explicit confirmation before submission. Use `/queue` to cancel a pending message or bring it into the active turn, and `/timeline` for progress. A selected quote or short excerpt can accompany same-topic replies. Files are temporary per turn, up to 20 MB each, 40 MB per group and 80 MB per turn. Actual vision and document support depend on the CLI and model. See the [deployment guide](docs/topic-replay.md) for switching and rollback.

## Telegram Mini App

An optional authenticated HTTPS workspace opens from the private chat menu or `/app`. Pick an engine and project to browse the five most recently updated conversations or bind a new private topic. The WebView and Telegram share one poller, project leases, execution events, question inbox, bounded queue, steering and stop operations. Use the question card for answers. The WebView retains at most 80 filtered messages per topic in memory for this process, capped at 24,000 characters per message. Web inputs are not echoed into Telegram. Older Telegram messages stay in the original chat. See the [deployment and rollback guide](docs/topic-replay.md).

Optional single-entry mode keeps the private Mini App button and routes the previous overview, monitor and console shortcuts to the same launcher. The operator must explicitly retire the old chat-scoped menu and tracked dashboard messages while the poller is stopped. Topic history, run progress, questions and results are preserved. See the [operator guide](docs/topic-replay.md).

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
| Agy 1.6.5 | `acp --stdio` | Handoff requires a verifiable version | Experimental supplement | No | ACP or local CLI probe |
| Claude Code 2.1.352 | `-p` with `stream-json` | No, `/release` closes the session | Supplement | CLI managed | No |

The versions identify the local test environment. Coverage varies by CLI. See the [test record](docs/release-checks.md) for limits. Claude tracks reported background work and distinguishes a successful end of turn from completion of the user's objective. Agy desktop actions and CLI quota probes are skipped if a custom data directory cannot be honored.

- Enable several engines with a top-level `backends = ["pi", "codex"]`. Include the default and every project override. Without a list, the default and explicit project backends are enabled. Setting only a CLI path does not enable it. Switch with `/backend` while idle. The next message starts a new conversation on that backend.
- Open `/menu` to check the current project and what happens to your next message. Send text to continue an idle conversation. During a run, use 刷新进度 to refresh the queue count. Answer structured questions on the question card. 更多操作 contains session, usage and topic controls. Closing a session from the menu requires confirmation; `/release` requests closure immediately.
- Use `/new` to choose a project and `/menu` to set model or reasoning options. Changes during a run apply to the next task. Up to five ordinary messages can wait. `/stop` clears pending work and requests cancellation. It cannot undo actions already taken.
- `/context` and `/nodes` show usage and important events. `/quota` requests an update on supported backends. Reports may show cached values. `/richcheck` sends a live sample without contacting a model. Check the table and paste the copy button's text to verify `ok = 0 < n and a & b`. A network error may leave delivery uncertain. Check the chat before retrying.

## Conversation center

Send `/start` or `/center` to view private topic links grouped by unanswered questions, active work and results. Use the filter button or `/center find words` to search names and projects. `/center plain` switches to native buttons and `/center widget` requests a fresh widget. Only the latest index receives updates. The new conversation wizard binds a project, engine and name. The CLI starts on the first task. Rename a topic with `/title Name`.

Use `/topics` to check Telegram topic mode. When idle, release any unthreaded session and use `/center setup` to explicitly create and pin a dedicated index. This turns the ordinary private chat into an entry point until disabled. Pinning and short result previews are opt-in. Short previews can appear on lock screens. The bridge keeps them in memory only and filters common secrets.

Use `/timeline` for reported plan steps, subtask status and recent operations. After restart only recent operation categories and counts remain. To steer, reply directly to the prompt that follows the steer button. Ordinary messages still queue. Claude needs `--replay-user-messages` and may process the supplement as a follow-up. Agy allows one additional ACP prompt per run. A missing receipt never triggers a resend.

## Run projects in parallel

1. In the private chat, send `/topics`. The first configured user can explicitly enable private topics and the sidebar for this bot. Alternatively use BotFather. The ordinary chat remains available.
2. Create a topic with `/topic Name` or in Telegram. Bind it with `/new` or `/history`. `/projects` also discovers direct, non-hidden Git repositories inside configured roots and worktrees created by this bridge. Pick another directory in a second topic. Each topic has its own agent, settings, queue and stop button. No application-wide agent cap is imposed; the five pending messages apply to one busy topic. Machine resources and account quotas are shared.
3. A physical directory has a single writer lease. To work on the same repository in parallel, explicitly confirm `/worktree` in a new topic to create a branch and worktree based on the committed HEAD. No automatic merge or removal. Review `git worktree list`. Worktrees do not isolate external services or permissions. Pass `--include-workspaces` to `sessions`, `desktop` or `handoff` to include discovered projects.
4. `/tasks` lists this user's topics and host load, links to topics and offers a confirmed stop for a specific run. `/monitor` attempts to pin one live card per chat. It refreshes CPU, load averages, memory, swap, disk and job status roughly every 20 seconds. The first CPU sample and missing metrics show as unavailable. `/monitor off` stops updates. Results and questions are new messages in the original topic; mobile alerts depend on Telegram and OS settings.
5. `idle_release_minutes` defaults to `0` (off). A positive integer permits verified handoff for eligible inactive topic sessions. After restart, only unchanged, safely released sessions can resume on demand. Queued inputs, interrupted jobs and question answers are never replayed.

Structured questions are routed to the original topic. Click choices, reply to the card or use `/answer text` for free-form questions. `/cancel` cancels the question, `/stop` requests cancellation of that topic's task. Each card is valid up to 30 minutes or the native deadline. Supported: Codex `requestUserInput`, Claude Code `AskUserQuestion` via `--permission-prompt-tool stdio`, ordinary Agy ACP `elicitation/create` forms, and Pi `select`, `input`, `editor` dialogs. Some Codex versions only ask in Plan mode: select `/plan on` while idle and `/plan off` to return to development; then send the next task. Regular text questions remain normal conversation. Never send secrets. These controls do not approve tool execution.

## Continue on the same host

Use the same OS account, CLI data directories, configuration and `state_dir` on both sides. Run `python3.12 -m pi_remote desktop demo --backend pi`, complete a turn and exit normally. Verify that release was confirmed. Use `python3.12 -m pi_remote sessions --backend pi` to locate the full ID.

For an existing session created outside the wrapper, first close the original CLI, including any detached terminal. Only then run `python3.12 -m pi_remote handoff demo SESSION_ID --backend pi --confirm-closed` with the actual ID. Unwrapped processes do not take the bridge's project lock.

Use `/history` on the phone, check the project and recent messages, and choose 继续此任务. After a turn send `/release`. Once confirmed, run `python3.12 -m pi_remote desktop demo SESSION_ID --backend pi` to resume. Verify that the previous reply is present.

## Upgrading and deploying

- Put `--config` before the subcommand. It takes precedence over `PI_REMOTE_CONFIG` and then the working directory's `config.toml`. The token comes from `bot_token`, then `TELEGRAM_BOT_TOKEN`, then optional hidden input. Legacy `owner_id` is merged into the allowlist. Remove stale entries.
- Pi inherits native tools and extensions. Codex defaults to `workspace-write` and `on-request`, and the bridge declines interactive approvals. Agy defaults to `skip_permissions = false` and cancels interactive permission requests. Claude defaults to `permission_mode = "default"`. Review existing overrides, CLI settings and `extra_args`. Set Agy's data directory and permission choice under `[agy]`. Legacy `mode` and `[permissions]` do not constrain file access.
- The bridge does not provide per-file approvals. Running `run` or `desktop` as root requires explicit `--confirm-root` after the subcommand. Keep the state directory private to the service account with mode `0700`.
- Never edit a live checkout. Push and verify the commit on the remote before deployment, then promote a clean checkout, restart and check readiness. See [deployment gates](docs/topic-replay.md). For systemd, check out the reviewed Git revision, configure the non-root service account and review the [unit template](deploy/pi-telegram-remote.service.example). Match its working directory, Python interpreter, HOME, PATH and config path. Set the token in the private config or a restricted environment file. Run `doctor` as that user before installing the unit. Run `sudo systemctl daemon-reload` and `sudo systemctl enable --now pi-telegram-remote.service`. Check `systemctl is-active pi-telegram-remote.service` and confirm `/start` on the phone.

## Local checks

```sh
python3.12 scripts/check_release.py --tests-only
python3.12 scripts/check_privacy.py
python3.12 scripts/benchmark.py
```

The default suite needs no real bot, agent executable or account. `PI_REMOTE_TEST_REAL_CLI=1` opts into installed CLI tests with temporary homes and local fixtures. The signed-in Agy quota check additionally requires `PI_REMOTE_TEST_REAL_QUOTA=1`. See [Contributing](CONTRIBUTING.md) for build checks and [Security](SECURITY.md) before sharing logs.
