package services

import (
	"context"
	"fmt"
	"path/filepath"
	"sync"
	"time"

	"github.com/google/uuid"
	"golang.org/x/sync/errgroup"

	"omnisearch/internal/config"
	"omnisearch/internal/domain"
	"omnisearch/internal/fetchers"
	"omnisearch/internal/jobobject"
	"omnisearch/internal/network"
	"omnisearch/internal/providers"
	"omnisearch/internal/rustcore"
	"omnisearch/internal/security"
	"omnisearch/internal/storage"
)

type ResearchRunReport struct {
	ResearchID       string         `json:"research_id"`
	Status           string         `json:"status"`
	RoundsExecuted   int            `json:"rounds_executed"`
	QueriesExecuted  int            `json:"queries_executed"`
	UniqueResults    int            `json:"unique_results"`
	DocumentsFetched int            `json:"documents_fetched"`
	QualityGatePass  bool           `json:"quality_gate_passed"`
	QualityIssues    []string       `json:"quality_issues"`
	Summary          map[string]int `json:"summary"`
}

type ResearchExecutionService struct {
	active    sync.Map
	repo      *storage.ResearchRepository
	docs      *storage.DocumentRepository
	search    *MultiSourceSearchService
	acq       *DocumentAcquisitionService
	rust      *rustcore.Client
	queryConc int
	acqConc   int
}

func NewResearchExecutionService(
	repo *storage.ResearchRepository,
	docs *storage.DocumentRepository,
	search *MultiSourceSearchService,
	acq *DocumentAcquisitionService,
	rust *rustcore.Client,
	queryConc, acqConc int,
) *ResearchExecutionService {
	if queryConc < 1 {
		queryConc = 8
	}
	if acqConc < 1 {
		acqConc = 6
	}
	return &ResearchExecutionService{
		repo: repo, docs: docs, search: search, acq: acq, rust: rust,
		queryConc: queryConc, acqConc: acqConc,
	}
}

func (s *ResearchExecutionService) PlanIfNeeded(ctx context.Context, researchID string) error {
	task, err := s.repo.Get(ctx, researchID)
	if err != nil {
		return err
	}
	if len(task.SubQuestions) > 0 {
		return nil
	}
	origLang := task.OriginalLanguage
	variants := []rustcore.QueryVariantItem{{Language: origLang, Query: task.Question}}
	if s.rust != nil {
		if analysis, err := s.rust.AnalyzeQuery(ctx, task.Question, origLang, task.Budget.MaxLanguages); err == nil {
			if origLang == "auto" {
				origLang = analysis.Language
			}
			if len(analysis.Variants) > 0 {
				variants = analysis.Variants
			}
		}
	}
	if origLang == "auto" {
		origLang = "en"
	}
	sqID := uuid.NewString()
	apiSources := []string{}
	browserSources := []string{}
	for sid, ch := range s.search.ConfiguredSourceChannels() {
		if ch == domain.ChannelAPI {
			apiSources = append(apiSources, sid)
		} else {
			browserSources = append(browserSources, sid)
		}
	}
	chosen := s.search.SelectDefaultSources(ctx, task.Question, "")
	hasAPI, hasBrowser := false, false
	chMap := s.search.ConfiguredSourceChannels()
	for _, id := range chosen {
		if chMap[id] == domain.ChannelAPI {
			hasAPI = true
		} else if chMap[id] == domain.ChannelBrowser {
			hasBrowser = true
		}
	}
	if !hasAPI && len(apiSources) > 0 {
		chosen = append(chosen, apiSources[0])
	}
	if !hasBrowser && len(browserSources) > 0 {
		chosen = append(chosen, browserSources[0])
	}
	langs := []string{}
	queries := []domain.QueryVariant{}
	for _, v := range variants {
		langs = append(langs, v.Language)
		queries = append(queries, domain.QueryVariant{
			ID: uuid.NewString(), ResearchID: researchID, SubQuestionID: sqID,
			Language: v.Language, Query: v.Query, ExpansionRound: 1,
			Sources: chosen, Purpose: "initial_dual_channel_discovery",
		})
	}
	sq := domain.SubQuestion{
		ID: sqID, ResearchID: researchID, Ordinal: 0,
		Objective: task.Question, TargetLanguages: langs, TargetSources: chosen,
	}
	return s.repo.ApplyPlan(ctx, researchID, origLang, []domain.SubQuestion{sq}, queries)
}

func (s *ResearchExecutionService) Cancel(ctx context.Context, id string) (domain.ResearchTask, error) {
	task, err := s.repo.ChangeStatus(ctx, id, domain.StatusCancelled, nil)
	if err == nil {
		if stop, ok := s.active.Load(id); ok {
			stop.(context.CancelFunc)()
		}
	}
	return task, err
}

func (s *ResearchExecutionService) Execute(ctx context.Context, researchID string) (ResearchRunReport, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	if _, busy := s.active.LoadOrStore(researchID, cancel); busy {
		return ResearchRunReport{}, fmt.Errorf("research already running")
	}
	defer s.active.Delete(researchID)
	task, err := s.repo.Get(ctx, researchID)
	if err != nil {
		return ResearchRunReport{}, err
	}
	if task.Status == domain.StatusDraft {
		if err := s.PlanIfNeeded(ctx, researchID); err != nil {
			return ResearchRunReport{}, err
		}
		task, err = s.repo.Get(ctx, researchID)
		if err != nil {
			return ResearchRunReport{}, err
		}
	}
	if task.Status == domain.StatusPlanned || task.Status == domain.StatusPaused || task.Status == domain.StatusPartial {
		_, err = s.repo.ChangeStatus(ctx, researchID, domain.StatusRunning, nil)
		if err != nil {
			return ResearchRunReport{}, err
		}
	} else if task.Status != domain.StatusRunning {
		return ResearchRunReport{}, fmt.Errorf("cannot execute research task in status %s", task.Status)
	}

	queries, err := s.repo.LoadQueries(ctx, researchID)
	if err != nil {
		return ResearchRunReport{}, err
	}
	pending := []domain.QueryVariant{}
	for _, q := range queries {
		// A query can have both usable results and a failed source.
		if q.Status != "cancelled" && (q.Status != "completed" || q.FailureCount > 0) {
			pending = append(pending, q)
		}
	}

	group, qctx := errgroup.WithContext(ctx)
	group.SetLimit(s.queryConc)
	var mu sync.Mutex
	executed := 0
	failures := []map[string]any{}
	for _, qv := range pending {
		if qctx.Err() != nil {
			break
		}
		group.Go(func() error {
			if err := s.repo.MarkQueryStarted(qctx, qv.ID); err != nil {
				return err
			}
			resp := s.search.Search(qctx, domain.QuickSearchCommand{
				Query:               qv.Query,
				Sources:             qv.Sources,
				Language:            qv.Language,
				MaxResultsPerSource: task.Budget.MaxResultsPerSource,
			})
			if err := s.repo.PersistSearchResponse(qctx, qv.ID, resp); err != nil {
				return err
			}
			mu.Lock()
			executed++
			for _, f := range resp.Failures {
				failures = append(failures, map[string]any{
					"source_id": f.SourceID, "code": f.Code, "message": f.Message,
				})
			}
			mu.Unlock()
			return nil
		})
	}
	if err := group.Wait(); err != nil {
		return ResearchRunReport{}, err
	}
	if err := ctx.Err(); err != nil {
		return ResearchRunReport{}, err
	}

	// Fetch top acquisition candidates concurrently within budget.
	fetchedCount := 0
	acqFailures := []map[string]any{}
	if task.Budget.MaxPagesToFetch > 0 {
		limit := task.Budget.MaxPagesToFetch
		if limit > 12 {
			limit = 12
		}
		cands, err := s.repo.AcquisitionCandidates(ctx, researchID, limit)
		if err != nil {
			return ResearchRunReport{}, err
		}
		asem := make(chan struct{}, s.acqConc)
		var awg sync.WaitGroup
		for _, c := range cands {
			uStr, _ := c["url"].(string)
			resID, _ := c["result_id"].(string)
			if uStr == "" || resID == "" {
				continue
			}
			awg.Add(1)
			asem <- struct{}{}
			go func(targetURL, resultID string) {
				defer awg.Done()
				defer func() { <-asem }()
				if ctx.Err() != nil {
					return
				}
				doc, ferr := s.acq.Fetch(ctx, AcquisitionRequest{URL: targetURL, UseBrowserFallback: boolPtr(false)})
				if ferr == nil {
					_, ferr = s.docs.Store(ctx, doc, researchID, resultID)
				}
				if ferr != nil {
					mu.Lock()
					acqFailures = append(acqFailures, map[string]any{"url": targetURL, "error": ferr.Error()})
					mu.Unlock()
					return
				}

				mu.Lock()
				fetchedCount++
				mu.Unlock()
			}(uStr, resID)
		}
		awg.Wait()
	}

	cov, err := s.repo.EvidenceCoverage(ctx, researchID)
	if err != nil {
		return ResearchRunReport{}, err
	}
	coveredMap := map[string]bool{}
	allChannels := map[string]bool{}
	for sqID, entry := range cov {
		if len(entry["sources"]) >= 2 {
			coveredMap[sqID] = true
		}
		for ch := range entry["channels"] {
			allChannels[ch] = true
		}
	}
	issues := []string{}
	if !allChannels["api"] {
		issues = append(issues, "missing_api_channel")
	}
	if !allChannels["browser"] {
		issues = append(issues, "missing_browser_channel")
	}
	if len(coveredMap) < len(task.SubQuestions) {
		issues = append(issues, "insufficient_independent_sources")
	}
	if task.Budget.MaxPagesToFetch > 0 && fetchedCount == 0 {
		issues = append(issues, "no_documents_acquired")
	}
	passed := len(issues) == 0
	summary := s.repo.SearchSummary(ctx, researchID)
	payload := map[string]any{
		"quality_gate_passed":         passed,
		"quality_issues":              issues,
		"source_failure_breakdown":    failures,
		"acquisition_failure_details": acqFailures,
		"documents_fetched":           fetchedCount,
	}
	finalStatus := domain.StatusCompleted
	if !passed {
		finalStatus = domain.StatusPartial
	}
	if err := s.repo.FinishRound(ctx, task, coveredMap, finalStatus, payload); err != nil {
		return ResearchRunReport{}, err
	}
	return ResearchRunReport{
		ResearchID:       researchID,
		Status:           string(finalStatus),
		RoundsExecuted:   task.CurrentRound + 1,
		QueriesExecuted:  executed,
		UniqueResults:    summary["unique_results"],
		DocumentsFetched: fetchedCount,
		QualityGatePass:  passed,
		QualityIssues:    issues,
		Summary:          summary,
	}, nil
}

func boolPtr(b bool) *bool { return &b }

// Runtime wires together all Go services, Rust core pool, StickyProxy, and optional Sidecar.
type Runtime struct {
	Settings    config.Settings
	Job         *jobobject.Job
	DB          *storage.Database
	Rust        *rustcore.Client
	Proxy       *network.StickyProxyManager
	Sidecar     *fetchers.StealthSidecarClient
	Ego         *fetchers.EgoBrowserFetcher
	SafeHTTP    *fetchers.SafeHTTPFetcher
	Firecrawl   *fetchers.FirecrawlFetcher
	Registry    *providers.SourceRegistry
	Repository  *storage.ResearchRepository
	Documents   *storage.DocumentRepository
	Telemetry   *storage.ProviderTelemetryRepository
	Jobs        *storage.JobQueue
	Maintenance *storage.RuntimeMaintenanceService
	Search      *MultiSourceSearchService
	Acquisition *DocumentAcquisitionService
	SiteMapper  *SiteMapper
	Crawler     *SiteCrawler
	Extractor   *StructuredExtractionService
	Interactor  *PageInteractionService
	Research    *ResearchExecutionService

	workerCancel context.CancelFunc
	workerWG     sync.WaitGroup
}

func BuildRuntime(ctx context.Context, settings config.Settings) (*Runtime, error) {
	job, _ := jobobject.New()
	db, err := storage.Open(settings.DatabaseURL)
	if err != nil {
		_ = job.Close()
		return nil, err
	}
	if err := db.CreateSchema(ctx); err != nil {
		_ = db.Close()
		_ = job.Close()
		return nil, err
	}

	var rustClient *rustcore.Client
	if rc, rerr := rustcore.NewClient(settings.RustCoreBinary, 2, job); rerr == nil {
		rustClient = rc
	}

	var objStore storage.ObjectStore
	if settings.ObjectStoreBackend == "s3" {
		objStore = storage.NewS3ObjectStore(settings.S3Bucket, settings.S3EndpointURL, settings.S3AccessKey, settings.S3SecretKey, settings.S3Region)
	} else {
		if ls, lerr := storage.NewLocalObjectStore(settings.ObjectStorePath); lerr == nil {
			objStore = ls
		}
	}

	proxy := network.NewStickyProxyManager(
		settings.RuntimeDir, settings.ClashVergeConfigDir, settings.MihomoExecutable,
		settings.StickyProxyPort, settings.StickyProxyControllerPort, settings.StickyProxyEnabled, job,
	)
	sidecar := fetchers.NewStealthSidecarClient(
		settings.SidecarPython, settings.WorkDir, settings.SidecarURL, settings.SidecarPort,
		settings.SidecarToken, settings.SidecarIdleSeconds, settings.SidecarDisabled, job,
	)
	ego := fetchers.NewEgoBrowserFetcher(settings.EgoScriptDir, settings.EgoBrowserBinary, job)
	safeHTTP := fetchers.NewSafeHTTPFetcher()
	firecrawl := fetchers.NewFirecrawlFetcher(settings.FirecrawlBaseURL, settings.FirecrawlAPIKey, settings.FirecrawlTimeoutSeconds)

	repo := storage.NewResearchRepository(db, rustClient)
	_ = repo.ReconcileCancelledQueries(ctx)
	docs := storage.NewDocumentRepository(db, objStore, rustClient)
	telemetry := storage.NewProviderTelemetryRepository(db)
	jobs := storage.NewJobQueue(db)
	maint := storage.NewRuntimeMaintenanceService(db, settings.ChromeUserDataDir, settings.RuntimeDir, settings.ObjectStorePath)
	reg := providers.BuildDefaultRegistry()

	openAlex := providers.NewOpenAlexAdapter(settings.OpenAlexAPIKey, settings.PoliteEmail)
	crossref := providers.NewCrossrefAdapter(settings.PoliteEmail)
	proxyResolver := proxy.ProxyURL
	bDeps := providers.BrowserDeps{
		Rust: rustClient, Sidecar: sidecar, Ego: ego, SafeHTTP: safeHTTP,
		Proxy: proxy, ProfileRoot: settings.ChromeUserDataDir, EgoFallback: settings.EgoFallbackEnabled,
	}
	scholarDeps := bDeps
	scholarDeps.IndexFallback = crossref

	braveBrowser := providers.NewBrowserAdapter("brave", "brave_browser", domain.CategoryWeb, "web_page", []string{"web"}, 0, bDeps)
	var braveAdapter providers.ProviderAdapter = braveBrowser
	if settings.BraveSearchAPIKey != "" {
		braveAdapter = providers.NewBraveAPIAdapter(settings.BraveSearchAPIKey, braveBrowser)
	}
	redditBrowser := providers.NewBrowserAdapter("reddit", "reddit_browser", domain.CategoryCommunity, "post", []string{"post", "community"}, 0, bDeps)
	var redditAdapter providers.ProviderAdapter = redditBrowser
	if settings.RedditClientID != "" && settings.RedditClientSecret != "" {
		redditAdapter = providers.NewRedditOAuthAdapter(settings.RedditClientID, settings.RedditClientSecret, settings.RedditUserAgent, redditBrowser)
	}
	xBrowser := providers.NewBrowserAdapter("x", "x_browser", domain.CategoryCommunity, "social_post", []string{"post", "conversation"}, 0, bDeps)
	var xAdapter providers.ProviderAdapter = xBrowser
	if settings.XBearerToken != "" {
		xAdapter = providers.NewXAPIAdapter(settings.XBearerToken, xBrowser)
	}
	ytBrowser := providers.NewBrowserAdapter("youtube", "youtube_browser", domain.CategoryWeb, "video", []string{"video"}, 0, bDeps)
	ytDlp := providers.NewYtDlpYouTubeAdapter(settings.YtDlpBinary, ytBrowser, job)
	var ytAdapter providers.ProviderAdapter = ytDlp
	if settings.YouTubeAPIKey != "" {
		ytAdapter = providers.NewYouTubeDataAPIAdapter(settings.YouTubeAPIKey, ytDlp)
	}

	adapters := []providers.ProviderAdapter{
		providers.NewGitHubAdapter(settings.GitHubToken, proxyResolver),
		providers.NewArxivAdapter(openAlex, proxyResolver),
		crossref,
		openAlex,
		providers.NewStackExchangeAdapter(),
		providers.NewGitLabAdapter(settings.GitLabToken),
		redditAdapter,
		providers.NewCoreAdapter(settings.CoreAPIKey),
		xAdapter,
		providers.NewBlueskyAdapter(),
		providers.NewHackerNewsAdapter(),
		providers.NewHuggingFaceAdapter(),
		providers.NewEuropePmcAdapter(),
		providers.NewRSSHubAdapter(settings.RSSHubBaseURL, settings.RSSHubRouteList()),
		providers.NewInternetArchiveAdapter(),
		providers.NewWikipediaAdapter(proxyResolver),
		providers.NewMdnDocsAdapter(proxyResolver),
		ytAdapter,
		braveAdapter,
		providers.NewBrowserAdapter("google", "google_chrome", domain.CategoryWeb, "web_page", []string{"web"}, 3*time.Second, bDeps),
		providers.NewBrowserAdapter("duckduckgo", "duckduckgo_chrome", domain.CategoryWeb, "web_page", []string{"web"}, 5*time.Second, bDeps),
		providers.NewBrowserAdapter("google_scholar", "google_scholar_chrome", domain.CategoryAcademic, "paper", []string{"paper", "citation"}, time.Second, scholarDeps),
		providers.NewBrowserAdapter("google_patents", "google_patents_chrome", domain.CategoryPatent, "patent", []string{"patent"}, time.Second, bDeps),
	}
	if settings.SemanticScholarAPIKey != "" {
		adapters = append(adapters, providers.NewSemanticScholarAdapter(settings.SemanticScholarAPIKey))
	}

	searchSvc := NewMultiSourceSearchService(
		adapters, rustClient, telemetry,
		func(ctx context.Context, sid string, cmd domain.QuickSearchCommand) ([]domain.SearchResult, error) {
			return repo.RecentExactSearchResults(ctx, sid, cmd, 24)
		},
		settings.SearchAPITimeoutSeconds, settings.SearchBrowserTimeoutSeconds,
		settings.SearchCacheTTLSeconds, settings.SearchCacheMaxEntries, settings.BrowserGlobalConcurrency,
	)
	acqSvc := NewDocumentAcquisitionService(safeHTTP, sidecar, ego, firecrawl, rustClient, filepath.Join(settings.ChromeUserDataDir, "acquisition"), settings.EgoFallbackEnabled)
	mapper := NewSiteMapper(safeHTTP, firecrawl, rustClient)
	crawler := NewSiteCrawler(acqSvc, docs)
	extractor := NewStructuredExtractionService(acqSvc, docs, rustClient, NewModelGateway(settings.ModelBaseURL, settings.ModelName, settings.ModelAPIKey))
	interactor := NewPageInteractionService(ego, sidecar, docs, rustClient, settings.ChromeUserDataDir, settings.EgoFallbackEnabled)
	researchSvc := NewResearchExecutionService(repo, docs, searchSvc, acqSvc, rustClient, settings.ResearchQueryConcurrency, settings.AcquisitionConcurrency)

	return &Runtime{
		Settings: settings, Job: job, DB: db, Rust: rustClient, Proxy: proxy,
		Sidecar: sidecar, Ego: ego, SafeHTTP: safeHTTP, Firecrawl: firecrawl,
		Registry: reg, Repository: repo, Documents: docs, Telemetry: telemetry,
		Jobs: jobs, Maintenance: maint, Search: searchSvc, Acquisition: acqSvc,
		SiteMapper: mapper, Crawler: crawler, Extractor: extractor,
		Interactor: interactor, Research: researchSvc,
	}, nil
}

func (r *Runtime) StartWorker(parent context.Context) {
	ctx, cancel := context.WithCancel(parent)
	r.workerCancel = cancel
	r.workerWG.Add(1)
	go func() {
		defer r.workerWG.Done()
		workerID := "omnisearchd-" + uuid.NewString()[:8]
		ticker := time.NewTicker(1 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				lease, err := r.Jobs.Claim(ctx, workerID, 120)
				if err != nil || lease == nil {
					continue
				}
				if rid, ok := lease.Payload["research_id"].(string); ok && rid != "" {
					hbCtx, hbCancel := context.WithCancel(ctx)
					go func(l *storage.JobLease) {
						ht := time.NewTicker(30 * time.Second)
						defer ht.Stop()
						for {
							select {
							case <-hbCtx.Done():
								return
							case <-ht.C:
								_ = r.Jobs.Heartbeat(hbCtx, l, 120)
							}
						}
					}(lease)
					_, rerr := r.Research.Execute(ctx, rid)
					hbCancel()
					if rerr != nil {
						_ = r.Jobs.Fail(ctx, lease, rerr.Error(), false)
					} else {
						_ = r.Jobs.Complete(ctx, lease)
					}
				} else {
					_ = r.Jobs.Complete(ctx, lease)
				}
			}
		}
	}()
}

func (r *Runtime) RuntimeDiagnostics() map[string]any {
	rustBin := ""
	if r.Rust != nil {
		rustBin = r.Rust.BinaryPath()
	}
	return map[string]any{
		"engine":          "omnisearchd-go-rust",
		"rust_core":       map[string]any{"available": r.Rust != nil, "binary": rustBin},
		"stealth_sidecar": r.Sidecar.Diagnostics(),
		"sticky_proxy":    r.Proxy.Diagnostics(),
		"doh_cache":       security.DoHCacheStats(),
		"search_cache":    r.Search.cacheDiagnostics(),
		"firecrawl":       map[string]any{"configured": r.Firecrawl.Configured(), "target": r.Firecrawl.TargetKind()},
		"ego_browser":     map[string]any{"available": r.Ego.Available()},
	}
}

func (r *Runtime) Close() {
	if r.workerCancel != nil {
		r.workerCancel()
		r.workerWG.Wait()
	}
	if r.Sidecar != nil {
		_ = r.Sidecar.Close()
	}
	if r.Proxy != nil {
		_ = r.Proxy.Close()
	}
	if r.Rust != nil {
		_ = r.Rust.Close()
	}
	if r.DB != nil {
		_ = r.DB.Close()
	}
	if r.Job != nil {
		_ = r.Job.Close()
	}
}
