# CI 与定时工作流失败根因分析报告（RCA）

> 关联 Issue：`#17`、`#12`、`#11`（以及巡检告警 `#10`，在 `Scheduled Health Check` 恢复通过后由 `ops-alert-upsert` 自动回评关闭）
> 证据来源：GitHub Actions 运行日志（`49769684024`、`49320121396`、`47790733259`、`47775520108`）

## 1. 失败运行日志取证汇总

| 工作流 | Run ID | 触发方式 / 分支 | 失败 Job / Step | 退出码 / 状态 | 根因分类 |
|---|---|---|---|---|---|
| `CI` | `49769684024` | `push` / `main` (`f5291af`) | `test` (ID `153325008100`) / `Run pytest` | `exit 1` | 测试/代码回归（POSIX `file://` URI 解析缺陷）+ Action Node.js 20 弃用警告 |
| `Scheduled Health Check` | `49320121396` | `schedule` / `main` | `health-check` / `Run quality and test health checks` (`pytest -q`) | `exit 1` | 同上（`tests/services/test_interact.py` 在 Linux 上抛出 `FileNotFoundError`） |
| `Scheduled Health Check` | `47790733259` | `schedule` / `main` | `health-check` / `Run quality and test health checks` (`pytest -q`) | `exit 1` | 同上，并触发 `report-alert` 创建告警单 `#10` |
| `Issue Triage` | `47775520108` | `issues` (`#9`) / `main` | `triage / triage` / `Label and post triage guide` | `HTTP 502` | 上游 GitHub REST API 瞬时 502 波动（调用方 `retries: 0` 无重试）+ 缺少手动验证与失败诊断 |

### 1.1 `CI` (`49769684024`) 与 `Scheduled Health Check` (`49320121396`、`47790733259`) 关键错误堆栈

三个运行均在同一测试用例如实机（`ubuntu-26.04`，Python `3.12.16`）上失败：

```text
FAILED tests/services/test_interact.py::test_ego_interact_keeps_session_and_closes_cleanly
- FileNotFoundError: [Errno 2] No such file or directory:
  'tmp/pytest-of-runner/pytest-0/test_ego_interact_keeps_sessio0/ego-scripts/interact-4ff2a1d7c35e410ba05fce8d36cb333f.mjs'
```

- **直接原因**：`test_ego_interact_keeps_session_and_closes_cleanly` 的 mock runner 使用 `raw_uri.removeprefix("file:///")` 解析模块 URI。在 Windows 下 `file:///D:/...` 去掉 `file:///` 后仍为绝对路径；但在 Linux 下 `file:///tmp/...` 会把根目录 `/` 一并剥离，变成相对路径 `tmp/pytest-of-runner/...`，导致 `Path.read_text()` 抛出 `FileNotFoundError`。
- **附带配置告警**：`actions/checkout@v4` 与 `actions/setup-python@v5` 触发 GitHub Actions Runner 的 Node.js 20 弃用告警（强制在 Node.js 24 上运行）。

### 1.2 `Issue Triage` (`47775520108`) 关键错误日志

```text
RequestError [HttpError]: Server Error
  status: 502,
  url: 'https://api.github.com/repos/qiezixin-peng/OmniSearch/issues/9/labels?per_page=100',
  data: { message: 'Server Error' }
##[error]Unhandled error: HttpError: Server Error
```

- **直接原因**：复用工作流 `qiezixin-peng/automation-kit/.github/workflows/issue-triage.yml@main` 在处理 Issue `#9` 时，`actions/github-script@v7` 默认 `retries: 0`，遇到 GitHub API 瞬时 `502 Server Error` 后直接未捕获退出；此外本仓库 `.github/workflows/issue-triage.yml` 缺少 `workflow_dispatch` 验证通道与失败诊断作业。
- **后续观测**：同一工作流在后续新 Issue 触发的运行（`49461584620`、`49774386756`、`49975530336`、`50173342783`）均已恢复成功。

## 2. 已落地的修复措施（堆叠分支 `ai/issue-11` 及本次补全）

> 说明：本任务堆叠于未合入分支 `ai/issue-11`（提交 `864b10f`、`79efb9c`），上述工作流与测试核心修复已由前置提交落地在当前分支历史中；`origin/main` 侧仅在 `7f57a78` 单独修复了 `test_interact.py`，三个 `.github/workflows/*.yml` 仍待合入本分支改动。

1. **跨平台 `file://` URI 解析修复与回归测试**（提交 `864b10f`，[tests/services/test_interact.py](../tests/services/test_interact.py)）
   - 新增 `_file_uri_to_path()`，使用 `urllib.parse.urlsplit` 与 `urllib.request.url2pathname` 兼容 Windows 与 POSIX 绝对路径及 URL 编码路径。
   - 新增单元测试 `test_file_uri_to_path_preserves_posix_root_and_decodes_local_uri`，覆盖本地文件 URI、POSIX 根路径 mock 与非法 scheme 校验。
2. **工作流加固与可观测性补全**（提交 `864b10f`、`79efb9c` 及本次工作区补全）
   - [.github/workflows/ci.yml](../.github/workflows/ci.yml)：`push`/`pull_request` 增加 `ai/dev` 分支，补充 `workflow_dispatch`；升级并 SHA 锁定 `actions/checkout`（`v7.0.1`）与 `actions/setup-python`（`v7.1.0`）；补充 job/step 超时、失败 `::error` 注释与 `$GITHUB_STEP_SUMMARY`。
   - [.github/workflows/scheduled-health.yml](../.github/workflows/scheduled-health.yml)：升级并 SHA 锁定 `checkout`/`setup-python`，补充 job/step 超时、`::error` 注释与 `report-alert-failure` 失败诊断作业（含步骤级 `timeout-minutes: 3`）。
   - [.github/workflows/issue-triage.yml](../.github/workflows/issue-triage.yml)：新增 `workflow_dispatch` 验证作业 `triage-dispatch-verify`（SHA 锁定 `actions/github-script@v9.0.0`，设置 `retries: 3` 并输出错误摘要），并新增 `triage-failure-diagnostics` 失败诊断作业（含步骤级 `timeout-minutes: 3`）。
   - [tests/test_workflows.py](../tests/test_workflows.py)：校验三个工作流的触发条件、最小权限、全作业步骤级超时、Action SHA 锁定、重试、核心执行命令、输入参数及本 RCA 文档完整性。

## 3. 验证记录

- **CI 远端验证（`ai/issue-11` PR #13）**：`run 49777958444` 在 Ubuntu 26.04 / Python 3.12.16 下安装 `.[dev]`、`ruff check src tests` 与 `pytest -q` 均通过（exit code `0`），无 Node.js 20 弃用告警。
- **本地全量验证**：
  - `.venv/Scripts/ruff.exe check src tests` 通过。
  - `.venv/Scripts/python.exe -m pytest -q` 全量通过。
  - `node "D:/三喜/Agent工具/ai-engineering-guard/bin/aeg.js" check --format agent-summary` 全量 8 个套件通过。
