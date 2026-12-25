package fetchers

import (
	"context"
	"errors"
	"io"
	"net/http"
	"testing"
)

type documentTransport func(*http.Request) (*http.Response, error)

func (f documentTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func TestDocumentGETDisconnect(t *testing.T) {
	for _, tc := range []struct {
		name, method string
		first, last  error
		want         int
	}{
		{"reconnect", "GET", io.EOF, nil, 2},
		{"unexpected", "GET", io.ErrUnexpectedEOF, nil, 2},
		{"bounded", "GET", io.EOF, io.EOF, 2},
		{"cancel", "GET", io.EOF, context.Canceled, 1},
		{"timeout", "GET", context.DeadlineExceeded, context.DeadlineExceeded, 1},
		{"post", "POST", io.EOF, io.EOF, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			req, err := http.NewRequestWithContext(ctx, tc.method, "https://example.org/doc", nil)
			if err != nil {
				t.Fatal(err)
			}
			calls := 0
			client := &http.Client{Transport: documentTransport(func(r *http.Request) (*http.Response, error) {
				calls++
				if r.Context() != ctx {
					t.Fatal("lost request context")
				}
				if tc.name == "cancel" {
					cancel()
				}
				if calls == 1 {
					return nil, tc.first
				}
				if tc.last != nil {
					return nil, tc.last
				}
				return &http.Response{StatusCode: 200, Body: http.NoBody, Request: r}, nil
			})}
			resp, err := doDocumentGET(client, req)
			if resp != nil {
				resp.Body.Close()
			}
			if calls != tc.want || !errors.Is(err, tc.last) || (tc.last == nil && resp == nil) {
				t.Fatalf("calls=%d err=%v", calls, err)
			}
		})
	}
}
