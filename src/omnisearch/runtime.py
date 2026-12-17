import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omnisearch.config import Settings, get_settings
from omnisearch.core.planning import SearchPlanner
from omnisearch.core.research import ResearchCoordinator
from omnisearch.fetchers import (
    CamoufoxFetcher,
    EgoBrowserFetcher,
    FirecrawlFetcher,
    PatchrightFetcher,
    SafeHttpFetcher,
    ScraplingFetcher,
)
from omnisearch.models import OpenAICompatibleModelGateway
from omnisearch.network import StickyProxyManager
from omnisearch.observability import configure_observability
from omnisearch.providers.api import (
    ArxivAdapter,
    BlueskyAdapter,
    BraveSearchAdapter,
    CoreAdapter,
    CrossrefAdapter,
    EuropePmcAdapter,
    GitHubSearchAdapter,
    GitLabAdapter,
    HackerNewsAdapter,
    HuggingFaceAdapter,
    InternetArchiveAdapter,
    MdnDocsAdapter,
    OpenAlexAdapter,
    PrawRedditAdapter,
    RssHubAdapter,
    SemanticScholarAdapter,
    StackExchangeAdapter,
    WikipediaAdapter,
    XSearchAdapter,
    YouTubeAdapter,
    YtDlpYouTubeAdapter,
)
from omnisearch.providers.browser import (
    BraveBrowserAdapter,
    DuckDuckGoBrowserAdapter,
    GoogleBrowserAdapter,
    GooglePatentsBrowserAdapter,
    GoogleScholarBrowserAdapter,
    RedditBrowserAdapter,
    XBrowserAdapter,
    YouTubeBrowserAdapter,
)
from omnisearch.providers.catalog import build_default_registry
from omnisearch.providers.registry import SourceRegistry
from omnisearch.security.url_validation import doh_cache_stats
from omnisearch.services.acquisition import DocumentAcquisitionService
from omnisearch.services.crawl import SiteCrawler
from omnisearch.services.interact import PageInteractionService
from omnisearch.services.research import ResearchExecutionService
from omnisearch.services.search import MultiSourceSearchService
from omnisearch.services.site_map import SiteMapper
from omnisearch.services.structured_extract import StructuredExtractionService
from omnisearch.storage.database import Database
from omnisearch.storage.documents import DocumentRepository
from omnisearch.storage.maintenance import RuntimeMaintenanceService
from omnisearch.storage.objects import LocalObjectStore, S3ObjectStore
from omnisearch.storage.repository import SqlResearchRepository
from omnisearch.storage.telemetry import ProviderTelemetryRepository
from omnisearch.workers.queue import JobQueue


@dataclass
class OmniRuntime:
    database: Database
    repository: SqlResearchRepository
    documents: DocumentRepository
    coordinator: ResearchCoordinator
    sources: SourceRegistry
    search: MultiSourceSearchService
    acquisition: DocumentAcquisitionService
    crawler: SiteCrawler
    site_mapper: SiteMapper
    structured_extractor: StructuredExtractionService
    interactor: PageInteractionService
    research: ResearchExecutionService
    jobs: JobQueue
    provider_telemetry: ProviderTelemetryRepository
    maintenance: RuntimeMaintenanceService
    _sticky_proxy: StickyProxyManager | None = field(default=None, repr=False)
    _patchright: PatchrightFetcher | None = field(default=None, repr=False)
    _scrapling: ScraplingFetcher | None = field(default=None, repr=False)
    _firecrawl: FirecrawlFetcher | None = field(default=None, repr=False)
    _chrome_user_data_dir: Path | None = field(default=None, repr=False)
    _closers: tuple[Any, ...] = field(default=(), repr=False)

    def active_chrome_profile_dirs(self) -> set[Path]:
        active: set[Path] = set()
        if self._patchright is not None:
            active.update(self._patchright.active_profile_dirs())
        if self._scrapling is not None:
            active.update(self._scrapling.active_profile_dirs())
        active.update(self.interactor.active_profile_dirs())
        return active

    def runtime_diagnostics(self) -> dict[str, Any]:
        profile_count = 0
        if self._chrome_user_data_dir is not None and self._chrome_user_data_dir.is_dir():
            for source_dir in self._chrome_user_data_dir.iterdir():
                if not source_dir.is_dir():
                    continue
                profile_count += sum(
                    1 for entry in source_dir.iterdir() if entry.is_dir()
                )
        return {
            "browser_pools": {
                "scrapling": self._scrapling.pool_stats() if self._scrapling else {},
                "patchright": self._patchright.pool_stats() if self._patchright else {},
            },
            "sticky_proxy": self._sticky_proxy.diagnostics() if self._sticky_proxy else {},
            "doh_cache": doh_cache_stats(),
            "firecrawl": {
                "configured": self._firecrawl.is_configured if self._firecrawl else False,
                "target": self._firecrawl.target_kind if self._firecrawl else None,
            },
            "chrome_profiles": {
                "root": str(self._chrome_user_data_dir) if self._chrome_user_data_dir else None,
                "profile_dirs": profile_count,
            },
        }

    def close(self) -> None:
        self.database.engine.dispose()

    async def aclose(self) -> None:
        await self.search.aclose()
        closers = [
            closer()
            for resource in self._closers
            if callable(closer := getattr(resource, "aclose", None))
        ]
        if closers:
            await asyncio.gather(*closers, return_exceptions=True)
        self.close()


def build_runtime(settings: Settings | None = None) -> OmniRuntime:
    settings = settings or get_settings()
    configure_observability(endpoint=settings.otel_exporter_otlp_endpoint)
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    settings.ego_script_dir.mkdir(parents=True, exist_ok=True)
    settings.chrome_user_data_dir.mkdir(parents=True, exist_ok=True)
    database = Database(settings.database_url)
    database.create_schema()
    repository = SqlResearchRepository(database)
    provider_telemetry = ProviderTelemetryRepository(database)
    repository.reconcile_cancelled_queries()
    resolved_object_store_path: Path | None = None
    if settings.object_store_backend == "s3":
        object_store = S3ObjectStore(
            settings.s3_bucket,
            endpoint_url=settings.s3_endpoint_url,
            access_key=(
                settings.s3_access_key.get_secret_value() if settings.s3_access_key else None
            ),
            secret_key=(
                settings.s3_secret_key.get_secret_value() if settings.s3_secret_key else None
            ),
            region=settings.s3_region,
        )
    else:
        resolved_object_store_path = (
            settings.runtime_dir / "objects"
            if settings.object_store_path == Path(".runtime/objects")
            and settings.runtime_dir != Path(".runtime")
            else settings.object_store_path
        )
        object_store = LocalObjectStore(resolved_object_store_path)
    documents = DocumentRepository(database, object_store=object_store)
    coordinator = ResearchCoordinator(repository)
    sources = build_default_registry()
    sticky_proxy = StickyProxyManager(
        runtime_dir=settings.runtime_dir,
        clash_config_dir=settings.clash_verge_config_dir,
        mihomo_executable=settings.mihomo_executable,
        proxy_port=settings.sticky_proxy_port,
        controller_port=settings.sticky_proxy_controller_port,
        enabled=settings.sticky_proxy_enabled,
    )
    scrapling = ScraplingFetcher(
        secret_resolver=sticky_proxy.resolve,
        disable_gpu=settings.browser_disable_gpu,
        disable_background_downloads=settings.browser_disable_background_downloads,
        pool_idle_seconds=settings.browser_pool_idle_seconds,
        pool_max_sessions=settings.browser_pool_max_sessions,
    )
    patchright = PatchrightFetcher(
        channel=settings.patchright_channel,
        headless=settings.browser_headless,
        disable_gpu=settings.browser_disable_gpu,
        disable_background_downloads=settings.browser_disable_background_downloads,
        secret_resolver=sticky_proxy.resolve,
        pool_idle_seconds=settings.browser_pool_idle_seconds,
        pool_max_contexts=settings.browser_pool_max_sessions,
    )
    browser_fallbacks = [scrapling]
    camoufox_python = settings.camoufox_python.expanduser().resolve()
    if settings.camoufox_enabled and camoufox_python.is_file():
        browser_fallbacks.append(
            CamoufoxFetcher(
                camoufox_python,
                headless=settings.browser_headless,
                secret_resolver=sticky_proxy.resolve,
            )
        )
    browser_fallback_tuple = tuple(browser_fallbacks)
    safe_http = SafeHttpFetcher()
    ego = EgoBrowserFetcher(settings.ego_script_dir)
    firecrawl_key = (
        settings.firecrawl_api_key.get_secret_value()
        if settings.firecrawl_api_key
        else None
    )
    firecrawl = FirecrawlFetcher(
        base_url=settings.firecrawl_base_url,
        api_key=firecrawl_key,
        timeout_seconds=settings.firecrawl_timeout_seconds,
    )
    acquisition = DocumentAcquisitionService(
        safe_http,
        patchright,
        ego,
        settings.chrome_user_data_dir / "acquisition",
        browser_fallback_fetchers=browser_fallback_tuple,
        firecrawl_fetcher=firecrawl,
        ego_fallback_enabled=settings.ego_fallback_enabled,
    )
    crawler = SiteCrawler(acquisition, documents)
    site_mapper = SiteMapper(safe_http, firecrawl_fetcher=firecrawl)
    interactor = PageInteractionService(
        ego,
        documents,
        settings.chrome_user_data_dir,
        headless=settings.browser_headless,
        patchright_channel=settings.patchright_channel,
        disable_gpu=settings.browser_disable_gpu,
        disable_background_downloads=settings.browser_disable_background_downloads,
        prefer_ego_auto=settings.ego_fallback_enabled,
    )
    github_token = settings.github_token.get_secret_value() if settings.github_token else None
    brave_key = (
        settings.brave_search_api_key.get_secret_value() if settings.brave_search_api_key else None
    )
    openalex_key = (
        settings.openalex_api_key.get_secret_value() if settings.openalex_api_key else None
    )
    semantic_scholar_key = (
        settings.semantic_scholar_api_key.get_secret_value()
        if settings.semantic_scholar_api_key
        else None
    )
    reddit_client_id = (
        settings.reddit_client_id.get_secret_value() if settings.reddit_client_id else None
    )
    reddit_client_secret = (
        settings.reddit_client_secret.get_secret_value() if settings.reddit_client_secret else None
    )
    gitlab_token = settings.gitlab_token.get_secret_value() if settings.gitlab_token else None
    core_key = settings.core_api_key.get_secret_value() if settings.core_api_key else None
    x_token = settings.x_bearer_token.get_secret_value() if settings.x_bearer_token else None
    youtube_key = settings.youtube_api_key.get_secret_value() if settings.youtube_api_key else None
    browser_adapter_options = {
        "chrome_fetcher": patchright,
        "browser_fallback_fetchers": browser_fallback_tuple,
        "ego_fetcher": ego,
        "ego_fallback_enabled": settings.ego_fallback_enabled,
        "chrome_user_data_dir": str(settings.chrome_user_data_dir),
        "route_rotator": sticky_proxy.rotate,
        "route_identity": sticky_proxy.current_route,
        "route_lease": sticky_proxy.use_route,
        "proxy_url_resolver": sticky_proxy.proxy_url,
    }
    x_browser = XBrowserAdapter(
        **browser_adapter_options,
    )
    x_adapter = XSearchAdapter(bearer_token=x_token, fallback=x_browser) if x_token else x_browser
    brave_browser = BraveBrowserAdapter(
        **browser_adapter_options,
    )
    brave_adapter = (
        BraveSearchAdapter(api_key=brave_key, fallback=brave_browser)
        if brave_key
        else brave_browser
    )
    youtube_browser = YouTubeBrowserAdapter(
        **browser_adapter_options,
    )
    youtube_source_client = YtDlpYouTubeAdapter(fallback=youtube_browser)
    youtube_adapter = (
        YouTubeAdapter(api_key=youtube_key, fallback=youtube_source_client)
        if youtube_key
        else youtube_source_client
    )
    reddit_browser = RedditBrowserAdapter(
        **browser_adapter_options,
    )
    reddit_adapter = (
        PrawRedditAdapter(
            client_id=reddit_client_id,
            client_secret=reddit_client_secret,
            user_agent=settings.reddit_user_agent,
            fallback=reddit_browser,
        )
        if reddit_client_id and reddit_client_secret
        else reddit_browser
    )
    sources.get("reddit").enabled_by_default = bool(reddit_client_id and reddit_client_secret)
    sources.get("semantic_scholar").enabled_by_default = bool(semantic_scholar_key)
    sources.get("x").enabled_by_default = bool(x_token)
    openalex_adapter = OpenAlexAdapter(api_key=openalex_key, polite_email=settings.polite_email)
    crossref_adapter = CrossrefAdapter(polite_email=settings.polite_email)
    rsshub_routes = [route.strip() for route in settings.rsshub_routes.split(",") if route.strip()]
    provider_adapters = [
        GitHubSearchAdapter(
            token=github_token,
            fallback_proxy_resolver=sticky_proxy.proxy_url,
        ),
        ArxivAdapter(
            index_fallback=openalex_adapter,
            fallback_proxy_resolver=sticky_proxy.proxy_url,
        ),
        crossref_adapter,
        openalex_adapter,
        StackExchangeAdapter(),
        GitLabAdapter(token=gitlab_token),
        reddit_adapter,
        CoreAdapter(api_key=core_key),
        x_adapter,
        BlueskyAdapter(),
        HackerNewsAdapter(),
        HuggingFaceAdapter(),
        EuropePmcAdapter(),
        RssHubAdapter(base_url=settings.rsshub_base_url, routes=rsshub_routes),
        InternetArchiveAdapter(),
        WikipediaAdapter(fallback_proxy_resolver=sticky_proxy.proxy_url),
        MdnDocsAdapter(fallback_proxy_resolver=sticky_proxy.proxy_url),
        youtube_adapter,
        brave_adapter,
        GoogleBrowserAdapter(
            **browser_adapter_options,
        ),
        DuckDuckGoBrowserAdapter(
            **browser_adapter_options,
        ),
        GoogleScholarBrowserAdapter(
            index_fallback=crossref_adapter,
            **browser_adapter_options,
        ),
        GooglePatentsBrowserAdapter(
            **browser_adapter_options,
        ),
    ]
    if semantic_scholar_key:
        provider_adapters.append(SemanticScholarAdapter(api_key=semantic_scholar_key))
    search = MultiSourceSearchService(
        provider_adapters,
        api_timeout_seconds=settings.search_api_timeout_seconds,
        browser_timeout_seconds=settings.search_browser_timeout_seconds,
        browser_max_concurrency=settings.browser_global_concurrency,
        cache_ttl_seconds=settings.search_cache_ttl_seconds,
        cache_max_entries=settings.search_cache_max_entries,
        attempt_recorder=provider_telemetry.record,
        stale_fallback_loader=repository.recent_exact_search_results,
    )
    search.seed_persistent_health(provider_telemetry.report(hours=1, limit=1))
    model_gateway = None
    if settings.model_base_url and settings.model_name:
        model_gateway = OpenAICompatibleModelGateway(
            settings.model_base_url,
            settings.model_name,
            api_key=(settings.model_api_key.get_secret_value() if settings.model_api_key else None),
        )
    structured_extractor = StructuredExtractionService(
        acquisition,
        documents,
        model_gateway=model_gateway,
    )
    research = ResearchExecutionService(
        coordinator,
        repository,
        SearchPlanner(
            sources,
            model_gateway=model_gateway,
            available_sources=search.configured_sources,
            source_channels=search.configured_source_channels,
            require_dual_channel=True,
        ),
        search,
        max_concurrency=settings.research_query_concurrency,
        acquisition=acquisition,
        documents=documents,
        max_acquisition_concurrency=settings.acquisition_concurrency,
    )
    jobs = JobQueue(database)
    maintenance = RuntimeMaintenanceService(
        database,
        settings.chrome_user_data_dir,
        runtime_dir=settings.runtime_dir,
        object_store_path=resolved_object_store_path,
    )
    return OmniRuntime(
        database=database,
        repository=repository,
        documents=documents,
        coordinator=coordinator,
        sources=sources,
        search=search,
        acquisition=acquisition,
        crawler=crawler,
        site_mapper=site_mapper,
        structured_extractor=structured_extractor,
        interactor=interactor,
        research=research,
        jobs=jobs,
        provider_telemetry=provider_telemetry,
        maintenance=maintenance,
        _sticky_proxy=sticky_proxy,
        _patchright=patchright,
        _scrapling=scrapling,
        _firecrawl=firecrawl,
        _chrome_user_data_dir=settings.chrome_user_data_dir,
        _closers=(patchright, scrapling, interactor),
    )
