package providers

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"omnisearch/internal/domain"
	"omnisearch/internal/jobobject"
)

func TestAgentReachConvertItemsAndV2EXFilter(t *testing.T) {
	a := NewAgentReachAdapter("bilibili", "bilibili_agent_reach", "bilibili", "video", []string{"video"}, true, "nonexistent-dummy", nil)
	items := []AgentReachItem{
		{Title: "Rust 入门教程", URL: "https://www.bilibili.com/video/BV1hp4y1k7SV", Author: "软件工艺师", Raw: map[string]any{"bvid": "BV1hp4y1k7SV", "id": "BV1hp4y1k7SV"}},
		{Title: "无链接条目", URL: "", Author: "skip"},
		{Title: "Python Async", URL: "https://www.bilibili.com/video/BV1234567890", Author: "dev"},
	}
	res := a.convertItems(items, "bili-cli", "", 5, "zh")
	if len(res) != 2 {
		t.Fatalf("expected 2 valid items (skipping empty url), got %d", len(res))
	}
	if res[0].ExternalIdentifiers["bilibili_bvid"] != "BV1hp4y1k7SV" {
		t.Fatalf("missing bilibili_bvid: %#v", res[0].ExternalIdentifiers)
	}
	filtered := a.convertItems(items, "v2ex-api", "rust", 5, "zh")
	if len(filtered) != 1 || filtered[0].Title != "Rust 入门教程" {
		t.Fatalf("expected only Rust match, got %#v", filtered)
	}
}

func TestAgentReachErrorMapping(t *testing.T) {
	cases := []struct {
		code      string
		wantCode  string
		wantRetry bool
	}{
		{"NEED_LOGIN", "AUTH_REQUIRED", false},
		{"NEED_SETUP", "NOT_CONFIGURED", false},
		{"RATE_LIMITED", "RATE_LIMITED", true},
		{"PLATFORM_BLOCKED", "PLATFORM_BLOCKED", false},
		{"TIMEOUT", "TIMEOUT", true},
		{"NOT_FOUND", "NOT_FOUND", false},
		{"BAD_INPUT", "INVALID_REQUEST", false},
		{"UPSTREAM_BROKEN", "SOURCE_CLIENT_ERROR", false},
	}
	for _, tc := range cases {
		err := mapAgentReachError(&AgentReachError{Code: tc.code, Message: "msg", Hint: "hint"})
		pe, ok := err.(*ProviderError)
		if !ok {
			t.Fatalf("%s: expected ProviderError, got %T", tc.code, err)
		}
		if pe.Code != tc.wantCode || pe.Retryable != tc.wantRetry {
			t.Fatalf("%s: got (%s, retry=%v), want (%s, retry=%v)", tc.code, pe.Code, pe.Retryable, tc.wantCode, tc.wantRetry)
		}
	}
}

func TestIsAgentReachURLAndCapabilities(t *testing.T) {
	if !IsAgentReachURL("https://www.bilibili.com/video/BV1hp4y1k7SV") {
		t.Fatal("expected bilibili url to match")
	}
	if !IsAgentReachURL("https://www.v2ex.com/t/1268790") {
		t.Fatal("expected v2ex url to match")
	}
	if IsAgentReachURL("https://example.com/page") {
		t.Fatal("did not expect example.com to match")
	}
	a := NewAgentReachAdapter("v2ex", "v2ex_agent_reach", "v2ex", "post", []string{"post"}, true, "", nil)
	caps := a.Capabilities()
	if caps.ReliabilityClass != domain.ReliabilitySourceClient || caps.SupportsPagination {
		t.Fatalf("unexpected caps: %#v", caps)
	}
}

type stubV2EXFallback struct {
	seenDomain string
	seenQuery  string
	results    []domain.SearchResult
}

func (s *stubV2EXFallback) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("keenable", "keenable_api", domain.CategoryWeb, domain.ChannelAPI, "keenable", []string{"web"}, false, true, true, 1, domain.ReliabilityPublicAPI)
}
func (s *stubV2EXFallback) Configured() bool              { return true }
func (s *stubV2EXFallback) MinInterval() time.Duration    { return 0 }
func (s *stubV2EXFallback) Healthcheck(context.Context) bool { return true }
func (s *stubV2EXFallback) Search(_ context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	s.seenDomain = req.Domain
	s.seenQuery = req.Query
	return s.results, nil
}

func TestAgentReachStateDetection(t *testing.T) {
	stateFile := filepath.Join(t.TempDir(), "state.json")
	content := `{"channels":{"xueqiu":{"status":"installed"}},"removed_defaults":["bilibili"]}`
	if err := os.WriteFile(stateFile, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	if AgentReachChannelActive("bilibili", stateFile) {
		t.Fatal("removed default channel bilibili should be inactive")
	}
	if !AgentReachChannelActive("v2ex", stateFile) {
		t.Fatal("default channel v2ex should be active")
	}
	if AgentReachChannelActive("xiaohongshu", stateFile) {
		t.Fatal("optional channel xiaohongshu should be inactive when absent from channels")
	}
	if !AgentReachChannelActive("xueqiu", stateFile) {
		t.Fatal("optional channel xueqiu should be active when present in channels")
	}
	if IsActiveAgentReachURL("https://www.xiaohongshu.com/explore/123", stateFile) {
		t.Fatal("unadded xiaohongshu URL should not hit fast path")
	}
	if !IsActiveAgentReachURL("https://www.v2ex.com/t/1268790", stateFile) {
		t.Fatal("active v2ex URL should hit fast path")
	}
	missing := filepath.Join(t.TempDir(), "missing.json")
	if !AgentReachChannelActive("bilibili", missing) || AgentReachChannelActive("xiaohongshu", missing) {
		t.Fatal("missing state.json should keep defaults active and optionals inactive")
	}
}

func TestAgentReachV2EXHotCacheAndHistoricalFallback(t *testing.T) {
	stateFile := filepath.Join(t.TempDir(), "state.json")
	if err := os.WriteFile(stateFile, []byte(`{"channels":{},"removed_defaults":[]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	calls := 0
	a := NewAgentReachAdapter("v2ex", "v2ex_agent_reach", "v2ex", "post", []string{"post"}, true, "dummy", nil)
	a.executable = "dummy"
	a.stateFile = stateFile
	a.hotCacheTTL = time.Minute
	a.runner = func(_ context.Context, _ string, _ []string, _ time.Duration, _ *jobobject.Job) (AgentReachEnvelope, error) {
		calls++
		return AgentReachEnvelope{
			OK:      true,
			Channel: "v2ex",
			Action:  "hot",
			Backend: "v2ex-api",
			Items: []AgentReachItem{
				{Title: "Go 1.24 发布讨论", URL: "https://www.v2ex.com/t/100", Text: "性能提升"},
				{Title: "周末爬山", URL: "https://www.v2ex.com/t/101", Text: "天气好"},
			},
		}, nil
	}
	fb := &stubV2EXFallback{
		results: []domain.SearchResult{
			{Title: "Tailscale DERP 自建教程", URL: "https://www.v2ex.com/t/999888"},
		},
	}
	a.SetV2EXFallback(fb)

	r1, err := a.Search(context.Background(), domain.SearchRequest{Query: "Go", MaxResults: 5})
	if err != nil || len(r1) != 2 {
		t.Fatalf("unexpected r1: err=%v len=%d", err, len(r1))
	}
	if fb.seenDomain != "v2ex.com" || r1[1].ExternalIdentifiers["v2ex_id"] != "999888" {
		t.Fatalf("expected keenable fallback with v2ex_id=999888, got domain=%q ext=%#v", fb.seenDomain, r1[1].ExternalIdentifiers)
	}
	if _, hasFBFlag := r1[1].RawPayload["fallback_used"]; hasFBFlag {
		t.Fatalf("must not set fallback_used on historical v2ex index search")
	}
	r2, err := a.Search(context.Background(), domain.SearchRequest{Query: "爬山", MaxResults: 5})
	if err != nil || len(r2) < 1 {
		t.Fatalf("unexpected r2: err=%v len=%d", err, len(r2))
	}
	if calls != 1 {
		t.Fatalf("expected hot cache to avoid second subprocess call, got calls=%d", calls)
	}
}
