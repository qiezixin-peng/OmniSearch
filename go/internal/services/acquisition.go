package services

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"path/filepath"
	"strings"
	"sync"

	"omnisearch/internal/domain"
	"omnisearch/internal/fetchers"
	"omnisearch/internal/jobobject"
	"omnisearch/internal/providers"
	"omnisearch/internal/rustcore"
	"omnisearch/internal/security"
)

type AcquisitionRequest struct {
	URL                  string `json:"url"`
	MaxBytes             int    `json:"max_bytes,omitempty"`
	MinContentChars      int    `json:"min_content_chars,omitempty"`
	UseBrowserFallback   *bool  `json:"use_browser_fallback,omitempty"`
	UseKeenableFallback  *bool  `json:"use_keenable_fallback,omitempty"`
	SolveCloudflare      *bool  `json:"solve_cloudflare,omitempty"`
	RespectRobotsTxt     bool   `json:"respect_robots_txt,omitempty"`
}

func (r AcquisitionRequest) BoolBrowser() bool {
	return r.UseBrowserFallback == nil || *r.UseBrowserFallback
}
func (r AcquisitionRequest) BoolKeenable() bool {
	return r.UseKeenableFallback == nil || *r.UseKeenableFallback
}
func (r AcquisitionRequest) BoolSolveCF() bool {
	return r.SolveCloudflare == nil || *r.SolveCloudflare
}

type DocumentAcquisitionService struct {
	safeHTTP        *fetchers.SafeHTTPFetcher
	sidecar         *fetchers.StealthSidecarClient
	ego             *fetchers.EgoBrowserFetcher
	keenable        *fetchers.KeenableFetcher
	rust            *rustcore.Client
	profileRoot     string
	egoFallback     bool
	agentReachBin   string
	agentReachJob   *jobobject.Job
}

func NewDocumentAcquisitionService(
	safeHTTP *fetchers.SafeHTTPFetcher,
	sidecar *fetchers.StealthSidecarClient,
	ego *fetchers.EgoBrowserFetcher,
	rust *rustcore.Client,
	profileRoot string,
	egoFallback bool,
) *DocumentAcquisitionService {
	return &DocumentAcquisitionService{
		safeHTTP:    safeHTTP,
		sidecar:     sidecar,
		ego:         ego,
		rust:        rust,
		profileRoot: profileRoot,
		egoFallback: egoFallback,
	}
}

func (s *DocumentAcquisitionService) SetKeenableFetcher(f *fetchers.KeenableFetcher) {
	s.keenable = f
}

func (s *DocumentAcquisitionService) SetAgentReach(executable string, job *jobobject.Job) {
	s.agentReachBin = executable
	s.agentReachJob = job
}

func isGarbageInterstitial(title, text, rawHTML, finalURL string) bool {
	snip := rawHTML
	if len(snip) > 30000 {
		snip = snip[:30000]
	}
	hay := strings.ToLower(title + "\n" + text + "\n" + snip)
	urlLower := strings.ToLower(finalURL)
	if len(text) < 600 {
		if strings.Contains(hay, "verify you are human") ||
			strings.Contains(hay, "checking your browser") ||
			strings.Contains(hay, "attention required! | cloudflare") {
			return true
		}
		if strings.Contains(hay, "just a moment") && (strings.Contains(hay, "cf-chl-") || strings.Contains(hay, "cf-turnstile") || strings.Contains(hay, "cloudflare")) {
			return true
		}
	}
	if len(text) < 250 {
		if strings.Contains(urlLower, "accounts.google.com/") && strings.Contains(urlLower, "signin") {
			return true
		}
		if strings.Contains(urlLower, "/login") && (strings.Contains(hay, "sign in") || strings.Contains(hay, "log in")) {
			return true
		}
	}
	return len(text) < 200 && strings.Contains(strings.ToLower(rawHTML), "window.$docsify")
}

func (s *DocumentAcquisitionService) Fetch(ctx context.Context, cmd AcquisitionRequest) (domain.AcquiredDocument, error) {
	if err := security.ValidatePublicURL(ctx, cmd.URL); err != nil {
		return domain.AcquiredDocument{}, err
	}
	if cmd.RespectRobotsTxt {
		if err := checkRobots(ctx, s.safeHTTP, cmd.URL); err != nil {
			return domain.AcquiredDocument{}, err
		}
	}
	if cmd.MaxBytes <= 0 {
		cmd.MaxBytes = 30 * 1024 * 1024
	}
	if cmd.MinContentChars <= 0 {
		cmd.MinContentChars = 100
	}
	attempts := []string{}

	// Wikipedia MediaWiki API fast path via Rust URL helpers.
	if s.rust != nil {
		if target, err := s.rust.ParseWikipediaURL(ctx, cmd.URL); err == nil && target != nil {
			if apiURL, err := s.rust.BuildWikipediaAPIURL(ctx, target.Lang, target.Title); err == nil {
				if security.ValidatePublicURL(ctx, apiURL) == nil {
					if fetched, ferr := s.safeHTTP.Fetch(ctx, fetchers.FetchRequest{URL: apiURL, Mode: fetchers.ModeHTTP, MaxBytes: cmd.MaxBytes, TimeoutMS: 12000}); ferr == nil && fetched.StatusCode == 200 {
						var payload map[string]any
						if json.Unmarshal([]byte(fetched.RawHTML), &payload) == nil {
							if wp, werr := s.rust.ParseWikipediaPayload(ctx, payload); werr == nil && len(wp.Markdown) >= cmd.MinContentChars {
								finalURL := cmd.URL
								if cu, ok := wp.Metadata["canonical_url"].(string); ok && cu != "" {
									finalURL = cu
								}
								ct := "text/markdown"
								return domain.AcquiredDocument{
									URL: cmd.URL, FinalURL: finalURL, ContentType: &ct,
									AcquisitionMode: "wikipedia_api", Text: wp.Markdown, Pages: []string{}, Metadata: wp.Metadata,
								}, nil
							}
						}
					}
				}
			}
		}
	}

	// Agent-Reach vertical host fast path (Bilibili / V2EX / Xiaohongshu / Xueqiu).
	if s.agentReachBin != "" && providers.IsActiveAgentReachURL(cmd.URL, "") {
		item, backend, err := providers.AgentReachReadURL(ctx, s.agentReachBin, cmd.URL, 0, s.agentReachJob)
		if err != nil {
			attempts = append(attempts, fmt.Sprintf("agent_reach: %v", err))
		} else {
			text := strings.TrimSpace(item.Text)
			if len([]rune(text)) >= cmd.MinContentChars {
				finalURL := strings.TrimSpace(item.URL)
				if finalURL == "" {
					finalURL = cmd.URL
				}
				if security.ValidatePublicURL(ctx, finalURL) == nil {
					ct := "text/markdown"
					return domain.AcquiredDocument{
						URL:             cmd.URL,
						FinalURL:        finalURL,
						ContentType:     &ct,
						AcquisitionMode: "agent_reach",
						Text:            text,
						Pages:           []string{},
						Metadata: map[string]any{
							"engine":              "agent_reach",
							"agent_reach_backend": backend,
							"title":               item.Title,
							"author":              item.Author,
							"published_at":        item.PublishedAt,
							"attempts":            attempts,
						},
					}, nil
				}
			} else {
				attempts = append(attempts, fmt.Sprintf("agent_reach: extracted content too short (%d)", len([]rune(text))))
			}
		}
	}

	type step struct {
		label   string
		backend string
		mode    fetchers.FetchMode
		timeout int
	}
	chain := []step{{label: "http", backend: "safe_http", mode: fetchers.ModeHTTP, timeout: 12000}}
	if cmd.BoolKeenable() && s.keenable.Configured() && !isBinaryDocURL(cmd.URL) {
		chain = append(chain, step{label: "keenable", backend: "keenable", mode: fetchers.ModeKeenable, timeout: 15000})
	}
	if cmd.BoolBrowser() {
		if s.sidecar.Configured() {
			chain = append(chain,
				step{label: "patchright_chrome", backend: "patchright_chrome", mode: fetchers.ModeChromeManaged, timeout: 15000},
				step{label: "scrapling_chrome", backend: "scrapling_chrome", mode: fetchers.ModeChromeManaged, timeout: 15000},
				step{label: "camoufox", backend: "camoufox", mode: fetchers.ModeChromeManaged, timeout: 15000},
			)
		}
		if s.egoFallback && s.ego.Available() {
			chain = append(chain, step{label: "ego_browser", backend: "ego_browser", mode: fetchers.ModeEgoBrowser, timeout: 15000})
		}
	}

	for _, st := range chain {
		doc, terminal, attemptMsg := s.executeFetchStep(ctx, cmd, st.label, st.backend, st.mode, st.timeout, attempts)
		if attemptMsg != "" {
			attempts = append(attempts, attemptMsg)
		}
		if terminal != nil {
			return domain.AcquiredDocument{}, terminal
		}
		if doc != nil {
			return *doc, nil
		}
	}
	return domain.AcquiredDocument{}, errors.New("all acquisition modes failed; " + strings.Join(attempts, " | "))
}

type fetchStep struct {
	label   string
	backend string
	mode    fetchers.FetchMode
	timeout int
}

func (s *DocumentAcquisitionService) browserSteps(cmd AcquisitionRequest) []fetchStep {
	if !cmd.BoolBrowser() {
		return nil
	}
	var out []fetchStep
	if s.sidecar.Configured() {
		out = append(out,
			fetchStep{label: "patchright_chrome", backend: "patchright_chrome", mode: fetchers.ModeChromeManaged, timeout: 15000},
			fetchStep{label: "scrapling_chrome", backend: "scrapling_chrome", mode: fetchers.ModeChromeManaged, timeout: 15000},
			fetchStep{label: "camoufox", backend: "camoufox", mode: fetchers.ModeChromeManaged, timeout: 15000},
		)
	}
	if s.egoFallback && s.ego.Available() {
		out = append(out, fetchStep{label: "ego_browser", backend: "ego_browser", mode: fetchers.ModeEgoBrowser, timeout: 15000})
	}
	return out
}

func (s *DocumentAcquisitionService) processFetched(ctx context.Context, cmd AcquisitionRequest, label string, mode fetchers.FetchMode, fetched fetchers.FetchedDocument, attempts []string) (*domain.AcquiredDocument, error, string) {
	if err := security.ValidatePublicURL(ctx, fetched.FinalURL); err != nil {
		return nil, err, ""
	}
	if fetched.StatusCode == 404 || fetched.StatusCode == 410 {
		return nil, fmt.Errorf("HTTP status %d", fetched.StatusCode), ""
	}
	if fetched.StatusCode >= 400 {
		return nil, nil, fmt.Sprintf("%s: HTTP %d", label, fetched.StatusCode)
	}
	if len(fetched.RawBytes) > 0 && s.rust != nil {
		lowerCT := strings.ToLower(fetched.ContentType)
		if strings.Contains(lowerCT, "pdf") || (len(fetched.RawBytes) >= 4 && string(fetched.RawBytes[:4]) == "%PDF") {
			pdfRes, perr := s.rust.ExtractPDF(ctx, fetched.RawBytes)
			if perr != nil {
				return nil, nil, fmt.Sprintf("%s: pdf extract: %v", label, perr)
			}
			meta := pdfRes.Metadata
			if meta == nil {
				meta = map[string]any{}
			}
			meta["attempts"] = attempts
			doc := domain.AcquiredDocument{
				URL: cmd.URL, FinalURL: fetched.FinalURL, ContentType: domain.StrPtr(fetched.ContentType),
				AcquisitionMode: label + "_pdf", Text: pdfRes.Text, Pages: pdfRes.Pages, Metadata: meta,
			}
			return &doc, nil, ""
		}
		if officeFmt, oerr := s.rust.DetectOfficeFormat(ctx, fetched.RawBytes); oerr == nil && officeFmt != "" {
			offRes, xerr := s.rust.ExtractOffice(ctx, fetched.RawBytes, officeFmt)
			if xerr != nil {
				return nil, xerr, ""
			}
			meta := offRes.Metadata
			if meta == nil {
				meta = map[string]any{}
			}
			meta["attempts"] = attempts
			doc := domain.AcquiredDocument{
				URL: cmd.URL, FinalURL: fetched.FinalURL, ContentType: domain.StrPtr(fetched.ContentType),
				AcquisitionMode: label + "_" + officeFmt, Text: offRes.Text, Pages: offRes.Pages, Metadata: meta,
			}
			return &doc, nil, ""
		}
	}
	text := strings.TrimSpace(fetched.Markdown)
	meta := map[string]any{}
	for k, v := range fetched.Metadata {
		meta[k] = v
	}
	var links []string
	if mode == fetchers.ModeKeenable && strings.TrimSpace(fetched.Markdown) != "" {
		meta["extraction_strategy"] = "keenable_markdown"
	} else if fetched.RawHTML != "" && s.rust != nil {
		extRes, herr := s.rust.ExtractHTML(ctx, fetched.RawHTML, fetched.Markdown, "auto")
		if herr == nil {
			text = extRes.Text
			for k, v := range extRes.Metadata {
				meta[k] = v
			}
		}
		if extractedLinks, lerr := s.rust.ExtractLinks(ctx, fetched.RawHTML, fetched.FinalURL, 100); lerr == nil {
			links = extractedLinks
		}
	}
	title, _ := meta["title"].(string)
	if isGarbageInterstitial(title, text, fetched.RawHTML, fetched.FinalURL) {
		return nil, nil, fmt.Sprintf("%s: interstitial/challenge detected", label)
	}
	if len([]rune(text)) < cmd.MinContentChars {
		return nil, nil, fmt.Sprintf("%s: extracted content too short (%d)", label, len([]rune(text)))
	}
	if links == nil {
		links = []string{}
	}
	meta["links"] = links
	meta["attempts"] = attempts
	doc := domain.AcquiredDocument{
		URL: cmd.URL, FinalURL: fetched.FinalURL, ContentType: domain.StrPtr(fetched.ContentType),
		AcquisitionMode: string(mode), Text: text, Pages: []string{}, Metadata: meta,
	}
	return &doc, nil, ""
}

func (s *DocumentAcquisitionService) executeFetchStep(ctx context.Context, cmd AcquisitionRequest, label, backend string, mode fetchers.FetchMode, timeout int, attempts []string) (*domain.AcquiredDocument, error, string) {
	u, _ := url.Parse(cmd.URL)
	host := "default"
	if u != nil && u.Hostname() != "" {
		host = strings.ToLower(u.Hostname())
	}
	sum := sha256.Sum256([]byte(host))
	profile := filepath.Join(s.profileRoot, hex.EncodeToString(sum[:8]))
	freq := fetchers.FetchRequest{
		URL:               cmd.URL,
		Mode:              mode,
		MaxBytes:          cmd.MaxBytes,
		TimeoutMS:         timeout,
		ChromeUserDataDir: profile,
		SolveCloudflare:   cmd.BoolSolveCF(),
		NetworkIdle:       mode != fetchers.ModeHTTP,
		PierceShadow:      mode != fetchers.ModeHTTP,
		Headless:          true,
	}
	var fetched fetchers.FetchedDocument
	var err error
	switch backend {
	case "safe_http":
		fetched, err = s.safeHTTP.Fetch(ctx, freq)
	case "keenable":
		fetched, err = s.keenable.Fetch(ctx, freq)
	case "ego_browser":
		fetched, err = s.ego.Fetch(ctx, freq)
	default:
		fetched, err = s.sidecar.Fetch(ctx, backend, freq)
	}
	if err != nil {
		var ue *security.UnsafeURLError
		if errors.As(err, &ue) {
			return nil, err, ""
		}
		return nil, nil, fmt.Sprintf("%s: %v", label, err)
	}
	return s.processFetched(ctx, cmd, label, mode, fetched, attempts)
}

func (s *DocumentAcquisitionService) tryLocalFastPaths(ctx context.Context, cmd AcquisitionRequest) (*domain.AcquiredDocument, []string, error) {
	if err := security.ValidatePublicURL(ctx, cmd.URL); err != nil {
		return nil, nil, err
	}
	if cmd.RespectRobotsTxt {
		if err := checkRobots(ctx, s.safeHTTP, cmd.URL); err != nil {
			return nil, nil, err
		}
	}
	attempts := []string{}
	if s.rust != nil {
		if target, err := s.rust.ParseWikipediaURL(ctx, cmd.URL); err == nil && target != nil {
			if apiURL, err := s.rust.BuildWikipediaAPIURL(ctx, target.Lang, target.Title); err == nil {
				if security.ValidatePublicURL(ctx, apiURL) == nil {
					if fetched, ferr := s.safeHTTP.Fetch(ctx, fetchers.FetchRequest{URL: apiURL, Mode: fetchers.ModeHTTP, MaxBytes: cmd.MaxBytes, TimeoutMS: 12000}); ferr == nil && fetched.StatusCode == 200 {
						var payload map[string]any
						if json.Unmarshal([]byte(fetched.RawHTML), &payload) == nil {
							if wp, werr := s.rust.ParseWikipediaPayload(ctx, payload); werr == nil && len(wp.Markdown) >= cmd.MinContentChars {
								finalURL := cmd.URL
								if cu, ok := wp.Metadata["canonical_url"].(string); ok && cu != "" {
									finalURL = cu
								}
								ct := "text/markdown"
								doc := domain.AcquiredDocument{
									URL: cmd.URL, FinalURL: finalURL, ContentType: &ct,
									AcquisitionMode: "wikipedia_api", Text: wp.Markdown, Pages: []string{}, Metadata: wp.Metadata,
								}
								return &doc, attempts, nil
							}
						}
					}
				}
			}
		}
	}
	if s.agentReachBin != "" && providers.IsActiveAgentReachURL(cmd.URL, "") {
		item, backend, err := providers.AgentReachReadURL(ctx, s.agentReachBin, cmd.URL, 0, s.agentReachJob)
		if err != nil {
			attempts = append(attempts, fmt.Sprintf("agent_reach: %v", err))
		} else {
			text := strings.TrimSpace(item.Text)
			if len([]rune(text)) >= cmd.MinContentChars {
				finalURL := strings.TrimSpace(item.URL)
				if finalURL == "" {
					finalURL = cmd.URL
				}
				if security.ValidatePublicURL(ctx, finalURL) == nil {
					ct := "text/markdown"
					doc := domain.AcquiredDocument{
						URL:             cmd.URL,
						FinalURL:        finalURL,
						ContentType:     &ct,
						AcquisitionMode: "agent_reach",
						Text:            text,
						Pages:           []string{},
						Metadata: map[string]any{
							"engine":              "agent_reach",
							"agent_reach_backend": backend,
							"title":               item.Title,
							"author":              item.Author,
							"published_at":        item.PublishedAt,
							"attempts":            attempts,
						},
					}
					return &doc, attempts, nil
				}
			} else {
				attempts = append(attempts, fmt.Sprintf("agent_reach: extracted content too short (%d)", len([]rune(text))))
			}
		}
	}
	return nil, attempts, nil
}

// FetchBatch executes Phase 1 local HTTP/fast-paths concurrently, coalesces Phase 2
// eligible failures into Keenable FetchBatch, and falls back to browsers in Phase 3.
func (s *DocumentAcquisitionService) FetchBatch(ctx context.Context, reqs []AcquisitionRequest) ([]domain.AcquiredDocument, []error) {
	n := len(reqs)
	docs := make([]domain.AcquiredDocument, n)
	errs := make([]error, n)
	done := make([]bool, n)
	attemptsByIdx := make([][]string, n)

	for i := range reqs {
		if reqs[i].MaxBytes <= 0 {
			reqs[i].MaxBytes = 30 * 1024 * 1024
		}
		if reqs[i].MinContentChars <= 0 {
			reqs[i].MinContentChars = 100
		}
	}

	// Phase 1: fast paths + safe_http (bounded concurrency = 4)
	sem := make(chan struct{}, 4)
	var wg sync.WaitGroup
	for i := range reqs {
		sem <- struct{}{}
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			defer func() { <-sem }()
			cmd := reqs[idx]
			doc, attempts, termErr := s.tryLocalFastPaths(ctx, cmd)
			if termErr != nil {
				errs[idx] = termErr
				done[idx] = true
				return
			}
			if doc != nil {
				docs[idx] = *doc
				done[idx] = true
				return
			}
			httpDoc, httpTerm, msg := s.executeFetchStep(ctx, cmd, "http", "safe_http", fetchers.ModeHTTP, 12000, attempts)
			if msg != "" {
				attempts = append(attempts, msg)
			}
			attemptsByIdx[idx] = attempts
			if httpTerm != nil {
				errs[idx] = httpTerm
				done[idx] = true
				return
			}
			if httpDoc != nil {
				docs[idx] = *httpDoc
				done[idx] = true
			}
		}(i)
	}
	wg.Wait()

	// Phase 2: coalesce unresolved eligible URLs into Keenable FetchBatch
	if s.keenable.Configured() {
		pendingURLs := []string{}
		urlToIdxs := map[string][]int{}
		for i := range reqs {
			if done[i] {
				continue
			}
			cmd := reqs[i]
			if cmd.BoolKeenable() && !isBinaryDocURL(cmd.URL) {
				if _, exists := urlToIdxs[cmd.URL]; !exists {
					pendingURLs = append(pendingURLs, cmd.URL)
				}
				urlToIdxs[cmd.URL] = append(urlToIdxs[cmd.URL], i)
			}
		}
		if len(pendingURLs) > 0 {
			fetchedDocs, fetchedErrs := s.keenable.FetchBatch(ctx, pendingURLs, 15000)
			for _, u := range pendingURLs {
				for _, idx := range urlToIdxs[u] {
					if ferr, ok := fetchedErrs[u]; ok && ferr != nil {
						var ue *security.UnsafeURLError
						if errors.As(ferr, &ue) {
							errs[idx] = ferr
							done[idx] = true
							continue
						}
						attemptsByIdx[idx] = append(attemptsByIdx[idx], fmt.Sprintf("keenable: %v", ferr))
						continue
					}
					fd, ok := fetchedDocs[u]
					if !ok {
						attemptsByIdx[idx] = append(attemptsByIdx[idx], "keenable: no result")
						continue
					}
					doc, termErr, msg := s.processFetched(ctx, reqs[idx], "keenable", fetchers.ModeKeenable, fd, attemptsByIdx[idx])
					if msg != "" {
						attemptsByIdx[idx] = append(attemptsByIdx[idx], msg)
					}
					if termErr != nil {
						errs[idx] = termErr
						done[idx] = true
						continue
					}
					if doc != nil {
						docs[idx] = *doc
						done[idx] = true
					}
				}
			}
		}
	}

	// Phase 3: browser fallbacks for remaining unresolved URLs (bounded concurrency = 4)
	for i := range reqs {
		if done[i] {
			continue
		}
		sem <- struct{}{}
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			defer func() { <-sem }()
			cmd := reqs[idx]
			attempts := attemptsByIdx[idx]
			for _, st := range s.browserSteps(cmd) {
				doc, termErr, msg := s.executeFetchStep(ctx, cmd, st.label, st.backend, st.mode, st.timeout, attempts)
				if msg != "" {
					attempts = append(attempts, msg)
				}
				if termErr != nil {
					errs[idx] = termErr
					return
				}
				if doc != nil {
					docs[idx] = *doc
					return
				}
			}
			errs[idx] = errors.New("all acquisition modes failed; " + strings.Join(attempts, " | "))
		}(i)
	}
	wg.Wait()
	return docs, errs
}

func isBinaryDocURL(raw string) bool {
	base := strings.ToLower(strings.SplitN(raw, "?", 2)[0])
	for _, ext := range []string{".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".odp", ".ods"} {
		if strings.HasSuffix(base, ext) {
			return true
		}
	}
	return false
}
