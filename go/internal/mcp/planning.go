package mcp

import (
	"context"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"github.com/google/uuid"
	"omnisearch/internal/domain"
)

var questionKey = regexp.MustCompile("^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")

func appendUnique(items []string, v string) []string {
	if v != "" && !slices.Contains(items, v) {
		return append(items, v)
	}
	return items
}

func parsePlan(args map[string]any, b domain.ResearchBudget, channels map[string]domain.Channel) ([]domain.SubQuestion, []domain.QueryVariant, error) {
	rawSQ, _ := args["sub_questions"].([]any)
	rawQ, _ := args["queries"].([]any)
	if len(rawSQ) == 0 || len(rawQ) == 0 || len(rawSQ) > b.MaxSubQuestions || len(rawQ) > b.MaxQueries {
		return nil, nil, fmt.Errorf("provide both sub_questions and queries within the research budget")
	}
	ids := map[string]string{}
	sqs := make([]domain.SubQuestion, len(rawSQ))
	for i, raw := range rawSQ {
		m, _ := raw.(map[string]any)
		key, obj := strArg(m, "key"), strArg(m, "objective")
		if !questionKey.MatchString(key) || ids[key] != "" || utf8.RuneCountInString(obj) < 3 || utf8.RuneCountInString(obj) > 1000 {
			return nil, nil, fmt.Errorf("invalid or duplicate sub-question %q", key)
		}
		ids[key] = uuid.NewString()
		sqs[i] = domain.SubQuestion{ID: ids[key], Ordinal: i, Objective: obj, EvidenceRequirements: strSliceArg(m, "evidence_requirements")}
	}
	for i, raw := range rawSQ {
		for _, key := range strSliceArg(raw.(map[string]any), "depends_on") {
			if ids[key] == "" || ids[key] == sqs[i].ID {
				return nil, nil, fmt.Errorf("invalid dependency %q", key)
			}
			sqs[i].DependsOn = appendUnique(sqs[i].DependsOn, ids[key])
		}
	}
	qs := make([]domain.QueryVariant, len(rawQ))
	seen := map[domain.Channel]bool{}
	for i, raw := range rawQ {
		m, _ := raw.(map[string]any)
		id := ids[strArg(m, "sub_question_key")]
		lang, q, src := strArg(m, "language"), strArg(m, "query"), strSliceArg(m, "sources")
		if id == "" || len(lang) < 2 || len(lang) > 35 || strings.TrimSpace(q) == "" || utf8.RuneCountInString(q) > 2000 || len(src) == 0 {
			return nil, nil, fmt.Errorf("invalid planned query %d", i)
		}
		for _, sid := range src {
			ch, ok := channels[sid]
			if !ok {
				return nil, nil, fmt.Errorf("unconfigured source %q", sid)
			}
			seen[ch] = true
		}
		qs[i] = domain.QueryVariant{ID: uuid.NewString(), SubQuestionID: id, Query: q, Language: lang, Sources: src, Purpose: strArg(m, "purpose"), ExpansionRound: 1}
	}
	for _, ch := range []domain.Channel{domain.ChannelAPI, domain.ChannelBrowser} {
		if seen[ch] {
			continue
		}
		candidates := []string{}
		for sid, c := range channels {
			if c == ch {
				candidates = append(candidates, sid)
			}
		}
		if len(candidates) == 0 {
			return nil, nil, fmt.Errorf("no configured %s source", ch)
		}
		slices.Sort(candidates)
		qs[0].Sources = append(qs[0].Sources, candidates[0])
	}
	for i := range sqs {
		sq := &sqs[i]
		for _, q := range qs {
			if q.SubQuestionID == sq.ID {
				sq.TargetLanguages = appendUnique(sq.TargetLanguages, q.Language)
				for _, sid := range q.Sources {
					sq.TargetSources = appendUnique(sq.TargetSources, sid)
				}
			}
		}
		if len(sq.TargetLanguages) == 0 {
			return nil, nil, fmt.Errorf("sub-question without a query")
		}
	}
	return sqs, qs, nil
}

func (s *Server) startResearch(ctx context.Context, args map[string]any, b domain.ResearchBudget) (any, error) {
	question := strArg(args, "question")
	if strings.TrimSpace(question) == "" || b.MaxQueries < 1 || b.MaxRounds < 1 || b.MaxPagesToFetch < 0 {
		return nil, fmt.Errorf("invalid research question or budget")
	}
	channels := s.rt.Search.ConfiguredSourceChannels()
	mode := "heuristic_fallback"
	var sqs []domain.SubQuestion
	var qs []domain.QueryVariant
	var err error
	if args["sub_questions"] != nil || args["queries"] != nil {
		mode = "agent_supplied"
		sqs, qs, err = parsePlan(args, b, channels)
		if err != nil {
			return nil, err
		}
	}
	task, err := s.rt.Repository.Create(ctx, domain.ResearchCreate{Question: question, OriginalLanguage: strArg(args, "original_language"), Budget: &b})
	if err != nil {
		return nil, err
	}
	if mode == "agent_supplied" {
		lang := task.OriginalLanguage
		if lang == "auto" {
			lang = qs[0].Language
		}
		err = s.rt.Repository.ApplyPlan(ctx, task.ID, lang, sqs, qs)
	} else {
		err = s.rt.Research.PlanIfNeeded(ctx, task.ID)
	}
	if err != nil {
		return nil, err
	}
	task, err = s.rt.Repository.Get(ctx, task.ID)
	if err != nil {
		return nil, err
	}
	qs, err = s.rt.Repository.LoadQueries(ctx, task.ID)
	if err != nil {
		return nil, err
	}
	summary := map[string][]string{"api": {}, "browser": {}}
	for _, q := range qs {
		for _, sid := range q.Sources {
			ch := string(channels[sid])
			summary[ch] = appendUnique(summary[ch], sid)
		}
	}
	job, err := s.rt.Jobs.Enqueue(ctx, "research", map[string]any{"research_id": task.ID}, "research:"+task.ID)
	if err != nil {
		return nil, err
	}
	return map[string]any{"research_id": task.ID, "job_id": job, "status": "scheduled", "planning_mode": mode, "sub_questions_count": len(task.SubQuestions), "queries_count": len(qs), "channel_strategy": "required_dual_channel", "channel_sources": summary, "agent_next_action": "Poll research_status, then retrieve research_get_result and get_evidence."}, nil
}
