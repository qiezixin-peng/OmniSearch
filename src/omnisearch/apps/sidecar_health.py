"""Public health and authenticated readiness routes for the browser service."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI

from omnisearch import __version__

if TYPE_CHECKING:
    from omnisearch.apps.sidecar import SidecarState


def _pool_stats(fetcher: Any) -> dict[str, Any]:
    if fetcher is None:
        return {}
    stats_fn = getattr(fetcher, "pool_stats", None)
    if callable(stats_fn):
        result = stats_fn()
        return dict(result) if isinstance(result, Mapping) else {}
    return {}


def register_health_routes(app: FastAPI, state: SidecarState) -> None:
    @app.get("/v1/ready")
    def ready() -> dict[str, bool]:
        return {"ready": True}

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "backends": state.available_backends(),
            "pool_stats": {
                "patchright": _pool_stats(state.patchright),
                "scrapling": _pool_stats(state.scrapling),
            },
            "active_interact_sessions": len(state.interact_sessions),
            "idle_seconds": state.current_idle_seconds(),
        }
