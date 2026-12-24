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

	"omnisearch/internal/domain"
	"omnisearch/internal/fetchers"
	"omnisearch/internal/rustcore"
	"omnisearch/internal/security"
)

type AcquisitionRequest struct {
	URL                  string `json:"url"`
	MaxBytes             int    `json:"max_bytes,omitempty"`
	MinContentChars      int    `json:"min_content_chars,omitempty"`
	UseBrowserFallback   *bool  `json:"use_browser_fallback,omitempty"`
	UseFirecrawlFallback *bool  `json:"use_firecrawl_fallback,omitempty"`
	SolveCloudflare      *bool  `json:"solve_cloudflare,omitempty"`
	RespectRobotsTxt     bool   `json:"respect_robots_txt,omitempty"`
}

func (r AcquisitionRequest) BoolBrowser() bool {
	return r.UseBrowserFallback == nil || *r.UseBrowserFallback
}
func (r AcquisitionRequest) BoolFirecrawl() bool {
	return r.UseFirecrawlFallback == nil || *r.UseFirecrawlFallback
}
func (r AcquisitionRequest) BoolSolveCF() bool {
	return r.SolveCloudflare == nil || *r.SolveCloudflare
}

type DocumentAcquisitionService struct {
	safeHTTP    *fetchers.SafeHTTPFetcher
	sidecar     *fetchers.StealthSidecarClient
	ego         *fetchers.EgoBrowserFetcher
	firecrawl   *fetchers.FirecrawlFetcher
	rust        *rustcore.Client
	profileRoot string
	egoFallback bool
}

func NewDocumentAcquisitionService(
	safeHTTP *fetchers.SafeHTTPFetcher,
	sidecar *fetchers.StealthSidecarClient,
	ego *fetchers.EgoBrowserFetcher,
	firecrawl *fetchers.FirecrawlFetcher,
	rust *rustcore.Client,
	profileRoot string,
	egoFallback bool,
) *DocumentAcquisitionService {
	return &DocumentAcquisitionService{
		safeHTTP:    safeHTTP,
		sidecar:     sidecar,
		ego:         ego,
		firecrawl:   firecrawl,
		rust:        rust,
		profileRoot: profileRoot,
		egoFallback: egoFallback,
	}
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

	type step struct {
		label   string
		backend string
		mode    fetchers.FetchMode
		timeout int
	}
	chain := []step{{label: "http", backend: "safe_http", mode: fetchers.ModeHTTP, timeout: 12000}}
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
	if cmd.BoolFirecrawl() && s.firecrawl.Configured() {
		chain = append(chain, step{label: "firecrawl", backend: "firecrawl", mode: fetchers.ModeFirecrawl, timeout: 30000})
	}

	for _, st := range chain {
		u, _ := url.Parse(cmd.URL)
		host := "default"
		if u != nil && u.Hostname() != "" {
			host = strings.ToLower(u.Hostname())
		}
		sum := sha256.Sum256([]byte(host))
		profile := filepath.Join(s.profileRoot, hex.EncodeToString(sum[:8]))
		freq := fetchers.FetchRequest{
			URL:               cmd.URL,
			Mode:              st.mode,
			MaxBytes:          cmd.MaxBytes,
			TimeoutMS:         st.timeout,
			ChromeUserDataDir: profile,
			SolveCloudflare:   cmd.BoolSolveCF(),
			NetworkIdle:       st.mode != fetchers.ModeHTTP,
			PierceShadow:      st.mode != fetchers.ModeHTTP,
			Headless:          true,
		}
		var fetched fetchers.FetchedDocument
		var err error
		switch st.backend {
		case "safe_http":
			fetched, err = s.safeHTTP.Fetch(ctx, freq)
		case "ego_browser":
			fetched, err = s.ego.Fetch(ctx, freq)
		case "firecrawl":
			fetched, err = s.firecrawl.Fetch(ctx, freq)
		default:
			fetched, err = s.sidecar.Fetch(ctx, st.backend, freq)
		}
		if err != nil {
			var ue *security.UnsafeURLError
			if errors.As(err, &ue) {
				return domain.AcquiredDocument{}, err
			}
			attempts = append(attempts, fmt.Sprintf("%s: %v", st.label, err))
			continue
		}
		if err := security.ValidatePublicURL(ctx, fetched.FinalURL); err != nil {
			return domain.AcquiredDocument{}, err
		}
		if fetched.StatusCode == 404 || fetched.StatusCode == 410 {
			return domain.AcquiredDocument{}, fmt.Errorf("HTTP status %d", fetched.StatusCode)
		}
		if fetched.StatusCode >= 400 {
			attempts = append(attempts, fmt.Sprintf("%s: HTTP %d", st.label, fetched.StatusCode))
			continue
		}

		// Binary PDF / OOXML detection routed straight to Rust core.
		if len(fetched.RawBytes) > 0 && s.rust != nil {
			lowerCT := strings.ToLower(fetched.ContentType)
			if strings.Contains(lowerCT, "pdf") || (len(fetched.RawBytes) >= 4 && string(fetched.RawBytes[:4]) == "%PDF") {
				pdfRes, perr := s.rust.ExtractPDF(ctx, fetched.RawBytes)
				if perr != nil {
					attempts = append(attempts, fmt.Sprintf("%s: pdf extract: %v", st.label, perr))
					continue
				}
				meta := pdfRes.Metadata
				if meta == nil {
					meta = map[string]any{}
				}
				meta["attempts"] = attempts
				return domain.AcquiredDocument{
					URL: cmd.URL, FinalURL: fetched.FinalURL, ContentType: domain.StrPtr(fetched.ContentType),
					AcquisitionMode: st.label + "_pdf", Text: pdfRes.Text, Pages: pdfRes.Pages, Metadata: meta,
				}, nil
			}
			if officeFmt, oerr := s.rust.DetectOfficeFormat(ctx, fetched.RawBytes); oerr == nil && officeFmt != "" {
				offRes, xerr := s.rust.ExtractOffice(ctx, fetched.RawBytes, officeFmt)
				if xerr != nil {
					return domain.AcquiredDocument{}, xerr
				}
				meta := offRes.Metadata
				if meta == nil {
					meta = map[string]any{}
				}
				meta["attempts"] = attempts
				return domain.AcquiredDocument{
					URL: cmd.URL, FinalURL: fetched.FinalURL, ContentType: domain.StrPtr(fetched.ContentType),
					AcquisitionMode: st.label + "_" + officeFmt, Text: offRes.Text, Pages: offRes.Pages, Metadata: meta,
				}, nil
			}
		}

		// HTML extraction via Rust core.
		text := strings.TrimSpace(fetched.Markdown)
		meta := map[string]any{}
		for k, v := range fetched.Metadata {
			meta[k] = v
		}
		var links []string
		if st.mode == fetchers.ModeFirecrawl && strings.TrimSpace(fetched.Markdown) != "" {
			meta["extraction_strategy"] = "firecrawl_markdown"
			if l, ok := fetched.Metadata["links"].([]string); ok {
				links = l
			}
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
			attempts = append(attempts, fmt.Sprintf("%s: interstitial/challenge detected", st.label))
			continue
		}
		if len([]rune(text)) < cmd.MinContentChars {
			attempts = append(attempts, fmt.Sprintf("%s: extracted content too short (%d)", st.label, len([]rune(text))))
			continue
		}
		if links == nil {
			links = []string{}
		}
		meta["links"] = links
		meta["attempts"] = attempts
		return domain.AcquiredDocument{
			URL: cmd.URL, FinalURL: fetched.FinalURL, ContentType: domain.StrPtr(fetched.ContentType),
			AcquisitionMode: string(st.mode), Text: text, Pages: []string{}, Metadata: meta,
		}, nil
	}
	return domain.AcquiredDocument{}, errors.New("all acquisition modes failed; " + strings.Join(attempts, " | "))
}
