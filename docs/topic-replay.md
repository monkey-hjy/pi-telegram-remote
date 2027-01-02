# 多话题回放、回归与发布验收

这里的“回测”是重放**合成的** Telegram 更新和 CLI 事件，不是重发生产消息。基线 `a539c1f`：Linux / Python 3.12 隔离离线套件 203 项，191 通过、12 项真实 CLI/额度按设计跳过。旧版单 Bridge、单会话，不能靠此基线证明并行能力。

## 输入和断言方法

用临时 HOME、SQLite、独立项目甲乙、假 Telegram 回执与脚本 CLI。固定两个私聊、同名不同 ID 话题以及可控事件门闩。断言发送方法、chat/thread/message 目标、进程调用次数、文件变化与锁、持久化记录和清理结果；不能只断言卡片文字。用事件或带上限的 `until` 等待，避免依赖固定延时。禁止使用真实 Bot 的第二个轮询器。

| 编号 | 回放顺序 / 注入故障 | 必须满足 |
| --- | --- | --- |
| R01 兼容 | 复用旧库、普通 `/start`、老按钮、普通任务 | offset 不回退，不添加伪话题参数；旧卡失效，普通私聊仍能工作。 |
| R02 隔离 | A、B 不同话题/相同话题名，另一个用户复用 A 的 ID；混入群消息、假回调、布尔/负 ID | 校验在创建执行上下文之前；拒绝误路由和跨用户/跨话题操作。 |
| R03 真并行 | A 的启动/输入 RPC 被门闩阻塞；B、C 等独立项目提交、运行、结束；最后放行 A | B、C 无需等待 A，且不以 2 个或其他固定数为上限；同话题保持顺序。 |
| R04 项目互斥 | 第二话题选择同一目录、目录别名；创建 Git 子项目或 worktree，再尝试同时写入 | 同目录拒绝，不抢锁；独立 worktree 使用不同分支、原树不变。取消或失败不丢已有会话。 |
| R05 通知 | 交错工具事件、草稿、排队、结果；富消息 400、投递超时、删除失败 | 进度只更新本卡；结果发回原话题的新消息，已送达不重发；明确失败才降级；临时卡只清理本任务。 |
| R06 问答 | A 两题，B 同时提问，顺序交叉；按钮、文本回复、多选、重复点击、过期、停止、取消、断线 | 每个原生请求最多回一次，答案不进入 prompt 队列；拒绝跨话题/旧卡；授权和敏感字段不发为问题。 |
| R07 总览 | 两个用户、许多任务、空闲和压缩、刷新/分页、旧停止按钮 | 只可见自己的话题，停止再次核对 run；缺失指标明确留空，不能卡住其他会话。 |
| R08 常驻卡 | 重复开启、重启、编辑同一消息、置顶失败、429、删除、停用 | 不刷屏、不重复置顶、不越权编辑；限流与关闭生效，监控失败不影响运行或结果投递。 |
| R09 恢复 | 正常关闭后恢复、外部会话变化、强制中断、旧 offset 重复投递 | 路由设置保留；会话必须重验；未完成任务标中断，不自动执行历史输入。 |
| R10 退出 | 任一后端抛错、某话题卡清理失败，其他话题继续完成，再 SIGTERM | 单话题失败不杀轮询器。无悬挂问题、进程和任务，租约可重取，异常退出不登记安全交接。 |

## 离线门禁

在源码根目录使用 Python 3.11+，按 [贡献指南](../CONTRIBUTING.md) 建立虚拟环境。在提交中注明失败、跳过原因和未覆盖项；重复并发测试至少三轮。`scripts/check_release.py` 会在干净副本及解压后的源码包中跑全部用例并校验 wheel。

```sh
python -m unittest discover -s tests -t . -p 'test_topic*.py' -v
python scripts/check_release.py --tests-only
python scripts/check_privacy.py
python scripts/benchmark.py --rounds 5
python scripts/check_release.py
git diff --check
```

真实 CLI 仅按需以 `PI_REMOTE_TEST_REAL_CLI=1 PI_REMOTE_TEST_REAL_QUOTA=0` 运行配套回环测试。真实手机测试必须使用已授权的专用 Bot、非生产目录和测试账号：确认 `/topics` 后创建 A、B，分别 `/new` 选不同项目，发送只写测试标记的任务；锁屏检查通知；点错话题、重启后点旧卡、`/monitor off`；对照实际文件和原生 CLI 回执。记录网络、手机通知开关和 CLI 版本，不记录私人正文。未实测不能据此宣称推送或模型调用已经成功。

## 发布和回滚（必读）

1. 开发检出 `git fetch origin`，与目标分支快进同步；检查服务的真实工作目录和进程归属，核对线上未提交差异、配置兼容和状态库权限。**不在运行目录修改、构建或测试。** 保留旧目录与独有补丁，遇到未合并差异先停。
2. 只提交已审阅文件，推送约定的 Git 分支，用 `git ls-remote` 与 `git rev-parse HEAD` 核对相同完整 SHA。先推送再切换，不强推。发布使用独立干净检出，从远端取得该 SHA；核对状态、`doctor`、实际服务用户、启动参数、版本、原生 CLI 与外置配置。不要同时启动第二个 Bot。若版本要求新的操作员确认，不要删掉程序的保护逻辑。
3. 待任务、问答、队列全部空闲后再切换；由待升级 Bot 发起时，必须等本轮最终消息完成投递，交给独立部署进程。无法确认、已有新任务、远端漂移或超时就中止；不在发送答案前同步 `restart`。停服务后保留受限的状态库备份，切换到全新 Git 检出，按需重载 systemd 并启动，保持同一份外置配置和状态目录。
4. 验证 MainPID/InvocationID 确实更新、进程 cwd 与 Git SHA 对应、`is-active`、本次启动日志有 Telegram 验证和轮询就绪、无冲突或重启循环，再做 `/start`、`/tasks`、原话题人工验收。仅创建重启任务不等于验证成功。
5. 启动异常时停止候选、切回保留的旧检出与服务参数并复核就绪；若有新消息已消费，不得以回退旧 offset 的方式重放。先评估状态库兼容性，保留故障副本；不能自动重试结果未知的任务。

## 本次开发回放记录（2027-01-02，Linux ARM64）

- Python 3.12.3。隔离环境中用 `tests.test_topics`、`test_topic_transport`、`test_dashboard`、`test_agent_questions`、`test_claude_questions`、`test_questions`、`test_workspaces` 和 `test_poll` 共 99 项重复三轮，均通过。包含一个启动被阻塞、另五个话题仍能运行的场景，以及切换旧卡、拒绝误停新任务、关机重建后的版本复核。
- 非 root、独立网络命名空间（只有回环）、临时 HOME、真实 CLI、模拟模型服务与模拟 Telegram：`PI_REMOTE_TEST_REAL_CLI=1 PI_REMOTE_TEST_REAL_QUOTA=0 python3 -B -m unittest discover -v`，302 项中 301 项通过，仅跳过已登录 Agy 的真实额度。不要把生产账号带入此测试。完整默认离线套件不运行这 15 项可选测试。
- `tests.test_topic_native` 同时启动两个 Codex 0.180.0 进程。A 请求被门闩阻塞；B 用原生 Plan 的 `request_user_input` 询问导出格式，模拟按钮回答后验证模型端收到选项，B 先完成，再放行 A。断言两个 PID、原生会话、目录不同，结果只到各自原话题。另验证 Claude Code 2.1.358 的 `AskUserQuestion` 与 Pi 1.6.1 扩展的回答回到原生请求。Agy 1.6.7 覆盖配置与握手，不声称有原生问答卡。
- 在旧版和改造版上均复现了 Pi 1.6 的测试会话保留 `--no-tools`，导致回环写入用例失败。改为用原生默认工具建立测试会话，不在恢复用户历史时开启被禁用的工具。Claude 有需要非 root 的原生工具用例，改用隔离的普通用户执行测试。Pi 首轮提问还复现了等待 `prompt` 与等待回答互相阻塞，修复后重跑通过。
- 未在自动回放中调用线上模型、发送真实 Bot 消息或验证手机锁屏推送。线上轮询就绪、用户设备的呈现与通知是分开的验收项。


## 对话中心附加回放

`python -m unittest -v tests.test_center tests.test_progress_protocols` 使用合成更新及原生协议事件检查私聊隔离、错话题、重放、旧按钮、分页、定向回答、操作记录、Agy 表单和多请求结束顺序。配有 Playwright 和 Chrome 的开发机可执行 `node scripts/check_center.cjs` 进行离线 Widget 回放。真实 CLI 回环测试还覆盖 Claude 补充指令在同一任务内收到后续结果。Agy 的真实握手与模拟表单测试分开记录。

在专用测试 Bot 中使用 `/start`、`/center plain`、`/center setup`，核对侧栏跳转、置顶、文字回答和 `/timeline`。客户端呈现、推送和账号能力需单独核实。回退时保留 SQLite 的最新消费位置，停服后将新检出移至保留目录，旧检出恢复到 systemd 工作目录，启动后只验本次 InvocationID 下的就绪记录。若已经消费新消息，请勿恢复备份覆盖数据库。

## Mini App 发布与回退

网页是可选入口。Linux 使用 Nginx 的 SCGI 模块和独立 HTTPS 主机，Bot 保持单进程轮询。示例配置适用于 tgbot 开头的四段式 DNS 名称和名为 pi-telegram-remote 的 Certbot 证书。请按实际环境在开发检出收紧主机匹配并核对 Nginx 用户组。静态资源随 Python 包分发。只有白名单私聊通过官方签名校验后才能看到项目。

1. 运行 `python3.12 -B -m unittest -v tests.test_miniapp`，再按上文执行完整门禁。在有 Playwright 的机器运行 `node scripts/check_miniapp.cjs` 及 `WEBKIT=1 node scripts/check_miniapp.cjs`。后者使用本机安装的 Playwright WebKit。回放用临时数据库、合成启动数据和假 CLI，覆盖网页到真实 Unix 套接字的交互，不会向 Telegram 发消息。
2. 在独立 Git 检出确认远端 SHA、原服务工作目录、配置与状态权限，执行 `doctor`。部署文件应链接到已推送的独立发布检出。`deploy/miniapp.service.conf` 为 systemd drop-in，`deploy/miniapp.nginx.conf` 为独立的 Nginx http 级配置，`deploy/miniapp-renew` 为证书续期钩子。默认未设置 `PI_REMOTE_MINIAPP_SOCKET` 时不开启网页服务。Nginx 须具备套接字组访问权限。示例使用有权设置套接字组的服务账号。
3. 切换时核对全部空闲、备份状态并保留旧检出。`nginx -t` 通过后平滑重载。检查 systemd 新启动周期、Bot 轮询就绪和本机网页接口日志，核对 HTTPS 证书、静态资源与未登录 API 拒绝结果。切勿用线上 Bot 回放测试消息。
4. 在发布检出用服务的配置和解释器执行下列命令。菜单只修改白名单私聊，不改 Bot 全局菜单。已有自定义菜单时会拒绝覆盖。

```sh
python3 -B -m pi_remote.web_menu enable --config "$PI_REMOTE_CONFIG" --url "$MINIAPP_URL"
python3 -B -m pi_remote.web_menu verify --config "$PI_REMOTE_CONFIG" --url "$MINIAPP_URL"
```

回退先在新检出运行 `python3 -B -m pi_remote.web_menu restore --config "$PI_REMOTE_CONFIG" --url "$MINIAPP_URL"` 恢复默认私聊菜单。确认空闲后停服，撤销本次建立的三个配置链接，运行 `nginx -t && systemctl reload nginx`，将服务工作目录切回保留的旧检出，执行 `systemctl daemon-reload` 和 `systemctl start pi-telegram-remote`，复核新启动周期和轮询。保留最新状态库及 offset，不用旧快照覆盖已消费消息。

## 单一菜单入口

仅适用于已配置并核实 Mini App 的私聊。停止服务、保留最新状态备份后，在已发布的独立检出执行。工具独占轮询锁，按配置中的白名单逐个核实私聊网页入口，只移除该私聊中本项目的命令列表和有明确消息编号的总览、监控卡。对存在其他来源命令的私聊拒绝清理。清理不会发送新消息。

```sh
python3 -B -m pi_remote.web_menu tidy --config "$PI_REMOTE_CONFIG" --url "$MINIAPP_URL"
```

重新启动并复核服务。原专用话题保留为非执行入口，避免误将旧回复提交给默认项目。Bot API 无法列举私聊历史，不能用连续编号猜测旧消息。未登记的历史卡和超过平台删除时限的消息可能保留。单一入口模式下，打开入口只保留最近一次确认的快捷卡，旧卡超过删除时限则可能留存。

恢复时先停服，执行同一命令将 `tidy` 换成 `classic`，再重启。用户可用 `/start` 重新注册菜单并打开总览，用 `/monitor` 重建监控。已经删除的旧消息不可还原。不要回滚数据库消费位置。

## 原生聊天切换

使用独立检出运行 `python3.12 -B -m unittest -v tests.test_native_dialogs`。已安装 CLI 时可另行执行 `PI_REMOTE_TEST_REAL_CLI=1 PI_REMOTE_TEST_REAL_QUOTA=0 python3.12 -B -m unittest -v tests.test_native_media_cli tests.test_topic_native`，在临时 HOME 和本地模型回环核验图像输入、计划和问答。

先核对当前私聊为本项目的网页按钮或已配置的原生命令。按上文 Git 发布流程确认无活动任务、停服并备份状态。在新检出用原配置运行下列命令后启动服务。原生模式保留五个菜单命令，其他手动命令可用。核对菜单回读、进程版本和新启动周期的轮询记录。所有白名单都启用原生模式后，原网页只提供切换提示。

```sh
python3 -B -m pi_remote.web_menu native --config "$PI_REMOTE_CONFIG" --url "$MINIAPP_URL"
```

回退时等待空闲并停服，在新检出将上面的 `native` 换为 `web`，恢复原 Mini App 菜单，再切换回保留的旧检出，重新启动并检查就绪。不要还原旧消费位置。只移除本程序已登记的旧快捷卡，不删除话题、用户输入或结果。
