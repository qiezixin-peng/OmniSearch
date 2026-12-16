# OmniSearch Agent Skill

OmniSearch is an agent-first, multilingual, multi-source research, acquisition, and evidence-grading engine. Use this guide to pick the right tool for each research stage.

## Quick Setup (`omnisearch init`)

Register OmniSearch MCP across detected local AI coding/agent clients (with automatic timestamped config backups):

```bash
omnisearch init --dry-run
omnisearch init
# Or bind to the local streamable-http server:
omnisearch init --transport http --url http://127.0.0.1:8010/mcp
```

Supported clients: `claude_code`, `claude_desktop`, `cursor`, `windsurf`, `gemini_cli`, `codex`.

## Lightweight Profile vs. Full Mode

- **Default (`Lite`)**: `scripts/windows-native.ps1` defaults to `-Mode Lite`, running a single `omnisearch-mcp --profile lite` daemon with **11 tools** (10 core tools + `call_advanced_tool`), allowing Agents to discover (`tool_name="list"`) and invoke all 14 additional tools in-process with zero restarts or user action while cutting MCP schema overhead by >45%.
- **Full Mode (Agent On-Demand)**: Agents may pass `--profile full` or temporarily run `windows-native.ps1 Start -Mode Full` when an external REST API (`8000`) or local RSSHub (`1200`) service is explicitly required, then return to `Lite` after the task completes.

## Tool Hierarchy & Recommended Workflow

1. **Fast Multi-Source Discovery** (`search`, `search_batch`, `search_sources`)
   - Omitting `sources` in `search` / `search_batch` automatically routes via smart heuristics (web + `github` for code queries, `openalex`/`crossref`/`arxiv` for scholarly queries, and native source matching + query rewriting for `site:` filters).
   - Start with `list_sources` (or `call_advanced_tool` with common aliases like `web_search`) when you need exact source IDs (`google`, `duckduckgo`, `github`, `arxiv`, `crossref`, `openalex`, `wikipedia`, `mdn`, etc.).
   - Use `search_batch` to issue multilingual queries concurrently, and `merge_search_results` to deduplicate OmniSearch + built-in Agent search/browser discoveries.

2. **Site-Wide URL Discovery** (`map_site`)
   - Before fetching or crawling a large site, call `map_site(seed_url, search=...)` to inspect `robots.txt`, nested XML sitemaps, and landing-page links ranked by relevance.

3. **Targeted Acquisition & Crawling** (`fetch_page`, `fetch_batch`, `crawl_site`)
   - Handles adaptive HTML-to-Markdown (article vs. technical docs with fenced code languages), PDFs, Office OOXML (`.docx`, `.xlsx`, `.pptx`), and Wikipedia Action API fast-paths.
   - Use `crawl_site` for bounded multi-page site acquisition and `get_document` / `search_documents` to retrieve persisted chunks with exact character offsets.

4. **Controlled Page Interaction** (`interact_page`, `close_interact_session`)
   - Use `interact_page` for dynamic pages requiring `click`, `fill`, `press`, `scroll`, `wait_selector`, or `evaluate_text`.
   - When `handoff_required=true` (login walls or human verification), hand control to the user in the Ego TaskSpace; never attempt to solve or bypass CAPTCHAs.
   - Always call `close_interact_session(session_id)` (or pass `close_session=true`) when finished.

5. **Evidence-Backed Structured Extraction** (`extract_structured`)
   - Pass a JSON Schema (`type: "object"` with `properties`) plus `urls`, `document_ids`, or `research_id`.
   - Returns schema-validated `data` alongside `citations` mapping each populated field to `document_id`, `chunk_ordinal`, exact `start_offset`/`end_offset`, and E1–E5 evidence ratings.

6. **Deep Research Orchestration & Verification** (`research_start`, `research_status`, `research_get_result`, `get_evidence`, `verify_claim`)
   - Use `research_start` for complex multi-round investigations, poll `research_status`, inspect `get_evidence`, and run `verify_claim` to surface supporting/opposing sources and unresolved gaps.
