package providers

import (
	"bytes"
	"context"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"html"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
)

var (
	arxivIDRe  = regexp.MustCompile(`(?i)(?:^|[^\d.])((?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7}))(?:v\d+)?\b`)
	arxivVerRe = regexp.MustCompile(`(?i)v\d+$`)
	htmlTagRe  = regexp.MustCompile(`<[^>]+>`)
	siteTokRe  = regexp.MustCompile(`(?i)(?:^|\s)site:\S+`)
	wikiLangs  = map[string]bool{"zh": true, "en": true, "ja": true, "de": true, "fr": true, "es": true}
)

func strPtr(s string) *string { return domain.StrPtr(strings.TrimSpace(s)) }

func nowUTC() time.Time { return time.Now().UTC() }

// --- GitHub ---

type GitHubAdapter struct {
	http  *HTTPHelper
	token string
}

func NewGitHubAdapter(token string, fallback func() string) *GitHubAdapter {
	return &GitHubAdapter{
		http:  NewHTTPHelper("OmniSearch/0.4.2 GitHub research client", 8*time.Second, true, 2, fallback),
		token: token,
	}
}
func (a *GitHubAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("github", "github_rest", domain.CategoryCode, domain.ChannelAPI, "github_rest", []string{"repository"}, false, true, false, 1, domain.ReliabilityPublicAPI)
}
func (a *GitHubAdapter) Configured() bool         { return true }
func (a *GitHubAdapter) MinInterval() time.Duration { return 6500 * time.Millisecond }
func (a *GitHubAdapter) Healthcheck(context.Context) bool { return true }
func (a *GitHubAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	q := strings.Join(strings.Fields(req.Query), " ")
	if len(q) > 256 {
		if idx := strings.LastIndex(truncateUTF8(q,256), " "); idx > 0 {
			q = strings.TrimSpace(q[:idx])
		} else {
			q = truncateUTF8(q,256)
		}
	}
	page := req.Cursor
	if page == "" {
		page = "1"
	}
	params := url.Values{
		"q":        {q},
		"per_page": {strconv.Itoa(req.MaxResults)},
		"page":     {page},
		"sort":     {"stars"},
		"order":    {"desc"},
	}
	headers := map[string]string{
		"Accept":               "application/vnd.github+json",
		"X-GitHub-Api-Version": "2022-11-28",
	}
	if a.token != "" {
		headers["Authorization"] = "Bearer " + a.token
	}
	var payload struct {
		Items []struct {
			ID          int64    `json:"id"`
			FullName    string   `json:"full_name"`
			Name        string   `json:"name"`
			HTMLURL     string   `json:"html_url"`
			Description string   `json:"description"`
			Stars       int      `json:"stargazers_count"`
			Forks       int      `json:"forks_count"`
			Language    string   `json:"language"`
			Topics      []string `json:"topics"`
			Archived    bool     `json:"archived"`
			UpdatedAt   string   `json:"updated_at"`
			Owner       struct {
				Login string `json:"login"`
			} `json:"owner"`
			License *struct {
				SPDX string `json:"spdx_id"`
			} `json:"license"`
		} `json:"items"`
	}
	if err := a.http.GetJSON(ctx, "https://api.github.com/search/repositories", params, headers, &payload); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.Items))
	en := "en"
	for _, it := range payload.Items {
		title := it.FullName
		if title == "" {
			title = it.Name
		}
		if title == "" {
			title = "Untitled repository"
		}
		var lic any
		if it.License != nil {
			lic = it.License.SPDX
		}
		topics := it.Topics
		if topics == nil {
			topics = []string{}
		}
		out = append(out, domain.SearchResult{
			ID:                  uuid.NewString(),
			SourceID:            "github",
			AdapterID:           "github_rest",
			Channel:             domain.ChannelAPI,
			ResultType:          "repository",
			Title:               title,
			URL:                 it.HTMLURL,
			OriginalLanguage:    &en,
			Snippet:             strPtr(it.Description),
			RetrievedAt:         nowUTC(),
			Authors:             []string{it.Owner.Login},
			ExternalIdentifiers: map[string]string{"github_repo_id": strconv.FormatInt(it.ID, 10)},
			RawPayload: map[string]any{
				"stars":      it.Stars,
				"forks":      it.Forks,
				"language":   it.Language,
				"topics":     topics,
				"license":    lic,
				"archived":   it.Archived,
				"updated_at": it.UpdatedAt,
			},
		})
	}
	return out, nil
}

// --- arXiv ---

type ArxivAdapter struct {
	http          *HTTPHelper
	indexFallback ProviderAdapter
}

func NewArxivAdapter(indexFallback ProviderAdapter, fallbackProxy func() string) *ArxivAdapter {
	return &ArxivAdapter{
		http:          NewHTTPHelper("OmniSearch/0.4.2 arXiv research client", 7*time.Second, true, 1, fallbackProxy),
		indexFallback: indexFallback,
	}
}
func (a *ArxivAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("arxiv", "arxiv_api", domain.CategoryAcademic, domain.ChannelAPI, "arxiv", []string{"paper", "author", "category"}, false, false, false, 1, domain.ReliabilityPublicAPI)
}
func (a *ArxivAdapter) Configured() bool             { return true }
func (a *ArxivAdapter) MinInterval() time.Duration   { return 3 * time.Second }
func (a *ArxivAdapter) Healthcheck(context.Context) bool { return true }
func (a *ArxivAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	start := req.Cursor
	if start == "" {
		start = "0"
	}
	sanitized := strings.Join(strings.Fields(strings.ReplaceAll(siteTokRe.ReplaceAllString(req.Query, " "), ":", " ")), " ")
	if sanitized == "" {
		sanitized = strings.TrimSpace(req.Query)
	}
	params := url.Values{
		"start":       {start},
		"max_results": {strconv.Itoa(req.MaxResults)},
		"sortBy":      {"relevance"},
	}
	if m := arxivIDRe.FindStringSubmatch(req.Query); len(m) > 1 {
		params.Set("id_list", m[1])
	} else {
		params.Set("search_query", "all:"+sanitized)
	}
	xmlText, err := a.http.GetText(ctx, "https://export.arxiv.org/api/query", params, map[string]string{"Accept": "application/atom+xml"})
	if err != nil {
		if a.indexFallback != nil {
			fCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
			items, ferr := a.indexFallback.Search(fCtx, req)
			cancel()
			if ferr == nil {
				out := []domain.SearchResult{}
				for _, it := range items {
					cand := it.URL + " " + it.ExternalIdentifiers["doi"]
					if m := arxivIDRe.FindStringSubmatch(cand); len(m) > 1 {
						id := arxivVerRe.ReplaceAllString(m[1], "")
						en := "en"
						rp := map[string]any{}
						for k, v := range it.RawPayload {
							rp[k] = v
						}
						rp["fallback_used"] = true
						rp["fallback_path"] = "openalex_arxiv_live_index"
						if pe, ok := err.(*ProviderError); ok {
							rp["api_failure_code"] = pe.Code
						}
						out = append(out, domain.SearchResult{
							ID:                  uuid.NewString(),
							SourceID:            "arxiv",
							AdapterID:           "arxiv_api",
							Channel:             domain.ChannelAPI,
							ResultType:          "paper",
							Title:               it.Title,
							URL:                 "https://arxiv.org/abs/" + id,
							OriginalLanguage:    &en,
							Snippet:             it.Snippet,
							PublishedAt:         it.PublishedAt,
							RetrievedAt:         nowUTC(),
							Authors:             it.Authors,
							ExternalIdentifiers: map[string]string{"arxiv": id},
							RawPayload:          rp,
						})
					}
				}
				if len(out) > 0 {
					return out, nil
				}
			}
		}
		return nil, err
	}
	var feed struct {
		Entries []struct {
			ID        string `xml:"id"`
			Title     string `xml:"title"`
			Summary   string `xml:"summary"`
			Published string `xml:"published"`
			Authors   []struct {
				Name string `xml:"name"`
			} `xml:"author"`
			Categories []struct {
				Term string `xml:"term,attr"`
			} `xml:"category"`
		} `xml:"entry"`
	}
	if err := xml.Unmarshal([]byte(xmlText), &feed); err != nil {
		return nil, NewProviderError("INVALID_RESPONSE", "invalid arXiv Atom response", false)
	}
	en := "en"
	out := make([]domain.SearchResult, 0, len(feed.Entries))
	for _, e := range feed.Entries {
		entryURL := strings.TrimSpace(e.ID)
		if entryURL == "" {
			continue
		}
		verID := entryURL[strings.LastIndex(entryURL, "/")+1:]
		baseID := arxivVerRe.ReplaceAllString(verID, "")
		authors := make([]string, 0, len(e.Authors))
		for _, au := range e.Authors {
			authors = append(authors, au.Name)
		}
		cats := make([]string, 0, len(e.Categories))
		for _, c := range e.Categories {
			cats = append(cats, c.Term)
		}
		out = append(out, domain.SearchResult{
			ID:                  uuid.NewString(),
			SourceID:            "arxiv",
			AdapterID:           "arxiv_api",
			Channel:             domain.ChannelAPI,
			ResultType:          "paper",
			Title:               strings.Join(strings.Fields(e.Title), " "),
			URL:                 entryURL,
			OriginalLanguage:    &en,
			Snippet:             strPtr(strings.Join(strings.Fields(e.Summary), " ")),
			PublishedAt:         parseISODate(e.Published),
			RetrievedAt:         nowUTC(),
			Authors:             authors,
			ExternalIdentifiers: map[string]string{"arxiv": baseID},
			RawPayload:          map[string]any{"versioned_arxiv_id": verID, "categories": cats},
		})
	}
	return out, nil
}

// --- Crossref ---

type CrossrefAdapter struct {
	http        *HTTPHelper
	politeEmail string
}

func NewCrossrefAdapter(politeEmail string) *CrossrefAdapter {
	email := strings.TrimSpace(politeEmail)
	ua := "OmniSearch/0.4.2"
	if email != "" {
		ua = fmt.Sprintf("OmniSearch/0.4.2 (mailto:%s)", email)
	}
	return &CrossrefAdapter{http: NewHTTPHelper(ua, 8*time.Second, false, 2, nil), politeEmail: email}
}
func (a *CrossrefAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("crossref", "crossref_api", domain.CategoryAcademic, domain.ChannelAPI, "crossref", []string{"paper", "doi", "author", "reference"}, false, true, false, 3, domain.ReliabilityPublicAPI)
}
func (a *CrossrefAdapter) Configured() bool             { return true }
func (a *CrossrefAdapter) MinInterval() time.Duration   { return time.Second }
func (a *CrossrefAdapter) Healthcheck(context.Context) bool { return true }
func (a *CrossrefAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	params := url.Values{
		"query.bibliographic": {req.Query},
		"rows":                {strconv.Itoa(req.MaxResults)},
		"select":              {"DOI,title,URL,author,published,abstract,type,subject"},
	}
	if req.Cursor != "" {
		params.Set("cursor", req.Cursor)
	}
	if a.politeEmail != "" {
		params.Set("mailto", a.politeEmail)
	}
	var payload struct {
		Message struct {
			Items []struct {
				DOI       string   `json:"DOI"`
				Title     []string `json:"title"`
				URL       string   `json:"URL"`
				Abstract  string   `json:"abstract"`
				Type      string   `json:"type"`
				Subject   []string `json:"subject"`
				Published struct {
					DateParts [][]int `json:"date-parts"`
				} `json:"published"`
				Author []struct {
					Given  string `json:"given"`
					Family string `json:"family"`
				} `json:"author"`
			} `json:"items"`
		} `json:"message"`
	}
	if err := a.http.GetJSON(ctx, "https://api.crossref.org/works", params, nil, &payload); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.Message.Items))
	for _, it := range payload.Message.Items {
		title := it.DOI
		if len(it.Title) > 0 && it.Title[0] != "" {
			title = it.Title[0]
		}
		if title == "" {
			title = "Untitled"
		}
		u := it.URL
		if u == "" && it.DOI != "" {
			u = "https://doi.org/" + it.DOI
		}
		if u == "" {
			continue
		}
		var pub *time.Time
		if len(it.Published.DateParts) > 0 && len(it.Published.DateParts[0]) > 0 {
			dp := it.Published.DateParts[0]
			y, m, d := dp[0], 1, 1
			if len(dp) > 1 && dp[1] >= 1 && dp[1] <= 12 {
				m = dp[1]
			}
			if len(dp) > 2 && dp[2] >= 1 && dp[2] <= 31 {
				d = dp[2]
			}
			t := time.Date(y, time.Month(m), d, 0, 0, 0, 0, time.UTC)
			pub = &t
		}
		authors := make([]string, 0, len(it.Author))
		for _, au := range it.Author {
			name := strings.TrimSpace(au.Given + " " + au.Family)
			if name != "" {
				authors = append(authors, name)
			}
		}
		rtype := it.Type
		if rtype == "" {
			rtype = "paper"
		}
		ext := map[string]string{}
		if it.DOI != "" {
			ext["doi"] = it.DOI
		}
		subj := it.Subject
		if subj == nil {
			subj = []string{}
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "crossref", AdapterID: "crossref_api", Channel: domain.ChannelAPI,
			ResultType: rtype, Title: title, URL: u, Snippet: strPtr(it.Abstract), PublishedAt: pub,
			RetrievedAt: nowUTC(), Authors: authors, ExternalIdentifiers: ext,
			RawPayload: map[string]any{"subjects": subj},
		})
	}
	return out, nil
}

// --- OpenAlex ---

type OpenAlexAdapter struct {
	http        *HTTPHelper
	apiKey      string
	politeEmail string
}

func NewOpenAlexAdapter(apiKey, politeEmail string) *OpenAlexAdapter {
	email := strings.TrimSpace(politeEmail)
	ua := "OmniSearch/0.4.2"
	if email != "" {
		ua = fmt.Sprintf("OmniSearch/0.4.2 (mailto:%s)", email)
	}
	return &OpenAlexAdapter{http: NewHTTPHelper(ua, 12*time.Second, false, 2, nil), apiKey: apiKey, politeEmail: email}
}
func (a *OpenAlexAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("openalex", "openalex_api", domain.CategoryAcademic, domain.ChannelAPI, "openalex", []string{"paper", "author", "institution", "citation"}, false, true, false, 1, domain.ReliabilityPublicAPI)
}
func (a *OpenAlexAdapter) Configured() bool             { return true }
func (a *OpenAlexAdapter) MinInterval() time.Duration   { return time.Second }
func (a *OpenAlexAdapter) Healthcheck(context.Context) bool { return true }
func (a *OpenAlexAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	params := url.Values{"search": {req.Query}, "per-page": {strconv.Itoa(req.MaxResults)}}
	if req.Cursor != "" {
		params.Set("cursor", req.Cursor)
	}
	if a.apiKey != "" {
		params.Set("api_key", a.apiKey)
	}
	if a.politeEmail != "" {
		params.Set("mailto", a.politeEmail)
	}
	var payload struct {
		Results []struct {
			ID              string `json:"id"`
			DOI             string `json:"doi"`
			DisplayName     string `json:"display_name"`
			Type            string `json:"type"`
			Language        string `json:"language"`
			PublicationDate string `json:"publication_date"`
			CitedByCount    int    `json:"cited_by_count"`
			OpenAccess      any    `json:"open_access"`
			Topics          []any  `json:"topics"`
			PrimaryLocation struct {
				LandingPageURL string `json:"landing_page_url"`
			} `json:"primary_location"`
			Authorships []struct {
				Author struct {
					DisplayName string `json:"display_name"`
				} `json:"author"`
			} `json:"authorships"`
		} `json:"results"`
	}
	if err := a.http.GetJSON(ctx, "https://api.openalex.org/works", params, nil, &payload); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.Results))
	for _, it := range payload.Results {
		u := it.DOI
		if u == "" {
			u = it.PrimaryLocation.LandingPageURL
		}
		if u == "" {
			u = it.ID
		}
		if u == "" {
			continue
		}
		title := it.DisplayName
		if title == "" {
			title = "Untitled"
		}
		rtype := it.Type
		if rtype == "" {
			rtype = "paper"
		}
		authors := make([]string, 0, len(it.Authorships))
		for _, au := range it.Authorships {
			authors = append(authors, au.Author.DisplayName)
		}
		ext := map[string]string{}
		if doi := strings.TrimPrefix(it.DOI, "https://doi.org/"); doi != "" {
			ext["doi"] = doi
		}
		if it.ID != "" {
			ext["openalex"] = it.ID[strings.LastIndex(it.ID, "/")+1:]
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "openalex", AdapterID: "openalex_api", Channel: domain.ChannelAPI,
			ResultType: rtype, Title: title, URL: u, OriginalLanguage: strPtr(it.Language),
			PublishedAt: parseISODate(it.PublicationDate), RetrievedAt: nowUTC(), Authors: authors,
			ExternalIdentifiers: ext,
			RawPayload:          map[string]any{"cited_by_count": it.CitedByCount, "open_access": it.OpenAccess, "topics": it.Topics},
		})
	}
	return out, nil
}

// --- Wikipedia ---

type WikipediaAdapter struct{ http *HTTPHelper }

func NewWikipediaAdapter(fallback func() string) *WikipediaAdapter {
	return &WikipediaAdapter{http: NewHTTPHelper("OmniSearch/0.4.2 Wikipedia documentation client", 10*time.Second, true, 2, fallback)}
}
func (a *WikipediaAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("wikipedia", "wikipedia_api", domain.CategoryDocumentation, domain.ChannelAPI, "wikipedia_action_api", []string{"documentation", "encyclopedia", "reference", "multilingual"}, false, false, false, 3, domain.ReliabilityPublicAPI)
}
func (a *WikipediaAdapter) Configured() bool             { return true }
func (a *WikipediaAdapter) MinInterval() time.Duration   { return 500 * time.Millisecond }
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
	var payload struct {
		Query struct {
			Search []struct {
				PageID    int64  `json:"pageid"`
				Title     string `json:"title"`
				Snippet   string `json:"snippet"`
				Timestamp string `json:"timestamp"`
				WordCount int    `json:"wordcount"`
				Size      int    `json:"size"`
			} `json:"search"`
		} `json:"query"`
	}
	endpoint := fmt.Sprintf("https://%s.wikipedia.org/w/api.php", lang)
	if err := a.http.GetJSON(ctx, endpoint, params, nil, &payload); err != nil {
		return nil, err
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
	return out, nil
}

// --- MDN ---

type MdnDocsAdapter struct{ http *HTTPHelper }

func NewMdnDocsAdapter(fallback func() string) *MdnDocsAdapter {
	return &MdnDocsAdapter{http: NewHTTPHelper("OmniSearch/0.4.2 MDN Web Docs client", 10*time.Second, true, 2, fallback)}
}
func (a *MdnDocsAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("mdn", "mdn_api", domain.CategoryDocumentation, domain.ChannelAPI, "mdn_search_api", []string{"documentation", "reference", "web_standards", "api_docs"}, false, false, false, 3, domain.ReliabilityPublicAPI)
}
func (a *MdnDocsAdapter) Configured() bool             { return true }
func (a *MdnDocsAdapter) MinInterval() time.Duration   { return 500 * time.Millisecond }
func (a *MdnDocsAdapter) Healthcheck(context.Context) bool { return true }
func (a *MdnDocsAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	locale := "en-US"
	if strings.HasPrefix(strings.ToLower(req.Language), "zh") {
		locale = "zh-CN"
	}
	size := req.MaxResults
	if size > 20 {
		size = 20
	}
	page := req.Cursor
	if page == "" {
		page = "1"
	}
	var payload struct {
		Documents []struct {
			Title      string  `json:"title"`
			MdnURL     string  `json:"mdn_url"`
			Slug       string  `json:"slug"`
			Summary    string  `json:"summary"`
			Locale     string  `json:"locale"`
			Score      float64 `json:"score"`
			Popularity float64 `json:"popularity"`
		} `json:"documents"`
	}
	if err := a.http.GetJSON(ctx, "https://developer.mozilla.org/api/v1/search", url.Values{
		"q": {req.Query}, "size": {strconv.Itoa(size)}, "page": {page}, "locale": {locale},
	}, nil, &payload); err != nil {
		return nil, err
	}
	lang := strings.SplitN(locale, "-", 2)[0]
	out := make([]domain.SearchResult, 0, len(payload.Documents))
	for _, it := range payload.Documents {
		if it.Title == "" || !strings.HasPrefix(it.MdnURL, "/") {
			continue
		}
		ext := map[string]string{}
		if it.Slug != "" {
			ext["mdn_slug"] = it.Slug
		}
		l := lang
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "mdn", AdapterID: "mdn_api", Channel: domain.ChannelAPI,
			ResultType: "documentation", Title: it.Title, URL: "https://developer.mozilla.org" + it.MdnURL,
			OriginalLanguage: &l, Snippet: strPtr(it.Summary), RetrievedAt: nowUTC(), Authors: []string{},
			ExternalIdentifiers: ext,
			RawPayload:          map[string]any{"locale": it.Locale, "score": it.Score, "popularity": it.Popularity},
		})
	}
	return out, nil
}

// --- StackExchange ---

type StackExchangeAdapter struct{ http *HTTPHelper }

func NewStackExchangeAdapter() *StackExchangeAdapter {
	return &StackExchangeAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil)}
}
func (a *StackExchangeAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("stack_exchange", "stack_exchange_api", domain.CategoryCommunity, domain.ChannelAPI, "stack_exchange", []string{"question", "answer", "tag"}, false, true, false, 2, domain.ReliabilityPublicAPI)
}
func (a *StackExchangeAdapter) Configured() bool             { return true }
func (a *StackExchangeAdapter) MinInterval() time.Duration   { return 0 }
func (a *StackExchangeAdapter) Healthcheck(context.Context) bool { return true }
func (a *StackExchangeAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	page := req.Cursor
	if page == "" {
		page = "1"
	}
	params := url.Values{
		"q": {req.Query}, "site": {"stackoverflow"}, "pagesize": {strconv.Itoa(req.MaxResults)},
		"page": {page}, "order": {"desc"}, "sort": {"relevance"},
	}
	var payload struct {
		Items []struct {
			QuestionID   int64    `json:"question_id"`
			Title        string   `json:"title"`
			Link         string   `json:"link"`
			CreationDate int64    `json:"creation_date"`
			Score        int      `json:"score"`
			AnswerCount  int      `json:"answer_count"`
			IsAnswered   bool     `json:"is_answered"`
			Tags         []string `json:"tags"`
			Owner        struct {
				DisplayName string `json:"display_name"`
			} `json:"owner"`
		} `json:"items"`
	}
	if err := a.http.GetJSON(ctx, "https://api.stackexchange.com/2.3/search/advanced", params, nil, &payload); err != nil {
		return nil, err
	}
	en := "en"
	out := make([]domain.SearchResult, 0, len(payload.Items))
	for _, it := range payload.Items {
		t := time.Unix(it.CreationDate, 0).UTC()
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "stack_exchange", AdapterID: "stack_exchange_api", Channel: domain.ChannelAPI,
			ResultType: "question", Title: html.UnescapeString(it.Title), URL: it.Link, OriginalLanguage: &en,
			PublishedAt: &t, RetrievedAt: nowUTC(), Authors: []string{it.Owner.DisplayName},
			ExternalIdentifiers: map[string]string{"stack_question_id": strconv.FormatInt(it.QuestionID, 10)},
			RawPayload:          map[string]any{"score": it.Score, "answer_count": it.AnswerCount, "is_answered": it.IsAnswered, "tags": it.Tags},
		})
	}
	return out, nil
}

// --- GitLab ---

type GitLabAdapter struct {
	http  *HTTPHelper
	token string
}

func NewGitLabAdapter(token string) *GitLabAdapter {
	return &GitLabAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil), token: token}
}
func (a *GitLabAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("gitlab", "gitlab_api", domain.CategoryCode, domain.ChannelAPI, "gitlab", []string{"repository"}, false, false, false, 2, domain.ReliabilityPublicAPI)
}
func (a *GitLabAdapter) Configured() bool             { return true }
func (a *GitLabAdapter) MinInterval() time.Duration   { return 0 }
func (a *GitLabAdapter) Healthcheck(context.Context) bool { return true }
func (a *GitLabAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	page := req.Cursor
	if page == "" {
		page = "1"
	}
	headers := map[string]string{}
	if a.token != "" {
		headers["PRIVATE-TOKEN"] = a.token
	}
	var items []struct {
		ID                int64    `json:"id"`
		Name              string   `json:"name"`
		PathWithNamespace string   `json:"path_with_namespace"`
		WebURL            string   `json:"web_url"`
		Description       string   `json:"description"`
		StarCount         int      `json:"star_count"`
		ForksCount        int      `json:"forks_count"`
		Topics            []string `json:"topics"`
		LastActivityAt    string   `json:"last_activity_at"`
		Namespace         struct {
			FullPath string `json:"full_path"`
		} `json:"namespace"`
	}
	if err := a.http.GetJSON(ctx, "https://gitlab.com/api/v4/projects", url.Values{
		"search": {req.Query}, "simple": {"true"}, "order_by": {"star_count"}, "sort": {"desc"},
		"per_page": {strconv.Itoa(req.MaxResults)}, "page": {page},
	}, headers, &items); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(items))
	for _, it := range items {
		title := it.PathWithNamespace
		if title == "" {
			title = it.Name
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "gitlab", AdapterID: "gitlab_api", Channel: domain.ChannelAPI,
			ResultType: "repository", Title: title, URL: it.WebURL, Snippet: strPtr(it.Description),
			RetrievedAt: nowUTC(), Authors: []string{it.Namespace.FullPath},
			ExternalIdentifiers: map[string]string{"gitlab_project_id": strconv.FormatInt(it.ID, 10)},
			RawPayload:          map[string]any{"stars": it.StarCount, "forks": it.ForksCount, "topics": it.Topics, "updated_at": it.LastActivityAt},
		})
	}
	return out, nil
}

// --- HackerNews, Bluesky, HuggingFace, EuropePMC, InternetArchive, Core, SemanticScholar, Brave, X, RSSHub ---

type HackerNewsAdapter struct{ http *HTTPHelper }

func NewHackerNewsAdapter() *HackerNewsAdapter {
	return &HackerNewsAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil)}
}
func (a *HackerNewsAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("hacker_news", "hacker_news_algolia", domain.CategoryCommunity, domain.ChannelAPI, "hn_algolia", []string{"story", "comment", "author"}, false, true, false, 3, domain.ReliabilityPublicAPI)
}
func (a *HackerNewsAdapter) Configured() bool             { return true }
func (a *HackerNewsAdapter) MinInterval() time.Duration   { return 0 }
func (a *HackerNewsAdapter) Healthcheck(context.Context) bool { return true }
func (a *HackerNewsAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	page := req.Cursor
	if page == "" {
		page = "0"
	}
	var payload struct {
		Hits []struct {
			ObjectID    string `json:"objectID"`
			Title       string `json:"title"`
			StoryTitle  string `json:"story_title"`
			StoryText   string `json:"story_text"`
			CreatedAt   string `json:"created_at"`
			Author      string `json:"author"`
			URL         string `json:"url"`
			Points      int    `json:"points"`
			NumComments int    `json:"num_comments"`
		} `json:"hits"`
	}
	if err := a.http.GetJSON(ctx, "https://hn.algolia.com/api/v1/search", url.Values{
		"query": {req.Query}, "hitsPerPage": {strconv.Itoa(req.MaxResults)}, "page": {page}, "tags": {"story"},
	}, nil, &payload); err != nil {
		return nil, err
	}
	en := "en"
	out := make([]domain.SearchResult, 0, len(payload.Hits))
	for _, it := range payload.Hits {
		title := it.Title
		if title == "" {
			title = it.StoryTitle
		}
		if it.ObjectID == "" || title == "" {
			continue
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "hacker_news", AdapterID: "hacker_news_algolia", Channel: domain.ChannelAPI,
			ResultType: "discussion", Title: title, URL: "https://news.ycombinator.com/item?id=" + it.ObjectID,
			OriginalLanguage: &en, Snippet: strPtr(it.StoryText), PublishedAt: parseISODate(it.CreatedAt),
			RetrievedAt: nowUTC(), Authors: []string{it.Author},
			ExternalIdentifiers: map[string]string{"hn_item_id": it.ObjectID},
			RawPayload:          map[string]any{"outbound_url": it.URL, "points": it.Points, "comments": it.NumComments},
		})
	}
	return out, nil
}

type BlueskyAdapter struct{ http *HTTPHelper }

func NewBlueskyAdapter() *BlueskyAdapter {
	return &BlueskyAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil)}
}
func (a *BlueskyAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("bluesky", "bluesky_public_api", domain.CategoryCommunity, domain.ChannelAPI, "atproto_public_api", []string{"post", "author", "conversation"}, false, false, false, 2, domain.ReliabilityPublicAPI)
}
func (a *BlueskyAdapter) Configured() bool             { return true }
func (a *BlueskyAdapter) MinInterval() time.Duration   { return 0 }
func (a *BlueskyAdapter) Healthcheck(context.Context) bool { return true }
func (a *BlueskyAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	params := url.Values{"q": {req.Query}, "limit": {strconv.Itoa(req.MaxResults)}}
	if req.Cursor != "" {
		params.Set("cursor", req.Cursor)
	}
	var payload struct {
		Posts []struct {
			URI         string `json:"uri"`
			IndexedAt   string `json:"indexedAt"`
			ReplyCount  int    `json:"replyCount"`
			RepostCount int    `json:"repostCount"`
			LikeCount   int    `json:"likeCount"`
			Record      struct {
				Text      string   `json:"text"`
				Langs     []string `json:"langs"`
				CreatedAt string   `json:"createdAt"`
			} `json:"record"`
			Author struct {
				Handle      string `json:"handle"`
				DisplayName string `json:"displayName"`
			} `json:"author"`
		} `json:"posts"`
	}
	if err := a.http.GetJSON(ctx, "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts", params, nil, &payload); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.Posts))
	for _, it := range payload.Posts {
		if it.Author.Handle == "" || !strings.Contains(it.URI, "/") {
			continue
		}
		rkey := it.URI[strings.LastIndex(it.URI, "/")+1:]
		snippet := it.Record.Text
		titleText := snippet
		if len(titleText) > 140 {
			titleText = truncateUTF8(titleText,140)
		}
		if titleText == "" {
			titleText = "Bluesky post"
		}
		var lang *string
		if len(it.Record.Langs) > 0 {
			l := it.Record.Langs[0]
			lang = &l
		}
		pub := parseISODate(it.Record.CreatedAt)
		if pub == nil {
			pub = parseISODate(it.IndexedAt)
		}
		author := it.Author.DisplayName
		if author == "" {
			author = it.Author.Handle
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "bluesky", AdapterID: "bluesky_public_api", Channel: domain.ChannelAPI,
			ResultType: "social_post", Title: fmt.Sprintf("@%s: %s", it.Author.Handle, titleText),
			URL: fmt.Sprintf("https://bsky.app/profile/%s/post/%s", it.Author.Handle, rkey),
			OriginalLanguage: lang, Snippet: strPtr(snippet), PublishedAt: pub, RetrievedAt: nowUTC(),
			Authors: []string{author}, ExternalIdentifiers: map[string]string{"at_uri": it.URI},
			RawPayload: map[string]any{"reply_count": it.ReplyCount, "repost_count": it.RepostCount, "like_count": it.LikeCount},
		})
	}
	return out, nil
}

type HuggingFaceAdapter struct{ http *HTTPHelper }

func NewHuggingFaceAdapter() *HuggingFaceAdapter {
	return &HuggingFaceAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil)}
}
func (a *HuggingFaceAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("huggingface", "huggingface_hub_api", domain.CategoryCode, domain.ChannelAPI, "huggingface_hub", []string{"model", "repository", "model_card"}, false, false, false, 3, domain.ReliabilityPublicAPI)
}
func (a *HuggingFaceAdapter) Configured() bool             { return true }
func (a *HuggingFaceAdapter) MinInterval() time.Duration   { return 0 }
func (a *HuggingFaceAdapter) Healthcheck(context.Context) bool { return true }
func (a *HuggingFaceAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	var items []struct {
		ID           string   `json:"id"`
		ModelID      string   `json:"modelId"`
		Description  string   `json:"description"`
		PipelineTag  string   `json:"pipeline_tag"`
		Downloads    int      `json:"downloads"`
		Likes        int      `json:"likes"`
		LastModified string   `json:"lastModified"`
		Tags         []string `json:"tags"`
		CardData     struct {
			Description string `json:"description"`
		} `json:"cardData"`
	}
	if err := a.http.GetJSON(ctx, "https://huggingface.co/api/models", url.Values{
		"search": {req.Query}, "limit": {strconv.Itoa(req.MaxResults)}, "sort": {"downloads"}, "direction": {"-1"}, "full": {"true"},
	}, nil, &items); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(items))
	for _, it := range items {
		mid := it.ModelID
		if mid == "" {
			mid = it.ID
		}
		if mid == "" {
			continue
		}
		desc := it.CardData.Description
		if desc == "" {
			desc = it.Description
		}
		authors := []string{}
		if idx := strings.Index(mid, "/"); idx > 0 {
			authors = append(authors, mid[:idx])
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "huggingface", AdapterID: "huggingface_hub_api", Channel: domain.ChannelAPI,
			ResultType: "model_repository", Title: mid, URL: "https://huggingface.co/" + mid,
			Snippet: strPtr(desc), RetrievedAt: nowUTC(), Authors: authors,
			ExternalIdentifiers: map[string]string{"huggingface_model": mid},
			RawPayload:          map[string]any{"pipeline_tag": it.PipelineTag, "downloads": it.Downloads, "likes": it.Likes, "last_modified": it.LastModified, "tags": it.Tags},
		})
	}
	return out, nil
}

type EuropePmcAdapter struct{ http *HTTPHelper }

func NewEuropePmcAdapter() *EuropePmcAdapter {
	return &EuropePmcAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil)}
}
func (a *EuropePmcAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("europe_pmc", "europe_pmc_api", domain.CategoryAcademic, domain.ChannelAPI, "europe_pmc", []string{"paper", "biomedical", "full_text", "citation"}, false, true, false, 3, domain.ReliabilityPublicAPI)
}
func (a *EuropePmcAdapter) Configured() bool             { return true }
func (a *EuropePmcAdapter) MinInterval() time.Duration   { return 0 }
func (a *EuropePmcAdapter) Healthcheck(context.Context) bool { return true }
func (a *EuropePmcAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	cursor := req.Cursor
	if cursor == "" {
		cursor = "*"
	}
	var payload struct {
		ResultList struct {
			Result []struct {
				ID           string `json:"id"`
				Source       string `json:"source"`
				PMID         string `json:"pmid"`
				PMCID        string `json:"pmcid"`
				DOI          string `json:"doi"`
				Title        string `json:"title"`
				AbstractText string `json:"abstractText"`
				AuthorString string `json:"authorString"`
				FirstPubDate string `json:"firstPublicationDate"`
				JournalTitle string `json:"journalTitle"`
				CitedByCount int    `json:"citedByCount"`
				IsOpenAccess string `json:"isOpenAccess"`
				InEPMC       string `json:"inEPMC"`
			} `json:"result"`
		} `json:"resultList"`
	}
	if err := a.http.GetJSON(ctx, "https://www.ebi.ac.uk/europepmc/webservices/rest/search", url.Values{
		"query": {req.Query}, "format": {"json"}, "pageSize": {strconv.Itoa(req.MaxResults)}, "cursorMark": {cursor}, "resultType": {"core"},
	}, nil, &payload); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.ResultList.Result))
	for _, it := range payload.ResultList.Result {
		id := it.PMCID
		if id == "" {
			id = it.PMID
		}
		if id == "" {
			id = it.ID
		}
		if id == "" {
			continue
		}
		src := it.Source
		if src == "" {
			src = "MED"
		}
		authors := []string{}
		for _, n := range strings.Split(it.AuthorString, ",") {
			if t := strings.TrimSpace(n); t != "" {
				authors = append(authors, t)
			}
		}
		ext := map[string]string{}
		if it.DOI != "" {
			ext["doi"] = it.DOI
		}
		if it.PMID != "" {
			ext["pmid"] = it.PMID
		}
		if it.PMCID != "" {
			ext["pmcid"] = it.PMCID
		}
		title := it.Title
		if title == "" {
			title = "Untitled biomedical paper"
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "europe_pmc", AdapterID: "europe_pmc_api", Channel: domain.ChannelAPI,
			ResultType: "paper", Title: title, URL: fmt.Sprintf("https://europepmc.org/article/%s/%s", src, id),
			Snippet: strPtr(it.AbstractText), PublishedAt: parseISODate(it.FirstPubDate), RetrievedAt: nowUTC(),
			Authors: authors, ExternalIdentifiers: ext,
			RawPayload: map[string]any{"journal": it.JournalTitle, "cited_by_count": it.CitedByCount, "open_access": it.IsOpenAccess, "full_text": it.InEPMC},
		})
	}
	return out, nil
}

type InternetArchiveAdapter struct{ http *HTTPHelper }

func NewInternetArchiveAdapter() *InternetArchiveAdapter {
	return &InternetArchiveAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil)}
}
func (a *InternetArchiveAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("internet_archive", "internet_archive_api", domain.CategoryWeb, domain.ChannelAPI, "internet_archive_advanced_search", []string{"archive", "historical_document", "media", "metadata"}, false, false, false, 2, domain.ReliabilityPublicAPI)
}
func (a *InternetArchiveAdapter) Configured() bool             { return true }
func (a *InternetArchiveAdapter) MinInterval() time.Duration   { return 0 }
func (a *InternetArchiveAdapter) Healthcheck(context.Context) bool { return true }
func (a *InternetArchiveAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	page := req.Cursor
	if page == "" {
		page = "1"
	}
	params := url.Values{
		"q":      {req.Query},
		"fl[]":   {"identifier", "title", "description", "creator", "date", "mediatype"},
		"rows":   {strconv.Itoa(req.MaxResults)},
		"page":   {page},
		"output": {"json"},
	}
	var payload struct {
		Response struct {
			Docs []struct {
				Identifier  string `json:"identifier"`
				Title       string `json:"title"`
				Description any    `json:"description"`
				Creator     any    `json:"creator"`
				Date        string `json:"date"`
				MediaType   string `json:"mediatype"`
			} `json:"docs"`
		} `json:"response"`
	}
	if err := a.http.GetJSON(ctx, "https://archive.org/advancedsearch.php", params, nil, &payload); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.Response.Docs))
	for _, it := range payload.Response.Docs {
		if it.Identifier == "" {
			continue
		}
		title := it.Title
		if title == "" {
			title = it.Identifier
		}
		desc := ""
		switch v := it.Description.(type) {
		case string:
			desc = v
		case []any:
			parts := make([]string, 0, len(v))
			for _, x := range v {
				parts = append(parts, fmt.Sprint(x))
			}
			desc = strings.Join(parts, " ")
		}
		if len(desc) > 2000 {
			desc = truncateUTF8(desc,2000)
		}
		authors := []string{}
		switch v := it.Creator.(type) {
		case string:
			authors = append(authors, v)
		case []any:
			for _, x := range v {
				authors = append(authors, fmt.Sprint(x))
			}
		}
		rtype := it.MediaType
		if rtype == "" {
			rtype = "archive_item"
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "internet_archive", AdapterID: "internet_archive_api", Channel: domain.ChannelAPI,
			ResultType: rtype, Title: title, URL: "https://archive.org/details/" + url.PathEscape(it.Identifier),
			Snippet: strPtr(desc), PublishedAt: parseISODate(it.Date), RetrievedAt: nowUTC(),
			Authors: authors, ExternalIdentifiers: map[string]string{"internet_archive": it.Identifier},
			RawPayload: map[string]any{"media_type": it.MediaType},
		})
	}
	return out, nil
}

type CoreAdapter struct {
	http   *HTTPHelper
	apiKey string
}

func NewCoreAdapter(apiKey string) *CoreAdapter {
	return &CoreAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil), apiKey: apiKey}
}
func (a *CoreAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("core", "core_api", domain.CategoryAcademic, domain.ChannelAPI, "core", []string{"paper", "full_text"}, true, false, false, 2, domain.ReliabilityCredentialedAPI)
}
func (a *CoreAdapter) Configured() bool             { return a.apiKey != "" }
func (a *CoreAdapter) MinInterval() time.Duration   { return 0 }
func (a *CoreAdapter) Healthcheck(context.Context) bool { return a.Configured() }
func (a *CoreAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if a.apiKey == "" {
		return nil, NewProviderError("NOT_CONFIGURED", "CORE API key is not configured", false)
	}
	offset := req.Cursor
	if offset == "" {
		offset = "0"
	}
	body, _ := json.Marshal(map[string]string{"q": req.Query})
	raw, _, err := a.http.DoRequest(ctx, "POST", "https://api.core.ac.uk/v3/search/works",
		url.Values{"limit": {strconv.Itoa(req.MaxResults)}, "offset": {offset}},
		map[string]string{"Authorization": "Bearer " + a.apiKey, "Content-Type": "application/json"},
		bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	var payload struct {
		Results []struct {
			ID          any      `json:"id"`
			Title       string   `json:"title"`
			Abstract    string   `json:"abstract"`
			DownloadURL string   `json:"downloadUrl"`
			FulltextURL []string `json:"sourceFulltextUrls"`
			DOI         string   `json:"doi"`
			Year        int      `json:"yearPublished"`
			Authors     []struct {
				Name string `json:"name"`
			} `json:"authors"`
		} `json:"results"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, NewProviderError("INVALID_RESPONSE", err.Error(), false)
	}
	out := make([]domain.SearchResult, 0, len(payload.Results))
	for _, it := range payload.Results {
		u := it.DownloadURL
		if u == "" && len(it.FulltextURL) > 0 {
			u = it.FulltextURL[0]
		}
		if u == "" {
			u = fmt.Sprintf("https://core.ac.uk/works/%v", it.ID)
		}
		authors := make([]string, 0, len(it.Authors))
		for _, au := range it.Authors {
			authors = append(authors, au.Name)
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "core", AdapterID: "core_api", Channel: domain.ChannelAPI,
			ResultType: "paper", Title: it.Title, URL: u, Snippet: strPtr(it.Abstract), RetrievedAt: nowUTC(),
			Authors: authors, ExternalIdentifiers: map[string]string{"core": fmt.Sprint(it.ID)},
			RawPayload: map[string]any{"doi": it.DOI, "year": it.Year},
		})
	}
	return out, nil
}

type SemanticScholarAdapter struct {
	http   *HTTPHelper
	apiKey string
}

func NewSemanticScholarAdapter(apiKey string) *SemanticScholarAdapter {
	return &SemanticScholarAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil), apiKey: apiKey}
}
func (a *SemanticScholarAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("semantic_scholar", "semantic_scholar_api", domain.CategoryAcademic, domain.ChannelAPI, "semantic_scholar", []string{"paper", "author", "citation"}, true, false, false, 1, domain.ReliabilityCredentialedAPI)
}
func (a *SemanticScholarAdapter) Configured() bool             { return a.apiKey != "" }
func (a *SemanticScholarAdapter) MinInterval() time.Duration   { return 1100 * time.Millisecond }
func (a *SemanticScholarAdapter) Healthcheck(context.Context) bool { return a.Configured() }
func (a *SemanticScholarAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if a.apiKey == "" {
		return nil, NewProviderError("NOT_CONFIGURED", "Semantic Scholar API key is not configured", false)
	}
	offset := req.Cursor
	if offset == "" {
		offset = "0"
	}
	var payload struct {
		Data []struct {
			PaperID         string            `json:"paperId"`
			Title           string            `json:"title"`
			Abstract        string            `json:"abstract"`
			URL             string            `json:"url"`
			PublicationDate string            `json:"publicationDate"`
			CitationCount   int               `json:"citationCount"`
			ExternalIDs     map[string]string `json:"externalIds"`
			Authors         []struct {
				Name string `json:"name"`
			} `json:"authors"`
		} `json:"data"`
	}
	if err := a.http.GetJSON(ctx, "https://api.semanticscholar.org/graph/v1/paper/search", url.Values{
		"query": {req.Query}, "limit": {strconv.Itoa(req.MaxResults)}, "offset": {offset},
		"fields": {"paperId,title,abstract,url,authors,year,publicationDate,externalIds,citationCount,openAccessPdf"},
	}, map[string]string{"x-api-key": a.apiKey}, &payload); err != nil {
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.Data))
	for _, it := range payload.Data {
		u := it.URL
		if u == "" && it.PaperID != "" {
			u = "https://www.semanticscholar.org/paper/" + it.PaperID
		}
		if u == "" {
			continue
		}
		authors := make([]string, 0, len(it.Authors))
		for _, au := range it.Authors {
			authors = append(authors, au.Name)
		}
		ext := map[string]string{}
		if it.PaperID != "" {
			ext["semantic_scholar"] = it.PaperID
		}
		if doi := it.ExternalIDs["DOI"]; doi != "" {
			ext["doi"] = doi
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "semantic_scholar", AdapterID: "semantic_scholar_api", Channel: domain.ChannelAPI,
			ResultType: "paper", Title: it.Title, URL: u, Snippet: strPtr(it.Abstract),
			PublishedAt: parseISODate(it.PublicationDate), RetrievedAt: nowUTC(), Authors: authors,
			ExternalIdentifiers: ext, RawPayload: map[string]any{"citation_count": it.CitationCount},
		})
	}
	return out, nil
}

type BraveAPIAdapter struct {
	http     *HTTPHelper
	apiKey   string
	fallback ProviderAdapter
}

func NewBraveAPIAdapter(apiKey string, fallback ProviderAdapter) *BraveAPIAdapter {
	return &BraveAPIAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil), apiKey: apiKey, fallback: fallback}
}
func (a *BraveAPIAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("brave", "brave_api", domain.CategoryWeb, domain.ChannelAPI, "brave", []string{"web"}, true, true, true, 5, domain.ReliabilityCredentialedAPI)
}
func (a *BraveAPIAdapter) Configured() bool             { return a.apiKey != "" }
func (a *BraveAPIAdapter) MinInterval() time.Duration   { return 0 }
func (a *BraveAPIAdapter) Healthcheck(context.Context) bool { return a.Configured() }
func (a *BraveAPIAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if a.apiKey == "" {
		return nil, NewProviderError("NOT_CONFIGURED", "Brave Search API key is not configured", false)
	}
	q := req.Query
	if req.Domain != "" {
		q += " site:" + req.Domain
	}
	count := req.MaxResults
	if count > 20 {
		count = 20
	}
	offset := req.Cursor
	if offset == "" {
		offset = "0"
	}
	lang := req.Language
	if lang == "" {
		lang = "en"
	}
	var payload struct {
		Web struct {
			Results []struct {
				Title       string `json:"title"`
				URL         string `json:"url"`
				Description string `json:"description"`
				Age         string `json:"age"`
			} `json:"results"`
		} `json:"web"`
	}
	err := a.http.GetJSON(ctx, "https://api.search.brave.com/res/v1/web/search", url.Values{
		"q": {q}, "count": {strconv.Itoa(count)}, "offset": {offset}, "search_lang": {lang}, "safesearch": {"moderate"},
	}, map[string]string{"X-Subscription-Token": a.apiKey}, &payload)
	if err != nil {
		if a.fallback != nil {
			return a.fallback.Search(ctx, req)
		}
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.Web.Results))
	for _, it := range payload.Web.Results {
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "brave", AdapterID: "brave_api", Channel: domain.ChannelAPI,
			ResultType: "web_page", Title: it.Title, URL: it.URL, OriginalLanguage: strPtr(req.Language),
			Snippet: strPtr(it.Description), RetrievedAt: nowUTC(), Authors: []string{},
			ExternalIdentifiers: map[string]string{}, RawPayload: map[string]any{"age": it.Age},
		})
	}
	return out, nil
}

type XAPIAdapter struct {
	http        *HTTPHelper
	bearerToken string
	fallback    ProviderAdapter
}

func NewXAPIAdapter(bearerToken string, fallback ProviderAdapter) *XAPIAdapter {
	return &XAPIAdapter{http: NewHTTPHelper("OmniSearch/0.4.2", 12*time.Second, false, 2, nil), bearerToken: bearerToken, fallback: fallback}
}
func (a *XAPIAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("x", "x_api", domain.CategoryCommunity, domain.ChannelAPI, "x_api_v2", []string{"post", "author", "conversation", "recent"}, true, true, false, 2, domain.ReliabilityCredentialedAPI)
}
func (a *XAPIAdapter) Configured() bool             { return a.bearerToken != "" }
func (a *XAPIAdapter) MinInterval() time.Duration   { return 0 }
func (a *XAPIAdapter) Healthcheck(context.Context) bool { return a.Configured() }
func (a *XAPIAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if a.bearerToken == "" {
		return nil, NewProviderError("NOT_CONFIGURED", "X API bearer token is not configured", false)
	}
	maxRes := req.MaxResults
	if maxRes < 10 {
		maxRes = 10
	}
	if maxRes > 100 {
		maxRes = 100
	}
	var payload struct {
		Data []struct {
			ID        string `json:"id"`
			Text      string `json:"text"`
			AuthorID  string `json:"author_id"`
			Lang      string `json:"lang"`
			CreatedAt string `json:"created_at"`
		} `json:"data"`
		Includes struct {
			Users []struct {
				ID       string `json:"id"`
				Username string `json:"username"`
				Name     string `json:"name"`
			} `json:"users"`
		} `json:"includes"`
	}
	err := a.http.GetJSON(ctx, "https://api.x.com/2/tweets/search/recent", url.Values{
		"query": {req.Query}, "max_results": {strconv.Itoa(maxRes)},
		"expansions": {"author_id"}, "tweet.fields": {"created_at,lang,public_metrics,conversation_id,author_id"}, "user.fields": {"username,name,verified"},
	}, map[string]string{"Authorization": "Bearer " + a.bearerToken}, &payload)
	if err != nil {
		if a.fallback != nil {
			return a.fallback.Search(ctx, req)
		}
		return nil, err
	}
	users := map[string]struct{ Username, Name string }{}
	for _, u := range payload.Includes.Users {
		users[u.ID] = struct{ Username, Name string }{u.Username, u.Name}
	}
	out := make([]domain.SearchResult, 0, len(payload.Data))
	for _, it := range payload.Data {
		if it.ID == "" {
			continue
		}
		u := users[it.AuthorID]
		uname := u.Username
		if uname == "" {
			uname = "i"
		}
		aname := u.Name
		if aname == "" {
			aname = uname
		}
		tShort := it.Text
		if len(tShort) > 140 {
			tShort = truncateUTF8(tShort,140)
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "x", AdapterID: "x_api", Channel: domain.ChannelAPI,
			ResultType: "social_post", Title: fmt.Sprintf("@%s: %s", uname, tShort),
			URL: fmt.Sprintf("https://x.com/%s/status/%s", uname, it.ID),
			OriginalLanguage: strPtr(it.Lang), Snippet: strPtr(it.Text), PublishedAt: parseISODate(it.CreatedAt),
			RetrievedAt: nowUTC(), Authors: []string{aname}, ExternalIdentifiers: map[string]string{"x_post_id": it.ID},
			RawPayload: map[string]any{},
		})
	}
	return out, nil
}

// --- RSSHub ---

type RSSHubAdapter struct {
	http    *HTTPHelper
	baseURL string
	routes  []string
}

func NewRSSHubAdapter(baseURL string, routes []string) *RSSHubAdapter {
	return &RSSHubAdapter{
		http:    NewHTTPHelper("OmniSearch/0.4.2", 15*time.Second, false, 1, nil),
		baseURL: strings.TrimRight(baseURL, "/") + "/",
		routes:  routes,
	}
}
func (a *RSSHubAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("rsshub", "rsshub_local", domain.CategoryWeb, domain.ChannelAPI, "rsshub_local", []string{"feed", "news", "release", "continuous_monitoring"}, false, false, false, 2, domain.ReliabilityPublicAPI)
}
func (a *RSSHubAdapter) Configured() bool           { return len(a.routes) > 0 }
func (a *RSSHubAdapter) MinInterval() time.Duration { return 0 }
func (a *RSSHubAdapter) Healthcheck(ctx context.Context) bool {
	_, err := a.http.GetText(ctx, a.baseURL+"healthz", nil, map[string]string{"Accept": "text/plain"})
	return err == nil
}
func (a *RSSHubAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if len(a.routes) == 0 {
		return nil, NewProviderError("NOT_CONFIGURED", "RSSHub has no configured routes", false)
	}
	terms := strings.Fields(strings.ToLower(req.Query))
	type scored struct {
		score int
		res   domain.SearchResult
	}
	var mu sync.Mutex
	var wg sync.WaitGroup
	cands := []scored{}
	failures := 0
	for _, route := range a.routes {
		wg.Add(1)
		go func(rt string) {
			defer wg.Done()
			feedURL := rt
			if !strings.HasPrefix(rt, "http://") && !strings.HasPrefix(rt, "https://") {
				feedURL = a.baseURL + strings.TrimLeft(rt, "/")
			}
			fCtx, cancel := context.WithTimeout(ctx, 12*time.Second)
			defer cancel()
			text, err := a.http.GetText(fCtx, feedURL, nil, map[string]string{"Accept": "application/rss+xml, application/atom+xml, application/xml"})
			if err != nil {
				mu.Lock()
				failures++
				mu.Unlock()
				return
			}
			items := parseFeedEntries(text, feedURL)
			mu.Lock()
			for _, it := range items {
				hay := strings.ToLower(it.Title + " " + derefStr(it.Snippet))
				sc := 0
				for _, t := range terms {
					if len(t) > 1 && strings.Contains(hay, t) {
						sc++
					}
				}
				if strings.Contains(hay, strings.ToLower(req.Query)) {
					sc += 5
				}
				if len(terms) > 0 && sc == 0 {
					continue
				}
				cands = append(cands, scored{score: sc, res: it})
			}
			mu.Unlock()
		}(route)
	}
	wg.Wait()
	if failures == len(a.routes) {
		return nil, NewProviderError("UPSTREAM_ERROR", "all configured RSSHub routes failed", true)
	}
	sort.Slice(cands, func(i, j int) bool { return cands[i].score > cands[j].score })
	out := make([]domain.SearchResult, 0, req.MaxResults)
	for _, c := range cands {
		out = append(out, c.res)
		if len(out) >= req.MaxResults {
			break
		}
	}
	return out, nil
}

func derefStr(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

func parseFeedEntries(xmlText, feedURL string) []domain.SearchResult {
	var rss struct {
		Channel struct {
			Title string `xml:"title"`
			Items []struct {
				Title       string `xml:"title"`
				Link        string `xml:"link"`
				Description string `xml:"description"`
				PubDate     string `xml:"pubDate"`
				Author      string `xml:"author"`
			} `xml:"item"`
		} `xml:"channel"`
	}
	out := []domain.SearchResult{}
	if xml.Unmarshal([]byte(xmlText), &rss) == nil && len(rss.Channel.Items) > 0 {
		for _, it := range rss.Channel.Items {
			title := strings.Join(strings.Fields(htmlTagRe.ReplaceAllString(html.UnescapeString(it.Title), " ")), " ")
			desc := strings.Join(strings.Fields(htmlTagRe.ReplaceAllString(html.UnescapeString(it.Description), " ")), " ")
			if len(desc) > 2000 {
				desc = truncateUTF8(desc,2000)
			}
			if title == "" || (!strings.HasPrefix(it.Link, "http://") && !strings.HasPrefix(it.Link, "https://")) {
				continue
			}
			authors := []string{}
			if it.Author != "" {
				authors = append(authors, it.Author)
			}
			out = append(out, domain.SearchResult{
				ID: uuid.NewString(), SourceID: "rsshub", AdapterID: "rsshub_local", Channel: domain.ChannelAPI,
				ResultType: "feed_entry", Title: title, URL: it.Link, Snippet: strPtr(desc),
				PublishedAt: parseISODate(it.PubDate), RetrievedAt: nowUTC(), Authors: authors,
				ExternalIdentifiers: map[string]string{},
				RawPayload:          map[string]any{"feed_url": feedURL, "feed_title": rss.Channel.Title},
			})
		}
		return out
	}
	var atom struct {
		Title   string `xml:"title"`
		Entries []struct {
			Title   string `xml:"title"`
			Summary string `xml:"summary"`
			Content string `xml:"content"`
			Updated string `xml:"updated"`
			Link    struct {
				Href string `xml:"href,attr"`
			} `xml:"link"`
		} `xml:"entry"`
	}
	if xml.Unmarshal([]byte(xmlText), &atom) == nil {
		for _, it := range atom.Entries {
			desc := it.Summary
			if desc == "" {
				desc = it.Content
			}
			if it.Title == "" || (!strings.HasPrefix(it.Link.Href, "http://") && !strings.HasPrefix(it.Link.Href, "https://")) {
				continue
			}
			out = append(out, domain.SearchResult{
				ID: uuid.NewString(), SourceID: "rsshub", AdapterID: "rsshub_local", Channel: domain.ChannelAPI,
				ResultType: "feed_entry", Title: strings.TrimSpace(it.Title), URL: it.Link.Href,
				Snippet: strPtr(desc), PublishedAt: parseISODate(it.Updated), RetrievedAt: nowUTC(),
				Authors: []string{}, ExternalIdentifiers: map[string]string{},
				RawPayload: map[string]any{"feed_url": feedURL, "feed_title": atom.Title},
			})
		}
	}
	return out
}

func truncateUTF8(value string,n int)string{
    if len(value)<=n{return value}
    for n>0 && value[n]&0xc0==0x80{n--}
    return value[:n]
}
