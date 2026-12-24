package services

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"omnisearch/internal/domain"
	"omnisearch/internal/storage"
)

func TestWorkerRecovery(t *testing.T) {
	for _, mode := range []string{"transient", "persistent", "expired", "commit", "heartbeat"} {
		t.Run(mode, func(t *testing.T) {
			ctx := t.Context()
			db, err := storage.Open("sqlite:///" + filepath.ToSlash(filepath.Join(t.TempDir(), "worker.db")))
			if err != nil {
				t.Fatal(err)
			}
			defer db.Close()
			check := func(err error) {
				t.Helper()
				if err != nil {
					t.Fatal(err)
				}
			}
			check(db.CreateSchema(ctx))
			repo := storage.NewResearchRepository(db, nil)
			jobs := storage.NewJobQueue(db)
			adapter := &testSource{id: "test", fetch: func(context.Context, int32) ([]domain.SearchResult, error) { return nil, nil }}
			rt := Runtime{Jobs: jobs, Repository: repo, Research: NewResearchExecutionService(repo, nil, testSearch(adapter), nil, nil, 1, 1)}
			task, err := repo.Create(ctx, domain.ResearchCreate{Question: "recover job"})
			check(err)
			check(repo.ApplyPlan(ctx, task.ID, "en", []domain.SubQuestion{{ID: "a", Objective: "source"}}, []domain.QueryVariant{{ID: "q", SubQuestionID: "a", Language: "en", Query: "source", Sources: []string{"test"}}}))
			id, err := jobs.Enqueue(ctx, "research", map[string]any{"research_id": task.ID}, "job")
			check(err)
			claim := func() *storage.JobLease {
				t.Helper()
				l, err := jobs.Claim(ctx, "worker", 60)
				check(err)
				if l == nil {
					t.Fatal("expected queued job")
				}
				return l
			}
			exec := func(sql string) { t.Helper(); _, err := db.DB.Exec(sql); check(err) }
			lease := claim()
			original := lease
			if mode == "heartbeat" {
				for range 2 {
					check(jobs.Fail(ctx, lease, "retry", true))
					lease = claim()
				}
				exec("CREATE TRIGGER beat BEFORE UPDATE OF lease_expires_at ON worker_jobs WHEN NEW.status='running' BEGIN SELECT RAISE(ABORT,'heartbeat outage'); END")
				adapter.fetch = func(ctx context.Context, n int32) ([]domain.SearchResult, error) {
					if n == 1 {
						<-ctx.Done()
						return nil, ctx.Err()
					}
					return nil, nil
				}
				bounded, cancel := context.WithTimeout(ctx, 4*time.Second)
				defer cancel()
				check(rt.runJobWithHeartbeat(bounded, lease, 250*time.Millisecond))
				check(bounded.Err())
				var state, msg string
				check(db.DB.QueryRow("SELECT status,last_error FROM worker_jobs WHERE id=?", id).Scan(&state, &msg))
				if state != "queued" || !strings.Contains(msg, "heartbeat outage") {
					t.Fatalf("heartbeat: %s %s", state, msg)
				}
				exec("DROP TRIGGER beat")
				if adapter.calls.Load() == 0 {
					t.Fatal("heartbeat fired before provider started")
				}
				lease = claim()
			} else if mode == "expired" {
				exec("UPDATE worker_jobs SET lease_expires_at='2000-01-01 00:00:00'")
				if jobs.Heartbeat(ctx, lease, 60) != storage.ErrStaleLease {
					t.Fatal("revived expired lease")
				}
				if jobs.Complete(ctx, lease) != storage.ErrStaleLease {
					t.Fatal("completed expired lease")
				}
				next := claim()
				if next.FencingToken <= lease.FencingToken {
					t.Fatal("lease generation unchanged")
				}
				_, err = repo.ChangeStatus(ctx, task.ID, domain.StatusRunning, nil)
				check(err)
				if err := repo.FailResearchJob(ctx, lease, "late"); err != storage.ErrStaleLease {
					t.Fatal(err)
				}
				if err := repo.FinishRound(ctx, lease, task, nil, domain.StatusCompleted, nil); err != storage.ErrStaleLease {
					t.Fatal(err)
				}
				lease = next
			} else {
				if mode == "commit" {
					exec("CREATE TRIGGER fault BEFORE UPDATE ON worker_jobs WHEN NEW.status='completed' BEGIN SELECT RAISE(ABORT,'commit error'); END")
				} else {
					exec("CREATE TRIGGER fault BEFORE UPDATE OF attempts ON query_variants BEGIN SELECT RAISE(ABORT,'write error'); END")
				}
				check(rt.runJob(ctx, lease))
				if mode != "persistent" {
					exec("DROP TRIGGER fault")
				}
				lease = claim()
			}
			current, err := repo.Get(ctx, task.ID)
			check(err)
			if current.Status != domain.StatusRunning || current.CurrentRound != task.CurrentRound {
				t.Fatalf("partial commit: %+v", current)
			}
			check(rt.runJob(ctx, lease))
			wantTask, wantJob := "partial", "completed"
			if mode == "persistent" {
				check(rt.runJob(ctx, claim()))
				wantTask, wantJob = "failed", "failed"
			}
			if mode == "expired" {
				if err := rt.runJob(ctx, original); err != storage.ErrStaleLease {
					t.Fatalf("stale runner returned %v", err)
				}
			}
			var gotTask, gotJob string
			check(db.DB.QueryRow("SELECT t.status,w.status FROM research_tasks t JOIN worker_jobs w ON w.id=? WHERE t.id=?", id, task.ID).Scan(&gotTask, &gotJob))
			if gotTask != wantTask || gotJob != wantJob {
				t.Fatalf("got %s/%s, want %s/%s", gotTask, gotJob, wantTask, wantJob)
			}
			var merged int
			check(db.DB.QueryRow("SELECT count(*) FROM research_events WHERE event_type='RESULTS_MERGED'").Scan(&merged))
			if (mode == "persistent" && merged != 0) || (mode != "persistent" && merged != 1) {
				t.Fatalf("merged %d times", merged)
			}
		})
	}
}
