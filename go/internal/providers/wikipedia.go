package providers

import (
	"context"
	"fmt"
	"html"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
)

type wikiResponse struct {
	Error *struct{ Code string }
	Query struct {
		SearchInfo struct{ TotalHits *int }
		Search     []struct {
			PageID    int64  `json:"pageid"`
			Title     string `json:"title"`
			Snippet   string `json:"snippet"`
			Timestamp string `json:"timestamp"`
			WordCount int    `json:"wordcount"`
			Size      int    `json:"size"`
		} `json:"search"`
	} `json:"query"`
}

// MediaWiki can report an API failure inside an HTTP 200 response.
func (r wikiResponse) problem(offset string) *ProviderError {
	if r.Error != nil {
		code := r.Error.Code
		msg := "Wikipedia API: " + code
		switch code {
		case "cirrussearch-too-busy-error", "maxlag", "readonly":
			return NewProviderError("UPSTREAM_ERROR", msg, true)
		case "ratelimited":
			return NewProviderError("RATE_LIMITED", msg, true)
		case "readapidenied", "permissiondenied":
			return NewProviderError("ACCESS_DENIED", msg, false)
		default:
			return NewProviderError("API_ERROR", msg, false)
		}
	}
	if r.Query.Search == nil {
		return NewProviderError("INVALID_RESPONSE", "Wikipedia search list missing", false)
	}
	if len(r.Query.Search) == 0 {
		n, err := strconv.Atoi(offset)
		hits := r.Query.SearchInfo.TotalHits
		if hits == nil || *hits < 0 || err != nil || n < *hits {
			return NewProviderError("INVALID_RESPONSE", "Wikipedia empty page inconsistent with hit count", true)
		}
	}
	return nil
}

type WikipediaAdapter struct{ http *HTTPHelper }

func NewWikipediaAdapter(fallback func() string) *WikipediaAdapter {
	return &WikipediaAdapter{http: NewHTTPHelper("OmniSearch/0.4.2 Wikipedia documentation client", 10*time.Second, true, 2, fallback)}
}
func (a *WikipediaAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("wikipedia", "wikipedia_api", domain.CategoryDocumentation, domain.ChannelAPI, "wikipedia_action_api", []string{"documentation", "encyclopedia", "reference", "multilingual"}, false, false, false, 3, domain.ReliabilityPublicAPI)
}
func (a *WikipediaAdapter) Configured() bool { return true }

// Pace uncached queries across search and research to avoid bursts against the public API.
func (a *WikipediaAdapter) MinInterval() time.Duration       { return 6 * time.Second }
func (a *WikipediaAdapter) Healthcheck(context.Context) bool { return true }
func (a *WikipediaAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	lang := "en"
	if req.Language != "" {
		p := strings.ToLower(strings.SplitN(req.Language, "-", 2)[0])
		if wikiLangs[p] {
			lang = p
		}
	}
	limit := req.MaxResults
	if limit > 20 {
		limit = 20
	}
	offset := req.Cursor
	if offset == "" {
		offset = "0"
	}
	params := url.Values{
		"action":   {"query"},
		"list":     {"search"},
		"srsearch": {req.Query},
		"srlimit":  {strconv.Itoa(limit)},
		"sroffset": {offset},
		"format":   {"json"},
	}
	endpoint := fmt.Sprintf("https://%s.wikipedia.org/w/api.php", lang)
	var payload wikiResponse
	var retryReason string
	for attempt := 0; ; attempt++ {
		payload = wikiResponse{}
		if err := a.http.GetJSON(ctx, endpoint, params, nil, &payload); err != nil {
			return nil, err
		}
		problem := payload.problem(offset)
		if problem == nil {
			break
		}
		if attempt != 0 || !problem.Retryable || problem.Code == "RATE_LIMITED" {
			return nil, problem
		}
		retryReason = problem.Message
		sleepCtx(ctx, a.http.RetryBase)
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		// Request explicit hit counts on retry, including when a proxy cached an API error.
		params.Set("srinfo", "totalhits")
	}
	out := make([]domain.SearchResult, 0, len(payload.Query.Search))
	for _, it := range payload.Query.Search {
		title := strings.TrimSpace(it.Title)
		if title == "" {
			continue
		}
		slug := url.PathEscape(strings.ReplaceAll(title, " ", "_"))
		cleaned := strings.Join(strings.Fields(htmlTagRe.ReplaceAllString(html.UnescapeString(it.Snippet), "")), " ")
		l := lang
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "wikipedia", AdapterID: "wikipedia_api", Channel: domain.ChannelAPI,
			ResultType: "documentation", Title: title, URL: fmt.Sprintf("https://%s.wikipedia.org/wiki/%s", lang, slug),
			OriginalLanguage: &l, Snippet: strPtr(cleaned), PublishedAt: parseISODate(it.Timestamp),
			RetrievedAt: nowUTC(), Authors: []string{},
			ExternalIdentifiers: map[string]string{"wikipedia_page_id": strconv.FormatInt(it.PageID, 10)},
			RawPayload:          map[string]any{"pageid": it.PageID, "wordcount": it.WordCount, "size": it.Size},
		})
	}
	if len(out) == 0 && len(payload.Query.Search) > 0 {
		return nil, NewProviderError("INVALID_RESPONSE", "Wikipedia returned no usable titles", false)
	}
	if retryReason != "" {
		for i := range out {
			out[i].RawPayload["retry_reason"] = retryReason
		}
	}
	return out, nil
}
