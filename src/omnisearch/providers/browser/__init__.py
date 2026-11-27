from omnisearch.providers.browser.academic import (
    GooglePatentsBrowserAdapter,
    GoogleScholarBrowserAdapter,
)
from omnisearch.providers.browser.base import BrowserSearchAdapter
from omnisearch.providers.browser.brave import BraveBrowserAdapter
from omnisearch.providers.browser.duckduckgo import DuckDuckGoBrowserAdapter
from omnisearch.providers.browser.google import GoogleBrowserAdapter
from omnisearch.providers.browser.social import (
    RedditBrowserAdapter,
    XBrowserAdapter,
    YouTubeBrowserAdapter,
)

__all__ = [
    "BraveBrowserAdapter",
    "BrowserSearchAdapter",
    "DuckDuckGoBrowserAdapter",
    "GoogleBrowserAdapter",
    "GooglePatentsBrowserAdapter",
    "GoogleScholarBrowserAdapter",
    "RedditBrowserAdapter",
    "XBrowserAdapter",
    "YouTubeBrowserAdapter",
]
