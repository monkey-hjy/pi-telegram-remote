# pi-telegram-remote

通过 Telegram 私聊，把同一台 Ubuntu 上已经保存的 Pi Coding Agent 会话接到手机上。找任务、选模型和调推理强度都能点按钮；不提供 Telegram 到服务器的通用 Shell。

## 首次运行

需要 Python **3.11+**、可运行并配置好模型的 **Pi Coding Agent**，以及可以出站访问 Telegram Bot API 的网络。不需要公网入站端口。桥接代码只依赖 Python 标准库；受信工具扩展使用 Pi 自带的运行时。已用 Pi **1.1.0** 验证；旧版本缺少禁用 MCP 等隔离参数或安全握手时不启动远程 Pi。

**在 Mac 上试跑：** 准备好本机的 `config.toml`（`owner_id` 是你的个人数字 ID，而非 Bot 的 ID），从终端执行 `./start-mac.command`，或在 Finder 双击该文件。脚本优先读取已导出的 `TELEGRAM_BOT_TOKEN`。缺少变量时会提示在终端隐藏输入。看到 `已验证 @...` 后，在手机私聊对应机器人，发 `/start`。如果配置的是仓库内的 `examples/mac-smoke` 试跑项目，可试「读取验收样例.md，把三项结果用表格发给我」。前台试跑时保持终端打开，按 `Ctrl+C` 停止。不要与 Takopi 或其他接收消息的服务同时使用一个 Bot。

在项目根目录进行配置（示例使用 Ubuntu Bash）：

```bash
# 首次准备，不覆盖已有配置
cp -n config.example.toml config.toml
chmod 600 config.toml
# 编辑 config.toml：填本人 Telegram 数字 ID 和一个实际存在的项目绝对路径。
# 专用工作区使用 mode = "workspace"，agent_dir 与电脑通过 SSH 使用的 Pi 一致。
python3 -m pi_remote doctor  # 离线检查，不需要 Bot Token，不会调用模型

# 用 BotFather 为这个工具准备独立的 Bot。不要复用正在运行 Takopi 的 Bot。
read -rsp 'Telegram Bot Token: ' TELEGRAM_BOT_TOKEN; echo
export TELEGRAM_BOT_TOKEN
python3 -m pi_remote run
```

推荐使用专用非 root 账号。在手机打开 Bot，发 `/start` → **模型** → 点一个可用模型，再发一句「列出项目根目录有哪些文件」。控制台会显示 Pi 确认后的模型；列表为空时请先用服务所用账号完成 Pi 的提供方配置。已有 webhook 时程序退出，不会替你清掉它。`--config <文件>` 放在子命令前面；不指定时读取当前目录下的 `config.toml`。

### 已经是 root 时如何启动

在服务器终端正常执行 `python3 -m pi_remote run`。若当前有效用户是 root，程序会先说明风险；输入 **`ALLOW ROOT`** 后才继续。回车、输错或取消都不会启动。普通用户不需要确认。

systemd 等无交互终端默认拒绝 root 启动。管理员确认安全后，可以在 `run` 后加上 `--confirm-root`，例如：

```bash
python3 -m pi_remote --config /etc/pi-telegram-remote/config.toml run --confirm-root
```

这个参数只确认当前启动，不会提权，也不能在 Telegram 中设置。若把它写入 systemd 的 `ExecStart`，它会对该单元之后的每次启动生效；随仓库提供的服务模板仍默认用 `piagent`。以 root 运行时，确保其他用户不能改写服务程序、Pi 可执行文件和配置，并使用 root 自己的私有状态目录（`0700`）。文件权限由运行账号、项目模式和手机授权共同决定。

## 手机接手电脑上的任务

**已有普通 Pi 会话**：退出电脑端正在使用它的 Pi（仅关闭 SSH 窗口不一定会结束 tmux 中的进程）。在同一个服务账号、同一份配置下执行：

```bash
python3 -m pi_remote sessions '配置校验'                 # 项目名、会话 ID、标题
python3 -m pi_remote handoff demo 会话ID --confirm-closed
```

手机发 **`继续：配置校验`**，看项目和最后一句，点「继续此任务」。恢复的是原工作目录、原会话文件和 Pi 当前保存的分支，不是把摘要粘贴到新对话。`handoff` 是你对“普通终端已退出”的明确确认，不会猜测或抢占一个正在运行的进程。交接后不要绕过锁再用裸 `pi` 打开同一会话。

**以后省掉手工交接**：通过下面的入口在电脑上使用 Pi。它按项目持锁，当前会话正常退出后自动释放；手机端用「释放给电脑」或 `/release` 交回。

```bash
python3 -m pi_remote desktop demo           # 电脑新建任务，可用 Pi 的 /name 命名
python3 -m pi_remote desktop demo 会话ID     # 接续手机已经释放的原任务
```

`desktop` 是人在本机操作的原生 Pi 终端，为这次启动的会话协调互斥，并不是 Telegram 命令。两端必须使用同一 `state_dir`；未通过包装入口的其他 Pi 进程不会遵守这把锁。会话被外部改动、异常退出，或在终端里另切了一段会话时，重新核实后再 `handoff`。未持久化的会话不能恢复。电脑上与 Ubuntu 独立安装的另一套 Pi 不会自动同步。生产目录应在操作系统层也对服务账号只读。

## 手机上有哪些操作

| 操作 | 效果 |
|---|---|
| 模型 / 推理强度 | 从 Pi 实时取选项；常用在前，支持翻页。运行中改设置只对下一项任务生效。 |
| 历史任务 / 会话节点 | 按名称或部分名称搜索，同名按项目区分；预览当前分支的最近节点，不会打断当前任务。 |
| 直接发话 / 纠正方向 / 停止 | 空闲时启动；忙时新消息排队（最多五条），点「纠正方向」可在可介入节点插话。停止不回滚已发生的动作。 |
| 运行过程 | 一条临时卡展示当前轮次、实际工具进度和耗时；模型提供公开思考摘要时原地更新。没有公开摘要就只显示真实阶段。 |
| 完成报告 / 最近答复 | 报告先给出任务状态、项目、模型和答复，耗时、轮次及本次用量放在末尾，输入/输出、缓存及会话累计可展开。报告确认投递后删除过程卡；审批回执与原 Pi 历史保留。 |
| 富消息 / 简洁模式 | 菜单、历史、审批、通知、运行卡和结果都优先使用 Telegram 原生 Rich Messages。按钮仍可点击，差异用 `diff` 代码块。服务端明确拒绝格式时使用兼容文本；也可手动切换简洁模式。旧配置中的 `widgets` 不再决定新消息格式。 |

### 怎么验证确实是 Telegram 原生富消息

在本人 Bot 私聊发 **`/richcheck`**。无需调用模型：它用 `sendRichMessage` 创建临时卡，用 `editMessageText` 的 `rich_message` 参数编辑同一条消息，再发正式样例并删除临时卡。只有发送、编辑回执中确实出现 `Message.rich_message.blocks`、样例表格与代码内容匹配、折叠块中有原生表格、删除成功才报通过。请在手机上再展开「运行详情」并检查代码里的 `<` 和 `&`。HTTP 200 或纯文本回退不算通过。

已有 Bot 正在运行、只想单独验收时，可从项目目录运行 `./start-mac.command --richcheck`，脚本可直接使用环境中的 Token。这只向已配置的本人私聊发样例，不启动第二个轮询进程；要让日常对话使用新代码，仍需重启原桥接服务。

模型只会在提供公开摘要时显示「思考摘要」（例如 Responses 的 `reasoning_summary_text` 事件）；原始内部推理、加密数据和签名不发送。摘要不进最终报告或桥接数据库。最终投递不确定时不重复发送，只将过程卡改为投递提示；删除被拒绝时改写原卡，短时断网则稍后或重启后继续清理。此清理指 Telegram 聊天，不删除 Pi 原会话或修改手机通知历史。

格式依据：[原生 Rich Messages](https://core.telegram.org/bots/api#sendrichmessage) · [编辑富消息](https://core.telegram.org/bots/api#editmessagetext) · [块结构与限制](https://core.telegram.org/bots/api#rich-message-formatting-options)。普通消息不是用 MarkdownV2 冒充富消息；`answerCallbackQuery` 这类原生按钮提示按平台限制仍是简短文本。

## 手机文件管理

在 `config.toml` 的 `[[projects]]` 中，将专用工作目录设为 `mode = "workspace"`。该目录里的普通文件可以直接读取、新建、修改、删除或移动，也可以创建子目录。配置示例使用此模式。旧配置省略 `mode` 时继续只读，显式配置的 `read-only` 和 `reviewed-worktree` 也继续生效。后者只允许在独立 Git 工作树中审批单次文本替换。

| 手机上要做的事 | 操作 |
|---|---|
| 临时查看外部日志 | 发「读取 /data/log/xxx.log」。Bot 先检查服务账号的访问权限，通过后展示申请。点「仅允许这一次」，结果才交给当前 Pi 会话。 |
| 长期允许一个文件或目录 | 在申请卡上选具体文件、`/data/log` 或 `/data`。选择目录时默认授予「完整文件管理」，也可以切换为仅记住本次操作的权限。卡片会显示完整范围。 |
| 主动允许一个目录 | 发 `/grant /data/log`，点「完整文件管理」，核对目录后点「确认永久授权」。该目录及子项都适用，包括随后新建的文件和目录。 |
| 管理已有授权 | 发 `/permissions` 查看和撤销。权限绑定本人、Bot、项目、运行账号和文件对象。服务重启后保留。已经撤销的授权不能用于执行等待中的操作。 |
| 移动或改名 | 说出来源和包含新名字的完整目标路径。两个位置都已授权时直接执行。缺少权限时，同一张卡列出两端的授权状态。新建和移动遇到同名目标都会停止。 |
| 删除与还原 | 删除会将对象移入回收站。部署机上用 `python3 -m pi_remote trash-list` 查看编号，使用同一配置运行 `python3 -m pi_remote restore 编号` 还原。还原需要原父目录存在且原位置空闲。 |

系统权限取决于 **Bot 进程的有效账号**。例如用 root 登录 SSH、用 `piagent` 运行服务时，每次文件操作都按 `piagent` 校验。OS 可检测的拒绝会直接返回。实际执行前再次检查双方的权限、对象和目标位置。

目录按实际路径授权。普通文件的隐藏名称、可执行位和目录名称不影响申请或授权继承。可以申请系统账号能遍历的目录，包括其主目录或 `/`。每次操作仍按目标的文件权限、ACL 和服务挂载检查。目录别名的审批显示实际目标路径，移动或删除授权目录本身需要覆盖该操作的上级授权或单次批准。

桥接代码、运行配置、状态、Pi 会话和 `[permissions].protected_paths` 中的路径保留保护。项目外的 Git 检出和 Git 元数据保留修改限制。服务器代码在本地或隔离区修改，经 Git 提交、推送及部署。文件工具使用真实目录和普通文件，链接文件本身、多重硬链接、设备、特权文件及虚拟挂载受操作限制。识别出的凭据内容不会经文件工具交给模型。长期授权需要文件系统能提供可验证的对象身份。

每次文本或 Base64 写入最多 16 KiB。文本读取支持按行预览，大型 `.log` 返回尾部，Base64 读取适用于 16 KiB 以内的二进制文件。文件在同一挂载内移动时直接改名，支持二进制。跨挂载支持 32 MiB 以内的普通文件，校验内容后发布为私有副本，原件进回收站。目录移动和回收检查最多 1000 项、24 层。一次性授权的整目录操作先显示预检统计。

### Ubuntu 后台运行和开机启动

服务模板使用 `/etc/pi-telegram-remote/config.toml` 读取参数，从 `/etc/pi-telegram-remote/bot.env` 读取 `TELEGRAM_BOT_TOKEN=你的Token`。环境文件设为 root 所有、模式 `0600`。按部署机实际情况调整服务账号、Python 和 Pi 路径。模板启用了 `ProtectSystem=strict`，需要管理的工作目录和外部目录必须已存在，并加入服务的 `ReadWritePaths=`。手机授权受该挂载限制。

在已通过 Git 获取对应版本的部署机上，安装调整好的 `pi-telegram-remote.service` 后，执行：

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

测试不需要 Telegram 凭据。安装了 Pi 时，集成测试在临时 HOME 和临时 Git 工作树中，先用真实 Pi CLI 创建命名历史，再让桥接查找并接手原会话，通过真实工具扩展请求审批、写入一处修改、释放并继续。模型接口只连 `127.0.0.1` 上的固定测试响应，Telegram 是模拟端。未安装 Pi 会跳过该用例。

真机验收建议先用只读测试项目：① `/start` 后点选模型及强度；② 按部分任务名接手昨天记录并追问上一轮的细节；③ 让 Pi 输出两列中文表格、一段含 `<` 和 `&` 的代码及一个 15 行 `log` 代码块，核对手机上的行列、复制与折叠；④ 再用**测试工作树**分别拒绝和批准一次改动，核实文件与回执一致。本地测试不等同于 iOS/Android 实际渲染，也不证明服务器已经部署。

[配置示例](config.example.toml) · [产品设计稿](设计文档.md) · [systemd 示例](deploy/pi-telegram-remote.service.example)。systemd 模板未安装，账号、路径、Python/Pi 版本、会话目录及需要的写权限必须按机器调整；代码通过 Git 部署，遇到服务器未提交改动先保留并停止。
