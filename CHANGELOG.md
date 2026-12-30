# Changelog

本项目的公开版本变更记录保存在此文件。

## 0.5.3 — 2026-12-30

- 原生接入 Keenable 独立网页搜索与公开网页快速 Markdown 抓取（默认免 Key，配置 `OMNISEARCH_KEENABLE_API_KEY` 自动切换带 Key 正式接口；支持连接池复用、代理回退、5 条批量抓取及 MCP `use_keenable_fallback` 开关）。
- 接入 Agent-Reach 中文垂直社区渠道（默认启用 `bilibili`、`v2ex` 及垂直 URL 直读；通过 `~/.agent-reach/state.json` 精确检测渠道状态避免未添加源误报；新增 V2EX 热榜 90 秒缓存与 Keenable `site:v2ex.com` 历史贴回退）。
- 新增快搜软尾窗超时（`OMNISEARCH_SEARCH_FAST_TAIL_SECONDS`，默认 4s），快速 API 源就绪后避免被慢浏览器拖尾且不误触发熔断；深度研究保持严格双通道完整等待。
- 移除未配置的 Firecrawl Tier-5 占位栈与冗余 `brave_browser` 适配器（保留 `brave_api` 配 Key 按需启用），拆分 `providers/factory.py` 与 `services/acquisition_helpers.py`，并修复 `test_rust_go_parity.py` 使用 `cargo metadata` 动态解析产物目录。

## 0.5.2 — 2026-12-29

- Google 轻量搜索在结果就绪后提前读取，减少慢脚本和视频嵌入导致的超时。遇到限流、访问拒绝或验证页时停止重试。
- 按请求应用浏览器资源过滤，避免切换过滤规则时重复打开同一配置目录。
- 新增可选的本机 CONNECT 代理，供已校验公网地址的文档和跳转请求使用。默认关闭，沿用原有网络设置。

## 0.5.1 — 2026-12-29

- 修复 MCP stdio 在输入管道仍然打开时收到终止信号无法及时退出的问题。保留原有 5 秒退出验收标准。

## 0.5.0 — 2026-12-29

- Windows Lite 支持 Go 服务、Rust 内核和按需启动的 Python 浏览器进程，保留 Python 引擎和原 MCP 地址。
- 改进 Google 链接处理、代理网络下的 DNS 解析、研究任务恢复和文档下载重试。
- 区分 Wikipedia 暂时繁忙、异常响应和正常空页，提供独立诊断与有限重试。
- 增加 Windows 引擎切换及启动失败自动回退。外部来源仍可能限流，尤其是 OpenAlex。

## 0.4.2 — 2026-12-17

### Fixed & Improved

- **禁用后台静默拉起 Ego 浏览器、HTTP 404/410 抓取短路与 Ego Lite v2.3.1 API 兼容**：
  1. 新增 `Settings.ego_fallback_enabled`（`OMNISEARCH_EGO_FALLBACK_ENABLED`，默认 `false`），在 `build_runtime()` 中统一关闭 `DocumentAcquisitionService`、全部浏览器搜索适配器（`BrowserSearchAdapter` 及 `GoogleBrowserAdapter`、`DuckDuckGoBrowserAdapter`、`RedditBrowserAdapter`、`XBrowserAdapter` 等子类）的后台 `ego_browser` 回退，并将 `PageInteractionService` 在 `backend="auto"` 且 `handoff_to_user=False` 时的默认后端切换为无头 `patchright`；仅在显式请求 `backend="ego"`、`handoff_to_user=True` 或手动开启开关时才调用 Ego。
  2. 在 `DocumentAcquisitionService._fetch` 新增 `_TerminalHttpStatusError`，遇到 `404` / `410` 等明确不存在响应直接短路失败，避免触发无头浏览器与桌面浏览器级联重试（`403`/`429`/`5xx` 仍保留浏览器回退）。
  3. 更新 `fetchers/ego_scripts.py` 以兼容 Ego Lite `0.6.5.30` / `ego-skills v2.3.1`，改用 `createTaskSpace` / `useTaskSpace` 替代已移除的 `taskSpace`（同时保留旧版运行时回退与 `EGO_TASK_SPACE_NAME_IN_USE` 重名自动重试）。

## 0.4.1 — 2026-12-17

### Fixed & Improved

- **Google 代理区域自适应域名、浏览器池保活与 Linux CI 修复**：
  1. `GoogleBrowserAdapter` 根据 `StickyProxyManager` 当前出口地区动态匹配首选前端域名（如日本/韩国节点优先直连 `www.google.co.jp`、香港节点优先 `www.google.com.hk`、台湾/新加坡/美欧节点分别匹配对应前端），避免日区/美区出口首跳固定打向 `.hk` 引起的冷启动超时，并在代理轮换后自动切换未尝试的备用域名。
  2. 将默认浏览器会话池空闲保活时间（`OMNISEARCH_BROWSER_POOL_IDLE_SECONDS`）由 `90s` 延长至 `300s`，减少多轮研究间隙的冷启动惩罚。
  3. 修复 `tests/services/test_interact.py` 中 POSIX `file://` URI 解码（改用 `url2pathname(urlsplit(raw_uri).path)`），消除 GitHub Actions Linux CI 与每周定期巡检的前导 `/` 丢失故障。

## 0.4.0 — 2026-12-16

### Added & Changed

- **磁盘空间治理、浏览器防膨胀与全量维护 GC（P0/P2）**：
  1. 修复 `RuntimeMaintenanceService` 永久豁免 `chrome-profile/acquisition` 及 `Default` 大小写碰撞漏回收的历史缺陷，补充 3 级嵌套 `patchright`/`camoufox` 活跃目录保护与子目录真实 `mtime` 判定，新增按源 LRU 数量上限（`acquisition` 默认最多保留 16 个、各浏览器源默认最多保留 8 个）、空目录清理及符号链接/Windows 目录联接（`_is_reparse_point`）与 `is_relative_to` 路径边界防护；`DocumentAcquisitionService` 改为按小写源站域名共享资料目录，单页面外链上限裁剪至 100 条，并拦截反爬挑战页、登录墙与未渲染空 SPA 壳直接入库；`interact_page` 在会话关闭或驱逐时自动删除临时浏览器资料目录。
  2. 为 `ScraplingFetcher`、`PatchrightFetcher` 与 `interact_backends` 注入后台模型下载与磁盘缓存限制开关（禁用 Chromium `OptimizationGuideModelDownloading`、组件更新与后台网络，限制磁盘/媒体缓存上限），浏览器池容量提升至 `4`，且 `ScraplingFetcher` 在常规页面导航超时但会话存活时仅回收标签页而不销毁驻留浏览器进程；修复 Windows Python 3.14 下 `CamoufoxFetcher` 子进程管道 `_transport` GC 报错。
  3. 消除 SQLite `document_chunks.text` 的正文重复落盘（改为基于 `DocumentVersionRow.text` 偏移切片重建，并在 `search_chunks` 中使用 SQL 1-based `substr` 切片与命中词数排序，兼顾 >1,500 chunk 文档与旧库仅 chunk 有文本的兼容行），压缩 `search_results.raw_payload` 中的嵌套冗余字段，移除未使用的 `search_sources` / `source_adapters` 空表定义，并在维护任务中新增分块压缩、`WAL` 检查点、重解析点安全的孤立对象清理、归档日志保留上限及残留 `.tmp` 清理；MCP 服务首次维护延迟缩短至 `45s`。
- **智能查询选源、`site:` 域名过滤、代理跨区轮换与学术/网页源提速（P0/P1）**：
  1. MCP `search`、`search_batch` 与 REST `POST /v1/search` 在缺省 `sources` 时由硬编码默认扇出升级为 `select_default_sources` 动态启发式选源；`MultiSourceSearchService` 在存在 `site:` 或 `domain` 限定时自动跳过不支持域名过滤的非目标源，并通过 `rewrite_query_for_native_source` 将 `site:<host>/<path>` 改写为原生检索词（为 `github`/`gitlab`/`huggingface` 保留 `owner/repo`），避免电商/政务等站点查询误冲击学术与代码 API；`SearchPlanner` 仅在学术意图下为反例核验子问题附加 `ACADEMIC` 类别，并校准 `ResearchExecutionService` 多语种覆盖率阈值与通用缩写词误判。
  2. 私有粘性代理在构建 `OmniSearch-Egress` 时剔除重复的 `[HEALTHY:*]` 包装节点并按物理 `(server, port)` 去重，对 `proxy_providers` 与资产目录同步实施路径边界与重解析点防护，限流/传输故障轮换时优先跨地理区域（如从受限香港出口跳往日本/新加坡/台湾/美国低延迟出口），并在启动时对超过 1 MiB 的 `mihomo.log` 自动轮转。
  3. Google 搜索禁用 `load_dom` 并拦截非核心遥测/小组件域名，提速 `/goto?` 并行跳转解析，同时将 `browser_global_concurrency` 默认提升至 `2` 解除 `google` 与 `duckduckgo` 全局串行阻塞；DuckDuckGo 全面切至 `scrapling` 隐蔽回退链并将总预算压至 `<=26s`；修复 `ArxivAdapter` HTML 回退 `size=10` 触发 `HTTP 400` 误熔断的缺陷（映射合法分页 `>=25`、Atom/HTML 统一清洗查询冒号、收敛超时预算），并为 `OpenAlexAdapter` / `CrossrefAdapter` 增加 `OMNISEARCH_POLITE_EMAIL` Polite Pool 支持与长 `Retry-After` `429` 快速失败。
- **可观测性降噪、工具人体工学与超大文件模块化拆分（P2/P3）**：
  1. 抑制 `httpx`/`httpcore`/`trafilatura`/`scrapling` 第三方 `INFO` 刷屏、OAuth `.well-known` `404` 探测访问日志及 Windows Proactor 客户端断连噪音；`fetch_page`（含 URL 校验异常）、`interact_page` 与 `call_advanced_tool`（支持 `web_search` 等常用别名）将预期业务错误统一包装为 `ToolError`；`PageAction` 兼容 `wait`/`sleep`、`ms` 与 `wait_selector.value` 直觉写法；`windows-native.ps1` 改为 `python -m` 直启、锚定 `rsshub` 完整入口路径以消除 `index.mjs` 进程误杀风险，并精确记录无子进程 Leaf PID。
  2. 拆分 `storage/repository_ranking.py`、`providers/api/discovery_media.py`、`providers/catalog_extended.py` 与 `apps/mcp/gateway.py`，所有源码文件行数均降至 450 行架构阈值以下。

## 0.3.2 — 2026-12-03

### Added

- **`lite` 模式新增进程内全能力按需网关 `call_advanced_tool`**：
  - 在 `omnisearch-mcp --profile lite` 下默认暴露 **11 个工具**（10 个核心高频工具 + `call_advanced_tool`），调用方 Agent 可直接通过 `call_advanced_tool(tool_name="list")` 自发现其余 14 个进阶工具（`crawl_site`、`merge_search_results`、`verify_claim`、`list_sources`、`get_document`、`search_batch`、`fetch_batch`、`close_interact_session` 等）并在单进程内直接执行，无需重启或由用户手动切换配置模式，同时保持工具 Schema 体积低于全量版的 56%。

## 0.3.1 — 2026-12-03

### Changed

- **轻量化单进程与精简 MCP 工具面默认模式**：
  1. `omnisearch-mcp` 新增 `--profile lite|full`（并支持 `OMNISEARCH_MCP_PROFILE` 环境变量）：`lite` 模式仅暴露 10 个核心高频工具（`search`、`map_site`、`fetch_page`、`extract_structured`、`interact_page`、`search_documents`、`research_start`、`research_status`、`research_get_result`、`get_provider_diagnostics`），工具 Schema 体积压缩超过 50%；完整 24 工具模式通过 `--profile full` 完整保留。
  2. Windows 原生启动脚本 [windows-native.ps1](scripts/windows-native.ps1) 新增 `-Mode Lite|Full`（默认 `Lite`）：默认仅常驻单进程 `omnisearch-mcp`（附带惰性 6 小时后台维护协程与 5 分钟健康巡检计划任务），不再默认拉起独立 `omnisearch-api`、`omnisearch-worker` 与 `rsshub`，大幅降低常驻内存；需要 REST 接口或 RSSHub 时可通过 `-Mode Full` 一键恢复四服务模式。
  3. 更新 [antigravity-session-start.ps1](scripts/antigravity-session-start.ps1) 健康探针，仅探测 `127.0.0.1:8010/mcp` 避免在 `Lite` 单进程模式下误触发恢复。

## 0.3.0 — 2026-12-03

### Added & Changed

- **Phase 1 — 采集与发现增强**：
  1. 自适应多策略 HTML-to-Markdown 解析（区分常规文章与技术文档，自动保留代码语言围栏与正文结构）。
  2. Office OOXML（`.docx` / `.xlsx` / `.pptx`）安全提取，具备流式解压预算（单成员/累计未压缩大小与成员数上限）及工作表/行列/幻灯片数量防护，避免恶意压缩包 OOM。
  3. Wikipedia Action API 快速直达路径，直接提取百科摘要与结构化条目。
  4. 新增 `map_site` 站点地图发现引擎：融合 `robots.txt`、嵌套 XML Sitemap 与首页链接抓取，按查询相关性排序返回候选 URL。
- **Phase 2 — 证据溯源结构化提取**：
  - 新增 `extract_structured` MCP 工具及 `/v1/map`、`/v1/extract` REST 接口，按用户提供的 JSON Schema 输出校验后的 `data`，并为每个填充字段附带 `document_id`、`chunk_ordinal`、`start_offset`、`end_offset` 与 E1–E5 证据评级引用（`citations`）。
- **Phase 3 — 可选外部引擎适配**：
  - 新增零 AGPL 纯 HTTP `FirecrawlAdapter`（Tier-5 可选补充通道，默认关闭、零额度开销，仅在显式启用与配置凭据后按需接入）。
- **Phase 4 — 受控交互式页面与一键客户端接入**：
  - 新增 `interact_page` / `close_interact_session` MCP 工具，支持 `click`、`fill`、`press`、`scroll`、`wait_selector`、`evaluate_text` 等受控多轮浏览器交互（Patchright / Ego TaskSpace 双后端，会话 LRU/上限驱逐与安全清理；遇到登录墙或人机验证时返回 `handoff_required=true` 移交用户）。
  - 新增 `omnisearch init` 一键向导（支持 `claude_code`、`claude_desktop`、`cursor`、`windsurf`、`gemini_cli`、`codex`，写入前自动生成时间戳备份）及配套 `docs/agent-skill/SKILL.md`。
- **安全加固与发布治理**：
  - 引入隔离式 `staging/vnext` 工作流（`scripts/staging-native.ps1` 与 `docs/staging-and-release-workflow.md`），防止研发验证污染 Production 运行时；
  - 强化全链路浏览器 SSRF 防护（`context.route` 拦截、重定向与文档导航跳转记录、IPv6 ULA/尾部点号拦截）、严格 `session_id` 与浏览器资料目录隔离校验，同步 `.engineering-guard` 元数据并完成全量回归验证（248 passed）。

## 0.2.0 — 2026-11-27

### Changed

- 全面架构模块化、文档源扩展、别名归一化与运维自治理增强：
  1. **私有粘性代理防死锁与并行测速恢复**：移除无用 `rule-providers` 与多余 `lazy: false` 代理组，
     仅保留 `OmniSearch-Egress` 控制出口并锁定 `proxy-server-nameserver` 为直连 IP DNS
     （`223.5.5.5`、`119.29.29.29`），保留原有 Fake-IP 远端解析行为并消除启动后台探测风暴；
     拆分配置生成至 `sticky_proxy_config.py` 并新增 `diagnostics()`；`_rotate_unlocked`
     通过 Mihomo `/group/.../delay` 并行测速优先切换低延迟可用节点，`ensure()` 在控制器存活
     时优先无损切换路由而非直接重启进程。
  2. **浏览器引擎拆分与 Google SERP/跳转深度调优**：将 `search_engines.py` 拆分为 `base.py`、`google.py`、
     `duckduckgo.py`、`brave.py`、`social.py`、`academic.py`（保留兼容导出）；为 Google
     搜索补齐摘要提取（`div.VwiC3b` / 真实 SERP `N54PNb` 同级非标题容器兜底）与
     `role="heading"` 卡片识别，支持乱序 `<meta refresh>` 多跳 `/goto?` 解析与 `Semaphore(3)`
     单客户端复用（消除 7/9 链接丢弃），并将 `_managed_profile_dir()` 移出单次抓取超时预算；
     向 Brave、Reddit、YouTube、X、Google Scholar 与 Google Patents 统一推广
     `disable_resources=True`、等待选择器与私有代理绑定。
  3. **文档检索源与别名归一化**：新增 `WikipediaAdapter`（`wikipedia`）与 `MdnDocsAdapter`
     （`mdn`）并注册到 `SourceCategory.DOCUMENTATION`，`SourceRegistry.select` 在无直属文档源
     时自动回退至 `WEB`；新增 `aliases.py`（将 `google_browser`/`ddgs`/`gh`/`wiki` 等常见别名
     归一化），并接入快速搜索、MCP 规划校验与 `/v1/sources/{source_id}`。
  4. **超大模块治理、运行期诊断与定期 GC**：拆分 `scrapling_options.py`、`camoufox.py`、
     `search_models.py` 与 `apps/mcp/planning_helpers.py`；为浏览器池与 DoH 缓存增加统计并在
     `/v1/provider-diagnostics` 与 `get_provider_diagnostics` 中透出 `runtime` 状态；新增
     `RuntimeMaintenanceService`（支持 Worker 每 6 小时自动执行及 `POST /v1/maintenance`
     按需清理孤立 `draft`、过期 `provider_attempts` 与闲置 `chrome-profile` 目录）。
- 代理出口控制、搜索通道与安全校验全链路修复：
  1. `StickyProxyManager` 同步复制 `proxy_providers` 与 `ruleset` 目录，生成独立的
     `OmniSearch-Egress` 选择器组与强制 `MATCH,OmniSearch-Egress` 回环规则，消除 `fswatch`
     缺目录报错并使节点轮换真正作用于搜索流量，同时将死节点探测窗口从 6 个扩至 12 个。
  2. 浏览器搜索引擎优化：Google/DuckDuckGo 启用 `disable_resources=True`、补充结果等待选择器与
     缩短就绪等待；Google 支持从 `ping` 属性及经由私有代理（`follow_redirects=False` +
     Meta/HTML/JS 跳转提取）解析 `/goto?...` 重定向，不再大规模丢弃有效结果；DuckDuckGo 将
     Lite HTTP `202` 识别为限流挑战并轮换出口，托管浏览器超时调优至 `10s`，所有托管搜索在
     `curl: (35)` / 连接关闭等传输错误时自动触发节点轮换。
  3. 修复 `SearchPlanner._query_for` 缺少 `SourceCategory.DOCUMENTATION` 导致的 `KeyError`，
     并在 MCP `research_start` 中先完成方案与来源名校验再持久化任务，避免产生孤立 `draft`
     垃圾记录，同时在报错中列出有效来源 ID。
  4. `validate_public_url` 优先使用国内直连可达 DoH 端点（`dns.alidns.com`、`doh.pub`，4 秒
     超时与 300 秒 TTL 缓存）验证 Clash Fake-IP，并将非法 URL 端口统一映射为 `UnsafeUrlError`。
  5. `MultiSourceSearchService` 将瞬时 `NETWORK_ERROR`/`TIMEOUT` 熔断阈值提高至连续 4 次
     （30 秒冷却），`HttpProvider` 与 `GitHubSearchAdapter`/`ArxivAdapter` 支持在直连/系统代理
     网络失败时经私有粘性代理回退重试一次。
- 浏览器通道稳定性与性能大幅优化：修复 `PatchrightFetcher` 在显式代理与 `bypass_system_proxy`
  同时启用时传入 `--no-proxy-server` 导致 DuckDuckGo 托管浏览器直连超时的冲突，并为
  `PatchrightFetcher` 与 `ScraplingFetcher` 增加按配置目录与出口路由隔离的长驻浏览器会话池
  （空闲自动回收、异常自动驱逐、关闭统一清理）；同时在无头模式下剔除 `ScraplingFetcher` 默认
  携带的高危 GPU/合成器开关（`--ignore-gpu-blocklist`、`--run-all-compositor-stages-before-draw`、
  `--disable-layer-tree-host-memory-pressure` 等）并默认启用 `--disable-gpu` 与
  `device_scale_factor=1`，每次池化抓取后主动关闭标签页，为两个浏览器池增加后台定时空闲回收，
  并在 Worker 退出时调用异步关闭释放运行期浏览器资源；区分 Google/DuckDuckGo 合法“0 结果页”与真实
  解析失败，补全 `TimeoutError` 失败描述与 `TIMEOUT` 分类，并关闭 Google/DuckDuckGo 上不必要的
  Cloudflare 求解开销；`StickyProxyManager` 取消 `"TAGSS"` 硬编码并支持并发在途请求租约等待与
  短时旋转合并，避免并发浏览器通道互切出口；同步支持 Antigravity `SessionStart` 钩子与
  `merge_search_results` 的 `agent_browser` 发现路径，并抑制无状态 HTTP MCP 的冗余会话终止日志。
- Google、DuckDuckGo 浏览器入口将持久会话绑定到稳定代理出口，出口被限制后按来源隔离
  6 小时并切换到独立浏览器资料目录，避免新出口继承旧出口的受限 Cookie；DuckDuckGo
  回退链改为 Lite 一次加托管浏览器两次，不再重复撞击受限 Lite 端点。来源节流改为从
  上一次请求完成后计时，避免多语言队列在慢请求结束后立即连续发起搜索。代理检测与
  切换移至后台线程，运行时 Supervisor 也会复核短暂健康失败，避免搜索过程中误杀 API。
- Google 实际搜索链改用已验证可访问的 Scrapling 隐蔽浏览器，并在香港、日本区域入口间
  切换；修复禁用额外重试时 Scrapling 浏览器收到非法零重试参数的问题。PostToolUse Hook
  现在会折叠 MCP 镜像字段及同一来源/错误码的批量重复项，避免一条故障重复刷屏。
- Windows 下 Ego Browser 与 Camoufox 子进程统一使用无窗口启动标志；SessionStart Hook
  直接复用当前 PowerShell 宿主，不再创建可能闪现的嵌套终端，并以 PowerShell 调用状态
  判断恢复结果，避免空的进程退出码被误报为恢复失败。
- 全局研究入口升级为 OmniSearch 与 Agent 内置网页搜索双路径；新增
  `merge_search_results` MCP 工具，按稳定标识和规范化 URL 去重，并保留引擎与查询发现
  轨迹供 Agent 复核语义近重复项。
- MCP 冷启动改为按需加载完整 Runtime、Worker、采集、爬取和质量评测模块；质量基准接口
  改为惰性导入。PostgreSQL/S3 与 OTLP 导出依赖拆分为 `cloud`、`telemetry` 可选组，保持
  Windows 本地 Agent 运行面精简而不删除生产部署能力。
- 修复 DuckDuckGo 三段串行回退理论耗时超过 35 秒来源预算的问题：搜索 Adapter 关闭后端
  内部重复重试，Lite 端点在自动轮换出口后快速复试，再进入一次托管 Chrome；最坏尝试
  预算降至 25 秒，并保留详细失败分类而不再由外层统一吞并成超时。
- DuckDuckGo 对高风险 `site:` 查询先使用不含操作符的同源 Lite 查询，并在返回端严格校验
  主机与路径范围；找不到匹配项时才尝试原始操作符查询。这避免常见站点限定检索先触发
  风控，同时不混入其他搜索引擎或站外结果。

- Windows 原生运行脚本升级为逐组件 Supervisor，使用真实 API、MCP 协议、Worker 心跳和
  RSSHub 健康检查恢复异常进程；
- 进程停止与重启改为追踪完整进程树，避免虚拟环境启动器 PID 与实际 Python 进程不一致；
- 任务计划启用 `StartWhenAvailable`、互斥执行、登录启动、周期检查和失败重试；
- 增加 Codex `SessionStart` Hook 入口，为新建、恢复、清空和 Fork 会话提供启动前保障。
- 增加静默成功、异常显式汇报的 `PostToolUse` Hook，并在深度研究结果中返回来源与采集
  失败明细，确保调用 Agent 向用户说明实际失效路径、回退和覆盖影响。
- 修复 `fetch_page` 的 robots.txt 参数校验故障，并约束 OpenAlex 重试预算，使 429 能保留为
  `RATE_LIMITED` 而不是被外层截止时间误报为超时。
- 增加跨窗口 Provider 尝试日志、诊断 MCP/REST 接口和进程日志归档；同时加入 DuckDuckGo
  HTML 回退、双 DoH 校验以及 Semantic Scholar 无密钥限速与长熔断，降低浏览器解析失败、
  Fake-IP DNS 误伤和重复限流。
- 将主路径成功与备用引擎恢复分开统计并显式返回 `FALLBACK_USED`；Google、DuckDuckGo 改用
  实测稳定的首选浏览器，API 启动节流改为并发安全，OpenAlex、Crossref、arXiv、匿名 GitHub
  增加来源级间隔，Semantic Scholar 无密钥时不再标记为可用。

## 0.1.0 — 2026-11-17

首个公开开发版本。

### 已实现

- 面向 Agent 的 MCP、REST 和 CLI 接口；
- 复杂问题拆解、多语言原生查询、来源规划和研究预算；
- API 与浏览器双通道并行搜索；
- Google、DuckDuckGo、Google Scholar、GitHub、arXiv、Crossref、OpenAlex、
  Semantic Scholar、RSSHub 等多来源搜索池；
- Patchright、Scrapling、Ego Browser 与隔离 Camoufox 的浏览器回退链；
- HTML、PDF 深度采集，正文版本化、分块和文档检索；
- 跨来源去重、E1–E5 证据评级、冲突标记、缺口分析和递归补搜；
- SQLite/PostgreSQL、任务事件、Worker Lease/Fencing、断点恢复；
- Windows 原生自动启动与恢复，以及 Linux/Docker Compose 部署基线；
- Provider 连接复用、查询缓存、并发合并、独立超时和质量门；
- SSRF、重定向地址、内网地址和云元数据访问防护。

### 当前限制

- 没有面向普通用户的 Web UI；
- 部分来源需要用户自行配置官方 API 凭据；
- 浏览器来源的可用性会受到页面结构、IP 信誉、地区和访问频率影响；
- 公开版本仍处于开发阶段，生产部署前应完成目标环境的安全与负载测试。
