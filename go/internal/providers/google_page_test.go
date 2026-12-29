package providers

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"omnisearch/internal/domain"
	"omnisearch/internal/fetchers"
)

func TestGoogleAccessGateStopsBeforeRetryAndParse(t *testing.T) {
	for _, tc := range []struct {
		code   string
		status int
		target string
	}{
		{"VERIFICATION_REQUIRED", 200, "https://www.google.co.jp/sorry/index?continue=private"},
		{"CONSENT_REQUIRED", 200, "https://consent.google.com/m"},
		{"RATE_LIMITED", 429, "https://www.google.com/search"},
		{"ACCESS_DENIED", 403, "https://www.google.com/search"},
	} {
		t.Run(tc.code, func(t *testing.T) {
			var calls atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				var req fetchers.FetchRequest
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					t.Error(err)
				}
				if !strings.Contains(req.WaitSelector, "#captcha-form") || !strings.Contains(req.WaitSelector, "#search") {
					t.Errorf("selector %q", req.WaitSelector)
				}
				json.NewEncoder(w).Encode(fetchers.FetchedDocument{StatusCode: tc.status, FinalURL: tc.target})
			}))
			defer srv.Close()
			client := fetchers.NewStealthSidecarClient("", "", srv.URL, 0, "", 0, false, nil)
			a := NewBrowserAdapter("google", "google_chrome", domain.CategoryWeb, "web_page", nil, 0, BrowserDeps{Sidecar: client})
			items, err := a.Search(t.Context(), domain.SearchRequest{Query: "private", MaxResults: 2})
			pe, ok := err.(*ProviderError)
			if !ok || pe.Code != tc.code || strings.Contains(pe.Message, "private") || calls.Load() != 1 || len(items) != 0 {
				t.Fatalf("items=%v err=%v calls=%d", items, err, calls.Load())
			}
		})
	}
}

func TestGoogleQueryIsNotAnAccessGate(t *testing.T) {
	if err := googleAccessFailure(fetchers.FetchedDocument{StatusCode: 200, FinalURL: "https://www.google.com/search?q=/sorry/index", RawHTML: "<h3>consent.google.com</h3>"}); err != nil {
		t.Fatal(err)
	}
}

func TestGoogleFetchTimeoutIsBoundedAndVisible(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var req struct {
			Backend string
			URL     string
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Error(err)
		}
		if req.Backend != "scrapling_chrome" {
			t.Errorf("unexpected browser %s", req.Backend)
		}
		w.WriteHeader(http.StatusBadGateway)
		json.NewEncoder(w).Encode(map[string]string{"error_code": "FETCH_TIMEOUT"})
	}))
	defer srv.Close()
	client := fetchers.NewStealthSidecarClient("", "", srv.URL, 0, "", 0, false, nil)
	a := NewBrowserAdapter("google", "google_chrome", domain.CategoryWeb, "web_page", nil, 0, BrowserDeps{Sidecar: client})
	_, err := a.Search(t.Context(), domain.SearchRequest{Query: "test", MaxResults: 2})
	pe, ok := err.(*ProviderError)
	if !ok || pe.Code != "TIMEOUT" || !pe.Retryable || calls.Load() != 2 {
		t.Fatalf("err=%v calls=%d", err, calls.Load())
	}
}
