package security

import (
	"context"
	"errors"
	"io"
	"net/http"
	"slices"
	"strings"
	"testing"
)

type dnsTransport func(*http.Request) (*http.Response, error)

func (f dnsTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestProviderDNSRouting(t *testing.T) {
	for _, host := range []string{"google.com", "www.google.co.jp", "www.google.com.hk", "en.wikipedia.org", "zh.wikipedia.org", "upload.wikimedia.org"} {
		if !slices.Equal(resolversFor(host), []string{"https://dns.google/resolve", "https://cloudflare-dns.com/dns-query"}) {
			t.Fatal(host)
		}
	}
	for _, host := range []string{"example.org", "notgoogle.com", "en.wikipedia.org.example.net"} {
		if !slices.Equal(resolversFor(host), dohEndpoints) {
			t.Fatal(host)
		}
	}
}

func TestProviderDNSFallback(t *testing.T) {
	ClearDoHCache()
	t.Cleanup(ClearDoHCache)
	var hosts []string
	c := &http.Client{Transport: dnsTransport(func(r *http.Request) (*http.Response, error) {
		hosts = append(hosts, r.URL.Host)
		body := "{\"Status\":2}"
		if r.URL.Host == "cloudflare-dns.com" {
			body = "{\"Status\":0,\"Answer\":[{\"type\":1,\"data\":\"93.184.216.34\"}]}"
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body)), Request: r}, nil
	})}
	for _, name := range []string{"EN.Wikipedia.Org.", "en.wikipedia.org"} {
		got, err := resolveWithClient(t.Context(), name, c)
		if err != nil || !slices.Equal(got, []string{"93.184.216.34"}) {
			t.Fatal(got, err)
		}
	}
	if !slices.Equal(hosts, []string{"dns.google", "cloudflare-dns.com"}) {
		t.Fatal(hosts)
	}
}

func TestProviderDNSRejectsMixedAnswers(t *testing.T) {
	ClearDoHCache()
	t.Cleanup(ClearDoHCache)
	for _, ip := range []string{"127.0.0.1", "198.18.0.2", "169.254.169.254", "::1", "10.0.0.1", "invalid"} {
		c := &http.Client{Transport: dnsTransport(func(r *http.Request) (*http.Response, error) {
			body := "{\"Answer\":[{\"type\":1,\"data\":\"93.184.216.34\"},{\"type\":1,\"data\":\"" + ip + "\"}]}"
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body)), Request: r}, nil
		})}
		_, err := resolveWithClient(t.Context(), "www.google.com", c)
		var unsafe *UnsafeURLError
		if !errors.As(err, &unsafe) || DoHCacheStats()["entries"] != 0 {
			t.Fatal(ip, err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := resolveWithClient(ctx, "www.google.com", nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
