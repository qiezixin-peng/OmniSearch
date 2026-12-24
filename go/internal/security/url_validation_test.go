package security

import (
	"context"
	"net/netip"
	"testing"
)

func TestIsGlobalIP(t *testing.T) {
	blocked := []string{
		"127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
		"100.64.0.1", "169.254.169.254", "198.18.0.1", "198.19.255.254",
		"0.0.0.0", "224.0.0.1", "::1", "fc00::1", "fe80::1",
		"::ffff:127.0.0.1", "::ffff:192.168.1.1",
	}
	for _, ip := range blocked {
		if IsGlobalIP(netip.MustParseAddr(ip)) {
			t.Fatalf("expected %s to be blocked as non-global", ip)
		}
	}
	allowed := []string{"1.1.1.1", "8.8.8.8", "93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"}
	for _, ip := range allowed {
		if !IsGlobalIP(netip.MustParseAddr(ip)) {
			t.Fatalf("expected %s to be allowed as global", ip)
		}
	}
}

func TestValidatePublicURLRejectsUnsafe(t *testing.T) {
	cases := []string{
		"file:///etc/passwd",
		"ftp://example.com/file",
		"http://127.0.0.1:8000/health",
		"http://10.0.0.5/",
		"http://169.254.169.254/latest/meta-data/",
		"http://198.18.0.10/",
		"http://[::1]/",
	}
	for _, c := range cases {
		if err := ValidatePublicURL(context.Background(), c); err == nil {
			t.Fatalf("expected unsafe URL error for %s", c)
		}
	}
}

func TestValidatePublicURLAllowsPublicLiteral(t *testing.T) {
	if err := ValidatePublicURL(context.Background(), "https://93.184.216.34/page"); err != nil {
		t.Fatalf("expected public IP literal to pass, got: %v", err)
	}
}
