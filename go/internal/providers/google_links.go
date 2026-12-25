package providers

import (
	"context"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"omnisearch/internal/rustcore"
	"omnisearch/internal/security"
)

type redirectParser interface {
	ExtractGoogleRedirect(context.Context, string, string, bool) (rustcore.GoogleRedirectResult, error)
}

// Only fetch known Google redirect endpoints. External targets are returned
// as search results and never fetched by this resolver.
func googleHost(host string) bool {
	switch strings.ToLower(host) {
	case "www.google.com", "www.google.com.hk", "www.google.co.jp", "google.com", "google.com.hk", "google.co.jp":
		return true
	}
	return false
}

func googleLink(ctx context.Context, c *http.Client, parser redirectParser, base, href string) string {
	u, err := url.Parse(base)
	if err != nil || !googleHost(u.Hostname()) || !strings.HasPrefix(href, "/goto?") {
		return ""
	}
	u, err = u.Parse(href)
	if err != nil {
		return ""
	}
	for hop := 0; hop < 4; hop++ {
		if u.Scheme != "https" || u.Port() != "" || u.User != nil || !googleHost(u.Hostname()) || (u.Path != "/goto" && u.Path != "/url") {
			return ""
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
		if err != nil {
			return ""
		}
		resp, err := c.Do(req)
		if err != nil {
			return ""
		}
		var next string
		var delay time.Duration
		switch resp.StatusCode {
		case 301, 302, 303, 307, 308:
			next = resp.Header.Get("Location")
		case 200:
			body, readErr := io.ReadAll(io.LimitReader(resp.Body, 512*1024))
			if readErr == nil {
				step, parseErr := parser.ExtractGoogleRedirect(ctx, string(body), u.String(), true)
				if parseErr == nil && step.URL != nil {
					next = *step.URL
					delay = time.Duration(step.DelaySeconds * float64(time.Second))
				}
			}
		}
		resp.Body.Close()
		if next == "" {
			return ""
		}
		dest, err := u.Parse(next)
		if err != nil || dest.User != nil || dest.Hostname() == "" || (dest.Scheme != "http" && dest.Scheme != "https") {
			return ""
		}
		if !googleHost(dest.Hostname()) {
			if strings.EqualFold(dest.Hostname(), "support.google.com") && strings.HasPrefix(dest.Path, "/websearch/") {
				return ""
			}
			return dest.String()
		}
		if dest.String() == u.String() {
			return ""
		}
		u = dest
		if delay > 0 {
			select {
			case <-ctx.Done():
				return ""
			case <-time.After(delay):
			}
		}
	}
	return ""
}

func resolveGoogleLinks(ctx context.Context, items []rustcore.SERPRecord, limit int, base, proxy string, parser redirectParser) {
	items = items[:min(len(items), max(1, limit))]
	pending := false
	for _, item := range items {
		if strings.HasPrefix(item.URL, "/goto?") {
			pending = true
			break
		}
	}
	if !pending {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	// Resolve the shared Google host once before starting the short per-link
	// deadlines. A cold proxy DNS cache should not fan out one query per link.
	if proxy == "" {
		u, err := url.Parse(base)
		if err != nil || !googleHost(u.Hostname()) || security.ValidatePublicURL(ctx, base) != nil {
			return
		}
	}
	transport := &http.Transport{DialContext: security.DialPublic, ForceAttemptHTTP2: true}
	if proxy != "" {
		p, err := url.Parse(proxy)
		if err != nil || p.Hostname() != "127.0.0.1" || p.Scheme != "http" {
			return
		}
		transport.Proxy = http.ProxyURL(p)
		transport.DialContext = nil
	}
	defer transport.CloseIdleConnections()
	client := &http.Client{Timeout: 3 * time.Second, Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	sem := make(chan struct{}, 6)
	var wg sync.WaitGroup
	for i := range items {
		if !strings.HasPrefix(items[i].URL, "/goto?") {
			continue
		}
		select {
		case sem <- struct{}{}:
		case <-ctx.Done():
			wg.Wait()
			return
		}
		wg.Go(func() {
			defer func() { <-sem }()
			child, stop := context.WithTimeout(ctx, 6*time.Second)
			defer stop()
			items[i].URL = googleLink(child, client, parser, base, items[i].URL)
		})
	}
	wg.Wait()
}
