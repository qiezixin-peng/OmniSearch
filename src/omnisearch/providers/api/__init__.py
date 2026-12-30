from omnisearch.providers.api.academic import ArxivAdapter, CrossrefAdapter, OpenAlexAdapter
from omnisearch.providers.api.agent_reach import AgentReachAdapter
from omnisearch.providers.api.brave import BraveSearchAdapter
from omnisearch.providers.api.discovery import (
    BlueskyAdapter,
    EuropePmcAdapter,
    HackerNewsAdapter,
    HuggingFaceAdapter,
    XSearchAdapter,
)
from omnisearch.providers.api.discovery_media import (
    GdeltAdapter,
    InternetArchiveAdapter,
    YouTubeAdapter,
    YtDlpYouTubeAdapter,
)
from omnisearch.providers.api.documentation import MdnDocsAdapter, WikipediaAdapter
from omnisearch.providers.api.github import GitHubSearchAdapter
from omnisearch.providers.api.keenable import KeenableSearchAdapter
from omnisearch.providers.api.more import (
    CoreAdapter,
    GitLabAdapter,
    PrawRedditAdapter,
    RedditAdapter,
    SemanticScholarAdapter,
    StackExchangeAdapter,
)
from omnisearch.providers.api.rsshub import RssHubAdapter

__all__ = [
    "AgentReachAdapter",
    "ArxivAdapter",
    "BraveSearchAdapter",
    "BlueskyAdapter",
    "CrossrefAdapter",
    "CoreAdapter",
    "EuropePmcAdapter",
    "GdeltAdapter",
    "GitLabAdapter",
    "GitHubSearchAdapter",
    "HackerNewsAdapter",
    "HuggingFaceAdapter",
    "InternetArchiveAdapter",
    "KeenableSearchAdapter",
    "MdnDocsAdapter",
    "OpenAlexAdapter",
    "PrawRedditAdapter",
    "RedditAdapter",
    "RssHubAdapter",
    "SemanticScholarAdapter",
    "StackExchangeAdapter",
    "WikipediaAdapter",
    "XSearchAdapter",
    "YtDlpYouTubeAdapter",
    "YouTubeAdapter",
]
