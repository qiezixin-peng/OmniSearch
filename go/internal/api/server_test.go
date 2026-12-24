package api

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"

	"omnisearch/internal/config"
	"omnisearch/internal/services"
)

func TestAPIHealthAuthAndStrictValidation(t *testing.T) {
	tmp := t.TempDir()
	s := config.Settings{
		DatabaseURL:        "sqlite:///" + filepath.ToSlash(filepath.Join(tmp, "api.db")),
		RuntimeDir:         tmp,
		ObjectStorePath:    filepath.Join(tmp, "objects"),
		ChromeUserDataDir:  filepath.Join(tmp, "chrome"),
		EgoScriptDir:       filepath.Join(tmp, "ego"),
		StickyProxyEnabled: false,
		SidecarDisabled:    true,
		ServiceAPIKey:      "test-secret",
	}
	rt, err := services.BuildRuntime(context.Background(), s)
	if err != nil {
		t.Fatalf("build runtime: %v", err)
	}
	defer rt.Close()
	srv := NewServer(rt)

	// /health exempt from auth
	req := httptest.NewRequest(http.MethodGet, "/health", nil)
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, req)
	if rec.Code != 200 {
		t.Fatalf("expected 200 for /health, got %d", rec.Code)
	}

	// /v1/sources requires auth
	req2 := httptest.NewRequest(http.MethodGet, "/v1/sources", nil)
	rec2 := httptest.NewRecorder()
	srv.ServeHTTP(rec2, req2)
	if rec2.Code != 401 {
		t.Fatalf("expected 401 without key, got %d", rec2.Code)
	}

	// /v1/sources with Bearer succeeds
	req3 := httptest.NewRequest(http.MethodGet, "/v1/sources", nil)
	req3.Header.Set("Authorization", "Bearer test-secret")
	rec3 := httptest.NewRecorder()
	srv.ServeHTTP(rec3, req3)
	if rec3.Code != 200 {
		t.Fatalf("expected 200 with key, got %d", rec3.Code)
	}
	var srcs []map[string]any
	if err := json.Unmarshal(rec3.Body.Bytes(), &srcs); err != nil || len(srcs) < 20 {
		t.Fatalf("expected >=20 sources, got %d err=%v", len(srcs), err)
	}

	// Unknown field rejected by strict decoder
	req4 := httptest.NewRequest(http.MethodPost, "/v1/research", bytes.NewBufferString(`{"question":"valid question","bogus":true}`))
	req4.Header.Set("X-OmniSearch-Key", "test-secret")
	rec4 := httptest.NewRecorder()
	srv.ServeHTTP(rec4, req4)
	if rec4.Code != 422 {
		t.Fatalf("expected 422 for unknown field, got %d body=%s", rec4.Code, rec4.Body.String())
	}

	// Create + invalid transition returns 409
	req5 := httptest.NewRequest(http.MethodPost, "/v1/research", bytes.NewBufferString(`{"question":"valid research topic"}`))
	req5.Header.Set("X-OmniSearch-Key", "test-secret")
	rec5 := httptest.NewRecorder()
	srv.ServeHTTP(rec5, req5)
	if rec5.Code != 201 {
		t.Fatalf("expected 201 create, got %d body=%s", rec5.Code, rec5.Body.String())
	}
	var created map[string]any
	_ = json.Unmarshal(rec5.Body.Bytes(), &created)
	rid := created["id"].(string)

	req6 := httptest.NewRequest(http.MethodPost, "/v1/research/"+rid+"/complete", nil)
	req6.Header.Set("X-OmniSearch-Key", "test-secret")
	rec6 := httptest.NewRecorder()
	srv.ServeHTTP(rec6, req6)
	if rec6.Code != 409 {
		t.Fatalf("expected 409 invalid transition, got %d", rec6.Code)
	}
}
