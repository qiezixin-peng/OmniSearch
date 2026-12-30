from omnisearch.domain.enums import AdapterReliability, Channel, SourceCategory, SourceRole
from omnisearch.domain.models import ProviderCapabilities, SourceDefinition
from omnisearch.providers.catalog import build_default_registry
from omnisearch.providers.registry import SourceRegistry


def test_default_pool_contains_required_sources() -> None:
    registry = build_default_registry()
    source_ids = {source.source_id for source in registry.list()}
    assert {
        "keenable",
        "google",
        "duckduckgo",
        "github",
        "arxiv",
        "crossref",
        "openalex",
    } <= source_ids
    assert registry.get("keenable").priority == 0


def test_google_has_chrome_and_ego_adapters() -> None:
    google = build_default_registry().get("google")
    assert {adapter.backend for adapter in google.adapters} == {
        "patchright_chrome+scrapling_chrome+ego_browser+camoufox",
        "ego_browser",
    }


def test_academic_api_selection_prefers_p0_sources() -> None:
    selected = build_default_registry().select(
        {SourceCategory.ACADEMIC}, channels={Channel.API}, limit=3
    )
    assert {source.source_id for source in selected} == {"arxiv", "crossref", "openalex"}


def test_browser_and_api_adapters_publish_distinct_reliability_classes() -> None:
    registry = build_default_registry()
    assert registry.get("google").adapters[0].reliability_class is (
        AdapterReliability.BROWSER_BEST_EFFORT
    )
    assert registry.get("crossref").adapters[0].reliability_class is (AdapterReliability.PUBLIC_API)
    assert registry.get("core").adapters[0].reliability_class is (
        AdapterReliability.CREDENTIALED_API
    )
    assert any(
        adapter.reliability_class is AdapterReliability.SOURCE_CLIENT
        for adapter in registry.get("youtube").adapters
    )


def test_unconfigured_or_paid_only_sources_are_not_auto_selected() -> None:
    registry = build_default_registry()
    enabled = {source.source_id for source in registry.list()}
    assert "semantic_scholar" not in enabled
    assert "x" not in enabled
    assert "reddit" not in enabled
    assert "brave" not in enabled
    assert "xiaohongshu" not in enabled
    assert "xueqiu" not in enabled
    assert "youtube" in enabled
    assert "bilibili" in enabled
    assert "v2ex" in enabled


def test_documentation_sources_registered_and_select_falls_back_to_web() -> None:
    registry = build_default_registry()
    doc_ids = {
        source.source_id
        for source in registry.list(category=SourceCategory.DOCUMENTATION)
    }
    assert {"wikipedia", "mdn"} <= doc_ids

    web_only = SourceRegistry(
        [
            SourceDefinition(
                source_id="google",
                display_name="Google Search",
                category=SourceCategory.WEB,
                role=SourceRole.DISCOVERY,
                adapters=[
                    ProviderCapabilities(
                        source_id="google",
                        adapter_id="google_chrome",
                        category=SourceCategory.WEB,
                        channel=Channel.BROWSER,
                        backend="scrapling_chrome",
                    )
                ],
            )
        ]
    )
    selected = web_only.select({SourceCategory.DOCUMENTATION})
    assert [source.source_id for source in selected] == ["google"]


def test_web_priorities_and_duckduckgo_domain_filter() -> None:
    registry = build_default_registry()
    assert registry.get("google").priority == 0
    assert registry.get("duckduckgo").priority == 1
    assert registry.get("brave").priority == 1
    assert registry.get("rsshub").priority == 2
    assert registry.get("internet_archive").priority == 2
    assert registry.get("youtube").priority == 2
    for source_id in ("arxiv", "crossref", "openalex"):
        assert registry.get(source_id).priority == 0
    assert all(
        adapter.supports_domain_filter for adapter in registry.get("duckduckgo").adapters
    )
    assert len(registry.list(enabled_only=False)) == 29
