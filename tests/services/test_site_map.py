import pytest

from omnisearch.fetchers import ContentFetcher, FetchedDocument, FetchMode, FetchRequest
from omnisearch.security import UnsafeUrlError
from omnisearch.services.site_map import SiteMapper, SiteMapRequest


class FakeHttpMapFetcher(ContentFetcher):
    def __init__(self, responses: dict[str, FetchedDocument]) -> None:
        self.responses = responses
        self.requested: list[str] = []

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        url = str(request.url)
        self.requested.append(url)
        if url in self.responses:
            return self.responses[url]
        return FetchedDocument(
            url=url,
            final_url=url,
            mode=FetchMode.HTTP,
            status_code=404,
            content_type="text/plain",
            markdown="",
            raw_html=None,
        )


@pytest.mark.asyncio
async def test_site_mapper_discovers_nested_sitemaps_links_and_ranks_by_search(monkeypatch) -> None:
    async def allow_url(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.site_map.validate_public_url", allow_url)
    fetcher = FakeHttpMapFetcher(
        {
            "https://docs.example.com/robots.txt": FetchedDocument(
                url="https://docs.example.com/robots.txt",
                final_url="https://docs.example.com/robots.txt",
                mode=FetchMode.HTTP,
                status_code=200,
                content_type="text/plain",
                markdown="",
                raw_html=(
                    "User-agent: *\n"
                    "Disallow: /private/\n"
                    "Sitemap: https://docs.example.com/sitemap-index.xml\n"
                ),
            ),
            "https://docs.example.com/sitemap-index.xml": FetchedDocument(
                url="https://docs.example.com/sitemap-index.xml",
                final_url="https://docs.example.com/sitemap-index.xml",
                mode=FetchMode.HTTP,
                status_code=200,
                content_type="application/xml",
                markdown="",
                raw_html=(
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    "<sitemap><loc>https://docs.example.com/sitemap-guides.xml</loc></sitemap>"
                    "</sitemapindex>"
                ),
            ),
            "https://docs.example.com/sitemap-guides.xml": FetchedDocument(
                url="https://docs.example.com/sitemap-guides.xml",
                final_url="https://docs.example.com/sitemap-guides.xml",
                mode=FetchMode.HTTP,
                status_code=200,
                content_type="application/xml",
                markdown="",
                raw_html=(
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    "<url><loc>https://docs.example.com/changelog</loc><lastmod>2026-11-01</lastmod></url>"
                    "<url><loc>https://docs.example.com/pricing?utm_source=test</loc></url>"
                    "<url><loc>https://docs.example.com/private/secret</loc></url>"
                    "<url><loc>https://sub.docs.example.com/extra</loc></url>"
                    "</urlset>"
                ),
            ),
            "https://docs.example.com/": FetchedDocument(
                url="https://docs.example.com/",
                final_url="https://docs.example.com/",
                mode=FetchMode.HTTP,
                status_code=200,
                content_type="text/html",
                markdown="",
                raw_html=(
                    '<html><body><a href="/pricing-faq">Pricing FAQ</a>'
                    '<a href="https://external.invalid/out">Out</a></body></html>'
                ),
            ),
        }
    )

    report = await SiteMapper(fetcher).map(
        SiteMapRequest(
            seed_url="https://docs.example.com",
            search="pricing",
            include_subdomains=False,
        )
    )

    urls = [str(item.url) for item in report.urls]
    assert report.skipped_by_robots == 1
    assert "https://docs.example.com/private/secret" not in urls
    assert "https://sub.docs.example.com/extra" not in urls
    assert "https://external.invalid/out" not in urls
    assert urls[0] == "https://docs.example.com/pricing"
    assert report.urls[0].relevance_score > 0
    assert "https://docs.example.com/pricing-faq" in urls
    assert len(report.sitemaps_checked) == 2


@pytest.mark.asyncio
async def test_site_mapper_blocks_unsafe_seed_and_supports_subdomains(monkeypatch) -> None:
    async def check_url(url: str) -> None:
        if "127.0.0.1" in url:
            raise UnsafeUrlError("private address")

    monkeypatch.setattr("omnisearch.services.site_map.validate_public_url", check_url)
    mapper = SiteMapper(FakeHttpMapFetcher({}))
    with pytest.raises(UnsafeUrlError):
        await mapper.map(SiteMapRequest(seed_url="http://127.0.0.1:8000"))

    sub_fetcher = FakeHttpMapFetcher(
        {
            "https://example.com/sitemap.xml": FetchedDocument(
                url="https://example.com/sitemap.xml",
                final_url="https://example.com/sitemap.xml",
                mode=FetchMode.HTTP,
                status_code=200,
                content_type="application/xml",
                markdown="",
                raw_html=(
                    "<urlset><url><loc>https://api.example.com/v2</loc></url></urlset>"
                ),
            )
        }
    )
    report = await SiteMapper(sub_fetcher).map(
        SiteMapRequest(
            seed_url="https://example.com",
            include_subdomains=True,
            use_page_links=False,
        )
    )
    assert "https://api.example.com/v2" in [str(item.url) for item in report.urls]


@pytest.mark.asyncio
async def test_site_mapper_falls_back_to_firecrawl_when_local_empty(monkeypatch) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.site_map.validate_public_url", allow)

    class FakeFirecrawlMap:
        is_configured = True

        async def map_urls(self, url: str, **_kwargs) -> list[str]:
            return [f"{url.rstrip('/')}/docs", f"{url.rstrip('/')}/pricing"]

    report = await SiteMapper(
        FakeHttpMapFetcher({}),
        firecrawl_fetcher=FakeFirecrawlMap(),
    ).map(SiteMapRequest(seed_url="https://example.com", search="pricing"))
    sources = {str(item.url): item.source for item in report.urls}
    assert sources["https://example.com/pricing"] == "firecrawl"
    assert sources["https://example.com/docs"] == "firecrawl"


@pytest.mark.asyncio
async def test_site_mapper_handles_bad_ports_and_ipv6_brackets(monkeypatch) -> None:
    from omnisearch.services.site_map import _canonicalize_url

    assert _canonicalize_url("https://example.com:bad/path") is None
    assert _canonicalize_url("https://example.com:99999/path") is None
    assert _canonicalize_url("http://[invalid") is None
    assert _canonicalize_url("http://[::1/foo") is None
    assert SiteMapper._host_allowed("http://[invalid", "example.com", False) is False
    assert _canonicalize_url("http://[2001:db8::1]:8080/docs?utm_medium=test") == (
        "http://[2001:db8::1]:8080/docs"
    )

    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.site_map.validate_public_url", allow)
    fetcher = FakeHttpMapFetcher(
        {
            "https://example.com/": FetchedDocument(
                url="https://example.com/",
                final_url="https://example.com/",
                mode=FetchMode.HTTP,
                status_code=200,
                content_type="text/html",
                markdown="",
                raw_html='<a href="https://example.com:99999/bad">bad</a><a href="/good">good</a>',
            )
        }
    )
    report = await SiteMapper(fetcher).map(
        SiteMapRequest(seed_url="https://example.com", use_sitemap=False)
    )
    assert "https://example.com/good" in [str(item.url) for item in report.urls]
