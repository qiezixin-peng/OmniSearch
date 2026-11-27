import asyncio
import ipaddress
import socket
from time import monotonic
from urllib.parse import urlsplit

import httpx

_DOH_ENDPOINTS = (
    "https://dns.alidns.com/resolve",
    "https://doh.pub/resolve",
    "https://dns.google/resolve",
    "https://cloudflare-dns.com/dns-query",
)
_DOH_CACHE_TTL_SECONDS = 300.0
_DOH_CACHE_MAX_SIZE = 512
_DOH_CACHE: dict[str, tuple[float, set[str]]] = {}
_DOH_CACHE_HITS = 0
_DOH_CACHE_MISSES = 0


class UnsafeUrlError(ValueError):
    pass


def clear_doh_cache() -> None:
    """Clear the cached public DoH answers used to verify Fake-IP destinations."""
    global _DOH_CACHE_HITS, _DOH_CACHE_MISSES
    _DOH_CACHE.clear()
    _DOH_CACHE_HITS = 0
    _DOH_CACHE_MISSES = 0


def doh_cache_stats() -> dict[str, int | float]:
    """Return telemetry for Fake-IP DoH resolution caching."""
    now = monotonic()
    expired = [key for key, (expires_at, _) in _DOH_CACHE.items() if expires_at <= now]
    for key in expired:
        _DOH_CACHE.pop(key, None)
    return {
        "entries": len(_DOH_CACHE),
        "max_size": _DOH_CACHE_MAX_SIZE,
        "ttl_seconds": _DOH_CACHE_TTL_SECONDS,
        "hits": _DOH_CACHE_HITS,
        "misses": _DOH_CACHE_MISSES,
    }


async def validate_public_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise UnsafeUrlError("only public HTTP(S) URLs are allowed")
    try:
        port = parts.port
    except ValueError as error:
        raise UnsafeUrlError(f"invalid URL port: {parts.hostname}") from error
    try:
        literal = ipaddress.ip_address(parts.hostname)
    except ValueError:
        literal = None
    if literal is not None:
        if not literal.is_global:
            raise UnsafeUrlError(f"URL uses a non-public address: {literal}")
        return
    try:
        addresses = await asyncio.to_thread(
            socket.getaddrinfo,
            parts.hostname,
            port or (443 if parts.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as error:
        raise UnsafeUrlError(f"URL host could not be resolved: {parts.hostname}") from error
    resolved = {item[4][0] for item in addresses}
    if resolved and all(_is_fake_proxy_ip(address) for address in resolved):
        resolved = await _resolve_doh(parts.hostname)
    for address in resolved:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise UnsafeUrlError(f"URL resolves to a non-public address: {address}")


def _is_fake_proxy_ip(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip in ipaddress.ip_network("198.18.0.0/15")


async def _resolve_doh(hostname: str) -> set[str]:
    global _DOH_CACHE_HITS, _DOH_CACHE_MISSES
    cache_key = hostname.rstrip(".").casefold()
    now = monotonic()
    cached = _DOH_CACHE.get(cache_key)
    if cached is not None:
        expires_at, ips = cached
        if expires_at > now:
            _DOH_CACHE_HITS += 1
            return set(ips)
        _DOH_CACHE.pop(cache_key, None)
    _DOH_CACHE_MISSES += 1

    last_error: Exception | None = None
    async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
        for endpoint in _DOH_ENDPOINTS:
            try:
                response = await client.get(
                    endpoint,
                    params={"name": hostname, "type": "A"},
                    headers={"Accept": "application/dns-json"},
                )
                response.raise_for_status()
                answers = response.json().get("Answer", [])
                resolved = {
                    answer["data"]
                    for answer in answers
                    if answer.get("type") == 1 and answer.get("data")
                }
                if resolved:
                    _store_doh_cache(cache_key, resolved, now)
                    return resolved
            except (httpx.HTTPError, ValueError) as error:
                last_error = error
    raise UnsafeUrlError("public DNS verification failed for proxy Fake-IP") from last_error


def _store_doh_cache(cache_key: str, resolved: set[str], now: float) -> None:
    if len(_DOH_CACHE) >= _DOH_CACHE_MAX_SIZE:
        expired = [key for key, (expires_at, _) in _DOH_CACHE.items() if expires_at <= now]
        for key in expired:
            _DOH_CACHE.pop(key, None)
        while len(_DOH_CACHE) >= _DOH_CACHE_MAX_SIZE:
            _DOH_CACHE.pop(next(iter(_DOH_CACHE)))
    _DOH_CACHE[cache_key] = (now + _DOH_CACHE_TTL_SECONDS, set(resolved))
