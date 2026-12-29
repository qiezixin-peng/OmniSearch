package security

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

var globalDoH = []string{
	"https://dns.google/resolve",
	"https://cloudflare-dns.com/dns-query",
}

var dohEndpoints = append([]string{
	"https://dns.alidns.com/resolve",
	"https://doh.pub/resolve",
}, globalDoH...)

// Some regional resolvers return unrelated public IPs for these providers.
// Never cache those answers as connection targets when proxy DNS uses fake IPs.
func resolversFor(host string) []string {
	for _, domain := range []string{"wikipedia.org", "wikimedia.org", "google.com", "google.co.jp", "google.com.hk"} {
		if host == domain || strings.HasSuffix(host, "."+domain) {
			return globalDoH
		}
	}
	return dohEndpoints
}

const (
	dohCacheTTL     = 300 * time.Second
	dohCacheMaxSize = 512
)

var fakeIPPrefix = netip.MustParsePrefix("198.18.0.0/15")

var nonGlobalPrefixes = []netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"),
	netip.MustParsePrefix("10.0.0.0/8"),
	netip.MustParsePrefix("100.64.0.0/10"),
	netip.MustParsePrefix("127.0.0.0/8"),
	netip.MustParsePrefix("169.254.0.0/16"),
	netip.MustParsePrefix("172.16.0.0/12"),
	netip.MustParsePrefix("192.0.0.0/24"),
	netip.MustParsePrefix("192.0.2.0/24"),
	netip.MustParsePrefix("192.168.0.0/16"),
	netip.MustParsePrefix("198.18.0.0/15"),
	netip.MustParsePrefix("198.51.100.0/24"),
	netip.MustParsePrefix("203.0.113.0/24"),
	netip.MustParsePrefix("224.0.0.0/4"),
	netip.MustParsePrefix("240.0.0.0/4"),
	netip.MustParsePrefix("255.255.255.255/32"),
	netip.MustParsePrefix("::/128"),
	netip.MustParsePrefix("::1/128"),
	netip.MustParsePrefix("64:ff9b::/96"),
	netip.MustParsePrefix("64:ff9b:1::/48"),
	netip.MustParsePrefix("100::/64"),
	netip.MustParsePrefix("2001:db8::/32"),
	netip.MustParsePrefix("fc00::/7"),
	netip.MustParsePrefix("fe80::/10"),
	netip.MustParsePrefix("ff00::/8"),
}

type UnsafeURLError struct {
	Message string
}

func (e *UnsafeURLError) Error() string {
	return e.Message
}

type dohEntry struct {
	expiresAt time.Time
	ips       []string
}

var (
	dohMu     sync.Mutex
	dohCache  = map[string]dohEntry{}
	dohHits   int64
	dohMisses int64
	dohClient = &http.Client{
		Timeout:       4 * time.Second,
		Transport:     &http.Transport{Proxy: nil},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
)

func ClearDoHCache() {
	dohMu.Lock()
	defer dohMu.Unlock()
	dohCache = map[string]dohEntry{}
	dohHits = 0
	dohMisses = 0
}

func DoHCacheStats() map[string]any {
	dohMu.Lock()
	defer dohMu.Unlock()
	now := time.Now()
	for k, entry := range dohCache {
		if !entry.expiresAt.After(now) {
			delete(dohCache, k)
		}
	}
	return map[string]any{
		"entries":     len(dohCache),
		"max_size":    dohCacheMaxSize,
		"ttl_seconds": dohCacheTTL.Seconds(),
		"hits":        dohHits,
		"misses":      dohMisses,
	}
}

func IsGlobalIP(addr netip.Addr) bool {
	if !addr.IsValid() {
		return false
	}
	if addr.Is4In6() {
		addr = addr.Unmap()
	}
	if addr.Zone() != "" {
		return false
	}
	for _, p := range nonGlobalPrefixes {
		if p.Contains(addr) {
			return false
		}
	}
	return addr.IsGlobalUnicast()
}

func IsFakeProxyIP(address string) bool {
	addr, err := netip.ParseAddr(address)
	if err != nil {
		return false
	}
	if addr.Is4In6() {
		addr = addr.Unmap()
	}
	return fakeIPPrefix.Contains(addr)
}

func ValidatePublicURL(ctx context.Context, rawURL string) error {
	parsed, err := url.Parse(rawURL)
	if err != nil {
		return &UnsafeURLError{Message: "only public HTTP(S) URLs are allowed"}
	}
	scheme := strings.ToLower(parsed.Scheme)
	host := parsed.Hostname()
	if (scheme != "http" && scheme != "https") || host == "" {
		return &UnsafeURLError{Message: "only public HTTP(S) URLs are allowed"}
	}
	if portStr := parsed.Port(); portStr != "" {
		p, err := strconv.Atoi(portStr)
		if err != nil || p < 0 || p > 65535 {
			return &UnsafeURLError{Message: fmt.Sprintf("invalid URL port: %s", host)}
		}
	}
	if addr, err := netip.ParseAddr(host); err == nil {
		if !IsGlobalIP(addr) {
			return &UnsafeURLError{Message: fmt.Sprintf("URL uses a non-public address: %s", addr)}
		}
		return nil
	}
	_, err = publicAddresses(ctx, host)
	return err
}

// DialPublic connects to the exact validated IP. TLS still uses the URL hostname.
func DialPublic(ctx context.Context, network, address string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(address)
	if err != nil {
		return nil, err
	}
	ips, err := publicAddresses(ctx, host)
	if err != nil {
		return nil, err
	}
	dialer := net.Dialer{Timeout: 10 * time.Second}
	dial := dialer.DialContext
	if proxy := os.Getenv("OMNISEARCH_PUBLIC_CONNECT_PROXY"); proxy != "" {
		dial = func(ctx context.Context, _ string, target string) (net.Conn, error) {
			return connectPublicIP(ctx, proxy, target)
		}
	}
	var last error
	for _, ip := range ips {
		conn, err := dial(ctx, network, net.JoinHostPort(ip, port))
		if err == nil {
			return conn, nil
		}
		last = err
	}
	return nil, last
}

func publicAddresses(ctx context.Context, host string) ([]string, error) {
	if addr, err := netip.ParseAddr(host); err == nil {
		if !IsGlobalIP(addr) {
			return nil, &UnsafeURLError{Message: "non-public IP"}
		}
		return []string{addr.String()}, nil
	}
	resolved, err := net.DefaultResolver.LookupHost(ctx, host)
	if err != nil || len(resolved) == 0 {
		return nil, &UnsafeURLError{Message: fmt.Sprintf("URL host could not be resolved: %s", host)}
	}
	allFake := true
	for _, ipStr := range resolved {
		if !IsFakeProxyIP(ipStr) {
			allFake = false
			break
		}
	}
	if allFake {
		dohIPs, err := resolveDoH(ctx, host)
		if err != nil {
			return nil, err
		}
		resolved = dohIPs
	}
	for _, ipStr := range resolved {
		addr, err := netip.ParseAddr(ipStr)
		if err != nil || !IsGlobalIP(addr) {
			return nil, &UnsafeURLError{Message: fmt.Sprintf("URL resolves to a non-public address: %s", ipStr)}
		}
	}
	return resolved, nil
}

func resolveDoH(ctx context.Context, hostname string) ([]string, error) {
	return resolveWithClient(ctx, hostname, dohClient)
}

func resolveWithClient(ctx context.Context, hostname string, client *http.Client) ([]string, error) {
	key := strings.ToLower(strings.TrimSuffix(hostname, "."))
	now := time.Now()

	dohMu.Lock()
	if entry, ok := dohCache[key]; ok {
		if entry.expiresAt.After(now) {
			dohHits++
			out := append([]string(nil), entry.ips...)
			dohMu.Unlock()
			return out, nil
		}
		delete(dohCache, key)
	}
	dohMisses++
	dohMu.Unlock()

	type dohResponse struct {
		Status int
		Answer []struct {
			Type int    `json:"type"`
			Data string `json:"data"`
		} `json:"Answer"`
	}
	var lastErr error
	for _, kind := range []string{"A", "AAAA"} {
		for _, endpoint := range resolversFor(key) {
			if err := ctx.Err(); err != nil {
				return nil, err
			}
			reqURL := fmt.Sprintf("%s?name=%s&type=%s", endpoint, url.QueryEscape(hostname), kind)
			req, err := http.NewRequestWithContext(ctx, http.MethodGet, reqURL, nil)
			if err != nil {
				lastErr = err
				continue
			}
			req.Header.Set("Accept", "application/dns-json")
			resp, err := client.Do(req)
			if err != nil {
				lastErr = err
				continue
			}
			var payload dohResponse
			decErr := json.NewDecoder(io.LimitReader(resp.Body, 64*1024)).Decode(&payload)
			status := resp.StatusCode
			_ = resp.Body.Close()
			if status < 200 || status >= 300 || decErr != nil || payload.Status != 0 {
				lastErr = fmt.Errorf("DoH HTTP=%d DNS=%d err=%v", status, payload.Status, decErr)
				continue
			}
			ips := make([]string, 0, len(payload.Answer))
			for _, ans := range payload.Answer {
				if (ans.Type == 1 || ans.Type == 28) && ans.Data != "" {
					addr, parseErr := netip.ParseAddr(ans.Data)
					if parseErr != nil || !IsGlobalIP(addr) {
						return nil, &UnsafeURLError{Message: "non-public address in DNS response"}
					}
					ips = append(ips, ans.Data)
				}
			}
			if len(ips) > 0 {
				storeDoHCache(key, ips, time.Now())
				return ips, nil
			}
		}
	}
	msg := "public DNS verification failed for proxy Fake-IP"
	if lastErr != nil {
		msg = fmt.Sprintf("%s: %v", msg, lastErr)
	}
	return nil, &UnsafeURLError{Message: msg}
}

func storeDoHCache(key string, ips []string, now time.Time) {
	dohMu.Lock()
	defer dohMu.Unlock()
	if len(dohCache) >= dohCacheMaxSize {
		for k, entry := range dohCache {
			if !entry.expiresAt.After(now) {
				delete(dohCache, k)
			}
		}
		for len(dohCache) >= dohCacheMaxSize {
			for k := range dohCache {
				delete(dohCache, k)
				break
			}
		}
	}
	dohCache[key] = dohEntry{
		expiresAt: now.Add(dohCacheTTL),
		ips:       append([]string(nil), ips...),
	}
}
