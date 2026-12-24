package services

import (
	"context"
	"errors"
	"fmt"
	"log"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/storage"
)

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
				if err != nil {
					if ctx.Err() == nil {
						log.Printf("claim research job: %v", err)
					}
					continue
				}
				if lease == nil {
					continue
				}
				if err := r.runJob(ctx, lease); err != nil && !errors.Is(err, storage.ErrStaleLease) && ctx.Err() == nil {
					log.Printf("research job %s could not be settled: %v", lease.ID, err)
				}
			}
		}
	}()
}

func (r *Runtime) runJob(ctx context.Context, lease *storage.JobLease) error {
	return r.runJobWithHeartbeat(ctx, lease, 30*time.Second)
}

func (r *Runtime) runJobWithHeartbeat(ctx context.Context, lease *storage.JobLease, interval time.Duration) error {
	rid, _ := lease.Payload["research_id"].(string)
	// Legacy queue probes have an empty JSON object and require no research work.
	if lease.Payload != nil && len(lease.Payload) == 0 {
		return r.Jobs.Complete(ctx, lease)
	}
	if rid == "" {
		return r.Jobs.Fail(ctx, lease, "missing research_id", false)
	}
	work, stop := context.WithCancel(ctx)
	defer stop()
	var heartbeatErr error
	done := make(chan struct{})
	go func() {
		defer close(done)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-work.Done():
				return
			case <-ticker.C:
				if err := r.Jobs.Heartbeat(work, lease, 120); err != nil && work.Err() == nil {
					heartbeatErr = err
					stop()
					return
				}
			}
		}
	}()
	_, err := r.Research.execute(work, rid, lease)
	stop()
	<-done
	if err == nil {
		return nil
	}
	if ctx.Err() != nil {
		// Graceful shutdown releases work immediately. A crash is handled by lease expiry.
		release, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		return r.Jobs.Fail(release, lease, "worker stopped", true)
	}
	// A lost heartbeat is an infrastructure interruption, not a research failure.
	if errors.Is(heartbeatErr, storage.ErrStaleLease) || errors.Is(err, storage.ErrStaleLease) {
		return storage.ErrStaleLease
	}
	if heartbeatErr != nil {
		return r.Jobs.Fail(ctx, lease, fmt.Sprintf("heartbeat: %v", heartbeatErr), true)
	}
	if lease.Attempts < 3 {
		return r.Jobs.Fail(ctx, lease, err.Error(), true)
	}
	return r.Repository.FailResearchJob(ctx, lease, err.Error())
}
