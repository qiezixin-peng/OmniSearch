package fetchers

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

type FirecrawlFetcher struct {
	BaseURL string
	APIKey  string
	Timeout time.Duration
}

func NewFirecrawlFetcher(baseURL, apiKey string, timeoutSeconds float64) *FirecrawlFetcher {
	baseURL = strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if baseURL == "" && strings.TrimSpace(apiKey) != "" {
		baseURL = "https://api.firecrawl.dev"
	}
	t := time.Duration(timeoutSeconds * float64(time.Second))
	if t <= 0 {
		t = 30 * time.Second
	}
	return &FirecrawlFetcher{
		BaseURL: baseURL,
		APIKey:  strings.TrimSpace(apiKey),
		Timeout: t,
	}
}

func (f *FirecrawlFetcher) Configured() bool {
	return f != nil && f.BaseURL != ""
}

func (f *FirecrawlFetcher) TargetKind() string {
	if !f.Configured() {
		return ""
	}
	if strings.Contains(f.BaseURL, "api.firecrawl.dev") {
		return "cloud"
	}
	return "self_hosted"
}

func (f *FirecrawlFetcher) Fetch(ctx context.Context, req FetchRequest) (FetchedDocument, error) {
	if !f.Configured() {
		return FetchedDocument{}, errors.New("firecrawl is not configured")
	}
	timeout := f.Timeout
	if req.TimeoutMS > 0 {
		t := time.Duration(req.TimeoutMS) * time.Millisecond
		if t < timeout {
			timeout = t
		}
	}
	payload := map[string]any{
		"url":             req.URL,
		"formats":         []string{"markdown", "html", "links"},
		"onlyMainContent": req.MainContentOnly,
	}
	bodyBytes, _ := json.Marshal(payload)
	hReq, err := http.NewRequestWithContext(ctx, http.MethodPost, f.BaseURL+"/v2/scrape", bytes.NewReader(bodyBytes))
	if err != nil {
		return FetchedDocument{}, err
	}
	hReq.Header.Set("Content-Type", "application/json")
	if f.APIKey != "" {
		hReq.Header.Set("Authorization", "Bearer "+f.APIKey)
	}
	client := &http.Client{Timeout: timeout}
	resp, err := client.Do(hReq)
	if err != nil {
		return FetchedDocument{}, err
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 16*1024*1024))
	if resp.StatusCode >= 400 {
		return FetchedDocument{}, fmt.Errorf("firecrawl HTTP %d: %s", resp.StatusCode, string(raw))
	}
	var parsed struct {
		Data struct {
			Markdown string   `json:"markdown"`
			HTML     string   `json:"html"`
			Links    []string `json:"links"`
			Metadata struct {
				Title      string `json:"title"`
				SourceURL  string `json:"sourceURL"`
				StatusCode int    `json:"statusCode"`
			} `json:"metadata"`
		} `json:"data"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return FetchedDocument{}, err
	}
	finalURL := parsed.Data.Metadata.SourceURL
	if finalURL == "" {
		finalURL = req.URL
	}
	sc := parsed.Data.Metadata.StatusCode
	if sc == 0 {
		sc = 200
	}
	return FetchedDocument{
		URL:         req.URL,
		FinalURL:    finalURL,
		Mode:        ModeFirecrawl,
		StatusCode:  sc,
		ContentType: "text/html",
		Markdown:    parsed.Data.Markdown,
		RawHTML:     parsed.Data.HTML,
		FetchedAt:   time.Now().UTC(),
		Metadata: map[string]any{
			"engine": "firecrawl",
			"title":  parsed.Data.Metadata.Title,
			"links":  parsed.Data.Links,
		},
	}, nil
}

func (f *FirecrawlFetcher) Map(ctx context.Context, seedURL, search string, limit int) ([]string, error) {
	if !f.Configured() {
		return nil, errors.New("firecrawl is not configured")
	}
	payload := map[string]any{"url": seedURL, "limit": limit}
	if search != "" {
		payload["search"] = search
	}
	rawBody, _ := json.Marshal(payload)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, f.BaseURL+"/v2/map", bytes.NewReader(rawBody))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	if f.APIKey != "" {
		req.Header.Set("Authorization", "Bearer "+f.APIKey)
	}
	client := &http.Client{Timeout: f.Timeout}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return nil, fmt.Errorf("firecrawl map HTTP %d", resp.StatusCode)
	}
	var parsed struct {
		Links []json.RawMessage `json:"links"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&parsed); err != nil {
		return nil, err
	}
	out := make([]string, 0, len(parsed.Links))
	for _, entry := range parsed.Links {
		var s string
		if json.Unmarshal(entry, &s) == nil && s != "" {
			out = append(out, s)
			continue
		}
		var obj struct {
			URL string `json:"url"`
		}
		if json.Unmarshal(entry, &obj) == nil && obj.URL != "" {
			out = append(out, obj.URL)
		}
	}
	return out, nil
}
