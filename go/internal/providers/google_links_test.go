package providers

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"

	"omnisearch/internal/rustcore"
)

type redirectTransport func(*http.Request) (*http.Response, error)

func (f redirectTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type testParser struct{}

func (testParser) ExtractGoogleRedirect(_ context.Context, body, base string, _ bool) (rustcore.GoogleRedirectResult, error) {
	return rustcore.GoogleRedirectResult{URL: &body}, nil
}
func TestGoogleLinkUsesIndividualResponse(t *testing.T) {
	calls := 0
	c := &http.Client{Transport: redirectTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.Host != "www.google.com" || r.URL.Path != "/goto" {
			t.Fatal(r.URL)
		}
		target := "https://example.org/" + r.URL.Query().Get("id")
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(target)), Header: http.Header{}}, nil
	})}
	for _, id := range []string{"one", "two"} {
		if got := googleLink(t.Context(), c, testParser{}, "https://www.google.com/search", "/goto?id="+id); got != "https://example.org/"+id {
			t.Fatal(got)
		}
	}
	for _, base := range []string{"https://example.org", "https://www.google.com:81", "http://www.google.com", "https://www.google.com.other.org"} {
		if googleLink(t.Context(), c, testParser{}, base, "/goto?id=bad") != "" {
			t.Fatal(base)
		}
	}
	if calls != 2 {
		t.Fatal(calls)
	}
}

func TestGoogleRedirectStopsAtExternalDestination(t *testing.T) {
	for _, tc := range []struct{ location, want string }{
		{"https://sqlite.org/fts5.html", "https://sqlite.org/fts5.html"},
		{"https://support.google.com/websearch/answer/181196", ""},
		{"https://www.google.com/search", ""},
	} {
		calls := 0
		c := &http.Client{
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
			Transport: redirectTransport(func(req *http.Request) (*http.Response, error) {
				calls++
				return &http.Response{StatusCode: 302, Header: http.Header{"Location": []string{tc.location}}, Body: http.NoBody, Request: req}, nil
			}),
		}
		got := googleLink(t.Context(), c, testParser{}, "https://www.google.co.jp/search", "/goto?id=1")
		if got != tc.want || calls != 1 {
			t.Fatalf("got %q, %d requests", got, calls)
		}
	}
}
