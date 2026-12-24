package providers

import (
	"net/http"
	"testing"
)

func TestGitHubForbiddenClassification(t *testing.T) {
	for _, tc := range []struct{ remaining, code string }{
		{"0", "RATE_LIMITED"}, {"5", "ACCESS_DENIED"}, {"", "ACCESS_DENIED"},
	} {
		h := NewHTTPHelper("", 0, false, 1, nil)
		h.client.Transport = redirectTransport(func(req *http.Request) (*http.Response, error) {
			headers := http.Header{}
			headers.Set("X-RateLimit-Remaining", tc.remaining)
			return &http.Response{StatusCode: 403, Header: headers, Body: http.NoBody}, nil
		})
		_, status, err := h.DoRequest(t.Context(), "GET", "https://api.github.com/search/repositories", nil, nil, nil)
		if pe, ok := err.(*ProviderError); !ok || pe.Code != tc.code || status != 403 {
			t.Fatalf("remaining %q: status=%d err=%v", tc.remaining, status, err)
		}
	}
}
