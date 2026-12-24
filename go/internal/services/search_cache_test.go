package services

import (
	"context"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"omnisearch/internal/domain"
	"omnisearch/internal/providers"
)

type testSource struct {
	id    string
	calls atomic.Int32
	fetch func(context.Context, int32) ([]domain.SearchResult, error)
}

func (a *testSource) Capabilities() domain.ProviderCapabilities {
	return domain.ProviderCapabilities{SourceID: a.id, AdapterID: a.id, Channel: domain.ChannelBrowser, MaxConcurrency: 1}
}
func (*testSource) Configured() bool                 { return true }
func (*testSource) Healthcheck(context.Context) bool { return true }
func (*testSource) MinInterval() time.Duration       { return 0 }
func (a *testSource) Search(ctx context.Context, _ domain.SearchRequest) ([]domain.SearchResult, error) {
	return a.fetch(ctx, a.calls.Add(1))
}
func testSearch(a ...providers.ProviderAdapter) *MultiSourceSearchService {
	return NewMultiSourceSearchService(a, nil, nil, nil, 2, 2, 900, 10, 1)
}
func TestBrowserCooldownAndExplicitRetry(t *testing.T) {
	a := &testSource{id: "google", fetch: func(_ context.Context, n int32) ([]domain.SearchResult, error) {
		if n == 1 {
			return nil, providers.NewProviderError("BROWSER_ERROR", "timeout", true)
		}
		return []domain.SearchResult{{URL: "https://example.org/ok"}}, nil
	}}
	s := testSearch(a)
	cmd := domain.QuickSearchCommand{Query: "test", Sources: []string{"google", "duckduckgo"}}
	run := func() searchOutcome { return s.searchOne(t.Context(), "google", cmd) }
	if got := run(); got.failure == nil || got.failure.Code != "BROWSER_ERROR" {
		t.Fatal(got)
	}
	if got := run(); got.failure == nil || !strings.Contains(got.failure.Message, "cooldown") || a.calls.Load() != 1 {
		t.Fatal(got)
	}
	cmd.Sources = []string{"google"}
	for range 2 {
		if got := run(); got.failure != nil || len(got.records) != 1 {
			t.Fatal(got)
		}
	}
	if a.calls.Load() != 2 {
		t.Fatal(a.calls.Load())
	}
}
func TestCooldownExpirationAndCacheKeys(t *testing.T) {
	s := testSearch()
	f := &domain.SourceFailure{Code: "TIMEOUT", Retryable: true}
	s.remember("timeout", searchOutcome{failure: f}, true)
	if time.Until(s.cache["timeout"].expiresAt) > retryCooldown {
		t.Fatal("cooldown exceeds limit")
	}
	e := s.cache["timeout"]
	e.expiresAt = time.Now().Add(-time.Second)
	s.cache["timeout"] = e
	if _, ok := s.cached("timeout", false); ok {
		t.Fatal("expired failure")
	}
	s.remember("api", searchOutcome{failure: f}, false)
	s.remember("cancel", searchOutcome{failure: &domain.SourceFailure{Code: "CANCELLED", Retryable: true}}, true)
	if len(s.cache) != 0 {
		t.Fatal(s.cache)
	}
	if searchKey("a", domain.QuickSearchCommand{Query: "x|y", Language: "z"}) == searchKey("a", domain.QuickSearchCommand{Query: "x", Language: "y|z"}) {
		t.Fatal("ambiguous key")
	}
}

func TestAccessDeniedCooldown(t *testing.T) {
	s := testSearch()
	f := &domain.SourceFailure{Code: "ACCESS_DENIED", Message: "denied"}
	s.remember("github", searchOutcome{failure: f}, false)
	got, ok := s.cached("github", false)
	if !ok || got.failure.Code != f.Code || got.failure.Retryable || len(got.records) != 0 {
		t.Fatal(got)
	}
	if _, ok := s.cached("github", true); ok {
		t.Fatal("explicit retry suppressed")
	}
}
func TestConcurrentSearchAndCancelledWaiter(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	a := &testSource{id: "google", fetch: func(ctx context.Context, n int32) ([]domain.SearchResult, error) {
		if n == 1 {
			close(started)
		}
		select {
		case <-release:
			return []domain.SearchResult{{URL: "https://example.org/a"}}, nil
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}}
	s := testSearch(a)
	var wg sync.WaitGroup
	for range 24 {
		wg.Go(func() {
			oc := s.searchOne(t.Context(), a.id, domain.QuickSearchCommand{Query: "same"})
			if oc.failure != nil || len(oc.records) != 1 {
				t.Error(oc)
			}
		})
	}
	<-started
	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Millisecond)
	defer cancel()
	got := s.searchOne(ctx, a.id, domain.QuickSearchCommand{Query: "same"})
	close(release)
	wg.Wait()
	if got.failure == nil || got.failure.Code != "CANCELLED" || a.calls.Load() != 1 {
		t.Fatal(got, a.calls.Load())
	}
}
func TestCancelledLeaderDoesNotPoisonSource(t *testing.T) {
	started := make(chan struct{})
	a := &testSource{id: "google", fetch: func(ctx context.Context, n int32) ([]domain.SearchResult, error) {
		if n == 1 {
			close(started)
			<-ctx.Done()
			return nil, ctx.Err()
		}
		return []domain.SearchResult{{URL: "https://example.org/ok"}}, nil
	}}
	s := testSearch(a)
	ctx, cancel := context.WithCancel(t.Context())
	done := make(chan searchOutcome, 1)
	go func() { done <- s.searchOne(ctx, a.id, domain.QuickSearchCommand{}) }()
	<-started
	cancel()
	if got := <-done; got.failure == nil || got.failure.Code != "CANCELLED" {
		t.Fatal(got)
	}
	if got := s.searchOne(t.Context(), a.id, domain.QuickSearchCommand{}); got.failure != nil || a.calls.Load() != 2 {
		t.Fatal(got)
	}
}

func TestCachedSearchRetainsSourceOrderAndDeduplication(t *testing.T) {
	newAdapter := func(id string) *testSource {
		return &testSource{id: id, fetch: func(context.Context, int32) ([]domain.SearchResult, error) {
			return []domain.SearchResult{{SourceID: id, URL: "https://example.org/" + id, ExternalIdentifiers: map[string]string{"doi": "10.1000/test"}}}, nil
		}}
	}
	a, b := newAdapter("google"), newAdapter("duckduckgo")
	s := testSearch(a, b)
	for _, order := range [][]string{{a.id, b.id}, {b.id, a.id}} {
		got := s.Search(t.Context(), domain.QuickSearchCommand{Query: "shared", Sources: order})
		if len(got.Results) != 1 || got.Results[0].Primary.SourceID != order[0] || len(got.Results[0].Occurrences) != 2 {
			t.Fatal(got)
		}
	}
	if a.calls.Load() != 1 || b.calls.Load() != 1 {
		t.Fatal("missed source cache")
	}
}
