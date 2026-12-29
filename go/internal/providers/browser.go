package providers

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"path/filepath"
	"strings"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
	"omnisearch/internal/fetchers"
	"omnisearch/internal/network"
	"omnisearch/internal/rustcore"
)

func httpNewRequest(ctx context.Context, method, rawURL string, headers map[string]string) (*http.Request, error) {
	req, err := http.NewRequestWithContext(ctx, method, rawURL, nil)
	if err != nil {
		return nil, err
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	return req, nil
}

type BrowserDeps struct {
	Rust          *rustcore.Client
	Sidecar       *fetchers.StealthSidecarClient
	Ego           *fetchers.EgoBrowserFetcher
	SafeHTTP      *fetchers.SafeHTTPFetcher
	Proxy         *network.StickyProxyManager
	ProfileRoot   string
	EgoFallback   bool
	IndexFallback ProviderAdapter
}

type BrowserAdapter struct {
	sourceID     string
	adapterID    string
	category     domain.SourceCategory
	resultType   string
	capabilities []string
	minInterval  time.Duration
	deps         BrowserDeps
}

func NewBrowserAdapter(sourceID, adapterID string, cat domain.SourceCategory, rtype string, caps []string, minInterval time.Duration, deps BrowserDeps) *BrowserAdapter {
	return &BrowserAdapter{
		sourceID:     sourceID,
		adapterID:    adapterID,
		category:     cat,
		resultType:   rtype,
		capabilities: caps,
		minInterval:  minInterval,
		deps:         deps,
	}
}

func (a *BrowserAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter(a.sourceID, a.adapterID, a.category, domain.ChannelBrowser, "sidecar+ego+rustcore", a.capabilities, false, true, a.sourceID == "google" || a.sourceID == "duckduckgo" || a.sourceID == "brave", 1, domain.ReliabilityBrowserBestEffort)
}
func (a *BrowserAdapter) Configured() bool {
	return a.deps.Sidecar.Configured() || a.deps.Ego.Available() || a.sourceID == "duckduckgo" || a.sourceID == "google_patents" || a.deps.IndexFallback != nil
}
func (a *BrowserAdapter) MinInterval() time.Duration       { return a.minInterval }
func (a *BrowserAdapter) Healthcheck(context.Context) bool { return a.Configured() }

func (a *BrowserAdapter) profileDir() string {
	sum := sha256.Sum256([]byte(a.sourceID))
	return filepath.Join(a.deps.ProfileRoot, a.sourceID, hex.EncodeToString(sum[:8]))
}

func (a *BrowserAdapter) searchURLs(req domain.SearchRequest) []string {
	q := req.Query
	if req.Domain != "" {
		q += " site:" + req.Domain
	}
	enc := url.QueryEscape(q)
	lang := "en"
	if req.Language != "" {
		lang = strings.SplitN(req.Language, "-", 2)[0]
	}
	switch a.sourceID {
	case "google":
		suffix := fmt.Sprintf("/search?q=%s&hl=%s&num=10", enc, url.QueryEscape(lang))
		return []string{"https://www.google.co.jp" + suffix, "https://www.google.com" + suffix}
	case "duckduckgo":
		return []string{
			fmt.Sprintf("https://lite.duckduckgo.com/lite/?q=%s", enc),
			fmt.Sprintf("https://duckduckgo.com/?q=%s&ia=web", enc),
		}
	case "brave":
		return []string{fmt.Sprintf("https://search.brave.com/search?q=%s&source=web&lang=%s", enc, lang)}
	case "google_scholar":
		return []string{fmt.Sprintf("https://scholar.google.com/scholar?q=%s&hl=%s&num=20", enc, lang)}
	case "google_patents":
		return []string{
			fmt.Sprintf("https://patents.google.com/xhr/query?url=%s&exp=", url.QueryEscape("q="+req.Query)),
			fmt.Sprintf("https://patents.google.com/?q=(%s)&oq=%s", enc, enc),
		}
	case "reddit":
		return []string{
			fmt.Sprintf("https://html.duckduckgo.com/html/?q=%s", url.QueryEscape(req.Query+" site:reddit.com/comments")),
			fmt.Sprintf("https://www.reddit.com/search/?q=%s&sort=relevance", enc),
		}
	case "youtube":
		return []string{fmt.Sprintf("https://www.youtube.com/results?search_query=%s", enc)}
	case "x":
		return []string{
			fmt.Sprintf("https://duckduckgo.com/?q=%s&ia=web", url.QueryEscape(req.Query+" site:x.com")),
			fmt.Sprintf("https://x.com/search?q=%s&src=typed_query&f=live", enc),
		}
	default:
		return []string{fmt.Sprintf("https://lite.duckduckgo.com/lite/?q=%s", enc)}
	}
}

func (a *BrowserAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	urls := a.searchURLs(req)
	proxyURL := ""
	if a.deps.Proxy != nil {
		var err error
		proxyURL, err = a.deps.Proxy.EnsureStarted(ctx)
		if err != nil {
			return nil, NewProviderError("PROXY_UNAVAILABLE", err.Error(), true)
		}
	}
	var lastErr error
	var failedAttempts []string

	tryFetch := func(engine, target string, mode fetchers.FetchMode) ([]domain.SearchResult, error) {
		var doc fetchers.FetchedDocument
		var err error
		freq := fetchers.FetchRequest{
			URL:               target,
			Mode:              mode,
			TimeoutMS:         12000,
			MaxBytes:          10 * 1024 * 1024,
			ChromeUserDataDir: a.profileDir(),
			ProxyURL:          proxyURL,
			DisableResources:  true,
			Headless:          true,
		}
		if a.sourceID == "google" {
			// Wait for search content, not the full page and unrelated resources.
			freq.WaitSelector = googleReadySelector
			freq.WaitAfterLoadMS = 300
			freq.TimeoutMS = 14000
			freq.CDPNewContext = true
			freq.AllowWebGL = true
			freq.BlockAds = true
		}
		if deadline, ok := ctx.Deadline(); ok {
			remaining := time.Until(deadline).Milliseconds() - 250
			if remaining < 1000 {
				return nil, context.DeadlineExceeded
			}
			freq.TimeoutMS = min(freq.TimeoutMS, int(remaining))
		}
		switch engine {
		case "safe_http":
			doc, err = a.deps.SafeHTTP.Fetch(ctx, freq)
		case "ego_browser":
			if !a.deps.Ego.Available() {
				return nil, fmt.Errorf("ego-browser unavailable")
			}
			freq.Mode = fetchers.ModeEgoBrowser
			doc, err = a.deps.Ego.Fetch(ctx, freq)
		case "scrapling_chrome", "patchright_chrome", "camoufox":
			if !a.deps.Sidecar.Configured() {
				return nil, fmt.Errorf("stealth sidecar not configured")
			}
			doc, err = a.deps.Sidecar.Fetch(ctx, engine, freq)
		default:
			return nil, fmt.Errorf("unknown backend %s", engine)
		}
		if err != nil {
			return nil, err
		}
		if a.sourceID == "google" {
			if failure := googleAccessFailure(doc); failure != nil {
				return nil, failure
			}
		}
		body := doc.RawHTML
		if body == "" {
			body = doc.Markdown
		}
		if a.deps.Rust == nil {
			return nil, fmt.Errorf("rustcore unavailable for SERP parse")
		}
		parsed, err := a.deps.Rust.ParseSERP(ctx, a.sourceID, body)
		if err != nil {
			return nil, err
		}
		if len(parsed) == 0 {
			return nil, fmt.Errorf("no results parsed from %s (%s)", engine, target)
		}
		if a.sourceID == "google" {
			resolveGoogleLinks(ctx, parsed, req.MaxResults, doc.FinalURL, proxyURL, a.deps.Rust)
		}
		out := make([]domain.SearchResult, 0, len(parsed))
		for _, rec := range parsed {
			targetURL := rec.URL
			if !strings.HasPrefix(targetURL, "http://") && !strings.HasPrefix(targetURL, "https://") {
				continue
			}
			ext := map[string]string{}
			if rec.ExternalIDName != "" && rec.ExternalID != "" {
				ext[rec.ExternalIDName] = rec.ExternalID
			}
			rp := map[string]any{
				"browser_engine":  engine,
				"fallback_used":   len(failedAttempts) > 0,
				"failed_attempts": failedAttempts,
			}
			out = append(out, domain.SearchResult{
				ID: uuid.NewString(), SourceID: a.sourceID, AdapterID: a.adapterID, Channel: domain.ChannelBrowser,
				ResultType: a.resultType, Title: rec.Title, URL: targetURL, Snippet: strPtr(rec.Snippet),
				RetrievedAt: nowUTC(), Authors: []string{}, ExternalIdentifiers: ext, RawPayload: rp,
			})
			if len(out) >= req.MaxResults {
				break
			}
		}
		if len(out) == 0 {
			return nil, fmt.Errorf("no valid http results after normalization")
		}
		return out, nil
	}

	type attempt struct {
		engine string
		target string
		mode   fetchers.FetchMode
	}
	plan := []attempt{}
	if a.sourceID == "duckduckgo" || a.sourceID == "google_patents" {
		if a.deps.Sidecar.Configured() {
			plan = append(plan, attempt{"scrapling_chrome", urls[0], fetchers.ModeHTTP})
		}
		plan = append(plan, attempt{"safe_http", urls[0], fetchers.ModeHTTP})
	}
	if a.sourceID == "google" && a.deps.Sidecar.Configured() {
		for _, target := range urls {
			plan = append(plan, attempt{"scrapling_chrome", target, fetchers.ModeChromeManaged})
		}
	} else {
		if a.deps.Sidecar.Configured() {
			plan = append(plan, attempt{"scrapling_chrome", urls[len(urls)-1], fetchers.ModeChromeManaged})
			plan = append(plan, attempt{"patchright_chrome", urls[len(urls)-1], fetchers.ModeChromeManaged})
		}
		if a.deps.EgoFallback && a.deps.Ego.Available() {
			plan = append(plan, attempt{"ego_browser", urls[len(urls)-1], fetchers.ModeEgoBrowser})
		}
		if a.deps.Sidecar.Configured() {
			plan = append(plan, attempt{"camoufox", urls[len(urls)-1], fetchers.ModeChromeManaged})
		}
	}

	for idx, at := range plan {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		res, err := tryFetch(at.engine, at.target, at.mode)
		if err == nil {
			return res, nil
		}
		if failure, ok := err.(*ProviderError); a.sourceID == "google" && ok {
			// Never retry another route or region on an explicit access gate.
			return nil, failure
		}
		lastErr = err
		failedAttempts = append(failedAttempts, fmt.Sprintf("%s: %s", at.engine, err.Error()))
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if idx+1 < len(plan) && proxyURL != "" && a.deps.Proxy != nil && (at.engine == "scrapling_chrome" || at.engine == "patchright_chrome") {
			_ = a.deps.Proxy.Rotate(ctx, a.deps.Proxy.CurrentRoute())
		}
	}

	if a.deps.IndexFallback != nil {
		items, ferr := a.deps.IndexFallback.Search(ctx, req)
		if ferr == nil && len(items) > 0 {
			out := make([]domain.SearchResult, 0, len(items))
			for _, it := range items {
				it.SourceID = a.sourceID
				it.AdapterID = a.sourceID + "_live_index"
				if it.RawPayload == nil {
					it.RawPayload = map[string]any{}
				}
				it.RawPayload["fallback_used"] = true
				it.RawPayload["fallback_path"] = "live_academic_index"
				out = append(out, it)
			}
			return out, nil
		}
	}

	if lastErr == nil {
		return nil, NewProviderError("BACKEND_UNAVAILABLE", "no browser backend available", true)
	}
	if a.sourceID == "google" && errors.Is(lastErr, fetchers.ErrSidecarTimeout) {
		return nil, NewProviderError("TIMEOUT", "Google browser fetch timed out", true)
	}
	return nil, NewProviderError("BROWSER_ERROR", lastErr.Error(), true)
}
