package providers

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"

	"omnisearch/internal/domain"
)

func TestWikipediaResponses(t *testing.T) {
	const busy = `{"error":{"code":"cirrussearch-too-busy-error"}}`
	const hit = `{"query":{"search":[{"title":"SQLite","pageid":7}]}}`
	const inconsistent = `{"query":{"searchinfo":{"totalhits":2},"search":[]}}`
	for _, tc := range []struct {
		name, first, second, cursor, code string
		count                             int
	}{
		{"busy recovers", busy, hit, "", "", 1},
		{"busy exhausted", busy, busy, "", "UPSTREAM_ERROR", 0},
		{"no match", `{"query":{"searchinfo":{"totalhits":0},"search":[]}}`, "", "", "", 0},
		{"page end", inconsistent, "", "2", "", 0},
		{"missing page", inconsistent, inconsistent, "", "INVALID_RESPONSE", 0},
		{"missing list", `{"query":{}}`, "", "", "INVALID_RESPONSE", 0},
		{"blank title", `{"query":{"search":[{"title":" "}]}}`, "", "", "INVALID_RESPONSE", 0},
		{"rate limited", `{"error":{"code":"ratelimited"}}`, "", "", "RATE_LIMITED", 0},
		{"access", `{"error":{"code":"readapidenied"}}`, "", "", "ACCESS_DENIED", 0},
		{"unknown", `{"error":{"code":"other"}}`, "", "", "API_ERROR", 0},
		{"cancel", busy, "", "", "cancel", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			a := NewWikipediaAdapter(nil)
			a.http.RetryBase = 0
			calls := 0
			a.http.client.Transport = redirectTransport(func(req *http.Request) (*http.Response, error) {
				calls++
				q := req.URL.Query()
				if q.Get("srsearch") != "SQLite" || req.URL.Host != "zh.wikipedia.org" || q.Get("srlimit") != "3" {
					t.Fatal(req.URL)
				}
				body := tc.first
				if calls > 1 {
					if calls > 2 || q.Get("srinfo") != "totalhits" {
						t.Fatal(req.URL)
					}
					body = tc.second
				}
				if tc.code == "cancel" {
					cancel()
				}
				return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body)), Header: http.Header{}}, nil
			})
			got, err := a.Search(ctx, domain.SearchRequest{Query: "SQLite", Language: "zh-CN", MaxResults: 3, Cursor: tc.cursor})
			want := 1
			if tc.second != "" {
				want++
			}
			if calls != want || len(got) != tc.count {
				t.Fatalf("calls=%d results=%d error=%v", calls, len(got), err)
			}
			if tc.code == "cancel" {
				if !errors.Is(err, context.Canceled) {
					t.Fatal(err)
				}
				return
			}
			var pe *ProviderError
			if tc.code == "" {
				if err != nil {
					t.Fatal(err)
				}
			} else if !errors.As(err, &pe) || pe.Code != tc.code {
				t.Fatalf("want %s got %v", tc.code, err)
			}
			if len(got) > 0 && got[0].RawPayload["retry_reason"] != "Wikipedia API: cirrussearch-too-busy-error" {
				t.Fatal(got)
			}
		})
	}
}
