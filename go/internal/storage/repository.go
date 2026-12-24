package storage

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"sort"
	"strings"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
	"omnisearch/internal/rustcore"
)

var ErrResearchNotFound = errors.New("research task not found")

type ResearchRepository struct {
	db   *Database
	rust *rustcore.Client
}

func NewResearchRepository(db *Database, rust *rustcore.Client) *ResearchRepository {
	return &ResearchRepository{db: db, rust: rust}
}

func (r *ResearchRepository) Create(ctx context.Context, cmd domain.ResearchCreate) (domain.ResearchTask, error) {
	now := time.Now().UTC()
	budget := domain.DefaultResearchBudget()
	if cmd.Budget != nil {
		budget = *cmd.Budget
	}
	origLang := strings.TrimSpace(cmd.OriginalLanguage)
	if origLang == "" {
		origLang = "auto"
	}
	task := domain.ResearchTask{
		ID:               uuid.NewString(),
		Question:         cmd.Question,
		Goal:             cmd.Goal,
		OriginalLanguage: origLang,
		Status:           domain.StatusDraft,
		Budget:           budget,
		CurrentRound:     0,
		CreatedAt:        now,
		UpdatedAt:        now,
		SubQuestions:     make([]domain.SubQuestion, 0, len(cmd.SubQuestions)),
	}
	for i, sqc := range cmd.SubQuestions {
		sqID := sqc.ID
		if sqID == "" {
			sqID = uuid.NewString()
		}
		eq := sqc.EvidenceRequirements
		if eq == nil {
			eq = []string{}
		}
		tl := sqc.TargetLanguages
		if tl == nil {
			tl = []string{}
		}
		ts := sqc.TargetSources
		if ts == nil {
			ts = []string{}
		}
		deps := sqc.DependsOn
		if deps == nil {
			deps = []string{}
		}
		task.SubQuestions = append(task.SubQuestions, domain.SubQuestion{
			ID:                   sqID,
			ResearchID:           task.ID,
			Ordinal:              i,
			Objective:            sqc.Objective,
			EvidenceRequirements: eq,
			TargetLanguages:      tl,
			TargetSources:        ts,
			DependsOn:            deps,
			Completed:            false,
			UnresolvedQuestions:  []string{},
		})
	}

	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return domain.ResearchTask{}, err
	}
	defer tx.Rollback()

	budgetJSON, _ := json.Marshal(task.Budget)
	var goalVal any
	if task.Goal != nil {
		goalVal = *task.Goal
	}
	if _, err := tx.ExecContext(ctx,
		fmt.Sprintf(`INSERT INTO research_tasks (id, question, goal, original_language, status, budget, current_round, created_at, updated_at)
			VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)`,
			r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6), r.db.ph(7), r.db.ph(8), r.db.ph(9)),
		task.ID, task.Question, goalVal, task.OriginalLanguage, string(task.Status), string(budgetJSON), task.CurrentRound, formatTime(now), formatTime(now),
	); err != nil {
		return domain.ResearchTask{}, err
	}
	for _, sq := range task.SubQuestions {
		erJSON, _ := json.Marshal(sq.EvidenceRequirements)
		tlJSON, _ := json.Marshal(sq.TargetLanguages)
		tsJSON, _ := json.Marshal(sq.TargetSources)
		uqJSON, _ := json.Marshal(sq.UnresolvedQuestions)
		if _, err := tx.ExecContext(ctx,
			fmt.Sprintf(`INSERT INTO sub_questions (id, research_id, ordinal, objective, evidence_requirements, target_languages, target_sources, completed, unresolved_questions)
				VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)`,
				r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6), r.db.ph(7), r.db.ph(8), r.db.ph(9)),
			sq.ID, sq.ResearchID, sq.Ordinal, sq.Objective, string(erJSON), string(tlJSON), string(tsJSON), sq.Completed, string(uqJSON),
		); err != nil {
			return domain.ResearchTask{}, err
		}
		for _, dep := range sq.DependsOn {
			_, _ = tx.ExecContext(ctx,
				fmt.Sprintf("INSERT INTO question_dependencies (sub_question_id, depends_on_id) VALUES (%s,%s)", r.db.ph(1), r.db.ph(2)),
				sq.ID, dep,
			)
		}
	}
	if err := r.appendEventTx(ctx, tx, task.ID, "TASK_CREATED", map[string]any{
		"question": task.Question,
	}); err != nil {
		return domain.ResearchTask{}, err
	}
	if err := tx.Commit(); err != nil {
		return domain.ResearchTask{}, err
	}
	return task, nil
}

func (r *ResearchRepository) Get(ctx context.Context, researchID string) (domain.ResearchTask, error) {
	var task domain.ResearchTask
	var goal sql.NullString
	var status, budgetRaw, createdRaw, updatedRaw string
	err := r.db.DB.QueryRowContext(ctx,
		fmt.Sprintf("SELECT id, question, goal, original_language, status, budget, current_round, created_at, updated_at FROM research_tasks WHERE id = %s", r.db.ph(1)),
		researchID,
	).Scan(&task.ID, &task.Question, &goal, &task.OriginalLanguage, &status, &budgetRaw, &task.CurrentRound, &createdRaw, &updatedRaw)
	if errors.Is(err, sql.ErrNoRows) {
		return domain.ResearchTask{}, ErrResearchNotFound
	}
	if err != nil {
		return domain.ResearchTask{}, err
	}
	if goal.Valid {
		s := goal.String
		task.Goal = &s
	}
	task.Status = domain.ResearchStatus(status)
	task.Budget = domain.DefaultResearchBudget()
	_ = json.Unmarshal([]byte(budgetRaw), &task.Budget)
	task.CreatedAt = parseTime(createdRaw)
	task.UpdatedAt = parseTime(updatedRaw)

	sqRows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf(`SELECT id, research_id, ordinal, objective, evidence_requirements, target_languages, target_sources, completed, unresolved_questions
			FROM sub_questions WHERE research_id = %s ORDER BY ordinal`, r.db.ph(1)),
		researchID,
	)
	if err != nil {
		return domain.ResearchTask{}, err
	}
	defer sqRows.Close()
	task.SubQuestions = []domain.SubQuestion{}
	byID := map[string]int{}
	for sqRows.Next() {
		var sq domain.SubQuestion
		var erRaw, tlRaw, tsRaw, uqRaw string
		if err := sqRows.Scan(&sq.ID, &sq.ResearchID, &sq.Ordinal, &sq.Objective, &erRaw, &tlRaw, &tsRaw, &sq.Completed, &uqRaw); err != nil {
			return domain.ResearchTask{}, err
		}
		_ = json.Unmarshal([]byte(erRaw), &sq.EvidenceRequirements)
		_ = json.Unmarshal([]byte(tlRaw), &sq.TargetLanguages)
		_ = json.Unmarshal([]byte(tsRaw), &sq.TargetSources)
		_ = json.Unmarshal([]byte(uqRaw), &sq.UnresolvedQuestions)
		if sq.EvidenceRequirements == nil {
			sq.EvidenceRequirements = []string{}
		}
		if sq.TargetLanguages == nil {
			sq.TargetLanguages = []string{}
		}
		if sq.TargetSources == nil {
			sq.TargetSources = []string{}
		}
		if sq.UnresolvedQuestions == nil {
			sq.UnresolvedQuestions = []string{}
		}
		sq.DependsOn = []string{}
		byID[sq.ID] = len(task.SubQuestions)
		task.SubQuestions = append(task.SubQuestions, sq)
	}
	if len(task.SubQuestions) > 0 {
		depRows, err := r.db.DB.QueryContext(ctx,
			fmt.Sprintf(`SELECT d.sub_question_id, d.depends_on_id FROM question_dependencies d
				JOIN sub_questions sq ON sq.id = d.sub_question_id
				WHERE sq.research_id = %s`, r.db.ph(1)),
			researchID,
		)
		if err == nil {
			defer depRows.Close()
			for depRows.Next() {
				var sqID, depID string
				if depRows.Scan(&sqID, &depID) == nil {
					if idx, ok := byID[sqID]; ok {
						task.SubQuestions[idx].DependsOn = append(task.SubQuestions[idx].DependsOn, depID)
					}
				}
			}
		}
	}
	return task, nil
}

func (r *ResearchRepository) ChangeStatus(ctx context.Context, researchID string, target domain.ResearchStatus, payload map[string]any) (domain.ResearchTask, error) {
	task, err := r.Get(ctx, researchID)
	if err != nil {
		return domain.ResearchTask{}, err
	}
	next, err := domain.Transition(task.Status, target)
	if err != nil {
		return domain.ResearchTask{}, err
	}
	now := time.Now().UTC()
	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return domain.ResearchTask{}, err
	}
	defer tx.Rollback()
	if err := requireUpdate(tx.ExecContext(ctx,
		fmt.Sprintf("UPDATE research_tasks SET status = %s, updated_at = %s WHERE id = %s AND status = %s", r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4)),
		string(next), formatTime(now), researchID, string(task.Status),
	)); err != nil {
		return domain.ResearchTask{}, err
	}
	if payload == nil {
		payload = map[string]any{}
	}
	payload["from"] = string(task.Status)
	payload["to"] = string(next)
	evType := "STATUS_CHANGED"
	if target == domain.StatusCancelled {
		evType = "TASK_CANCELLED"
		if _, err := tx.ExecContext(ctx,
			fmt.Sprintf("UPDATE query_variants SET status = 'cancelled', completed_at = %s WHERE research_id = %s AND status IN ('pending','running','failed')",
				r.db.ph(1), r.db.ph(2)),
			formatTime(now), researchID,
		); err != nil {
			return domain.ResearchTask{}, err
		}
		field := "json_extract(payload, '$.research_id')"
		if r.db.Dialect == DialectPostgres {
			field = "payload->>'research_id'"
		}
		if _, err := tx.ExecContext(ctx, fmt.Sprintf("UPDATE worker_jobs SET status='cancelled', lease_owner=NULL, lease_expires_at=NULL, updated_at=%s WHERE job_type IN ('research','research.execute') AND status IN ('running','queued') AND %s=%s", r.db.ph(1), field, r.db.ph(2)), formatTime(now), researchID); err != nil {
			return domain.ResearchTask{}, err
		}
	}
	if err := r.appendEventTx(ctx, tx, researchID, evType, payload); err != nil {
		return domain.ResearchTask{}, err
	}
	if err := r.db.commitResearchWrite(ctx, tx); err != nil {
		return domain.ResearchTask{}, err
	}
	task.Status = next
	task.UpdatedAt = now
	return task, nil
}

func (r *ResearchRepository) Events(ctx context.Context, researchID string) ([]domain.ResearchEvent, error) {
	if _, err := r.Get(ctx, researchID); err != nil {
		return nil, err
	}
	rows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf("SELECT id, research_id, event_type, sequence, occurred_at, payload FROM research_events WHERE research_id = %s ORDER BY sequence", r.db.ph(1)),
		researchID,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []domain.ResearchEvent{}
	for rows.Next() {
		var ev domain.ResearchEvent
		var occurredRaw, payloadRaw string
		if err := rows.Scan(&ev.ID, &ev.ResearchID, &ev.EventType, &ev.Sequence, &occurredRaw, &payloadRaw); err != nil {
			return nil, err
		}
		ev.OccurredAt = parseTime(occurredRaw)
		ev.Payload = map[string]any{}
		_ = json.Unmarshal([]byte(payloadRaw), &ev.Payload)
		out = append(out, ev)
	}
	return out, nil
}

func (r *ResearchRepository) RecordEvent(ctx context.Context, researchID, eventType string, payload map[string]any) error {
	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err := r.appendEventTx(ctx, tx, researchID, eventType, payload); err != nil {
		return err
	}
	return tx.Commit()
}

func (r *ResearchRepository) appendEventTx(ctx context.Context, tx *sql.Tx, researchID, eventType string, payload map[string]any) error {
	var maxSeq int
	if err := tx.QueryRowContext(ctx,
		fmt.Sprintf("SELECT COALESCE(MAX(sequence), 0) FROM research_events WHERE research_id = %s", r.db.ph(1)),
		researchID,
	).Scan(&maxSeq); err != nil {
		return err
	}
	if payload == nil {
		payload = map[string]any{}
	}
	raw, _ := json.Marshal(payload)
	_, err := tx.ExecContext(ctx,
		fmt.Sprintf("INSERT INTO research_events (id, research_id, event_type, sequence, occurred_at, payload) VALUES (%s,%s,%s,%s,%s,%s)",
			r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6)),
		uuid.NewString(), researchID, eventType, maxSeq+1, formatTime(time.Now().UTC()), string(raw),
	)
	return err
}

func (r *ResearchRepository) ApplyPlan(ctx context.Context, researchID, origLang string, subQuestions []domain.SubQuestion, queries []domain.QueryVariant) error {
	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	var existingCount int
	_ = tx.QueryRowContext(ctx,
		fmt.Sprintf("SELECT COUNT(*) FROM sub_questions WHERE research_id = %s", r.db.ph(1)),
		researchID,
	).Scan(&existingCount)
	if existingCount > 0 {
		return errors.New("research task already has a persisted plan")
	}
	now := formatTime(time.Now().UTC())
	if err := requireUpdate(tx.ExecContext(ctx,
		fmt.Sprintf("UPDATE research_tasks SET original_language = %s, status = 'planned', updated_at = %s WHERE id = %s AND status = 'draft'",
			r.db.ph(1), r.db.ph(2), r.db.ph(3)),
		origLang, now, researchID,
	)); err != nil {
		return err
	}
	for i, sq := range subQuestions {
		erJSON, _ := json.Marshal(nonNilSlice(sq.EvidenceRequirements))
		tlJSON, _ := json.Marshal(nonNilSlice(sq.TargetLanguages))
		tsJSON, _ := json.Marshal(nonNilSlice(sq.TargetSources))
		if _, err := tx.ExecContext(ctx,
			fmt.Sprintf(`INSERT INTO sub_questions (id, research_id, ordinal, objective, evidence_requirements, target_languages, target_sources, completed, unresolved_questions)
				VALUES (%s,%s,%s,%s,%s,%s,%s,FALSE,'[]')`,
				r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6), r.db.ph(7)),
			sq.ID, researchID, i, sq.Objective, string(erJSON), string(tlJSON), string(tsJSON),
		); err != nil {
			return err
		}
	}
	for _, sq := range subQuestions {
		for _, dep := range sq.DependsOn {
			if _, err := tx.ExecContext(ctx,
				fmt.Sprintf("INSERT INTO question_dependencies (sub_question_id, depends_on_id) VALUES (%s,%s)", r.db.ph(1), r.db.ph(2)),
				sq.ID, dep,
			); err != nil {
				return err
			}
		}
	}
	for _, q := range queries {
		srcJSON, _ := json.Marshal(nonNilSlice(q.Sources))
		termJSON, _ := json.Marshal(nonNilSlice(q.CanonicalTerms))
		round := q.ExpansionRound
		if round < 1 {
			round = 1
		}
		if _, err := tx.ExecContext(ctx,
			fmt.Sprintf(`INSERT INTO query_variants (id, research_id, sub_question_id, language, query, expansion_round, canonical_terms, sources, purpose, status, attempts, result_count, failure_count)
				VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',0,0,0)`,
				r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6), r.db.ph(7), r.db.ph(8), r.db.ph(9)),
			q.ID, researchID, q.SubQuestionID, q.Language, q.Query, round, string(termJSON), string(srcJSON), q.Purpose,
		); err != nil {
			return err
		}
	}
	if err := r.appendEventTx(ctx, tx, researchID, "SEARCH_PLAN_CREATED", map[string]any{
		"sub_questions_count": len(subQuestions),
		"queries_count":       len(queries),
	}); err != nil {
		return err
	}
	return r.db.commitResearchWrite(ctx, tx)
}

func (r *ResearchRepository) AddQueryVariant(ctx context.Context, q domain.QueryVariant) error {
	srcJSON, _ := json.Marshal(nonNilSlice(q.Sources))
	termJSON, _ := json.Marshal(nonNilSlice(q.CanonicalTerms))
	round := q.ExpansionRound
	if round < 1 {
		round = 1
	}
	_, err := r.db.DB.ExecContext(ctx,
		fmt.Sprintf(`INSERT INTO query_variants (id, research_id, sub_question_id, language, query, expansion_round, canonical_terms, sources, purpose, status, attempts, result_count, failure_count)
			VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',0,0,0)`,
			r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6), r.db.ph(7), r.db.ph(8), r.db.ph(9)),
		q.ID, q.ResearchID, q.SubQuestionID, q.Language, q.Query, round, string(termJSON), string(srcJSON), q.Purpose,
	)
	return err
}

func (r *ResearchRepository) LoadQueries(ctx context.Context, researchID string) ([]domain.QueryVariant, error) {
	rows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf(`SELECT id, research_id, sub_question_id, language, query, expansion_round, canonical_terms, sources, purpose, status, attempts, result_count, failure_count
			FROM query_variants WHERE research_id = %s ORDER BY expansion_round, id`, r.db.ph(1)),
		researchID,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []domain.QueryVariant{}
	for rows.Next() {
		var q domain.QueryVariant
		var termsRaw, sourcesRaw string
		if err := rows.Scan(&q.ID, &q.ResearchID, &q.SubQuestionID, &q.Language, &q.Query, &q.ExpansionRound, &termsRaw, &sourcesRaw, &q.Purpose, &q.Status, &q.Attempts, &q.ResultCount, &q.FailureCount); err != nil {
			return nil, err
		}
		_ = json.Unmarshal([]byte(termsRaw), &q.CanonicalTerms)
		_ = json.Unmarshal([]byte(sourcesRaw), &q.Sources)
		out = append(out, q)
	}
	return out, nil
}

func requireUpdate(result sql.Result, err error) error {
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if err == nil && n != 1 {
		return errors.New("research state changed during operation")
	}
	return err
}

func (r *ResearchRepository) MarkQueryStarted(ctx context.Context, queryID string) error {
	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err := requireUpdate(tx.ExecContext(ctx,
		fmt.Sprintf("UPDATE query_variants SET status = 'running', attempts = attempts + 1, completed_at = NULL WHERE id = %s AND (status IN ('pending','running','failed') OR (status='completed' AND failure_count>0)) AND EXISTS (SELECT 1 FROM research_tasks WHERE id=query_variants.research_id AND status='running')", r.db.ph(1)),
		queryID,
	)); err != nil {
		return err
	}
	return r.db.commitResearchWrite(ctx, tx)
}

func (r *ResearchRepository) PersistSearchResponse(ctx context.Context, queryID string, resp domain.QuickSearchResponse) error {
	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	now := formatTime(time.Now().UTC())
	for rank, merged := range resp.Results {
		var existingID, existingPayloadRaw string
		err := tx.QueryRowContext(ctx,
			fmt.Sprintf("SELECT id, raw_payload FROM search_results WHERE canonical_key = %s", r.db.ph(1)),
			merged.CanonicalKey,
		).Scan(&existingID, &existingPayloadRaw)
		if errors.Is(err, sql.ErrNoRows) {
			res := merged.Primary
			existingID = res.ID
			if existingID == "" {
				existingID = uuid.NewString()
			}
			occs := make([]map[string]any, 0, len(merged.Occurrences))
			for _, o := range merged.Occurrences {
				occs = append(occs, map[string]any{
					"id": o.ID, "source_id": o.SourceID, "adapter_id": o.AdapterID,
					"channel": string(o.Channel), "result_type": o.ResultType,
					"title": o.Title, "url": o.URL,
				})
			}
			payloadMap := map[string]any{
				"primary":     res.RawPayload,
				"occurrences": occs,
				"discoveries": map[string]any{queryID: occs},
			}
			payloadJSON, _ := json.Marshal(payloadMap)
			authJSON, _ := json.Marshal(nonNilSlice(res.Authors))
			extJSON, _ := json.Marshal(res.ExternalIdentifiers)
			if res.ExternalIdentifiers == nil {
				extJSON = []byte("{}")
			}
			var lang, snip, pub any
			if res.OriginalLanguage != nil {
				lang = *res.OriginalLanguage
			}
			if res.Snippet != nil {
				snip = *res.Snippet
			}
			if res.PublishedAt != nil {
				pub = formatTime(*res.PublishedAt)
			}
			if _, err := tx.ExecContext(ctx,
				fmt.Sprintf(`INSERT INTO search_results (id, canonical_key, canonical_url, source_id, adapter_id, channel, result_type, title, original_language, snippet, published_at, retrieved_at, authors, external_identifiers, raw_payload)
					VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)`,
					r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6), r.db.ph(7), r.db.ph(8),
					r.db.ph(9), r.db.ph(10), r.db.ph(11), r.db.ph(12), r.db.ph(13), r.db.ph(14), r.db.ph(15)),
				existingID, merged.CanonicalKey, res.URL, res.SourceID, res.AdapterID, string(res.Channel),
				res.ResultType, res.Title, lang, snip, pub, formatTime(res.RetrievedAt),
				string(authJSON), string(extJSON), string(payloadJSON),
			); err != nil {
				return err
			}
		} else if err == nil {
			payloadMap := map[string]any{}
			_ = json.Unmarshal([]byte(existingPayloadRaw), &payloadMap)
			disc, _ := payloadMap["discoveries"].(map[string]any)
			if disc == nil {
				disc = map[string]any{}
			}
			occs := make([]map[string]any, 0, len(merged.Occurrences))
			for _, o := range merged.Occurrences {
				occs = append(occs, map[string]any{
					"id": o.ID, "source_id": o.SourceID, "adapter_id": o.AdapterID,
					"channel": string(o.Channel), "result_type": o.ResultType,
					"title": o.Title, "url": o.URL,
				})
			}
			disc[queryID] = occs
			payloadMap["discoveries"] = disc
			pJSON, _ := json.Marshal(payloadMap)
			if _, err := tx.ExecContext(ctx,
				fmt.Sprintf("UPDATE search_results SET raw_payload = %s WHERE id = %s", r.db.ph(1), r.db.ph(2)),
				string(pJSON), existingID,
			); err != nil {
				return err
			}
		} else {
			return err
		}
		var discExists int
		err = tx.QueryRowContext(ctx,
			fmt.Sprintf("SELECT 1 FROM query_result_discoveries WHERE query_id = %s AND result_id = %s", r.db.ph(1), r.db.ph(2)),
			queryID, existingID,
		).Scan(&discExists)
		if errors.Is(err, sql.ErrNoRows) {
			if _, err := tx.ExecContext(ctx,
				fmt.Sprintf("INSERT INTO query_result_discoveries (query_id, result_id, rank) VALUES (%s,%s,%s)", r.db.ph(1), r.db.ph(2), r.db.ph(3)),
				queryID, existingID, rank+1,
			); err != nil {
				return err
			}
		} else if err != nil {
			return err
		}
	}
	qStatus := "completed"
	if len(resp.Results) == 0 && len(resp.Failures) > 0 {
		qStatus = "failed"
	}
	if err := requireUpdate(tx.ExecContext(ctx,
		fmt.Sprintf("UPDATE query_variants SET status = %s, result_count = %s, failure_count = %s, completed_at = %s WHERE id = %s AND status = 'running'",
			r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5)),
		qStatus, len(resp.Results), len(resp.Failures), now, queryID,
	)); err != nil {
		return err
	}
	return r.db.commitResearchWrite(ctx, tx)
}

func (r *ResearchRepository) ReconcileCancelledQueries(ctx context.Context) error {
	now := formatTime(time.Now().UTC())
	_, err := r.db.DB.ExecContext(ctx,
		fmt.Sprintf(`UPDATE query_variants SET status = 'cancelled', completed_at = %s
			WHERE research_id IN (SELECT id FROM research_tasks WHERE status = 'cancelled')
			AND status IN ('pending','running','failed')`, r.db.ph(1)),
		now,
	)
	return err
}

// FinishRound commits coverage and result events only while this round still owns the task.
func (r *ResearchRepository) FinishRound(ctx context.Context, lease *JobLease, task domain.ResearchTask, covered map[string]bool, target domain.ResearchStatus, payload map[string]any) error {
	if _, err := domain.Transition(domain.StatusRunning, target); err != nil {
		return err
	}
	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err := requireUpdate(tx.ExecContext(ctx, fmt.Sprintf("UPDATE research_tasks SET current_round=current_round+1,status=%s,updated_at=%s WHERE id=%s AND status='running' AND current_round=%s", r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4)), string(target), formatTime(time.Now().UTC()), task.ID, task.CurrentRound)); err != nil {
		return err
	}
	for _, sq := range task.SubQuestions {
		id := sq.ID
		ok := covered[id]
		unres := "[]"
		if !ok {
			b, _ := json.Marshal([]string{"本轮未找到足够的独立有效结果"})
			unres = string(b)
		}
		if _, err := tx.ExecContext(ctx,
			fmt.Sprintf("UPDATE sub_questions SET completed = %s, unresolved_questions = %s WHERE id = %s", r.db.ph(1), r.db.ph(2), r.db.ph(3)),
			ok, unres, id,
		); err != nil {
			return err
		}
	}
	if err := r.appendEventTx(ctx, tx, task.ID, "RESULTS_MERGED", payload); err != nil {
		return err
	}
	if err := r.appendEventTx(ctx, tx, task.ID, "STATUS_CHANGED", map[string]any{"from": "running", "to": string(target)}); err != nil {
		return err
	}
	if lease != nil {
		if lease.Payload["research_id"] != task.ID {
			return ErrStaleLease
		}
		if err := r.db.settleJob(ctx, tx, lease, "completed", ""); err != nil {
			return err
		}
	}
	return tx.Commit()
}

func (r *ResearchRepository) SearchSummary(ctx context.Context, researchID string) map[string]int {
	var qCount, resCount int
	_ = r.db.DB.QueryRowContext(ctx,
		fmt.Sprintf("SELECT COUNT(*) FROM query_variants WHERE research_id = %s", r.db.ph(1)), researchID).Scan(&qCount)
	_ = r.db.DB.QueryRowContext(ctx,
		fmt.Sprintf(`SELECT COUNT(DISTINCT d.result_id) FROM query_result_discoveries d
			JOIN query_variants q ON q.id = d.query_id WHERE q.research_id = %s`, r.db.ph(1)), researchID).Scan(&resCount)
	return map[string]int{"queries": qCount, "unique_results": resCount}
}

func (r *ResearchRepository) QueryProgress(ctx context.Context, researchID string) map[string]int {
	counts := map[string]int{"pending": 0, "running": 0, "completed": 0, "failed": 0, "cancelled": 0}
	rows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf("SELECT status, COUNT(*) FROM query_variants WHERE research_id = %s GROUP BY status", r.db.ph(1)), researchID)
	total := 0
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var s string
			var c int
			if rows.Scan(&s, &c) == nil {
				counts[s] = c
				total += c
			}
		}
	}
	var withRes int
	_ = r.db.DB.QueryRowContext(ctx,
		fmt.Sprintf("SELECT COUNT(*) FROM query_variants WHERE research_id = %s AND result_count > 0", r.db.ph(1)), researchID).Scan(&withRes)
	counts["total"] = total
	counts["with_results"] = withRes
	return counts
}

func (r *ResearchRepository) CoverageMatrix(ctx context.Context, researchID string) []map[string]any {
	task, err := r.Get(ctx, researchID)
	if err != nil {
		return []map[string]any{}
	}
	out := make([]map[string]any, 0, len(task.SubQuestions))
	for _, sq := range task.SubQuestions {
		out = append(out, map[string]any{
			"sub_question_id":      sq.ID,
			"objective":            sq.Objective,
			"languages":            sq.TargetLanguages,
			"sources":              sq.TargetSources,
			"completed":            sq.Completed,
			"unresolved_questions": sq.UnresolvedQuestions,
		})
	}
	return out
}

func (r *ResearchRepository) ResultRecords(ctx context.Context, researchID string, limit int) ([]map[string]any, error) {
	rows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf(`SELECT sr.id, sr.canonical_key, sr.canonical_url, sr.title, sr.snippet, sr.source_id, sr.adapter_id,
			sr.channel, sr.result_type, sr.original_language, sr.published_at, sr.authors, sr.external_identifiers, d.rank, d.query_id
			FROM search_results sr
			JOIN query_result_discoveries d ON d.result_id = sr.id
			JOIN query_variants q ON q.id = d.query_id
			WHERE q.research_id = %s
			ORDER BY d.rank`, r.db.ph(1)),
		researchID,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	byID := map[string]map[string]any{}
	order := []string{}
	for rows.Next() {
		var id, ckey, curl, title, sid, aid, ch, rtype, authRaw, extRaw, qid string
		var snip, lang, pub sql.NullString
		var rank sql.NullInt64
		if err := rows.Scan(&id, &ckey, &curl, &title, &snip, &sid, &aid, &ch, &rtype, &lang, &pub, &authRaw, &extRaw, &rank, &qid); err != nil {
			return nil, err
		}
		rec, exists := byID[id]
		if !exists {
			var authors []string
			_ = json.Unmarshal([]byte(authRaw), &authors)
			if authors == nil {
				authors = []string{}
			}
			ext := map[string]string{}
			_ = json.Unmarshal([]byte(extRaw), &ext)
			var snipVal, langVal, pubVal any
			if snip.Valid {
				snipVal = snip.String
			}
			if lang.Valid {
				langVal = lang.String
			}
			if pub.Valid {
				pubVal = parseTime(pub.String).Format(time.RFC3339Nano)
			}
			var bestRank any
			if rank.Valid {
				bestRank = int(rank.Int64)
			}
			rec = map[string]any{
				"result_id":            id,
				"canonical_key":        ckey,
				"url":                  curl,
				"title":                title,
				"snippet":              snipVal,
				"source_id":            sid,
				"adapter_id":           aid,
				"channel":              ch,
				"result_type":          rtype,
				"original_language":    langVal,
				"published_at":         pubVal,
				"authors":              authors,
				"external_identifiers": ext,
				"best_rank":            bestRank,
				"query_ids":            []string{},
			}
			byID[id] = rec
			order = append(order, id)
		} else if rank.Valid {
			if cur, ok := rec["best_rank"].(int); !ok || int(rank.Int64) < cur {
				rec["best_rank"] = int(rank.Int64)
			}
		}
		qids := rec["query_ids"].([]string)
		rec["query_ids"] = append(qids, qid)
	}
	out := make([]map[string]any, 0, len(order))
	for _, id := range order {
		out = append(out, byID[id])
		if limit > 0 && len(out) >= limit {
			break
		}
	}
	return out, nil
}

func (r *ResearchRepository) RecentExactSearchResults(ctx context.Context, sourceID string, cmd domain.QuickSearchCommand, maxAgeHours int) ([]domain.SearchResult, error) {
	if maxAgeHours <= 0 {
		maxAgeHours = 24
	}
	cutoff := formatTime(time.Now().UTC().Add(-time.Duration(maxAgeHours) * time.Hour))
	q := fmt.Sprintf(`SELECT sr.id, sr.source_id, sr.adapter_id, sr.channel, sr.result_type, sr.title, sr.canonical_url,
		sr.original_language, sr.snippet, sr.published_at, sr.retrieved_at, sr.authors, sr.external_identifiers, sr.raw_payload, sr.canonical_key
		FROM search_results sr
		JOIN query_result_discoveries d ON d.result_id = sr.id
		JOIN query_variants qv ON qv.id = d.query_id
		WHERE qv.query = %s AND qv.completed_at >= %s AND sr.source_id = %s
		ORDER BY qv.completed_at DESC, d.rank`, r.db.ph(1), r.db.ph(2), r.db.ph(3))
	rows, err := r.db.DB.QueryContext(ctx, q, cmd.Query, cutoff, sourceID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []domain.SearchResult{}
	seen := map[string]bool{}
	maxRes := cmd.MaxResultsPerSource
	if maxRes <= 0 {
		maxRes = 10
	}
	for rows.Next() {
		var sr domain.SearchResult
		var ch, retRaw, authRaw, extRaw, pRaw, ckey string
		var lang, snip, pub sql.NullString
		if err := rows.Scan(&sr.ID, &sr.SourceID, &sr.AdapterID, &ch, &sr.ResultType, &sr.Title, &sr.URL,
			&lang, &snip, &pub, &retRaw, &authRaw, &extRaw, &pRaw, &ckey); err != nil {
			return nil, err
		}
		if seen[ckey] {
			continue
		}
		seen[ckey] = true
		sr.Channel = domain.Channel(ch)
		if lang.Valid {
			s := lang.String
			sr.OriginalLanguage = &s
		}
		if snip.Valid {
			s := snip.String
			sr.Snippet = &s
		}
		if pub.Valid {
			t := parseTime(pub.String)
			sr.PublishedAt = &t
		}
		sr.RetrievedAt = parseTime(retRaw)
		_ = json.Unmarshal([]byte(authRaw), &sr.Authors)
		_ = json.Unmarshal([]byte(extRaw), &sr.ExternalIdentifiers)
		_ = json.Unmarshal([]byte(pRaw), &sr.RawPayload)
		out = append(out, sr)
		if len(out) >= maxRes {
			break
		}
	}
	return out, nil
}

func (r *ResearchRepository) EvidenceCoverage(ctx context.Context, researchID string) (map[string]map[string]map[string]bool, error) {
	rows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf(`SELECT qv.id, qv.sub_question_id, sr.source_id, sr.channel, sr.result_type, sr.canonical_url, sr.raw_payload
			FROM query_variants qv
			JOIN query_result_discoveries d ON d.query_id = qv.id
			JOIN search_results sr ON sr.id = d.result_id
			WHERE qv.research_id = %s`, r.db.ph(1)),
		researchID,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	cov := map[string]map[string]map[string]bool{}
	for rows.Next() {
		var qid, sqID, sid, ch, rtype, curl, pRaw string
		if rows.Scan(&qid, &sqID, &sid, &ch, &rtype, &curl, &pRaw) != nil {
			continue
		}
		entry, ok := cov[sqID]
		if !ok {
			entry = map[string]map[string]bool{
				"sources":      {},
				"channels":     {},
				"result_types": {},
				"hosts":        {},
			}
			cov[sqID] = entry
		}
		entry["result_types"][rtype] = true
		if u, err := url.Parse(curl); err == nil && u.Hostname() != "" {
			entry["hosts"][strings.ToLower(u.Hostname())] = true
		}
		entry["sources"][sid] = true
		entry["channels"][ch] = true
		var pMap map[string]any
		if json.Unmarshal([]byte(pRaw), &pMap) == nil {
			if disc, ok := pMap["discoveries"].(map[string]any); ok {
				if list, ok := disc[qid].([]any); ok {
					for _, raw := range list {
						if m, ok := raw.(map[string]any); ok {
							if s, ok := m["source_id"].(string); ok && s != "" {
								entry["sources"][s] = true
							}
							if c, ok := m["channel"].(string); ok && c != "" {
								entry["channels"][c] = true
							}
						}
					}
				}
			}
		}
	}
	return cov, nil
}

func (r *ResearchRepository) AcquisitionCandidates(ctx context.Context, researchID string, limit int) ([]map[string]any, error) {
	records, err := r.ResultRecords(ctx, researchID, 5000)
	if err != nil {
		return nil, err
	}
	acqRows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf("SELECT result_id FROM result_documents WHERE research_id = %s", r.db.ph(1)), researchID,
	)
	acquired := map[string]bool{}
	if err == nil {
		defer acqRows.Close()
		for acqRows.Next() {
			var id string
			if acqRows.Scan(&id) == nil {
				acquired[id] = true
			}
		}
	}
	queries, _ := r.LoadQueries(ctx, researchID)
	qCtx := make([]map[string]any, 0, len(queries))
	for _, q := range queries {
		qCtx = append(qCtx, map[string]any{
			"query_id":        q.ID,
			"query":           q.Query,
			"sub_question_id": q.SubQuestionID,
		})
	}
	pending := make([]map[string]any, 0, len(records))
	for _, rec := range records {
		if id, ok := rec["result_id"].(string); ok && !acquired[id] {
			pending = append(pending, rec)
		}
	}
	if len(pending) == 0 {
		return []map[string]any{}, nil
	}
	if r.rust != nil {
		if ranked, err := r.rust.RankCandidates(ctx, qCtx, pending, limit); err == nil {
			return ranked, nil
		}
	}
	sort.SliceStable(pending, func(i, j int) bool {
		ri, _ := pending[i]["best_rank"].(int)
		rj, _ := pending[j]["best_rank"].(int)
		if ri == 0 {
			ri = 10000
		}
		if rj == 0 {
			rj = 10000
		}
		return ri < rj
	})
	if limit > 0 && len(pending) > limit {
		return pending[:limit], nil
	}
	return pending, nil
}

func nonNilSlice(s []string) []string {
	if s == nil {
		return []string{}
	}
	return s
}
