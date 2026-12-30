# OmniSearch 正式版（Production）与测试版（Staging）隔离与发布规范

本文档定义 OmniSearch **正式版** 与 **测试版（vNext）** 的强隔离边界、测试版启停方式、强制发布门禁（Promotion Gate），以及 vNext 四阶段能力演进路线。

---

## 1. 环境隔离矩阵

| 维度 | 正式版（Production） | 测试版（Staging / vNext） |
|---|---|---|
| **Git 分支** | `main` | `staging/vnext` |
| **工作目录** | `D:\三喜\Agent项目\OmniSearch` | `C:\Users\admin\.t3\worktrees\OmniSearch\staging-vnext-6f6dd5b33fc5914d` |
| **Python 虚拟环境** | `D:\三喜\Agent项目\OmniSearch\.venv` | `<staging-worktree>\.venv`（独立安装，可编辑指向测试版 `src/omnisearch`） |
| **Camoufox 解释器** | `D:\三喜\Agent项目\OmniSearch\.venv-camoufox312\Scripts\python.exe` | 复用同款只读解释器执行测试版 `bridges/camoufox_worker.py`，配置目录隔离在测试运行目录下 |
| **环境配置 `.env`** | 正式版私有 `.env`（禁止测试流程读写） | `<staging-worktree>\.env`（`OMNISEARCH_ENV=staging`，仅含 `Settings` 合法键） |
| **数据库** | 正式版 `omnisearch.db` | 测试版 `D:\三喜\临时文件\OmniSearch测试运行\omnisearch.staging.db`（与运行状态一同隔离在测试版 Git worktree 之外） |
| **运行时与浏览器目录** | `D:\三喜\临时文件\OmniSearch运行` | `D:\三喜\临时文件\OmniSearch测试运行`（含 `chrome-profile`、`ego-scripts`、`objects`、`processes`、`logs`） |
| **REST API 端口** | `127.0.0.1:8000` | `127.0.0.1:18000` |
| **MCP HTTP 端口** | `127.0.0.1:8010` | `127.0.0.1:18010` |
| **Sticky Proxy 端口** | `17897` / 控制器 `19097` | `17997` / 控制器 `19197` |
| **进程监督互斥锁** | `Local\OmniSearch-Agent-Runtime` | `Local\OmniSearch-Staging-Runtime` |
| **Windows 计划任务** | `OmniSearch-Agent-Runtime`（受保护，测试流程禁碰） | **不注册**计划任务；仅按需手动启停 |
| **RSSHub (`127.0.0.1:1200`)** | 由正式版监督进程启停管理 | 测试版仅只读复用 `http://127.0.0.1:1200`，绝不启停 |

> [!IMPORTANT]
> [scripts/staging-native.ps1](../scripts/staging-native.ps1) 内置硬性安全护栏：若工作目录解析为正式版路径、运行目录指向正式版运行目录，或端口命中 `8000` / `8010` / `1200`，脚本会立即报错退出。

---

## 2. 测试版日常开发、运行与检查命令

以下命令均须在测试版 worktree 根目录（`C:\Users\admin\.t3\worktrees\OmniSearch\staging-vnext-6f6dd5b33fc5914d`）下执行：

### 启动 / 状态 / 停止测试版服务

```powershell
# 启动测试版 api(18000)、worker、mcp(18010)（启动前自动执行测试库迁移）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\staging-native.ps1 -Action Start

# 查看测试版服务与共享 RSSHub 只读状态
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\staging-native.ps1 -Action Status

# 停止测试版服务与测试版 sticky-proxy（不影响正式版与 RSSHub）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\staging-native.ps1 -Action Stop
```

### 运行数据库迁移、Lint 与全量测试

```powershell
.\.venv\Scripts\python.exe -m omnisearch.storage.migrate
.\.venv\Scripts\ruff.exe check src tests
.\.venv\Scripts\python.exe -m pytest -q
```

### 运行 AI Engineering Guard (AEG)

```powershell
# 日常开发检查
node "D:/三喜/Agent工具/ai-engineering-guard/bin/aeg.js" check --format agent-summary

# 发布前深度交付门禁
node "D:/三喜/Agent工具/ai-engineering-guard/bin/aeg.js" check --mode deep --policy delivery --format agent-summary
```

---

## 3. 强制推向正式版门禁（Promotion Gate）

`staging/vnext` 上的任何特性在满足以下全部条件前，**禁止合入 `main`**：

1. **静态检查与全量单测/集成测试通过**：在测试版 worktree 中运行 `ruff check src tests` 与 `pytest -q`，全部通过且无跳过或放宽断言。
2. **AEG 深度交付门禁通过**：执行 `node "D:/三喜/Agent工具/ai-engineering-guard/bin/aeg.js" check --mode deep --policy delivery --format agent-summary`，返回退出码 `0`（`outcome: "passed"` 且 `workflow_action: "continue"`），且 `.engineering-guard/modules.yaml` / `tests.yaml` / `.env.example` 与新增模块保持同步。
3. **测试版实机冒烟 + 独立代码审查 + 用户确认**：
   - 在测试版 `18000` / `18010` 端口完成端到端冒烟验证，同时确认正式版 `scripts/windows-native.ps1 -Action Status` 四组件全绿未受影响；
   - 完成独立代码审查并取得用户明确同意推向正式版。
4. **正式版上线与回归**：
   - 将审核通过的 `staging/vnext` 提交通过 PR 或快进/合并合入 `main`；
   - 若 `pyproject.toml` 或 `requirements-local.lock` 有变化，先同步更新正式版 `.venv` 依赖；
   - 在正式版目录执行正式库迁移（`.\.venv\Scripts\python.exe -m omnisearch.storage.migrate`）；
   - 通过正式版 `scripts/windows-native.ps1` 重启并验证 `8000`（API）、`8010`（MCP）、`worker`、`1200`（RSSHub）全部 `healthy`。

---

## 4. vNext（“最强一档”）四阶段演进路线

所有阶段均在 `staging/vnext` 隔离环境下迭代开发与验收，分阶段或整批通过门禁后再推向 `main`：

- **Phase 1：原生采集与多格式提取补强**
  - 升级 [src/omnisearch/extractors/html.py](../src/omnisearch/extractors/html.py) 为多策略清洗（区分文章页与技术文档/代码页，保留代码块语言标注、标题层级与表格结构）；
  - 新增 Office（`docx` / `xlsx` / `pptx`）与 Wikipedia/Wikimedia API 专用快速提取通道；
  - 新增 `map_site` 工具（REST + MCP + CLI）：结合 `sitemap.xml`（含嵌套 sitemap index）、`robots.txt`、链接发现与关键词相关性排序，与现有 `crawl_site` 组成“先探图、再精抓”组合。
- **Phase 2：带证据溯源的结构化抽取（`extract_structured`）**
  - 支持传入 JSON Schema / 字段定义，从已抓取与分块的文档中输出结构化 JSON，并为每个字段自动绑定来源 URL、分块偏移与 E1–E5 证据等级。
- **Phase 3：外部网页加速与中文垂直渠道（原 Firecrawl Tier-5 规划已由以下原生方案替代）**
  - 原未配置的 Firecrawl Tier-5 占位栈已移除；
  - 现由原生 **Keenable**（默认免 Key 搜索 `/v1/search/public` + 快速公开网页 Markdown 抓取 `/v1/fetch/public`，填入 `OMNISEARCH_KEENABLE_API_KEY` 自动切换带 Key 独立额度接口）与 **Agent-Reach** 中文垂直渠道（默认启用 `bilibili`、`v2ex` 及垂直 URL 直读；`xiaohongshu`、`xueqiu` 按需开启）承担。
- **Phase 4：受控页面交互闭环与零摩擦分发体验**
  - 基于现有 `ego-browser` / Patchright 暴露受控的页面交互会话能力（保留登录态、支持点击/展开/翻页/人工接管后再次抽取入库）；
  - 新增 `omnisearch init`（自动探测 Claude Code / Cursor / Windsurf / Gemini CLI / Codex 等客户端，先备份再注入 `omnisearch-mcp` 配置，带 `--dry-run`）与随附 `SKILL.md`。
