import re
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

_WIKI_HOST_RE = re.compile(
    r"^([a-z]{2,12}(?:-[a-z0-9]{2,12})?)\.(?:m\.)?wikipedia\.org$",
    re.IGNORECASE,
)
_EXCLUDED_NAMESPACES = frozenset(
    {
        "special",
        "file",
        "help",
        "portal",
        "talk",
        "category",
        "template",
        "wikipedia",
    }
)
_EXCLUDED_ACTIONS = frozenset({"edit", "history", "raw"})
_MEDIAWIKI_HEADING_RE = re.compile(r"^(={2,6})\s*(.+?)\s*\1\s*$", re.MULTILINE)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def parse_wikipedia_url(url: str) -> tuple[str, str] | None:
    """Return (lang, title) for Wikipedia article URLs, or None for non-article pages."""
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return None
    host_match = _WIKI_HOST_RE.match(parts.hostname)
    if not host_match:
        return None
    if not parts.path.startswith("/wiki/"):
        return None
    params = parse_qs(parts.query, keep_blank_values=True)
    if (
        "diff" in params
        or "oldid" in params
        or any(v.lower() in _EXCLUDED_ACTIONS for v in params.get("action", []))
    ):
        return None
    raw_title = parts.path[len("/wiki/") :]
    if not raw_title:
        return None
    title = unquote(raw_title).strip()
    if not title:
        return None
    prefix, sep, _ = title.partition(":")
    if sep and prefix.strip().lower() in _EXCLUDED_NAMESPACES:
        return None
    return host_match.group(1).lower(), title.replace("_", " ")


def build_wikipedia_api_url(lang: str, title: str) -> str:
    """Build MediaWiki Action API query URL for clean plaintext article extraction."""
    encoded_title = quote(title.replace(" ", "_"), safe="")
    return (
        f"https://{lang}.wikipedia.org/w/api.php"
        "?action=query&prop=extracts|info|categories&explaintext=1"
        "&inprop=url&redirects=1&format=json&formatversion=2"
        f"&titles={encoded_title}"
    )


def _convert_mediawiki_headings(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        level = len(match.group(1))
        heading = match.group(2).strip()
        return f"{'#' * level} {heading}"

    converted = _MEDIAWIKI_HEADING_RE.sub(_replace, text)
    return _MULTI_BLANK_RE.sub("\n\n", converted).strip()


def parse_wikipedia_api_payload(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Convert a MediaWiki formatversion=2 query payload into Markdown and metadata."""
    query = payload.get("query") if isinstance(payload, dict) else None
    pages = query.get("pages") if isinstance(query, dict) else None
    if not isinstance(pages, list) or not pages:
        raise ValueError("Wikipedia API payload contains no pages")
    page = pages[0]
    if not isinstance(page, dict) or page.get("missing"):
        raise ValueError("Wikipedia article was not found")
    title = str(page.get("title") or "").strip()
    extract = str(page.get("extract") or "").strip()
    if not extract:
        raise ValueError("Wikipedia API returned empty extract")

    body = _convert_mediawiki_headings(extract)
    markdown = f"# {title}\n\n{body}" if title else body
    categories = [
        str(cat.get("title")).removeprefix("Category:").strip()
        for cat in (page.get("categories") or [])
        if isinstance(cat, dict) and cat.get("title")
    ]
    metadata: dict[str, Any] = {
        "title": title or None,
        "canonical_url": page.get("canonicalurl") or page.get("fullurl"),
        "page_id": page.get("pageid"),
        "categories": categories,
        "extraction_strategy": "wikipedia_api",
    }
    return markdown, metadata
