package mcp

import (
	"context"
	"encoding/json"
	"path/filepath"
	"testing"

	"omnisearch/internal/config"
	"omnisearch/internal/services"
)

func TestMCPFullAndLiteProfiles(t *testing.T) {
	tmp := t.TempDir()
	s := config.Settings{
		DatabaseURL:        "sqlite:///" + filepath.ToSlash(filepath.Join(tmp, "mcp.db")),
		RuntimeDir:         tmp,
		ObjectStorePath:    filepath.Join(tmp, "objects"),
		ChromeUserDataDir:  filepath.Join(tmp, "chrome"),
		EgoScriptDir:       filepath.Join(tmp, "ego"),
		StickyProxyEnabled: false,
		SidecarDisabled:    true,
		RSSHubBaseURL:      "http://127.0.0.1:1200",
	}
	rt, err := services.BuildRuntime(context.Background(), s)
	if err != nil {
		t.Fatalf("build runtime: %v", err)
	}
	defer rt.Close()

	full := NewServer(rt, "full")
	raw, ok := full.HandleJSONRPC(context.Background(), []byte(`{"jsonrpc":"2.0","id":1,"method":"tools/list"}`))
	if !ok {
		t.Fatal("expected response")
	}
	var listResp struct {
		Result struct {
			Tools []map[string]any `json:"tools"`
		} `json:"result"`
	}
	if err := json.Unmarshal(raw, &listResp); err != nil {
		t.Fatal(err)
	}
	if len(listResp.Result.Tools) != 24 {
		t.Fatalf("expected 24 full tools, got %d", len(listResp.Result.Tools))
	}

	lite := NewServer(rt, "lite")
	rawLite, _ := lite.HandleJSONRPC(context.Background(), []byte(`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`))
	var liteResp struct {
		Result struct {
			Tools []map[string]any `json:"tools"`
		} `json:"result"`
	}
	_ = json.Unmarshal(rawLite, &liteResp)
	if len(liteResp.Result.Tools) != 11 {
		t.Fatalf("expected 11 lite tools (10 + call_advanced_tool), got %d", len(liteResp.Result.Tools))
	}

	// Verify call_advanced_tool(tool_name="list") returns 14 tools.
	rawAdv, _ := lite.HandleJSONRPC(context.Background(), []byte(`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"call_advanced_tool","arguments":{"tool_name":"list"}}}`))
	var advResp struct {
		Result struct {
			IsError           bool           `json:"isError"`
			StructuredContent map[string]any `json:"structuredContent"`
		} `json:"result"`
	}
	_ = json.Unmarshal(rawAdv, &advResp)
	if advResp.Result.IsError {
		t.Fatalf("call_advanced_tool list failed: %s", string(rawAdv))
	}
	if cnt, _ := advResp.Result.StructuredContent["count"].(float64); int(cnt) != 14 {
		t.Fatalf("expected 14 advanced tools, got %v", advResp.Result.StructuredContent["count"])
	}

	// Verify invoking an advanced tool works.
	rawSrc, _ := lite.HandleJSONRPC(context.Background(), []byte(`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"call_advanced_tool","arguments":{"tool_name":"list_sources","arguments":{}}}}`))
	var srcResp struct {
		Result struct {
			IsError           bool           `json:"isError"`
			StructuredContent map[string]any `json:"structuredContent"`
		} `json:"result"`
	}
	_ = json.Unmarshal(rawSrc, &srcResp)
	if srcResp.Result.IsError || srcResp.Result.StructuredContent["tool_name"] != "list_sources" {
		t.Fatalf("unexpected list_sources result: %s", string(rawSrc))
	}
}
