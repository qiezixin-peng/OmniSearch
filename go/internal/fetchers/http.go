package fetchers

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"omnisearch/internal/security"
)

type SafeHTTPFetcher struct {
	UserAgent string
}

func NewSafeHTTPFetcher() *SafeHTTPFetcher {
	return &SafeHTTPFetcher{
		UserAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) OmniSearch/0.4.2",
	}
}

func (f *SafeHTTPFetcher) Fetch(ctx context.Context, req FetchRequest) (FetchedDocument, error) {
	if err := security.ValidatePublicURL(ctx, req.URL); err != nil {
		return FetchedDocument{}, err
	}
	timeout := time.Duration(req.TimeoutMS) * time.Millisecond
	if timeout <= 0 {
		timeout = 12 * time.Second
	}
	maxBytes := req.MaxBytes
	if maxBytes <= 0 {
		maxBytes = 30 * 1024 * 1024
	}
	reqCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	transport := &http.Transport{DialContext: security.DialPublic, Proxy: nil, ForceAttemptHTTP2: true}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport,
		Timeout: timeout,
		CheckRedirect: func(r *http.Request, via []*http.Request) error {
			if len(via) >= 10 {
				return errors.New("too many redirects")
			}
			return security.ValidatePublicURL(r.Context(), r.URL.String())
		},
	}
	hReq, err := http.NewRequestWithContext(reqCtx, http.MethodGet, req.URL, nil)
	if err != nil {
		return FetchedDocument{}, err
	}
	hReq.Header.Set("User-Agent", f.UserAgent)
	hReq.Header.Set("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8")
	resp, err := doDocumentGET(client, hReq)
	if err != nil {
		return FetchedDocument{}, err
	}
	defer resp.Body.Close()

	limited := io.LimitReader(resp.Body, int64(maxBytes)+1)
	body, err := io.ReadAll(limited)
	if err != nil {
		return FetchedDocument{}, err
	}
	if len(body) > maxBytes {
		return FetchedDocument{}, fmt.Errorf("response exceeded max_bytes limit (%d)", maxBytes)
	}
	ct := resp.Header.Get("Content-Type")
	lowerCT := strings.ToLower(ct)
	isBinary := strings.Contains(lowerCT, "pdf") ||
		strings.Contains(lowerCT, "officedocument") ||
		strings.Contains(lowerCT, "octet-stream") ||
		strings.Contains(lowerCT, "zip") ||
		(len(body) >= 4 && string(body[:4]) == "%PDF") ||
		(len(body) >= 4 && string(body[:4]) == "PK\x03\x04")

	doc := FetchedDocument{
		URL:         req.URL,
		FinalURL:    resp.Request.URL.String(),
		Mode:        ModeHTTP,
		StatusCode:  resp.StatusCode,
		ContentType: ct,
		FetchedAt:   time.Now().UTC(),
		Metadata:    map[string]any{"engine": "safe_http"},
	}
	if isBinary {
		doc.RawBytes = body
	} else {
		doc.RawHTML = string(body)
		doc.Markdown = string(body)
	}
	return doc, nil
}

// Retry a dropped connection only before headers arrive. Both attempts share
// the original deadline, public-address dialer and redirect checks.
func doDocumentGET(client *http.Client, req *http.Request) (*http.Response, error) {
	resp, err := client.Do(req)
	if resp != nil || req.Method != http.MethodGet || req.Body != nil ||
		(!errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF)) {
		return resp, err
	}
	if ctxErr := req.Context().Err(); ctxErr != nil {
		return nil, ctxErr
	}
	return client.Do(req.Clone(req.Context()))
}
