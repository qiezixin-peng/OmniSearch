from pathlib import Path

import pytest

from omnisearch.fetchers import (
    ContentFetcher,
    FetchedDocument,
    FetchMode,
    FetchPolicyError,
    FetchRequest,
)
from omnisearch.security import UnsafeUrlError
from omnisearch.services.acquisition import AcquisitionRequest, DocumentAcquisitionService


class FakeFetcher(ContentFetcher):
    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.requests: list[FetchRequest] = []

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        self.requests.append(request)
        if self.error:
            raise self.error
        return self.result


@pytest.mark.asyncio
async def test_falls_back_to_full_chrome_when_http_fetch_fails(
    tmp_path: Path, monkeypatch
) -> None:
    async def allow_url(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", allow_url)
    http = FakeFetcher(error=RuntimeError("blocked"))
    chrome = FakeFetcher(
        result=FetchedDocument(
            url="https://example.com/page",
            final_url="https://example.com/page",
            mode=FetchMode.CHROME_MANAGED,
            status_code=200,
            content_type="text/html",
            markdown="A sufficiently long extracted technical document about audio watermarking. "
            * 3,
            raw_html="<html><title>Paper</title><body><article>"
            + ("Detailed evidence. " * 20)
            + "</article></body></html>",
        )
    )
    ego = FakeFetcher(error=AssertionError("ego should not be reached"))
    service = DocumentAcquisitionService(http, chrome, ego, tmp_path)

    result = await service.fetch(AcquisitionRequest(url="https://example.com/page"))

    assert result.acquisition_mode == "chrome_managed"
    assert chrome.requests[0].solve_cloudflare is True
    assert chrome.requests[0].pierce_shadow is True
    assert http.requests[0].timeout_ms == 12_000
    assert chrome.requests[0].timeout_ms == 15_000
    assert result.metadata["attempts"][0].startswith("http: RuntimeError")


@pytest.mark.asyncio
async def test_parses_pdf_detected_by_content_type_without_suffix(
    tmp_path: Path, monkeypatch
) -> None:
    async def allow_url(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", allow_url)
    monkeypatch.setattr(
        "omnisearch.services.acquisition.extract_pdf",
        lambda content: ("PDF evidence", ["PDF evidence"], {"bytes": len(content)}),
    )
    http = FakeFetcher(
        result=FetchedDocument(
            url="https://example.com/download?id=1",
            final_url="https://example.com/download?id=1",
            mode=FetchMode.HTTP,
            status_code=200,
            content_type="application/pdf",
            markdown="",
            raw_bytes=b"%PDF-1.7 fake",
        )
    )
    service = DocumentAcquisitionService(
        http,
        FakeFetcher(error=AssertionError("browser should not be reached")),
        FakeFetcher(error=AssertionError("ego should not be reached")),
        tmp_path,
    )

    result = await service.fetch(
        AcquisitionRequest(url="https://example.com/download?id=1")
    )

    assert result.acquisition_mode == "pdf_http"
    assert result.pages == ["PDF evidence"]


@pytest.mark.asyncio
async def test_security_policy_failure_never_falls_back_to_browser(
    tmp_path: Path, monkeypatch
) -> None:
    async def allow_initial(_url: str) -> None:
        return None

    monkeypatch.setattr(
        "omnisearch.services.acquisition.validate_public_url", allow_initial
    )
    service = DocumentAcquisitionService(
        FakeFetcher(error=UnsafeUrlError("redirect resolves to private address")),
        FakeFetcher(error=AssertionError("unsafe redirect must not reach Chrome")),
        FakeFetcher(error=AssertionError("unsafe redirect must not reach ego-browser")),
        tmp_path,
    )

    with pytest.raises(UnsafeUrlError, match="private address"):
        await service.fetch(AcquisitionRequest(url="https://example.com/redirect"))


@pytest.mark.asyncio
async def test_respects_robots_txt_when_requested(tmp_path: Path, monkeypatch) -> None:
    async def allow_url(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", allow_url)
    http = FakeFetcher(
        result=FetchedDocument(
            url="https://example.com/robots.txt",
            final_url="https://example.com/robots.txt",
            mode=FetchMode.HTTP,
            status_code=200,
            content_type="text/plain",
            markdown="",
            raw_html="User-agent: OmniSearch\nDisallow: /private",
        )
    )
    service = DocumentAcquisitionService(
        http,
        FakeFetcher(error=AssertionError("robots denial must not reach Chrome")),
        FakeFetcher(error=AssertionError("robots denial must not reach ego-browser")),
        tmp_path,
    )

    with pytest.raises(FetchPolicyError, match="robots.txt disallows"):
        await service.fetch(
            AcquisitionRequest(
                url="https://example.com/private/report",
                respect_robots_txt=True,
            )
        )

    assert [str(request.url) for request in http.requests] == [
        "https://example.com/robots.txt"
    ]


@pytest.mark.asyncio
async def test_wikipedia_api_fast_path_and_fallback(tmp_path: Path, monkeypatch) -> None:
    async def allow_url(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", allow_url)
    wiki_json = (
        '{"query":{"pages":[{"pageid":99,"title":"Audio watermark",'
        '"canonicalurl":"https://en.wikipedia.org/wiki/Audio_watermark",'
        '"categories":[{"title":"Category:Signal processing"}],'
        '"extract":"Audio watermarking embeds imperceptible metadata into audio signals for '
        'provenance tracking and verification across codecs."}]}}'
    )
    http = FakeFetcher(
        result=FetchedDocument(
            url="https://en.wikipedia.org/w/api.php?action=query",
            final_url="https://en.wikipedia.org/w/api.php?action=query",
            mode=FetchMode.HTTP,
            status_code=200,
            content_type="application/json",
            markdown="",
            raw_html=wiki_json,
        )
    )
    service = DocumentAcquisitionService(
        http,
        FakeFetcher(error=AssertionError("browser should not run on wiki API success")),
        FakeFetcher(error=AssertionError("ego should not run on wiki API success")),
        tmp_path,
    )

    doc = await service.fetch(AcquisitionRequest(url="https://en.wikipedia.org/wiki/Audio_watermark"))
    assert doc.acquisition_mode == "wikipedia_api"
    assert "# Audio watermark" in doc.text
    assert str(doc.final_url) == "https://en.wikipedia.org/wiki/Audio_watermark"


@pytest.mark.asyncio
async def test_acquires_office_docx_document(tmp_path: Path, monkeypatch) -> None:
    import zipfile
    from io import BytesIO

    async def allow_url(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", allow_url)
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Quarterly benchmark verification report.</w:t></w:r></w:p>"
            "</w:body></w:document>",
        )
    http = FakeFetcher(
        result=FetchedDocument(
            url="https://example.com/report.docx",
            final_url="https://example.com/report.docx",
            mode=FetchMode.HTTP,
            status_code=200,
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            markdown="",
            raw_bytes=buf.getvalue(),
        )
    )
    service = DocumentAcquisitionService(
        http,
        FakeFetcher(error=AssertionError("browser must not run")),
        FakeFetcher(error=AssertionError("ego must not run")),
        tmp_path,
    )
    doc = await service.fetch(AcquisitionRequest(url="https://example.com/report.docx"))
    assert doc.acquisition_mode == "office_docx_http"
    assert "Quarterly benchmark verification report." in doc.text


@pytest.mark.asyncio
async def test_tier5_firecrawl_fallback_runs_only_when_configured_and_local_fails(
    tmp_path: Path, monkeypatch
) -> None:
    async def allow_url(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", allow_url)

    class ConfigurableFakeFetcher(FakeFetcher):
        def __init__(self, *, configured: bool, **kwargs) -> None:
            super().__init__(**kwargs)
            self.is_configured = configured

    unconfigured = ConfigurableFakeFetcher(
        configured=False,
        error=AssertionError("unconfigured firecrawl must not be called"),
    )
    failing_service = DocumentAcquisitionService(
        FakeFetcher(error=RuntimeError("http blocked")),
        FakeFetcher(error=RuntimeError("chrome blocked")),
        FakeFetcher(error=RuntimeError("ego blocked")),
        tmp_path,
        firecrawl_fetcher=unconfigured,
    )
    with pytest.raises(Exception, match="all acquisition modes failed"):
        await failing_service.fetch(AcquisitionRequest(url="https://example.com/hard"))

    configured = ConfigurableFakeFetcher(
        configured=True,
        result=FetchedDocument(
            url="https://example.com/hard",
            final_url="https://example.com/hard",
            mode=FetchMode.FIRECRAWL,
            status_code=200,
            content_type="text/markdown",
            markdown=(
                "# Clean Firecrawl Result\n\n"
                + ("Detailed clean markdown extracted by Tier-5 fallback. " * 4)
            ),
            metadata={"title": "Clean Title", "links": ["https://example.com/next"]},
        ),
    )
    recovered_service = DocumentAcquisitionService(
        FakeFetcher(error=RuntimeError("http blocked")),
        FakeFetcher(error=RuntimeError("chrome blocked")),
        FakeFetcher(error=RuntimeError("ego blocked")),
        tmp_path,
        firecrawl_fetcher=configured,
    )
    doc = await recovered_service.fetch(AcquisitionRequest(url="https://example.com/hard"))
    assert doc.acquisition_mode == "firecrawl"
    assert "Clean Firecrawl Result" in doc.text
    assert doc.metadata["links"] == ["https://example.com/next"]
    assert len(doc.metadata["attempts"]) == 3


@pytest.mark.asyncio
async def test_ooxml_xxe_and_zip_bomb_raise_policy_error_without_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    import zipfile
    from io import BytesIO

    import httpx

    from omnisearch.fetchers import FirecrawlFetcher, SafeHttpFetcher

    async def allow_url(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", allow_url)

    def _zip(entries: dict[str, str]) -> bytes:
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for k, v in entries.items():
                zf.writestr(k, v)
        return buf.getvalue()

    xxe_bytes = _zip(
        {
            "word/document.xml": (
                '<?xml version="1.0"?>'
                '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                "<w:document><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>"
            )
        }
    )
    bomb_entries = {f"word/f{i}.txt": "x" for i in range(505)}
    bomb_entries["word/document.xml"] = "<w:document/>"
    bomb_bytes = _zip(bomb_entries)
    plain_zip_bytes = _zip({f"file_{i}.txt": "x" for i in range(505)})

    browser_guard = FakeFetcher(error=AssertionError("browser must never run"))
    ego_guard = FakeFetcher(error=AssertionError("ego must never run"))
    firecrawl_guard = FirecrawlFetcher(base_url="http://127.0.0.1:3002")

    for payload in (xxe_bytes, bomb_bytes):
        http = FakeFetcher(
            result=FetchedDocument(
                url="https://example.com/payload",
                final_url="https://example.com/payload",
                mode=FetchMode.HTTP,
                status_code=200,
                content_type="application/zip",
                markdown="",
                raw_bytes=payload,
            )
        )
        service = DocumentAcquisitionService(
            http,
            browser_guard,
            ego_guard,
            tmp_path,
            firecrawl_fetcher=firecrawl_guard,
        )
        with pytest.raises(FetchPolicyError, match="blocked unsafe OOXML"):
            await service.fetch(AcquisitionRequest(url="https://example.com/payload"))

    def zip_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/zip"},
            content=plain_zip_bytes,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(zip_handler)) as client:
        monkeypatch.setattr("omnisearch.fetchers.http.validate_public_url", allow_url)
        fetched = await SafeHttpFetcher(client=client).fetch(
            FetchRequest(url="https://example.com/archive.zip", mode=FetchMode.HTTP)
        )
        assert fetched.raw_bytes is None


@pytest.mark.asyncio
async def test_origin_profile_sharing_link_cap_and_garbage_rejection(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", lambda _u: _noop())

    class SequenceFetcher(FakeFetcher):
        def __init__(self, responses: list[FetchedDocument]) -> None:
            super().__init__()
            self._responses = list(responses)

        async def fetch(self, request: FetchRequest) -> FetchedDocument:
            self.requests.append(request)
            return self._responses.pop(0)

    many_links = "".join(f'<a href="https://docs.example.com/p-{i}">L{i}</a>' for i in range(130))
    good_html = (
        "<html><head><title>Real Docs</title></head><body><article>"
        + ("Substantive technical specification paragraph. " * 12)
        + many_links
        + "</article></body></html>"
    )
    chrome = SequenceFetcher(
        [
            FetchedDocument(
                url="https://docs.example.com/a", final_url="https://docs.example.com/a",
                mode=FetchMode.CHROME_MANAGED, status_code=200, content_type="text/html",
                markdown="", raw_html=good_html,
            ),
            FetchedDocument(
                url="https://docs.example.com/b?x=2", final_url="https://docs.example.com/b?x=2",
                mode=FetchMode.CHROME_MANAGED, status_code=200, content_type="text/html",
                markdown="", raw_html=good_html,
            ),
        ]
    )
    service = DocumentAcquisitionService(
        FakeFetcher(error=RuntimeError("http blocked")), chrome,
        FakeFetcher(error=AssertionError("ego should not be reached")), tmp_path,
    )
    doc_a = await service.fetch(AcquisitionRequest(url="https://DOCS.Example.com/a"))
    doc_b = await service.fetch(AcquisitionRequest(url="https://docs.example.com/b?x=2"))
    assert chrome.requests[0].chrome_user_data_dir == chrome.requests[1].chrome_user_data_dir
    assert len(doc_a.metadata["links"]) == 100 and len(doc_b.metadata["links"]) == 100

    for bad_url, bad_html in (
        (
            "https://example.com/cf",
            "<html><title>Just a moment...</title>"
            "<body><div class='cf-turnstile'>Checking your browser</div></body></html>",
        ),
        (
            "https://accounts.google.com/v3/signin/identifier",
            "<html><title>Sign in</title><body><p>Sign in to continue</p></body></html>",
        ),
        (
            "https://example.com/docs/",
            "<html><body><div id='app'>Loading...</div>"
            "<script>window.$docsify={name:'docs'};</script></body></html>",
        ),
    ):
        bad_service = DocumentAcquisitionService(
            FakeFetcher(result=FetchedDocument(
                url=bad_url, final_url=bad_url, mode=FetchMode.HTTP, status_code=200,
                content_type="text/html", markdown="", raw_html=bad_html,
            )),
            FakeFetcher(error=RuntimeError("chrome failed")),
            FakeFetcher(error=RuntimeError("ego failed")),
            tmp_path,
        )
        with pytest.raises(Exception, match="anti-bot challenge, login wall, or unrendered shell"):
            await bad_service.fetch(AcquisitionRequest(url=bad_url))


@pytest.mark.asyncio
async def test_404_and_410_short_circuit_without_browser_or_ego_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    from omnisearch.services.acquisition import AcquisitionError

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", lambda _u: _noop())
    for status in (404, 410):
        chrome_guard = FakeFetcher(error=AssertionError("chrome must not run on missing page"))
        ego_guard = FakeFetcher(error=AssertionError("ego must not run on missing page"))
        http = FakeFetcher(
            result=FetchedDocument(
                url="https://example.com/missing",
                final_url="https://example.com/missing",
                mode=FetchMode.HTTP,
                status_code=status,
                content_type="text/html",
                markdown="",
                raw_html="<html><body>Not Found</body></html>",
            )
        )
        service = DocumentAcquisitionService(http, chrome_guard, ego_guard, tmp_path)
        with pytest.raises(AcquisitionError, match=f"HTTP status {status}"):
            await service.fetch(AcquisitionRequest(url="https://example.com/missing"))
        assert len(http.requests) == 1
        assert chrome_guard.requests == []
        assert ego_guard.requests == []


@pytest.mark.asyncio
async def test_ego_fallback_disabled_skips_ego_after_http_and_chrome_fail(
    tmp_path: Path, monkeypatch
) -> None:
    from omnisearch.services.acquisition import AcquisitionError

    monkeypatch.setattr("omnisearch.services.acquisition.validate_public_url", lambda _u: _noop())
    ego_guard = FakeFetcher(error=AssertionError("ego must not run when disabled"))
    service = DocumentAcquisitionService(
        FakeFetcher(
            result=FetchedDocument(
                url="https://example.com/forbidden",
                final_url="https://example.com/forbidden",
                mode=FetchMode.HTTP,
                status_code=403,
                content_type="text/html",
                markdown="",
                raw_html="<html><body>Forbidden</body></html>",
            )
        ),
        FakeFetcher(error=RuntimeError("chrome failed")),
        ego_guard,
        tmp_path,
        ego_fallback_enabled=False,
    )
    with pytest.raises(AcquisitionError, match="http: AcquisitionError: HTTP status 403"):
        await service.fetch(AcquisitionRequest(url="https://example.com/forbidden"))
    assert ego_guard.requests == []


async def _noop() -> None:
    return None
