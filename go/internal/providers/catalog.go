package providers

import (
	"fmt"
	"sort"

	"omnisearch/internal/domain"
)

type SourceRegistry struct {
	sources map[string]*domain.SourceDefinition
	order   []string
}

func NewSourceRegistry(defs []domain.SourceDefinition) *SourceRegistry {
	r := &SourceRegistry{
		sources: make(map[string]*domain.SourceDefinition, len(defs)),
		order:   make([]string, 0, len(defs)),
	}
	for i := range defs {
		d := defs[i]
		r.sources[d.SourceID] = &d
		r.order = append(r.order, d.SourceID)
	}
	return r
}

func (r *SourceRegistry) Get(sourceID string) (*domain.SourceDefinition, error) {
	if def, ok := r.sources[NormalizeSourceID(sourceID)]; ok {
		return def, nil
	}
	return nil, fmt.Errorf("search source not found: %s", sourceID)
}

func (r *SourceRegistry) List(category, channel string) []domain.SourceDefinition {
	out := make([]domain.SourceDefinition, 0, len(r.order))
	for _, id := range r.order {
		def := *r.sources[id]
		if !def.EnabledByDefault {
			continue
		}
		if category != "" && string(def.Category) != category {
			continue
		}
		if channel != "" {
			matched := false
			for _, a := range def.Adapters {
				if string(a.Channel) == channel {
					matched = true
					break
				}
			}
			if !matched {
				continue
			}
		}
		out = append(out, def)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Priority != out[j].Priority {
			return out[i].Priority < out[j].Priority
		}
		return out[i].SourceID < out[j].SourceID
	})
	return out
}

func makeAdapter(sourceID, adapterID string, cat domain.SourceCategory, ch domain.Channel, backend string, caps []string, creds, dateF, domF bool, conc int, rel domain.AdapterReliability) domain.ProviderCapabilities {
	if conc <= 0 {
		conc = 2
	}
	if rel == "" {
		if ch == domain.ChannelBrowser {
			rel = domain.ReliabilityBrowserBestEffort
		} else if creds {
			rel = domain.ReliabilityCredentialedAPI
		} else {
			rel = domain.ReliabilityPublicAPI
		}
	}
	return domain.ProviderCapabilities{
		SourceID:             sourceID,
		AdapterID:            adapterID,
		Category:             cat,
		Channel:              ch,
		SupportedLanguages:   []string{"*"},
		SearchCapabilities:   caps,
		SupportsPagination:   true,
		SupportsDateFilter:   dateF,
		SupportsDomainFilter: domF,
		MaxConcurrency:       conc,
		RequiresCredentials:  creds,
		Backend:              backend,
		ReliabilityClass:     rel,
	}
}

func BuildDefaultRegistry() *SourceRegistry {
	web := domain.CategoryWeb
	code := domain.CategoryCode
	acad := domain.CategoryAcademic
	comm := domain.CategoryCommunity
	doc := domain.CategoryDocumentation
	pat := domain.CategoryPatent
	defs := []domain.SourceDefinition{
		{SourceID: "keenable", DisplayName: "Keenable", Category: web, Role: domain.RoleDiscovery, Priority: 0, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("keenable", "keenable_api", web, domain.ChannelAPI, "keenable", []string{"web", "news", "documentation"}, false, true, true, 3, domain.ReliabilityPublicAPI),
		}},
		{SourceID: "brave", DisplayName: "Brave Search", Category: web, Role: domain.RoleDiscovery, Priority: 1, EnabledByDefault: false, Adapters: []domain.ProviderCapabilities{
			makeAdapter("brave", "brave_api", web, domain.ChannelAPI, "brave", []string{"web", "news", "images"}, true, true, true, 5, ""),
		}},
		{SourceID: "google", DisplayName: "Google Search", Category: web, Role: domain.RoleDiscovery, Priority: 0, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("google", "google_chrome", web, domain.ChannelBrowser, "patchright_chrome+scrapling_chrome+ego_browser+camoufox", []string{"web", "news", "images"}, false, true, true, 2, ""),
			makeAdapter("google", "google_ego", web, domain.ChannelBrowser, "ego_browser", []string{"web", "news", "images"}, false, true, true, 2, ""),
		}},
		{SourceID: "duckduckgo", DisplayName: "DuckDuckGo", Category: web, Role: domain.RoleDiscovery, Priority: 1, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("duckduckgo", "duckduckgo_chrome", web, domain.ChannelBrowser, "patchright_chrome+scrapling_chrome+camoufox", []string{"web", "news", "images"}, false, true, true, 2, ""),
			makeAdapter("duckduckgo", "duckduckgo_ego", web, domain.ChannelBrowser, "ego_browser", []string{"web", "news", "images"}, false, true, true, 2, ""),
		}},
		{SourceID: "github", DisplayName: "GitHub", Category: code, Role: domain.RoleCodeHost, Priority: 0, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("github", "github_rest", code, domain.ChannelAPI, "github_rest", []string{"repository", "code", "issue", "commit"}, false, true, false, 5, ""),
			makeAdapter("github", "github_ego", code, domain.ChannelBrowser, "ego_browser", []string{"repository", "code", "issue"}, false, false, false, 2, ""),
		}},
		{SourceID: "gitlab", DisplayName: "GitLab", Category: code, Role: domain.RoleCodeHost, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("gitlab", "gitlab_api", code, domain.ChannelAPI, "gitlab", []string{"repository", "code", "issue"}, false, true, false, 2, ""),
		}},
		{SourceID: "huggingface", DisplayName: "Hugging Face Hub", Category: code, Role: domain.RoleCodeHost, Priority: 1, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("huggingface", "huggingface_hub_api", code, domain.ChannelAPI, "huggingface_hub", []string{"model", "repository", "model_card"}, false, false, false, 2, ""),
		}},
		{SourceID: "arxiv", DisplayName: "arXiv", Category: acad, Role: domain.RolePrimaryIndex, Priority: 0, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("arxiv", "arxiv_api", acad, domain.ChannelAPI, "arxiv", []string{"paper", "author", "category"}, false, true, false, 3, ""),
		}},
		{SourceID: "crossref", DisplayName: "Crossref", Category: acad, Role: domain.RolePrimaryIndex, Priority: 0, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("crossref", "crossref_api", acad, domain.ChannelAPI, "crossref", []string{"paper", "doi", "author", "reference"}, false, true, false, 5, ""),
		}},
		{SourceID: "openalex", DisplayName: "OpenAlex", Category: acad, Role: domain.RolePrimaryIndex, Priority: 0, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("openalex", "openalex_api", acad, domain.ChannelAPI, "openalex", []string{"paper", "author", "institution", "citation"}, false, true, false, 5, ""),
		}},
		{SourceID: "semantic_scholar", DisplayName: "Semantic Scholar", Category: acad, Role: domain.RolePrimaryIndex, Priority: 1, EnabledByDefault: false, Adapters: []domain.ProviderCapabilities{
			makeAdapter("semantic_scholar", "semantic_scholar_api", acad, domain.ChannelAPI, "semantic_scholar", []string{"paper", "author", "citation", "recommendation"}, true, true, false, 2, ""),
		}},
		{SourceID: "google_scholar", DisplayName: "Google Scholar", Category: acad, Role: domain.RoleDiscovery, Priority: 1, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("google_scholar", "google_scholar_chrome", acad, domain.ChannelBrowser, "patchright_chrome+scrapling_chrome+ego_browser+camoufox", []string{"paper", "author", "citation"}, false, true, false, 2, ""),
			makeAdapter("google_scholar", "google_scholar_ego", acad, domain.ChannelBrowser, "ego_browser", []string{"paper", "author", "citation"}, false, true, false, 2, ""),
		}},
		{SourceID: "core", DisplayName: "CORE", Category: acad, Role: domain.RolePrimaryIndex, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("core", "core_api", acad, domain.ChannelAPI, "core", []string{"paper", "full_text"}, true, true, false, 2, ""),
		}},
		{SourceID: "europe_pmc", DisplayName: "Europe PMC", Category: acad, Role: domain.RolePrimaryIndex, Priority: 1, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("europe_pmc", "europe_pmc_api", acad, domain.ChannelAPI, "europe_pmc", []string{"paper", "biomedical", "full_text", "citation"}, false, true, false, 2, ""),
		}},
		{SourceID: "stack_exchange", DisplayName: "Stack Exchange", Category: comm, Role: domain.RoleCommunity, Priority: 1, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("stack_exchange", "stack_exchange_api", comm, domain.ChannelAPI, "stack_exchange", []string{"question", "answer", "tag"}, false, true, false, 2, ""),
		}},
		{SourceID: "reddit", DisplayName: "Reddit", Category: comm, Role: domain.RoleCommunity, Priority: 1, EnabledByDefault: false, Adapters: []domain.ProviderCapabilities{
			makeAdapter("reddit", "reddit_oauth2", comm, domain.ChannelAPI, "reddit_oauth2", []string{"post", "comment", "community"}, true, true, false, 2, ""),
			makeAdapter("reddit", "reddit_browser", comm, domain.ChannelBrowser, "patchright_chrome+scrapling_chrome+camoufox+ego_browser", []string{"post", "comment", "community"}, false, false, false, 2, ""),
		}},
		{SourceID: "x", DisplayName: "X", Category: comm, Role: domain.RoleCommunity, Priority: 1, EnabledByDefault: false, Adapters: []domain.ProviderCapabilities{
			makeAdapter("x", "x_api", comm, domain.ChannelAPI, "x_api_v2", []string{"post", "author", "conversation", "recent"}, true, true, false, 2, ""),
			makeAdapter("x", "x_browser", comm, domain.ChannelBrowser, "patchright_chrome+scrapling_chrome+camoufox+ego_browser", []string{"post", "author", "conversation", "recent"}, false, false, false, 2, ""),
		}},
		{SourceID: "hacker_news", DisplayName: "Hacker News", Category: comm, Role: domain.RoleCommunity, Priority: 1, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("hacker_news", "hacker_news_algolia", comm, domain.ChannelAPI, "hn_algolia", []string{"story", "comment", "author"}, false, true, false, 2, ""),
		}},
		{SourceID: "bluesky", DisplayName: "Bluesky", Category: comm, Role: domain.RoleCommunity, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("bluesky", "bluesky_public_api", comm, domain.ChannelAPI, "atproto_public_api", []string{"post", "author", "conversation"}, false, false, false, 2, ""),
		}},
		{SourceID: "bilibili", DisplayName: "Bilibili", Category: comm, Role: domain.RoleSpecialist, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			{SourceID: "bilibili", AdapterID: "bilibili_agent_reach", Category: comm, Channel: domain.ChannelAPI, SupportedLanguages: []string{"*"}, SearchCapabilities: []string{"video", "community", "subtitle"}, SupportsPagination: false, MaxConcurrency: 1, RequiresCredentials: false, Backend: "agent_reach", ReliabilityClass: domain.ReliabilitySourceClient},
		}},
		{SourceID: "v2ex", DisplayName: "V2EX", Category: comm, Role: domain.RoleCommunity, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			{SourceID: "v2ex", AdapterID: "v2ex_agent_reach", Category: comm, Channel: domain.ChannelAPI, SupportedLanguages: []string{"*"}, SearchCapabilities: []string{"post", "comment", "community"}, SupportsPagination: false, MaxConcurrency: 1, RequiresCredentials: false, Backend: "agent_reach", ReliabilityClass: domain.ReliabilitySourceClient},
		}},
		{SourceID: "xiaohongshu", DisplayName: "Xiaohongshu", Category: comm, Role: domain.RoleCommunity, Priority: 2, EnabledByDefault: false, Adapters: []domain.ProviderCapabilities{
			{SourceID: "xiaohongshu", AdapterID: "xiaohongshu_agent_reach", Category: comm, Channel: domain.ChannelAPI, SupportedLanguages: []string{"*"}, SearchCapabilities: []string{"post", "comment", "community"}, SupportsPagination: false, MaxConcurrency: 1, RequiresCredentials: false, Backend: "agent_reach", ReliabilityClass: domain.ReliabilitySourceClient},
		}},
		{SourceID: "xueqiu", DisplayName: "Xueqiu", Category: comm, Role: domain.RoleCommunity, Priority: 2, EnabledByDefault: false, Adapters: []domain.ProviderCapabilities{
			{SourceID: "xueqiu", AdapterID: "xueqiu_agent_reach", Category: comm, Channel: domain.ChannelAPI, SupportedLanguages: []string{"*"}, SearchCapabilities: []string{"finance", "post", "stock"}, SupportsPagination: false, MaxConcurrency: 1, RequiresCredentials: false, Backend: "agent_reach", ReliabilityClass: domain.ReliabilitySourceClient},
		}},
		{SourceID: "rsshub", DisplayName: "RSSHub", Category: web, Role: domain.RoleSpecialist, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("rsshub", "rsshub_local", web, domain.ChannelAPI, "rsshub_local", []string{"feed", "news", "release", "continuous_monitoring"}, false, false, false, 2, ""),
		}},
		{SourceID: "internet_archive", DisplayName: "Internet Archive", Category: web, Role: domain.RoleSpecialist, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("internet_archive", "internet_archive_api", web, domain.ChannelAPI, "internet_archive_advanced_search", []string{"archive", "historical_document", "media", "metadata"}, false, false, false, 2, ""),
		}},
		{SourceID: "youtube", DisplayName: "YouTube", Category: web, Role: domain.RoleSpecialist, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("youtube", "youtube_data_api", web, domain.ChannelAPI, "youtube_data_api_v3", []string{"video", "channel", "first_party_statement"}, true, true, false, 2, ""),
			makeAdapter("youtube", "youtube_yt_dlp", web, domain.ChannelAPI, "yt_dlp", []string{"video", "channel", "first_party_statement"}, false, false, false, 1, domain.ReliabilitySourceClient),
			makeAdapter("youtube", "youtube_browser", web, domain.ChannelBrowser, "patchright_chrome+scrapling_chrome+camoufox+ego_browser", []string{"video", "channel", "first_party_statement"}, false, false, false, 2, ""),
		}},
		{SourceID: "wikipedia", DisplayName: "Wikipedia", Category: doc, Role: domain.RolePrimaryIndex, Priority: 1, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("wikipedia", "wikipedia_api", doc, domain.ChannelAPI, "wikipedia_action_api", []string{"documentation", "encyclopedia", "reference", "multilingual"}, false, false, false, 3, domain.ReliabilityPublicAPI),
		}},
		{SourceID: "mdn", DisplayName: "MDN Web Docs", Category: doc, Role: domain.RolePrimaryIndex, Priority: 1, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("mdn", "mdn_api", doc, domain.ChannelAPI, "mdn_search_api", []string{"documentation", "reference", "web_standards", "api_docs"}, false, false, false, 3, domain.ReliabilityPublicAPI),
		}},
		{SourceID: "google_patents", DisplayName: "Google Patents", Category: pat, Role: domain.RoleSpecialist, Priority: 2, EnabledByDefault: true, Adapters: []domain.ProviderCapabilities{
			makeAdapter("google_patents", "google_patents_chrome", pat, domain.ChannelBrowser, "patchright_chrome+scrapling_chrome+ego_browser+camoufox", []string{"patent", "inventor", "assignee", "citation"}, false, true, false, 2, ""),
			makeAdapter("google_patents", "google_patents_ego", pat, domain.ChannelBrowser, "ego_browser", []string{"patent", "inventor", "assignee", "citation"}, false, true, false, 2, ""),
		}},
	}
	return NewSourceRegistry(defs)
}
