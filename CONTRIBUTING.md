# 贡献指南

[原生工作区设计](docs/native-workspace.md) · [构建与开发](docs/native-development.md) · [测试、部署与回退](docs/native-acceptance.md)

**禁止直接改运行目录。** 开发检出完成修改和回归，先推送 Git 并核对远端提交，再用干净检出部署、重启并验收。参见[维护约束](AGENTS.md)、[多话题开发设计](docs/topic-development.md)和[回放与发布流程](docs/topic-replay.md)。

欢迎提交带有最小复现的修复。公开讨论使用示例项目和合成数据。涉及私人内容、凭据或敏感细节时，请先读[安全说明](SECURITY.md)。

## 开发环境

使用 macOS 或 Linux 和 Python 3.11 及以上版本。在源码根目录执行下列命令。无需创建真实 Bot 或填写配置。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install build 'setuptools>=77.0.3' wheel
.venv/bin/python scripts/check_release.py --tests-only
```

## 一次改动的流程

1. 用 `git status --short` 了解已有修改。保留无关文件，按一个可验证的问题划分改动。先写清楚触发条件、预期结果、用户影响和失败时如何恢复。
2. 在 `tests/` 用临时目录、假 CLI 或回环服务写回归。用 `.venv/bin/python -m unittest -v tests.test_history_integrity` 这样的定向命令复现问题。避免依赖真实主目录、账号和机器上的 CLI。包含空格、中文和非默认配置路径的情况也要测试。
3. 修改对应模块。涉及后端能力时同步检查 `pi_remote/backend.py`、适配器、命令入口和手机菜单。考虑任务失败、取消、重启、旧按钮和回执不确定时的表现。配置变更要更新示例、两份 README 和升级说明。
4. 重跑定向测试，再做整体验收。对性能改动，用相同的脚本和数据量分别跑基线与候选版本，同时检验结果集合、调用次数和中位耗时。
5. 提交前核对 `git diff`、`git diff --cached` 和未跟踪文件。只纳入相关文件。PR 写明变更动机、影响、测试命令、跳过原因和已知限制。按 MIT 许可证贡献自己有权提供的内容，保留必要署名。

```sh
git diff --check
.venv/bin/python scripts/check_privacy.py
.venv/bin/python scripts/check_release.py
.venv/bin/python scripts/benchmark.py --rounds 5
```

完整检查在临时目录构建源码包和 wheel，默认退出时清理，无发布动作。使用 `--output-dir` 指定一个新目录可保留已验证的两种包和校验清单。新增随包文档或资源时同步修改 `MANIFEST.in`、`pyproject.toml` 中相应的打包配置及 `scripts/check_release.py` 的预期清单。删除旧测试前核对其覆盖范围，不能通过减少发现数来掩盖失败。

## 测试层次

- 日常开发用 `python3.12 -m unittest discover -v`。提交前用 `scripts/check_release.py --tests-only` 复核隔离环境，检查测试发现和跳过原因。
- 本机已安装 CLI 时，可用 `PI_REMOTE_TEST_REAL_CLI=1 PI_REMOTE_TEST_REAL_QUOTA=0 python3.12 -m unittest discover -v`。用例会运行真实可执行文件并在临时目录执行工具，模型请求使用本地模拟服务。不要将真实账号带入 CI。
- 真实 Bot、手机显示、账号额度和桌面交接的验收分开记录。详见[开发与验收矩阵](docs/release-checks.md)。

## For contributors

Use a disposable directory and synthetic data. Add a focused regression, run the offline suite and the packaging commands above, then include the observed results and any skipped checks in the PR. Keep private reports out of public issues. Update both READMEs for user-visible changes. Contributions must be yours to share under the MIT license.
