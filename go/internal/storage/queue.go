package storage

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/google/uuid"
)

type JobLease struct {
	ID             string
	JobType        string
	Payload        map[string]any
	WorkerID       string
	FencingToken   int
	LeaseExpiresAt time.Time
	Attempts       int
}

var ErrStaleLease = errors.New("stale worker lease")

type JobQueue struct {
	db *Database
}

func NewJobQueue(db *Database) *JobQueue {
	return &JobQueue{db: db}
}

func (q *JobQueue) Enqueue(ctx context.Context, jobType string, payload map[string]any, idempotencyKey string) (string, error) {
	var existingID string
	err := q.db.DB.QueryRowContext(ctx,
		fmt.Sprintf("SELECT id FROM worker_jobs WHERE idempotency_key = %s", q.db.ph(1)),
		idempotencyKey,
	).Scan(&existingID)
	if err == nil {
		return existingID, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return "", err
	}
	id := uuid.NewString()
	now := formatTime(time.Now().UTC())
	rawPayload, _ := json.Marshal(payload)
	_, err = q.db.DB.ExecContext(ctx,
		fmt.Sprintf(`INSERT INTO worker_jobs (id, job_type, payload, status, idempotency_key, fencing_token, attempts, created_at, updated_at)
			VALUES (%s,%s,%s,'queued',%s,0,0,%s,%s)`,
			q.db.ph(1), q.db.ph(2), q.db.ph(3), q.db.ph(4), q.db.ph(5), q.db.ph(6)),
		id, jobType, string(rawPayload), idempotencyKey, now, now,
	)
	if err != nil {
		// Handle concurrent enqueue.
		if err2 := q.db.DB.QueryRowContext(ctx,
			fmt.Sprintf("SELECT id FROM worker_jobs WHERE idempotency_key = %s", q.db.ph(1)),
			idempotencyKey,
		).Scan(&existingID); err2 == nil {
			return existingID, nil
		}
		return "", err
	}
	return id, nil
}

// ContinueResearch checks the round and task state in the same statement that queues the job.
func (q *JobQueue) ContinueResearch(ctx context.Context, id string, round int) (string, error) {
	key := fmt.Sprintf("research-cont:%s:%d", id, round)
	payload, err := json.Marshal(map[string]string{"research_id": id})
	if err != nil {
		return "", err
	}
	now := formatTime(time.Now().UTC())
	lock := ""
	if q.db.Dialect == DialectPostgres {
		lock = " FOR UPDATE"
	}
	var jobID string
	err = q.db.DB.QueryRowContext(ctx, fmt.Sprintf("INSERT INTO worker_jobs (id,job_type,payload,status,idempotency_key,fencing_token,attempts,created_at,updated_at) "+
		"SELECT %s,'research',%s,'queued',%s,0,0,%s,%s FROM research_tasks WHERE id=%s AND status='partial' AND current_round=%s%s "+
		"ON CONFLICT(idempotency_key) DO UPDATE SET idempotency_key=excluded.idempotency_key RETURNING id",
		q.db.ph(1), q.db.ph(2), q.db.ph(3), q.db.ph(4), q.db.ph(5), q.db.ph(6), q.db.ph(7), lock), uuid.NewString(), string(payload), key, now, now, id, round).Scan(&jobID)
	if errors.Is(err, sql.ErrNoRows) {
		return "", errors.New("research is no longer partial in this round")
	}
	return jobID, err
}

func (q *JobQueue) Claim(ctx context.Context, workerID string, leaseSeconds int) (*JobLease, error) {
	now := time.Now().UTC()
	nowStr := formatTime(now)
	expires := now.Add(time.Duration(leaseSeconds) * time.Second)
	expiresStr := formatTime(expires)

	tx, err := q.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()

	forUpdate := ""
	if q.db.Dialect == DialectPostgres {
		forUpdate = " FOR UPDATE SKIP LOCKED"
	}
	var id, jobType, payloadRaw string
	var fencing, attempts int
	err = tx.QueryRowContext(ctx,
		fmt.Sprintf(`SELECT id, job_type, payload, fencing_token, attempts FROM worker_jobs
			WHERE status = 'queued' OR (status = 'running' AND lease_expires_at < %s)
			ORDER BY created_at LIMIT 1%s`, q.db.ph(1), forUpdate),
		nowStr,
	).Scan(&id, &jobType, &payloadRaw, &fencing, &attempts)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	fencing++
	attempts++
	_, err = tx.ExecContext(ctx,
		fmt.Sprintf(`UPDATE worker_jobs SET status = 'running', lease_owner = %s, lease_expires_at = %s,
			fencing_token = %s, attempts = %s, updated_at = %s WHERE id = %s`,
			q.db.ph(1), q.db.ph(2), q.db.ph(3), q.db.ph(4), q.db.ph(5), q.db.ph(6)),
		workerID, expiresStr, fencing, attempts, nowStr, id,
	)
	if err != nil {
		return nil, err
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	payload := map[string]any{}
	_ = json.Unmarshal([]byte(payloadRaw), &payload)
	return &JobLease{
		ID:             id,
		JobType:        jobType,
		Payload:        payload,
		WorkerID:       workerID,
		FencingToken:   fencing,
		LeaseExpiresAt: expires,
		Attempts:       attempts,
	}, nil
}

func (q *JobQueue) Heartbeat(ctx context.Context, lease *JobLease, leaseSeconds int) error {
	now := time.Now().UTC()
	expires := now.Add(time.Duration(leaseSeconds) * time.Second)
	res, err := q.db.DB.ExecContext(ctx,
		fmt.Sprintf(`UPDATE worker_jobs SET lease_expires_at = %s, updated_at = %s
			WHERE id = %s AND status = 'running' AND lease_owner = %s AND fencing_token = %s`,
			q.db.ph(1), q.db.ph(2), q.db.ph(3), q.db.ph(4), q.db.ph(5)),
		formatTime(expires), formatTime(now), lease.ID, lease.WorkerID, lease.FencingToken,
	)
	if err != nil {
		return err
	}
	n, _ := res.RowsAffected()
	if n != 1 {
		return ErrStaleLease
	}
	lease.LeaseExpiresAt = expires
	return nil
}

func (q *JobQueue) Complete(ctx context.Context, lease *JobLease) error {
	now := formatTime(time.Now().UTC())
	res, err := q.db.DB.ExecContext(ctx,
		fmt.Sprintf(`UPDATE worker_jobs SET status = 'completed', lease_owner = NULL, lease_expires_at = NULL, updated_at = %s
			WHERE id = %s AND status = 'running' AND lease_owner = %s AND fencing_token = %s`,
			q.db.ph(1), q.db.ph(2), q.db.ph(3), q.db.ph(4)),
		now, lease.ID, lease.WorkerID, lease.FencingToken,
	)
	if err != nil {
		return err
	}
	n, _ := res.RowsAffected()
	if n != 1 {
		return ErrStaleLease
	}
	return nil
}

func (q *JobQueue) Fail(ctx context.Context, lease *JobLease, errMsg string, retry bool) error {
	status := "failed"
	if retry {
		status = "queued"
	}
	if len(errMsg) > 4000 {
		errMsg = errMsg[:4000]
	}
	now := formatTime(time.Now().UTC())
	res, err := q.db.DB.ExecContext(ctx,
		fmt.Sprintf(`UPDATE worker_jobs SET status = %s, lease_owner = NULL, lease_expires_at = NULL, last_error = %s, updated_at = %s
			WHERE id = %s AND status = 'running' AND lease_owner = %s AND fencing_token = %s`,
			q.db.ph(1), q.db.ph(2), q.db.ph(3), q.db.ph(4), q.db.ph(5), q.db.ph(6)),
		status, errMsg, now, lease.ID, lease.WorkerID, lease.FencingToken,
	)
	if err != nil {
		return err
	}
	n, _ := res.RowsAffected()
	if n != 1 {
		return ErrStaleLease
	}
	return nil
}
