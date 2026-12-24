package network

import (
	"gopkg.in/yaml.v3"
	"os"
	"path/filepath"
	"testing"
)

func TestDedicatedProxyDoesNotInheritDesktopListeners(t *testing.T) {
	src := t.TempDir()
	raw := "tun: {enable: true}\nsecret: inherited\ndns: {listen: ':53'}\nproxy-providers: {remote: {type: http}}\nrule-providers: {}\nlisteners: []\nproxies: [{name: local, type: socks5}]\n"
	if err := os.WriteFile(filepath.Join(src, "config.yaml"), []byte(raw), 0600); err != nil {
		t.Fatal(err)
	}
	m := NewStickyProxyManager(t.TempDir(), src, "", 17997, 19197, true, nil)
	path, routes, err := m.buildSanitizedConfig()
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var cfg map[string]any
	if err := yaml.Unmarshal(data, &cfg); err != nil {
		t.Fatal(err)
	}
	if cfg["tun"].(map[string]any)["enable"] != false || cfg["secret"] != "" || cfg["dns"].(map[string]any)["listen"] != nil || cfg["listeners"] != nil || cfg["proxy-providers"] != nil || cfg["rule-providers"] != nil || len(routes) != 1 || routes[0] != "local" {
		t.Fatal("desktop proxy configuration leaked")
	}
}
