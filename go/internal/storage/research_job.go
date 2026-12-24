package storage

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"time"

	"omnisearch/internal/domain"
)

// FailResearchJob rolls back all task changes if the worker no longer owns its lease.
func (r *ResearchRepository) FailResearchJob(ctx context.Context, lease *JobLease, msg string) error {
	id, _ := lease.Payload["research_id"].(string)
	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	var status domain.ResearchStatus
	lock := ""
	if r.db.Dialect == DialectPostgres {
		lock = " FOR UPDATE"
	}
	if err := tx.QueryRowContext(ctx, "SELECT status FROM research_tasks WHERE id="+r.db.ph(1)+lock, id).Scan(&status); err != nil {
		return err
	}
	if domain.CanTransition(status, domain.StatusFailed) {
		now := formatTime(time.Now().UTC())
		if err := requireUpdate(tx.ExecContext(ctx, fmt.Sprintf("UPDATE research_tasks SET status='failed',updated_at=%s WHERE id=%s AND status=%s", r.db.ph(1), r.db.ph(2), r.db.ph(3)), now, id, status)); err != nil {
			return err
		}
		if _, err := tx.ExecContext(ctx, fmt.Sprintf("UPDATE query_variants SET status='failed',completed_at=%s WHERE research_id=%s AND status IN ('pending','running')", r.db.ph(1), r.db.ph(2)), now, id); err != nil {
			return err
		}
		if err := r.appendEventTx(ctx, tx, id, "STATUS_CHANGED", map[string]any{"from": status, "to": "failed", "attempts": lease.Attempts}); err != nil {
			return err
		}
	}
	if err := r.db.settleJob(ctx, tx, lease, "failed", msg); err != nil {
		return err
	}
	return tx.Commit()
}

type researchLeaseKey struct{}

// WithResearchLease binds worker writes to the claimed generation. Direct API
// execution does not have a queue lease.
func WithResearchLease(ctx context.Context, lease *JobLease) context.Context {
	return context.WithValue(ctx, researchLeaseKey{}, lease)
}

// Check ownership after the data writes, in the same transaction. The job row
// remains locked through commit, so a takeover cannot race this check.
func (d *Database) commitResearchWrite(ctx context.Context, tx *sql.Tx) error {
	lease, _ := ctx.Value(researchLeaseKey{}).(*JobLease)
	if lease != nil {
		lock := ""
		if d.Dialect == DialectPostgres {
			lock = " FOR UPDATE"
		}
		var valid int
		err := tx.QueryRowContext(ctx, fmt.Sprintf("SELECT 1 FROM worker_jobs WHERE id=%s AND status='running' AND lease_owner=%s AND fencing_token=%s AND lease_expires_at>%s%s", d.ph(1), d.ph(2), d.ph(3), d.ph(4), lock), lease.ID, lease.WorkerID, lease.FencingToken, formatTime(time.Now().UTC())).Scan(&valid)
		if errors.Is(err, sql.ErrNoRows) {
			return ErrStaleLease
		}
		if err != nil {
			return err
		}
	}
	return tx.Commit()
}
