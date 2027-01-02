# 更新记录

## 未发布 · 对话中心与 Agent 交互

- `/start` 和 `/center` 打开实时总览，`/menu` 保留本话题控制台。新增话题命名、项目与引擎筛选、搜索、分组翻页和确认后置顶。支持普通消息兼容入口。旧版普通私聊在明确启用独立中心前仍可使用。
- 新增 `/timeline`、原生文字回答提示、Claude 和 Agy 补充指令，以及 Agy ACP 结构化表单。旧版的「纠正方向」现在要求回复提示消息，防止消息落到其他轮次。Claude CLI 需支持 `--replay-user-messages`。
- 升级沿用现有库，仅增添分区设置。回退前先停用专用入口并等待空闲，再按[回退步骤](docs/topic-replay.md)切回保留的检出。旧版不识别中心按钮，普通私聊会恢复默认项目语义，保留当前 offset，不重放任务。

## 未发布 · 多话题并行

- 简化 `/start` 和 `/menu`：按项目绑定、会话恢复、空闲、运行和待答状态提示下一步。常用入口保留在首页，管理入口收进「更多操作」，菜单关闭会话增加确认。命令和存储格式不变。若需回退菜单，按[发布和回滚](docs/topic-replay.md)切回保留的上一版检出，沿用当前状态库，不回退 offset；重新发 `/start` 更新命令菜单。

- 一个轮询器管理多个私聊话题，隔离执行进程、对话、队列、交接和按钮。不设跨话题 Agent 总数上限。原私聊可继续使用。
- 增加 `/topics`、`/topic`、`/projects`、`/worktree`、`/tasks` 和 `/monitor`；新增 `--include-workspaces` 和可选 `idle_release_minutes`。
- Codex、Pi 和 Claude Code 支持部分原生结构化提问。增加 `/answer` 和 Codex `/plan on|off`，不放宽执行权限。Claude CLI 需支持 `--permission-prompt-tool stdio`。
- 结果以原话题新消息投递；重启不自动重放。旧状态库使用增量表和分区键。systemd 模板改用 `KillMode=mixed` 供主进程先正常关闭 CLI。
- 发布必须遵循[先推送 Git，再用已审核提交部署、重启和验收](docs/topic-replay.md)。

## 0.1.0 候选版本（尚未发布）

### 升级前请核对

- 示例配置的 Token 和白名单均为空。旧 `owner_id` 会和 `allowed_user_ids` 合并。只设置 CLI 路径不再自动启用该后端。需要切换时请列出 `backends`。
- Codex 默认使用 `workspace-write` 和 `on-request`。Agy 默认保留权限确认，改用 `[agy].home` 和 `[agy].skip_permissions` 统一设置。Claude 默认使用 `default` 权限模式。已有的显式高权限配置需要自行复核。
- 以 root 运行 `run` 和 `desktop` 需显式确认。服务模板采用非 root 账号。先以实际运行账号执行 `doctor`，再启动服务。

### 功能与修复

- Pi、Codex、Agy 和 Claude Code 可以分别使用。修正了 Claude 单后端误启 Pi、错误展示交接与最近答复入口的问题。补充 `/permissions` 说明和支持后端的 `/last` 命令。
- 失败、停止和正常结束按后端回执区分。保留错误前已生成的公开答复，失败或结果投递不明时停止处理队列。修正后台任务结束与停止请求交错时的状态。Codex 的完成标记与错误冲突时不再继续队列，启动回执缺少编号时提示核实。
- 修复新设置被旧预约覆盖、Codex 分页异常破坏模型缓存、Agy 与 Claude 设置缺少实际回读仍显示成功的问题。
- 切项目时先锁定目标。继续按钮绑定预览版本。Agy 可从带版本的历史记录核实缺少本地文件的会话，无法确认时拒绝接手。
- 修复历史预览展示非公开内容、工具结果误标成功、SQLite 版本顺序错误、长列表与引用超限、无效 Telegram 回执误判。完善常见凭据清洗和多用户输入切换。

### 性能与开源准备

- 历史文件和节点按版本复用，减少未变化记录的读取和清洗。Claude 用量增量累计，限制高频预览。额度刷新移出任务启动和收尾的等待路径。
- 添加隔离测试、源码与分发包检查、脱敏扫描、合成性能基准、CI 配置、中英文说明和 MIT 许可证。

### 已知限制

Claude 暂无桌面交接和最近答复。Agy 的自定义数据目录取决于 CLI 子命令支持。真实手机投递、登录账号额度与 Linux 服务验收须单独记录。参阅[验收清单](docs/release-checks.md)。
