from collections.abc import Iterable

SOURCE_ALIASES: dict[str, str] = {
    "google_browser": "google",
    "google-browser": "google",
    "google_chrome": "google",
    "google_search": "google",
    "duckduckgo_browser": "duckduckgo",
    "duckduckgo-browser": "duckduckgo",
    "duckduckgo_chrome": "duckduckgo",
    "ddg": "duckduckgo",
    "ddgs": "duckduckgo",
    "brave_browser": "brave",
    "brave-browser": "brave",
    "brave_search": "brave",
    "keenable_api": "keenable",
    "keenable_search": "keenable",
    "bili": "bilibili",
    "b站": "bilibili",
    "xhs": "xiaohongshu",
    "小红书": "xiaohongshu",
    "雪球": "xueqiu",
    "scholar": "google_scholar",
    "google-scholar": "google_scholar",
    "patents": "google_patents",
    "google-patents": "google_patents",
    "hn": "hacker_news",
    "hackernews": "hacker_news",
    "so": "stack_exchange",
    "stackoverflow": "stack_exchange",
    "stack_overflow": "stack_exchange",
    "hf": "huggingface",
    "hugging_face": "huggingface",
    "gh": "github",
    "gl": "gitlab",
    "yt": "youtube",
    "wiki": "wikipedia",
    "twitter": "x",
    "mdn_docs": "mdn",
    "mdn-docs": "mdn",
}


def normalize_source_id(source_id: str) -> str:
    """Resolve known Agent-supplied source aliases to canonical source IDs."""
    cleaned = source_id.strip()
    if not cleaned:
        return cleaned
    return SOURCE_ALIASES.get(cleaned.casefold(), cleaned)


def normalize_source_ids(sources: Iterable[str]) -> list[str]:
    """Normalize and deduplicate source IDs while preserving first-seen order."""
    normalized: list[str] = []
    for raw in sources:
        candidate = normalize_source_id(raw)
        if candidate and candidate not in normalized:
            normalized.append(candidate)
    return normalized
