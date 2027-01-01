# 0.1.0 开源改造与验收记录

后续多话题开发的测试与发布门禁见[回放矩阵](topic-replay.md)，下方数据为历史版本记录。

本文用于维护者复核源码、性能和分发包。首次使用请读[中文说明](../README.md)或[English guide](../README.en.md)。下文的基线指本次修改前的本地 Git 版本 `4db34b9`，候选版本指本轮修改后的工作区。基线标识只用于本地对照，新的公开仓库未必带有旧历史。

## 1. 改造目的与判定依据

| 目标 | 风险和改动范围 | 通过条件 |
| --- | --- | --- |
| 只安装一个后端即可使用 | 配置节曾隐式启用其他引擎，启动器与命令可能选到不同配置。统一 `config.py`、`__main__.py` 与 macOS 启动器。 | 四种单后端示例各自检查成功，只调用所选 CLI。空白名单、缺少项目和错误路径在运行前拒绝。 |
| 手机显示真实任务状态 | 部分回答掩盖失败，停止与完成重叠，旧预约覆盖新选择。按原生终态收尾，区分请求和确认。 | 失败保留已有公开内容，等待队列不再执行。停止被拒可继续操作。正常完成不被误标为停止。 |
| 接回正确会话 | 目标被占用、版本改变或缓存过期时可能丢失原会话。先取项目锁，按会话 ID 和版本复核。 | 占用时保留原连接。已归档、未释放、版本不符或无法确认的记录不接手。Claude 不显示交接入口。 |
| 大量历史和长任务仍能响应 | 文件重复打开、长首条消息反复清洗、每次更新重新累计所有用量。按签名复用记录与节点，后台扫描，增量统计。 | 结果集合、标题、用量正确。稳定热查询不重开 JSONL。相同样本五轮中位耗时与基线比较。 |
| 降低误操作和数据外泄风险 | 权限默认值过宽，旧按钮可能跨用户生效，消息和示例可能带出敏感内容。收紧默认权限，清理交互状态，先脱敏再截断。 | 未授权聊天无响应。常见凭据不进入消息、按钮和回退文本。分发包无真实配置、会话、密钥和私有日志。 |
| 贡献者能独立复现 | 机器上已安装的 CLI、登录状态和含空格路径可能改变测试结果。分离离线、真实 CLI 与账号测试。 | 不需要任何账号即可跑离线测试和打包。测试缺失、意外跳过、额外包成员、错误许可或无法安装均须失败。 |

## 2. 开发与自查流程

1. **确认起点。** 记录 `git status --short --branch`、`git rev-parse --short HEAD`、`python3.12 -V`。保留已有本地修改。临时目录和合成数据放在仓库外，避免读取现有配置与模型账号。
2. **先复现。** 按下表选最小测试，写出触发顺序、真实结果和预期。竞态用可控的事件顺序制造，检查任务状态、外发消息、队列、锁与数据库记录。测试失败后再改对应模块。
3. **分模块修改。** 启动与权限、后端协议与任务状态、历史与性能、打包与脱敏可以并行。接口变化同时更新适配器、能力表、手机入口、配置示例和说明。一个文件同一时刻由一人负责合并。
4. **每次修复后复测。** 先跑定向测试，再跑不同模块的组合，最后对合并后的完整源码重新检查。任何新增失败先定位，不能用扩大跳过列表代替修复。
5. **检查交付物。** 干净副本和源码包解压后分别测试。另建环境安装 wheel，验证资源、命令、许可和校验值。只有实测过的环境才记为通过，真机和平台 CI 单列。

### 环境准备

在源码根目录执行。运行时和默认单元测试仅需 Python 标准库。完整构建在独立环境安装构建依赖，下列 `ruff` 用于额外静态检查。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install build 'setuptools>=77.0.3' wheel ruff
.venv/bin/python -m pi_remote --help
sh -n start-mac.command
.venv/bin/ruff check --select F,E9 pi_remote scripts tests
git diff --check
git diff --cached --check
```

### 定向检查矩阵

每行都可单独执行 `.venv/bin/python -m unittest -v` 加右侧的模块名。开发时先取消真实集成开关，以免本机安装状态改变结果。

| 检查点 | 重点观察 | 测试模块 |
| --- | --- | --- |
| 安装、参数与权限 | 路径含空格、配置优先级、空白名单、CLI 缺少能力、root 确认、非交互输入 | `tests.test_onboarding tests.test_root_consent tests.test_cli_opt_in` |
| 任务调度与手机交互 | 停止被拒、迟到终态、部分回复后失败、排队、旧按钮、切项目、预约、慢额度请求 | `tests.test_bridge tests.test_runtime_regressions` |
| 三种原生协议 | Codex 模型分页和完整缓存、Agy 版本与配置回读、Claude 后台任务和实际用量 | `tests.test_codex_and_dual_backend tests.test_agy_and_triple_backend tests.test_claude_protocol` |
| 历史与恢复 | 归档和重命名、数据库版本号、符号链接、非公开内容、变更后失效、重启不重做 | `tests.test_history_integrity tests.test_storage tests.test_poll` |
| 状态卡与内容 | 中文和 emoji 分块、长列表、未闭合括号、复制按钮、私密字段、错误回执和清理 | `tests.test_output_privacy tests.test_render tests.test_copy tests.test_rich_http tests.test_rich_lifecycle` |
| 界面与能力 | 上下文、压缩、节点、后端名称、能力差异 | `tests.test_ux_context_and_nodes tests.test_claude_backend_identity` |
| 发布保护 | 合成私有文件、归档成员缺失或重复、空测试、扫描规则、校验文件与防覆盖 | `tests.test_release_checks` |

```sh
unset PI_REMOTE_TEST_REAL_CLI PI_REMOTE_TEST_REAL_QUOTA
.venv/bin/python -m unittest discover -v
.venv/bin/python scripts/check_release.py --tests-only
for round in 1 2 3; do
  PYTHONASYNCIODEBUG=1 .venv/bin/python -m unittest -q \
    tests.test_runtime_regressions tests.test_claude_protocol || exit 1
done
```

隔离检查重新设置 `HOME`、`TMPDIR`、`PATH` 和 `PI_REMOTE_CONFIG`，使用含空格的临时路径与假 CLI 监测意外调用。对照 `tests/test_*.py` 核实每个模块均被发现，检查至少运行一项并且只有显式真实 CLI 用例跳过。变更测试数量时必须核对新增或移除的用例。

## 3. 性能测量

```sh
.venv/bin/python -I -B scripts/benchmark.py --rounds 5 --files 800 --messages 2000 --metadata-bytes 8192
```

脚本生成 800 个合成 Codex 会话，分属 40 个工作目录，登记其中 20 个，预期严格匹配 400 个 ID。第二组为每行加入 8192 字节的 SQLite 首条消息并检查数据库标题。每轮新建目录索引进行冷查询，用同一索引再做热查询。冷查询不清空系统文件缓存。另一次热查询统计 JSONL 打开次数。Claude 场景每个消息 ID 更新两次累计值，2000 条应得到 26000 tokens。结果错误时脚本退出失败。

基线和候选版本使用同一份脚本、同一解释器，避免并发构建干扰。在有原基线提交的检出中可这样准备对照副本，结束后只需移除这次新建的临时目录。

```sh
baseline=$(mktemp -d)
git archive 4db34b9 pi_remote | tar -xf - -C "$baseline"
mkdir "$baseline/scripts"
cp scripts/benchmark.py "$baseline/scripts/benchmark.py"
.venv/bin/python -I -B "$baseline/scripts/benchmark.py"
.venv/bin/python -I -B scripts/benchmark.py
```

### 本次实测

macOS、Python 3.12.13，五轮中位数。时间单位为毫秒。两组候选热查询都没有重新打开 JSONL 文件。

| 场景 | 基线 | 候选版本 |
| --- | ---: | ---: |
| 历史冷查询 | 102.24 | 76.40 |
| 历史热查询 | 33.45 | 6.40 |
| 带 SQLite 长消息的冷查询 | 107.35 | 81.78 |
| 带 SQLite 长消息的热查询 | 39.04 | 12.40 |
| 单次热查询重新打开的文件数 | 400 | 0 |
| Claude 用量累计 | 768.89 | 8.09 |

这些数字只覆盖本地索引和统计。真实模型延迟、Telegram 网络、机器负载及磁盘缓存均会影响用户感受。复核时先确认命中集合、标题、统计总数和文件复用。若耗时持续上升，先在同机空闲时复跑，然后按文件扫描、SQLite 读取、文本处理和统计更新分段排查。

## 4. 脱敏和分发包核对

```sh
.venv/bin/python scripts/check_privacy.py
git status --short --branch
git check-ignore config.toml .env .state/bridge.sqlite3 artifacts/example.log
.venv/bin/python scripts/check_privacy.py --history
```

- **当前源码** 检查 Git 已跟踪文件和未忽略的新文件。实际配置、数据库、会话、私钥、补丁、链接、二进制和过大文件一旦出现在待审集合中，须人工复核。配置示例的 Token 必须为空，白名单必须是空数组。当前源码以零命中为通过条件。Git 忽略规则不能移除已经跟踪的文件。
- **历史文件** 单独扫描本地可达的 Git 文件对象。返回 1 表示存在待核对项目，报告只给对象短 ID、行号与规则。避免把旧内容贴入公开日志。当前工作树的清理不会消除旧记录。这个命令仅适用于 Git 检出，解压的源码包没有 Git 历史。
- **人工检查** 还要看新增文件名、文档截图、补丁删除行、提交身份、分支与标签、讨论、附件、制品和日志。扫描器无法判断全部业务名称或短凭据是否属于私人数据。命中真实凭据应先撤销和更换，按[安全说明](../SECURITY.md)私下处置。不要自动改写历史。

### 构建与安装

```sh
.venv/bin/python scripts/check_release.py
```

完整检查使用临时目录。仅复制预期源码成员，在副本中跑离线测试，并加入九种合成私有文件挑战打包规则。构建 sdist 和 wheel，核对归档清单、文件内容、启动器执行权限及 MIT 许可。解压源码包后重跑扫描与离线测试，发现数和跳过数须与源树相符。最后在新环境中仅从本地 wheel 安装，验证 `pi-telegram --help` 和 `tools.ts`、`public-summary.ts`、`status.html` 均可读。默认退出后清理临时文件。

需要保留已验证的文件时，使用新的输出目录。已有目录会被拒绝，以免覆盖上次验收的产物。

```sh
.venv/bin/python scripts/check_release.py --output-dir dist/candidate-0.1.0
(cd dist/candidate-0.1.0 && shasum -a 256 -c SHA256SUMS)
```

Linux 也可在输出目录运行 `sha256sum -c SHA256SUMS`。两个包都应显示 `OK`。清单用于复核传输完整性，不能证明来源。构建和检查命令均不上传文件。

## 5. 真实 CLI 与手机验收

仅在可以运行本地工具的测试机上执行。真实 CLI 测试使用临时 HOME 和本地服务。未安装的 CLI 会跳过，需逐项查看原因。Agy 登录账号额度查询需要另一个显式开关，普通验收不应触发。

```sh
PI_REMOTE_TEST_REAL_CLI=1 PI_REMOTE_TEST_REAL_QUOTA=0 .venv/bin/python -m unittest discover -v
```

确需核对已登录测试账号的额度时，只运行对应测试。它会访问该账号的额度信息，不纳入默认测试和 CI。

```sh
PI_REMOTE_TEST_REAL_CLI=1 PI_REMOTE_TEST_REAL_QUOTA=1 .venv/bin/python -m unittest -v \
  tests.test_agy_and_triple_backend.RealAgyCliSmokeTests.test_real_agy_cli_quota_probe
```

### 手工验收表

按[README](../README.md)准备独立 Bot 和可丢弃的项目。不要与线上 Bot 共用轮询或测试账号。每项记录操作系统、CLI 及客户端版本、实测结果、失败原因和复测结论。未执行的项目写「未测」。

| 步骤 | 验收动作 | 合格表现 |
| --- | --- | --- |
| 1. 首次启动 | 逐个单独启用一个引擎，执行 `doctor`、`run`、`/start` 和 `/permissions` | 只检查所选 CLI，白名单人数和权限符合配置。未授权用户及群聊不会触发任务。 |
| 2. 首个任务 | 读取 `examples/mac-smoke/验收样例.md` 并指出失败项 | 项目正确，报告包含两项通过、一项空值校验失败。检查项目没有意外写入。 |
| 3. 停止与切换 | 运行一个无副作用的长任务，排队一句话后停止，再尝试切换引擎 | 等待队列清空。根据真实结果显示完成、停止或失败。只能在空闲时切换。 |
| 4. 消息显示 | 发送 `/richcheck`，展开表格，点复制并粘贴。切到简洁模式再试长回答 | 发送、编辑、删除回执均符合预期。粘贴文本为 `ok = 0 < n and a & b`。无重复报告或意外截断。 |
| 5. 同一会话交接 | 分别为 Pi、Codex、Agy 用 `desktop demo --backend 引擎名` 启动，保存唯一标记，退出。手机 `/history` 接手，回复另一标记，`/release` 后在电脑按原 ID 打开 | 两个标记在原会话，其他项目不变。占用、过期和未知版本不可接手。Claude 仅验收关闭会话。 |
| 6. 重启恢复 | 在可丢弃项目中中断测试服务，使用原状态目录重启 | 上次未确认的任务标为待核实，旧按钮不再执行，不自动重做。 |
| 7. 服务部署 | 在 Linux 使用 Git 检出已审核版本，以服务账号运行 `doctor`。核对 systemd 启动、重启、停止和日志 | 以非 root 运行，只有一个轮询进程，启动后私聊有响应，停止后无残余 CLI。日志没有真实凭据或提示正文。 |

## 6. 本次多轮自查记录

| 轮次 | 发现与修改 | 复核结果 |
| --- | --- | --- |
| 基线 | 含空格的临时路径暴露脚本与测试对本机环境的依赖 | 发现 116 项，2 项断言失败，8 项执行错误，12 项跳过。保留用于对照。 |
| 启动与运行时 | 统一配置、修复模拟 CLI 的路径引用，补测试开关、权限、失败后队列、停止与模型回读 | 四个单后端临时配置的 `doctor` 通过。新增异常分支回归后重复测试。 |
| 交叉复查 | 检出 Claude 后台完成与停止交错、Agy 缓存丢失、Codex 历史长消息重复清洗及归档版本顺序问题 | 4 个 Claude 竞态各重复 10 次通过，另核实旧预览拒绝、热查询零重开与元数据变化刷新。 |
| 消息和脱敏 | 截断前未完整过滤摘要、无效消息 ID 误判成功，历史预览可能包含非公开字段 | 先复现摘要和回执的 5 个失败分支。修复后 65 项组合测试通过。默认源码检查零命中。 |
| 交付检查 | 检验异常跳过、缺失模块、模拟配置混入源码包、重复包成员及已有产物被覆盖 | 在临时副本故意把合成配置加入打包清单，检查拒绝该包。正式候选包单独构建。 |
| 再次复查 | Codex 完成标记和错误回执冲突、启动无任务编号、迟到错误和只读状态目录 | 4 个新测试先失败。修复后单独重复运行 62 项运行时与 Claude 用例 3 轮，全部通过。 |

### 最终检查结果

| 环境与方式 | 检查结果 |
| --- | --- |
| macOS，Python 3.12.13，常规测试与隔离测试 | 各发现 203 项，191 项通过，12 项真实集成按设计跳过 |
| macOS，Python 3.11.16、3.12.13、3.14.7，完整分发包检查 | 每个版本的干净源码副本和解压源码包各发现 203 项，191 项通过，12 项跳过。wheel 离线安装、命令入口和资源均通过 |
| macOS，Python 3.12.13，真实 CLI | 203 项中 202 项通过，仅跳过已登录 Agy 账号的额度查询 |
| 当前公开候选文件与解压源码包 | 当前 64 个文件、解压后 68 个文件，规则扫描均为零命中 |
| 尚未执行 | 托管平台 CI、Linux systemd 实机部署、真实 Telegram 收发与手机显示、已登录 Agy 账号额度、全部引擎的真机交接组合 |

Pi 1.1.0 验证原会话恢复、原生工具与公开摘要。Codex 0.180.0 验证握手、创建及恢复请求。Agy 1.6.5 验证配置和 ACP 握手。Claude Code 2.1.352 使用回环模型验证工具、多轮、后台任务与停止。各方模拟服务的回执不能代替真实手机验收。

本地历史扫描在 182 个文件对象中命中 18 处，命令按预期返回 1。人工复核为 8 处示例数字 ID、6 处通用目录注释、3 处回环测试占位凭据和 1 处示例邮箱。没有发现这些值对应真实账号的证据。历史作者身份和未取得的远端数据仍需另审。未重写历史。

## 7. 发布与回退

所有离线检查、候选包复核和拟承诺的真机组合通过后，再确认公开范围、MIT 许可及署名、私密反馈渠道、版本号与变更记录。保留原私库、从审核通过的源码快照建立公开仓库可以避免带出旧记录。公开仓库、打标签、推送或部署均是独立操作。

若候选版启动或交接异常，先停止该实例并核实是否还有 Agent 运行。保存受限的配置、状态库和原生会话备份，记录版本与失败现象。服务器代码仅通过 Git 返回已验证的提交，保留无关未提交修改。确认配置和数据库兼容后再启动单实例并核对 `doctor`、`/start` 和原会话。不要直接复制代码覆盖服务器，也不要自动重放中断任务。
