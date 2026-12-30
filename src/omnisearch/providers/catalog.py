from omnisearch.domain.enums import AdapterReliability, Channel, SourceCategory, SourceRole
from omnisearch.domain.models import ProviderCapabilities, SourceDefinition
from omnisearch.providers.catalog_extended import extended_sources
from omnisearch.providers.registry import SourceRegistry


def _adapter(
    source_id: str,
    adapter_id: str,
    category: SourceCategory,
    channel: Channel,
    *,
    backend: str,
    capabilities: set[str],
    credentials: bool = False,
    date_filter: bool = False,
    domain_filter: bool = False,
    pagination: bool = True,
    concurrency: int = 2,
    reliability: AdapterReliability | None = None,
) -> ProviderCapabilities:
    return ProviderCapabilities(
        source_id=source_id,
        adapter_id=adapter_id,
        category=category,
        channel=channel,
        supported_languages={"*"},
        search_capabilities=capabilities,
        supports_pagination=pagination,
        supports_date_filter=date_filter,
        supports_domain_filter=domain_filter,
        max_concurrency=concurrency,
        requires_credentials=credentials,
        backend=backend,
        reliability_class=(
            reliability
            or (
                AdapterReliability.BROWSER_BEST_EFFORT
                if channel is Channel.BROWSER
                else (
                    AdapterReliability.CREDENTIALED_API
                    if credentials
                    else AdapterReliability.PUBLIC_API
                )
            )
        ),
    )


def _source(
    source_id: str,
    display_name: str,
    category: SourceCategory,
    role: SourceRole,
    priority: int,
    *adapters: ProviderCapabilities,
    enabled_by_default: bool = True,
) -> SourceDefinition:
    return SourceDefinition(
        source_id=source_id,
        display_name=display_name,
        category=category,
        role=role,
        priority=priority,
        enabled_by_default=enabled_by_default,
        adapters=list(adapters),
    )


def _core_web_sources() -> list[SourceDefinition]:
    web = SourceCategory.WEB
    return [
        _source(
            "keenable",
            "Keenable",
            web,
            SourceRole.DISCOVERY,
            0,
            _adapter(
                "keenable",
                "keenable_api",
                web,
                Channel.API,
                backend="keenable",
                capabilities={"web", "news", "documentation"},
                credentials=False,
                date_filter=True,
                domain_filter=True,
                concurrency=3,
                reliability=AdapterReliability.PUBLIC_API,
            ),
        ),
        _source(
            "brave",
            "Brave Search",
            web,
            SourceRole.DISCOVERY,
            1,
            _adapter(
                "brave",
                "brave_api",
                web,
                Channel.API,
                backend="brave",
                capabilities={"web", "news", "images"},
                credentials=True,
                date_filter=True,
                domain_filter=True,
                concurrency=5,
            ),
            enabled_by_default=False,
        ),
        _source(
            "google",
            "Google Search",
            web,
            SourceRole.DISCOVERY,
            0,
            _adapter(
                "google",
                "google_chrome",
                web,
                Channel.BROWSER,
                backend="patchright_chrome+scrapling_chrome+ego_browser+camoufox",
                capabilities={"web", "news", "images"},
                date_filter=True,
                domain_filter=True,
            ),
            _adapter(
                "google",
                "google_ego",
                web,
                Channel.BROWSER,
                backend="ego_browser",
                capabilities={"web", "news", "images"},
                date_filter=True,
                domain_filter=True,
            ),
        ),
        _source(
            "duckduckgo",
            "DuckDuckGo",
            web,
            SourceRole.DISCOVERY,
            1,
            _adapter(
                "duckduckgo",
                "duckduckgo_chrome",
                web,
                Channel.BROWSER,
                backend="patchright_chrome+scrapling_chrome+camoufox",
                capabilities={"web", "news", "images"},
                date_filter=True,
                domain_filter=True,
            ),
            _adapter(
                "duckduckgo",
                "duckduckgo_ego",
                web,
                Channel.BROWSER,
                backend="ego_browser",
                capabilities={"web", "news", "images"},
                date_filter=True,
                domain_filter=True,
            ),
        ),
    ]


def _core_code_sources() -> list[SourceDefinition]:
    code = SourceCategory.CODE
    return [
        _source(
            "github",
            "GitHub",
            code,
            SourceRole.CODE_HOST,
            0,
            _adapter(
                "github",
                "github_rest",
                code,
                Channel.API,
                backend="github_rest",
                capabilities={"repository", "code", "issue", "commit"},
                credentials=False,
                date_filter=True,
                concurrency=5,
            ),
            _adapter(
                "github",
                "github_ego",
                code,
                Channel.BROWSER,
                backend="ego_browser",
                capabilities={"repository", "code", "issue"},
            ),
        ),
        _source(
            "gitlab",
            "GitLab",
            code,
            SourceRole.CODE_HOST,
            2,
            _adapter(
                "gitlab",
                "gitlab_api",
                code,
                Channel.API,
                backend="gitlab",
                capabilities={"repository", "code", "issue"},
                credentials=False,
                date_filter=True,
            ),
        ),
        _source(
            "huggingface",
            "Hugging Face Hub",
            code,
            SourceRole.CODE_HOST,
            1,
            _adapter(
                "huggingface",
                "huggingface_hub_api",
                code,
                Channel.API,
                backend="huggingface_hub",
                capabilities={"model", "repository", "model_card"},
            ),
        ),
    ]


def _core_academic_sources() -> list[SourceDefinition]:
    academic = SourceCategory.ACADEMIC
    return [
        _source(
            "arxiv",
            "arXiv",
            academic,
            SourceRole.PRIMARY_INDEX,
            0,
            _adapter(
                "arxiv",
                "arxiv_api",
                academic,
                Channel.API,
                backend="arxiv",
                capabilities={"paper", "author", "category"},
                date_filter=True,
                concurrency=3,
            ),
        ),
        _source(
            "crossref",
            "Crossref",
            academic,
            SourceRole.PRIMARY_INDEX,
            0,
            _adapter(
                "crossref",
                "crossref_api",
                academic,
                Channel.API,
                backend="crossref",
                capabilities={"paper", "doi", "author", "reference"},
                date_filter=True,
                concurrency=5,
            ),
        ),
        _source(
            "openalex",
            "OpenAlex",
            academic,
            SourceRole.PRIMARY_INDEX,
            0,
            _adapter(
                "openalex",
                "openalex_api",
                academic,
                Channel.API,
                backend="openalex",
                capabilities={"paper", "author", "institution", "citation"},
                date_filter=True,
                concurrency=5,
            ),
        ),
        _source(
            "semantic_scholar",
            "Semantic Scholar",
            academic,
            SourceRole.PRIMARY_INDEX,
            1,
            _adapter(
                "semantic_scholar",
                "semantic_scholar_api",
                academic,
                Channel.API,
                backend="semantic_scholar",
                capabilities={"paper", "author", "citation", "recommendation"},
                credentials=True,
                date_filter=True,
            ),
            enabled_by_default=False,
        ),
        _source(
            "google_scholar",
            "Google Scholar",
            academic,
            SourceRole.DISCOVERY,
            1,
            _adapter(
                "google_scholar",
                "google_scholar_chrome",
                academic,
                Channel.BROWSER,
                backend="patchright_chrome+scrapling_chrome+ego_browser+camoufox",
                capabilities={"paper", "author", "citation"},
                date_filter=True,
            ),
            _adapter(
                "google_scholar",
                "google_scholar_ego",
                academic,
                Channel.BROWSER,
                backend="ego_browser",
                capabilities={"paper", "author", "citation"},
                date_filter=True,
            ),
        ),
        _source(
            "core",
            "CORE",
            academic,
            SourceRole.PRIMARY_INDEX,
            2,
            _adapter(
                "core",
                "core_api",
                academic,
                Channel.API,
                backend="core",
                capabilities={"paper", "full_text"},
                credentials=True,
                date_filter=True,
            ),
        ),
        _source(
            "europe_pmc",
            "Europe PMC",
            academic,
            SourceRole.PRIMARY_INDEX,
            1,
            _adapter(
                "europe_pmc",
                "europe_pmc_api",
                academic,
                Channel.API,
                backend="europe_pmc",
                capabilities={"paper", "biomedical", "full_text", "citation"},
                date_filter=True,
            ),
        ),
    ]


def default_sources() -> list[SourceDefinition]:
    return [
        *_core_web_sources(),
        *_core_code_sources(),
        *_core_academic_sources(),
        *extended_sources(_adapter, _source),
    ]


def build_default_registry() -> SourceRegistry:
    return SourceRegistry(default_sources())
