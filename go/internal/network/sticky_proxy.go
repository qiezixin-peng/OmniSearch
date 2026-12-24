package network

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"gopkg.in/yaml.v3"

	"omnisearch/internal/jobobject"
)

const DedicatedSelector = "OmniSearch-Egress"

var (
	healthyPrefixRe  = regexp.MustCompile(`^\[HEALTHY:([^\]]+)\]\s*`)
	blockedLabels    = []string{"官网", "流量", "剩余", "到期", "重置", "套餐"}
	metaProxyTypeSet = map[string]bool{
		"selector": true, "select": true, "urltest": true, "url-test": true,
		"fallback": true, "loadbalance": true, "load-balance": true,
		"direct": true, "reject": true, "compatible": true,
	}
)

type StickyProxyManager struct {
	runtimeDir     string
	clashConfigDir string
	mihomoExe      string
	proxyPort      int
	controllerPort int
	enabled        bool
	job            *jobobject.Job

	mu           sync.Mutex
	cmd          *exec.Cmd
	currentRoute string
	routes       []string
	quarantined  map[string]time.Time
	client       *http.Client
}

func NewStickyProxyManager(runtimeDir, clashConfigDir, mihomoExe string, proxyPort, controllerPort int, enabled bool, job *jobobject.Job) *StickyProxyManager {
	return &StickyProxyManager{
		runtimeDir:     runtimeDir,
		clashConfigDir: clashConfigDir,
		mihomoExe:      mihomoExe,
		proxyPort:      proxyPort,
		controllerPort: controllerPort,
		enabled:        enabled,
		job:            job,
		quarantined:    map[string]time.Time{},
		client:         &http.Client{Timeout: 4 * time.Second},
	}
}

func CanonicalRouteKey(name string) string {
	return strings.TrimSpace(healthyPrefixRe.ReplaceAllString(strings.TrimSpace(name), "[$1] "))
}

func (m *StickyProxyManager) ProxyURL() string {
	if m == nil || !m.enabled {
		return ""
	}
	if _, err := m.EnsureStarted(context.Background()); err != nil {
		return ""
	}
	return fmt.Sprintf("http://127.0.0.1:%d", m.proxyPort)
}

func (m *StickyProxyManager) CurrentRoute() string {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.currentRoute
}

func (m *StickyProxyManager) EnsureStarted(ctx context.Context) (string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if !m.enabled {
		return "", nil
	}
	if m.cmd != nil && m.cmd.Process != nil {
		if m.controllerAlive(ctx) {
			return fmt.Sprintf("http://127.0.0.1:%d", m.proxyPort), nil
		}
	}
	if m.mihomoExe == "" {
		return "", fmt.Errorf("mihomo executable not configured")
	}
	if _, err := os.Stat(m.mihomoExe); err != nil {
		return "", fmt.Errorf("mihomo executable missing: %w", err)
	}
	cfgPath, routes, err := m.buildSanitizedConfig()
	if err != nil {
		return "", err
	}
	workDir := filepath.Dir(cfgPath)
	cmd := exec.Command(m.mihomoExe, "-d", workDir, "-f", cfgPath)
	jobobject.HideConsole(cmd)
	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("start mihomo: %w", err)
	}
	if m.job != nil {
		_ = m.job.AssignCmd(cmd)
	}
	m.cmd = cmd
	m.routes = routes
	if len(routes) > 0 && m.currentRoute == "" {
		m.currentRoute = routes[0]
	}
	deadline := time.Now().Add(8 * time.Second)
	for time.Now().Before(deadline) {
		if m.controllerAlive(ctx) {
			return fmt.Sprintf("http://127.0.0.1:%d", m.proxyPort), nil
		}
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-time.After(150 * time.Millisecond):
		}
	}
	return fmt.Sprintf("http://127.0.0.1:%d", m.proxyPort), nil
}

func (m *StickyProxyManager) controllerAlive(ctx context.Context) bool {
	pCtx, cancel := context.WithTimeout(ctx, 1*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(pCtx, http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/version", m.controllerPort), nil)
	if err != nil {
		return false
	}
	resp, err := m.client.Do(req)
	if err != nil {
		return false
	}
	_ = resp.Body.Close()
	return resp.StatusCode == 200
}

func (m *StickyProxyManager) Rotate(ctx context.Context, failedRoute string) string {
	m.mu.Lock()
	defer m.mu.Unlock()
	if !m.enabled || len(m.routes) == 0 {
		return ""
	}
	if failedRoute != "" {
		m.quarantined[failedRoute] = time.Now().Add(5 * time.Minute)
	}
	now := time.Now()
	var next string
	for _, r := range m.routes {
		if r == m.currentRoute {
			continue
		}
		if until, ok := m.quarantined[r]; ok && until.After(now) {
			continue
		}
		next = r
		break
	}
	if next == "" {
		next = m.routes[0]
	}
	if m.controllerAlive(ctx) {
		body, _ := json.Marshal(map[string]string{"name": next})
		req, _ := http.NewRequestWithContext(ctx, http.MethodPut,
			fmt.Sprintf("http://127.0.0.1:%d/proxies/%s", m.controllerPort, url.PathEscape(DedicatedSelector)),
			bytes.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		if resp, err := m.client.Do(req); err == nil {
			_ = resp.Body.Close()
		}
	}
	m.currentRoute = next
	return next
}

func (m *StickyProxyManager) Diagnostics() map[string]any {
	m.mu.Lock()
	defer m.mu.Unlock()
	return map[string]any{
		"enabled":         m.enabled,
		"running":         m.cmd != nil && m.cmd.Process != nil,
		"proxy_port":      m.proxyPort,
		"controller_port": m.controllerPort,
		"current_route":   m.currentRoute,
		"route_count":     len(m.routes),
	}
}

func (m *StickyProxyManager) Close() error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.cmd != nil && m.cmd.Process != nil {
		_ = m.cmd.Process.Kill()
		_, _ = m.cmd.Process.Wait()
		m.cmd = nil
	}
	return nil
}

func (m *StickyProxyManager) buildSanitizedConfig() (string, []string, error) {
	if m.clashConfigDir == "" {
		return "", nil, fmt.Errorf("clash config dir is empty")
	}
	srcDirInfo, err := os.Lstat(m.clashConfigDir)
	if err != nil || srcDirInfo.Mode()&os.ModeSymlink != 0 {
		return "", nil, fmt.Errorf("clash config dir unavailable or symlink")
	}
	candidates := []string{
		filepath.Join(m.clashConfigDir, "clash-verge.yaml"),
		filepath.Join(m.clashConfigDir, "config.yaml"),
	}
	var srcPath string
	for _, c := range candidates {
		info, err := os.Lstat(c)
		if err == nil && info.Mode()&os.ModeSymlink == 0 && !info.IsDir() {
			srcPath = c
			break
		}
	}
	if srcPath == "" {
		return "", nil, fmt.Errorf("no Clash Verge YAML found in %s", m.clashConfigDir)
	}
	raw, err := os.ReadFile(srcPath)
	if err != nil {
		return "", nil, err
	}
	cfg := map[string]any{}
	if err := yaml.Unmarshal(raw, &cfg); err != nil {
		return "", nil, fmt.Errorf("parse clash yaml: %w", err)
	}
	// Only carry inline nodes over. Never inherit listeners, TUN, provider
	// downloads, controller secrets or filesystem paths from the desktop config.
	cfg = map[string]any{"proxies": cfg["proxies"], "secret": "", "tun": map[string]any{"enable": false}}
	cfg["mixed-port"] = m.proxyPort
	cfg["external-controller"] = fmt.Sprintf("127.0.0.1:%d", m.controllerPort)
	cfg["allow-lan"] = false
	cfg["bind-address"] = "127.0.0.1"
	cfg["mode"] = "rule"
	cfg["dns"] = map[string]any{"enable": true, "enhanced-mode": "redir-host", "nameserver": []string{"223.5.5.5", "119.29.29.29"}}
	routes := SanitizeProxies(cfg)
	if len(routes) == 1 && routes[0] == "DIRECT" {
		return "", nil, fmt.Errorf("no eligible inline proxy nodes")
	}
	cfg["proxy-groups"] = []map[string]any{
		{
			"name":    DedicatedSelector,
			"type":    "select",
			"proxies": routes,
		},
	}
	cfg["rules"] = []string{"IP-CIDR,127.0.0.0/8,DIRECT,no-resolve", "IP-CIDR6,::1/128,DIRECT,no-resolve", "MATCH," + DedicatedSelector}

	outDir := filepath.Join(m.runtimeDir, "sticky-proxy")
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return "", nil, err
	}
	for _, geo := range []string{"Country.mmdb", "ASN.mmdb", "geoip.dat", "geosite.dat"} {
		src := filepath.Join(m.clashConfigDir, geo)
		dst := filepath.Join(outDir, geo)
		if info, err := os.Lstat(src); err == nil && info.Mode()&os.ModeSymlink == 0 && !info.IsDir() {
			if _, derr := os.Stat(dst); os.IsNotExist(derr) {
				copyFile(src, dst)
			}
		}
	}
	outPath := filepath.Join(outDir, "config.yaml")
	outBytes, err := yaml.Marshal(cfg)
	if err != nil {
		return "", nil, err
	}
	if err := os.WriteFile(outPath, outBytes, 0o600); err != nil {
		return "", nil, err
	}
	return outPath, routes, nil
}

func SanitizeProxies(cfg map[string]any) []string {
	rawProxies, _ := cfg["proxies"].([]any)
	seenKeys := map[string]bool{}
	seenNames := map[string]bool{}
	unwrapped := map[string]bool{}
	for _, it := range rawProxies {
		m, ok := it.(map[string]any)
		if !ok {
			continue
		}
		name, _ := m["name"].(string)
		if name != "" && !strings.HasPrefix(strings.TrimSpace(name), "[HEALTHY:") {
			unwrapped[CanonicalRouteKey(name)] = true
		}
	}
	kept := []string{}
	cleanProxies := make([]map[string]any, 0, len(rawProxies))
	for _, it := range rawProxies {
		m, ok := it.(map[string]any)
		if !ok {
			continue
		}
		name, _ := m["name"].(string)
		pType, _ := m["type"].(string)
		if name == "" || metaProxyTypeSet[strings.ToLower(pType)] {
			continue
		}
		blocked := false
		for _, lbl := range blockedLabels {
			if strings.Contains(name, lbl) {
				blocked = true
				break
			}
		}
		if blocked {
			continue
		}
		ck := CanonicalRouteKey(name)
		if strings.HasPrefix(strings.TrimSpace(name), "[HEALTHY:") && unwrapped[ck] {
			continue
		}
		if seenNames[name] || seenKeys[ck] {
			continue
		}
		seenNames[name] = true
		seenKeys[ck] = true
		cleanProxies = append(cleanProxies, m)
		kept = append(kept, name)
	}
	if len(kept) == 0 {
		kept = []string{"DIRECT"}
	}
	cfg["proxies"] = cleanProxies
	return kept
}

func copyFile(src, dst string) {
	in, err := os.Open(src)
	if err != nil {
		return
	}
	defer in.Close()
	out, err := os.Create(dst)
	if err != nil {
		return
	}
	defer out.Close()
	_, _ = io.Copy(out, in)
}
