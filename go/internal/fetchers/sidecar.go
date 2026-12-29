package fetchers

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/jobobject"
)

var ErrSidecarTimeout = errors.New("sidecar fetch timed out")

type StealthSidecarClient struct {
	mu          sync.Mutex
	disabled    bool
	baseURL     string
	port        int
	token       string
	pythonExe   string
	workDir     string
	idleSeconds int
	job         *jobobject.Job
	cmd         *exec.Cmd
	done        chan struct{}
	client      *http.Client
}

func NewStealthSidecarClient(pythonExe, workDir, explicitURL string, port int, token string, idleSeconds int, disabled bool, job *jobobject.Job) *StealthSidecarClient {
	if token == "" {
		token = uuid.NewString()
	}
	if port <= 0 {
		port = 18020
	}
	if idleSeconds <= 0 {
		idleSeconds = 900
	}
	baseURL := strings.TrimRight(strings.TrimSpace(explicitURL), "/")
	return &StealthSidecarClient{
		disabled:    disabled,
		baseURL:     baseURL,
		port:        port,
		token:       token,
		pythonExe:   pythonExe,
		workDir:     workDir,
		idleSeconds: idleSeconds,
		job:         job,
		client:      &http.Client{Timeout: 90 * time.Second},
	}
}

func (s *StealthSidecarClient) Configured() bool {
	if s == nil || s.disabled {
		return false
	}
	if s.baseURL != "" {
		return true
	}
	if s.pythonExe == "" {
		return false
	}
	st, err := os.Stat(s.pythonExe)
	return err == nil && !st.IsDir()
}

func (s *StealthSidecarClient) ensureRunning(ctx context.Context) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.disabled {
		return "", errors.New("stealth sidecar is disabled")
	}
	if s.baseURL != "" {
		return s.baseURL, nil
	}
	targetURL := fmt.Sprintf("http://127.0.0.1:%d", s.port)
	if s.cmd != nil {
		select {
		case <-s.done:
			s.cmd = nil
		default:
			if s.pingHealth(ctx, targetURL) {
				return targetURL, nil
			}
			return "", errors.New("sidecar is running but unavailable")
		}
	}
	if s.pythonExe == "" {
		return "", errors.New("stealth sidecar Python interpreter not configured")
	}
	if _, err := os.Stat(s.pythonExe); err != nil {
		return "", fmt.Errorf("stealth sidecar Python missing: %w", err)
	}
	args := []string{
		"-m", "omnisearch.apps.sidecar",
		"--host", "127.0.0.1",
		"--port", fmt.Sprintf("%d", s.port),
		"--idle-shutdown-seconds", fmt.Sprintf("%d", s.idleSeconds),
	}
	cmd := exec.Command(s.pythonExe, args...)
	if s.workDir != "" {
		cmd.Dir = s.workDir
	}
	cmd.Env = append(os.Environ(),
		"OMNISEARCH_SIDECAR_TOKEN="+s.token,
		"OMNISEARCH_SIDECAR_PORT="+fmt.Sprintf("%d", s.port),
	)
	jobobject.HideConsole(cmd)
	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("start stealth sidecar: %w", err)
	}
	if s.job != nil {
		_ = s.job.AssignCmd(cmd)
	}
	s.cmd = cmd
	done := make(chan struct{})
	s.done = done
	go func() { _ = cmd.Wait(); close(done) }()
	deadline := time.Now().Add(20 * time.Second)
	for time.Now().Before(deadline) {
		if s.pingHealth(ctx, targetURL) {
			return targetURL, nil
		}
		select {
		case <-done:
			s.cmd = nil
			return "", errors.New("sidecar exited during startup")
		case <-ctx.Done():
			_ = cmd.Process.Kill()
			return "", ctx.Err()
		case <-time.After(250 * time.Millisecond):
		}
	}
	_ = cmd.Process.Kill()
	return "", errors.New("stealth sidecar failed to become healthy within 20s")
}

func (s *StealthSidecarClient) pingHealth(ctx context.Context, baseURL string) bool {
	pCtx, cancel := context.WithTimeout(ctx, 1*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(pCtx, http.MethodGet, baseURL+"/v1/ready", nil)
	if err != nil {
		return false
	}
	req.Header.Set("X-OmniSearch-Sidecar-Token", s.token)
	resp, err := s.client.Do(req)
	if err != nil {
		return false
	}
	_ = resp.Body.Close()
	return resp.StatusCode == 200
}

func (s *StealthSidecarClient) Fetch(ctx context.Context, backend string, req FetchRequest) (FetchedDocument, error) {
	baseURL, err := s.ensureRunning(ctx)
	if err != nil {
		return FetchedDocument{}, err
	}
	timeoutMS := req.TimeoutMS
	if timeoutMS < 1000 {
		timeoutMS = 15000
	}
	maxBytes := req.MaxBytes
	if maxBytes < 1024 {
		maxBytes = 30 * 1024 * 1024
	}
	body := map[string]any{
		"backend":              backend,
		"mode":                 string(req.Mode),
		"url":                  req.URL,
		"timeout_ms":           timeoutMS,
		"max_bytes":            maxBytes,
		"chrome_user_data_dir": nilIfEmpty(req.ChromeUserDataDir),
		"cdp_url":              nilIfEmpty(req.CDPURL),
		"cdp_new_context":      req.CDPNewContext,
		"proxy_url":            nilIfEmpty(req.ProxyURL),
		"bypass_system_proxy":  req.BypassSystemProxy,
		"solve_cloudflare":     req.SolveCloudflare,
		"block_ads":            req.BlockAds,
		"disable_resources":    req.DisableResources,
		"load_dom":             req.LoadDOM,
		"network_idle":         req.NetworkIdle,
		"hide_canvas":          req.HideCanvas,
		"block_webrtc":         req.BlockWebRTC,
		"allow_webgl":          req.AllowWebGL,
		"pierce_shadow":        req.PierceShadow,
		"headless":             req.Headless,
		"locale":               nilIfEmpty(req.Locale),
		"wait_selector":        nilIfEmpty(req.WaitSelector),
		"wait_after_load_ms":   req.WaitAfterLoadMS,
		"css_selector":         nilIfEmpty(req.CSSSelector),
		"main_content_only":    req.MainContentOnly,
		"retries":              req.Retries,
		"retry_delay_ms":       req.RetryDelayMS,
	}
	raw, _ := json.Marshal(body)
	hReq, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/v1/fetch", bytes.NewReader(raw))
	if err != nil {
		return FetchedDocument{}, err
	}
	hReq.Header.Set("Content-Type", "application/json")
	hReq.Header.Set("X-OmniSearch-Sidecar-Token", s.token)
	resp, err := s.client.Do(hReq)
	if err != nil {
		return FetchedDocument{}, err
	}
	defer resp.Body.Close()
	respBytes, _ := io.ReadAll(io.LimitReader(resp.Body, 40*1024*1024))
	if resp.StatusCode >= 400 {
		var failure struct {
			Code string `json:"error_code"`
		}
		if resp.StatusCode == http.StatusBadGateway && json.Unmarshal(respBytes, &failure) == nil && failure.Code == "FETCH_TIMEOUT" {
			return FetchedDocument{}, ErrSidecarTimeout
		}
		return FetchedDocument{}, fmt.Errorf("sidecar HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(respBytes)))
	}
	var out struct {
		URL         string         `json:"url"`
		FinalURL    string         `json:"final_url"`
		Mode        string         `json:"mode"`
		StatusCode  int            `json:"status_code"`
		ContentType string         `json:"content_type"`
		Markdown    string         `json:"markdown"`
		RawHTML     string         `json:"raw_html"`
		RawBytesB64 string         `json:"raw_bytes_b64"`
		Metadata    map[string]any `json:"metadata"`
	}
	if err := json.Unmarshal(respBytes, &out); err != nil {
		return FetchedDocument{}, err
	}
	doc := FetchedDocument{
		URL:         out.URL,
		FinalURL:    out.FinalURL,
		Mode:        FetchMode(out.Mode),
		StatusCode:  out.StatusCode,
		ContentType: out.ContentType,
		Markdown:    out.Markdown,
		RawHTML:     out.RawHTML,
		FetchedAt:   time.Now().UTC(),
		Metadata:    out.Metadata,
	}
	if doc.Metadata == nil {
		doc.Metadata = map[string]any{}
	}
	if out.RawBytesB64 != "" {
		if b, err := base64.StdEncoding.DecodeString(out.RawBytesB64); err == nil {
			doc.RawBytes = b
		}
	}
	return doc, nil
}

func (s *StealthSidecarClient) Interact(ctx context.Context, payload map[string]any) (map[string]any, error) {
	baseURL, err := s.ensureRunning(ctx)
	if err != nil {
		return nil, err
	}
	raw, _ := json.Marshal(payload)
	hReq, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/v1/interact", bytes.NewReader(raw))
	if err != nil {
		return nil, err
	}
	hReq.Header.Set("Content-Type", "application/json")
	hReq.Header.Set("X-OmniSearch-Sidecar-Token", s.token)
	resp, err := s.client.Do(hReq)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	respBytes, _ := io.ReadAll(io.LimitReader(resp.Body, 40*1024*1024))
	if resp.StatusCode >= 400 {
		return nil, fmt.Errorf("sidecar interact HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(respBytes)))
	}
	var res map[string]any
	if err := json.Unmarshal(respBytes, &res); err != nil {
		return nil, err
	}
	return res, nil
}

func (s *StealthSidecarClient) CloseInteract(ctx context.Context, sessionID string) (bool, error) {
	s.mu.Lock()
	running := s.cmd != nil && s.cmd.Process != nil
	base := s.baseURL
	s.mu.Unlock()
	if !running && base == "" {
		return false, nil
	}
	if base == "" {
		base = fmt.Sprintf("http://127.0.0.1:%d", s.port)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodDelete, base+"/v1/interact/"+url.PathEscape(sessionID), nil)
	if err != nil {
		return false, err
	}
	req.Header.Set("X-OmniSearch-Sidecar-Token", s.token)
	resp, err := s.client.Do(req)
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	var res struct {
		Closed bool `json:"closed"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&res)
	return res.Closed, nil
}

func (s *StealthSidecarClient) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.cmd != nil && s.cmd.Process != nil {
		_ = s.cmd.Process.Kill()
		<-s.done
		s.cmd = nil
	}
	return nil
}

func (s *StealthSidecarClient) Diagnostics() map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	return map[string]any{
		"configured": s.disabled == false && (s.baseURL != "" || s.pythonExe != ""),
		"disabled":   s.disabled,
		"running":    s.cmd != nil && s.cmd.Process != nil,
		"port":       s.port,
	}
}

func nilIfEmpty(s string) any {
	if s == "" {
		return nil
	}
	return s
}
