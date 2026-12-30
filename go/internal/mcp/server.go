package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
	"omnisearch/internal/services"
)

var LiteTools = map[string]bool{
	"search":                   true,
	"map_site":                 true,
	"fetch_page":               true,
	"extract_structured":       true,
	"interact_page":            true,
	"search_documents":         true,
	"research_start":           true,
	"research_status":          true,
	"research_get_result":      true,
	"get_provider_diagnostics": true,
}

var AdvancedAliases = map[string]string{
	"web_search":   "search",
	"quick_search": "search",
	"batch_search": "search_batch",
	"batch_fetch":  "fetch_batch",
}

const (
	fullInstructions = "Use search for a fast lookup. For complex questions, the calling Agent must decompose the problem, create multilingual queries, and call research_start. Research plans use both API providers and direct browser search by default. Poll research_status, retrieve research_get_result and get_evidence, then synthesize a cited answer with conflicts and unresolved gaps."
	liteInstructions = "Use search, map_site, fetch_page, extract_structured, interact_page (pass close_session=true on final step), search_documents, and research_* for core workflows. Use call_advanced_tool(tool_name='list') / call_advanced_tool(...) for all 14 additional tools (crawl_site, merge_search_results, verify_claim, etc.) in-process."
)

type ToolDef struct {
	Name        string         `json:"name"`
	Description string         `json:"description"`
	InputSchema map[string]any `json:"inputSchema"`
	Handler     func(ctx context.Context, args map[string]any) (any, error)
}

type Server struct {
	rt      *services.Runtime
	profile string
	tools   map[string]ToolDef
	all     map[string]ToolDef
}

func NewServer(rt *services.Runtime, profile string) *Server {
	if profile != "lite" {
		profile = "full"
	}
	s := &Server{
		rt:      rt,
		profile: profile,
		all:     map[string]ToolDef{},
		tools:   map[string]ToolDef{},
	}
	s.registerAll()
	if profile == "full" {
		for k, v := range s.all {
			s.tools[k] = v
		}
	} else {
		for k, v := range s.all {
			if LiteTools[k] {
				s.tools[k] = v
			}
		}
		s.tools["call_advanced_tool"] = ToolDef{
			Name:        "call_advanced_tool",
			Description: "List or invoke any of the 14 advanced OmniSearch tools (e.g. crawl_site, merge_search_results, verify_claim, list_sources, get_document, search_batch, fetch_batch) in-process without restarting. Pass tool_name='list' for schemas.",
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"tool_name": map[string]any{"type": "string", "title": "Tool Name"},
					"arguments": map[string]any{"type": "object", "title": "Arguments"},
				},
				"required": []string{"tool_name"},
			},
			Handler: s.handleCallAdvancedTool,
		}
	}
	return s
}

func (s *Server) handleCallAdvancedTool(ctx context.Context, args map[string]any) (any, error) {
	rawName, _ := args["tool_name"].(string)
	normalized := strings.TrimSpace(rawName)
	subArgs, _ := args["arguments"].(map[string]any)
	if subArgs == nil {
		subArgs = map[string]any{}
	}
	if normalized == "list" {
		reqTarget, _ := subArgs["tool"].(string)
		reqTarget = strings.TrimSpace(reqTarget)
		if reqTarget != "" {
			if alias, ok := AdvancedAliases[reqTarget]; ok {
				reqTarget = alias
			}
		}
		names := make([]string, 0, len(s.all))
		for name := range s.all {
			names = append(names, name)
		}
		sort.Strings(names)
		advanced := []map[string]any{}
		for _, name := range names {
			if LiteTools[name] {
				continue
			}
			if reqTarget != "" && name != reqTarget {
				continue
			}
			t := s.all[name]
			advanced = append(advanced, map[string]any{
				"name":         t.Name,
				"description":  t.Description,
				"input_schema": t.InputSchema,
			})
		}
		return map[string]any{"count": len(advanced), "advanced_tools": advanced}, nil
	}
	target := normalized
	if alias, ok := AdvancedAliases[normalized]; ok {
		target = alias
	}
	if target == "call_advanced_tool" {
		return nil, fmt.Errorf("unknown OmniSearch tool: %q; call with tool_name='list' to inspect available advanced tools", normalized)
	}
	t, ok := s.all[target]
	if !ok {
		return nil, fmt.Errorf("unknown OmniSearch tool: %q; call with tool_name='list' to inspect available advanced tools", normalized)
	}
	res, err := t.Handler(ctx, subArgs)
	if err != nil {
		return nil, err
	}
	return map[string]any{"tool_name": target, "result": res}, nil
}

type rpcReq struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id,omitempty"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params,omitempty"`
}

func (s *Server) HandleJSONRPC(ctx context.Context, body []byte) ([]byte, bool) {
	var req rpcReq
	if err := json.Unmarshal(body, &req); err != nil {
		resp, _ := json.Marshal(map[string]any{
			"jsonrpc": "2.0",
			"id":      nil,
			"error":   map[string]any{"code": -32700, "message": "parse error"},
		})
		return resp, true
	}
	// Notifications carry no ID.
	if len(req.ID) == 0 || string(req.ID) == "null" {
		return nil, false
	}

	reply := func(result any) ([]byte, bool) {
		b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": result})
		return b, true
	}
	replyErr := func(code int, msg string) ([]byte, bool) {
		b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": req.ID, "error": map[string]any{"code": code, "message": msg}})
		return b, true
	}

	switch req.Method {
	case "initialize":
		inst := fullInstructions
		if s.profile == "lite" {
			inst = liteInstructions
		}
		var initParams struct {
			ProtocolVersion string `json:"protocolVersion"`
		}
		_ = json.Unmarshal(req.Params, &initParams)
		pv := initParams.ProtocolVersion
		if pv == "" {
			pv = "2025-03-26"
		}
		return reply(map[string]any{
			"protocolVersion": pv,
			"capabilities": map[string]any{
				"tools":     map[string]any{"listChanged": false},
				"resources": map[string]any{"listChanged": false},
			},
			"serverInfo":   map[string]any{"name": "OmniSearch", "version": domain.Version},
			"instructions": inst,
		})
	case "ping":
		return reply(map[string]any{})
	case "tools/list":
		names := make([]string, 0, len(s.tools))
		for k := range s.tools {
			names = append(names, k)
		}
		sort.Strings(names)
		list := make([]map[string]any, 0, len(names))
		for _, n := range names {
			t := s.tools[n]
			list = append(list, map[string]any{
				"name":        t.Name,
				"description": t.Description,
				"inputSchema": t.InputSchema,
			})
		}
		return reply(map[string]any{"tools": list})
	case "tools/call":
		var params struct {
			Name      string         `json:"name"`
			Arguments map[string]any `json:"arguments"`
		}
		if err := json.Unmarshal(req.Params, &params); err != nil {
			return replyErr(-32602, "invalid params")
		}
		t, ok := s.tools[params.Name]
		if !ok {
			return reply(map[string]any{
				"isError": true,
				"content": []map[string]any{{"type": "text", "text": "unknown tool: " + params.Name}},
			})
		}
		if params.Arguments == nil {
			params.Arguments = map[string]any{}
		}
		res, err := t.Handler(ctx, params.Arguments)
		if err != nil {
			return reply(map[string]any{
				"isError": true,
				"content": []map[string]any{{"type": "text", "text": err.Error()}},
			})
		}
		textBytes, _ := json.Marshal(res)
		return reply(map[string]any{
			"isError":           false,
			"content":           []map[string]any{{"type": "text", "text": string(textBytes)}},
			"structuredContent": res,
		})
	case "resources/list":
		return reply(map[string]any{
			"resources": []map[string]any{
				{
					"uri":         "omnisearch://sources/catalog",
					"name":        "OmniSearch Source Catalog",
					"description": "Registered OmniSearch source definitions and capabilities",
					"mimeType":    "application/json",
				},
			},
		})
	case "resources/read":
		var params struct {
			URI string `json:"uri"`
		}
		_ = json.Unmarshal(req.Params, &params)
		if params.URI == "omnisearch://sources/catalog" {
			data, _ := json.Marshal(s.rt.Registry.List("", ""))
			return reply(map[string]any{
				"contents": []map[string]any{
					{"uri": params.URI, "mimeType": "application/json", "text": string(data)},
				},
			})
		}
		return replyErr(-32002, "resource not found: "+params.URI)
	default:
		return replyErr(-32601, "method not found: "+req.Method)
	}
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodGet && r.URL.Path == "/health" {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]string{"status": "ok", "version": domain.Version, "profile": s.profile})
		return
	}
	if r.Method == http.MethodDelete {
		w.WriteHeader(http.StatusOK)
		return
	}
	if r.Method != http.MethodPost {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, 16*1024*1024))
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	resp, hasResp := s.HandleJSONRPC(r.Context(), body)
	if !hasResp {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(resp)
}

func objSchema(props map[string]any, req ...string) map[string]any {
	s := map[string]any{"type": "object", "properties": props}
	if len(req) > 0 {
		s["required"] = req
	}
	return s
}

func strArg(args map[string]any, k string) string {
	v, _ := args[k].(string)
	return v
}

func intArg(args map[string]any, k string, def int) int {
	switch v := args[k].(type) {
	case float64:
		return int(v)
	case int:
		return v
	}
	return def
}

func boolArg(args map[string]any, k string, def bool) bool {
	if v, ok := args[k].(bool); ok {
		return v
	}
	return def
}

func strSliceArg(args map[string]any, k string) []string {
	raw, ok := args[k].([]any)
	if !ok {
		return nil
	}
	out := make([]string, 0, len(raw))
	for _, it := range raw {
		if s, ok := it.(string); ok {
			out = append(out, s)
		}
	}
	return out
}

func (s *Server) registerAll() {
	reg := func(name, desc string, schema map[string]any, fn func(context.Context, map[string]any) (any, error)) {
		s.all[name] = ToolDef{Name: name, Description: desc, InputSchema: schema, Handler: fn}
	}

	reg("search", "Run a fast parallel search across selected real sources.",
		objSchema(map[string]any{
			"query":                  map[string]any{"type": "string"},
			"sources":                map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
			"language":               map[string]any{"type": "string"},
			"max_results_per_source": map[string]any{"type": "integer", "default": 10},
		}, "query"),
		func(ctx context.Context, args map[string]any) (any, error) {
			q := strArg(args, "query")
			sources := strSliceArg(args, "sources")
			if sources == nil {
				sources = s.rt.Search.SelectDefaultSources(ctx, q, "")
			}
			return s.rt.Search.Search(ctx, domain.QuickSearchCommand{
				Query: q, Sources: sources, Language: strArg(args, "language"),
				MaxResultsPerSource: intArg(args, "max_results_per_source", 10),
			}), nil
		})

	reg("search_batch", "Run several independent queries concurrently across the search pool.",
		objSchema(map[string]any{
			"queries":                map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
			"sources":                map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
			"language":               map[string]any{"type": "string"},
			"max_results_per_source": map[string]any{"type": "integer", "default": 10},
		}, "queries"),
		func(ctx context.Context, args map[string]any) (any, error) {
			qs := strSliceArg(args, "queries")
			if len(qs) < 1 || len(qs) > 50 {
				return nil, fmt.Errorf("expected 1..50 queries")
			}
			srcs := strSliceArg(args, "sources")
			lang := strArg(args, "language")
			maxRes := intArg(args, "max_results_per_source", 10)
			out := make([]domain.QuickSearchResponse, len(qs))
			runBatch(qs, func(i int, q string) {
				chosen := srcs
				if chosen == nil {
					chosen = s.rt.Search.SelectDefaultSources(ctx, q, "")
				}
				out[i] = s.rt.Search.Search(ctx, domain.QuickSearchCommand{Query: q, Sources: chosen, Language: lang, MaxResultsPerSource: maxRes})
			})
			return out, nil
		})

	reg("search_sources", "Search an explicit subset of registered sources.",
		objSchema(map[string]any{
			"query":                  map[string]any{"type": "string"},
			"sources":                map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
			"language":               map[string]any{"type": "string"},
			"max_results_per_source": map[string]any{"type": "integer", "default": 10},
		}, "query", "sources"),
		func(ctx context.Context, args map[string]any) (any, error) {
			srcs := strSliceArg(args, "sources")
			if len(srcs) == 0 {
				return nil, fmt.Errorf("at least one source is required")
			}
			return s.rt.Search.Search(ctx, domain.QuickSearchCommand{
				Query: strArg(args, "query"), Sources: srcs, Language: strArg(args, "language"),
				MaxResultsPerSource: intArg(args, "max_results_per_source", 10),
			}), nil
		})

	reg("merge_search_results", "Merge flattened OmniSearch, Agent built-in web-search, and browser discoveries.",
		objSchema(map[string]any{"results": map[string]any{"type": "array"}}, "results"),
		func(ctx context.Context, args map[string]any) (any, error) {
			rawList, _ := args["results"].([]any)
			if len(rawList) == 0 || len(rawList) > 500 {
				return nil, fmt.Errorf("results must contain between 1 and 500 items")
			}
			recs := make([]domain.SearchResult, 0, len(rawList))
			for _, it := range rawList {
				m, _ := it.(map[string]any)
				u, _ := m["url"].(string)
				title, _ := m["title"].(string)
				sid, _ := m["source_id"].(string)
				dp, _ := m["discovery_path"].(string)
				rt, _ := m["result_type"].(string)
				if rt == "" {
					rt = "web_page"
				}
				ids := map[string]string{}
				if raw, ok := m["external_identifiers"].(map[string]any); ok {
					for k, v := range raw {
						if value, ok := v.(string); ok {
							ids[k] = value
						}
					}
				}
				recs = append(recs, domain.SearchResult{
					ID: uuid.NewString(), SourceID: sid, AdapterID: dp + "_import",
					Channel: domain.ChannelBrowser, ResultType: rt, Title: title, URL: u,
					RetrievedAt: time.Now().UTC(), Authors: []string{}, ExternalIdentifiers: ids, Snippet: domain.StrPtr(strArg(m, "snippet")), OriginalLanguage: domain.StrPtr(strArg(m, "language")),
					RawPayload: map[string]any{"discovery_path": dp, "query": strArg(m, "query")},
				})
			}
			merged := s.rt.Search.MergeRecords(ctx, recs)
			items := make([]map[string]any, 0, len(merged))
			for _, group := range merged {
				paths, queries := []string{}, []string{}
				for _, rec := range group.Occurrences {
					paths = appendUnique(paths, strArg(rec.RawPayload, "discovery_path"))
					queries = appendUnique(queries, strArg(rec.RawPayload, "query"))
				}
				items = append(items, map[string]any{"canonical_key": group.CanonicalKey, "primary": group.Primary, "occurrences": group.Occurrences, "discovery_paths": paths, "queries": queries})
			}
			return map[string]any{"count": len(items), "input_count": len(recs), "unique_count": len(items), "duplicates_removed": len(recs) - len(items), "results": items, "agent_next_action": "Review remaining near-duplicates before synthesis."}, nil
		})

	reg("research_start", "Create a multilingual research task.",
		objSchema(map[string]any{
			"sub_questions":      map[string]any{"type": "array", "items": map[string]any{"type": "object"}},
			"queries":            map[string]any{"type": "array", "items": map[string]any{"type": "object"}},
			"question":           map[string]any{"type": "string"},
			"original_language":  map[string]any{"type": "string", "default": "auto"},
			"max_rounds":         map[string]any{"type": "integer", "default": 3},
			"max_queries":        map[string]any{"type": "integer", "default": 40},
			"max_pages_to_fetch": map[string]any{"type": "integer", "default": 30},
		}, "question"),
		func(ctx context.Context, args map[string]any) (any, error) {
			b := domain.DefaultResearchBudget()
			b.MaxRounds = intArg(args, "max_rounds", 3)
			b.MaxQueries = intArg(args, "max_queries", 40)
			b.MaxPagesToFetch = intArg(args, "max_pages_to_fetch", 30)
			return s.startResearch(ctx, args, b)
		})

	reg("research_continue", "Continue a partially completed persisted research task.",
		objSchema(map[string]any{"research_id": map[string]any{"type": "string"}}, "research_id"),
		func(ctx context.Context, args map[string]any) (any, error) {
			rid := strArg(args, "research_id")
			task, err := s.rt.Repository.Get(ctx, rid)
			if err != nil {
				return nil, err
			}
			if task.Status != domain.StatusPartial {
				return nil, fmt.Errorf("only partial research can continue (status %s)", task.Status)
			}
			job, err := s.rt.Jobs.ContinueResearch(ctx, rid, task.CurrentRound)
			if err != nil {
				return nil, err
			}
			return map[string]any{"research_id": rid, "job_id": job, "status": "queued"}, nil
		})

	reg("research_cancel", "Cancel a queued or running research task.",
		objSchema(map[string]any{"research_id": map[string]any{"type": "string"}}, "research_id"),
		func(ctx context.Context, args map[string]any) (any, error) {
			rid := strArg(args, "research_id")
			task, err := s.rt.Research.Cancel(ctx, rid)
			if err != nil {
				return nil, err
			}
			return map[string]any{"research_id": rid, "status": string(task.Status), "cancelled_at": task.UpdatedAt.Format(time.RFC3339Nano)}, nil
		})

	reg("research_status", "Inspect persisted research state, coverage summary and events.",
		objSchema(map[string]any{"research_id": map[string]any{"type": "string"}}, "research_id"),
		func(ctx context.Context, args map[string]any) (any, error) {
			rid := strArg(args, "research_id")
			task, err := s.rt.Repository.Get(ctx, rid)
			if err != nil {
				return nil, err
			}
			evs, _ := s.rt.Repository.Events(ctx, rid)
			return map[string]any{
				"research_id":    rid,
				"status":         string(task.Status),
				"current_round":  task.CurrentRound,
				"summary":        s.rt.Repository.SearchSummary(ctx, rid),
				"query_progress": s.rt.Repository.QueryProgress(ctx, rid),
				"events_count":   len(evs), "events": evs, "task": task, "search_summary": s.rt.Repository.SearchSummary(ctx, rid), "coverage_matrix": s.rt.Repository.CoverageMatrix(ctx, rid),
			}, nil
		})

	reg("research_get_result", "Retrieve persisted evidence for synthesis.",
		objSchema(map[string]any{"research_id": map[string]any{"type": "string"}, "limit": map[string]any{"type": "integer", "default": 100}}, "research_id"),
		func(ctx context.Context, args map[string]any) (any, error) {
			rid := strArg(args, "research_id")
			return s.rt.ResearchResult(ctx, rid, intArg(args, "limit", 100))
		})

	reg("get_evidence", "Rate a research task's result sources from E1 to E5.",
		objSchema(map[string]any{"research_id": map[string]any{"type": "string"}, "limit": map[string]any{"type": "integer", "default": 100}}, "research_id"),
		func(ctx context.Context, args map[string]any) (any, error) {
			rid := strArg(args, "research_id")
			result, err := s.rt.ResearchResult(ctx, rid, intArg(args, "limit", 100))
			if err != nil {
				return nil, err
			}
			return map[string]any{"research_id": rid, "evidence": result["results"]}, nil
		})

	reg("verify_claim", "Cross-check an explicit claim against Agent-selected evidence stances.",
		objSchema(map[string]any{"claim": map[string]any{"type": "string"}, "evidence": map[string]any{"type": "array"}}, "claim", "evidence"),
		func(ctx context.Context, args map[string]any) (any, error) {
			return s.rt.Rust.VerifyClaim(ctx, strArg(args, "claim"), args["evidence"])
		})

	reg("evaluate_search_quality", "Compute reproducible retrieval and citation quality metrics.",
		objSchema(map[string]any{"source_ids": map[string]any{"type": "array"}, "languages": map[string]any{"type": "array"}, "primary_flags": map[string]any{"type": "array"}, "citation_checks": map[string]any{"type": "array"}, "retrieved_keys": map[string]any{"type": "array"}, "relevant_keys": map[string]any{"type": "array"}, "k": map[string]any{"type": "integer", "default": 10}}, "retrieved_keys", "relevant_keys"),
		func(ctx context.Context, args map[string]any) (any, error) {
			if s.rt.Rust == nil {
				return nil, fmt.Errorf("Rust core unavailable")
			}
			return s.rt.Rust.EvaluateQuality(ctx, args)
		})

	reg("fetch_page", "Fetch, extract, version and chunk a public web page or PDF.",
		objSchema(map[string]any{
			"url":                   map[string]any{"type": "string"},
			"use_browser_fallback":  map[string]any{"type": "boolean", "default": true},
			"use_keenable_fallback": map[string]any{"type": "boolean", "default": true},
			"solve_cloudflare":      map[string]any{"type": "boolean", "default": true},
			"respect_robots_txt":    map[string]any{"type": "boolean", "default": true},
		}, "url"),
		func(ctx context.Context, args map[string]any) (any, error) {
			ub := boolArg(args, "use_browser_fallback", true)
			uk := boolArg(args, "use_keenable_fallback", true)
			sc := boolArg(args, "solve_cloudflare", true)
			doc, err := s.rt.Acquisition.Fetch(ctx, services.AcquisitionRequest{
				URL: strArg(args, "url"), UseBrowserFallback: &ub, UseKeenableFallback: &uk, SolveCloudflare: &sc, RespectRobotsTxt: boolArg(args, "respect_robots_txt", true),
			})
			if err != nil {
				return nil, err
			}
			stored, err := s.rt.Documents.Store(ctx, doc, "", "")
			if err != nil {
				return nil, err
			}
			return map[string]any{"document": doc, "stored": stored}, nil
		})

	reg("fetch_batch", "Fetch and persist several public pages or PDFs concurrently.",
		objSchema(map[string]any{
			"use_browser_fallback":  map[string]any{"type": "boolean", "default": true},
			"use_keenable_fallback": map[string]any{"type": "boolean", "default": true},
			"solve_cloudflare":      map[string]any{"type": "boolean", "default": true},
			"urls":                  map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
		}, "urls"),
		func(ctx context.Context, args map[string]any) (any, error) {
			urls := strSliceArg(args, "urls")
			if len(urls) < 1 || len(urls) > 50 {
				return nil, fmt.Errorf("expected 1..50 urls")
			}
			out := make([]map[string]any, len(urls))
			browser := boolArg(args, "use_browser_fallback", true)
			keenable := boolArg(args, "use_keenable_fallback", true)
			solve := boolArg(args, "solve_cloudflare", true)
			reqs := make([]services.AcquisitionRequest, len(urls))
			for i, u := range urls {
				b, k, sc := browser, keenable, solve
				reqs[i] = services.AcquisitionRequest{
					URL: u, UseBrowserFallback: &b, UseKeenableFallback: &k, SolveCloudflare: &sc,
				}
			}
			docs, errs := s.rt.Acquisition.FetchBatch(ctx, reqs)
			for i, u := range urls {
				if errs[i] != nil {
					out[i] = map[string]any{"url": u, "error": errs[i].Error()}
					continue
				}
				st, err := s.rt.Documents.Store(ctx, docs[i], "", "")
				if err != nil {
					out[i] = map[string]any{"url": u, "error": err.Error()}
					continue
				}
				out[i] = map[string]any{"document": docs[i], "stored": st}
			}
			return out, nil
		})

	reg("crawl_site", "Recursively fetch and persist a public site's pages with explicit budgets.",
		objSchema(map[string]any{
			"seed_url":             map[string]any{"type": "string"},
			"max_pages":            map[string]any{"type": "integer", "default": 20},
			"max_depth":            map[string]any{"type": "integer", "default": 2},
			"concurrency":          map[string]any{"type": "integer", "default": 4},
			"use_browser_fallback": map[string]any{"type": "boolean", "default": true}, "solve_cloudflare": map[string]any{"type": "boolean", "default": true}, "allowed_domains": map[string]any{"type": "array", "items": map[string]any{"type": "string"}}, "same_host": map[string]any{"type": "boolean", "default": true},
		}, "seed_url"),
		func(ctx context.Context, args map[string]any) (any, error) {
			sh := boolArg(args, "same_host", true)
			browser, solve := boolArg(args, "use_browser_fallback", true), boolArg(args, "solve_cloudflare", true)
			return s.rt.Crawler.Crawl(ctx, services.CrawlRequest{
				SeedURL: strArg(args, "seed_url"), MaxPages: intArg(args, "max_pages", 20),
				MaxDepth: intArg(args, "max_depth", 2), Concurrency: intArg(args, "concurrency", 4), SameHost: &sh, AllowedDomains: strSliceArg(args, "allowed_domains"), UseBrowserFallback: &browser, SolveCloudflare: &solve,
			})
		})

	reg("get_document", "Read the latest persisted version and chunks of a document.",
		objSchema(map[string]any{"document_id": map[string]any{"type": "string"}}, "document_id"),
		func(ctx context.Context, args map[string]any) (any, error) {
			return s.rt.Documents.Get(ctx, strArg(args, "document_id"))
		})

	reg("search_documents", "Search persisted full-text document chunks and return exact source passages.",
		objSchema(map[string]any{"query": map[string]any{"type": "string"}, "research_id": map[string]any{"type": "string"}, "limit": map[string]any{"type": "integer", "default": 20}}, "query"),
		func(ctx context.Context, args map[string]any) (any, error) {
			return s.rt.Documents.SearchChunks(ctx, strArg(args, "query"), strArg(args, "research_id"), intArg(args, "limit", 20))
		})

	reg("list_sources", "List search sources, adapter reliability classes and live availability.",
		objSchema(map[string]any{}),
		func(ctx context.Context, _ map[string]any) (any, error) {
			health := map[string]domain.SourceHealth{}
			for _, h := range s.rt.Search.Health(ctx) {
				health[h.SourceID] = h
			}
			type source struct {
				domain.SourceDefinition
				Runtime domain.SourceHealth `json:"runtime"`
				Auto    bool                `json:"auto_selectable"`
			}
			result := []source{}
			for _, d := range s.rt.Registry.List("", "") {
				h := health[d.SourceID]
				h.SourceID = d.SourceID
				result = append(result, source{d, h, h.Configured && h.Healthy})
			}
			return result, nil
		})

	reg("get_source_health", "Report runtime configuration and health for active source adapters.",
		objSchema(map[string]any{}),
		func(ctx context.Context, _ map[string]any) (any, error) {
			return s.rt.Search.Health(ctx), nil
		})

	reg("get_provider_diagnostics", "Return durable cross-window provider reliability statistics and recent failures.",
		objSchema(map[string]any{"hours": map[string]any{"type": "integer", "default": 24}, "limit": map[string]any{"type": "integer", "default": 100}}),
		func(ctx context.Context, args map[string]any) (any, error) {
			rep, err := s.rt.Telemetry.Report(ctx, intArg(args, "hours", 24), intArg(args, "limit", 100))
			if err != nil {
				return nil, err
			}
			rep["runtime"] = s.rt.RuntimeDiagnostics()
			return rep, nil
		})

	reg("map_site", "Discover and optionally rank public URLs on a website using robots.txt, XML sitemaps, and landing-page links.",
		objSchema(map[string]any{
			"seed_url":    map[string]any{"type": "string"},
			"search":      map[string]any{"type": "string"},
			"max_urls":    map[string]any{"type": "integer", "default": 200},
			"use_sitemap": map[string]any{"type": "boolean", "default": true}, "use_page_links": map[string]any{"type": "boolean", "default": true}, "respect_robots_txt": map[string]any{"type": "boolean", "default": true}, "include_subdomains": map[string]any{"type": "boolean", "default": false},
		}, "seed_url"),
		func(ctx context.Context, args map[string]any) (any, error) {
			sm, links, robots := boolArg(args, "use_sitemap", true), boolArg(args, "use_page_links", true), boolArg(args, "respect_robots_txt", true)
			return s.rt.SiteMapper.Map(ctx, services.SiteMapRequest{UseSitemap: &sm, UsePageLinks: &links, RespectRobotsTxt: &robots,
				SeedURL: strArg(args, "seed_url"), Search: strArg(args, "search"),
				MaxURLs: intArg(args, "max_urls", 200), IncludeSubdomains: boolArg(args, "include_subdomains", false),
			})
		})

	reg("extract_structured", "Extract schema-constrained structured JSON with exact chunk offsets and E1-E5 evidence provenance.",
		objSchema(map[string]any{
			"schema_definition": map[string]any{"type": "object"},
			"prompt":            map[string]any{"type": "string"},
			"urls":              map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
			"document_ids":      map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
			"research_id":       map[string]any{"type": "string"},
			"use_model":         map[string]any{"type": "boolean", "default": true},
			"strict_validation": map[string]any{"type": "boolean", "default": false},
		}, "schema_definition"),
		func(ctx context.Context, args map[string]any) (any, error) {
			schema, _ := args["schema_definition"].(map[string]any)
			um := boolArg(args, "use_model", true)
			return s.rt.Extractor.Extract(ctx, services.StructuredExtractRequest{
				SchemaDefinition: schema, Prompt: strArg(args, "prompt"),
				URLs: strSliceArg(args, "urls"), DocumentIDs: strSliceArg(args, "document_ids"),
				ResearchID: strArg(args, "research_id"), UseModel: &um, StrictValidation: boolArg(args, "strict_validation", false),
			})
		})

	reg("interact_page", "Run controlled declarative actions in an isolated page session and extract updated content.",
		objSchema(map[string]any{
			"url":             map[string]any{"type": "string"},
			"session_id":      map[string]any{"type": "string"},
			"backend":         map[string]any{"type": "string", "default": "auto"},
			"actions":         map[string]any{"type": "array"},
			"keep_session":    map[string]any{"type": "boolean", "default": true},
			"close_session":   map[string]any{"type": "boolean", "default": false},
			"handoff_to_user": map[string]any{"type": "boolean", "default": false},
			"store_document":  map[string]any{"type": "boolean", "default": true},
			"timeout_ms":      map[string]any{"type": "integer", "default": 30000},
		}),
		func(ctx context.Context, args map[string]any) (any, error) {
			ks := boolArg(args, "keep_session", true)
			sd := boolArg(args, "store_document", true)
			var acts []map[string]any
			if raw, ok := args["actions"].([]any); ok {
				for _, it := range raw {
					if m, ok := it.(map[string]any); ok {
						acts = append(acts, m)
					}
				}
			}
			return s.rt.Interactor.Interact(ctx, services.PageInteractRequest{
				URL: strArg(args, "url"), SessionID: strArg(args, "session_id"), Backend: strArg(args, "backend"),
				Actions: acts, KeepSession: &ks, CloseSession: boolArg(args, "close_session", false),
				HandoffToUser: boolArg(args, "handoff_to_user", false), StoreDocument: &sd,
				TimeoutMS: intArg(args, "timeout_ms", 30000),
			})
		})

	reg("close_interact_session", "Close and release an active page interaction session.",
		objSchema(map[string]any{"session_id": map[string]any{"type": "string"}}, "session_id"),
		func(ctx context.Context, args map[string]any) (any, error) {
			sid := strArg(args, "session_id")
			closed, _ := s.rt.Interactor.Close(ctx, sid)
			return map[string]any{"session_id": sid, "closed": closed}, nil
		})
}

// Bound parallel work while preserving caller order through indexed writes.
func runBatch(values []string, run func(int, string)) {
	var wg sync.WaitGroup
	sem := make(chan struct{}, 4)
	for i, v := range values {
		sem <- struct{}{}
		wg.Go(func() { defer func() { <-sem }(); run(i, v) })
	}
	wg.Wait()
}
