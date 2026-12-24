package services

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"sync"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
	"omnisearch/internal/fetchers"
	"omnisearch/internal/rustcore"
	"omnisearch/internal/security"
	"omnisearch/internal/storage"
)

var (
	sessionIDRe     = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)
	windowsReserved = map[string]bool{
		"CON": true, "PRN": true, "AUX": true, "NUL": true,
		"COM1": true, "COM2": true, "COM3": true, "COM4": true, "COM5": true, "COM6": true, "COM7": true, "COM8": true, "COM9": true,
		"LPT1": true, "LPT2": true, "LPT3": true, "LPT4": true, "LPT5": true, "LPT6": true, "LPT7": true, "LPT8": true, "LPT9": true,
	}
	challengeMarkers = []string{
		"verify you are human", "checking your browser", "attention required! | cloudflare",
		"cf-turnstile", "g-recaptcha", "hcaptcha", "captcha",
	}
)

type PageInteractRequest struct {
	URL           string           `json:"url,omitempty"`
	SessionID     string           `json:"session_id,omitempty"`
	Backend       string           `json:"backend,omitempty"`
	Actions       []map[string]any `json:"actions,omitempty"`
	KeepSession   *bool            `json:"keep_session,omitempty"`
	CloseSession  bool             `json:"close_session,omitempty"`
	HandoffToUser bool             `json:"handoff_to_user,omitempty"`
	StoreDocument *bool            `json:"store_document,omitempty"`
	TimeoutMS     int              `json:"timeout_ms,omitempty"`
}

type PageInteractResult struct {
	SessionID       string                  `json:"session_id"`
	Backend         string                  `json:"backend"`
	FinalURL        string                  `json:"final_url"`
	Title           string                  `json:"title,omitempty"`
	ActionsExecuted int                     `json:"actions_executed"`
	ActionOutputs   []map[string]any        `json:"action_outputs"`
	EgoTaskSpaceID  any                     `json:"ego_task_space_id,omitempty"`
	HandoffRequired bool                    `json:"handoff_required"`
	Document        domain.AcquiredDocument `json:"document"`
	Stored          *domain.StoredDocument  `json:"stored,omitempty"`
}

type interactSession struct {
	backend    string
	lastURL    string
	egoSpaceID *int
}

type PageInteractionService struct {
	ego           *fetchers.EgoBrowserFetcher
	sidecar       *fetchers.StealthSidecarClient
	docs          *storage.DocumentRepository
	rust          *rustcore.Client
	profileRoot   string
	preferEgoAuto bool

	mu       sync.Mutex
	sessions map[string]*interactSession
}

func NewPageInteractionService(ego *fetchers.EgoBrowserFetcher, sidecar *fetchers.StealthSidecarClient, docs *storage.DocumentRepository, rust *rustcore.Client, profileRoot string, preferEgoAuto bool) *PageInteractionService {
	return &PageInteractionService{
		ego:           ego,
		sidecar:       sidecar,
		docs:          docs,
		rust:          rust,
		profileRoot:   profileRoot,
		preferEgoAuto: preferEgoAuto,
		sessions:      map[string]*interactSession{},
	}
}

func (s *PageInteractionService) Interact(ctx context.Context, req PageInteractRequest) (PageInteractResult, error) {
	if req.URL == "" && req.SessionID == "" {
		return PageInteractResult{}, errors.New("either url or session_id is required")
	}
	if req.SessionID != "" {
		if !sessionIDRe.MatchString(req.SessionID) || windowsReserved[strings.ToUpper(req.SessionID)] {
			return PageInteractResult{}, errors.New("invalid interact session_id")
		}
	}
	if req.URL != "" {
		if err := security.ValidatePublicURL(ctx, req.URL); err != nil {
			return PageInteractResult{}, err
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	existing := s.sessions[req.SessionID]
	if req.SessionID != "" && existing == nil && req.URL == "" {
		return PageInteractResult{}, fmt.Errorf("interact session not found: %s", req.SessionID)
	}
	sid := req.SessionID
	if sid == "" {
		sid = uuid.NewString()[:16]
	}
	backend := req.Backend
	if backend == "" || backend == "auto" {
		if existing != nil {
			backend = existing.backend
		} else if s.preferEgoAuto && s.ego.Available() {
			backend = "ego"
		} else if s.sidecar.Configured() {
			backend = "patchright"
		} else {
			backend = "ego"
		}
	}
	keep := req.KeepSession == nil || *req.KeepSession
	timeoutMS := req.TimeoutMS
	if timeoutMS <= 0 {
		timeoutMS = 30000
	}

	var payload map[string]any
	var err error
	if backend == "ego" {
		var spaceID *int
		if existing != nil {
			spaceID = existing.egoSpaceID
		}
		payload, err = s.ego.Interact(ctx, req.URL, req.Actions, spaceID, "OmniSearch interact", timeoutMS, keep, req.CloseSession, challengeMarkers)
	} else {
		acts := req.Actions
		if acts == nil {
			acts = []map[string]any{}
		}
		sidecarPayload := map[string]any{
			"session_id":           sid,
			"actions":              acts,
			"keep_session":         keep,
			"close_session":        req.CloseSession,
			"timeout_ms":           timeoutMS,
			"chrome_user_data_dir": s.profileRoot,
		}
		if req.URL != "" {
			sidecarPayload["url"] = req.URL
		}
		payload, err = s.sidecar.Interact(ctx, sidecarPayload)
	}
	if err != nil {
		return PageInteractResult{}, err
	}
	finalURL, _ := payload["finalUrl"].(string)
	if finalURL == "" {
		finalURL, _ = payload["final_url"].(string)
	}
	if finalURL == "" {
		finalURL = req.URL
	}
	if err := security.ValidatePublicURL(ctx, finalURL); err != nil {
		delete(s.sessions, sid)
		if backend == "ego" {
			var space *int
			if existing != nil {
				space = existing.egoSpaceID
			}
			if f, ok := payload["taskSpaceId"].(float64); ok {
				v := int(f)
				space = &v
			}
			if space != nil {
				_, _ = s.ego.Interact(ctx, "", nil, space, "OmniSearch close", 10000, false, true, nil)
			}
		} else {
			_, _ = s.sidecar.CloseInteract(ctx, sid)
		}
		return PageInteractResult{}, err
	}
	rawHTML, _ := payload["html"].(string)
	fallbackText, _ := payload["text"].(string)
	text := strings.TrimSpace(fallbackText)
	meta := map[string]any{}
	if rawHTML != "" && s.rust != nil {
		if res, herr := s.rust.ExtractHTML(ctx, rawHTML, fallbackText, "auto"); herr == nil {
			text = res.Text
			meta = res.Metadata
		}
	}
	title, _ := payload["title"].(string)
	if title == "" {
		title, _ = meta["title"].(string)
	}
	ct, _ := payload["contentType"].(string)
	if ct == "" {
		ct, _ = payload["content_type"].(string)
	}
	if ct == "" {
		ct = "text/html"
	}
	meta["title"] = title
	meta["engine"] = "interact_" + backend
	meta["session_id"] = sid
	doc := domain.AcquiredDocument{
		URL:             firstNonEmpty(req.URL, finalURL),
		FinalURL:        finalURL,
		ContentType:     &ct,
		AcquisitionMode: "interact_" + backend,
		Text:            text,
		Pages:           []string{},
		Metadata:        meta,
	}
	var storedPtr *domain.StoredDocument
	if req.StoreDocument == nil || *req.StoreDocument {
		if st, serr := s.docs.Store(ctx, doc, "", ""); serr == nil {
			storedPtr = &st
		}
	}
	handoff := req.HandoffToUser
	if h, ok := payload["handoffRequired"].(bool); ok && h {
		handoff = true
	}
	hay := strings.ToLower(title + "\n" + text)
	for _, m := range challengeMarkers {
		if strings.Contains(hay, m) {
			handoff = true
			break
		}
	}
	if req.CloseSession || !keep {
		delete(s.sessions, sid)
	} else {
		var spPtr *int
		if f, ok := payload["taskSpaceId"].(float64); ok {
			v := int(f)
			spPtr = &v
		}
		s.sessions[sid] = &interactSession{backend: backend, lastURL: finalURL, egoSpaceID: spPtr}
	}
	outputs := []map[string]any{}
	rawOut, ok := payload["actionOutputs"].([]any)
	if !ok {
		rawOut, _ = payload["action_outputs"].([]any)
	}
	for _, item := range rawOut {
		if m, ok := item.(map[string]any); ok {
			outputs = append(outputs, m)
		}
	}
	return PageInteractResult{
		SessionID:       sid,
		Backend:         backend,
		FinalURL:        finalURL,
		Title:           title,
		ActionsExecuted: len(outputs),
		ActionOutputs:   outputs,
		EgoTaskSpaceID:  payload["taskSpaceId"],
		HandoffRequired: handoff,
		Document:        doc,
		Stored:          storedPtr,
	}, nil
}

func (s *PageInteractionService) Close(ctx context.Context, sessionID string) (bool, error) {
	s.mu.Lock()
	sess, ok := s.sessions[sessionID]
	delete(s.sessions, sessionID)
	s.mu.Unlock()
	if !ok {
		return false, nil
	}
	if sess.backend == "patchright" && s.sidecar != nil {
		_, _ = s.sidecar.CloseInteract(ctx, sessionID)
	}
	if sess.backend == "ego" && sess.egoSpaceID != nil && s.ego != nil {
		_, _ = s.ego.Interact(ctx, "", nil, sess.egoSpaceID, "OmniSearch close", 10000, false, true, nil)
	}
	return true, nil
}

func firstNonEmpty(a, b string) string {
	if a != "" {
		return a
	}
	return b
}
