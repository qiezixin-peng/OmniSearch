package providers

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"omnisearch/internal/domain"
)

func TestKeenableSearchKeylessAndKeyed(t *testing.T) {
	var seenPath, seenKey, seenTitle string
	var seenBody map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenPath = r.URL.Path
		seenKey = r.Header.Get("X-API-Key")
		seenTitle = r.Header.Get("X-Keenable-Title")
		_ = json.NewDecoder(r.Body).Decode(&seenBody)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"id":"srh_1","query":"rust","mode":"pro",
			"results":[{"id":"srh_1.1","title":"Rust Lang","url":"https://www.rust-lang.org","snippet":"Systems language","published_at":"2026-10-01T00:00:00Z","acquired_at":"2026-12-01T00:00:00Z"}]
		}`))
	}))
	defer srv.Close()

	// Keyless with site & date filters
	a := NewKeenableAdapter(true, "", srv.URL, "OmniSearch-Test", 5, nil)
	a.retryBase = time.Millisecond
	df := time.Date(2026, 1, 2, 0, 0, 0, 0, time.UTC)
	dt := time.Date(2026, 12, 30, 0, 0, 0, 0, time.UTC)
	res, err := a.Search(context.Background(), domain.SearchRequest{
		Query: "rust", MaxResults: 50, Domain: "https://www.Rust-Lang.org/docs", DateFrom: &df, DateTo: &dt,
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if seenPath != "/v1/search/public" || seenTitle != "OmniSearch-Test" || seenKey != "" {
		t.Fatalf("unexpected keyless request: path=%q title=%q key=%q", seenPath, seenTitle, seenKey)
	}
	if seenBody["max_results"] != float64(20) || seenBody["site"] != "www.rust-lang.org" || seenBody["published_after"] != "2026-01-02" || seenBody["published_before"] != "2026-12-30" {
		t.Fatalf("unexpected body: %#v", seenBody)
	}
	if len(res) != 1 || res[0].SourceID != "keenable" || res[0].ExternalIdentifiers["keenable_id"] != "srh_1.1" {
		t.Fatalf("unexpected results: %#v", res)
	}

	// Keyed
	ak := NewKeenableAdapter(true, "kn-secret", srv.URL, "OmniSearch-Test", 5, nil)
	if _, err := ak.Search(context.Background(), domain.SearchRequest{Query: "rust", MaxResults: 3}); err != nil {
		t.Fatalf("unexpected keyed error: %v", err)
	}
	if seenPath != "/v1/search" || seenKey != "kn-secret" || seenTitle != "" {
		t.Fatalf("unexpected keyed request: path=%q title=%q key=%q", seenPath, seenTitle, seenKey)
	}
}

func TestKeenableSearchErrorClassification(t *testing.T) {
	cases := []struct {
		status    int
		body      string
		wantCode  string
		wantRetry bool
	}{
		{429, `{"code":"rate_limited","message":"slow down"}`, "RATE_LIMITED", true},
		{402, `{"code":"insufficient_credits","message":"no credits"}`, "QUOTA_EXCEEDED", false},
		{401, `{"code":"invalid_key","message":"bad key"}`, "AUTH_ERROR", false},
		{400, `{"code":"invalid_json","message":"bad body"}`, "INVALID_REQUEST", false},
		{502, `{"code":"upstream","message":"boom"}`, "UPSTREAM_ERROR", true},
	}
	for _, tc := range cases {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(tc.status)
			_, _ = w.Write([]byte(tc.body))
		}))
		a := NewKeenableAdapter(true, "", srv.URL, "OmniSearch", 5, nil)
		a.retryBase = time.Millisecond
		_, err := a.Search(context.Background(), domain.SearchRequest{Query: "q", MaxResults: 2})
		srv.Close()
		pe, ok := err.(*ProviderError)
		if !ok {
			t.Fatalf("status %d: expected ProviderError, got %T (%v)", tc.status, err, err)
		}
		if pe.Code != tc.wantCode || pe.Retryable != tc.wantRetry {
			t.Fatalf("status %d: got (%s, retry=%v), want (%s, retry=%v)", tc.status, pe.Code, pe.Retryable, tc.wantCode, tc.wantRetry)
		}
	}
}
