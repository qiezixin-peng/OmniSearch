package providers

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

type HTTPHelper struct {
	UserAgent             string
	Timeout               time.Duration
	TrustEnvProxy         bool
	MaxAttempts           int
	RetryBase             time.Duration
	MaxRetryAfter         time.Duration
	FallbackProxyResolver func() string
	client                *http.Client
}

func NewHTTPHelper(ua string, timeout time.Duration, trustEnv bool, maxAttempts int, fallbackProxy func() string) *HTTPHelper {
	if ua == "" {
		ua = "OmniSearch/0.4.2"
	}
	if timeout <= 0 {
		timeout = 12 * time.Second
	}
	if maxAttempts < 1 {
		maxAttempts = 2
	}
	tr := &http.Transport{
		MaxIdleConns:        40,
		MaxIdleConnsPerHost: 20,
		IdleConnTimeout:     60 * time.Second,
	}
	if trustEnv {
		tr.Proxy = http.ProxyFromEnvironment
	}
	return &HTTPHelper{
		UserAgent:             ua,
		Timeout:               timeout,
		TrustEnvProxy:         trustEnv,
		MaxAttempts:           maxAttempts,
		RetryBase:             500 * time.Millisecond,
		MaxRetryAfter:         3 * time.Second,
		FallbackProxyResolver: fallbackProxy,
		client:                &http.Client{Timeout: timeout, Transport: tr},
	}
}

func (h *HTTPHelper) DoRequest(ctx context.Context, method, rawURL string, query url.Values, headers map[string]string, body io.Reader) ([]byte, int, error) {
	target := rawURL
	if len(query) > 0 {
		sep := "?"
		if strings.Contains(target, "?") {
			sep = "&"
		}
		target = target + sep + query.Encode()
	}
	data, status, err := h.doAttempts(ctx, h.client, method, target, headers, body, h.MaxAttempts)
	if err != nil {
		if pe, ok := err.(*ProviderError); ok && (pe.Code == "TIMEOUT" || pe.Code == "NETWORK_ERROR") && h.FallbackProxyResolver != nil {
			if pURL := h.FallbackProxyResolver(); pURL != "" {
				if parsed, perr := url.Parse(pURL); perr == nil {
					fc := &http.Client{
						Timeout:   minDuration(h.Timeout, 8*time.Second),
						Transport: &http.Transport{Proxy: http.ProxyURL(parsed)},
					}
					data, status, err = h.doAttempts(ctx, fc, method, target, headers, body, 1)
				}
			}
		}
		if err != nil {
			return nil, status, err
		}
	}
	switch {
	case status == 429:
		return nil, status, NewProviderError("RATE_LIMITED", fmt.Sprintf("rate limited by %s", rawURL), true)
	case status == 402:
		return nil, status, NewProviderError("PAYMENT_REQUIRED", fmt.Sprintf("credits or payment required by %s", rawURL), false)
	case status == 401 || status == 403:
		return nil, status, NewProviderError("ACCESS_DENIED", fmt.Sprintf("access denied by %s", rawURL), false)
	case status >= 500:
		return nil, status, NewProviderError("UPSTREAM_ERROR", fmt.Sprintf("upstream returned %d", status), true)
	case status >= 400:
		return nil, status, NewProviderError("BAD_RESPONSE", fmt.Sprintf("upstream returned %d", status), false)
	}
	return data, status, nil
}

func (h *HTTPHelper) doAttempts(ctx context.Context, client *http.Client, method, target string, headers map[string]string, body io.Reader, maxAttempts int) ([]byte, int, error) {
	var lastErr error
	var lastStatus int
	for attempt := 0; attempt < maxAttempts; attempt++ {
		req, err := http.NewRequestWithContext(ctx, method, target, body)
		if err != nil {
			return nil, 0, NewProviderError("BAD_REQUEST", err.Error(), false)
		}
		req.Header.Set("User-Agent", h.UserAgent)
		req.Header.Set("Accept", "application/json")
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		resp, err := client.Do(req)
		if err != nil {
			if ctx.Err() != nil {
				return nil, 0, NewProviderError("TIMEOUT", fmt.Sprintf("request timed out: %s", target), true)
			}
			lastErr = err
			if attempt+1 >= maxAttempts {
				msg := err.Error()
				if strings.Contains(strings.ToLower(msg), "timeout") {
					return nil, 0, NewProviderError("TIMEOUT", msg, true)
				}
				return nil, 0, NewProviderError("NETWORK_ERROR", msg, true)
			}
			sleepCtx(ctx, h.RetryBase<<attempt)
			continue
		}
		raw, rerr := io.ReadAll(io.LimitReader(resp.Body, 16*1024*1024))
		_ = resp.Body.Close()
		lastStatus = resp.StatusCode
		if rerr != nil {
			lastErr = rerr
			if attempt+1 >= maxAttempts {
				return nil, lastStatus, NewProviderError("NETWORK_ERROR", rerr.Error(), true)
			}
			sleepCtx(ctx, h.RetryBase<<attempt)
			continue
		}
		// Only classify a GitHub 403 as throttling with explicit quota evidence.
		if lastStatus == http.StatusForbidden && strings.EqualFold(req.URL.Hostname(), "api.github.com") &&
			(resp.Header.Get("X-RateLimit-Remaining") == "0" || parseRetryAfter(resp.Header.Get("Retry-After")) > 0) {
			return nil, lastStatus, NewProviderError("RATE_LIMITED", "GitHub API rate limit reached", true)
		}
		if lastStatus != 429 && lastStatus != 500 && lastStatus != 502 && lastStatus != 503 && lastStatus != 504 {
			return raw, lastStatus, nil
		}
		delay := h.RetryBase << attempt
		if ra := parseRetryAfter(resp.Header.Get("Retry-After")); ra > 0 {
			if lastStatus == 429 && ra > h.MaxRetryAfter {
				return raw, lastStatus, nil
			}
			delay = minDuration(10*time.Second, ra)
		}
		if attempt+1 >= maxAttempts {
			return raw, lastStatus, nil
		}
		sleepCtx(ctx, delay)
	}
	return nil, lastStatus, NewProviderError("NETWORK_ERROR", fmt.Sprint(lastErr), true)
}

func (h *HTTPHelper) GetJSON(ctx context.Context, rawURL string, query url.Values, headers map[string]string, out any) error {
	raw, _, err := h.DoRequest(ctx, http.MethodGet, rawURL, query, headers, nil)
	if err != nil {
		return err
	}
	if err := json.Unmarshal(raw, out); err != nil {
		return NewProviderError("INVALID_RESPONSE", fmt.Sprintf("invalid JSON from %s: %v", rawURL, err), false)
	}
	return nil
}

func (h *HTTPHelper) GetText(ctx context.Context, rawURL string, query url.Values, headers map[string]string) (string, error) {
	raw, _, err := h.DoRequest(ctx, http.MethodGet, rawURL, query, headers, nil)
	if err != nil {
		return "", err
	}
	return string(raw), nil
}

func parseRetryAfter(v string) time.Duration {
	v = strings.TrimSpace(v)
	if v == "" {
		return 0
	}
	if sec, err := strconv.ParseFloat(v, 64); err == nil && sec > 0 {
		return time.Duration(sec * float64(time.Second))
	}
	if t, err := http.ParseTime(v); err == nil {
		if d := time.Until(t); d > 0 {
			return d
		}
	}
	return 0
}

func minDuration(a, b time.Duration) time.Duration {
	if a < b {
		return a
	}
	return b
}

func sleepCtx(ctx context.Context, d time.Duration) {
	if d <= 0 {
		return
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
	case <-t.C:
	}
}

func parseISODate(raw string) *time.Time {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil
	}
	layouts := []string{
		time.RFC3339Nano,
		time.RFC3339,
		"2006-01-02",
		time.RFC1123Z,
		time.RFC1123,
	}
	for _, l := range layouts {
		if t, err := time.Parse(l, raw); err == nil {
			u := t.UTC()
			return &u
		}
	}
	return nil
}
