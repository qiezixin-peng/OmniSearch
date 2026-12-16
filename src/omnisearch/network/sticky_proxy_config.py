from __future__ import annotations

import json
import os
import re
import shutil
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml

DEDICATED_SELECTOR = "OmniSearch-Egress"
BLOCKED_NODE_LABELS = ("官网", "流量", "剩余", "到期", "重置", "套餐")
META_PROXY_TYPES = frozenset({
    "Selector", "Select", "URLTest", "UrlTest", "Fallback",
    "LoadBalance", "Direct", "Reject", "Compatible",
})
META_PROXY_TYPE_NAMES = frozenset({
    "selector", "select", "urltest", "url-test", "fallback",
    "loadbalance", "load-balance", "direct", "reject", "compatible",
})
_DIRECT_DNS_SERVERS = ("223.5.5.5", "119.29.29.29")
_CONFLICTING_LISTENER_KEYS = (
    "port", "socks-port", "redir-port", "tproxy-port",
    "external-controller-pipe", "external-controller-unix", "external-controller-tls", "listeners",
)
_GEO_DATA_FILES = ("Country.mmdb", "ASN.mmdb", "geoip.dat", "geosite.dat")
_REGION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hk", re.compile(r"香港|hong\s*kong|(?<![a-z])hk(?![a-z])|🇭🇰", re.I)),
    ("jp", re.compile(r"日本|东京|大阪|japan|tokyo|osaka|(?<![a-z])jp(?![a-z])|🇯🇵", re.I)),
    ("sg", re.compile(r"新加坡|狮城|singapore|(?<![a-z])sg(?![a-z])|🇸🇬", re.I)),
    ("tw", re.compile(r"台湾|台北|taiwan|taipei|(?<![a-z])tw(?![a-z])|🇹🇼", re.I)),
    ("us", re.compile(r"美国|洛杉矶|圣何塞|西雅图|united\s*states|(?<![a-z])us(?![a-z])|🇺🇸", re.I)),
    ("kr", re.compile(r"韩国|首尔|korea|seoul|(?<![a-z])kr(?![a-z])|🇰🇷", re.I)),
    (
        "eu",
        re.compile(
            r"德国|英国|法国|荷兰|法兰克福|伦敦|germany|london|frankfurt|"
            r"(?<![a-z])(?:de|uk|fr|nl)(?![a-z])|🇩🇪|🇬🇧|🇫🇷|🇳🇱",
            re.I,
        ),
    ),
)


def canonical_route_key(name: str) -> str:
    return re.sub(r"^\[HEALTHY:([^\]]+)\]\s*", r"[\1] ", name.strip()).strip()


def classify_route_region(name: str) -> str:
    stripped = re.sub(r"^\[[^\]]+\]\s*", "", name.strip())
    for text in (stripped, name):
        for region, pattern in _REGION_PATTERNS:
            if pattern.search(text):
                return region
    return "other"


def _proxy_endpoint(item: Any) -> tuple[str, int] | None:
    if not isinstance(item, dict):
        return None
    server = item.get("server")
    port = item.get("port")
    if not isinstance(server, str) or not server.strip() or isinstance(port, bool) or port is None:
        return None
    try:
        return (server.strip().casefold(), int(port))
    except (TypeError, ValueError):
        return None


def _is_reparse(path: Path) -> bool:
    try:
        fn = getattr(path, "is_junction", None)
        return path.is_symlink() or bool(callable(fn) and fn())
    except OSError:
        return True


def _ignore_reparse(src: str, names: list[str]) -> list[str]:
    return [name for name in names if _is_reparse(Path(src) / name)]


def _collect_provider_inventory(
    clash_config_dir: Path | None,
    raw_providers: Any,
    provider_names: list[str],
) -> tuple[set[tuple[str, int]], set[str]]:
    endpoints: set[tuple[str, int]] = set()
    canonical_names: set[str] = set()
    if clash_config_dir is None or not provider_names or _is_reparse(clash_config_dir):
        return endpoints, canonical_names
    try:
        base_dir = clash_config_dir.resolve()
    except OSError:
        return endpoints, canonical_names
    files: list[Path] = []
    providers_dir = clash_config_dir / "proxy_providers"
    if not _is_reparse(providers_dir) and providers_dir.is_dir():
        for ext in ("*.yaml", "*.yml"):
            for p in sorted(providers_dir.glob(ext)):
                with suppress(OSError):
                    if not _is_reparse(p) and p.resolve().is_relative_to(base_dir):
                        files.append(p)
    if isinstance(raw_providers, dict):
        for meta in raw_providers.values():
            if not (isinstance(meta, dict) and isinstance(meta.get("path"), str)):
                continue
            raw_path = clash_config_dir / meta["path"]
            if _is_reparse(raw_path):
                continue
            with suppress(OSError):
                cand = raw_path.resolve()
                if cand.is_relative_to(base_dir) and cand.is_file() and cand not in files:
                    files.append(cand)
    for path in files:
        doc = None
        with suppress(OSError, yaml.YAMLError):
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or not isinstance(doc.get("proxies"), list):
            continue
        for entry in doc["proxies"]:
            if (ep := _proxy_endpoint(entry)) is not None:
                endpoints.add(ep)
            pname = entry.get("name") if isinstance(entry, dict) else None
            if isinstance(pname, str) and pname.strip():
                canonical_names.add(canonical_route_key(pname))
                canonical_names.update(
                    canonical_route_key(f"[{prov}] {pname.strip()}") for prov in provider_names
                )
    return endpoints, canonical_names


def inject_dedicated_egress(config: dict[str, Any], clash_config_dir: Path | None = None) -> bool:
    """Route all private listener traffic through a single controllable selector."""
    raw_providers = config.get("proxy-providers")
    provider_names = (
        [str(key) for key in raw_providers if str(key)] if isinstance(raw_providers, dict) else []
    )
    provider_endpoints, provider_names_canon = _collect_provider_inventory(
        clash_config_dir, raw_providers, provider_names
    )
    raw_proxies = config.get("proxies")
    inline_proxies: list[str] = []
    if isinstance(raw_proxies, list):
        unwrapped_keys = {
            canonical_route_key(item["name"])
            for item in raw_proxies
            if isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and item["name"]
            and not item["name"].lstrip().startswith("[HEALTHY:")
        }
        seen_names, seen_keys, seen_endpoints = set(), set(), set()
        for item in raw_proxies:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            proxy_type = str(item.get("type") or "").strip().casefold()
            if (
                not isinstance(name, str)
                or not name
                or proxy_type in META_PROXY_TYPE_NAMES
                or any(label in name for label in BLOCKED_NODE_LABELS)
            ):
                continue
            ckey, ep = canonical_route_key(name), _proxy_endpoint(item)
            if (ep is not None and (ep in provider_endpoints or ep in seen_endpoints)) or (
                name.lstrip().startswith("[HEALTHY:")
                and (ckey in provider_names_canon or ckey in unwrapped_keys or ckey in seen_keys)
            ) or name in seen_names:
                continue
            seen_names.add(name)
            seen_keys.add(ckey)
            if ep is not None:
                seen_endpoints.add(ep)
            inline_proxies.append(name)
    if not inline_proxies and not provider_names:
        return False

    dedicated_group: dict[str, Any] = {"name": DEDICATED_SELECTOR, "type": "select"}
    if inline_proxies:
        dedicated_group["proxies"] = inline_proxies
    if provider_names:
        dedicated_group["use"] = provider_names
        dedicated_group["exclude-filter"] = "|".join(BLOCKED_NODE_LABELS)
    config["proxy-groups"] = [dedicated_group]
    config.pop("rule-providers", None)
    config["rules"] = [
        "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
        "IP-CIDR6,::1/128,DIRECT,no-resolve",
        f"MATCH,{DEDICATED_SELECTOR}",
    ]
    return True


def deduplicate_candidate_routes(
    raw_names: list[str], proxies: dict[str, Any], current: str | None
) -> list[str]:
    current_key = canonical_route_key(current) if current else None
    current_ep = _proxy_endpoint(proxies.get(current)) if current else None
    result: list[str] = []
    key_index: dict[str, int] = {}
    ep_index: dict[tuple[str, int], int] = {}
    for name in raw_names:
        if (
            not isinstance(name, str)
            or not name
            or name == current
            or any(label in name for label in BLOCKED_NODE_LABELS)
            or (proxies.get(name) or {}).get("type") in META_PROXY_TYPES
        ):
            continue
        ckey, ep = canonical_route_key(name), _proxy_endpoint(proxies.get(name))
        if (current_key and ckey == current_key) or (current_ep and ep == current_ep):
            continue
        existing_idx = key_index.get(ckey)
        if existing_idx is None and ep is not None:
            existing_idx = ep_index.get(ep)
        if existing_idx is not None:
            is_wrapped = result[existing_idx].lstrip().startswith("[HEALTHY:")
            if is_wrapped and not name.lstrip().startswith("[HEALTHY:"):
                result[existing_idx] = name
            continue
        key_index[ckey] = len(result)
        if ep is not None:
            ep_index[ep] = len(result)
        result.append(name)
    return result


def _is_direct_ip_dns(entry: Any) -> bool:
    return isinstance(entry, str) and "://" not in entry and bool(entry.strip())


def sanitize_dns_config(config: dict[str, Any]) -> None:
    """Preserve Clash Verge DNS while keeping proxy relay lookups on direct IP UDP."""
    dns = config.get("dns")
    if not isinstance(dns, dict):
        return
    if dns.get("listen"):
        dns["listen"] = "127.0.0.1:17853"
    default_ns = dns.get("default-nameserver")
    if (
        not isinstance(default_ns, list)
        or not default_ns
        or not all(_is_direct_ip_dns(item) for item in default_ns)
    ):
        dns["default-nameserver"] = list(_DIRECT_DNS_SERVERS)
    dns["proxy-server-nameserver"] = list(_DIRECT_DNS_SERVERS)


def sync_asset_dir(clash_config_dir: Path, runtime_dir: Path, dirname: str) -> None:
    source_dir, target_dir = clash_config_dir / dirname, runtime_dir / dirname
    if _is_reparse(source_dir) or not source_dir.is_dir():
        return
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source_dir, target_dir, dirs_exist_ok=True, ignore=_ignore_reparse)


def prepare_runtime_config(
    source: Path,
    runtime_dir: Path,
    clash_config_dir: Path,
    *,
    proxy_port: int,
    controller_port: int,
    unavailable_error: type[RuntimeError],
) -> None:
    config = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise unavailable_error("the Clash Verge configuration is invalid")
    for key in _CONFLICTING_LISTENER_KEYS:
        config.pop(key, None)
    config.update({
        "mixed-port": proxy_port, "external-controller": f"127.0.0.1:{controller_port}",
        "secret": "", "allow-lan": False, "bind-address": "127.0.0.1", "log-level": "warning",
    })
    tun = config.get("tun")
    if isinstance(tun, dict):
        tun["enable"] = False
    inject_dedicated_egress(config, clash_config_dir=clash_config_dir)
    sanitize_dns_config(config)

    runtime_dir.mkdir(parents=True, exist_ok=True)
    sync_asset_dir(clash_config_dir, runtime_dir, "proxy_providers")
    if "rule-providers" in config:
        sync_asset_dir(clash_config_dir, runtime_dir, "ruleset")
    target = runtime_dir / "config.yaml"
    target.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    cache = clash_config_dir / "cache.db"
    if not _is_reparse(cache) and cache.is_file():
        shutil.copy2(cache, runtime_dir / "cache.db")
    for name in _GEO_DATA_FILES:
        source_data = clash_config_dir / name
        target_data = runtime_dir / name
        if not _is_reparse(source_data) and source_data.is_file() and not target_data.exists():
            try:
                os.link(source_data, target_data)
            except OSError:
                shutil.copy2(source_data, target_data)


def pick_selector_group(
    proxies: dict[str, Any], preferred_selector: str | None = None
) -> str | None:
    selectors = {
        name: item
        for name, item in proxies.items()
        if isinstance(item, dict) and item.get("type") == "Selector"
    }
    if not selectors:
        return None
    if preferred_selector and preferred_selector in selectors:
        return preferred_selector
    if DEDICATED_SELECTOR in selectors:
        return DEDICATED_SELECTOR
    tagss = next((name for name in selectors if "TAGSS" in name), None)
    if tagss is not None:
        return tagss

    def real_node_count(item: dict[str, Any]) -> int:
        return sum(
            1
            for candidate in item.get("all", [])
            if not any(label in candidate for label in BLOCKED_NODE_LABELS)
            and (proxies.get(candidate) or {}).get("type") not in META_PROXY_TYPES
        )

    preferred_keywords = ("proxy", "节点选择", "select", "manual", "代理")
    ranked: list[tuple[int, int, str]] = []
    for name, item in selectors.items():
        if name.upper() in {"GLOBAL", "DIRECT", "REJECT"}:
            continue
        nodes = real_node_count(item)
        if nodes <= 0:
            continue
        keyword_bonus = 1 if any(word in name.casefold() for word in preferred_keywords) else 0
        ranked.append((keyword_bonus, nodes, name))
    if ranked:
        ranked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        return ranked[0][2]
    return next(
        (name for name in selectors if name.upper() not in {"GLOBAL", "DIRECT", "REJECT"}),
        next(iter(selectors)),
    )


def _load_quarantine_payload(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def read_quarantined_routes(runtime_dir: Path, scope: str) -> set[str]:
    payload = _load_quarantine_payload(runtime_dir / "route-quarantine.json")
    entries = payload.get(scope, {})
    if not isinstance(entries, dict):
        return set()
    now = time.time()
    return {
        name
        for name, expires_at in entries.items()
        if isinstance(name, str) and isinstance(expires_at, (int, float)) and expires_at > now
    }


def count_quarantined_routes(runtime_dir: Path) -> int:
    payload = _load_quarantine_payload(runtime_dir / "route-quarantine.json")
    now = time.time()
    active_routes: set[str] = set()
    for entries in payload.values():
        if not isinstance(entries, dict):
            continue
        for name, expires_at in entries.items():
            if isinstance(name, str) and isinstance(expires_at, (int, float)) and expires_at > now:
                active_routes.add(canonical_route_key(name))
    return len(active_routes)


def record_quarantined_route(
    runtime_dir: Path, scope: str, route: str, quarantine_seconds: float
) -> None:
    path = runtime_dir / "route-quarantine.json"
    payload = _load_quarantine_payload(path)
    now = time.time()
    cleaned: dict[str, dict[str, float]] = {}
    for key, entries in payload.items():
        if not isinstance(key, str) or not isinstance(entries, dict):
            continue
        active = {
            name: float(expires_at)
            for name, expires_at in entries.items()
            if isinstance(name, str) and isinstance(expires_at, (int, float)) and expires_at > now
        }
        if active:
            cleaned[key] = active
    cleaned.setdefault(scope, {})[route] = now + quarantine_seconds
    runtime_dir.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def fetch_group_delays(
    controller_port: int,
    group_name: str,
    *,
    test_url: str = "https://www.google.com/generate_204",
    timeout_ms: int = 2500,
) -> dict[str, int]:
    """Probe all selector nodes in Mihomo concurrently and return alive latencies."""
    try:
        response = httpx.get(
            f"http://127.0.0.1:{controller_port}/group/{quote(group_name, safe='')}/delay",
            params={"url": test_url, "timeout": str(timeout_ms)},
            timeout=(timeout_ms / 1000.0) + 1.5,
            trust_env=False,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        name: int(delay)
        for name, delay in payload.items()
        if isinstance(name, str)
        and isinstance(delay, (int, float))
        and not isinstance(delay, bool)
        and delay > 0
    }
