package storage

import (
	"context"
	"path/filepath"
	"testing"

	"omnisearch/internal/domain"
)

func TestSQLiteSchemaFTS5AndQueue(t *testing.T) {
	ctx := context.Background()
	tmp := t.TempDir()
	db, err := Open("sqlite:///" + filepath.ToSlash(filepath.Join(tmp, "test.db")))
	if err != nil {
		t.Fatalf("open sqlite: %v", err)
	}
	defer db.Close()
	if err := db.CreateSchema(ctx); err != nil {
		t.Fatalf("create schema: %v", err)
	}
	if !db.HasFTS5() {
		t.Logf("warning: FTS5 unavailable in this modernc build; fallback path will be used")
	}

	// Research lifecycle + state machine.
	repo := NewResearchRepository(db, nil)
	task, err := repo.Create(ctx, domain.ResearchCreate{Question: "Rust and Go architecture"})
	if err != nil {
		t.Fatalf("create research: %v", err)
	}
	if _, err := repo.ChangeStatus(ctx, task.ID, domain.StatusCompleted, nil); err == nil {
		t.Fatalf("expected invalid transition DRAFT -> COMPLETED to fail")
	}
	if _, err := repo.ChangeStatus(ctx, task.ID, domain.StatusPlanned, nil); err != nil {
		t.Fatalf("DRAFT -> PLANNED failed: %v", err)
	}

	// Document versioning + Unicode chunk search.
	store, err := NewLocalObjectStore(filepath.Join(tmp, "objects"))
	if err != nil {
		t.Fatalf("object store: %v", err)
	}
	docRepo := NewDocumentRepository(db, store, nil)
	ct := "text/markdown"
	doc := domain.AcquiredDocument{
		URL: "https://example.com/guide", FinalURL: "https://example.com/guide",
		ContentType: &ct, AcquisitionMode: "http",
		Text: "OmniSearch Rust core and Go orchestrator architecture guide 中文检索测试.",
	}
	st1, err := docRepo.Store(ctx, doc, "", "")
	if err != nil {
		t.Fatalf("store doc: %v", err)
	}
	st2, err := docRepo.Store(ctx, doc, "", "")
	if err != nil || !st2.ReusedVersion || st2.VersionID != st1.VersionID {
		t.Fatalf("expected reused version, got %+v err=%v", st2, err)
	}
	if _, err := db.DB.Exec("DROP TABLE document_chunks_fts"); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 2; i++ {
		if err := db.CreateSchema(ctx); err != nil {
			t.Fatal(err)
		}
		var count int
		if err := db.DB.QueryRow("SELECT count(*) FROM document_chunks_fts").Scan(&count); err != nil || count != 1 {
			t.Fatalf("backfill count=%d err=%v", count, err)
		}
		var content string
		if err := db.DB.QueryRow("SELECT content FROM document_chunks_fts WHERE document_chunks_fts MATCH 'orchestrator'").Scan(&content); err != nil || content != doc.Text {
			t.Fatalf("incorrect index content %q: %v", content, err)
		}
		if i == 0 {
			if _, err := db.DB.Exec("UPDATE document_chunks_fts SET content=''"); err != nil {
				t.Fatal(err)
			}
		}
	}
	hits, err := docRepo.SearchChunks(ctx, "orchestrator", "", 10)
	if err != nil || len(hits) != 1 {
		t.Fatalf("expected 1 chunk hit, got %d err=%v", len(hits), err)
	}

	// JobQueue lease + fencing token.
	q := NewJobQueue(db)
	jid, err := q.Enqueue(ctx, "research", map[string]any{"research_id": task.ID}, "k1")
	if err != nil {
		t.Fatalf("enqueue: %v", err)
	}
	jid2, _ := q.Enqueue(ctx, "research", map[string]any{"research_id": task.ID}, "k1")
	if jid != jid2 {
		t.Fatalf("idempotency failed: %s vs %s", jid, jid2)
	}
	lease, err := q.Claim(ctx, "w1", 60)
	if err != nil || lease == nil || lease.FencingToken != 1 {
		t.Fatalf("unexpected lease: %+v err=%v", lease, err)
	}
	stale := *lease
	stale.FencingToken = 999
	if err := q.Complete(ctx, &stale); err != ErrStaleLease {
		t.Fatalf("expected ErrStaleLease, got %v", err)
	}
	if err := q.Complete(ctx, lease); err != nil {
		t.Fatalf("complete failed: %v", err)
	}
}

func TestCancelledResearchRejectsLateWrites(t *testing.T) {
	ctx := context.Background()
	db, err := Open("sqlite:///" + filepath.ToSlash(filepath.Join(t.TempDir(), "cancel.db")))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err := db.CreateSchema(ctx); err != nil {
		t.Fatal(err)
	}
	r := NewResearchRepository(db, nil)
	task, err := r.Create(ctx, domain.ResearchCreate{Question: "research cancellation"})
	if err != nil {
		t.Fatal(err)
	}
	if err := r.ApplyPlan(ctx, task.ID, "en", []domain.SubQuestion{{ID: "a", Objective: "source"}}, []domain.QueryVariant{{ID: "q", SubQuestionID: "a", Language: "en", Query: "source"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ChangeStatus(ctx, task.ID, domain.StatusRunning, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := db.DB.Exec("UPDATE query_variants SET status='completed',failure_count=1,result_count=1 WHERE id='q'"); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ChangeStatus(ctx, task.ID, domain.StatusPartial, nil); err != nil {
		t.Fatal(err)
	}
	jobs := NewJobQueue(db)
	id, err := jobs.ContinueResearch(ctx, task.ID, task.CurrentRound)
	if err != nil {
		t.Fatal(err)
	}
	if again, err := jobs.ContinueResearch(ctx, task.ID, task.CurrentRound); err != nil || again != id {
		t.Fatalf("duplicate job %s %v", again, err)
	}
	lease, err := jobs.Claim(ctx, "worker", 60)
	if err != nil || lease == nil {
		t.Fatal("claim", err)
	}
	if _, err := r.ChangeStatus(ctx, task.ID, domain.StatusRunning, nil); err != nil {
		t.Fatal(err)
	}
	if err := r.MarkQueryStarted(ctx, "q"); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ChangeStatus(ctx, task.ID, domain.StatusCancelled, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := jobs.ContinueResearch(ctx, task.ID, task.CurrentRound); err == nil {
		t.Fatal("queued cancelled work")
	}
	if err := jobs.Complete(ctx, lease); err != ErrStaleLease {
		t.Fatal("lease still valid", err)
	}
	if err := r.MarkQueryStarted(ctx, "q"); err == nil {
		t.Fatal("restarted cancelled query")
	}
	if err := r.PersistSearchResponse(ctx, "q", domain.QuickSearchResponse{}); err == nil {
		t.Fatal("accepted late result")
	}
	if err := r.FinishRound(ctx, lease, task, nil, domain.StatusCompleted, nil); err == nil {
		t.Fatal("accepted late completion")
	}
	queries, err := r.LoadQueries(ctx, task.ID)
	if err != nil || len(queries) != 1 || queries[0].Status != "cancelled" {
		t.Fatalf("queries=%+v err=%v", queries, err)
	}
}
