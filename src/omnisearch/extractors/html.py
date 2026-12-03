import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import trafilatura
from markdownify import markdownify as to_markdown
from selectolax.parser import HTMLParser, Node

_VALID_STRATEGIES = frozenset({"auto", "article", "docs", "markdownify"})
_NOISE_SELECTORS = (
    "script",
    "style",
    "noscript",
    "svg",
    "iframe",
    "nav",
    "footer",
    "aside",
    '[role="navigation"]',
    '[aria-hidden="true"]',
)
_CONTAINER_SELECTORS = (
    "main",
    "article",
    '[role="main"]',
    ".markdown-body",
    ".doc-content",
)
_LANG_CLASS_PREFIXES = ("language-", "lang-", "highlight-source-")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _extract_language_from_attrs(attrs: dict[str, Any] | None) -> str:
    if not attrs:
        return ""
    for attr_name in ("data-lang", "data-language"):
        value = attrs.get(attr_name)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    classes = attrs.get("class") or []
    if isinstance(classes, str):
        classes = classes.split()
    for token in classes:
        lowered = str(token).strip().lower()
        for prefix in _LANG_CLASS_PREFIXES:
            if lowered.startswith(prefix) and len(lowered) > len(prefix):
                return lowered[len(prefix) :]
    return ""


def _detect_code_language(el: Any) -> str:
    """Detect fenced code language from <pre>, nested <code>, or wrapper highlight container."""
    candidates: list[Any] = [el]
    find = getattr(el, "find", None)
    if callable(find):
        code_child = find("code")
        if code_child is not None:
            candidates.insert(0, code_child)
    parent = getattr(el, "parent", None)
    if parent is not None:
        candidates.append(parent)
    for node in candidates:
        lang = _extract_language_from_attrs(getattr(node, "attrs", None))
        if lang:
            return lang
    return ""


def _is_inside_main_or_article(node: Node) -> bool:
    parent = node.parent
    while parent is not None:
        if parent.tag in {"main", "article"}:
            return True
        parent = parent.parent
    return False


def _select_clean_container(raw_html: str) -> tuple[Node | None, bool]:
    clean_tree = HTMLParser(raw_html)
    for selector in _NOISE_SELECTORS:
        for node in clean_tree.css(selector):
            node.decompose()
    for header in clean_tree.css("header"):
        if not _is_inside_main_or_article(header):
            header.decompose()
    for selector in _CONTAINER_SELECTORS:
        candidate = clean_tree.css_first(selector)
        if candidate is not None and candidate.text(strip=True):
            return candidate, True
    if clean_tree.body is not None:
        return clean_tree.body, False
    return clean_tree.root, False


def _render_docs_markdown(container: Node | None) -> str:
    if container is None or not container.html:
        return ""
    rendered = to_markdown(
        container.html,
        heading_style="ATX",
        code_language_callback=_detect_code_language,
    )
    return _MULTI_BLANK_RE.sub("\n\n", rendered).strip()


def extract_html(
    raw_html: str,
    fallback_markdown: str = "",
    *,
    strategy: str = "auto",
) -> tuple[str, dict[str, Any]]:
    """Extract clean Markdown and structural metadata using adaptive HTML strategies."""
    if strategy not in _VALID_STRATEGIES:
        raise ValueError(f"unsupported html extraction strategy: {strategy}")

    original_tree = HTMLParser(raw_html)
    title_node = original_tree.css_first("title")
    links_count = len(original_tree.css("a[href]"))

    container, is_semantic_container = _select_clean_container(raw_html)
    pre_count = len(container.css("pre")) if container is not None else 0
    heading_count = len(container.css("h1, h2, h3, h4")) if container is not None else 0
    table_count = len(container.css("table")) if container is not None else 0

    docs_markdown = _render_docs_markdown(container)
    trafilatura_text = (
        trafilatura.extract(
            raw_html,
            output_format="markdown",
            include_links=True,
            include_tables=True,
            include_images=False,
            favor_recall=True,
        )
        or ""
    ).strip()
    body_text = (
        original_tree.body.text(separator="\n")
        if original_tree.body
        else original_tree.text(separator="\n")
    ).strip()
    fallback_clean = fallback_markdown.strip()

    if strategy == "article":
        candidates = (
            ("article_trafilatura", trafilatura_text),
            ("docs_markdown", docs_markdown),
            ("fallback_markdown", fallback_clean),
            ("body_text", body_text),
        )
    elif strategy in {"docs", "markdownify"}:
        candidates = (
            ("docs_markdown", docs_markdown),
            ("article_trafilatura", trafilatura_text),
            ("fallback_markdown", fallback_clean),
            ("body_text", body_text),
        )
    else:
        docs_signal = (
            pre_count >= 2
            or (pre_count >= 1 and heading_count >= 2)
            or table_count >= 2
        )
        use_docs = (
            docs_signal
            and len(docs_markdown) >= 40
            and (
                not trafilatura_text
                or "```" in docs_markdown
                or len(docs_markdown) >= len(trafilatura_text) * 0.5
            )
        ) or (
            is_semantic_container
            and bool(trafilatura_text)
            and bool(docs_markdown)
            and len(trafilatura_text) < len(docs_markdown) * 0.5
        )
        if use_docs:
            candidates = (
                ("docs_markdown", docs_markdown),
                ("article_trafilatura", trafilatura_text),
                ("fallback_markdown", fallback_clean),
                ("body_text", body_text),
            )
        else:
            candidates = (
                ("article_trafilatura", trafilatura_text),
                ("docs_markdown", docs_markdown),
                ("fallback_markdown", fallback_clean),
                ("body_text", body_text),
            )

    chosen_strategy = "empty"
    chosen_text = ""
    for candidate_strategy, candidate_text in candidates:
        if candidate_text:
            chosen_strategy = candidate_strategy
            chosen_text = candidate_text
            break

    return chosen_text, {
        "title": title_node.text(strip=True) if title_node else None,
        "links_count": links_count,
        "extraction_strategy": chosen_strategy,
        "code_blocks_count": pre_count,
        "headings_count": heading_count,
        "tables_count": table_count,
    }


def extract_links(raw_html: str, base_url: str, *, limit: int = 500) -> list[str]:
    """Return canonical public-web candidates without fragments or tracking parameters."""
    tree = HTMLParser(raw_html)
    links: list[str] = []
    seen: set[str] = set()
    for node in tree.css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        if not href:
            continue
        try:
            absolute = urljoin(base_url, href)
            parts = urlsplit(absolute)
            if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
                continue
            raw_host = parts.hostname.lower()
            host = f"[{raw_host}]" if ":" in raw_host else raw_host
            port = parts.port
        except ValueError:
            continue
        if (
            port
            and not (parts.scheme.lower() == "http" and port == 80)
            and not (parts.scheme.lower() == "https" and port == 443)
        ):
            host = f"{host}:{port}"
        query = urlencode(
            [
                (key, value)
                for key, value in parse_qsl(parts.query, keep_blank_values=True)
                if not key.lower().startswith("utm_")
                and key.lower() not in {"fbclid", "gclid", "ref", "source"}
            ],
            doseq=True,
        )
        normalized = urlunsplit(
            (parts.scheme.lower(), host, parts.path or "/", query, "")
        )
        if normalized in seen:
            continue
        seen.add(normalized)
        links.append(normalized)
        if len(links) >= limit:
            break
    return links
