package services

import (
	"context"
	"path/filepath"
	"testing"

	"omnisearch/internal/domain"
	"omnisearch/internal/storage"
)

func TestWikipediaEmptyUncached(t *testing.T) {
	ctx := t.Context()
	db, err := storage.Open("sqlite:///" + filepath.ToSlash(filepath.Join(t.TempDir(), "wiki.db")))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err = db.CreateSchema(ctx); err != nil {
		t.Fatal(err)
	}
	a := &testSource{id: "wikipedia", fetch: func(_ context.Context, n int32) ([]domain.SearchResult, error) {
		if n <= 4 {
			return nil, nil
		}
		return []domain.SearchResult{{URL: "https://en.wikipedia.org/wiki/Go", RawPayload: map[string]any{"retry_reason": "maxlag"}}}, nil
	}}
	s := testSearch(a)
	s.telemetry = storage.NewProviderTelemetryRepository(db)
	for i := 1; i <= 5; i++ {
		got := s.searchOne(ctx, "wikipedia", domain.QuickSearchCommand{Query: "Go", Sources: []string{"wikipedia"}})
		if got.failure != nil || int(a.calls.Load()) != i || (len(got.records) > 0) != (i == 5) {
			t.Fatal(i, got)
		}
	}
	report, err := s.telemetry.Report(ctx, 1, 10)
	if err != nil {
		t.Fatal(err)
	}
	rows := report["sources"].([]map[string]any)
	if len(rows) != 1 || rows[0]["empty_attempts"] != int64(4) || rows[0]["successes"] != int64(0) || rows[0]["failed_attempts"] != int64(0) || rows[0]["recovered_attempts"] != int64(1) {
		t.Fatal(report)
	}
	if len(report["failure_summary"].([]map[string]any)) != 0 {
		t.Fatal(report)
	}
}
