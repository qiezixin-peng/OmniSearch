package services

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"

	"omnisearch/internal/domain"
	"omnisearch/internal/rustcore"
	"omnisearch/internal/storage"
)

type StructuredExtractRequest struct {
	SchemaDefinition map[string]any `json:"schema_definition"`
	Prompt           string         `json:"prompt,omitempty"`
	URLs             []string       `json:"urls,omitempty"`
	DocumentIDs      []string       `json:"document_ids,omitempty"`
	ResearchID       string         `json:"research_id,omitempty"`
	UseModel         *bool          `json:"use_model,omitempty"`
	StrictValidation bool           `json:"strict_validation,omitempty"`
}

type StructuredExtractResult struct {
	Data             map[string]any   `json:"data"`
	Citations        []map[string]any `json:"citations"`
	ValidationErrors []string         `json:"validation_errors"`
	MissingRequired  []string         `json:"missing_required"`
	ExtractionMode   string           `json:"extraction_mode"`
}

type ModelGateway struct {
	BaseURL string
	Model   string
	APIKey  string
	client  *http.Client
}

func NewModelGateway(baseURL, model, apiKey string) *ModelGateway {
	if strings.TrimSpace(baseURL) == "" || strings.TrimSpace(model) == "" {
		return nil
	}
	return &ModelGateway{
		BaseURL: strings.TrimRight(baseURL, "/"),
		Model:   model,
		APIKey:  apiKey,
		client:  &http.Client{Timeout: 60 * time.Second},
	}
}

func (g *ModelGateway) ExtractJSON(ctx context.Context, prompt string, schema map[string]any, contextText string) (map[string]any, error) {
	if g == nil {
		return nil, errors.New("model gateway not configured")
	}
	schemaRaw, _ := json.Marshal(schema)
	sys := "Extract a JSON object strictly matching the supplied JSON Schema from the source passages. Return JSON only."
	user := prompt + "\n\nSchema:\n" + string(schemaRaw) + "\n\nPassages:\n" + contextText
	body, _ := json.Marshal(map[string]any{
		"model": g.Model,
		"messages": []map[string]string{
			{"role": "system", "content": sys},
			{"role": "user", "content": user},
		},
		"response_format": map[string]string{"type": "json_object"},
	})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, g.BaseURL+"/chat/completions", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	if g.APIKey != "" {
		req.Header.Set("Authorization", "Bearer "+g.APIKey)
	}
	resp, err := g.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 {
		return nil, errors.New("model gateway HTTP error")
	}
	var out struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
		} `json:"choices"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil || len(out.Choices) == 0 {
		return nil, errors.New("empty model response")
	}
	var parsed map[string]any
	if err := json.Unmarshal([]byte(out.Choices[0].Message.Content), &parsed); err != nil {
		return nil, err
	}
	return parsed, nil
}

type StructuredExtractionService struct {
	acq   *DocumentAcquisitionService
	docs  *storage.DocumentRepository
	rust  *rustcore.Client
	model *ModelGateway
}

func NewStructuredExtractionService(acq *DocumentAcquisitionService, docs *storage.DocumentRepository, rust *rustcore.Client, model *ModelGateway) *StructuredExtractionService {
	return &StructuredExtractionService{acq: acq, docs: docs, rust: rust, model: model}
}

func (s *StructuredExtractionService) Extract(ctx context.Context, req StructuredExtractRequest) (StructuredExtractResult, error) {
	if len(req.SchemaDefinition) == 0 {
		return StructuredExtractResult{}, errors.New("schema_definition must be a non-empty object")
	}
	if len(req.URLs) == 0 && len(req.DocumentIDs) == 0 && req.ResearchID == "" {
		return StructuredExtractResult{}, errors.New("at least one of urls, document_ids, or research_id is required")
	}
	if s.rust == nil {
		return StructuredExtractResult{}, errors.New("rustcore unavailable for structured extraction")
	}

	docs := []map[string]any{}
	for _, id := range req.DocumentIDs {
		d, err := s.docs.Get(ctx, id)
		if err != nil {
			return StructuredExtractResult{}, err
		}
		docs = append(docs, d)
	}
	for _, u := range req.URLs {
		acqDoc, err := s.acq.Fetch(ctx, AcquisitionRequest{URL: u})
		if err != nil {
			return StructuredExtractResult{}, err
		}
		stored, err := s.docs.Store(ctx, acqDoc, "", "")
		if err != nil {
			return StructuredExtractResult{}, err
		}
		if d, err := s.docs.Get(ctx, stored.DocumentID); err == nil {
			docs = append(docs, d)
		}
	}
	if req.ResearchID != "" {
		evMap, err := s.docs.EvidenceForResearch(ctx, req.ResearchID)
		if err == nil {
			for _, ev := range evMap {
				if docID, ok := ev["document_id"].(string); ok {
					if d, err := s.docs.Get(ctx, docID); err == nil {
						docs = append(docs, d)
					}
				}
			}
		}
	}

	passages := []map[string]any{}
	for _, d := range docs {
		chunks, _ := d["chunks"].([]map[string]any)
		for _, ch := range chunks {
			passages = append(passages, map[string]any{
				"document_id":  d["document_id"],
				"version_id":   d["version_id"],
				"url":          d["url"],
				"ordinal":      ch["ordinal"],
				"start_offset": ch["start_offset"],
				"end_offset":   ch["end_offset"],
				"text":         ch["text"],
			})
		}
	}

	useModel := (req.UseModel == nil || *req.UseModel) && s.model != nil
	data := map[string]any{}
	citations := []map[string]any{}
	mode := "deterministic"

	if useModel {
		var sb strings.Builder
		for i, p := range passages {
			if i >= 12 {
				break
			}
			txt, _ := p["text"].(string)
			sb.WriteString(txt)
			sb.WriteString("\n\n")
		}
		if modelData, err := s.model.ExtractJSON(ctx, req.Prompt, req.SchemaDefinition, sb.String()); err == nil {
			data = modelData
			mode = "model"
			for k, v := range data {
				if g, gerr := s.rust.GroundModelField(ctx, k, v, passages, nil); gerr == nil && g.Grounded {
					p := passages[g.PassageIndex]
					pStart, _ := p["start_offset"].(int)
					citations = append(citations, map[string]any{
						"field":        k,
						"document_id":  p["document_id"],
						"url":          p["url"],
						"start_offset": pStart + g.LocalStart,
						"end_offset":   pStart + g.LocalEnd,
						"excerpt":      g.Excerpt,
					})
				}
			}
		}
	}

	if mode == "deterministic" {
		props, _ := req.SchemaDefinition["properties"].(map[string]any)
		for fieldName, rawSchema := range props {
			fSchema, ok := rawSchema.(map[string]any)
			if !ok {
				continue
			}
			for _, p := range passages {
				txt, _ := p["text"].(string)
				m, err := s.rust.MatchFieldInChunk(ctx, fieldName, fSchema, txt)
				if err == nil && m.Matched {
					data[fieldName] = m.Value
					pStart, _ := p["start_offset"].(int)
					uStr, _ := p["url"].(string)
					ev, _ := s.rust.EvaluateEvidence(ctx, domain.EvidenceItem{
						SourceID: "web", ResultType: "web", URL: uStr, ContentLength: len(txt),
					})
					citations = append(citations, map[string]any{
						"field":        fieldName,
						"document_id":  p["document_id"],
						"url":          uStr,
						"start_offset": pStart + m.LocalStart,
						"end_offset":   pStart + m.LocalEnd,
						"excerpt":      m.Excerpt,
						"evidence":     ev,
					})
					break
				}
			}
		}
	}

	valRes, _ := s.rust.ValidateJSONSchema(ctx, req.SchemaDefinition, data)
	missing, _ := s.rust.CollectMissingRequired(ctx, req.SchemaDefinition, data)
	if valRes.Errors == nil {
		valRes.Errors = []string{}
	}
	if missing == nil {
		missing = []string{}
	}
	if req.StrictValidation && (!valRes.Valid || len(missing) > 0) {
		return StructuredExtractResult{}, errors.New("structured extraction failed strict schema validation: " + strings.Join(valRes.Errors, "; "))
	}
	return StructuredExtractResult{
		Data:             data,
		Citations:        citations,
		ValidationErrors: valRes.Errors,
		MissingRequired:  missing,
		ExtractionMode:   mode,
	}, nil
}
