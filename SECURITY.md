# 安全与隐私

## 使用边界

把能和 Bot 私聊的账号当作能操作服务主机的账号。专用 Bot、专用非 root 系统用户、单人白名单和独立的测试目录是建议的起点。多人需要彼此隔离时，分别使用 Bot、系统账号、配置、状态目录、CLI 数据目录和项目权限。多人加入同一白名单会共享项目、会话、历史、模型选择和可见的结果。清除旧按钮与待输入状态只防止误操作。

- 只响应白名单用户本人在私聊中发送的消息及按钮。旧配置中的 `owner_id` 也会授权。定期核对白名单，移除无效项，限制能读取配置的系统账号。
- 项目目录只指定工作位置。原生 CLI 可能读取该账号能访问的本地文件、扩展、环境变量、Git 配置和远程连接设置。不要把生产密钥、可用的部署凭据或无关私有仓库放进试跑账号。需要更严的边界时，用系统权限或隔离环境执行。
- `/permissions` 显示桥接配置。Pi 使用原生工具和扩展。Codex 默认启用工作区写入沙箱并拒绝交互批准。Agy 默认取消交互权限请求。Claude 使用原生默认权限模式，桥接层无法回答交互授权。显式放宽权限、额外参数和后端自身配置都会影响行为。旧设计稿中的逐路径授权和回收站不生效。
- `/stop` 无法撤销已完成的文件修改或远程操作。重启、中断和消息回执不确定时先核对项目和原生会话。只在确认旧终端已退出后登记交接。不要用删除锁文件的方式抢占会话。

## 数据去向

| 位置 | 可能出现的数据 | 建议 |
| --- | --- | --- |
| Telegram 私聊 | 用户问题、项目名、历史标题与片段、模型与额度、公开进度、命令或路径摘要、代码、答复、报错 | 只发送允许进入聊天记录的内容。新消息允许复制与转发。删除临时卡不能撤销已经送达的通知或副本。 |
| 本地配置与进程 | Bot Token、白名单、目录、CLI 路径与权限 | 文件权限设为 `0600`，放在项目外。交互试跑用 `run --prompt-token`。桥接进程不会将 `TELEGRAM_BOT_TOKEN` 和 `PI_REMOTE_CONFIG` 传给 Agent 子进程，同账号仍可能读到配置文件。 |
| `state_dir` | SQLite 数据库、锁文件、更新偏移、近期设置、任务状态、会话 ID 与文件版本、Bot 与聊天编号、待处理消息编号，升级后可能有旧表数据 | 目录权限设为 `0700`。每套服务使用独立目录。备份和日志也按私有数据处理。 |
| 各 CLI 和模型服务 | 原生会话、工具调用、项目内容、认证状态和模型请求 | 核对 CLI 原生配置、数据目录和服务条款。关闭桥接进程不会清除原生历史。 |

`live_preview` 默认关闭。关闭后仍会发送进度与正式报告。常见凭据、私钥块和含认证信息的 URL 在显示前会尽量遮盖。自动规则可能漏掉自定义格式、分段信息和业务数据。请勿把凭据发给 Bot，也不要直接公开日志或终端截图。

## 报告和处置

优先通过仓库的 **Security → Report a vulnerability** 私下报告。如果仓库尚未启用该入口，使用维护者已公布的私密联系方式。没有私密渠道时，只在公开 issue 中请求建立联系，等取得私密渠道后再发送细节。不要在公开 issue、PR、CI 输出或附件中张贴可识别数据。

报告请提供版本、系统、Python 和 CLI 版本、影响范围、预期与实际现象、使用模拟数据的最小复现。删去 Token、用户和会话 ID、用户名、真实路径、主机地址、项目内容及工具正文。不要上传 `config.toml`、`.env`、数据库、会话目录、整份日志或原始补丁。

怀疑凭据已泄露时，停止相关 Bot 实例，通过凭据签发方撤销并更换受影响凭据，核对访问记录、会话和项目改动。清理最新文件后，还应复核历史版本、制品、日志、缓存和公开副本。变更仓库历史前应先和维护者协调并保留受限备份。

## 发布前检查

在 Git 检出目录执行 `python3.12 scripts/check_privacy.py`，另用 `python3.12 scripts/check_privacy.py --history` 查看本地可达的历史文件对象。两者都只输出位置和规则，避免复制命中内容。检查结果需要人工复核。尚未取得的远端引用、提交身份、提交消息、路径历史、讨论、附件和托管平台日志不在文件内容扫描范围。详见[发布核对步骤](docs/release-checks.md)。

## Private reporting

Use the repository's **Security → Report a vulnerability** option if enabled, or a private contact published by the maintainer. If neither is available, ask for a private channel in a public issue without sharing sensitive details. Include versions, impact, expected behavior and a minimal synthetic reproduction. Exclude credentials, identifiers, logs, paths and real session data. Stop the affected instance and revoke exposed credentials promptly.
