import re
from typing import Any

_WORD_TOKEN_RE = re.compile(r"[a-z0-9\u4e00-\u9fff]{2,}", re.IGNORECASE)
_INT_RE = re.compile(r"-?\d+")
_FLOAT_RE = re.compile(r"-?\d+(?:\.\d+)?")
_BULLET_PREFIX_RE = re.compile(r"^\s*[-*•]\s*")


def infer_source_and_type(url: str, metadata: dict[str, Any]) -> tuple[str, str]:
    """Infer EvidenceEvaluator source_id and result_type from metadata or domain."""
    from urllib.parse import urlsplit

    meta_source = metadata.get("source_id")
    meta_type = metadata.get("result_type")
    if isinstance(meta_source, str) and meta_source.strip():
        return meta_source.strip(), (
            str(meta_type).strip() if isinstance(meta_type, str) and meta_type else "web"
        )
    host = (urlsplit(url).hostname or "").lower()
    if host == "github.com" or host.endswith(".github.com"):
        return "github", "repository"
    if host == "gitlab.com" or host.endswith(".gitlab.com"):
        return "gitlab", "repository"
    if host == "arxiv.org" or host.endswith(".arxiv.org"):
        return "arxiv", "paper"
    if host == "reddit.com" or host.endswith(".reddit.com"):
        return "reddit", "discussion"
    if host == "stackoverflow.com" or host.endswith(".stackexchange.com"):
        return "stack_exchange", "discussion"
    return "web", "web"


def _field_aliases(name: str, schema: dict[str, Any]) -> list[str]:
    aliases = [name, name.replace("_", " "), name.replace("_", "-")]
    title = schema.get("title")
    if isinstance(title, str) and title.strip():
        aliases.append(title.strip())
    return list(dict.fromkeys(alias for alias in aliases if alias))


def _strip_wrapping(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and (
        (cleaned.startswith("`") and cleaned.endswith("`"))
        or (cleaned.startswith('"') and cleaned.endswith('"'))
        or (cleaned.startswith("'") and cleaned.endswith("'"))
    ):
        cleaned = cleaned[1:-1].strip()
    if cleaned.startswith("**") and cleaned.endswith("**") and len(cleaned) > 4:
        cleaned = cleaned[2:-2].strip()
    return cleaned


def _coerce_scalar(raw: str, field_schema: dict[str, Any]) -> Any:
    cleaned = _strip_wrapping(raw)
    if not cleaned:
        return None
    target_type = field_schema.get("type")
    if isinstance(target_type, list):
        target_type = next((item for item in target_type if item != "null"), target_type[0])

    if target_type == "integer":
        match = _INT_RE.search(cleaned.replace(",", ""))
        return int(match.group(0)) if match else None
    if target_type == "number":
        match = _FLOAT_RE.search(cleaned.replace(",", ""))
        return float(match.group(0)) if match else None
    if target_type == "boolean":
        lowered = cleaned.lower()
        if lowered in {"true", "yes", "y", "1", "enabled", "on"}:
            return True
        if lowered in {"false", "no", "n", "0", "disabled", "off"}:
            return False
        return None

    enum_values = field_schema.get("enum")
    if isinstance(enum_values, list):
        for allowed in enum_values:
            if isinstance(allowed, str) and allowed.lower() == cleaned.lower():
                return allowed
    return cleaned


def _coerce_value(raw: str, field_schema: dict[str, Any]) -> Any:
    target_type = field_schema.get("type")
    if isinstance(target_type, list):
        target_type = next((item for item in target_type if item != "null"), target_type[0])
    if target_type == "array":
        item_schema = (
            field_schema.get("items")
            if isinstance(field_schema.get("items"), dict)
            else {"type": "string"}
        )
        parts = [
            _BULLET_PREFIX_RE.sub("", part).strip()
            for part in re.split(r"[,;、]\s*|\s+\|\s+", raw)
        ]
        coerced_items = [
            value
            for part in parts
            if part and (value := _coerce_scalar(part, item_schema)) is not None
        ]
        return coerced_items or None
    return _coerce_scalar(raw, field_schema)


def match_field_in_chunk(
    field_name: str,
    field_schema: dict[str, Any],
    chunk_text: str,
) -> tuple[Any, int, int, str] | None:
    """Match a schema field deterministically from key-value lines, tables, or regex patterns."""
    aliases = _field_aliases(field_name, field_schema)
    alias_group = "|".join(re.escape(alias) for alias in aliases)
    kv_re = re.compile(
        rf"^[ \t]*(?:[-*•]\s*)?(?:\*\*|__)?(?:{alias_group})"
        r"(?:\*\*|__)?[ \t]*[:：=][ \t]*(.+?)[ \t]*$",
        re.IGNORECASE | re.MULTILINE,
    )
    table_re = re.compile(
        rf"^[ \t]*\|[ \t]*(?:\*\*|__)?(?:{alias_group})"
        r"(?:\*\*|__)?[ \t]*\|[ \t]*([^|\n]+?)[ \t]*\|",
        re.IGNORECASE | re.MULTILINE,
    )
    for regex in (kv_re, table_re):
        for match in regex.finditer(chunk_text):
            raw_val = match.group(1).strip()
            if not raw_val or set(raw_val) <= {"-", ":"}:
                continue
            coerced = _coerce_value(raw_val, field_schema)
            if coerced is None:
                continue
            pattern = field_schema.get("pattern")
            if (
                isinstance(pattern, str)
                and isinstance(coerced, str)
                and not re.search(pattern, coerced)
            ):
                continue
            return coerced, match.start(), match.end(), match.group(0).strip()

    pattern = field_schema.get("pattern")
    if isinstance(pattern, str):
        try:
            regex = re.compile(pattern)
        except re.error:
            return None
        match = regex.search(chunk_text)
        if match:
            coerced = _coerce_value(match.group(0), field_schema)
            if coerced is not None:
                return coerced, match.start(), match.end(), match.group(0).strip()
    return None


def flatten_leaf_values(data: dict[str, Any], prefix: str = "") -> list[tuple[str, Any]]:
    """Flatten nested extracted dictionaries into dotted field-path leaf pairs."""
    leaves: list[tuple[str, Any]] = []
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            leaves.extend(flatten_leaf_values(value, path))
        elif value is not None:
            leaves.append((path, value))
    return leaves


def _find_excerpt_offsets(chunk_text: str, needle: str) -> tuple[int, int, str] | None:
    if not needle:
        return None
    idx = chunk_text.find(needle)
    if idx != -1:
        return idx, idx + len(needle), chunk_text[idx : idx + len(needle)]
    idx = chunk_text.lower().find(needle.lower())
    if idx != -1:
        return idx, idx + len(needle), chunk_text[idx : idx + len(needle)]
    return None


def ground_model_field(
    field_path: str,
    value: Any,
    passages: list[dict[str, Any]],
    hint: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any], int, int, str] | None:
    """Locate the best matching passage and character offsets for a model-extracted field."""
    search_terms: list[str] = []
    if hint and isinstance(hint.get("excerpt"), str) and hint["excerpt"].strip():
        search_terms.append(hint["excerpt"].strip())
    if isinstance(value, list):
        search_terms.extend(str(item) for item in value if str(item).strip())
    elif not isinstance(value, bool):
        search_terms.append(str(value))

    ordered_passages = list(passages)
    if hint and isinstance(hint.get("passage_index"), int):
        idx = hint["passage_index"]
        if 0 <= idx < len(passages):
            ordered_passages = [
                passages[idx],
                *[p for p in passages if p is not passages[idx]],
            ]

    for passage in ordered_passages:
        for term in search_terms:
            found = _find_excerpt_offsets(passage["text"], term)
            if found is not None:
                local_start, local_end, excerpt = found
                return passage["_doc"], passage["_chunk"], local_start, local_end, excerpt

    if hint and isinstance(hint.get("passage_index"), int):
        idx = hint["passage_index"]
        if 0 <= idx < len(passages):
            chosen = passages[idx]
            snippet = str(hint.get("excerpt") or chosen["text"][:160]).strip()
            return chosen["_doc"], chosen["_chunk"], 0, min(len(chosen["text"]), 160), snippet

    leaf_tokens = _WORD_TOKEN_RE.findall(field_path.split(".")[-1].replace("_", " "))
    for passage in ordered_passages:
        lowered = passage["text"].lower()
        if any(tok.lower() in lowered for tok in leaf_tokens):
            snippet = passage["text"][:160].strip()
            return (
                passage["_doc"],
                passage["_chunk"],
                0,
                min(len(passage["text"]), len(snippet)),
                snippet,
            )
    return None


def collect_missing_required(
    schema: dict[str, Any],
    data: dict[str, Any],
    prefix: str = "",
) -> list[str]:
    """Return dotted paths for any required schema properties missing from data."""
    missing: list[str] = []
    required = schema.get("required") or []
    properties = schema.get("properties") or {}
    for req_key in required:
        full_key = f"{prefix}.{req_key}" if prefix else req_key
        if req_key not in data or data[req_key] is None:
            missing.append(full_key)
    for prop_key, prop_schema in properties.items():
        if (
            isinstance(prop_schema, dict)
            and prop_schema.get("type") == "object"
            and isinstance(data.get(prop_key), dict)
        ):
            full_key = f"{prefix}.{prop_key}" if prefix else prop_key
            missing.extend(collect_missing_required(prop_schema, data[prop_key], full_key))
    return missing
