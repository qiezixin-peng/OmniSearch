package api

import (
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"

	"omnisearch/internal/domain"
	"omnisearch/internal/providers"
	"omnisearch/internal/security"
	"omnisearch/internal/services"
	"omnisearch/internal/storage"
)

type Server struct {
	rt  *services.Runtime
	mux *http.ServeMux
}

func NewServer(rt *services.Runtime) *Server {
	s := &Server{rt: rt, mux: http.NewServeMux()}
	s.routes()
	return s
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	expected := s.rt.Settings.ServiceAPIKey
	if expected != "" && r.URL.Path != "/health" {
		auth := r.Header.Get("Authorization")
		bearer := ""
		if strings.HasPrefix(strings.ToLower(auth), "bearer ") {
			bearer = auth[7:]
		}
		provided := r.Header.Get("X-OmniSearch-Key")
		if provided == "" {
			provided = bearer
		}
		if len(provided) == 0 || subtle.ConstantTimeCompare([]byte(provided), []byte(expected)) != 1 {
			w.Header().Set("WWW-Authenticate", "Bearer")
			writeJSON(w, http.StatusUnauthorized, map[string]string{
				"detail": "valid OmniSearch service credentials are required",
			})
			return
		}
	}
	s.mux.ServeHTTP(w, r)
}

func (s *Server) routes() {
	s.mux.HandleFunc("GET /health", s.handleHealth)
	s.mux.HandleFunc("GET /v1/sources", s.handleListSources)
	s.mux.HandleFunc("GET /v1/sources/{source_id}", s.handleGetSource)
	s.mux.HandleFunc("GET /v1/source-health", s.handleSourceHealth)
	s.mux.HandleFunc("GET /v1/provider-diagnostics", s.handleProviderDiagnostics)
	s.mux.HandleFunc("POST /v1/maintenance", s.handleMaintenance)
	s.mux.HandleFunc("POST /v1/search", s.handleQuickSearch)
	s.mux.HandleFunc("POST /v1/fetch-page", s.handleFetchPage)
	s.mux.HandleFunc("POST /v1/crawl-site", s.handleCrawlSite)
	s.mux.HandleFunc("POST /v1/search-documents", s.handleSearchDocuments)
	s.mux.HandleFunc("POST /v1/map-site", s.handleMapSite)
	s.mux.HandleFunc("POST /v1/extract-structured", s.handleExtractStructured)
	s.mux.HandleFunc("POST /v1/interact-page", s.handleInteractPage)
	s.mux.HandleFunc("DELETE /v1/interact-page/{session_id}", s.handleCloseInteract)
	s.mux.HandleFunc("POST /v1/research", s.handleCreateResearch)
	s.mux.HandleFunc("GET /v1/research/{research_id}", s.handleGetResearch)
	s.mux.HandleFunc("GET /v1/research/{research_id}/events", s.handleGetEvents)
	s.mux.HandleFunc("GET /v1/research/{research_id}/result", s.handleGetResult)
	s.mux.HandleFunc("POST /v1/research/{research_id}/plan", s.handlePlanResearch)
	s.mux.HandleFunc("POST /v1/research/{research_id}/start", s.handleStartResearch)
	s.mux.HandleFunc("POST /v1/research/{research_id}/execute", s.handleExecuteResearch)
	s.mux.HandleFunc("POST /v1/research/{research_id}/complete", s.handleCompleteResearch)
	s.mux.HandleFunc("POST /v1/research/{research_id}/cancel", s.handleCancelResearch)
}

func (s *Server) handleHealth(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok", "version": domain.Version})
}

func (s *Server) handleListSources(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	writeJSON(w, http.StatusOK, s.rt.Registry.List(q.Get("category"), q.Get("channel")))
}

func (s *Server) handleGetSource(w http.ResponseWriter, r *http.Request) {
	sid := r.PathValue("source_id")
	def, err := s.rt.Registry.Get(providers.NormalizeSourceID(sid))
	if err != nil {
		writeJSON(w, http.StatusNotFound, map[string]string{"detail": "search source not found"})
		return
	}
	writeJSON(w, http.StatusOK, def)
}

func (s *Server) handleSourceHealth(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, s.rt.Search.Health(r.Context()))
}

func (s *Server) handleProviderDiagnostics(w http.ResponseWriter, r *http.Request) {
	hours := parseIntQuery(r, "hours", 24)
	limit := parseIntQuery(r, "limit", 100)
	if hours < 1 || hours > 24*90 {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": "hours must be between 1 and 2160"})
		return
	}
	if limit < 1 || limit > 500 {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": "limit must be between 1 and 500"})
		return
	}
	report, err := s.rt.Telemetry.Report(r.Context(), hours, limit)
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	report["runtime"] = s.rt.RuntimeDiagnostics()
	writeJSON(w, http.StatusOK, report)
}

func (s *Server) handleMaintenance(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, s.rt.Maintenance.RunOnce(r.Context(), nil))
}

func (s *Server) handleQuickSearch(w http.ResponseWriter, r *http.Request) {
	var raw map[string]json.RawMessage
	if err := decodeStrictMap(r.Body, &raw); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	b, _ := json.Marshal(raw)
	var cmd domain.QuickSearchCommand
	if err := decodeStrictBytes(b, &cmd); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	if strings.TrimSpace(cmd.Query) == "" {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": "query must not be empty"})
		return
	}
	if _, hasSources := raw["sources"]; !hasSources {
		cmd.Sources = s.rt.Search.SelectDefaultSources(r.Context(), cmd.Query, cmd.Domain)
	}
	writeJSON(w, http.StatusOK, s.rt.Search.Search(r.Context(), cmd))
}

func (s *Server) handleFetchPage(w http.ResponseWriter, r *http.Request) {
	var req services.AcquisitionRequest
	if err := decodeStrict(r.Body, &req); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	doc, err := s.rt.Acquisition.Fetch(r.Context(), req)
	if err != nil {
		writeDomainErr(w, err)
		return
	}
	stored, err := s.rt.Documents.Store(r.Context(), doc, "", "")
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"document": doc, "stored": stored})
}

func (s *Server) handleCrawlSite(w http.ResponseWriter, r *http.Request) {
	var req services.CrawlRequest
	if err := decodeStrict(r.Body, &req); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	rep, err := s.rt.Crawler.Crawl(r.Context(), req)
	if err != nil {
		writeDomainErr(w, err)
		return
	}
	writeJSON(w, http.StatusOK, rep)
}

func (s *Server) handleSearchDocuments(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Query      string `json:"query"`
		ResearchID string `json:"research_id,omitempty"`
		Limit      int    `json:"limit,omitempty"`
	}
	if err := decodeStrict(r.Body, &req); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	res, err := s.rt.Documents.SearchChunks(r.Context(), req.Query, req.ResearchID, req.Limit)
	if err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleMapSite(w http.ResponseWriter, r *http.Request) {
	var req services.SiteMapRequest
	if err := decodeStrict(r.Body, &req); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	rep, err := s.rt.SiteMapper.Map(r.Context(), req)
	if err != nil {
		writeDomainErr(w, err)
		return
	}
	writeJSON(w, http.StatusOK, rep)
}

func (s *Server) handleExtractStructured(w http.ResponseWriter, r *http.Request) {
	var req services.StructuredExtractRequest
	if err := decodeStrict(r.Body, &req); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	res, err := s.rt.Extractor.Extract(r.Context(), req)
	if err != nil {
		writeDomainErr(w, err)
		return
	}
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleInteractPage(w http.ResponseWriter, r *http.Request) {
	var req services.PageInteractRequest
	if err := decodeStrict(r.Body, &req); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	res, err := s.rt.Interactor.Interact(r.Context(), req)
	if err != nil {
		if strings.Contains(err.Error(), "not found") {
			writeJSON(w, http.StatusNotFound, map[string]string{"detail": err.Error()})
			return
		}
		writeDomainErr(w, err)
		return
	}
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleCloseInteract(w http.ResponseWriter, r *http.Request) {
	sid := r.PathValue("session_id")
	closed, _ := s.rt.Interactor.Close(r.Context(), sid)
	if !closed {
		writeJSON(w, http.StatusNotFound, map[string]string{"detail": "interact session not found"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"session_id": sid, "closed": true})
}

func (s *Server) handleCreateResearch(w http.ResponseWriter, r *http.Request) {
	var cmd domain.ResearchCreate
	if err := decodeStrict(r.Body, &cmd); err != nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	if len(strings.TrimSpace(cmd.Question)) < 3 {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": "question must be at least 3 chars"})
		return
	}
	task, err := s.rt.Repository.Create(r.Context(), cmd)
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	writeJSON(w, http.StatusCreated, task)
}

func (s *Server) handleGetResearch(w http.ResponseWriter, r *http.Request) {
	task, err := s.rt.Repository.Get(r.Context(), r.PathValue("research_id"))
	if errors.Is(err, storage.ErrResearchNotFound) {
		writeJSON(w, http.StatusNotFound, map[string]string{"detail": "research task not found"})
		return
	}
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, task)
}

func (s *Server) handleGetEvents(w http.ResponseWriter, r *http.Request) {
	evs, err := s.rt.Repository.Events(r.Context(), r.PathValue("research_id"))
	if errors.Is(err, storage.ErrResearchNotFound) {
		writeJSON(w, http.StatusNotFound, map[string]string{"detail": "research task not found"})
		return
	}
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, evs)
}

func (s *Server) handleGetResult(w http.ResponseWriter, r *http.Request) {
	rid := r.PathValue("research_id")
	limit := parseIntQuery(r, "limit", 100)
	task, err := s.rt.Repository.Get(r.Context(), rid)
	if errors.Is(err, storage.ErrResearchNotFound) {
		writeJSON(w, http.StatusNotFound, map[string]string{"detail": "research task not found"})
		return
	}
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	evs, _ := s.rt.Repository.Events(r.Context(), rid)
	var mergedPayload map[string]any
	for i := len(evs) - 1; i >= 0; i-- {
		if evs[i].EventType == "RESULTS_MERGED" {
			mergedPayload = evs[i].Payload
			break
		}
	}
	records, _ := s.rt.Repository.ResultRecords(r.Context(), rid, limit)
	evDocs, _ := s.rt.Documents.EvidenceForResearch(r.Context(), rid)
	results := make([]map[string]any, 0, len(records))
	for _, rec := range records {
		resID, _ := rec["result_id"].(string)
		doc := evDocs[resID]
		cl := 0
		if doc != nil {
			cl, _ = doc["content_length"].(int)
		}
		var assess any
		if s.rt.Rust != nil {
			sid, _ := rec["source_id"].(string)
			rt, _ := rec["result_type"].(string)
			u, _ := rec["url"].(string)
			if a, err := s.rt.Rust.EvaluateEvidence(r.Context(), domain.EvidenceItem{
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
	writeJSON(w, http.StatusOK, map[string]any{
		"research_id":          rid,
		"status":               string(task.Status),
		"summary":              s.rt.Repository.SearchSummary(r.Context(), rid),
		"query_progress":       s.rt.Repository.QueryProgress(r.Context(), rid),
		"coverage_matrix":      s.rt.Repository.CoverageMatrix(r.Context(), rid),
		"quality":              quality,
		"retrieval_failures":   retFail,
		"acquisition_failures": acqFail,
		"results":              results,
	})
}

func (s *Server) transition(w http.ResponseWriter, r *http.Request, target domain.ResearchStatus) {
	task, err := s.rt.Repository.ChangeStatus(r.Context(), r.PathValue("research_id"), target, nil)
	if errors.Is(err, storage.ErrResearchNotFound) {
		writeJSON(w, http.StatusNotFound, map[string]string{"detail": "research task not found"})
		return
	}
	var inv *domain.InvalidTransitionError
	if errors.As(err, &inv) {
		writeJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
		return
	}
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, task)
}

func (s *Server) handlePlanResearch(w http.ResponseWriter, r *http.Request) {
	s.transition(w, r, domain.StatusPlanned)
}
func (s *Server) handleStartResearch(w http.ResponseWriter, r *http.Request) {
	s.transition(w, r, domain.StatusRunning)
}
func (s *Server) handleCompleteResearch(w http.ResponseWriter, r *http.Request) {
	s.transition(w, r, domain.StatusCompleted)
}
func (s *Server) handleCancelResearch(w http.ResponseWriter, r *http.Request) {
	s.transition(w, r, domain.StatusCancelled)
}

func (s *Server) handleExecuteResearch(w http.ResponseWriter, r *http.Request) {
	rep, err := s.rt.Research.Execute(r.Context(), r.PathValue("research_id"))
	if errors.Is(err, storage.ErrResearchNotFound) {
		writeJSON(w, http.StatusNotFound, map[string]string{"detail": "research task not found"})
		return
	}
	if err != nil {
		writeJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, rep)
}

func decodeStrict(body io.Reader, out any) error {
	dec := json.NewDecoder(io.LimitReader(body, 16*1024*1024))
	dec.DisallowUnknownFields()
	return dec.Decode(out)
}

func decodeStrictMap(body io.Reader, out *map[string]json.RawMessage) error {
	dec := json.NewDecoder(io.LimitReader(body, 16*1024*1024))
	return dec.Decode(out)
}

func decodeStrictBytes(b []byte, out any) error {
	dec := json.NewDecoder(strings.NewReader(string(b)))
	dec.DisallowUnknownFields()
	return dec.Decode(out)
}

func parseIntQuery(r *http.Request, key string, def int) int {
	raw := r.URL.Query().Get(key)
	if raw == "" {
		return def
	}
	if n, err := strconv.Atoi(raw); err == nil {
		return n
	}
	return def
}

func writeDomainErr(w http.ResponseWriter, err error) {
	var ue *security.UnsafeURLError
	if errors.As(err, &ue) {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}
