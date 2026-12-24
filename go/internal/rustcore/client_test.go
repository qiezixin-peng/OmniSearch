package rustcore

import (
	"archive/zip"
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func testCoreBinary(t *testing.T) string {
	t.Helper()
	candidates := []string{
		filepath.Join("..", "..", "..", "bin", "omnisearch-core.exe"),
		filepath.Join("..", "..", "..", "rust", "omnisearch-core", "target", "release", "omnisearch-core.exe"),
		filepath.Join("..", "..", "..", "rust", "omnisearch-core", "target", "debug", "omnisearch-core.exe"),
	}
	for _, c := range candidates {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			abs, err := filepath.Abs(c)
			if err == nil {
				return abs
			}
			return c
		}
	}
	t.Skip("omnisearch-core binary not built yet")
	return ""
}

func makeUnsafeTraversalZip(t *testing.T) []byte {
	t.Helper()
	var buf bytes.Buffer
	zw := zip.NewWriter(&buf)
	w, err := zw.Create("../evil.xml")
	if err != nil {
		t.Fatal(err)
	}
	_, _ = w.Write([]byte("<evil/>"))
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func makeMinimalDocx(t *testing.T) []byte {
	t.Helper()
	var buf bytes.Buffer
	zw := zip.NewWriter(&buf)
	w, err := zw.Create("word/document.xml")
	if err != nil {
		t.Fatal(err)
	}
	_, _ = w.Write([]byte(`<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>OmniSearch Core</w:t></w:r></w:p>
    <w:p><w:r><w:t>Rust IPC integration test paragraph.</w:t></w:r></w:p>
  </w:body>
</w:document>`))
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestRustCoreIPCContractsAndRecovery(t *testing.T) {
	bin := testCoreBinary(t)
	client, err := NewClient(bin, 1, nil)
	if err != nil {
		t.Fatalf("new rustcore client: %v", err)
	}
	defer client.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	// ExtractHTML with fenced code block language annotation
	htmlDoc := `<html><head><title>Docs</title></head><body><nav>menu</nav><main><h1>Guide</h1><pre><code class="language-rust">fn main() {}</code></pre><pre><code class="language-go">package main</code></pre><p>Body text for extraction check.</p></main></body></html>`
	extRes, err := client.ExtractHTML(ctx, htmlDoc, "", "auto")
	if err != nil {
		t.Fatalf("ExtractHTML failed: %v", err)
	}
	if !strings.Contains(extRes.Text, "```rust") || !strings.Contains(extRes.Text, "fn main()") {
		t.Fatalf("expected fenced rust code block, got: %s", extRes.Text)
	}

	// ExtractLinks stripping tracking params
	links, err := client.ExtractLinks(ctx, `<a href="/doc?utm_source=x&amp;keep=1#frag">d</a><a href="javascript:void(0)">bad</a>`, "https://example.com/", 10)
	if err != nil {
		t.Fatalf("ExtractLinks failed: %v", err)
	}
	if len(links) != 1 || links[0] != "https://example.com/doc?keep=1" {
		t.Fatalf("unexpected links: %#v", links)
	}

	// OfficeSecurityError recovery on the same stdio worker
	unsafeZip := makeUnsafeTraversalZip(t)
	_, err = client.ExtractOffice(ctx, unsafeZip, "")
	var rpcErr *RPCError
	if !errors.As(err, &rpcErr) || rpcErr.Code != "OfficeSecurityError" {
		t.Fatalf("expected OfficeSecurityError, got: %v", err)
	}

	// Valid DOCX immediately after error proves worker stays healthy
	docx := makeMinimalDocx(t)
	fmtName, err := client.DetectOfficeFormat(ctx, docx)
	if err != nil || fmtName != "docx" {
		t.Fatalf("DetectOfficeFormat = %q err=%v", fmtName, err)
	}
	offRes, err := client.ExtractOffice(ctx, docx, "docx")
	if err != nil || !strings.Contains(offRes.Text, "# OmniSearch Core") {
		t.Fatalf("ExtractOffice failed: %+v err=%v", offRes, err)
	}

	// ParseSitemap returns structured URL objects with optional lastmod
	smXML := `<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.com/a</loc><lastmod>2026-12-01</lastmod></url></urlset>`
	sm, err := client.ParseSitemap(ctx, smXML, "")
	if err != nil || sm.Kind != "urlset" || len(sm.URLs) != 1 || sm.URLs[0].URL != "https://example.com/a" {
		t.Fatalf("ParseSitemap unexpected result: %+v err=%v", sm, err)
	}

	// AnalyzeQuery returns structured variant objects
	qa, err := client.AnalyzeQuery(ctx, "音频水印 检测 算法", "auto", 3)
	if err != nil || qa.Language != "zh" || len(qa.Variants) == 0 || qa.Variants[0].Language != "zh" {
		t.Fatalf("AnalyzeQuery unexpected result: %+v err=%v", qa, err)
	}

	// ParseSERP (DuckDuckGo Lite)
	serpHTML := `<a class="result-link" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Frust">Rust Lang</a>`
	recs, err := client.ParseSERP(ctx, "duckduckgo", serpHTML)
	if err != nil || len(recs) != 1 || recs[0].URL != "https://example.org/rust" {
		t.Fatalf("ParseSERP unexpected result: %+v err=%v", recs, err)
	}

	// CanonicalKey strips arXiv version suffix
	ck, err := client.CanonicalKey(ctx, map[string]any{
		"url":                  "https://arxiv.org/abs/2401.12345v3",
		"external_identifiers": map[string]string{"arxiv": "2401.12345v3"},
	})
	if err != nil || ck != "arxiv:2401.12345" {
		t.Fatalf("CanonicalKey = %q err=%v", ck, err)
	}

	// MatchFieldInChunk + ReDoS-safe ValidateJSONSchema
	mf, err := client.MatchFieldInChunk(ctx, "license", map[string]any{"type": "string"}, "License: Apache-2.0\n")
	if err != nil || !mf.Matched || mf.Value != "Apache-2.0" {
		t.Fatalf("MatchFieldInChunk unexpected: %+v err=%v", mf, err)
	}
	start := time.Now()
	val, err := client.ValidateJSONSchema(ctx,
		map[string]any{"type": "object", "properties": map[string]any{"s": map[string]any{"type": "string", "pattern": "^(a+)+$"}}},
		map[string]any{"s": strings.Repeat("a", 40000) + "!"},
	)
	if err != nil || val.Valid || time.Since(start) > 2*time.Second {
		t.Fatalf("ValidateJSONSchema ReDoS check failed: %+v err=%v elapsed=%s", val, err, time.Since(start))
	}
}

func TestConcurrentRecoveryAfterWorkerRetirement(t *testing.T) {
	client, err := NewClient(testCoreBinary(t), 1, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	w := client.pool[0]
	w.mu.Lock()
	var group sync.WaitGroup
	for i := range 16 {
		group.Go(func() {
			host := strings.Repeat("a", i+1) + ".example.org"
			hosts, err := client.ExtractSiteHosts(t.Context(), "site:"+host, "")
			if err != nil || len(hosts) != 1 || hosts[0] != host {
				t.Errorf("expected %s, got %v (%v)", host, hosts, err)
			}
		})
	}
	w.kill()
	w.mu.Unlock()
	group.Wait()
}
