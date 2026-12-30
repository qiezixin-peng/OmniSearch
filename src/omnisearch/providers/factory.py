from __future__ import annotations

from typing import TYPE_CHECKING, Any

from omnisearch.providers.api import (
    AgentReachAdapter,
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
    KeenableSearchAdapter,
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
    DuckDuckGoBrowserAdapter,
    GoogleBrowserAdapter,
    GooglePatentsBrowserAdapter,
    GoogleScholarBrowserAdapter,
    RedditBrowserAdapter,
    XBrowserAdapter,
    YouTubeBrowserAdapter,
)

if TYPE_CHECKING:
    from omnisearch.config import Settings
    from omnisearch.providers.base import ProviderAdapter
    from omnisearch.providers.registry import SourceRegistry


def _secret(value: Any) -> str | None:
    return value.get_secret_value() if value else None


def build_provider_adapters(
    settings: Settings,
    sources: SourceRegistry,
    *,
    patchright: Any,
    browser_fallback_tuple: tuple[Any, ...],
    ego: Any,
    sticky_proxy: Any,
    agent_reach_bin: str | None,
) -> list[ProviderAdapter]:
    github_token = _secret(settings.github_token)
    brave_key = _secret(settings.brave_search_api_key)
    openalex_key = _secret(settings.openalex_api_key)
    semantic_scholar_key = _secret(settings.semantic_scholar_api_key)
    reddit_client_id = _secret(settings.reddit_client_id)
    reddit_client_secret = _secret(settings.reddit_client_secret)
    gitlab_token = _secret(settings.gitlab_token)
    core_key = _secret(settings.core_api_key)
    x_token = _secret(settings.x_bearer_token)
    youtube_key = _secret(settings.youtube_api_key)
    keenable_key = _secret(settings.keenable_api_key)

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
    x_browser = XBrowserAdapter(**browser_adapter_options)
    x_adapter = XSearchAdapter(bearer_token=x_token, fallback=x_browser) if x_token else x_browser
    brave_adapter = BraveSearchAdapter(api_key=brave_key, fallback=None)
    youtube_browser = YouTubeBrowserAdapter(**browser_adapter_options)
    youtube_source_client = YtDlpYouTubeAdapter(fallback=youtube_browser)
    youtube_adapter = (
        YouTubeAdapter(api_key=youtube_key, fallback=youtube_source_client)
        if youtube_key
        else youtube_source_client
    )
    reddit_browser = RedditBrowserAdapter(**browser_adapter_options)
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

    sources.get("brave").enabled_by_default = bool(brave_key)
    sources.get("reddit").enabled_by_default = bool(reddit_client_id and reddit_client_secret)
    sources.get("semantic_scholar").enabled_by_default = bool(semantic_scholar_key)
    sources.get("x").enabled_by_default = bool(x_token)

    openalex_adapter = OpenAlexAdapter(api_key=openalex_key, polite_email=settings.polite_email)
    crossref_adapter = CrossrefAdapter(polite_email=settings.polite_email)
    rsshub_routes = [route.strip() for route in settings.rsshub_routes.split(",") if route.strip()]
    keenable_adapter = KeenableSearchAdapter(
        enabled=settings.keenable_enabled,
        api_key=keenable_key,
        base_url=settings.keenable_base_url,
        app_title=settings.keenable_app_title,
        timeout_seconds=settings.keenable_timeout_seconds,
        fallback_proxy_resolver=sticky_proxy.proxy_url,
    )
    adapters: list[ProviderAdapter] = [
        keenable_adapter,
        GitHubSearchAdapter(token=github_token, fallback_proxy_resolver=sticky_proxy.proxy_url),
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
        AgentReachAdapter(
            source_id="bilibili",
            adapter_id="bilibili_agent_reach",
            channel="bilibili",
            result_type="video",
            search_capabilities={"video", "community", "subtitle"},
            enabled=settings.agent_reach_enabled,
            executable=agent_reach_bin or "",
        ),
        AgentReachAdapter(
            source_id="v2ex",
            adapter_id="v2ex_agent_reach",
            channel="v2ex",
            result_type="post",
            search_capabilities={"post", "comment", "community"},
            enabled=settings.agent_reach_enabled,
            executable=agent_reach_bin or "",
            v2ex_fallback=keenable_adapter,
        ),
        AgentReachAdapter(
            source_id="xiaohongshu",
            adapter_id="xiaohongshu_agent_reach",
            channel="xiaohongshu",
            result_type="post",
            search_capabilities={"post", "comment", "community"},
            enabled=settings.agent_reach_enabled,
            executable=agent_reach_bin or "",
        ),
        AgentReachAdapter(
            source_id="xueqiu",
            adapter_id="xueqiu_agent_reach",
            channel="xueqiu",
            result_type="post",
            search_capabilities={"finance", "post", "stock"},
            enabled=settings.agent_reach_enabled,
            executable=agent_reach_bin or "",
        ),
        HackerNewsAdapter(),
        HuggingFaceAdapter(),
        EuropePmcAdapter(),
        RssHubAdapter(base_url=settings.rsshub_base_url, routes=rsshub_routes),
        InternetArchiveAdapter(),
        WikipediaAdapter(fallback_proxy_resolver=sticky_proxy.proxy_url),
        MdnDocsAdapter(fallback_proxy_resolver=sticky_proxy.proxy_url),
        youtube_adapter,
        brave_adapter,
        GoogleBrowserAdapter(**browser_adapter_options),
        DuckDuckGoBrowserAdapter(**browser_adapter_options),
        GoogleScholarBrowserAdapter(index_fallback=crossref_adapter, **browser_adapter_options),
        GooglePatentsBrowserAdapter(**browser_adapter_options),
    ]
    if semantic_scholar_key:
        adapters.append(SemanticScholarAdapter(api_key=semantic_scholar_key))
    return adapters
