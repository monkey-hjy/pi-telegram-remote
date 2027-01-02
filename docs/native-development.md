# 原生工作区构建与开发指南

[使用场景](native-workspace.md) · [验收与发布](native-acceptance.md) · [贡献指南](../CONTRIBUTING.md) · [安全与隐私](../SECURITY.md)

## 一、环境与独立检出

目标为 Linux 或 macOS，Python 3.11 以上。桥接程序运行只依赖标准库。构建用 `build`、`setuptools>=77.0.3` 和 `wheel`。仅需安装启用的引擎。Node.js、Playwright 与 Chrome 用于旧界面兼容回放，不是原生聊天的运行依赖。

开发前读 `AGENTS.md`、`CONTRIBUTING.md`、`SECURITY.md`、`docs/topic-development.md` 和 `docs/topic-replay.md`。以下命令在非运行目录执行。先确认远端、开发和运行版本及三个工作区的差异，保留无关文件。示例新目录、分支名和输出目录可替换。

```sh
git status --short --branch --untracked-files=all
git worktree list
git ls-remote origin refs/heads/main
git fetch origin
git worktree add -b feature/native-chat ../pi-native-chat origin/main
cd ../pi-native-chat
python3.12 -m venv .venv
.venv/bin/python -m pip install build 'setuptools>=77.0.3' wheel
.venv/bin/python -B -m pi_remote --help
.venv/bin/python -B scripts/check_release.py --tests-only
```

离线套件在临时 HOME 下使用假 CLI 与合成更新，不要求真实账号。开发检出无需复制生产配置。日常执行 `python -B -m pi_remote` 从检出运行。若需安装到独立环境，可先完成下文分发校验，再在该环境安装校验通过的 wheel。

## 二、配置与本地运行

使用独立普通用户、专用测试 Bot、无生产数据的可丢弃项目。把 `PI_REMOTE_CONFIG` 指向仓库外权限为 0600 的 TOML，`state_dir` 独占并设为 0700。首次配置参考 [config.example.toml](../config.example.toml)。设置个人账号白名单、`backends`、默认引擎、`[[projects]]` 的项目名与绝对路径。各后端的本地登录由对应 CLI 管理。配置、访问凭据、会话目录和原始日志不能进入 Git 或测试夹具。

```sh
: "${PI_REMOTE_CONFIG:?请先指定外置配置}"
.venv/bin/python -B -m pi_remote --config "$PI_REMOTE_CONFIG" doctor
```

`doctor` 核验 CLI 参数及本地配置，不调用模型或核实手机。仅在专用测试环境、原轮询器未运行且确实需要真机联调时执行下一步。测试菜单需要在同一 Bot 上显式启用话题及侧栏。已有网页入口的迁移见[切换步骤](topic-replay.md#原生聊天切换)。

```sh
.venv/bin/python -B -m pi_remote --config "$PI_REMOTE_CONFIG" run
```

不要为同一个 Bot 再启动轮询进程。原生模式所需的是 Bot API 出站连接，不需要新建公网端口。原有网页部署可保留独立 HTTPS 提示页以备回退。

## 三、构建可交付物

```sh
.venv/bin/python -B scripts/check_privacy.py
.venv/bin/python -B scripts/benchmark.py --rounds 5
out="$(mktemp -d)/verified"
.venv/bin/python -B scripts/check_release.py --output-dir "$out"
(cd "$out" && shasum -a 256 -c SHA256SUMS)
git diff --check
git diff --cached --check
```

Linux 若没有 `shasum`，可用 `sha256sum -c SHA256SUMS`。校验脚本在干净副本和解压的源码包中重复跑测试，校验清单、wheel 安装、命令入口和资源读取。它不会发布。输出路径必须尚不存在。新增普通 `pi_remote/*.py` 和 `tests/test_*.py` 由脚本自动收集，新增随包说明须同步更新 `MANIFEST.in` 和 `scripts/check_release.py`，运行时非 Python 资源还需更新 `pyproject.toml`。

## 四、实现地图

| 所有者 | 主要职责 | 依赖边界 |
|---|---|---|
| `telegram.py`、`topics.py` | 私聊、回调和话题校验，更新去重，按话题分发，生命周期管理 | 一个 Bot 一个轮询器。不得按标题猜目的地 |
| `center.py`、`dialogs.py` | 一条可编辑导航、短票据、Agent 与项目、筛选和新建 | 使用现有会话快照。导航锁中不等待模型、文件下载或其他话题运行 |
| `topic_session.py`、`state.py` | 绑定、标题、偏好、目录租约、安全恢复 | 将展示标题与用户业务标题分开。持久化仅存必要元数据 |
| `bridge.py`、`ui.py`、`questions.py` | 有序输入、进度、操作按钮、队列、问答、结果 | 按轮次和消息编号判定。已发出且未确认的操作不能自动重发 |
| `activity.py`、`presentation.py`、`rich.py` | 将真实后端事件转换为手机可读内容 | 兼容文本与富消息。终态、用量、步骤各有独立来源 |
| `attachments.py`、`workspaces.py` | 临时输入、Git 项目发现和目录复核 | 获得租约后才取件。取消、失败及结束均回收本轮文件 |
| `backend.py`、各适配器 | 原生 RPC、app-server、stream-json、ACP | 不提升权限，不将授权请求降为普通问答 |
| `web_menu.py`、`web_gateway.py` | 声明私聊菜单、切换入口、保留旧版回退 | 原生模式不依赖网页授权。旧模式不得自动切换 |

### 身份、并发与数据约束

1. 由 Bot、私聊与话题编号确定工作会话。普通私聊编号 0 仅在内部使用。只有白名单本人能触发操作。导航按钮绑定原消息、渲染版本、私聊、来源话题和期限，长参数保存在服务端。
2. 新任务使用原 FIFO。总入口确认后的第一条输入进入已核实话题的队列，重启后不恢复待选正文、队列、待答正文或未完成的执行。不同话题可并发，物理目录仍互斥。
3. 偏好按 Bot 和私聊隔离，仅用于推荐。复用已绑定话题的引擎和项目标识，读取时核对当前后端及目录身份。配置或目录变化时必须重新选择。显示快捷入口不能取得租约、释放占用者或自动运行。
4. 状态标题只读取会话快照，按话题合并更新、去重并处理限流。慢编辑不得阻塞输入和结果。重启不批量改旧标题，遇到人工命名优先尊重人工选择。切换或停服时结束后台刷新。
5. 同一轮运行卡通过单个消息编号编辑。打开队列视图后进度事件不得使正在点击的列表指向另一条任务。操作绑定稳定队列编号和运行编号。问答保留独立卡、真实请求映射及过期校验。
6. 数据库保持旧版本可读。新增偏好按需写入既有分区，缺项按首次使用处理。禁止持久化用户输入作为自动标题、真实问题、附件内容、文件编号和一次性票据。展示算法不能影响底层会话恢复。

### 修改与复核顺序

先用合成输入写可复现用例，再改所属模块和定向测试。导航与偏好、标题同步、进度与队列可以独立开发，各自提交测试证据。集成时统一复核话题锁、菜单行为、权限、回退与兼容模式。不得将真实 Bot 当成测试夹具。合并前检查本轮差异与未跟踪文件，发布步骤见[验收指南](native-acceptance.md)。
