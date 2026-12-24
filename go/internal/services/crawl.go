package services

import (
	"context"
	"net/url"
	"strings"
	"sync"

	"omnisearch/internal/security"
	"omnisearch/internal/storage"
)

type CrawlRequest struct {
	SeedURL            string   `json:"seed_url"`
	MaxPages           int      `json:"max_pages,omitempty"`
	MaxDepth           int      `json:"max_depth,omitempty"`
	Concurrency        int      `json:"concurrency,omitempty"`
	SameHost           *bool    `json:"same_host,omitempty"`
	AllowedDomains     []string `json:"allowed_domains,omitempty"`
	UseBrowserFallback *bool    `json:"use_browser_fallback,omitempty"`
	SolveCloudflare    *bool    `json:"solve_cloudflare,omitempty"`
}

type CrawlReport struct {
	SeedURL       string           `json:"seed_url"`
	PagesFetched  int              `json:"pages_fetched"`
	PagesFailed   int              `json:"pages_failed"`
	DocumentIDs   []string         `json:"document_ids"`
	VisitedURLs   []string         `json:"visited_urls"`
	Failures      []map[string]any `json:"failures"`
}

type SiteCrawler struct {
	acq  *DocumentAcquisitionService
	docs *storage.DocumentRepository
}

func NewSiteCrawler(acq *DocumentAcquisitionService, docs *storage.DocumentRepository) *SiteCrawler {
	return &SiteCrawler{acq: acq, docs: docs}
}

func (c *SiteCrawler) Crawl(ctx context.Context, req CrawlRequest) (CrawlReport, error) {
	if err := security.ValidatePublicURL(ctx, req.SeedURL); err != nil {
		return CrawlReport{}, err
	}
	maxPages := req.MaxPages
	if maxPages <= 0 {
		maxPages = 20
	}
	maxDepth := req.MaxDepth
	if maxDepth < 0 {
		maxDepth = 2
	}
	conc := req.Concurrency
	if conc <= 0 {
		conc = 4
	}
	sameHost := req.SameHost == nil || *req.SameHost
	seedParsed, _ := url.Parse(req.SeedURL)
	seedHost := strings.ToLower(seedParsed.Hostname())

	isAllowed := func(raw string) bool {
		u, err := url.Parse(raw)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") {
			return false
		}
		h := strings.ToLower(u.Hostname())
		if len(req.AllowedDomains) > 0 {
			for _, d := range req.AllowedDomains {
				ld := strings.ToLower(strings.TrimPrefix(d, "."))
				if h == ld || strings.HasSuffix(h, "."+ld) {
					return true
				}
			}
			return false
		}
		if sameHost {
			return h == seedHost
		}
		return true
	}

	type item struct {
		url   string
		depth int
	}
	visited := map[string]bool{req.SeedURL: true}
	frontier := []item{{url: req.SeedURL, depth: 0}}
	report := CrawlReport{
		SeedURL:     req.SeedURL,
		DocumentIDs: []string{},
		VisitedURLs: []string{},
		Failures:    []map[string]any{},
	}

	for len(frontier) > 0 && report.PagesFetched < maxPages {
		batchSize := conc
		remaining := maxPages - report.PagesFetched
		if batchSize > remaining {
			batchSize = remaining
		}
		if batchSize > len(frontier) {
			batchSize = len(frontier)
		}
		batch := frontier[:batchSize]
		frontier = frontier[batchSize:]

		var mu sync.Mutex
		var wg sync.WaitGroup
		for _, it := range batch {
			wg.Add(1)
			go func(cur item) {
				defer wg.Done()
				doc, err := c.acq.Fetch(ctx, AcquisitionRequest{
					URL:                cur.url,
					UseBrowserFallback: req.UseBrowserFallback,
					SolveCloudflare:    req.SolveCloudflare,
				})
				if err != nil {
					mu.Lock()
					report.PagesFailed++
					report.Failures = append(report.Failures, map[string]any{"url": cur.url, "error": err.Error()})
					mu.Unlock()
					return
				}
				stored, serr := c.docs.Store(ctx, doc, "", "")
				mu.Lock()
				report.PagesFetched++
				report.VisitedURLs = append(report.VisitedURLs, cur.url)
				if serr == nil {
					report.DocumentIDs = append(report.DocumentIDs, stored.DocumentID)
				}
				if cur.depth < maxDepth {
					if links, ok := doc.Metadata["links"].([]string); ok {
						for _, next := range links {
							if !visited[next] && isAllowed(next) {
								visited[next] = true
								frontier = append(frontier, item{url: next, depth: cur.depth + 1})
							}
						}
					}
				}
				mu.Unlock()
			}(it)
		}
		wg.Wait()
	}
	return report, nil
}
