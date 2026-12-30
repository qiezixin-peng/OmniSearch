package services

import (
	"context"
	"testing"
	"time"

	"omnisearch/internal/domain"
	"omnisearch/internal/providers"
)

type tailStubAdapter struct {
	sourceID  string
	adapterID string
	channel   domain.Channel
	delay     time.Duration
	results   []domain.SearchResult
	calls     int
}

func (a *tailStubAdapter) Capabilities() domain.ProviderCapabilities {
	return domain.ProviderCapabilities{
		SourceID:           a.sourceID,
		AdapterID:          a.adapterID,
		Category:           domain.CategoryWeb,
		Channel:            a.channel,
		SupportedLanguages: []string{"*"},
		SearchCapabilities: []string{"web"},
		MaxConcurrency:     2,
	}
}
func (a *tailStubAdapter) Configured() bool              { return true }
func (a *tailStubAdapter) MinInterval() time.Duration    { return 0 }
func (a *tailStubAdapter) Healthcheck(context.Context) bool { return true }
func (a *tailStubAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	a.calls++
	if a.delay > 0 {
		select {
		case <-time.After(a.delay):
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return a.results, nil
}

func makeTailResults(sid string, n int) []domain.SearchResult {
	out := make([]domain.SearchResult, n)
	for i := 0; i < n; i++ {
		out[i] = domain.SearchResult{
			ID:        sid + string(rune('a'+i)),
			SourceID:  sid,
			AdapterID: sid + "_ad",
			Channel:   domain.ChannelAPI,
			Title:     "res",
			URL:       "https://example.com/" + sid + "/" + string(rune('a'+i)),
		}
	}
	return out
}

func TestSearchFastTailSkipsSlowBrowserWithoutTrippingCircuit(t *testing.T) {
	api := &tailStubAdapter{sourceID: "keenable", adapterID: "keenable_api", channel: domain.ChannelAPI, delay: 10 * time.Millisecond, results: makeTailResults("keenable", 5)}
	browser := &tailStubAdapter{sourceID: "google", adapterID: "google_chrome", channel: domain.ChannelBrowser, delay: 600 * time.Millisecond, results: makeTailResults("google", 2)}
	svc := NewMultiSourceSearchService([]providers.ProviderAdapter{api, browser}, nil, nil, nil, 5, 5, 0, 100, 2)
	svc.SetFastTailTimeout(60 * time.Millisecond)

	start := time.Now()
	resp := svc.Search(context.Background(), domain.QuickSearchCommand{
		Query:               "fast tail test",
		Sources:             []string{"keenable", "google"},
		MaxResultsPerSource: 5,
	})
	elapsed := time.Since(start)
	if elapsed > 400*time.Millisecond {
		t.Fatalf("expected fast tail cut-off under 400ms, got %v", elapsed)
	}
	if len(resp.Results) != 5 {
		t.Fatalf("expected 5 api results, got %d", len(resp.Results))
	}
	if len(resp.Failures) != 1 || resp.Failures[0].Code != "FAST_TAIL_SKIPPED" || resp.Failures[0].SourceID != "google" {
		t.Fatalf("expected FAST_TAIL_SKIPPED for google, got %#v", resp.Failures)
	}
	for _, h := range svc.Health(context.Background()) {
		if h.SourceID == "google" && (h.CircuitOpen || h.ConsecutiveFailures != 0) {
			t.Fatalf("browser circuit should remain clean after tail skip, got %#v", h)
		}
	}
}

func TestSearchStrictWaitWaitsForSlowBrowser(t *testing.T) {
	api := &tailStubAdapter{sourceID: "keenable", adapterID: "keenable_api", channel: domain.ChannelAPI, delay: 10 * time.Millisecond, results: makeTailResults("keenable", 5)}
	browser := &tailStubAdapter{sourceID: "google", adapterID: "google_chrome", channel: domain.ChannelBrowser, delay: 150 * time.Millisecond, results: makeTailResults("google", 2)}
	svc := NewMultiSourceSearchService([]providers.ProviderAdapter{api, browser}, nil, nil, nil, 5, 5, 0, 100, 2)
	svc.SetFastTailTimeout(30 * time.Millisecond)

	resp := svc.Search(context.Background(), domain.QuickSearchCommand{
		Query:               "strict wait test",
		Sources:             []string{"keenable", "google"},
		MaxResultsPerSource: 5,
		StrictWait:          true,
	})
	if len(resp.Results) != 7 || len(resp.Failures) != 0 {
		t.Fatalf("expected all 7 results and 0 failures with StrictWait, got %d results, %#v failures", len(resp.Results), resp.Failures)
	}
}

func TestSearchBrowserOnlyIsNotCutShortByFastTail(t *testing.T) {
	browser := &tailStubAdapter{sourceID: "google", adapterID: "google_chrome", channel: domain.ChannelBrowser, delay: 120 * time.Millisecond, results: makeTailResults("google", 2)}
	svc := NewMultiSourceSearchService([]providers.ProviderAdapter{browser}, nil, nil, nil, 5, 5, 0, 100, 2)
	svc.SetFastTailTimeout(25 * time.Millisecond)

	resp := svc.Search(context.Background(), domain.QuickSearchCommand{
		Query:               "browser only test",
		Sources:             []string{"google"},
		MaxResultsPerSource: 5,
	})
	if len(resp.Results) != 2 || len(resp.Failures) != 0 {
		t.Fatalf("expected browser-only query to wait and succeed, got %d results, %#v failures", len(resp.Results), resp.Failures)
	}
}
