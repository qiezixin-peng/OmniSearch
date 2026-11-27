from urllib.parse import parse_qs, quote_plus, urlparse

from lxml import html

from omnisearch.domain.enums import SourceCategory
from omnisearch.domain.models import SearchRequest
from omnisearch.fetchers import ContentFetcher, FetchMode
from omnisearch.providers.browser.base import BrowserSearchAdapter


class RedditBrowserAdapter(BrowserSearchAdapter):
    source_id = "reddit"
    adapter_id = "reddit_browser"
    category = SourceCategory.COMMUNITY
    result_type = "post"
    search_capabilities = {"post", "comment", "community"}
    preferred_backends = (
        "scrapling_chrome",
        "patchright_chrome",
        "ego_browser",
        "camoufox",
    )
    max_attempts = 4
    attempt_timeout_ms = 12_000
    wait_after_load_ms = 600
    wait_selector = 'a[data-testid="post-title-text"], a[href*="/comments/"]'
    disable_resources = True
    solve_cloudflare = False
    managed_browser_proxy_ref = "omnisearch://sticky-proxy"

    def _search_urls(self, request: SearchRequest) -> list[str]:
        query = quote_plus(request.query)
        indexed = quote_plus(request.query + " site:reddit.com/comments")
        return [
            f"https://www.google.com/search?q={indexed}&num=20",
            f"https://html.duckduckgo.com/html/?q={indexed}",
            f"https://www.reddit.com/search/?q={query}&sort=relevance",
        ]

    def _attempts(self, request: SearchRequest) -> list[tuple[str, ContentFetcher, FetchMode]]:
        direct_url = self._search_urls(request)[2]
        attempts: list[tuple[str, ContentFetcher, FetchMode]] = [
            (direct_url, self.ego_fetcher, FetchMode.EGO_BROWSER)
        ]
        scrapling = next(
            (
                fetcher
                for fetcher in self.browser_fetchers
                if getattr(fetcher, "backend_name", "") == "scrapling_chrome"
            ),
            None,
        )
        if scrapling is not None:
            attempts.append((self._search_urls(request)[1], scrapling, FetchMode.HTTP))
        attempts.extend(
            attempt for attempt in super()._attempts(request) if attempt not in attempts
        )
        return attempts[: self.max_attempts]

    def _search_url(self, request: SearchRequest) -> str:
        return self._search_urls(request)[0]

    def _parse(self, source: str) -> list[dict[str, str]]:
        tree = html.fromstring(source)
        records: list[dict[str, str]] = []
        for anchor in tree.cssselect('a[href*="/comments/"], a.result__a'):
            href = anchor.get("href", "")
            if "uddg=" in href:
                href = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            if href.startswith("/"):
                href = "https://www.reddit.com" + href
            parsed = urlparse(href)
            if "reddit.com" not in parsed.netloc or "/comments/" not in parsed.path:
                continue
            title = " ".join(anchor.itertext()).strip()
            if not title:
                continue
            records.append({"title": title, "url": href, "snippet": ""})
        return records


class YouTubeBrowserAdapter(BrowserSearchAdapter):
    source_id = "youtube"
    adapter_id = "youtube_browser"
    result_type = "video"
    search_capabilities = {"video", "channel", "first_party_statement"}
    wait_after_load_ms = 800
    wait_selector = 'a#video-title[href*="watch?v="], a[href*="/watch?v="], a h3'
    disable_resources = True
    solve_cloudflare = False
    managed_browser_proxy_ref = "omnisearch://sticky-proxy"

    def _search_url(self, request: SearchRequest) -> str:
        return f"https://www.youtube.com/results?search_query={quote_plus(request.query)}"

    def _attempts(self, request: SearchRequest) -> list[tuple[str, ContentFetcher, FetchMode]]:
        direct_url = self._search_url(request)
        google_url = (
            "https://www.google.com/search?q="
            f"{quote_plus(request.query + ' site:youtube.com/watch')}&num=20"
        )
        duckduckgo_url = (
            "https://duckduckgo.com/?q="
            f"{quote_plus(request.query + ' site:youtube.com/watch')}&ia=web"
        )
        return [
            (url, fetcher, FetchMode.CHROME_MANAGED)
            for url in (direct_url, google_url, duckduckgo_url)
            for fetcher in self.browser_fetchers
        ]

    def _parse(self, source: str) -> list[dict[str, str]]:
        tree = html.fromstring(source)
        records: list[dict[str, str]] = []
        anchors = tree.cssselect('a#video-title[href*="watch?v="], a[href*="/watch?v="]')
        anchors.extend(tree.xpath("//a[.//h3]"))
        for anchor in anchors:
            href = anchor.get("href", "")
            if href.startswith("/url?"):
                href = parse_qs(urlparse(href).query).get("q", [""])[0]
            if "uddg=" in href:
                href = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            if href.startswith("/"):
                href = "https://www.youtube.com" + href
            parsed = urlparse(href)
            if "youtube.com" not in parsed.netloc or "/watch" not in parsed.path:
                continue
            title = (anchor.get("title") or " ".join(anchor.itertext())).strip()
            if title and "watch?v=" in href:
                video_id = parse_qs(parsed.query).get("v", [""])[0]
                records.append(
                    {
                        "title": title,
                        "url": href,
                        "snippet": "",
                        "external_id_name": "youtube_video_id",
                        "external_id": video_id,
                    }
                )
        return records


class XBrowserAdapter(BrowserSearchAdapter):
    source_id = "x"
    adapter_id = "x_browser"
    category = SourceCategory.COMMUNITY
    result_type = "social_post"
    search_capabilities = {"post", "author", "conversation", "recent"}
    wait_after_load_ms = 600
    disable_resources = True
    solve_cloudflare = False
    managed_browser_proxy_ref = "omnisearch://sticky-proxy"

    def _search_url(self, request: SearchRequest) -> str:
        return f"https://x.com/search?q={quote_plus(request.query)}&src=typed_query&f=live"

    def _search_urls(self, request: SearchRequest) -> list[str]:
        return [
            self._search_url(request),
            f"https://duckduckgo.com/?q={quote_plus(request.query + ' site:x.com')}&ia=web",
            "https://www.google.com/search?q="
            f"{quote_plus(request.query + ' site:x.com/status')}&num=20",
        ]

    def _attempts(self, request: SearchRequest) -> list[tuple[str, ContentFetcher, FetchMode]]:
        direct_url, indexed_url, google_url = self._search_urls(request)
        return [
            *(
                (url, fetcher, FetchMode.CHROME_MANAGED)
                for url in (indexed_url, google_url)
                for fetcher in self.browser_fetchers
            ),
            (direct_url, self.ego_fetcher, FetchMode.EGO_BROWSER),
            (indexed_url, self.ego_fetcher, FetchMode.EGO_BROWSER),
            (google_url, self.ego_fetcher, FetchMode.EGO_BROWSER),
        ]

    def _parse(self, source: str) -> list[dict[str, str]]:
        tree = html.fromstring(source)
        records: list[dict[str, str]] = []
        for article in tree.cssselect('article[data-testid="tweet"]'):
            status_links = article.cssselect('a[href*="/status/"]')
            if not status_links:
                continue
            href = status_links[0].get("href", "")
            text_nodes = article.cssselect('[data-testid="tweetText"]')
            text = " ".join(text_nodes[0].itertext()).strip() if text_nodes else ""
            username = href.split("/", 2)[1] if href.startswith("/") else "x"
            if href.startswith("/"):
                href = "https://x.com" + href
            if href.startswith("https://x.com/"):
                records.append(
                    {
                        "title": f"@{username}: {text[:140] or 'X post'}",
                        "url": href,
                        "snippet": text,
                        "external_id_name": "x_post_id",
                        "external_id": href.rsplit("/", 1)[-1],
                    }
                )
        if records:
            return records
        for anchor in tree.xpath("//a[.//h3]"):
            href = anchor.get("href", "")
            if href.startswith("/url?"):
                href = parse_qs(urlparse(href).query).get("q", [""])[0]
            if "uddg=" in href:
                href = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            parsed = urlparse(href)
            if parsed.netloc.removeprefix("www.") not in {"x.com", "twitter.com"}:
                continue
            if "/status/" not in parsed.path:
                continue
            title = " ".join(anchor.xpath(".//h3//text()")).strip()
            records.append(
                {
                    "title": title or "X post",
                    "url": href,
                    "snippet": "",
                    "external_id_name": "x_post_id",
                    "external_id": parsed.path.rsplit("/", 1)[-1],
                }
            )
        return records
