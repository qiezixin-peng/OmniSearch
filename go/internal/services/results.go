package services

import (
	"context"
	"omnisearch/internal/domain"
)

// ResearchResult provides the same evidence and coverage for HTTP and MCP.
func (r *Runtime) ResearchResult(ctx context.Context, rid string, limit int) (map[string]any, error) {
	task, err := r.Repository.Get(ctx, rid)
	if err != nil {
		return nil, err
	}
	evs, err := r.Repository.Events(ctx, rid)
	if err != nil {
		return nil, err
	}
	var mergedPayload map[string]any
	for i := len(evs) - 1; i >= 0; i-- {
		if evs[i].EventType == "RESULTS_MERGED" {
			mergedPayload = evs[i].Payload
			break
		}
	}
	records, err := r.Repository.ResultRecords(ctx, rid, limit)
	if err != nil {
		return nil, err
	}
	evDocs, err := r.Documents.EvidenceForResearch(ctx, rid)
	if err != nil {
		return nil, err
	}
	results := make([]map[string]any, 0, len(records))
	for _, rec := range records {
		resID, _ := rec["result_id"].(string)
		doc := evDocs[resID]
		cl := 0
		if doc != nil {
			cl, _ = doc["content_length"].(int)
		}
		var assess any
		if r.Rust != nil {
			sid, _ := rec["source_id"].(string)
			rt, _ := rec["result_type"].(string)
			u, _ := rec["url"].(string)
			if a, err := r.Rust.EvaluateEvidence(ctx, domain.EvidenceItem{
				SourceID: sid, ResultType: rt, URL: u, ContentLength: cl,
			}); err == nil {
				assess = a
			}
		}
		item := map[string]any{}
		for k, v := range rec {
			item[k] = v
		}
		item["document"] = doc
		item["evidence_assessment"] = assess
		results = append(results, item)
	}
	var quality any
	retFail := any([]any{})
	acqFail := any([]any{})
	if mergedPayload != nil {
		quality = map[string]any{
			"gate_passed": mergedPayload["quality_gate_passed"],
			"issues":      mergedPayload["quality_issues"],
		}
		if rf := mergedPayload["source_failure_breakdown"]; rf != nil {
			retFail = rf
		}
		if af := mergedPayload["acquisition_failure_details"]; af != nil {
			acqFail = af
		}
	}
	return map[string]any{
		"agent_next_action": "Synthesize the evidence with citations, conflicts and open gaps.", "research_id": rid,
		"status":               string(task.Status),
		"summary":              r.Repository.SearchSummary(ctx, rid),
		"query_progress":       r.Repository.QueryProgress(ctx, rid),
		"coverage_matrix":      r.Repository.CoverageMatrix(ctx, rid),
		"quality":              quality,
		"retrieval_failures":   retFail,
		"acquisition_failures": acqFail,
		"results":              results,
	}, nil
}
