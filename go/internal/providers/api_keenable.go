package providers

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
)

const defaultKeenableBaseURL = "https://api.keenable.ai"

type KeenableAdapter struct {
	enabled               bool
	apiKey                string
	baseURL               string
	appTitle              string
	timeout               time.Duration
	fallbackProxyResolver func() string
	client                *http.Client
	retryBase             time.Duration
}

func NewKeenableAdapter(enabled bool, apiKey, baseURL, appTitle string, timeoutSec float64, fallbackProxy func() string) *KeenableAdapter {
	base := strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if base == "" {
		base = defaultKeenableBaseURL
	}
	title := strings.TrimSpace(appTitle)
	if title == "" {
		title = "OmniSearch"
	}
	timeout := time.Duration(timeoutSec * float64(time.Second))
	if timeout <= 0 {
		timeout = 15 * time.Second
	}
	tr := &http.Transport{
		MaxIdleConns:        20,
		MaxIdleConnsPerHost: 10,
		IdleConnTimeout:     60 * time.Second,
		Proxy:               http.ProxyFromEnvironment,
	}
	return &KeenableAdapter{
		enabled:               enabled,
		apiKey:                strings.TrimSpace(apiKey),
		baseURL:               base,
		appTitle:              title,
		timeout:               timeout,
		fallbackProxyResolver: fallbackProxy,
		client:                &http.Client{Timeout: timeout, Transport: tr},
		retryBase:             500 * time.Millisecond,
	}
}

func (a *KeenableAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter(
		"keenable",
		"keenable_api",
		domain.CategoryWeb,
		domain.ChannelAPI,
		"keenable",
		[]string{"web", "news", "documentation"},
		false,
		true,
		true,
		3,
		domain.ReliabilityPublicAPI,
	)
}

func (a *KeenableAdapter) Configured() bool {
	return a != nil && a.enabled
}

func (a *KeenableAdapter) MinInterval() time.Duration {
	if a.apiKey != "" {
		return 0
	}
	return 300 * time.Millisecond
}

func (a *KeenableAdapter) Healthcheck(context.Context) bool {
	return a.Configured()
}

func (a *KeenableAdapter) endpointAndHeaders() (string, map[string]string) {
	headers := map[string]string{
		"Content-Type": "application/json",
		"Accept":       "application/json",
		"User-Agent":   "OmniSearch/" + domain.Version + " Keenable client",
	}
	if a.apiKey != "" {
		headers["X-API-Key"] = a.apiKey
		return a.baseURL + "/v1/search", headers
	}
	headers["X-Keenable-Title"] = a.appTitle
	return a.baseURL + "/v1/search/public", headers
}

func normalizeKeenableSite(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		return ""
	}
	if strings.Contains(s, "://") {
		if u, err := url.Parse(s); err == nil {
			s = u.Hostname()
		}
	} else {
		s = strings.SplitN(s, "/", 2)[0]
		s = strings.SplitN(s, "?", 2)[0]
		s = strings.SplitN(s, "#", 2)[0]
		if host, _, ok := strings.Cut(s, ":"); ok {
			s = host
		}
	}
	s = strings.ToLower(strings.TrimLeft(strings.TrimRight(s, "."), "*."))
	return s
}

func (a *KeenableAdapter) doPost(ctx context.Context, client *http.Client, endpoint string, headers map[string]string, bodyBytes []byte, maxAttempts int) ([]byte, int, error) {
	var lastErr error
	var lastStatus int
	for attempt := 0; attempt < maxAttempts; attempt++ {
		hReq, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
		if err != nil {
			return nil, 0, NewProviderError("INVALID_REQUEST", err.Error(), false)
		}
		for k, v := range headers {
			hReq.Header.Set(k, v)
		}
		resp, err := client.Do(hReq)
		if err != nil {
			if ctx.Err() != nil {
				return nil, 0, NewProviderError("UPSTREAM_ERROR", "request timed out: "+ctx.Err().Error(), true)
			}
			lastErr = err
			if attempt+1 >= maxAttempts {
				return nil, 0, NewProviderError("UPSTREAM_ERROR", err.Error(), true)
			}
			sleepCtx(ctx, a.retryBase<<attempt)
			continue
		}
		raw, rerr := io.ReadAll(io.LimitReader(resp.Body, 8*1024*1024))
		_ = resp.Body.Close()
		lastStatus = resp.StatusCode
		if rerr != nil {
			lastErr = rerr
			if attempt+1 >= maxAttempts {
				return nil, lastStatus, NewProviderError("UPSTREAM_ERROR", rerr.Error(), true)
			}
			sleepCtx(ctx, a.retryBase<<attempt)
			continue
		}
		if lastStatus != 429 && lastStatus < 500 {
			return raw, lastStatus, nil
		}
		if lastStatus == 429 {
			if ra := parseRetryAfter(resp.Header.Get("Retry-After")); ra > 3*time.Second {
				return raw, lastStatus, nil
			}
		}
		if attempt+1 >= maxAttempts {
			return raw, lastStatus, nil
		}
		delay := a.retryBase << attempt
		if ra := parseRetryAfter(resp.Header.Get("Retry-After")); ra > 0 {
			delay = minDuration(3*time.Second, ra)
		}
		sleepCtx(ctx, delay)
	}
	return nil, lastStatus, NewProviderError("UPSTREAM_ERROR", fmt.Sprint(lastErr), true)
}

func (a *KeenableAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if !a.Configured() {
		return nil, NewProviderError("NOT_CONFIGURED", "Keenable search is disabled", false)
	}
	maxResults := req.MaxResults
	if maxResults < 1 {
		maxResults = 1
	}
	if maxResults > 20 {
		maxResults = 20
	}
	payload := map[string]any{
		"query":              req.Query,
		"max_results":        maxResults,
		"snippet_max_length": 400,
	}
	if site := normalizeKeenableSite(req.Domain); site != "" {
		payload["site"] = site
	}
	if req.DateFrom != nil {
		payload["published_after"] = req.DateFrom.UTC().Format("2006-01-02")
	}
	if req.DateTo != nil {
		payload["published_before"] = req.DateTo.UTC().Format("2006-01-02")
	}
	bodyBytes, err := json.Marshal(payload)
	if err != nil {
		return nil, NewProviderError("INVALID_REQUEST", err.Error(), false)
	}
	endpoint, headers := a.endpointAndHeaders()
	raw, status, err := a.doPost(ctx, a.client, endpoint, headers, bodyBytes, 2)
	if err != nil && a.fallbackProxyResolver != nil {
		if pURL := a.fallbackProxyResolver(); pURL != "" {
			if parsed, perr := url.Parse(pURL); perr == nil {
				fc := &http.Client{
					Timeout:   minDuration(a.timeout, 10*time.Second),
					Transport: &http.Transport{Proxy: http.ProxyURL(parsed)},
				}
				raw, status, err = a.doPost(ctx, fc, endpoint, headers, bodyBytes, 1)
			}
		}
	}
	if err != nil {
		return nil, err
	}
	if status >= 400 {
		return nil, classifyKeenableHTTPError(status, raw)
	}
	var parsed struct {
		ID      string `json:"id"`
		Mode    string `json:"mode"`
		Results []struct {
			ID          string `json:"id"`
			Title       string `json:"title"`
			URL         string `json:"url"`
			Snippet     string `json:"snippet"`
			PublishedAt string `json:"published_at"`
			AcquiredAt  string `json:"acquired_at"`
		} `json:"results"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return nil, NewProviderError("INVALID_RESPONSE", "invalid JSON from Keenable: "+err.Error(), false)
	}
	out := make([]domain.SearchResult, 0, len(parsed.Results))
	for _, it := range parsed.Results {
		if strings.TrimSpace(it.URL) == "" {
			continue
		}
		title := strings.TrimSpace(it.Title)
		if title == "" {
			title = it.URL
		}
		ext := map[string]string{}
		if it.ID != "" {
			ext["keenable_id"] = it.ID
		}
		rawMeta := map[string]any{
			"search_id": parsed.ID,
			"mode":      parsed.Mode,
			"keyed":     a.apiKey != "",
		}
		if it.AcquiredAt != "" {
			rawMeta["acquired_at"] = it.AcquiredAt
		}
		out = append(out, domain.SearchResult{
			ID:                  uuid.NewString(),
			SourceID:            "keenable",
			AdapterID:           "keenable_api",
			Channel:             domain.ChannelAPI,
			ResultType:          "web_page",
			Title:               title,
			URL:                 it.URL,
			OriginalLanguage:    domain.StrPtr(req.Language),
			Snippet:             strPtr(it.Snippet),
			PublishedAt:         parseISODate(it.PublishedAt),
			RetrievedAt:         nowUTC(),
			Authors:             []string{},
			ExternalIdentifiers: ext,
			RawPayload:          rawMeta,
		})
	}
	return out, nil
}

func classifyKeenableHTTPError(status int, raw []byte) error {
	var body struct {
		Error   string `json:"error"`
		Message string `json:"message"`
		Code    string `json:"code"`
	}
	_ = json.Unmarshal(raw, &body)
	msg := strings.TrimSpace(body.Message)
	if msg == "" {
		msg = strings.TrimSpace(body.Error)
	}
	if msg == "" {
		msg = fmt.Sprintf("Keenable returned HTTP %d", status)
	}
	if body.Code != "" {
		msg = fmt.Sprintf("%s (%s)", msg, body.Code)
	}
	switch status {
	case 429:
		return NewProviderError("RATE_LIMITED", msg, true)
	case 402:
		return NewProviderError("QUOTA_EXCEEDED", msg, false)
	case 401, 403:
		return NewProviderError("AUTH_ERROR", msg, false)
	case 400:
		return NewProviderError("INVALID_REQUEST", msg, false)
	default:
		if status >= 500 {
			return NewProviderError("UPSTREAM_ERROR", msg, true)
		}
		return NewProviderError("INVALID_REQUEST", msg, false)
	}
}
