import pytest

from omnisearch.extractors.html import extract_html


def test_auto_strategy_prefers_docs_markdown_and_preserves_code_fences() -> None:
    html = """
    <html>
      <head><title>SDK Reference</title></head>
      <body>
        <header>Top Banner Navigation</header>
        <nav>Sidebar Links</nav>
        <main>
          <h1>Quickstart Guide</h1>
          <p>Install and run the Python client to index documents safely.</p>
          <h2>Python Example</h2>
          <pre><code class="language-python">from omnisearch import Client
client = Client()</code></pre>
          <h2>CLI Example</h2>
          <pre data-lang="bash"><code>omnisearch search "audio watermark"</code></pre>
          <table>
            <thead><tr><th>Flag</th><th>Default</th></tr></thead>
            <tbody><tr><td>limit</td><td>10</td></tr></tbody>
          </table>
        </main>
        <footer>Copyright Footer</footer>
      </body>
    </html>
    """
    text, metadata = extract_html(html)

    assert metadata["title"] == "SDK Reference"
    assert metadata["extraction_strategy"] == "docs_markdown"
    assert metadata["code_blocks_count"] == 2
    assert metadata["headings_count"] == 3
    assert metadata["tables_count"] == 1
    assert "```python" in text
    assert "```bash" in text
    assert "Sidebar Links" not in text
    assert "Copyright Footer" not in text
    assert "Top Banner Navigation" not in text


def test_explicit_strategies_and_invalid_strategy_error(monkeypatch) -> None:
    html = """
    <html>
      <head><title>Notes</title></head>
      <body>
        <article>
          <h1>Overview</h1>
          <p>Primary paragraph explaining reproducible verification and evidence grading.</p>
        </article>
      </body>
    </html>
    """
    text_docs, meta_docs = extract_html(html, strategy="docs")
    assert meta_docs["extraction_strategy"] == "docs_markdown"
    assert "# Overview" in text_docs

    monkeypatch.setattr("omnisearch.extractors.html.trafilatura.extract", lambda *a, **kw: "")
    text_fallback, meta_fallback = extract_html(html, strategy="article")
    assert meta_fallback["extraction_strategy"] == "docs_markdown"
    assert "reproducible verification" in text_fallback

    with pytest.raises(ValueError, match="unsupported html extraction strategy"):
        extract_html(html, strategy="unknown")


def test_auto_switches_to_docs_markdown_when_trafilatura_drops_content(monkeypatch) -> None:
    html = """
    <html><body><main>
      <h1>Architecture</h1>
      <p>Detailed specification describing multi-source research orchestration,
      evidence scoring, and durable checkpoints across rounds.</p>
    </main></body></html>
    """
    monkeypatch.setattr(
        "omnisearch.extractors.html.trafilatura.extract",
        lambda *a, **kw: "Short summary.",
    )
    text, metadata = extract_html(html)
    assert metadata["extraction_strategy"] == "docs_markdown"
    assert "durable checkpoints" in text
