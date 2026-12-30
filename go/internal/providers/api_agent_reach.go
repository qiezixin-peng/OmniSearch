package providers

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
	"omnisearch/internal/jobobject"
)

type AgentReachEnvelope struct {
	SchemaVersion int              `json:"schema_version"`
	OK            bool             `json:"ok"`
	Channel       string           `json:"channel"`
	Action        string           `json:"action"`
	Backend       string           `json:"backend"`
	Items         []AgentReachItem `json:"items"`
	Meta          map[string]any   `json:"meta"`
	Error         *AgentReachError `json:"error"`
}

type AgentReachItem struct {
	Title       string         `json:"title"`
	URL         string         `json:"url"`
	Author      string         `json:"author"`
	PublishedAt string         `json:"published_at"`
	Text        string         `json:"text"`
	Raw         map[string]any `json:"raw"`
}

type AgentReachError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
	Hint    string `json:"hint"`
}

var AgentReachReadHosts = []string{
	"bilibili.com",
	"b23.tv",
	"v2ex.com",
	"xiaohongshu.com",
	"xhslink.com",
	"xueqiu.com",
}

var agentReachDefaultChannels = map[string]bool{
	"bilibili": true,
	"v2ex":     true,
}

var v2exTopicIDRe = regexp.MustCompile(`/t/(\d+)`)

type agentReachStateFile struct {
	Channels        map[string]any `json:"channels"`
	RemovedDefaults []string       `json:"removed_defaults"`
}

type cachedAgentReachState struct {
	modTime time.Time
	exists  bool
	data    agentReachStateFile
}

var (
	agentReachStateMu    sync.Mutex
	agentReachStateCache = map[string]cachedAgentReachState{}
)

func defaultAgentReachStatePath() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return ""
	}
	return filepath.Join(home, ".agent-reach", "state.json")
}

func loadAgentReachState(statePath string) (agentReachStateFile, bool) {
	if strings.TrimSpace(statePath) == "" {
		statePath = defaultAgentReachStatePath()
	}
	if statePath == "" {
		return agentReachStateFile{}, false
	}
	st, err := os.Stat(statePath)
	if err != nil || st.IsDir() {
		return agentReachStateFile{}, false
	}
	mod := st.ModTime()
	agentReachStateMu.Lock()
	if cached, ok := agentReachStateCache[statePath]; ok && cached.exists && cached.modTime.Equal(mod) {
		agentReachStateMu.Unlock()
		return cached.data, true
	}
	agentReachStateMu.Unlock()

	raw, rerr := os.ReadFile(statePath)
	if rerr != nil {
		return agentReachStateFile{}, false
	}
	var parsed agentReachStateFile
	if jerr := json.Unmarshal(raw, &parsed); jerr != nil {
		return agentReachStateFile{}, false
	}
	agentReachStateMu.Lock()
	agentReachStateCache[statePath] = cachedAgentReachState{
		modTime: mod,
		exists:  true,
		data:    parsed,
	}
	agentReachStateMu.Unlock()
	return parsed, true
}

func channelEntryDisabled(val any) bool {
	if val == nil {
		return true
	}
	switch v := val.(type) {
	case bool:
		return !v
	case map[string]any:
		if enabled, ok := v["enabled"].(bool); ok && !enabled {
			return true
		}
		if status, ok := v["status"].(string); ok {
			switch strings.ToLower(strings.TrimSpace(status)) {
			case "removed", "disabled", "not_added":
				return true
			}
		}
	case string:
		switch strings.ToLower(strings.TrimSpace(v)) {
		case "removed", "disabled", "not_added":
			return true
		}
	}
	return false
}

// AgentReachChannelActive reports whether a channel is installed/active in state.json.
// Default channels (bilibili, v2ex) stay active when state.json is absent unless removed_defaults excludes them.
// Optional channels (xiaohongshu, xueqiu) are active only when explicitly present in state.json channels.
func AgentReachChannelActive(channel, statePath string) bool {
	ch := strings.ToLower(strings.TrimSpace(channel))
	if ch == "" {
		return false
	}
	state, exists := loadAgentReachState(statePath)
	isDefault := agentReachDefaultChannels[ch]
	if !exists {
		return isDefault
	}
	for _, rem := range state.RemovedDefaults {
		if strings.ToLower(strings.TrimSpace(rem)) == ch {
			return false
		}
	}
	if state.Channels != nil {
		if entry, present := state.Channels[ch]; present {
			return !channelEntryDisabled(entry)
		}
	}
	return isDefault
}

func AgentReachChannelForURL(rawURL string) string {
	u, err := url.Parse(strings.TrimSpace(rawURL))
	if err != nil {
		return ""
	}
	host := strings.ToLower(u.Hostname())
	matchHost := func(domains ...string) bool {
		for _, nh := range domains {
			if host == nh || strings.HasSuffix(host, "."+nh) {
				return true
			}
		}
		return false
	}
	switch {
	case matchHost("bilibili.com", "b23.tv"):
		return "bilibili"
	case matchHost("v2ex.com"):
		return "v2ex"
	case matchHost("xiaohongshu.com", "xhslink.com"):
		return "xiaohongshu"
	case matchHost("xueqiu.com"):
		return "xueqiu"
	default:
		return ""
	}
}

func IsAgentReachURL(rawURL string) bool {
	return AgentReachChannelForURL(rawURL) != ""
}

func IsActiveAgentReachURL(rawURL, statePath string) bool {
	ch := AgentReachChannelForURL(rawURL)
	if ch == "" {
		return false
	}
	return AgentReachChannelActive(ch, statePath)
}

func DiscoverAgentReach(explicit string) string {
	if trimmed := strings.TrimSpace(explicit); trimmed != "" {
		if st, err := os.Stat(trimmed); err == nil && !st.IsDir() {
			return trimmed
		}
	}
	if p, err := exec.LookPath("agent-reach"); err == nil {
		return p
	}
	if home, err := os.UserHomeDir(); err == nil && home != "" {
		cand := filepath.Join(home, ".local", "bin", "agent-reach.exe")
		if st, err := os.Stat(cand); err == nil && !st.IsDir() {
			return cand
		}
	}
	return ""
}

func mapAgentReachError(e *AgentReachError) error {
	if e == nil {
		return NewProviderError("SOURCE_CLIENT_ERROR", "agent-reach returned error without details", false)
	}
	msg := strings.TrimSpace(e.Message)
	if msg == "" {
		msg = "agent-reach failed"
	}
	if hint := strings.TrimSpace(e.Hint); hint != "" {
		msg = msg + " (" + hint + ")"
	}
	switch strings.ToUpper(strings.TrimSpace(e.Code)) {
	case "NEED_LOGIN":
		return NewProviderError("AUTH_REQUIRED", msg, false)
	case "NEED_SETUP":
		return NewProviderError("NOT_CONFIGURED", msg, false)
	case "RATE_LIMITED":
		return NewProviderError("RATE_LIMITED", msg, true)
	case "PLATFORM_BLOCKED":
		return NewProviderError("PLATFORM_BLOCKED", msg, false)
	case "TIMEOUT":
		return NewProviderError("TIMEOUT", msg, true)
	case "NOT_FOUND":
		return NewProviderError("NOT_FOUND", msg, false)
	case "BAD_INPUT":
		return NewProviderError("INVALID_REQUEST", msg, false)
	default:
		return NewProviderError("SOURCE_CLIENT_ERROR", msg, false)
	}
}

func runAgentReachJSON(ctx context.Context, executable string, args []string, timeout time.Duration, job *jobobject.Job) (AgentReachEnvelope, error) {
	if timeout <= 0 {
		timeout = 20 * time.Second
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	cmd := exec.CommandContext(runCtx, executable, args...)
	cmd.Env = append(os.Environ(), "PYTHONUTF8=1", "PYTHONIOENCODING=utf-8")
	jobobject.HideConsole(cmd)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Start(); err != nil {
		return AgentReachEnvelope{}, NewProviderError("SOURCE_CLIENT_ERROR", err.Error(), false)
	}
	if job != nil {
		_ = job.AssignCmd(cmd)
	}
	waitErr := cmd.Wait()
	outStr := strings.TrimSpace(stdout.String())
	if idx := strings.Index(outStr, "{"); idx >= 0 {
		var env AgentReachEnvelope
		if jerr := json.Unmarshal([]byte(outStr[idx:]), &env); jerr == nil {
			if !env.OK {
				return env, mapAgentReachError(env.Error)
			}
			return env, nil
		}
	}
	if runCtx.Err() == context.DeadlineExceeded {
		return AgentReachEnvelope{}, NewProviderError("TIMEOUT", "agent-reach command timed out", true)
	}
	if waitErr != nil {
		detail := strings.TrimSpace(stderr.String())
		if detail == "" {
			detail = waitErr.Error()
		}
		return AgentReachEnvelope{}, NewProviderError("SOURCE_CLIENT_ERROR", detail, false)
	}
	return AgentReachEnvelope{}, NewProviderError("INVALID_RESPONSE", "agent-reach returned invalid JSON", false)
}

func AgentReachReadURL(ctx context.Context, executable, targetURL string, timeout time.Duration, job *jobobject.Job) (AgentReachItem, string, error) {
	env, err := runAgentReachJSON(ctx, executable, []string{"read", targetURL}, timeout, job)
	if err != nil {
		return AgentReachItem{}, "", err
	}
	if len(env.Items) == 0 {
		return AgentReachItem{}, "", NewProviderError("NOT_FOUND", "agent-reach read returned no items", false)
	}
	return env.Items[0], env.Backend, nil
}

type AgentReachAdapter struct {
	sourceID     string
	adapterID    string
	channel      string
	resultType   string
	caps         []string
	executable   string
	stateFile    string
	enabled      bool
	timeout      time.Duration
	job          *jobobject.Job
	runner       func(ctx context.Context, executable string, args []string, timeout time.Duration, job *jobobject.Job) (AgentReachEnvelope, error)
	v2exFallback ProviderAdapter

	hotCacheMu      sync.Mutex
	hotCacheTTL     time.Duration
	hotCacheExpires time.Time
	hotCacheItems   []AgentReachItem
	hotCacheBackend string
}

func NewAgentReachAdapter(sourceID, adapterID, channel, resultType string, caps []string, enabled bool, executable string, job *jobobject.Job) *AgentReachAdapter {
	execPath := ""
	if enabled {
		execPath = DiscoverAgentReach(executable)
	}
	return &AgentReachAdapter{
		sourceID:    sourceID,
		adapterID:   adapterID,
		channel:     channel,
		resultType:  resultType,
		caps:        caps,
		executable:  execPath,
		enabled:     enabled,
		timeout:     25 * time.Second,
		job:         job,
		runner:      runAgentReachJSON,
		hotCacheTTL: 90 * time.Second,
	}
}

func (a *AgentReachAdapter) SetV2EXFallback(adapter ProviderAdapter) {
	a.v2exFallback = adapter
}

func (a *AgentReachAdapter) Capabilities() domain.ProviderCapabilities {
	c := makeAdapter(
		a.sourceID,
		a.adapterID,
		domain.CategoryCommunity,
		domain.ChannelAPI,
		"agent_reach",
		a.caps,
		false,
		false,
		false,
		1,
		domain.ReliabilitySourceClient,
	)
	c.SupportsPagination = false
	return c
}

func (a *AgentReachAdapter) Configured() bool {
	return a != nil && a.enabled && a.executable != "" && AgentReachChannelActive(a.channel, a.stateFile)
}

func (a *AgentReachAdapter) MinInterval() time.Duration {
	return 500 * time.Millisecond
}

func (a *AgentReachAdapter) Healthcheck(context.Context) bool {
	return a.Configured()
}

func (a *AgentReachAdapter) fetchV2EXHot(ctx context.Context, fetchLimit int) (AgentReachEnvelope, error) {
	now := time.Now()
	if a.hotCacheTTL > 0 {
		a.hotCacheMu.Lock()
		if now.Before(a.hotCacheExpires) && len(a.hotCacheItems) > 0 {
			items := make([]AgentReachItem, len(a.hotCacheItems))
			copy(items, a.hotCacheItems)
			backend := a.hotCacheBackend
			a.hotCacheMu.Unlock()
			return AgentReachEnvelope{OK: true, Channel: "v2ex", Action: "hot", Backend: backend, Items: items}, nil
		}
		a.hotCacheMu.Unlock()
	}
	env, err := a.runner(ctx, a.executable, []string{"v2ex", "hot", "--limit", strconv.Itoa(fetchLimit)}, a.timeout, a.job)
	if err != nil {
		return env, err
	}
	if a.hotCacheTTL > 0 && len(env.Items) > 0 {
		items := make([]AgentReachItem, len(env.Items))
		copy(items, env.Items)
		a.hotCacheMu.Lock()
		a.hotCacheItems = items
		a.hotCacheBackend = env.Backend
		a.hotCacheExpires = time.Now().Add(a.hotCacheTTL)
		a.hotCacheMu.Unlock()
	}
	return env, nil
}

func (a *AgentReachAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if !a.Configured() {
		return nil, NewProviderError("NOT_CONFIGURED", "agent-reach executable not found, disabled, or channel not added", false)
	}
	limit := req.MaxResults
	if limit < 1 {
		limit = 5
	}
	if limit > 20 {
		limit = 20
	}
	var env AgentReachEnvelope
	var err error
	var v2exFilterQuery string
	if a.channel == "v2ex" {
		qTrim := strings.TrimSpace(req.Query)
		qLow := strings.ToLower(qTrim)
		if strings.HasPrefix(qLow, "node:") {
			nodeName := strings.TrimSpace(qTrim[len("node:"):])
			if nodeName == "" {
				return nil, NewProviderError("INVALID_REQUEST", "v2ex node name is empty", false)
			}
			env, err = a.runner(ctx, a.executable, []string{"v2ex", "node", nodeName, "--limit", strconv.Itoa(limit)}, a.timeout, a.job)
		} else {
			fetchLimit := 30
			if limit > fetchLimit {
				fetchLimit = limit
			}
			if qLow != "" && qLow != "hot" && qLow != "热门" {
				v2exFilterQuery = qTrim
			}
			env, err = a.fetchV2EXHot(ctx, fetchLimit)
		}
	} else {
		env, err = a.runner(ctx, a.executable, []string{a.channel, "search", req.Query, "--limit", strconv.Itoa(limit)}, a.timeout, a.job)
	}
	if err != nil {
		return nil, err
	}
	results := a.convertItems(env.Items, env.Backend, v2exFilterQuery, limit, req.Language)
	minWant := limit
	if minWant > 3 {
		minWant = 3
	}
	if a.channel == "v2ex" && v2exFilterQuery != "" && len(results) < minWant && a.v2exFallback != nil && a.v2exFallback.Configured() {
		fbReq := req
		fbReq.Query = v2exFilterQuery
		fbReq.Domain = "v2ex.com"
		fbReq.MaxResults = limit
		if fbResults, fbErr := a.v2exFallback.Search(ctx, fbReq); fbErr == nil {
			seen := map[string]bool{}
			for _, r := range results {
				seen[strings.TrimRight(strings.TrimSpace(r.URL), "/")] = true
			}
			for _, fr := range fbResults {
				uKey := strings.TrimRight(strings.TrimSpace(fr.URL), "/")
				if uKey == "" || seen[uKey] {
					continue
				}
				seen[uKey] = true
				ext := map[string]string{}
				for k, v := range fr.ExternalIdentifiers {
					ext[k] = v
				}
				if m := v2exTopicIDRe.FindStringSubmatch(fr.URL); len(m) > 1 {
					ext["v2ex_id"] = m[1]
				}
				meta := map[string]any{
					"agent_reach_channel": "v2ex",
					"v2ex_search_mode":    "keenable_site_index",
				}
				results = append(results, domain.SearchResult{
					ID:                  uuid.NewString(),
					SourceID:            "v2ex",
					AdapterID:           a.adapterID,
					Channel:             domain.ChannelAPI,
					ResultType:          "post",
					Title:               fr.Title,
					URL:                 fr.URL,
					OriginalLanguage:    domain.StrPtr(req.Language),
					Snippet:             fr.Snippet,
					PublishedAt:         fr.PublishedAt,
					RetrievedAt:         nowUTC(),
					Authors:             []string{},
					ExternalIdentifiers: ext,
					RawPayload:          meta,
				})
				if len(results) >= limit {
					break
				}
			}
		}
	}
	return results, nil
}

func (a *AgentReachAdapter) convertItems(items []AgentReachItem, backend, filterQuery string, limit int, lang string) []domain.SearchResult {
	var tokens []string
	if filterQuery != "" {
		for _, tok := range strings.Fields(strings.ToLower(filterQuery)) {
			if tok != "" {
				tokens = append(tokens, tok)
			}
		}
	}
	out := make([]domain.SearchResult, 0, len(items))
	for _, it := range items {
		itemURL := strings.TrimSpace(it.URL)
		if itemURL == "" {
			continue
		}
		if len(tokens) > 0 {
			hay := strings.ToLower(it.Title + "\n" + it.Text)
			matched := false
			for _, tok := range tokens {
				if strings.Contains(hay, tok) {
					matched = true
					break
				}
			}
			if !matched {
				continue
			}
		}
		title := strings.TrimSpace(it.Title)
		if title == "" {
			title = itemURL
		}
		authors := []string{}
		if au := strings.TrimSpace(it.Author); au != "" {
			authors = append(authors, au)
		}
		snip := strings.TrimSpace(it.Text)
		if len(snip) > 600 {
			snip = truncateUTF8(snip, 600)
		}
		ext := map[string]string{}
		if it.Raw != nil {
			if bvid, ok := it.Raw["bvid"].(string); ok && bvid != "" {
				ext["bilibili_bvid"] = bvid
			}
			if idVal, ok := it.Raw["id"]; ok && idVal != nil {
				var idStr string
				if f, ok := idVal.(float64); ok && f == float64(int64(f)) {
					idStr = strconv.FormatInt(int64(f), 10)
				} else {
					idStr = strings.TrimSpace(fmt.Sprint(idVal))
				}
				if idStr != "" {
					ext[a.sourceID+"_id"] = idStr
				}
			}
		}
		meta := map[string]any{
			"agent_reach_channel": a.channel,
			"agent_reach_backend": backend,
		}
		if it.Raw != nil {
			meta["raw"] = it.Raw
		}
		out = append(out, domain.SearchResult{
			ID:                  uuid.NewString(),
			SourceID:            a.sourceID,
			AdapterID:           a.adapterID,
			Channel:             domain.ChannelAPI,
			ResultType:          a.resultType,
			Title:               title,
			URL:                 itemURL,
			OriginalLanguage:    domain.StrPtr(lang),
			Snippet:             strPtr(snip),
			PublishedAt:         parseISODate(it.PublishedAt),
			RetrievedAt:         nowUTC(),
			Authors:             authors,
			ExternalIdentifiers: ext,
			RawPayload:          meta,
		})
		if len(out) >= limit {
			break
		}
	}
	return out
}
