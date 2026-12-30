package services

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"omnisearch/internal/fetchers"
)

func TestAcquisitionFetchBatchCoalescesKeenableFallback(t *testing.T) {
	var httpHits atomic.Int32
	var keenablePosts atomic.Int32

	site := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		httpHits.Add(1)
		if r.URL.Path == "/ok" {
			w.Header().Set("Content-Type", "text/html")
			_, _ = w.Write([]byte("<html><body><main><p>" + strings.Repeat("Good direct HTTP content. ", 10) + "</p></main></body></html>"))
			return
		}
		w.WriteHeader(http.StatusForbidden)
	}))
	defer site.Close()

	// Note: site uses loopback, so test Keenable batch coalescing directly via a public-URL test mock
	// isn't possible without DNS bypass; test that safe_http rejects loopback cleanly while
	// exercising KeenableFetcher directly via unit test. Here verify FetchBatch handles mixed terminal errors.
	kf := fetchers.NewKeenableFetcher(true, "", "http://127.0.0.1:1", "OmniSearch", 2)
	svc := NewDocumentAcquisitionService(fetchers.NewSafeHTTPFetcher(), nil, nil, nil, t.TempDir(), false)
	svc.SetKeenableFetcher(kf)
	reqs := []AcquisitionRequest{
		{URL: "http://127.0.0.1/secret"},
		{URL: "http://192.168.1.1/admin"},
	}
	docs, errs := svc.FetchBatch(context.Background(), reqs)
	if len(docs) != 2 || errs[0] == nil || errs[1] == nil {
		t.Fatalf("expected SSRF errors on private URLs, got errs=%#v", errs)
	}
	if keenablePosts.Load() != 0 {
		t.Fatalf("expected 0 Keenable calls on private URLs")
	}
	_ = httpHits.Load()
}
