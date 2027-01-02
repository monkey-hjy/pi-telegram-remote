# pi-telegram-remote

[原生工作区设计](docs/native-workspace.md) · [构建与开发](docs/native-development.md) · [测试、部署与回退](docs/native-acceptance.md)

[English](README.en.md) · [配置示例](config.example.toml) · [修改与验收](docs/release-checks.md) · [安全说明](SECURITY.md) · [更新记录](CHANGELOG.md)

在一个 Telegram Bot 的不同私聊话题里，同时运行多个项目的编程助手。切走后任务继续，过程卡原地更新，结果和问题发回各自的话题。也可只用普通私聊。Pi、Codex 和 Agy 还能在同一台主机上接续已保存的桌面会话。只需安装一个后端。

**先用专用非 root 账号和可丢弃的项目试跑。** Agent 能执行系统账号和后端允许的操作。项目路径只设定工作目录，Telegram 端没有逐文件审批、回收站或撤销功能。话题和私聊分开路由，但白名单用户仍共享主机权限、可用项目和原生历史，建议只填自己的 ID。

## Telegram 原生对话

已有话题直接发消息即可。侧栏名称示例为「🔵 Codex · 练习站 · 首屏布局 · 运行中」。Telegram 控制侧栏排序和显示宽度。Bot 在收到客户端的手动改名事件后会保留人工命名，用 `/title 新名称` 可恢复状态同步。启动不会批量改名。

对话中心提供「新建对话」「项目管理」「运行中」。常用的 Agent 和项目会在新建时优先推荐。可以先在总入口发内容，确认后投递到上次话题，或另选项目。在 Telegram 手动建的话题里发第一条消息，可就地绑定。目录正使用时可进入原话题，或从原话题的 `/menu` 释放后再新建。运行中点「执行记录」、排队数量或「停止」会在当前卡切换视图。

已启用原生对话的白名单用户可以在 Bot 私聊发送 `/center`。直接点最近的对话，或依次点 Agent、项目和话题。列表按最后更新时间排序，每页 5 条，支持筛选和 `/center find 关键词`。发送 `/new` 可选择已有项目或打开服务器授权范围内的 Git 子目录。确认创建后点「进入对话」，在该话题直接发送消息。

- `/menu` 管理当前话题。发送文字、图片或文件，说明写在附件说明栏里。直接回复同话题的消息时会附上选中部分或短摘录。发送到总入口或未绑定话题时，先选择引擎和项目，点「创建并发送」才提交。待选内容在内存保留最多 10 分钟，重新打开导航会替换上一次待选内容。
- 运行中普通消息和附件排队。点「补充本轮」并回复提示，可改为当前任务的补充。`/queue` 支持提前补充和取消。`/timeline` 查看进度，停止按钮需确认，直接发 `/stop` 会立即请求停止。选择题和文字回答仍用对应问题卡。
- Telegram Bot API 下载上限为单文件 20 MB。相册按同话题相邻更新合并，最多 10 个、合计 40 MB，每轮累计最多 80 MB。附件仅在任务执行期间临时存放。跨轮需要重新发送原文件。具体图像、文档理解能力取决于所选模型和原生工具。

原生入口和网页入口可以按[发布步骤](docs/topic-replay.md#原生聊天切换)切换，二者共用话题、项目绑定和会话核验。

## Telegram Mini App

部署后在白名单私聊点「对话中心」，或发 `/app`。网页按 Agent → 项目 → 对话组织，按最近更新时间默认显示五条。新对话选择已有项目或授权目录下的 Git 子仓库，创建对应的真实私聊话题。首条任务才启动 CLI。网页和 Telegram 共用队列、项目占用、计划、问答、停止和最终报告。仍可使用 `/center`、`/menu`、`/history` 等原生命令。

运行中默认排队，点「补充本轮」可修改当前要求。排队消息可以取消或提前补充。回答问题请使用问题卡。详情保留本进程内最近 80 条脱敏普通消息，每条最多显示 24,000 个字符。更早的内容请在 Telegram 原话题查阅。网页不会导入整份 CLI 历史，网页发出的用户输入也不会由 Bot 另发一份副本。详见[部署和回退](docs/topic-replay.md#mini-app-发布与回退)。

只想保留网页入口时，可以按[清理步骤](docs/topic-replay.md#单一菜单入口)显式启用单一入口模式。底部「对话中心」和手动发送的 `/app` 仍可用。旧总览、监控和控制台入口会引导打开同一个 Mini App，不再自动注册长命令列表。运行进度、问答卡、任务报告和手动输入的任务命令继续保留。

## 从源码开始

准备 Linux 或 macOS、Python 3.11 及以上版本，选一个已经能在同一账号下独立运行的 CLI。桥接进程运行时只用 Python 标准库。主机需要能出站访问 Telegram Bot API 和所用模型服务，无需开放入站端口。下文以 Python 3.12 和源码根目录为例。

1. 在 Telegram 通过 @BotFather 创建专用 Bot。准备好自己的个人数字用户 ID。不要用 Bot ID、用户名或群号。一个 Bot 只交给一个轮询进程，已有 webhook 时程序会退出并保留原设置。
2. 准备私有配置。下面的命令保留现有配置，并打印首次试跑的示例项目绝对路径。

```sh
(umask 077 && cp -n config.example.toml config.toml)
chmod 600 config.toml
python3.12 -c 'from pathlib import Path; print(Path("examples/mac-smoke").resolve())'
```

3. 编辑 `config.toml`。把自己的数字 ID 填入 `allowed_user_ids` 数组，不加引号。将 `backend` 设成 `pi`、`codex`、`agy` 或 `claude`，将 `[[projects]]` 下的 `path` 改成上一步的路径。首次试跑可让 `bot_token` 保持空白，启动时隐藏输入。长期配置建议放在工作目录以外。
4. 检查并启动。`doctor` 检查配置、项目路径、已选 CLI 的帮助与版本等，不调用模型，不向 Telegram 验证 Token。确认输出只有预期后端、权限和白名单人数，再执行第二条命令。

```sh
python3.12 -m pi_remote --config config.toml doctor
python3.12 -m pi_remote --config config.toml run --prompt-token
```

5. 看到「已验证 Telegram Bot」后，在手机私聊发送 `/start` 和 `/permissions`，确认项目和权限。发 /menu 后点「模型」可选模型。试发「只读验收样例.md，用表格列出三项结果并指出失败项」。预期为两项通过，只有「空值校验」失败。示例文件是固定数据。按 `Ctrl+C` 停止服务。

**macOS** 可以在 Finder 双击 `start-mac.command`，或从终端运行 `./start-mac.command`。它先运行 `doctor`，再按需隐藏输入 Token。默认读取脚本同目录下的 `config.toml`，显式的相对 `PI_REMOTE_CONFIG` 按调用目录解析。Finder 找不到 CLI 时，在相应配置节用 `bin` 指定绝对路径。

**安装命令行入口** 可在虚拟环境中执行 `python -m pip install .`，之后用 `pi-telegram` 代替 `python -m pi_remote`。保留自己的配置文件。示例、启动器、测试和部署模板随源码包提供。

## 选择后端

下表中的版本来自本次本地检查。真实 CLI 的测试范围见[验收记录](docs/release-checks.md)，其他版本请先用 `doctor` 检查。

| 后端和实测版本 | 接入方式 | 历史、桌面交接、`/last` | 运行中纠正方向 | 手动压缩 | 账户额度 |
| --- | --- | --- | --- | --- | --- |
| Pi 1.1.0 | `pi --mode rpc` + 随包扩展 | 支持 | 支持 | 可加保留重点，可取消，可开关自动压缩 | 无 |
| Codex 0.180.0 | `codex app-server --stdio` | 支持 | 支持 | 仅 `/compact`，不接受附加指令 | 后端上报时显示 |
| Agy 1.6.5 | `agy acp --stdio` | 需能确认会话版本，桌面端另受数据目录支持限制 | 补充指令（实验性） | 无 | ACP 上报或本地 CLI 探测 |
| Claude Code 2.1.352 | `claude -p` 的 `stream-json` 模式 | 暂无，`/release` 只关闭会话 | 补充指令 | 由 CLI 管理 | 无 |

- 要切换多个引擎，在顶层显式列出 `backends = ["pi", "codex"]`。默认后端和项目指定的后端都须包含在内。省略列表时启用默认后端及各项目明确指定的后端。仅填写某个 CLI 的 `bin` 或 `home` 不会启用它。
- 空闲时用 `/backend` 切换，当前会话将关闭，下一条消息在所选引擎新建会话。引擎间不迁移聊天上下文。桥接层沿用各 CLI 的模型请求和原生配置，不追加手机排版提示。
- Claude 的用量随事件增量更新，原生 `result` 到达时校准。上下文占用单独读回，无法取得时显示「未上报」。如果 CLI 报告后台任务，桥接层会等待后续回复。「本轮回复结束」只说明 CLI 已结束这一轮，仍应核对任务结果。临时改名只在当前会话有效。
- Agy 可通过 `[agy].home` 指定数据目录。若桌面 CLI 不支持自定义目录，会拒绝相应的桌面操作并跳过依赖该目录的额度探测。模型及推理强度以实际读回值为准。

## 对话中心

在白名单私聊中发 `/start` 或 `/center`。卡片按等你回答、进行中、最近结果和其他对话分组。点名称返回原话题，问答和完整结果都在那里。每个私聊只有最新总览会继续刷新。普通私聊没有可跳转的话题编号，仍可通过 `/menu` 管理。

- 点「新对话」选择项目和引擎，确认名称。创建只绑定话题，第一条任务才启动 CLI。已占用的项目可以返回原话题。需要并行写入时请在空闲话题使用 `/worktree`。在原话题发 `/title 新名称` 可修改标题。
- 点「筛选」查看某个引擎、项目或状态。发 `/center find 关键词` 搜索名称和项目，`/center all` 清除筛选。用 `/center plain` 切换到兼容按钮，`/center widget` 重新请求 Widget。投递未知时不会自动补发。
- 要固定入口，先用 `/topics` 检查话题模式。任务全部空闲且普通私聊已释放后，发 `/center setup` 确认创建并置顶独立话题。此后普通私聊只提供入口。可在同一设置中停用，保留原有话题。不会在服务启动时修改 Telegram 设置。
- 结果短句默认关闭。手动启用后只摘取之后收到的公开结果，过滤常见敏感内容。自动过滤可能遗漏业务数据。短句仅放在内存和 Telegram 卡片，重启后只显示状态。置顶和通知可能在锁屏上可见。
- `/timeline` 查看真实计划、子任务与近期操作，`/timeline 2` 翻页。依赖 CLI 事件，不估算步骤。重启后保留上一轮的计数和操作类别。运行中普通消息排在下一轮，点「补充指令」或「纠正方向」后**回复提示消息**才发往当前轮。Claude 可能在下一次模型请求中处理，Agy 每轮最多一次，结果以引擎回执为准。回执未知时先核对历史。

## 用同一个 Bot 同时开发两个项目

1. 在私聊发 `/start`，再发 `/topics`。默认不改 Telegram 设置。首位配置的用户可点「确认开启私聊话题和侧栏」；也可通过 BotFather 自行配置。开启会改变这个 Bot 的私聊界面，不用创建群或第二个 Bot。
2. 发 `/topic 前端` 或使用客户端新建话题。进入该话题，发 `/new` 选择已配置项目与后端，或发 `/projects` 选择总目录中的 Git 子项目，再提交需求。新话题未绑定时不会自动执行首句。
3. 发 `/topic 后端`，在新话题里选另一个项目和 Codex。**无需先停止或释放前一个话题。** 每个话题有独立的 CLI 进程、对话、队列、模型设置和控制按钮；服务不设 Agent 总数上限。主机资源、共享账号额度和 Telegram 的消息速率仍有限。
4. 任意话题发 `/tasks`，看当前私聊全部话题的进度、等待回答、排队、耗时和最近结果。可翻页、刷新、打开原话题或二次确认停止指定轮次。`/stop` 和 `/release` 只影响所在话题。
5. 在希望常驻的位置发 `/monitor`。Bot 尝试静默置顶一张卡，约每 20 秒原地刷新 CPU、1/5/15 分钟负载、可用/总内存、Swap、磁盘和任务概况。第一次 CPU 采样或系统缺少指标时显示不可用。每个私聊保留一个位置；换位置先 `/monitor off`。无置顶权限时仍可看卡。点击结果通知能回到原话题，声音与锁屏展示取决于手机设置。

**工作目录。** `/projects` 只额外发现配置根目录下一级非隐藏的独立 Git 仓库和本工具登记的工作树；不是任意路径输入框。普通非 Git 项目用 `[[projects]]` 明确登记。同一物理目录不能同时交给两个话题写。如需在**同一仓库**并行，在新话题发 `/worktree`，选仓库、确认从 `HEAD` 建立独立分支与工作树。不带入未提交内容，不自动合并、删除或重试。用 `git worktree list` 在源仓库核对位置。工作树在 `state_dir` 的私有同级目录，不是系统沙箱。不要让父项目和子项目同时改同一文件。

**空闲与重启。** `idle_release_minutes` 默认 `0`，不自动回收。设为正整数后，已绑定话题中满足交接条件的空闲进程可释放，下次使用先核对原生会话版本。重启不重做未完成、排队的消息或未回答的问题。未确认正常关闭、记录变化或该后端不支持恢复时，请核对 `/history` 或明确 `/new`。仅恢复话题设置不会启动模型。

## 回答 Agent 的问题

当 CLI 发出支持的**结构化问题**，原话题会收到新卡。按按钮单选/多选，允许文字的题可直接回复对应卡或发 `/answer 内容`。有多张待答卡时必须指明具体卡。`/cancel` 取消问答，`/stop` 请求停止整个任务。问答最长保留 30 分钟，原生撤销或期限更早则提前失效。普通新消息仍是排队任务，不会猜测它是不是答案。

- Codex：支持 `item/tool/requestUserInput`。仅在计划模式提供该工具的版本，请在空闲 Codex 话题发 `/plan on`，再提需求；核对计划后发 `/plan off`，再明确下达开发指令。切换模式本身不提交任务，也不是文件权限控制。
- Claude Code：`stream-json` + `--permission-prompt-tool stdio` 下的 `AskUserQuestion`。Pi：扩展的 `select`、`input`、`editor` 等普通对话框。
- Agy 的 ACP `elicitation/create` 普通表单支持单选、多选及可选文字。点「文字回答」后请回复对应提示。对于任一助手在正文中写出的普通提问，在本话题正常回复，不属于结构化卡。问答不代替工具审批、不接收密码或授权凭据。原生 CLI 是否发出问题取决于具体版本、工具和模型。

## 手机常用操作

发 `/menu` 先看项目和状态。空闲时直接发消息即可，只有想另开会话时才点「新建任务」。需要找回旧对话时点「历史任务」。新话题先选项目或接续历史，选好后重新发送任务。

运行时点「刷新进度」看排队数。显示「等待回答」时，请在问题卡上作答。上下文、最近答复、引擎切换、话题设置和常驻监控等入口在「更多操作」，按引擎和会话状态显示。菜单里关闭或释放会话需要再次确认，直接发 `/release` 则立即请求关闭。

| 目的 | 操作及注意事项 |
| --- | --- |
| 选项目和模型 | `/new` 新建任务，`/menu` 打开控制台。运行时选择的模型或强度预约到下一项任务，空闲时重新确认的选择优先。 |
| 排队、插话和停止 | 同一话题忙时普通消息最多排队 5 条，不影响其他话题。中途调整时点「纠正方向」或「补充指令」，回复提示卡。`/stop` 清空等待队列并请求停止，以后端最终状态为准。已执行的修改仍然保留。 |
| 核查过程和结果 | `/nodes` 看节点，`/context` 看上下文，`/last` 读取受支持后端的最近公开答复。任务失败后不继续跑等待队列。 |
| 看额度 | Codex 和 Agy 在后台更新额度，运行卡和报告可能使用缓存值。`/quota` 可主动请求刷新，缺少数据时不会推算。 |
| 查找原会话 | `/history 关键词` 或「继续：关键词」按标题查找。核对项目、引擎和最近节点，再点「继续此任务」。 |
| 检查排版 | `/richcheck` 发送、编辑并删除临时卡，保留表格与代码示例。点击复制并实际粘贴，应得到 `ok = 0 < n and a & b`。也可执行 `./start-mac.command --richcheck` 向首个白名单用户发送示例。 |

答复优先使用 Telegram 原生富消息。服务明确拒绝格式时可降级到文本，也能在控制台切换简洁模式。网络错误导致结果未知时不会盲目重发。需要方便复制的内容时，可让 Agent 使用 `copy` 代码围栏。短块保留复制按钮，每条最多 8 个，每块最多 256 个 UTF-16 单位。长块分段保留正文。

## 电脑和手机接续同一任务

两端必须在同一主机使用相同的系统账号、配置、CLI 历史目录和 `state_dir`。操作 `/projects` 发现的项目时，给 `sessions`、`desktop` 或 `handoff` 子命令附加 `--include-workspaces`，使用项目列表中含短标识的完整名称（加引号）。桥接程序按项目持锁，直接运行的普通 CLI 不遵守这把锁。不要在两端同时写同一会话。

**新任务** 推荐从包装命令启动。下面以 Pi 和示例项目 `demo` 为例。先保存一轮对话，再正常退出，确认终端打印「已释放」。

```sh
python3.12 -m pi_remote desktop demo --backend pi
python3.12 -m pi_remote sessions --backend pi
```

**已有普通终端会话** 须先确认对应 CLI 已退出，包括仍在 tmux 中运行的进程。用 `sessions` 核对完整 ID，再把下面的 `SESSION_ID` 替换为该值。`--confirm-closed` 表示操作者已经核实，程序不会抢占终端。

```sh
python3.12 -m pi_remote handoff demo SESSION_ID --backend pi --confirm-closed
```

手机用 `/history` 接手并执行一轮，完成后发送 `/release`。收到已释放的确认，再在电脑执行 `python3.12 -m pi_remote desktop demo SESSION_ID --backend pi`。检查上一轮回复仍在。记录变化、占用状态不明或未确认正常退出时，先核对原会话，再刷新历史。

## 升级时核对权限

- 配置路径按 `--config`、`PI_REMOTE_CONFIG`、当前目录的 `config.toml` 依次选择。`--config` 要放在子命令之前。Token 优先使用文件中的 `bot_token`，其次是 `TELEGRAM_BOT_TOKEN`，最后才是显式启用的交互输入。旧字段 `owner_id` 会并入白名单，升级时应删除不再使用的旧 ID。
- Pi 沿用本机工具、扩展、MCP 和系统账号权限。Codex 默认 `workspace-write` 和 `on-request`，桥接层拒绝需要交互批准的请求。Agy 默认 `skip_permissions = false`，交互权限请求会被取消。Claude 默认为 `permission_mode = "default"`。收到拒绝时先在本地检查所需权限。
- 旧配置中显式指定的高权限选项仍可能生效。复核 `extra_args`、旧的顶层参数和各后端原生配置。Agy 的目录和跳过确认开关改用 `[agy].home` 和 `[agy].skip_permissions`。历史 `mode`、`[permissions]` 和 `/grant` 不会提供目录隔离。
- root 执行 `run` 或 `desktop` 需要在子命令之后显式加 `--confirm-root`。服务模板使用非 root 账号。`state_dir` 应由该账号独占，权限为 `0700`。
- 默认关闭 `live_preview`。项目名、历史片段、公开进度、工具目标和最终回答仍可能进入 Telegram。输出过滤只能覆盖部分常见凭据。详细数据范围见[安全说明](SECURITY.md)。

## Linux 上使用 systemd

**禁止直接修改运行目录。** 先在开发检出完成回归并推送 Git，核对远端 SHA，再用干净检出切换、重启和验收，见[部署与回退](docs/topic-replay.md#发布和回滚必读)。首次部署用 Git 将已审核的提交检出到 `/opt/pi-telegram-remote`。准备专用账号 `piagent`，在该账号下配置 CLI 和项目目录。参照[服务模板](deploy/pi-telegram-remote.service.example)核对 `User`、`Group`、`HOME`、`PATH`、`WorkingDirectory` 和 `ExecStart`。下面假定 `/usr/bin/python3` 满足版本要求，在部署机的检出目录执行。首次安装时从示例创建独立配置，已有配置请保留并按上文检查。

```sh
sudo install -d -o piagent -g piagent -m 0700 /etc/pi-telegram-remote
sudo -u piagent cp -n config.example.toml /etc/pi-telegram-remote/config.toml
sudo chmod 600 /etc/pi-telegram-remote/config.toml
sudo -u piagent -H editor /etc/pi-telegram-remote/config.toml
sudo -u piagent -H env PATH=/home/piagent/.local/bin:/usr/local/bin:/usr/bin:/bin \
  /usr/bin/python3 -m pi_remote --config /etc/pi-telegram-remote/config.toml doctor
```

服务没有交互输入。设置私有配置中的 Token，或使用模板里注释的受限环境文件。先停止同一 Bot 的前台进程。以下步骤用于首次安装，更新时先核对已有 unit 的本地设置。

```sh
sudo install -m 0644 deploy/pi-telegram-remote.service.example /etc/systemd/system/pi-telegram-remote.service
sudo systemctl daemon-reload
sudo systemctl enable --now pi-telegram-remote.service
systemctl is-enabled pi-telegram-remote.service
systemctl is-active pi-telegram-remote.service
```

## 本地验证和贡献

```sh
python3.12 scripts/check_release.py --tests-only
python3.12 scripts/check_privacy.py
python3.12 scripts/benchmark.py
```

默认测试不要求真实账号、Bot 或 CLI。真实 CLI 测试由 `PI_REMOTE_TEST_REAL_CLI=1` 单独开启。读取已登录 Agy 账号额度还需要 `PI_REMOTE_TEST_REAL_QUOTA=1`。详细命令、预期输出和发布前人工核对见[修改与验收](docs/release-checks.md)。

[多话题开发设计](docs/topic-development.md) · [回测与发布](docs/topic-replay.md) · [贡献指南](CONTRIBUTING.md) · [开源推进计划](开源推进计划.md) · [MIT 许可证](LICENSE)
