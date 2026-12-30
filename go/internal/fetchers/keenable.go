package fetchers

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"

	"omnisearch/internal/security"
)

const (
	defaultKeenableFetchBaseURL = "https://api.keenable.ai"
	keenableFetchBatchSize      = 5
)

type KeenableFetcher struct {
	Enabled               bool
	APIKey                string
	BaseURL               string
	AppTitle              string
	Timeout               time.Duration
	Client                *http.Client
	fallbackProxyResolver func() string
}

func NewKeenableFetcher(enabled bool, apiKey, baseURL, appTitle string, timeoutSeconds float64) *KeenableFetcher {
	base := strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if base == "" {
		base = defaultKeenableFetchBaseURL
	}
	title := strings.TrimSpace(appTitle)
	if title == "" {
		title = "OmniSearch"
	}
	t := time.Duration(timeoutSeconds * float64(time.Second))
	if t <= 0 {
		t = 15 * time.Second
	}
	tr := &http.Transport{
		MaxIdleConns:        20,
		MaxIdleConnsPerHost: 10,
		IdleConnTimeout:     60 * time.Second,
		Proxy:               http.ProxyFromEnvironment,
	}
	return &KeenableFetcher{
		Enabled:  enabled,
		APIKey:   strings.TrimSpace(apiKey),
		BaseURL:  base,
		AppTitle: title,
		Timeout:  t,
		Client:   &http.Client{Transport: tr},
	}
}

func (f *KeenableFetcher) SetFallbackProxy(fn func() string) {
	f.fallbackProxyResolver = fn
}

func (f *KeenableFetcher) Configured() bool {
	return f != nil && f.Enabled && f.BaseURL != ""
}

func (f *KeenableFetcher) Keyed() bool {
	return f != nil && f.APIKey != ""
}

func (f *KeenableFetcher) endpointAndHeaders() (string, map[string]string) {
	endpoint := f.BaseURL + "/v1/fetch/public"
	headers := map[string]string{
		"Content-Type": "application/json",
		"Accept":       "application/json",
	}
	if f.APIKey != "" {
		endpoint = f.BaseURL + "/v1/fetch"
		headers["X-API-Key"] = f.APIKey
	} else {
		headers["X-Keenable-Title"] = f.AppTitle
	}
	return endpoint, headers
}

func (f *KeenableFetcher) doPost(ctx context.Context, client *http.Client, endpoint string, headers map[string]string, bodyBytes []byte, timeout time.Duration) ([]byte, int, error) {
	reqCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	hReq, err := http.NewRequestWithContext(reqCtx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
	if err != nil {
		return nil, 0, err
	}
	for k, v := range headers {
		hReq.Header.Set(k, v)
	}
	resp, err := client.Do(hReq)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	raw, rerr := io.ReadAll(io.LimitReader(resp.Body, 16*1024*1024))
	if rerr != nil {
		return nil, resp.StatusCode, rerr
	}
	return raw, resp.StatusCode, nil
}

type keenableFetchItem struct {
	URL        string `json:"url"`
	Title      string `json:"title"`
	Content    string `json:"content"`
	Truncated  bool   `json:"truncated"`
	TotalChars int    `json:"total_chars"`
	Error      *struct {
		Status  int    `json:"status"`
		Code    string `json:"code"`
		Message string `json:"message"`
	} `json:"error"`
}

func (f *KeenableFetcher) postURLs(ctx context.Context, urls []string, timeout time.Duration) ([]keenableFetchItem, error) {
	endpoint, headers := f.endpointAndHeaders()
	bodyBytes, err := json.Marshal(map[string]any{"urls": urls})
	if err != nil {
		return nil, err
	}
	client := f.Client
	if client == nil {
		client = &http.Client{Timeout: timeout}
	}
	raw, status, err := f.doPost(ctx, client, endpoint, headers, bodyBytes, timeout)
	if err != nil && ctx.Err() == nil && f.fallbackProxyResolver != nil {
		if pURL := strings.TrimSpace(f.fallbackProxyResolver()); pURL != "" {
			if parsed, perr := url.Parse(pURL); perr == nil {
				proxyTimeout := timeout
				if proxyTimeout > 10*time.Second {
					proxyTimeout = 10 * time.Second
				}
				fc := &http.Client{
					Transport: &http.Transport{Proxy: http.ProxyURL(parsed)},
				}
				raw, status, err = f.doPost(ctx, fc, endpoint, headers, bodyBytes, proxyTimeout)
			}
		}
	}
	if err != nil {
		return nil, err
	}
	if status >= 400 {
		return nil, fmt.Errorf("keenable fetch HTTP %d: %s", status, strings.TrimSpace(string(raw)))
	}
	var parsed struct {
		Results []keenableFetchItem `json:"results"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return nil, fmt.Errorf("keenable fetch invalid JSON: %w", err)
	}
	if len(parsed.Results) == 0 {
		return nil, errors.New("keenable fetch returned empty results")
	}
	return parsed.Results, nil
}

func (f *KeenableFetcher) itemToDocument(ctx context.Context, reqURL string, item keenableFetchItem) (FetchedDocument, error) {
	if item.Error != nil {
		return FetchedDocument{}, fmt.Errorf("keenable fetch error (%s): %s", item.Error.Code, item.Error.Message)
	}
	content := strings.TrimSpace(item.Content)
	if content == "" {
		return FetchedDocument{}, errors.New("keenable fetch returned empty content")
	}
	finalURL := strings.TrimSpace(item.URL)
	if finalURL == "" {
		finalURL = reqURL
	}
	if err := security.ValidatePublicURL(ctx, finalURL); err != nil {
		return FetchedDocument{}, err
	}
	return FetchedDocument{
		URL:         reqURL,
		FinalURL:    finalURL,
		Mode:        ModeKeenable,
		StatusCode:  200,
		ContentType: "text/markdown",
		Markdown:    content,
		FetchedAt:   time.Now().UTC(),
		Metadata: map[string]any{
			"engine":      "keenable",
			"title":       item.Title,
			"keyed":       f.APIKey != "",
			"truncated":   item.Truncated,
			"total_chars": item.TotalChars,
		},
	}, nil
}

func (f *KeenableFetcher) Fetch(ctx context.Context, req FetchRequest) (FetchedDocument, error) {
	if !f.Configured() {
		return FetchedDocument{}, errors.New("keenable fetcher is not enabled")
	}
	if req.Mode != "" && req.Mode != ModeKeenable {
		return FetchedDocument{}, fmt.Errorf("keenable fetcher only accepts keenable mode, got %s", req.Mode)
	}
	if err := security.ValidatePublicURL(ctx, req.URL); err != nil {
		return FetchedDocument{}, err
	}
	timeout := f.Timeout
	if req.TimeoutMS > 0 {
		t := time.Duration(req.TimeoutMS) * time.Millisecond
		if t < timeout {
			timeout = t
		}
	}
	items, err := f.postURLs(ctx, []string{req.URL}, timeout)
	if err != nil {
		return FetchedDocument{}, err
	}
	return f.itemToDocument(ctx, req.URL, items[0])
}

func (f *KeenableFetcher) FetchBatch(ctx context.Context, urls []string, timeoutMS int) (map[string]FetchedDocument, map[string]error) {
	docs := map[string]FetchedDocument{}
	errs := map[string]error{}
	if !f.Configured() {
		for _, u := range urls {
			errs[u] = errors.New("keenable fetcher is not enabled")
		}
		return docs, errs
	}
	timeout := f.Timeout
	if timeoutMS > 0 {
		t := time.Duration(timeoutMS) * time.Millisecond
		if t < timeout {
			timeout = t
		}
	}
	valid := make([]string, 0, len(urls))
	seen := map[string]bool{}
	for _, raw := range urls {
		if seen[raw] {
			continue
		}
		seen[raw] = true
		if err := security.ValidatePublicURL(ctx, raw); err != nil {
			errs[raw] = err
			continue
		}
		valid = append(valid, raw)
	}
	for start := 0; start < len(valid); start += keenableFetchBatchSize {
		end := start + keenableFetchBatchSize
		if end > len(valid) {
			end = len(valid)
		}
		chunk := valid[start:end]
		items, err := f.postURLs(ctx, chunk, timeout)
		if err != nil {
			for _, u := range chunk {
				errs[u] = err
			}
			continue
		}
		matched := make(map[string]keenableFetchItem, len(chunk))
		exact := make(map[string]keenableFetchItem, len(items))
		usedPos := make([]bool, len(items))
		for _, it := range items {
			key := strings.TrimSpace(it.URL)
			if key != "" {
				exact[key] = it
				exact[strings.TrimRight(key, "/")] = it
			}
		}
		for i, reqURL := range chunk {
			if it, ok := exact[reqURL]; ok {
				matched[reqURL] = it
				if i < len(items) && strings.TrimRight(strings.TrimSpace(items[i].URL), "/") == strings.TrimRight(reqURL, "/") {
					usedPos[i] = true
				}
				continue
			}
			if it, ok := exact[strings.TrimRight(reqURL, "/")]; ok {
				matched[reqURL] = it
				continue
			}
			if i < len(items) && !usedPos[i] && len(items) == len(chunk) {
				matched[reqURL] = items[i]
				usedPos[i] = true
			}
		}
		for _, reqURL := range chunk {
			it, ok := matched[reqURL]
			if !ok {
				errs[reqURL] = errors.New("keenable fetch returned no result for URL")
				continue
			}
			doc, derr := f.itemToDocument(ctx, reqURL, it)
			if derr != nil {
				errs[reqURL] = derr
				continue
			}
			docs[reqURL] = doc
		}
	}
	return docs, errs
}
