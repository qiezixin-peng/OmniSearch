package rustcore

import (
	"bufio"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"sync/atomic"

	"omnisearch/internal/jobobject"
)

type RPCError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func (e *RPCError) Error() string {
	return fmt.Sprintf("rustcore %s: %s", e.Code, e.Message)
}

type rpcRequest struct {
	ID     int64  `json:"id"`
	Method string `json:"method"`
	Params any    `json:"params"`
}

type rpcResponse struct {
	ID     int64           `json:"id"`
	OK     bool            `json:"ok"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  *RPCError       `json:"error,omitempty"`
}

type worker struct {
	cmd    *exec.Cmd
	stdin  io.WriteCloser
	reader *bufio.Reader
	mu     sync.Mutex
	dead   atomic.Bool
}

type Client struct {
	binaryPath string
	job        *jobobject.Job
	nextID     atomic.Int64
	mu         sync.Mutex
	pool       []*worker
	rr         int
	closed     bool
}

func DiscoverBinary(explicit string) string {
	if explicit != "" {
		if st, err := os.Stat(explicit); err == nil && !st.IsDir() {
			return explicit
		}
	}
	candidates := []string{}
	if exe, err := os.Executable(); err == nil {
		dir := filepath.Dir(exe)
		candidates = append(candidates,
			filepath.Join(dir, "omnisearch-core.exe"),
			filepath.Join(dir, "omnisearch-core"),
			filepath.Join(dir, "..", "rust", "omnisearch-core", "target", "release", "omnisearch-core.exe"),
		)
	}
	candidates = append(candidates,
		filepath.Join("bin", "omnisearch-core.exe"),
		filepath.Join("rust", "omnisearch-core", "target", "release", "omnisearch-core.exe"),
		filepath.Join("..", "rust", "omnisearch-core", "target", "release", "omnisearch-core.exe"),
	)
	for _, c := range candidates {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			abs, err := filepath.Abs(c)
			if err == nil {
				return abs
			}
			return c
		}
	}
	return explicit
}

func NewClient(binaryPath string, poolSize int, job *jobobject.Job) (*Client, error) {
	resolved := DiscoverBinary(binaryPath)
	if resolved == "" {
		return nil, errors.New("omnisearch-core binary not found")
	}
	if poolSize < 1 {
		poolSize = 2
	}
	c := &Client{
		binaryPath: resolved,
		job:        job,
		pool:       make([]*worker, poolSize),
	}
	for i := range poolSize {
		w, err := c.spawn()
		if err != nil {
			_ = c.Close()
			return nil, err
		}
		c.pool[i] = w
	}
	return c, nil
}

func (c *Client) BinaryPath() string {
	return c.binaryPath
}

func (c *Client) spawn() (*worker, error) {
	cmd := exec.Command(c.binaryPath, "serve-stdio")
	jobobject.HideConsole(cmd)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, fmt.Errorf("rustcore stdin pipe: %w", err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdin.Close()
		return nil, fmt.Errorf("rustcore stdout pipe: %w", err)
	}
	cmd.Stderr = os.Stderr
	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		_ = stdout.Close()
		return nil, fmt.Errorf("start rustcore %s: %w", c.binaryPath, err)
	}
	if c.job != nil {
		_ = c.job.AssignCmd(cmd)
	}
	return &worker{
		cmd:    cmd,
		stdin:  stdin,
		reader: bufio.NewReaderSize(stdout, 1024*1024),
	}, nil
}

func (w *worker) kill() {
	w.dead.Store(true)
	_ = w.stdin.Close()
	if w.cmd != nil && w.cmd.Process != nil {
		_ = w.cmd.Process.Kill()
		_, _ = w.cmd.Process.Wait()
	}
}

func (c *Client) acquireWorker() (*worker, int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed {
		return nil, -1, errors.New("rustcore client is closed")
	}
	idx := c.rr % len(c.pool)
	c.rr++
	w := c.pool[idx]
	if w == nil || w.dead.Load() {
		nw, err := c.spawn()
		if err != nil {
			return nil, -1, err
		}
		c.pool[idx] = nw
		w = nw
	}
	return w, idx, nil
}

func (c *Client) Call(ctx context.Context, method string, params any, out any) error {
	id := c.nextID.Add(1)
	req := rpcRequest{ID: id, Method: method, Params: params}
	line, err := json.Marshal(req)
	if err != nil {
		return fmt.Errorf("marshal rustcore %s params: %w", method, err)
	}
	line = append(line, '\n')

	// A previous caller can retire a worker while we wait. Reacquire
	// through the pool without taking its mutex under the worker lock.
	var w *worker
	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		w, _, err = c.acquireWorker()
		if err != nil {
			return err
		}
		w.mu.Lock()
		if !w.dead.Load() {
			break
		}
		w.mu.Unlock()
	}
	defer w.mu.Unlock()
	if ctx.Err() != nil {
		return ctx.Err()
	}

	type readResult struct {
		bytes []byte
		err   error
	}
	done := make(chan readResult, 1)
	go func() {
		if _, werr := w.stdin.Write(line); werr != nil {
			done <- readResult{err: werr}
			return
		}
		respBytes, rerr := w.reader.ReadBytes('\n')
		done <- readResult{bytes: respBytes, err: rerr}
	}()

	var res readResult
	select {
	case <-ctx.Done():
		w.kill()
		return ctx.Err()
	case res = <-done:
	}
	if res.err != nil {
		w.kill()
		return fmt.Errorf("rustcore %s io failed: %w", method, res.err)
	}
	var resp rpcResponse
	if err := json.Unmarshal(res.bytes, &resp); err != nil {
		w.kill()
		return fmt.Errorf("rustcore %s invalid JSON response: %w", method, err)
	}
	if !resp.OK {
		if resp.Error != nil {
			return resp.Error
		}
		return &RPCError{Code: "UNKNOWN", Message: "rustcore call failed"}
	}
	if out != nil && len(resp.Result) > 0 {
		if err := json.Unmarshal(resp.Result, out); err != nil {
			return fmt.Errorf("rustcore %s decode result: %w", method, err)
		}
	}
	return nil
}

func (c *Client) Close() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.closed = true
	for i, w := range c.pool {
		if w != nil {
			w.mu.Lock()
			w.kill()
			w.mu.Unlock()
			c.pool[i] = nil
		}
	}
	return nil
}

// High-level typed RPC wrappers matching omnisearch-core contract.

type ExtractHTMLResult struct {
	Text     string         `json:"text"`
	Metadata map[string]any `json:"metadata"`
}

func (c *Client) ExtractHTML(ctx context.Context, rawHTML, fallbackMarkdown, strategy string) (ExtractHTMLResult, error) {
	if strategy == "" {
		strategy = "auto"
	}
	var res ExtractHTMLResult
	err := c.Call(ctx, "extract_html", map[string]any{
		"raw_html":          rawHTML,
		"fallback_markdown": fallbackMarkdown,
		"strategy":          strategy,
	}, &res)
	return res, err
}

func (c *Client) ExtractLinks(ctx context.Context, rawHTML, baseURL string, limit int) ([]string, error) {
	if limit <= 0 {
		limit = 500
	}
	var res struct {
		Links []string `json:"links"`
	}
	err := c.Call(ctx, "extract_links", map[string]any{
		"raw_html": rawHTML,
		"base_url": baseURL,
		"limit":    limit,
	}, &res)
	return res.Links, err
}

type ExtractDocResult struct {
	Text     string         `json:"text"`
	Pages    []string       `json:"pages"`
	Metadata map[string]any `json:"metadata"`
}

func (c *Client) ExtractPDF(ctx context.Context, content []byte) (ExtractDocResult, error) {
	var res ExtractDocResult
	err := c.Call(ctx, "extract_pdf", map[string]any{
		"content_base64": base64.StdEncoding.EncodeToString(content),
	}, &res)
	return res, err
}

func (c *Client) DetectOfficeFormat(ctx context.Context, content []byte) (string, error) {
	var res struct {
		Format *string `json:"format"`
	}
	err := c.Call(ctx, "detect_office_format", map[string]any{
		"content_base64": base64.StdEncoding.EncodeToString(content),
	}, &res)
	if err != nil || res.Format == nil {
		return "", err
	}
	return *res.Format, nil
}

func (c *Client) ExtractOffice(ctx context.Context, content []byte, fmtName string) (ExtractDocResult, error) {
	params := map[string]any{
		"content_base64": base64.StdEncoding.EncodeToString(content),
	}
	if fmtName != "" {
		params["fmt"] = fmtName
	}
	var res ExtractDocResult
	err := c.Call(ctx, "extract_office", params, &res)
	return res, err
}

type WikiTarget struct {
	Lang  string `json:"lang"`
	Title string `json:"title"`
}

func (c *Client) ParseWikipediaURL(ctx context.Context, rawURL string) (*WikiTarget, error) {
	var res *WikiTarget
	err := c.Call(ctx, "parse_wikipedia_url", map[string]any{"url": rawURL}, &res)
	return res, err
}

func (c *Client) BuildWikipediaAPIURL(ctx context.Context, lang, title string) (string, error) {
	var res struct {
		URL string `json:"url"`
	}
	err := c.Call(ctx, "build_wikipedia_api_url", map[string]any{"lang": lang, "title": title}, &res)
	return res.URL, err
}

type WikiPayloadResult struct {
	Markdown string         `json:"markdown"`
	Metadata map[string]any `json:"metadata"`
}

func (c *Client) ParseWikipediaPayload(ctx context.Context, payload map[string]any) (WikiPayloadResult, error) {
	var res WikiPayloadResult
	err := c.Call(ctx, "parse_wikipedia_api_payload", map[string]any{"payload": payload}, &res)
	return res, err
}

type SitemapURL struct {
	URL     string  `json:"url"`
	LastMod *string `json:"lastmod"`
}

type SitemapResult struct {
	Kind     string       `json:"kind"`
	URLs     []SitemapURL `json:"urls"`
	Sitemaps []string     `json:"sitemaps"`
}

func (c *Client) ParseSitemap(ctx context.Context, xmlText, baseURL string) (SitemapResult, error) {
	params := map[string]any{"xml": xmlText}
	if baseURL != "" {
		params["base_url"] = baseURL
	}
	var res SitemapResult
	err := c.Call(ctx, "parse_sitemap", params, &res)
	return res, err
}

type Chunk struct {
	Ordinal     int    `json:"ordinal"`
	StartOffset int    `json:"start_offset"`
	EndOffset   int    `json:"end_offset"`
	Text        string `json:"text"`
}

func (c *Client) ChunkText(ctx context.Context, text string, chunkSize, overlap int) ([]Chunk, error) {
	var res struct {
		Chunks []Chunk `json:"chunks"`
	}
	err := c.Call(ctx, "chunk_text", map[string]any{
		"text":       text,
		"chunk_size": chunkSize,
		"overlap":    overlap,
	}, &res)
	return res.Chunks, err
}

type SERPRecord struct {
	Title          string `json:"title"`
	URL            string `json:"url"`
	Snippet        string `json:"snippet"`
	ExternalIDName string `json:"external_id_name,omitempty"`
	ExternalID     string `json:"external_id,omitempty"`
}

func (c *Client) ParseSERP(ctx context.Context, sourceID, html string) ([]SERPRecord, error) {
	var res struct {
		Records []SERPRecord `json:"records"`
	}
	err := c.Call(ctx, "parse_serp", map[string]any{
		"source_id": sourceID,
		"html":      html,
	}, &res)
	return res.Records, err
}

type GoogleRedirectResult struct {
	URL          *string `json:"url"`
	DelaySeconds float64 `json:"delay_seconds"`
}

func (c *Client) ExtractGoogleRedirect(ctx context.Context, body, baseURL string, allowInternalHop bool) (GoogleRedirectResult, error) {
	var res GoogleRedirectResult
	err := c.Call(ctx, "extract_google_redirect", map[string]any{
		"body":               body,
		"base_url":           baseURL,
		"allow_internal_hop": allowInternalHop,
	}, &res)
	return res, err
}

func (c *Client) CanonicalKey(ctx context.Context, record any) (string, error) {
	var res struct {
		CanonicalKey string `json:"canonical_key"`
	}
	err := c.Call(ctx, "canonical_key", map[string]any{"record": record}, &res)
	return res.CanonicalKey, err
}

func (c *Client) ExtractSiteHosts(ctx context.Context, query, domain string) ([]string, error) {
	params := map[string]any{"query": query}
	if domain != "" {
		params["domain"] = domain
	}
	var res struct {
		Hosts []string `json:"hosts"`
	}
	err := c.Call(ctx, "extract_site_hosts", params, &res)
	return res.Hosts, err
}

func (c *Client) SelectDefaultSources(ctx context.Context, query string, configured []string, domain string) ([]string, error) {
	params := map[string]any{"query": query}
	if configured != nil {
		params["configured_sources"] = configured
	}
	if domain != "" {
		params["domain"] = domain
	}
	var res struct {
		Sources []string `json:"sources"`
	}
	err := c.Call(ctx, "select_default_sources", params, &res)
	return res.Sources, err
}

func (c *Client) RewriteNativeQuery(ctx context.Context, query, sourceID string) (string, error) {
	var res struct {
		Query string `json:"query"`
	}
	err := c.Call(ctx, "rewrite_native_query", map[string]any{
		"query":     query,
		"source_id": sourceID,
	}, &res)
	return res.Query, err
}

type QueryVariantItem struct {
	Language string `json:"language"`
	Query    string `json:"query"`
}

type QueryAnalysis struct {
	Language             string             `json:"language"`
	Categories           []string           `json:"categories"`
	NeedsCodeSources     bool               `json:"needs_code_sources"`
	NeedsAcademicSources bool               `json:"needs_academic_sources"`
	EnglishExpansion     *string            `json:"english_expansion"`
	Variants             []QueryVariantItem `json:"variants"`
}

func (c *Client) AnalyzeQuery(ctx context.Context, text, origLang string, expandLimit int) (QueryAnalysis, error) {
	params := map[string]any{"text": text}
	if origLang != "" {
		params["original_language"] = origLang
	}
	if expandLimit > 0 {
		params["expand_limit"] = expandLimit
	}
	var res QueryAnalysis
	err := c.Call(ctx, "analyze_query", params, &res)
	return res, err
}

func (c *Client) EvaluateEvidence(ctx context.Context, item any) (map[string]any, error) {
	var res map[string]any
	err := c.Call(ctx, "evaluate_evidence", map[string]any{"item": item}, &res)
	return res, err
}

func (c *Client) VerifyClaim(ctx context.Context, claim string, evidence any) (map[string]any, error) {
	var res map[string]any
	err := c.Call(ctx, "verify_claim", map[string]any{"claim": claim, "evidence": evidence}, &res)
	return res, err
}

func (c *Client) EvaluateQuality(ctx context.Context, params map[string]any) (map[string]any, error) {
	var res map[string]any
	err := c.Call(ctx, "evaluate_quality", params, &res)
	return res, err
}

type MatchFieldResult struct {
	Matched    bool   `json:"matched"`
	Value      any    `json:"value,omitempty"`
	LocalStart int    `json:"local_start,omitempty"`
	LocalEnd   int    `json:"local_end,omitempty"`
	Excerpt    string `json:"excerpt,omitempty"`
}

func (c *Client) MatchFieldInChunk(ctx context.Context, fieldName string, fieldSchema map[string]any, chunkText string) (MatchFieldResult, error) {
	var res MatchFieldResult
	err := c.Call(ctx, "match_field_in_chunk", map[string]any{
		"field_name":   fieldName,
		"field_schema": fieldSchema,
		"chunk_text":   chunkText,
	}, &res)
	return res, err
}

type GroundFieldResult struct {
	Grounded     bool   `json:"grounded"`
	PassageIndex int    `json:"passage_index,omitempty"`
	LocalStart   int    `json:"local_start,omitempty"`
	LocalEnd     int    `json:"local_end,omitempty"`
	Excerpt      string `json:"excerpt,omitempty"`
}

func (c *Client) GroundModelField(ctx context.Context, fieldPath string, value any, passages []map[string]any, hint map[string]any) (GroundFieldResult, error) {
	params := map[string]any{
		"field_path": fieldPath,
		"value":      value,
		"passages":   passages,
	}
	if hint != nil {
		params["hint"] = hint
	}
	var res GroundFieldResult
	err := c.Call(ctx, "ground_model_field", params, &res)
	return res, err
}

func (c *Client) CollectMissingRequired(ctx context.Context, schema, data map[string]any) ([]string, error) {
	var res struct {
		Missing []string `json:"missing"`
	}
	err := c.Call(ctx, "collect_missing_required", map[string]any{"schema": schema, "data": data}, &res)
	return res.Missing, err
}

type ValidateSchemaResult struct {
	Valid  bool     `json:"valid"`
	Errors []string `json:"errors"`
}

func (c *Client) ValidateJSONSchema(ctx context.Context, schema, data map[string]any) (ValidateSchemaResult, error) {
	var res ValidateSchemaResult
	err := c.Call(ctx, "validate_json_schema", map[string]any{"schema": schema, "data": data}, &res)
	return res, err
}

func (c *Client) RankCandidates(ctx context.Context, queryContexts []map[string]any, records []map[string]any, limit int) ([]map[string]any, error) {
	var res struct {
		Candidates []map[string]any `json:"candidates"`
	}
	err := c.Call(ctx, "rank_candidates", map[string]any{
		"query_contexts": queryContexts,
		"records":        records,
		"limit":          limit,
	}, &res)
	return res.Candidates, err
}
