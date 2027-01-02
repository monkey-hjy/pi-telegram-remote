# 原生工作区测试、部署与回退

本页定义如何验收[原生工作区](native-workspace.md)。先按[开发指南](native-development.md)准备独立检出和虚拟环境。沿用[回放规则](topic-replay.md)和[安全要求](../SECURITY.md)。设计目标、离线结果、部署就绪与真人体验分别记录。

## 一、离线测试

从项目根目录执行。测试使用临时目录、假 Telegram 回执、合成图片及脚本 CLI，禁止使用线上 Bot 发送消息或建立第二个轮询器。

```sh
set -eu
PY=.venv/bin/python
"$PY" -B -m unittest discover -s tests -t . -p 'test_native*.py' -v
for round in 1 2 3; do
  "$PY" -B -m unittest discover -s tests -t . -p 'test_topic*.py' -q
  "$PY" -B -m unittest -q tests.test_native_navigation tests.test_native_workspace \
    tests.test_native_progress tests.test_topic_titles tests.test_native_dialogs tests.test_miniapp tests.test_center \
    tests.test_progress_protocols tests.test_questions tests.test_dashboard \
    tests.test_agent_questions tests.test_claude_questions tests.test_workspaces tests.test_poll
done
"$PY" -B scripts/check_release.py --tests-only
"$PY" -B scripts/check_privacy.py
"$PY" -B scripts/benchmark.py --rounds 5
"$PY" -B scripts/check_release.py
git diff --check
git diff --cached --check
```

如已安装相应 CLI，另在隔离环境执行真实程序与回环模型测试。缺少授权的额度测试保持关闭。网页和 Widget 兼容回放需本地 Playwright 与 Chrome。

```sh
PI_REMOTE_TEST_REAL_CLI=1 PI_REMOTE_TEST_REAL_QUOTA=0 .venv/bin/python -B -m unittest -v \
  tests.test_native_media_cli tests.test_topic_native
node scripts/check_center.cjs
node scripts/check_miniapp.cjs
```

## 二、回放矩阵

验证请求的目标、调用次数、消息编号、队列身份、状态变化和清理结果。时间相关用例用可控时钟或有上限的事件等待。每条测试可单独重跑，不能只看显示文字。

| 编号 | 触发场景 | 通过条件 |
|---|---|---|
| N01 | 首次进入、六个话题、不同 Agent、重名项目、两位用户 | 最近五条倒序，正确分页，状态和时间可辨，按钮仅进入本用户的真实话题 |
| N02 | 项目管理、打开服务器项目、运行中列表、空状态、返回 | 同一个导航消息可往返，列表不漏待答项，不自动启动 Agent |
| N03 | 已确认选择后重启、改选、目录消失、目录被替换、其他话题持锁 | 记住有效选择，失效时可改选，不转移旧上下文或绕过项目锁 |
| N04 | 总入口先发消息或附件，重复确认、过期、取消、切换用户 | 明示目标，未确认不下载、不执行。一次输入只投递一次 |
| N05 | 创建、运行、待答、继续、失败、停止、完成、手动改名 | 标题字段规范，长度受限，无原始任务或私密数据。旧话题不会因启动成批改名 |
| N06 | 改名遇到 429、超时、重复事件、状态快速切换 | 无密集重试，不拖慢其他话题，最终状态不会被旧事件覆盖 |
| N07 | 连续进度、排队两条相同内容、取消一条、提前补充另一条 | 运行卡编号稳定，按钮绑定正确队列项，补充后不会在下一轮重复执行 |
| N08 | 等待结构化问题，同时发普通消息；旧卡、跨话题、过期停止确认 | 普通输入排队，回答只回原请求，旧按钮不能操作新任务 |
| N09 | 图片、文档、相册、引用、异常下载、关机与文件清理 | 借用原生输入能力，失败不会单发附件说明，不污染项目，不留下程序自己创建的临时数据 |
| N10 | 结果成功、明确拒绝、回执不明、删除失败 | 正式结果独立投递，仅清理本任务的临时卡，回执不明不重放 |
| N11 | 菜单设置、旧命令、非原生入口、老库升级与回退 | 兼容已有白名单、原生话题、交接记录和消费位置，旧功能不自动开新窗口 |
| N12 | 多项目并发，慢 CLI 或网络停顿，正常退出与恢复 | 其他话题继续工作，关闭前待答与队列检查有效，重启不重放 |

## 三、发布前检查

只从 Git 部署。以下命令中 `TARGET` 为分支，`NEW` 为已推送并验证的完整提交。`REPO`、`ACTIVE`、`RELEASES`、`STATE`、`BACKUP`、`PI_REMOTE_CONFIG`、`UNIT` 和 `PY` 由部署者在受保护环境中提供。`ACTIVE` 是当前服务使用的发布符号链接，`PY` 为服务实际使用的解释器。若部署结构不同，应使用对应服务管理器确认等价操作。任何检查失败都不能继续切换。

1. 比较远端引用、本地开发检出和服务器实际进程目录。检查未跟踪、忽略文件和配置差异，先备份并处理独有逻辑。不强推、不重置、不删除锁。
2. 通过全部离线门禁，在本地只提交相关文件，推送后核对远端 SHA。复核 GitHub CI 的每个矩阵任务。构建产物用于验证，禁止复制到服务器替换代码。
3. 服务器另建 Git 检出，保留旧版本、外部配置与状态。使用同一服务账号、PATH、HOME 运行 `doctor`。本版沿用现有原生私聊菜单，无需再次设置或发送消息。

```sh
set -eu
test -L "$ACTIVE"
OLD=$(readlink -f "$ACTIVE")
test -z "$(git -C "$OLD" status --porcelain --untracked-files=all --ignored)"
test "$(git -C "$OLD" ls-remote origin "refs/heads/$TARGET" | cut -f1)" = "$NEW"
NEXT="$RELEASES/$NEW"
test ! -e "$NEXT"
git clone --branch "$TARGET" "$REPO" "$NEXT"
test "$(git -C "$NEXT" rev-parse HEAD)" = "$NEW"
test -z "$(git -C "$NEXT" status --porcelain --untracked-files=all --ignored)"
(cd "$NEXT" && "$PY" -B -m pi_remote --config "$PI_REMOTE_CONFIG" doctor)
```

## 四、空闲切换与恢复

先检查正在运行的任务、待答、排队、压缩和未确认投递，确认全部空闲。执行者由待重启服务启动时，以下操作须交给独立部署单元，等本轮答复已经投递后再进行。记录旧 PID、InvocationID、当前链接和外部状态位置。切换前再次核对远端及工作树。以下是 Linux 符号链接部署示例，任一启动或就绪检查失败执行回退。

```sh
switch_release() {
  ln -s "$1" "$ACTIVE.next.$$" && mv -T "$ACTIVE.next.$$" "$ACTIVE"
}
check_release() {
  for attempt in $(seq 1 40); do
    pid=$(systemctl show "$UNIT" -p MainPID --value)
    inv=$(systemctl show "$UNIT" -p InvocationID --value)
    if test "$pid" -gt 1 && test "$pid" != "$old_pid" && test -n "$inv" &&
       test "$inv" != "$old_inv" && systemctl is-active --quiet "$UNIT" &&
       test "$(readlink -f "/proc/$pid/cwd")" = "$1" &&
       journalctl "_SYSTEMD_INVOCATION_ID=$inv" -o cat --no-pager | grep -q '首次轮询成功'; then
      return 0
    fi
    sleep 1
  done
  return 1
}
old_pid=$(systemctl show "$UNIT" -p MainPID --value)
old_inv=$(systemctl show "$UNIT" -p InvocationID --value)
test -n "$BACKUP"
test ! -e "$BACKUP"
test ! -L "$BACKUP"
test "$(git -C "$NEXT" ls-remote origin "refs/heads/$TARGET" | cut -f1)" = "$NEW"
test "$(git -C "$NEXT" rev-parse HEAD)" = "$NEW"
test "$(readlink -f "$ACTIVE")" = "$OLD"
umask 077
systemctl stop "$UNIT"
if ! cp -a "$STATE" "$BACKUP" || ! switch_release "$NEXT" ||
   ! systemctl start "$UNIT" || ! check_release "$NEXT"; then
  systemctl stop "$UNIT"
  switch_release "$OLD"
  systemctl start "$UNIT"
  check_release "$OLD"
  exit 1
fi
```

继续核对实际进程目录的 Git SHA、重启计数、本周期日志、无轮询冲突和各入口设置。回退只切换 Git 检出，不还原旧 offset。上一版保留原生话题能力，标题本身已是 Telegram 侧状态，切回代码不会撤销已经显示的名称。需要手动回退时，先确认新版本空闲，停止服务，执行 `switch_release "$OLD"` 并启动后重新验证。

## 五、真实设备和故障边界

真机验收仅在获授权的专用测试 Bot 和测试账号上执行。检查手机侧栏截断、通知、选择图片上传和停止按钮。没有这样的环境时，发布记录必须区分离线回放、真实 CLI 回环、服务器就绪和手机体验。不得为验收向线上 Bot 试发。

| 现象 | 先检查 | 安全处理 |
|---|---|---|
| 标题更新慢 | 是否限流、人工改名、无有效话题编号 | 看话题内进度，等待退避。不要通过重建话题修复 |
| 无法使用上次项目 | 配置、根目录身份、引擎支持和持锁话题 | 重新选择，或进入持锁话题处理。不要删除锁 |
| 任务显示待核实 | 投递回执、原生进程和保存记录 | 核实历史后由用户明确操作，不自动补发 |
| 没收到附件 | 大小、下载返回、模型能力、可写目录 | 分批重发，检查文件是否仍在当前轮次范围内 |
| 轮询冲突 | 当前服务实例、webhook、重复启动 | 停止候选并复核旧实例，不重置消息位置 |

## 六、本版开发回放记录

在 macOS、Python 3.12 的隔离环境中验证。377 项离线检查中 358 项通过，19 项真实环境可选检查按设计跳过。源码分发包、wheel 安装、资源清单和校验值通过检查。170 项并发及交互用例连续三轮通过。另以真实 Codex、Claude Code 和 Pi 进程配合本地模型服务运行 7 项回环，均通过。原有网页和 Widget 的合成回放通过。未向线上 Bot 试发，未验证真实手机的侧栏折行、通知或客户端对手动改名事件的上报。Agy 图像仅核对适配器协议。
