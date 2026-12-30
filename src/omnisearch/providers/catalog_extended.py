from collections.abc import Callable
from typing import Any

from omnisearch.domain.enums import AdapterReliability, Channel, SourceCategory, SourceRole
from omnisearch.domain.models import ProviderCapabilities, SourceDefinition

AdapterBuilder = Callable[..., ProviderCapabilities]
SourceBuilder = Callable[..., SourceDefinition]


def community_sources(adapter_fn: AdapterBuilder, source_fn: SourceBuilder) -> list[Any]:
    community = SourceCategory.COMMUNITY
    return [
        source_fn(
            "stack_exchange",
            "Stack Exchange",
            community,
            SourceRole.COMMUNITY,
            1,
            adapter_fn(
                "stack_exchange",
                "stack_exchange_api",
                community,
                Channel.API,
                backend="stack_exchange",
                capabilities={"question", "answer", "tag"},
                date_filter=True,
            ),
        ),
        source_fn(
            "reddit",
            "Reddit",
            community,
            SourceRole.COMMUNITY,
            1,
            adapter_fn(
                "reddit",
                "reddit_praw",
                community,
                Channel.API,
                backend="praw",
                capabilities={"post", "comment", "community"},
                credentials=True,
                date_filter=True,
            ),
            adapter_fn(
                "reddit",
                "reddit_browser",
                community,
                Channel.BROWSER,
                backend="patchright_chrome+scrapling_chrome+camoufox+ego_browser",
                capabilities={"post", "comment", "community"},
            ),
            enabled_by_default=False,
        ),
        source_fn(
            "x",
            "X",
            community,
            SourceRole.COMMUNITY,
            1,
            adapter_fn(
                "x",
                "x_api",
                community,
                Channel.API,
                backend="x_api_v2",
                capabilities={"post", "author", "conversation", "recent"},
                credentials=True,
                date_filter=True,
            ),
            adapter_fn(
                "x",
                "x_browser",
                community,
                Channel.BROWSER,
                backend="patchright_chrome+scrapling_chrome+camoufox+ego_browser",
                capabilities={"post", "author", "conversation", "recent"},
            ),
            enabled_by_default=False,
        ),
        source_fn(
            "hacker_news",
            "Hacker News",
            community,
            SourceRole.COMMUNITY,
            1,
            adapter_fn(
                "hacker_news",
                "hacker_news_algolia",
                community,
                Channel.API,
                backend="hn_algolia",
                capabilities={"story", "comment", "author"},
                date_filter=True,
            ),
        ),
        source_fn(
            "bluesky",
            "Bluesky",
            community,
            SourceRole.COMMUNITY,
            2,
            adapter_fn(
                "bluesky",
                "bluesky_public_api",
                community,
                Channel.API,
                backend="atproto_public_api",
                capabilities={"post", "author", "conversation"},
            ),
        ),
        source_fn(
            "bilibili",
            "Bilibili",
            community,
            SourceRole.SPECIALIST,
            2,
            adapter_fn(
                "bilibili",
                "bilibili_agent_reach",
                community,
                Channel.API,
                backend="agent_reach",
                capabilities={"video", "community", "subtitle"},
                pagination=False,
                concurrency=1,
                reliability=AdapterReliability.SOURCE_CLIENT,
            ),
        ),
        source_fn(
            "v2ex",
            "V2EX",
            community,
            SourceRole.COMMUNITY,
            2,
            adapter_fn(
                "v2ex",
                "v2ex_agent_reach",
                community,
                Channel.API,
                backend="agent_reach",
                capabilities={"post", "comment", "community"},
                pagination=False,
                concurrency=1,
                reliability=AdapterReliability.SOURCE_CLIENT,
            ),
        ),
        source_fn(
            "xiaohongshu",
            "Xiaohongshu",
            community,
            SourceRole.COMMUNITY,
            2,
            adapter_fn(
                "xiaohongshu",
                "xiaohongshu_agent_reach",
                community,
                Channel.API,
                backend="agent_reach",
                capabilities={"post", "comment", "community"},
                pagination=False,
                concurrency=1,
                reliability=AdapterReliability.SOURCE_CLIENT,
            ),
            enabled_by_default=False,
        ),
        source_fn(
            "xueqiu",
            "Xueqiu",
            community,
            SourceRole.COMMUNITY,
            2,
            adapter_fn(
                "xueqiu",
                "xueqiu_agent_reach",
                community,
                Channel.API,
                backend="agent_reach",
                capabilities={"finance", "post", "stock"},
                pagination=False,
                concurrency=1,
                reliability=AdapterReliability.SOURCE_CLIENT,
            ),
            enabled_by_default=False,
        ),
    ]


def specialist_sources(adapter_fn: AdapterBuilder, source_fn: SourceBuilder) -> list[Any]:
    web = SourceCategory.WEB
    return [
        source_fn(
            "rsshub",
            "RSSHub",
            web,
            SourceRole.SPECIALIST,
            2,
            adapter_fn(
                "rsshub",
                "rsshub_local",
                web,
                Channel.API,
                backend="rsshub_local",
                capabilities={"feed", "news", "release", "continuous_monitoring"},
                concurrency=2,
            ),
        ),
        source_fn(
            "internet_archive",
            "Internet Archive",
            web,
            SourceRole.SPECIALIST,
            2,
            adapter_fn(
                "internet_archive",
                "internet_archive_api",
                web,
                Channel.API,
                backend="internet_archive_advanced_search",
                capabilities={"archive", "historical_document", "media", "metadata"},
            ),
        ),
        source_fn(
            "youtube",
            "YouTube",
            web,
            SourceRole.SPECIALIST,
            2,
            adapter_fn(
                "youtube",
                "youtube_data_api",
                web,
                Channel.API,
                backend="youtube_data_api_v3",
                capabilities={"video", "channel", "first_party_statement"},
                credentials=True,
                date_filter=True,
            ),
            adapter_fn(
                "youtube",
                "youtube_yt_dlp",
                web,
                Channel.API,
                backend="yt_dlp",
                capabilities={"video", "channel", "first_party_statement"},
                reliability=AdapterReliability.SOURCE_CLIENT,
            ),
            adapter_fn(
                "youtube",
                "youtube_browser",
                web,
                Channel.BROWSER,
                backend="patchright_chrome+scrapling_chrome+camoufox+ego_browser",
                capabilities={"video", "channel", "first_party_statement"},
            ),
        ),
    ]


def documentation_sources(adapter_fn: AdapterBuilder, source_fn: SourceBuilder) -> list[Any]:
    documentation = SourceCategory.DOCUMENTATION
    return [
        source_fn(
            "wikipedia",
            "Wikipedia",
            documentation,
            SourceRole.PRIMARY_INDEX,
            1,
            adapter_fn(
                "wikipedia",
                "wikipedia_api",
                documentation,
                Channel.API,
                backend="wikipedia_action_api",
                capabilities={"documentation", "encyclopedia", "reference", "multilingual"},
                concurrency=3,
                reliability=AdapterReliability.PUBLIC_API,
            ),
        ),
        source_fn(
            "mdn",
            "MDN Web Docs",
            documentation,
            SourceRole.PRIMARY_INDEX,
            1,
            adapter_fn(
                "mdn",
                "mdn_api",
                documentation,
                Channel.API,
                backend="mdn_search_api",
                capabilities={"documentation", "reference", "web_standards", "api_docs"},
                concurrency=3,
                reliability=AdapterReliability.PUBLIC_API,
            ),
        ),
    ]


def patent_sources(adapter_fn: AdapterBuilder, source_fn: SourceBuilder) -> list[Any]:
    patent = SourceCategory.PATENT
    return [
        source_fn(
            "google_patents",
            "Google Patents",
            patent,
            SourceRole.SPECIALIST,
            2,
            adapter_fn(
                "google_patents",
                "google_patents_chrome",
                patent,
                Channel.BROWSER,
                backend="patchright_chrome+scrapling_chrome+ego_browser+camoufox",
                capabilities={"patent", "inventor", "assignee", "citation"},
                date_filter=True,
            ),
            adapter_fn(
                "google_patents",
                "google_patents_ego",
                patent,
                Channel.BROWSER,
                backend="ego_browser",
                capabilities={"patent", "inventor", "assignee", "citation"},
                date_filter=True,
            ),
        ),
    ]


def extended_sources(adapter_fn: AdapterBuilder, source_fn: SourceBuilder) -> list[Any]:
    return [
        *community_sources(adapter_fn, source_fn),
        *specialist_sources(adapter_fn, source_fn),
        *documentation_sources(adapter_fn, source_fn),
        *patent_sources(adapter_fn, source_fn),
    ]
