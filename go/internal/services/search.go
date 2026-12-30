package services

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"net/url"
	"os"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	"golang.org/x/sync/singleflight"
	"golang.org/x/time/rate"

	"omnisearch/internal/domain"
	"omnisearch/internal/providers"
	"omnisearch/internal/rustcore"
	"omnisearch/internal/storage"
)

type sourceState struct {
	mu                  sync.Mutex
	consecutiveFailures int
	openUntil           time.Time
	lastFailureCode     string
	lastError           string
	lastSuccessAt       *time.Time
	lastFailureAt       *time.Time
}

type searchOutcome struct {
	keys    []string
	records []domain.SearchResult
	failure *domain.SourceFailure
}

type MultiSourceSearchService struct {
	adapters            map[string]providers.ProviderAdapter
	states              map[string]*sourceState
	limiters            map[string]*rate.Limiter
	sems                map[string]chan struct{}
	browserSem          chan struct{}
	apiTimeout          time.Duration
	browserTimeout      time.Duration
	fastTailTimeout     time.Duration
	cacheTTL            time.Duration
	cacheMaxEntries     int
	rust                *rustcore.Client
	telemetry           *storage.ProviderTelemetryRepository
	staleFallbackLoader func(ctx context.Context, sourceID string, cmd domain.QuickSearchCommand) ([]domain.SearchResult, error)

	cacheMu    sync.Mutex
	cache      map[string]cacheEntry
	cacheStats cacheCounters
	flight     singleflight.Group
}

func NewMultiSourceSearchService(
	adapters []providers.ProviderAdapter,
	rust *rustcore.Client,
	telemetry *storage.ProviderTelemetryRepository,
	staleLoader func(context.Context, string, domain.QuickSearchCommand) ([]domain.SearchResult, error),
	apiTimeoutSec, browserTimeoutSec, cacheTTLSec float64,
	cacheMaxEntries, browserMaxConcurrency int,
) *MultiSourceSearchService {
	if browserMaxConcurrency < 1 {
		browserMaxConcurrency = 2
	}
	if cacheMaxEntries < 1 {
		cacheMaxEntries = 2048
	}
	s := &MultiSourceSearchService{
		adapters:            map[string]providers.ProviderAdapter{},
		states:              map[string]*sourceState{},
		limiters:            map[string]*rate.Limiter{},
		sems:                map[string]chan struct{}{},
		browserSem:          make(chan struct{}, browserMaxConcurrency),
		apiTimeout:          time.Duration(apiTimeoutSec * float64(time.Second)),
		browserTimeout:      time.Duration(browserTimeoutSec * float64(time.Second)),
		fastTailTimeout:     4 * time.Second,
		cacheTTL:            time.Duration(cacheTTLSec * float64(time.Second)),
		cacheMaxEntries:     cacheMaxEntries,
		rust:                rust,
		telemetry:           telemetry,
		staleFallbackLoader: staleLoader,
		cache:               map[string]cacheEntry{},
	}
	if s.apiTimeout <= 0 {
		s.apiTimeout = 20 * time.Second
	}
	if s.browserTimeout <= 0 {
		s.browserTimeout = 35 * time.Second
	}
	for _, a := range adapters {
		caps := a.Capabilities()
		sid := caps.SourceID
		s.adapters[sid] = a
		s.states[sid] = &sourceState{}
		conc := caps.MaxConcurrency
		if conc < 1 {
			conc = 1
		}
		s.sems[sid] = make(chan struct{}, conc)
		if iv := a.MinInterval(); iv > 0 {
			s.limiters[sid] = rate.NewLimiter(rate.Every(iv), 1)
		}
	}
	return s
}

func (s *MultiSourceSearchService) SetFastTailTimeout(d time.Duration) {
	if d < 0 {
		d = 0
	}
	s.fastTailTimeout = d
}

func (s *MultiSourceSearchService) ConfiguredSources() []string {
	out := make([]string, 0, len(s.adapters))
	for sid, a := range s.adapters {
		if a.Configured() {
			out = append(out, sid)
		}
	}
	sort.Strings(out)
	return out
}

func (s *MultiSourceSearchService) ConfiguredSourceChannels() map[string]domain.Channel {
	out := map[string]domain.Channel{}
	for sid, a := range s.adapters {
		if a.Configured() {
			out[sid] = a.Capabilities().Channel
		}
	}
	return out
}

func (s *MultiSourceSearchService) Health(ctx context.Context) []domain.SourceHealth {
	ids := make([]string, 0, len(s.adapters))
	for sid := range s.adapters {
		ids = append(ids, sid)
	}
	sort.Strings(ids)
	out := make([]domain.SourceHealth, 0, len(ids))
	now := time.Now()
	for _, sid := range ids {
		a := s.adapters[sid]
		caps := a.Capabilities()
		st := s.states[sid]
		st.mu.Lock()
		circuitOpen := st.openUntil.After(now)
		consec := st.consecutiveFailures
		lfc := domain.StrPtr(st.lastFailureCode)
		lerr := domain.StrPtr(st.lastError)
		lsa := st.lastSuccessAt
		lfa := st.lastFailureAt
		st.mu.Unlock()
		conf := a.Configured()
		healthy := conf && !circuitOpen
		status := "ready"
		if !conf {
			status = "not_configured"
		} else if circuitOpen {
			status = "circuit_open"
		} else if !a.Healthcheck(ctx) {
			healthy = false
			status = "degraded"
		}
		out = append(out, domain.SourceHealth{
			SourceID:            sid,
			AdapterID:           caps.AdapterID,
			Configured:          conf,
			Healthy:             healthy,
			Status:              status,
			CircuitOpen:         circuitOpen,
			ConsecutiveFailures: consec,
			LastFailureCode:     lfc,
			LastError:           lerr,
			LastSuccessAt:       lsa,
			LastFailureAt:       lfa,
		})
	}
	return out
}

func (s *MultiSourceSearchService) SelectDefaultSources(ctx context.Context, query, domainFilter string) []string {
	configured := s.ConfiguredSources()
	if s.rust != nil {
		if chosen, err := s.rust.SelectDefaultSources(ctx, query, configured, domainFilter); err == nil && len(chosen) > 0 {
			return chosen
		}
	}
	return fallbackSelectDefaultSources(query, configured)
}

func fallbackSelectDefaultSources(query string, configured []string) []string {
	set := map[string]bool{}
	for _, c := range configured {
		set[c] = true
	}
	cand := []string{"keenable", "google", "duckduckgo", "github", "openalex", "crossref", "arxiv"}
	q := strings.ToLower(query)
	if !strings.Contains(q, "github") && !strings.Contains(q, "code") && !strings.Contains(q, "开源") && !strings.Contains(q, "python") && !strings.Contains(q, "rust") && !strings.Contains(q, "go") {
		cand = []string{"keenable", "google", "duckduckgo", "wikipedia"}
	}
	out := []string{}
	for _, id := range cand {
		if set[id] {
			out = append(out, id)
		}
	}
	if len(out) == 0 {
		return configured
	}
	return out
}

func (s *MultiSourceSearchService) Search(ctx context.Context, cmd domain.QuickSearchCommand) domain.QuickSearchResponse {
	if cmd.MaxResultsPerSource <= 0 {
		cmd.MaxResultsPerSource = 10
	}
	if cmd.MaxResultsPerSource > 100 {
		cmd.MaxResultsPerSource = 100
	}
	sources := providers.NormalizeSourceIDs(cmd.Sources)
	if len(sources) == 0 {
		sources = s.SelectDefaultSources(ctx, cmd.Query, cmd.Domain)
	}
	var targetHosts []string
	if s.rust != nil && (cmd.Domain != "" || strings.Contains(strings.ToLower(cmd.Query), "site:")) {
		if h, err := s.rust.ExtractSiteHosts(ctx, cmd.Query, cmd.Domain); err == nil {
			targetHosts = h
		}
	}
	if len(targetHosts) > 0 {
		eligible := []string{}
		for _, sid := range sources {
			a, ok := s.adapters[sid]
			if !ok || a.Capabilities().SupportsDomainFilter {
				eligible = append(eligible, sid)
				continue
			}
			native := providers.NativeSourceHosts[sid]
			matched := false
			for _, h := range targetHosts {
				for _, nh := range native {
					if h == nh || strings.HasSuffix(h, "."+nh) {
						matched = true
					}
				}
			}
			if matched {
				eligible = append(eligible, sid)
			}
		}
		if len(eligible) > 0 {
			sources = eligible
		}
	}

	outcomes := make([]searchOutcome, len(sources))
	hasAPI, hasBrowser := false, false
	isBrowserIdx := make([]bool, len(sources))
	for i, sid := range sources {
		if a, ok := s.adapters[sid]; ok {
			if a.Capabilities().Channel == domain.ChannelBrowser {
				hasBrowser = true
				isBrowserIdx[i] = true
			} else {
				hasAPI = true
			}
		}
	}

	if !cmd.StrictWait && s.fastTailTimeout > 0 && hasAPI && hasBrowser {
		type indexedOutcome struct {
			idx       int
			isBrowser bool
			outcome   searchOutcome
		}
		browserCtx, cancelBrowsers := context.WithCancel(ctx)
		defer cancelBrowsers()
		doneCh := make(chan indexedOutcome, len(sources))
		for i, sid := range sources {
			runCtx := ctx
			if isBrowserIdx[i] {
				runCtx = browserCtx
			}
			go func(idx int, sourceID string, isBrowser bool, c context.Context) {
				oc := s.searchOne(c, sourceID, cmd)
				doneCh <- indexedOutcome{idx: idx, isBrowser: isBrowser, outcome: oc}
			}(i, sid, isBrowserIdx[i], runCtx)
		}

		completed := make([]bool, len(sources))
		remaining := len(sources)
		pendingBrowsers := 0
		for _, b := range isBrowserIdx {
			if b {
				pendingBrowsers++
			}
		}
		apiResultsCount := 0
		apiThreshold := min(5, max(1, cmd.MaxResultsPerSource))
		var tailTimer *time.Timer
		var tailCh <-chan time.Time
		defer func() {
			if tailTimer != nil {
				tailTimer.Stop()
			}
		}()

		tailExpired := false
		for remaining > 0 && !tailExpired {
			select {
			case res := <-doneCh:
				completed[res.idx] = true
				outcomes[res.idx] = res.outcome
				remaining--
				if res.isBrowser {
					pendingBrowsers--
				} else {
					apiResultsCount += len(res.outcome.records)
				}
				if tailTimer == nil && apiResultsCount >= apiThreshold && pendingBrowsers > 0 {
					tailTimer = time.NewTimer(s.fastTailTimeout)
					tailCh = tailTimer.C
				}
			case <-tailCh:
				tailExpired = true
				cancelBrowsers()
			}
		}

		if tailExpired {
			drainTimer := time.NewTimer(150 * time.Millisecond)
		drainLoop:
			for remaining > 0 {
				select {
				case res := <-doneCh:
					if !res.isBrowser || res.outcome.failure == nil || res.outcome.failure.Code != "CANCELLED" {
						completed[res.idx] = true
						outcomes[res.idx] = res.outcome
					}
					remaining--
				case <-drainTimer.C:
					break drainLoop
				}
			}
			drainTimer.Stop()
			for i, sid := range sources {
				if isBrowserIdx[i] && (!completed[i] || (outcomes[i].failure != nil && outcomes[i].failure.Code == "CANCELLED")) {
					adapterID := sid
					if a, ok := s.adapters[sid]; ok {
						adapterID = a.Capabilities().AdapterID
					}
					outcomes[i] = searchOutcome{
						failure: &domain.SourceFailure{
							SourceID:  sid,
							AdapterID: adapterID,
							Code:      "FAST_TAIL_SKIPPED",
							Message:   "skipped slow browser source after fast API results arrived within tail budget",
							Retryable: true,
						},
					}
				}
			}
		}
	} else {
		var wg sync.WaitGroup
		for i, sid := range sources {
			wg.Add(1)
			go func(idx int, sourceID string) {
				defer wg.Done()
				outcomes[idx] = s.searchOne(ctx, sourceID, cmd)
			}(i, sid)
		}
		wg.Wait()
	}

	all := []domain.SearchResult{}
	keys := []string{}
	failures := []domain.SourceFailure{}
	for _, oc := range outcomes {
		all = append(all, oc.records...)
		keys = append(keys, oc.keys...)
		if oc.failure != nil {
			failures = append(failures, *oc.failure)
		}
	}
	return domain.QuickSearchResponse{
		Query:    cmd.Query,
		Results:  mergeByKey(all, keys),
		Failures: failures,
	}
}

func (s *MultiSourceSearchService) searchOne(ctx context.Context, sourceID string, cmd domain.QuickSearchCommand) searchOutcome {
	a, ok := s.adapters[sourceID]
	if !ok {
		s.recordAttempt(ctx, sourceID, "unknown", "unknown", "failure", cmd, "NOT_AVAILABLE", "source has no configured runtime adapter", false, 0, 0)
		return searchOutcome{failure: &domain.SourceFailure{
			SourceID: sourceID, AdapterID: "unknown", Code: "NOT_AVAILABLE", Message: "source has no configured runtime adapter",
		}}
	}
	return s.searchCached(ctx, sourceID, cmd, a)
}

func (s *MultiSourceSearchService) searchUncached(ctx context.Context, sourceID string, cmd domain.QuickSearchCommand, a providers.ProviderAdapter) searchOutcome {
	caps := a.Capabilities()
	st := s.states[sourceID]
	st.mu.Lock()
	if st.openUntil.After(time.Now()) {
		st.mu.Unlock()
		msg := "source is temporarily paused after repeated provider failures"
		s.recordAttempt(ctx, sourceID, caps.AdapterID, string(caps.Channel), "circuit_skip", cmd, "CIRCUIT_OPEN", msg, true, 0, 0)
		return searchOutcome{failure: &domain.SourceFailure{SourceID: sourceID, AdapterID: caps.AdapterID, Code: "CIRCUIT_OPEN", Message: msg, Retryable: true}}
	}
	st.mu.Unlock()

	select {
	case s.sems[sourceID] <- struct{}{}:
		defer func() { <-s.sems[sourceID] }()
	case <-ctx.Done():
		return searchOutcome{failure: &domain.SourceFailure{SourceID: sourceID, AdapterID: caps.AdapterID, Code: "CANCELLED", Message: ctx.Err().Error(), Retryable: true}}
	}

	timeout := s.apiTimeout
	if caps.Channel == domain.ChannelBrowser {
		timeout = s.browserTimeout
	}
	if lim := s.limiters[sourceID]; lim != nil {
		lCtx, lCancel := context.WithTimeout(ctx, timeout)
		err := lim.Wait(lCtx)
		lCancel()
		if err != nil {
			if ctx.Err() != nil {
				return cancelledSearch(sourceID, caps.AdapterID, ctx.Err())
			}
			return searchOutcome{failure: &domain.SourceFailure{SourceID: sourceID, AdapterID: caps.AdapterID, Code: "RATE_LIMITED", Message: err.Error(), Retryable: true}}
		}
	}
	// Waiting for this source must not consume a global browser slot.
	if caps.Channel == domain.ChannelBrowser {
		select {
		case s.browserSem <- struct{}{}:
			defer func() { <-s.browserSem }()
		case <-ctx.Done():
			return searchOutcome{failure: &domain.SourceFailure{SourceID: sourceID, AdapterID: caps.AdapterID, Code: "CANCELLED", Message: ctx.Err().Error(), Retryable: true}}
		}
	}
	queryText := cmd.Query
	if !caps.SupportsDomainFilter && s.rust != nil {
		if rw, err := s.rust.RewriteNativeQuery(ctx, cmd.Query, sourceID); err == nil && rw != "" {
			queryText = rw
		}
	}

	started := time.Now()
	rCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	records, err := a.Search(rCtx, domain.SearchRequest{
		QueryID:    hashQuery(queryText)[:16],
		Query:      queryText,
		Language:   cmd.Language,
		MaxResults: cmd.MaxResultsPerSource,
		Domain:     cmd.Domain,
	})
	latMS := int(time.Since(started).Milliseconds())
	if ctx.Err() != nil {
		return cancelledSearch(sourceID, caps.AdapterID, ctx.Err())
	}
	if err != nil {
		code := "ADAPTER_ERROR"
		retryable := false
		if pe, ok := err.(*providers.ProviderError); ok {
			code = pe.Code
			retryable = pe.Retryable
		} else if rCtx.Err() == context.DeadlineExceeded {
			code = "TIMEOUT"
			retryable = true
		}
		st.mu.Lock()
		st.consecutiveFailures++
		st.lastFailureCode = code
		st.lastError = err.Error()
		now := time.Now().UTC()
		st.lastFailureAt = &now
		if code == "RATE_LIMITED" && st.consecutiveFailures >= 2 {
			st.openUntil = now.Add(2 * time.Minute)
		} else if st.consecutiveFailures >= 3 {
			st.openUntil = now.Add(5 * time.Minute)
		}
		st.mu.Unlock()
		s.recordAttempt(ctx, sourceID, caps.AdapterID, string(caps.Channel), "failure", cmd, code, err.Error(), retryable, latMS, 0)
		fail := &domain.SourceFailure{SourceID: sourceID, AdapterID: caps.AdapterID, Code: code, Message: err.Error(), Retryable: retryable}
		if s.staleFallbackLoader != nil {
			if cached, cerr := s.staleFallbackLoader(ctx, sourceID, cmd); cerr == nil && len(cached) > 0 {
				sf := &domain.SourceFailure{SourceID: sourceID, AdapterID: caps.AdapterID, Code: "STALE_CACHE_USED", Message: err.Error(), Retryable: true}
				s.recordAttempt(ctx, sourceID, caps.AdapterID, string(caps.Channel), "recovered", cmd, "STALE_CACHE_USED", err.Error(), true, latMS, len(cached))
				return searchOutcome{records: cached, failure: sf}
			}
		}
		return searchOutcome{failure: fail}
	}

	fallbackUsed := false
	for _, r := range records {
		if fu, ok := r.RawPayload["fallback_used"].(bool); ok && fu {
			fallbackUsed = true
			break
		}
	}
	now := time.Now().UTC()
	if fallbackUsed {
		st.mu.Lock()
		st.consecutiveFailures = 1
		st.openUntil = time.Time{}
		st.lastFailureCode = "FALLBACK_USED"
		st.lastError = "primary path failed; recovered via fallback"
		st.lastFailureAt = &now
		st.mu.Unlock()
		sf := &domain.SourceFailure{SourceID: sourceID, AdapterID: caps.AdapterID, Code: "FALLBACK_USED", Message: "primary path failed; recovered via fallback", Retryable: true}
		s.recordAttempt(ctx, sourceID, caps.AdapterID, string(caps.Channel), "recovered", cmd, "FALLBACK_USED", sf.Message, true, latMS, len(records))
		return searchOutcome{records: records, failure: sf}
	}
	st.mu.Lock()
	st.consecutiveFailures = 0
	st.openUntil = time.Time{}
	st.lastFailureCode = ""
	st.lastError = ""
	st.lastSuccessAt = &now
	st.mu.Unlock()
	outcome, code, message := "success", "", ""
	if sourceID == "wikipedia" {
		if len(records) == 0 {
			outcome, code, message = "empty", "NO_RESULTS", "Wikipedia returned no matches on this page"
		} else if reason, ok := records[0].RawPayload["retry_reason"].(string); ok {
			outcome, code, message = "recovered", "RETRY_SUCCEEDED", reason
		}
	}
	s.recordAttempt(ctx, sourceID, caps.AdapterID, string(caps.Channel), outcome, cmd, code, message, false, latMS, len(records))
	return searchOutcome{records: records}
}

func (s *MultiSourceSearchService) recordAttempt(ctx context.Context, sourceID, adapterID, channel, outcome string, cmd domain.QuickSearchCommand, code, msg string, retryable bool, latencyMS, count int) {
	if s.telemetry == nil {
		return
	}
	_ = s.telemetry.Record(ctx, storage.AttemptEvent{
		OccurredAt:    time.Now().UTC(),
		SourceID:      sourceID,
		AdapterID:     adapterID,
		Channel:       channel,
		Outcome:       outcome,
		Code:          code,
		Message:       msg,
		Retryable:     retryable,
		LatencyMS:     latencyMS,
		ResultCount:   count,
		QueryHash:     hashQuery(cmd.Query),
		QueryLanguage: cmd.Language,
		ProcessID:     os.Getpid(),
	})
}

func hashQuery(q string) string {
	sum := sha256.Sum256([]byte(q))
	return hex.EncodeToString(sum[:])
}

var arxivURLRe = regexp.MustCompile(`(?i)/(?:abs|pdf)/((?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7}))`)

func CanonicalKeyLocal(rec domain.SearchResult) string {
	for _, k := range []string{"doi", "arxiv", "github_repo_id", "openalex", "patent"} {
		if v := strings.TrimSpace(rec.ExternalIdentifiers[k]); v != "" {
			if k == "arxiv" {
				if idx := strings.LastIndexAny(v, "vV"); idx > 0 && isDigits(v[idx+1:]) {
					v = v[:idx]
				}
			}
			return k + ":" + strings.ToLower(v)
		}
	}
	u, err := url.Parse(rec.URL)
	if err != nil {
		return rec.URL
	}
	host := strings.TrimPrefix(strings.ToLower(u.Host), "www.")
	if host == "arxiv.org" {
		if m := arxivURLRe.FindStringSubmatch(u.Path); len(m) > 1 {
			return "arxiv:" + strings.ToLower(m[1])
		}
	}
	q := u.Query()
	for k := range q {
		lk := strings.ToLower(k)
		if strings.HasPrefix(lk, "utm_") || lk == "fbclid" || lk == "gclid" || lk == "ref" || lk == "source" {
			q.Del(k)
		}
	}
	p := strings.TrimRight(u.Path, "/")
	if p == "" {
		p = "/"
	}
	out := url.URL{Scheme: strings.ToLower(u.Scheme), Host: strings.ToLower(u.Host), Path: p, RawQuery: q.Encode()}
	return out.String()
}

func isDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

func (s *MultiSourceSearchService) MergeRecords(ctx context.Context, records []domain.SearchResult) []domain.MergedSearchResult {
	return mergeByKey(records, s.canonicalKeys(ctx, records))
}

// Compute canonical identifiers once per source response, then reuse them on
// cache hits without changing the order of records or their occurrences.
func (s *MultiSourceSearchService) canonicalKeys(ctx context.Context, records []domain.SearchResult) []string {
	keys := make([]string, len(records))
	for i, r := range records {
		key := ""
		if s.rust != nil {
			if rk, err := s.rust.CanonicalKey(ctx, r); err == nil && rk != "" {
				key = rk
			}
		}
		if key == "" {
			key = CanonicalKeyLocal(r)
		}
		keys[i] = key
	}
	return keys
}

func mergeByKey(records []domain.SearchResult, keys []string) []domain.MergedSearchResult {
	buckets := map[string][]domain.SearchResult{}
	order := []string{}
	for i, r := range records {
		key := keys[i]
		if _, exists := buckets[key]; !exists {
			order = append(order, key)
		}
		buckets[key] = append(buckets[key], r)
	}
	out := make([]domain.MergedSearchResult, 0, len(order))
	for _, k := range order {
		out = append(out, domain.MergedSearchResult{
			CanonicalKey: k,
			Primary:      buckets[k][0],
			Occurrences:  buckets[k],
		})
	}
	return out
}
