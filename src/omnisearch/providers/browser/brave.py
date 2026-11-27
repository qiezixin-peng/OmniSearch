from urllib.parse import quote_plus, urlparse

from lxml import html

from omnisearch.domain.models import SearchRequest
from omnisearch.providers.browser.base import BrowserSearchAdapter


class BraveBrowserAdapter(BrowserSearchAdapter):
    source_id = "brave"
    adapter_id = "brave_browser"
    preferred_backends = (
        "scrapling_chrome",
        "ego_browser",
        "patchright_chrome",
        "camoufox",
    )
    max_attempts = 3
    attempt_timeout_ms = 12_000
    wait_after_load_ms = 500
    wait_selector = (
        '[data-type="web"] a[href], .snippet a[href], a[data-testid="result-title-a"]'
    )
    disable_resources = True
    solve_cloudflare = False
    managed_browser_proxy_ref = "omnisearch://sticky-proxy"

    def _search_url(self, request: SearchRequest) -> str:
        query = request.query + (f" site:{request.domain}" if request.domain else "")
        language = (request.language or "en").split("-", 1)[0]
        return f"https://search.brave.com/search?q={quote_plus(query)}&source=web&lang={language}"

    def _parse(self, source: str) -> list[dict[str, str]]:
        tree = html.fromstring(source)
        records: list[dict[str, str]] = []
        selectors = (
            '[data-type="web"] a[href]',
            ".snippet a[href]",
            ".result a[href]",
            'a[data-testid="result-title-a"]',
        )
        anchors = []
        for selector in selectors:
            anchors.extend(tree.cssselect(selector))
        for anchor in anchors:
            href = anchor.get("href", "")
            parsed = urlparse(href)
            if parsed.scheme not in {"http", "https"} or parsed.netloc.endswith("brave.com"):
                continue
            title_nodes = anchor.cssselect("h2, h3, .title")
            title = " ".join((title_nodes[0] if title_nodes else anchor).itertext()).strip()
            if not title:
                continue
            container = anchor
            for _ in range(4):
                if container is None:
                    break
                if "snippet" in (container.get("class") or ""):
                    break
                container = container.getparent()
            snippet = ""
            if container is not None:
                nodes = container.cssselect('.description, [class*="snippet-description"]')
                if nodes:
                    snippet = " ".join(nodes[0].itertext()).strip()
            records.append({"title": title, "url": href, "snippet": snippet})
        return records
