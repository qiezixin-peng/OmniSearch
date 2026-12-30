package domain

import "time"

const Version = "0.5.3"

type ResearchStatus string

const (
	StatusDraft     ResearchStatus = "draft"
	StatusPlanned   ResearchStatus = "planned"
	StatusRunning   ResearchStatus = "running"
	StatusPaused    ResearchStatus = "paused"
	StatusPartial   ResearchStatus = "partial"
	StatusCompleted ResearchStatus = "completed"
	StatusFailed    ResearchStatus = "failed"
	StatusCancelled ResearchStatus = "cancelled"
)

type Channel string

const (
	ChannelAPI     Channel = "api"
	ChannelBrowser Channel = "browser"
)

type SourceCategory string

const (
	CategoryWeb           SourceCategory = "web"
	CategoryAcademic      SourceCategory = "academic"
	CategoryCode          SourceCategory = "code"
	CategoryDocumentation SourceCategory = "documentation"
	CategoryCommunity     SourceCategory = "community"
	CategoryPatent        SourceCategory = "patent"
)

type SourceRole string

const (
	RoleDiscovery    SourceRole = "discovery"
	RolePrimaryIndex SourceRole = "primary_index"
	RoleCodeHost     SourceRole = "code_host"
	RoleCommunity    SourceRole = "community"
	RoleSpecialist   SourceRole = "specialist"
)

type AdapterReliability string

const (
	ReliabilityPublicAPI         AdapterReliability = "public_api"
	ReliabilityCredentialedAPI   AdapterReliability = "credentialed_api"
	ReliabilitySourceClient      AdapterReliability = "source_client"
	ReliabilityBrowserBestEffort AdapterReliability = "browser_best_effort"
)

type EvidenceLevel string

const (
	EvidenceE1 EvidenceLevel = "E1"
	EvidenceE2 EvidenceLevel = "E2"
	EvidenceE3 EvidenceLevel = "E3"
	EvidenceE4 EvidenceLevel = "E4"
	EvidenceE5 EvidenceLevel = "E5"
)

type ResearchBudget struct {
	MaxRounds              int `json:"max_rounds"`
	MaxSubQuestions        int `json:"max_sub_questions"`
	MaxQueries             int `json:"max_queries"`
	MaxLanguages           int `json:"max_languages"`
	MaxSourcesPerQuery     int `json:"max_sources_per_query"`
	MaxResultsPerSource    int `json:"max_results_per_source"`
	MaxPagesToFetch        int `json:"max_pages_to_fetch"`
	MaxTotalRuntimeMinutes int `json:"max_total_runtime_minutes"`
}

func DefaultResearchBudget() ResearchBudget {
	return ResearchBudget{
		MaxRounds:              5,
		MaxSubQuestions:        30,
		MaxQueries:             120,
		MaxLanguages:           6,
		MaxSourcesPerQuery:     8,
		MaxResultsPerSource:    20,
		MaxPagesToFetch:        200,
		MaxTotalRuntimeMinutes: 60,
	}
}

type SubQuestionCreate struct {
	ID                   string   `json:"id,omitempty"`
	Objective            string   `json:"objective"`
	EvidenceRequirements []string `json:"evidence_requirements"`
	TargetLanguages      []string `json:"target_languages"`
	TargetSources        []string `json:"target_sources"`
	DependsOn            []string `json:"depends_on"`
}

type SubQuestion struct {
	ID                   string   `json:"id"`
	ResearchID           string   `json:"research_id"`
	Ordinal              int      `json:"ordinal"`
	Objective            string   `json:"objective"`
	EvidenceRequirements []string `json:"evidence_requirements"`
	TargetLanguages      []string `json:"target_languages"`
	TargetSources        []string `json:"target_sources"`
	DependsOn            []string `json:"depends_on"`
	Completed            bool     `json:"completed"`
	UnresolvedQuestions  []string `json:"unresolved_questions"`
}

type ResearchCreate struct {
	Question         string              `json:"question"`
	Goal             *string             `json:"goal,omitempty"`
	OriginalLanguage string              `json:"original_language,omitempty"`
	Budget           *ResearchBudget     `json:"budget,omitempty"`
	SubQuestions     []SubQuestionCreate `json:"sub_questions,omitempty"`
}

type ResearchTask struct {
	ID               string         `json:"id"`
	Question         string         `json:"question"`
	Goal             *string        `json:"goal"`
	OriginalLanguage string         `json:"original_language"`
	Status           ResearchStatus `json:"status"`
	Budget           ResearchBudget `json:"budget"`
	CurrentRound     int            `json:"current_round"`
	CreatedAt        time.Time      `json:"created_at"`
	UpdatedAt        time.Time      `json:"updated_at"`
	SubQuestions     []SubQuestion  `json:"sub_questions"`
}

type QueryVariant struct {
	ID              string   `json:"id"`
	ResearchID      string   `json:"research_id"`
	SubQuestionID   string   `json:"sub_question_id"`
	Language        string   `json:"language"`
	Query           string   `json:"query"`
	ExpansionRound  int      `json:"expansion_round"`
	CanonicalTerms  []string `json:"canonical_terms"`
	Sources         []string `json:"sources,omitempty"`
	Purpose         string   `json:"purpose,omitempty"`
	Status          string   `json:"status,omitempty"`
	Attempts        int      `json:"attempts,omitempty"`
	ResultCount     int      `json:"result_count,omitempty"`
	FailureCount    int      `json:"failure_count,omitempty"`
}

type ProviderCapabilities struct {
	SourceID            string             `json:"source_id"`
	AdapterID           string             `json:"adapter_id"`
	Category            SourceCategory     `json:"category"`
	Channel             Channel            `json:"channel"`
	SupportedLanguages  []string           `json:"supported_languages"`
	SearchCapabilities  []string           `json:"search_capabilities"`
	SupportsPagination  bool               `json:"supports_pagination"`
	SupportsDateFilter  bool               `json:"supports_date_filter"`
	SupportsDomainFilter bool              `json:"supports_domain_filter"`
	MaxConcurrency      int                `json:"max_concurrency"`
	RequiresCredentials bool               `json:"requires_credentials"`
	Backend             string             `json:"backend,omitempty"`
	TermsPolicy         *string            `json:"terms_policy,omitempty"`
	ReliabilityClass    AdapterReliability `json:"reliability_class"`
}

type SourceDefinition struct {
	SourceID         string                 `json:"source_id"`
	DisplayName      string                 `json:"display_name"`
	Category         SourceCategory         `json:"category"`
	Role             SourceRole             `json:"role"`
	Priority         int                    `json:"priority"`
	EnabledByDefault bool                   `json:"enabled_by_default"`
	Adapters         []ProviderCapabilities `json:"adapters"`
}

type SearchRequest struct {
	QueryID    string     `json:"query_id"`
	Query      string     `json:"query"`
	Language   string     `json:"language,omitempty"`
	MaxResults int        `json:"max_results"`
	Cursor     string     `json:"cursor,omitempty"`
	DateFrom   *time.Time `json:"date_from,omitempty"`
	DateTo     *time.Time `json:"date_to,omitempty"`
	Domain     string     `json:"domain,omitempty"`
}

type SearchResult struct {
	ID                  string         `json:"id"`
	SourceID            string         `json:"source_id"`
	AdapterID           string         `json:"adapter_id"`
	Channel             Channel        `json:"channel"`
	ResultType          string         `json:"result_type"`
	Title               string         `json:"title"`
	URL                 string         `json:"url"`
	OriginalLanguage    *string        `json:"original_language"`
	Snippet             *string        `json:"snippet"`
	PublishedAt         *time.Time     `json:"published_at"`
	RetrievedAt         time.Time      `json:"retrieved_at"`
	Authors             []string       `json:"authors"`
	ExternalIdentifiers map[string]string `json:"external_identifiers"`
	RawPayload          map[string]any `json:"raw_payload"`
}

type ResearchEvent struct {
	ID         string         `json:"id"`
	ResearchID string         `json:"research_id"`
	EventType  string         `json:"event_type"`
	Sequence   int            `json:"sequence"`
	OccurredAt time.Time      `json:"occurred_at"`
	Payload    map[string]any `json:"payload"`
}

type SourceFailure struct {
	SourceID  string `json:"source_id"`
	AdapterID string `json:"adapter_id"`
	Code      string `json:"code"`
	Message   string `json:"message"`
	Retryable bool   `json:"retryable"`
}

type MergedSearchResult struct {
	CanonicalKey string         `json:"canonical_key"`
	Primary      SearchResult   `json:"primary"`
	Occurrences  []SearchResult `json:"occurrences"`
}

type QuickSearchCommand struct {
	Query               string   `json:"query"`
	Sources             []string `json:"sources,omitempty"`
	SourcesExplicit     bool     `json:"-"`
	StrictWait          bool     `json:"-"`
	Language            string   `json:"language,omitempty"`
	MaxResultsPerSource int      `json:"max_results_per_source,omitempty"`
	Domain              string   `json:"domain,omitempty"`
}

type QuickSearchResponse struct {
	Query    string               `json:"query"`
	Results  []MergedSearchResult `json:"results"`
	Failures []SourceFailure      `json:"failures"`
}

type SourceHealth struct {
	SourceID            string     `json:"source_id"`
	AdapterID           string     `json:"adapter_id"`
	Configured          bool       `json:"configured"`
	Healthy             bool       `json:"healthy"`
	Status              string     `json:"status"`
	CircuitOpen         bool       `json:"circuit_open"`
	ConsecutiveFailures int        `json:"consecutive_failures"`
	LastFailureCode     *string    `json:"last_failure_code"`
	LastError           *string    `json:"last_error"`
	LastSuccessAt       *time.Time `json:"last_success_at"`
	LastFailureAt       *time.Time `json:"last_failure_at"`
}

type AcquiredDocument struct {
	URL             string         `json:"url"`
	FinalURL        string         `json:"final_url"`
	ContentType     *string        `json:"content_type"`
	AcquisitionMode string         `json:"acquisition_mode"`
	Text            string         `json:"text"`
	Pages           []string       `json:"pages"`
	Metadata        map[string]any `json:"metadata"`
}

type StoredDocument struct {
	DocumentID    string  `json:"document_id"`
	VersionID     string  `json:"version_id"`
	ContentHash   string  `json:"content_hash"`
	Chunks        int     `json:"chunks"`
	ReusedVersion bool    `json:"reused_version"`
	ObjectURI     *string `json:"object_uri"`
}

type EvidenceItem struct {
	SourceID      string `json:"source_id"`
	ResultType    string `json:"result_type"`
	URL           string `json:"url"`
	Stance        string `json:"stance,omitempty"`
	ContentLength int    `json:"content_length"`
}

type EvidenceAssessment struct {
	Level   EvidenceLevel `json:"level"`
	Score   float64       `json:"score"`
	Reasons []string      `json:"reasons"`
}

func StrPtr(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}

func StrPtrAlways(s string) *string {
	return &s
}
