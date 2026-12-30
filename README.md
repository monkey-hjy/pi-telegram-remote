# pi-telegram-remote

通过 Telegram 私聊，把同一台服务器上的 **Pi Coding Agent**、**Codex CLI** 与 **Antigravity CLI (`agy`)** 会话接到手机上（支持单引擎或多引擎实时切换）。找任务、切项目、选模型和调推理强度都能点按钮；权限规则与 Takopi 保持一致——**桥接层不做工具拦截与文件审批，只要底层 Agent 能执行的操作，在 Bot 里都可以直接执行**。

## 首次运行

需要 Python **3.11+**、可运行并配置好模型的 **Pi Coding Agent**、**Codex CLI**（`codex app-server --stdio`）和/或 **Antigravity CLI**（`agy acp --stdio`），以及可以出站访问 Telegram Bot API 的网络。不需要公网入站端口。桥接代码只依赖 Python 标准库；Pi 轻量桥接扩展仅用于转发公开思考摘要和 RPC 就绪握手，Codex 与 Agy 分别通过官方 `app-server` 和 ACP JSON-RPC 2.0 协议接入。已用 Pi **1.1.0**、Codex **0.165.0** 与 Agy **1.5.16** 验证。

三个后端均使用各自原生的提示词与模型请求逻辑，桥接层不追加 Telegram 身份、手机排版或复制格式提示。Agy 省略可选的客户端信息；Codex 使用其内置的非来源客户端握手，保留自身默认的 `originator` 与 `User-Agent`，不添加 Bot 标识或版本后缀。若旧版 Codex 不支持这种握手，启动会提示升级。用户在配置中显式设置的附加参数仍会透传。

**在 Mac 上试跑：** 准备好本机的 `config.toml`（填写 `bot_token` 和允许私聊的个人数字 ID `allowed_user_ids`，不是 Bot 的 ID），从终端执行 `./start-mac.command`，或在 Finder 双击该文件。配置文件已填 `bot_token` 时直接启动；留空时才回退读取环境变量 `TELEGRAM_BOT_TOKEN` 或提示终端输入。看到 `已验证 @...` 后，在手机私聊对应机器人，发 `/start`。如果配置的是仓库内的 `examples/mac-smoke` 试跑项目，可试「读取验收样例.md，把三项结果用表格发给我」。前台试跑时保持终端打开，按 `Ctrl+C` 停止。不要与 Takopi 或其他接收消息的服务同时使用一个 Bot。

在项目根目录进行配置（示例使用 Ubuntu Bash）：

```bash
# 首次准备，不覆盖已有配置
cp -n config.example.toml config.toml
chmod 600 config.toml
# 编辑 config.toml：直接填 bot_token、allowed_user_ids 和项目绝对路径。
# agent_dir 与电脑通过 SSH 使用的 Pi 一致。
python3 -m pi_remote doctor  # 离线检查，不会调用模型

# 直接读取默认 config.toml 启动，或用 --config / PI_REMOTE_CONFIG 指定任意配置文件路径
python3 -m pi_remote --config /etc/pi-telegram-remote/config.toml run
```

在手机打开 Bot，发 `/start` → **模型** → 点一个可用模型即可开始对话。控制台会显示 Pi 确认后的模型；列表为空时请先用服务所用账号完成 Pi 的提供方配置。已有 webhook 时程序退出，不会替你清掉它。`--config <文件>` 放在子命令前面；不指定时优先读取环境变量 `PI_REMOTE_CONFIG`，否则读取当前目录下的 `config.toml`。

## 权限模型（Takopi 模式）

- **白名单私聊鉴权**：只接受配置文件中 `allowed_user_ids`（兼容旧版 `owner_id`）列出的个人数字 ID 在私聊中发送的消息与点击，不响应陌生人或群聊消息；`bot_token` 可直接写在配置文件中（留空时回退环境变量 `TELEGRAM_BOT_TOKEN`），启动 Pi 子进程时不传递 `TELEGRAM_BOT_TOKEN`。
- **Pi 原生全能力直接执行**：桥接进程直接以 `pi --mode rpc` 启动底层 Pi，不禁用内置工具（`read`、`bash`、`edit`、`write` 等）、MCP、Skills、扩展与上下文文件，也不在桥接层做逐路径拦截、文件审批、回收站限制或终端命令拦截。Agent 在当前系统账号下能执行的终端命令、SSH、文件读写/修改/删除与 Git 操作，在 Bot 中均可直接执行。
- **通过 Pi 自身参数按需收紧**：如需像 Takopi 一样对 Pi 追加参数（例如 `--tools`、`--exclude-tools`、`--no-mcp`、`--approve`），可在 `config.toml` 中配置 `[pi] extra_args = [...]`（或顶层 `pi_extra_args = [...]`）。旧配置中的 `mode` 与 `[permissions]` 字段自动兼容忽略。
- **root 启动**：以 root 运行 `python3 -m pi_remote run` 时会打印风险提示并直接启动，不再阻塞等待交互确认（旧参数 `--confirm-root` 仍向后兼容）。系统级权限边界完全取决于服务运行的 OS 账号及 systemd/容器隔离配置。

## 手机接手电脑上的任务

**已有普通 Pi 会话**：退出电脑端正在使用它的 Pi（仅关闭 SSH 窗口不一定会结束 tmux 中的进程）。在同一个服务账号、同一份配置下执行：

```bash
python3 -m pi_remote sessions '配置校验'                 # 项目名、引擎、会话 ID、标题
python3 -m pi_remote handoff demo 会话ID --confirm-closed
# 指定后端（同名或仅筛选其一）：
python3 -m pi_remote handoff demo 会话ID --backend codex --confirm-closed
```

手机发 **`继续：配置校验`**，看项目和最后一句，点「继续此任务」。恢复的是原工作目录、原会话文件和当前保存的分支，不是把摘要粘贴到新对话。`handoff` 是你对“普通终端已退出”的明确确认，不会猜测或抢占一个正在运行的进程。交接后不要绕过锁再用裸 `pi` / `codex` 打开同一会话。

**以后省掉手工交接**：通过下面的入口在电脑上使用 Pi 或 Codex。它按项目持锁，当前会话正常退出后自动释放；手机端用「释放给电脑」或 `/release` 交回。

```bash
python3 -m pi_remote desktop demo                       # 电脑新建任务（按默认引擎）
python3 -m pi_remote desktop demo --backend codex       # 指定以 Codex 启动
python3 -m pi_remote desktop demo 会话ID                # 接续手机已经释放的原任务
```

`desktop` 是人在本机操作的原生 Pi 终端，为这次启动的会话协调互斥，并不是 Telegram 命令。两端必须使用同一 `state_dir`；未通过包装入口的其他 Pi 进程不会遵守这把锁。

## 手机上有哪些操作

| 操作 | 效果 |
|---|---|
| 模型 / 推理强度 | 从当前引擎实时取选项；常用在前，支持翻页。运行中改设置只对下一项任务生效。 |
| 引擎切换 / 账户额度 | 同时启用 Pi、Codex 与 Agy 时，可在控制台或用 `/backend` 切换；Codex 与 Agy 在运行过程卡、完成报告、控制台、`/context` 与 `/quota` 中按规则展示 5h/周剩余额度与重置时间（未暴露接口或未登录时标为未上报）。 |
| 上下文用量 / 压缩上下文 | 控制台、运行卡和完成报告直接显示上下文占比与进度条；可发 `/context` 查看详情与开关自动压缩，发 `/compact` 或 `/compact <保留重点>` 主动压缩上下文。 |
| 历史任务 / 会话节点 | 按名称或部分名称搜索，同名按项目区分；可发 `/nodes` 或在控制台与报告中直接查看带工具目标、状态、耗时和压缩记录的重要节点，不会打断当前任务。 |
| 新建任务 / 切项目 | 点「新建任务」选择任意已登记项目并开启新会话。 |
| 直接发话 / 纠正方向 / 停止 | 空闲时启动；忙时新消息排队（最多五条），点「纠正方向」可在可介入节点插话。停止可中止运行中的任务或上下文压缩，不回滚已发生的动作。 |
| 运行过程 | 一条临时卡以独立等宽进度条实时展示轮次、本轮/单工具进度、常驻重要节点、上下文占比和耗时；模型提供公开思考摘要时原地更新。 |
| 完成报告 / 最近答复 | 报告保留任务状态、项目、模型、答复和本次关键执行节点（长步骤自动精选并支持展开全部），末尾展示耗时、轮次、本次用量与上下文占用。报告确认投递后删除过程卡。 |
| 富消息 / 简洁模式 | 菜单、历史、通知、运行卡和结果都优先使用 Telegram 原生 Rich Messages；服务端明确拒绝格式时自动兼容文本，也可手动切换简洁模式。 |
| 复制消息 / 文本块 | 新发送的消息允许复制和转发；命令、配置、提示词、成稿等使用独立等宽块，短块附「📋 复制」按钮。简洁模式与格式降级也保留独立文本块。 |

### Claude Code

Claude 通过原生 `claude -p --input-format stream-json --output-format stream-json` 运行，继承 CLI 的模型与推理默认设置，不注入额外提示词。Telegram 会等待原生 `result` 后发送回复与完成报告；忙时的新消息排队，停止操作使用原生 `interrupt`。

运行卡根据原生事件显示「模型正在思考」状态和 Claude 的公开执行进展，关闭答复预览也能看到；不展开模型内部推理正文。用量随 CLI 上报更新，在最终 `result` 到达时校准，重复的流事件与完整消息不会重复计数。上下文通过原生 `get_context_usage` 接口约每 5 秒刷新，显示当前占用和窗口容量，不使用任务累计消耗代替上下文占用。刷新频率受 CLI 和代理上报影响；旧版 CLI 不支持上下文接口时仍可正常会话，缺失的数据保持「未上报」。

模型和推理菜单来自 CLI 初始化时返回的能力列表。支持的模型可显示 `low / medium / high / xhigh / max`，具体选项以当前模型为准；选择后通过原生会话设置修改，并读回实际生效值，CLI 拒绝或限制该值时不会提示成功。这里显示的是实际推理强度，不是直接读取配置文件中的字符串；例如本地验证的 Claude Code 2.1.332 不接受持久化配置里的 `max`，但可通过会话内设置启用。

目前 Claude 适配层不提供中途插话、手动压缩或自动压缩开关，相关按钮隐藏，上下文压缩由原生 CLI 管理。旧版 CLI 若没有暴露读取实际设置的接口，仍可收发消息，但不会显示无法验证的推理档位。本地端到端测试使用真实 Claude CLI 和回环地址上的模型服务，无需真实 API 账号。

Claude 可沿用 cc-switch 代理接管写入原生配置的 `env.ANTHROPIC_BASE_URL` 和认证占位符；Bot 不另建模型客户端。前提是 Bot 进程读取同一套 Claude 配置且能访问代理。新增的本地测试覆盖了这种配置入口、代理返回不同模型名称、连续写入/读取工具调用以及下一条消息的历史保留；它不等于对服务器上的特定 cc-switch 版本和供应商做过验证。

Claude 启动后台任务时，可能先返回一次 `result`，等后台完成后再由原生 CLI 自动继续。Bot 会跟踪原生任务事件，保留运行卡片，等后台任务和后续原生回复结束后再收尾；等待期间下一条消息仍留在队列中，停止操作会调用原生 `stop_task` / `interrupt`。本地真实 CLI 回归覆盖后台完成、后续回复和停止，不额外发送「继续」提示。

Claude 的成功报告标为「本轮回复结束」，轮数按每段原生 `num_turns` 累加，工具节点根据原生 `tool_use` / `tool_result` 展示。原生 `result.success` 只证明本轮正常结束，不能证明模型已经完成用户全部要求。没有后台任务时，模型说「接下来继续」但以 `end_turn` 结束，Bot 会如实结束本轮。日志中的 `Claude result` 行记录 `stop_reason`、轮数、工具请求数、工具结果数和后台状态，可据此区分原生主动结束、后台等待和异常退出，不记录提示词或工具正文。

### 复制需要使用的内容

桥接层直接渲染 Pi、Codex 和 Agy 的原始答复，不额外注入排版提示。需要复制时，可以直接告诉 Bot：「把这段内容放进可复制文本块」。普通文本使用 `copy` 围栏，例如：

````markdown
下面这段可以直接粘贴：

```copy
第一行需要复制的内容
第二行需要复制的内容
```

这里继续解释。
````

`copy` 块保持换行、缩进和 Markdown 字符原样显示，默认展开；已有的代码围栏也支持复制。短块通过 Telegram 的 `copy_text` 按钮直接复制整块，不会向 Bot 发送消息或执行内容。多块时按钮按块编号，每条消息最多展示 8 个快捷按钮。按钮载荷最多 256 字符（本项目按 UTF-16 单位保守计数）；更长的内容保留等宽块，使用客户端的代码块复制功能或长按复制，超过消息容量时分块发送，不会为按钮截断正文。

这些改动对更新并重启后新发送的消息生效。旧消息不会自动解除原有保护，可通过「最近答复」重新发送。显示内容和按钮内容都沿用现有脱敏规则。

### 怎么验证确实是 Telegram 原生富消息

在本人 Bot 私聊发 **`/richcheck`**。无需调用模型：它用 `sendRichMessage` 创建临时卡，用 `editMessageText` 的 `rich_message` 参数编辑同一条消息，再发带「📋 复制」按钮的正式样例并删除临时卡。点击按钮应复制 `ok = 0 < n and a & b`；API 回执校验不代表已经验证手机剪贴板，需在手机上粘贴确认。已有 Bot 正在运行时，也可从项目目录运行 `./start-mac.command --richcheck` 单独验收。

### Ubuntu 后台运行和开机启动

服务模板直接从 `/etc/pi-telegram-remote/config.toml` 读取 `bot_token`、`allowed_user_ids` 与项目配置（文件设为 `0600`）；也可按需取消模板注释改用 `bot.env`。按部署机实际情况调整服务账号、Python 和 Pi 路径后执行：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pi-telegram-remote.service
systemctl is-enabled pi-telegram-remote.service
systemctl is-active pi-telegram-remote.service
```

## 离线验证与真机验收

```bash
python3 -m unittest discover -v
```

测试不需要 Telegram 凭据。安装了 Pi 时，集成测试在临时目录中，先用真实 Pi CLI 创建命名历史，再让桥接查找并接手原会话，直接通过 Pi 原生 `bash` 和 `write` 工具执行命令与修改文件、释放并继续。模型接口只连 `127.0.0.1` 上的固定测试响应，Telegram 是模拟端。未安装 Pi 会跳过该用例。

[配置示例](config.example.toml) · [产品设计稿](设计文档.md) · [systemd 示例](deploy/pi-telegram-remote.service.example) · [开源推进计划](开源推进计划.md)。
