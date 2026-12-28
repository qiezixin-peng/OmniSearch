package storage

import (
	"context"
	"fmt"
	"math"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
)

type AttemptEvent struct {
	OccurredAt    time.Time
	SourceID      string
	AdapterID     string
	Channel       string
	Outcome       string
	Code          string
	Message       string
	Retryable     bool
	LatencyMS     int
	ResultCount   int
	QueryHash     string
	QueryLanguage string
	ProcessID     int
}

type ProviderTelemetryRepository struct {
	db     *Database
	writes atomic.Int64
}

func NewProviderTelemetryRepository(db *Database) *ProviderTelemetryRepository {
	return &ProviderTelemetryRepository{db: db}
}

func (r *ProviderTelemetryRepository) Record(ctx context.Context, ev AttemptEvent) error {
	if ev.OccurredAt.IsZero() {
		ev.OccurredAt = time.Now().UTC()
	}
	var code, msg, lang any
	if ev.Code != "" {
		code = ev.Code
	}
	if ev.Message != "" {
		msg = ev.Message
	}
	if ev.QueryLanguage != "" {
		lang = ev.QueryLanguage
	}
	_, err := r.db.DB.ExecContext(ctx,
		fmt.Sprintf(`INSERT INTO provider_attempts
			(id, occurred_at, source_id, adapter_id, channel, outcome, code, message, retryable, latency_ms, result_count, query_hash, query_language, process_id)
			VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)`,
			r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6), r.db.ph(7),
			r.db.ph(8), r.db.ph(9), r.db.ph(10), r.db.ph(11), r.db.ph(12), r.db.ph(13), r.db.ph(14)),
		uuid.NewString(), formatTime(ev.OccurredAt), ev.SourceID, ev.AdapterID, ev.Channel, ev.Outcome,
		code, msg, ev.Retryable, ev.LatencyMS, ev.ResultCount, ev.QueryHash, lang, ev.ProcessID,
	)
	if err != nil {
		return err
	}
	if r.writes.Add(1)%500 == 0 {
		cutoff := formatTime(time.Now().UTC().Add(-90 * 24 * time.Hour))
		_, _ = r.db.DB.ExecContext(ctx,
			fmt.Sprintf("DELETE FROM provider_attempts WHERE occurred_at < %s", r.db.ph(1)), cutoff)
	}
	return nil
}

func (r *ProviderTelemetryRepository) Report(ctx context.Context, hours, limit int) (map[string]any, error) {
	if hours < 1 {
		hours = 24
	}
	if limit < 1 {
		limit = 100
	}
	since := formatTime(time.Now().UTC().Add(-time.Duration(hours) * time.Hour))

	sourceRows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf(`SELECT source_id,
			COUNT(*) AS attempts,
			SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) AS successes,
			SUM(CASE WHEN outcome = 'empty' THEN 1 ELSE 0 END) AS empty_attempts,
			SUM(CASE WHEN outcome = 'failure' THEN 1 ELSE 0 END) AS failures,
			SUM(CASE WHEN outcome = 'recovered' THEN 1 ELSE 0 END) AS recoveries,
			SUM(CASE WHEN outcome = 'circuit_skip' THEN 1 ELSE 0 END) AS circuit_skips,
			AVG(latency_ms) AS avg_latency
			FROM provider_attempts
			WHERE occurred_at >= %s
			GROUP BY source_id
			ORDER BY failures DESC, circuit_skips DESC`, r.db.ph(1)),
		since,
	)
	if err != nil {
		return nil, err
	}
	defer sourceRows.Close()
	sources := []map[string]any{}
	for sourceRows.Next() {
		var sid string
		var attempts, successes, empty, failures, recoveries, skips int64
		var avgLat float64
		if err := sourceRows.Scan(&sid, &attempts, &successes, &empty, &failures, &recoveries, &skips, &avgLat); err != nil {
			return nil, err
		}
		primaryRate, effectiveRate := 0.0, 0.0
		if attempts > 0 {
			primaryRate = math.Round((float64(successes)/float64(attempts))*10000) / 10000
			effectiveRate = math.Round((float64(successes+recoveries)/float64(attempts))*10000) / 10000
		}
		sources = append(sources, map[string]any{
			"source_id":                 sid,
			"attempts":                  attempts,
			"empty_attempts":            empty,
			"successes":                 successes,
			"recovered_attempts":        recoveries,
			"failed_attempts":           failures,
			"circuit_skips":             skips,
			"primary_success_rate":      primaryRate,
			"effective_completion_rate": effectiveRate,
			"average_latency_ms":        math.Round(avgLat*10) / 10,
		})
	}

	codeRows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf(`SELECT source_id, COALESCE(code, 'UNKNOWN'), COUNT(*) AS cnt
			FROM provider_attempts
			WHERE occurred_at >= %s AND outcome NOT IN ('success','empty')
			AND NOT (outcome = 'recovered' AND COALESCE(code, '') = 'RETRY_SUCCEEDED')
			GROUP BY source_id, code
			ORDER BY cnt DESC`, r.db.ph(1)),
		since,
	)
	if err != nil {
		return nil, err
	}
	defer codeRows.Close()
	failureSummary := []map[string]any{}
	for codeRows.Next() {
		var sid, code string
		var cnt int64
		if err := codeRows.Scan(&sid, &code, &cnt); err != nil {
			return nil, err
		}
		failureSummary = append(failureSummary, map[string]any{
			"source_id": sid,
			"code":      code,
			"count":     cnt,
		})
	}

	recentRows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf(`SELECT occurred_at, source_id, adapter_id, channel, outcome, code, message, retryable, latency_ms, query_hash, process_id
			FROM provider_attempts
			WHERE occurred_at >= %s AND outcome != 'success'
			ORDER BY occurred_at DESC
			LIMIT %s`, r.db.ph(1), r.db.ph(2)),
		since, limit,
	)
	if err != nil {
		return nil, err
	}
	defer recentRows.Close()
	recent := []map[string]any{}
	for recentRows.Next() {
		var occurred, sid, aid, ch, outcome, qhash string
		var code, msg *string
		var retryable bool
		var lat, pid int
		if err := recentRows.Scan(&occurred, &sid, &aid, &ch, &outcome, &code, &msg, &retryable, &lat, &qhash, &pid); err != nil {
			return nil, err
		}
		recent = append(recent, map[string]any{
			"occurred_at": parseTime(occurred).Format(time.RFC3339Nano),
			"source_id":   sid,
			"adapter_id":  aid,
			"channel":     ch,
			"outcome":     outcome,
			"code":        code,
			"message":     msg,
			"retryable":   retryable,
			"latency_ms":  lat,
			"query_hash":  qhash,
			"process_id":  pid,
		})
	}
	return map[string]any{
		"window_hours":    hours,
		"sources":         sources,
		"failure_summary": failureSummary,
		"recent_events":   recent,
	}, nil
}
