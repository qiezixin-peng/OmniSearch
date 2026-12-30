package fetchers

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestKeenableFetcherBlocksPrivateURL(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		w.WriteHeader(200)
	}))
	defer srv.Close()

	f := NewKeenableFetcher(true, "", srv.URL, "OmniSearch", 5)
	_, err := f.Fetch(context.Background(), FetchRequest{URL: "http://127.0.0.1:8080/secret", Mode: ModeKeenable})
	if err == nil {
		t.Fatal("expected SSRF error for loopback URL")
	}
	if calls != 0 {
		t.Fatalf("expected 0 HTTP calls for private URL, got %d", calls)
	}
}

func TestKeenableFetcherSuccessAndEntryError(t *testing.T) {
	mode := "ok"
	var seenPath, seenTitle, seenKey string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenPath = r.URL.Path
		seenTitle = r.Header.Get("X-Keenable-Title")
		seenKey = r.Header.Get("X-API-Key")
		w.Header().Set("Content-Type", "application/json")
		if mode == "ok" {
			_, _ = w.Write([]byte(`{"results":[{"url":"https://example.com/article","title":"Article","content":"# Hello\n\nBody text","truncated":false,"total_chars":18}]}`))
			return
		}
		_, _ = w.Write([]byte(`{"results":[{"url":"https://example.com/paywall","error":{"status":422,"code":"target_paywalled","message":"paywall"}}]}`))
	}))
	defer srv.Close()

	f := NewKeenableFetcher(true, "", srv.URL, "OmniSearch-T", 5)
	doc, err := f.Fetch(context.Background(), FetchRequest{URL: "https://example.com/article", Mode: ModeKeenable})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if seenPath != "/v1/fetch/public" || seenTitle != "OmniSearch-T" || seenKey != "" {
		t.Fatalf("unexpected keyless fetch headers: path=%q title=%q key=%q", seenPath, seenTitle, seenKey)
	}
	if doc.Mode != ModeKeenable || !strings.Contains(doc.Markdown, "Body text") {
		t.Fatalf("unexpected doc: %#v", doc)
	}

	mode = "err"
	fk := NewKeenableFetcher(true, "kn-key", srv.URL, "OmniSearch-T", 5)
	_, err = fk.Fetch(context.Background(), FetchRequest{URL: "https://example.com/paywall", Mode: ModeKeenable})
	if err == nil || !strings.Contains(err.Error(), "target_paywalled") {
		t.Fatalf("expected target_paywalled error, got %v", err)
	}
	if seenPath != "/v1/fetch" || seenKey != "kn-key" {
		t.Fatalf("unexpected keyed fetch headers: path=%q key=%q", seenPath, seenKey)
	}
}

func TestKeenableFetcherBatchChunkingAndProxyFallback(t *testing.T) {
	posts := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		posts++
		w.Header().Set("Content-Type", "application/json")
		if posts == 1 {
			_, _ = w.Write([]byte(`{"results":[
				{"url":"https://example.com/1","title":"1","content":"content one"},
				{"url":"https://example.com/2-redir","title":"2","content":"content two"},
				{"url":"https://example.com/3","error":{"status":422,"code":"blocked","message":"nope"}},
				{"url":"https://example.com/4","title":"4","content":"content four"},
				{"url":"https://example.com/5","title":"5","content":"content five"}
			]}`))
			return
		}
		_, _ = w.Write([]byte(`{"results":[{"url":"https://example.com/6","title":"6","content":"content six"}]}`))
	}))
	defer srv.Close()

	f := NewKeenableFetcher(true, "", srv.URL, "OmniSearch", 5)
	if f.Client == nil {
		t.Fatal("expected pooled default client on NewKeenableFetcher")
	}
	urls := []string{
		"http://127.0.0.1/blocked",
		"https://example.com/1",
		"https://example.com/2",
		"https://example.com/3",
		"https://example.com/4",
		"https://example.com/5",
		"https://example.com/6",
	}
	docs, errs := f.FetchBatch(context.Background(), urls, 5000)
	if posts != 2 {
		t.Fatalf("expected 2 chunked batch POSTs for 6 valid URLs, got %d", posts)
	}
	if errs["http://127.0.0.1/blocked"] == nil || errs["https://example.com/3"] == nil {
		t.Fatalf("expected errors for private and blocked URLs, got %#v", errs)
	}
	if len(docs) != 5 || docs["https://example.com/2"].FinalURL != "https://example.com/2-redir" {
		t.Fatalf("unexpected batch docs: %#v", docs)
	}

	// Proxy fallback retry when primary client fails
	proxySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"results":[{"url":"https://example.com/ok","title":"ok","content":"via proxy"}]}`))
	}))
	defer proxySrv.Close()
	pf := NewKeenableFetcher(true, "", "http://127.0.0.1:1", "OmniSearch", 2)
	pf.SetFallbackProxy(func() string { return proxySrv.URL })
	// Use a dedicated target URL routed to proxySrv via HTTP proxy.
	doc, err := pf.Fetch(context.Background(), FetchRequest{URL: "https://example.com/ok", Mode: ModeKeenable})
	if err != nil || doc.Markdown != "via proxy" {
		t.Fatalf("expected proxy fallback success, got doc=%#v err=%v", doc, err)
	}
}
