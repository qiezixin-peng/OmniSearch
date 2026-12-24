package services

import (
	"context"
	"net/url"
	"sort"
	"strings"

	"omnisearch/internal/fetchers"
	"omnisearch/internal/rustcore"
	"omnisearch/internal/security"
)

type SiteMapRequest struct {
	SeedURL           string `json:"seed_url"`
	Search            string `json:"search,omitempty"`
	MaxURLs           int    `json:"max_urls,omitempty"`
	IncludeSubdomains bool   `json:"include_subdomains,omitempty"`
	UseSitemap        *bool  `json:"use_sitemap,omitempty"`
	UsePageLinks      *bool  `json:"use_page_links,omitempty"`
	RespectRobotsTxt  *bool  `json:"respect_robots_txt,omitempty"`
}

type SiteMapReport struct {
	SeedURL         string           `json:"seed_url"`
	TotalDiscovered int              `json:"total_discovered"`
	URLs            []string         `json:"urls"`
	Sources         map[string]int   `json:"sources"`
	Errors          []string         `json:"errors"`
	Ranked          []map[string]any `json:"ranked,omitempty"`
}

type SiteMapper struct {
	safeHTTP  *fetchers.SafeHTTPFetcher
	firecrawl *fetchers.FirecrawlFetcher
	rust      *rustcore.Client
}

func NewSiteMapper(safeHTTP *fetchers.SafeHTTPFetcher, firecrawl *fetchers.FirecrawlFetcher, rust *rustcore.Client) *SiteMapper {
	return &SiteMapper{safeHTTP: safeHTTP, firecrawl: firecrawl, rust: rust}
}

func (m *SiteMapper) Map(ctx context.Context, req SiteMapRequest) (SiteMapReport, error) {
	if err := security.ValidatePublicURL(ctx, req.SeedURL); err != nil {
		return SiteMapReport{}, err
	}
	if req.RespectRobotsTxt == nil || *req.RespectRobotsTxt {
		if err := checkRobots(ctx, m.safeHTTP, req.SeedURL); err != nil {
			return SiteMapReport{}, err
		}
	}
	maxURLs := req.MaxURLs
	if maxURLs <= 0 {
		maxURLs = 200
	}
	useSitemap := req.UseSitemap == nil || *req.UseSitemap
	useLinks := req.UsePageLinks == nil || *req.UsePageLinks

	seed, _ := url.Parse(req.SeedURL)
	origin := seed.Scheme + "://" + seed.Host
	hostLower := strings.ToLower(seed.Hostname())

	seen := map[string]bool{}
	sources := map[string]int{}
	errs := []string{}
	addURL := func(raw, src string) {
		u, err := url.Parse(raw)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") {
			return
		}
		h := strings.ToLower(u.Hostname())
		if req.IncludeSubdomains {
			if h != hostLower && !strings.HasSuffix(h, "."+hostLower) {
				return
			}
		} else if h != hostLower {
			return
		}
		u.Fragment = ""
		norm := u.String()
		if !seen[norm] {
			seen[norm] = true
			sources[src]++
		}
	}
	addURL(req.SeedURL, "seed")

	if useSitemap && m.rust != nil {
		queue := []string{origin + "/sitemap.xml"}
		if rb, err := m.safeHTTP.Fetch(ctx, fetchers.FetchRequest{URL: origin + "/robots.txt", Mode: fetchers.ModeHTTP, TimeoutMS: 6000, MaxBytes: 1024 * 1024}); err == nil && rb.StatusCode == 200 {
			for _, line := range strings.Split(rb.RawHTML, "\n") {
				if strings.HasPrefix(strings.ToLower(strings.TrimSpace(line)), "sitemap:") {
					sm := strings.TrimSpace(strings.TrimSpace(line)[len("sitemap:"):])
					if strings.HasPrefix(sm, "http") {
						queue = append(queue, sm)
					}
				}
			}
		}
		visitedSM := map[string]bool{}
		for len(queue) > 0 && len(visitedSM) < 8 && len(seen) < maxURLs*2 {
			smURL := queue[0]
			queue = queue[1:]
			if visitedSM[smURL] {
				continue
			}
			visitedSM[smURL] = true
			if security.ValidatePublicURL(ctx, smURL) != nil {
				continue
			}
			doc, err := m.safeHTTP.Fetch(ctx, fetchers.FetchRequest{URL: smURL, Mode: fetchers.ModeHTTP, TimeoutMS: 8000, MaxBytes: 5 * 1024 * 1024})
			if err != nil || doc.StatusCode >= 400 {
				continue
			}
			parsed, perr := m.rust.ParseSitemap(ctx, doc.RawHTML, smURL)
			if perr != nil {
				errs = append(errs, smURL+": "+perr.Error())
				continue
			}
			for _, child := range parsed.Sitemaps {
				if !visitedSM[child] {
					queue = append(queue, child)
				}
			}
			for _, u := range parsed.URLs {
				addURL(u.URL, "sitemap")
			}
		}
	}

	if useLinks && m.rust != nil {
		if doc, err := m.safeHTTP.Fetch(ctx, fetchers.FetchRequest{URL: req.SeedURL, Mode: fetchers.ModeHTTP, TimeoutMS: 10000, MaxBytes: 5 * 1024 * 1024}); err == nil && doc.StatusCode < 400 {
			if links, lerr := m.rust.ExtractLinks(ctx, doc.RawHTML, doc.FinalURL, maxURLs*2); lerr == nil {
				for _, l := range links {
					addURL(l, "page_links")
				}
			}
		} else if err != nil {
			errs = append(errs, "page_links: "+err.Error())
		}
	}

	if len(seen) <= 1 && m.firecrawl.Configured() {
		if fcLinks, err := m.firecrawl.Map(ctx, req.SeedURL, req.Search, maxURLs); err == nil {
			for _, l := range fcLinks {
				addURL(l, "firecrawl")
			}
		}
	}

	all := make([]string, 0, len(seen))
	for u := range seen {
		all = append(all, u)
	}
	if req.Search != "" {
		terms := strings.Fields(strings.ToLower(req.Search))
		scoreOf := func(u string) int {
			lu := strings.ToLower(u)
			sc := 0
			for _, t := range terms {
				if strings.Contains(lu, t) {
					sc += 10
				}
			}
			return sc
		}
		sort.Slice(all, func(i, j int) bool {
			si, sj := scoreOf(all[i]), scoreOf(all[j])
			if si != sj {
				return si > sj
			}
			return all[i] < all[j]
		})
	} else {
		sort.Strings(all)
	}
	total := len(all)
	if len(all) > maxURLs {
		all = all[:maxURLs]
	}
	return SiteMapReport{
		SeedURL:         req.SeedURL,
		TotalDiscovered: total,
		URLs:            all,
		Sources:         sources,
		Errors:          errs,
	}, nil
}
