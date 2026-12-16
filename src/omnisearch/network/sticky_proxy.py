import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from omnisearch.network.sticky_proxy_config import (
    BLOCKED_NODE_LABELS,
    DEDICATED_SELECTOR,
    META_PROXY_TYPE_NAMES,
    META_PROXY_TYPES,
    canonical_route_key,
    classify_route_region,
    count_quarantined_routes,
    deduplicate_candidate_routes,
    fetch_group_delays,
    inject_dedicated_egress,
    pick_selector_group,
    prepare_runtime_config,
    read_quarantined_routes,
    record_quarantined_route,
)


class StickyProxyUnavailable(RuntimeError):
    pass


class StickyProxyManager:
    """Create a private Mihomo listener whose selection cannot change mid-session.

    Clash Verge may keep selecting the lowest-latency node globally. We snapshot
    its merged configuration and selection cache into a separate Mihomo data
    directory. The private process therefore keeps the selected outbound stable
    without changing the user's global proxy policy.
    """

    _DEDICATED_SELECTOR = DEDICATED_SELECTOR
    _BLOCKED_NODE_LABELS = BLOCKED_NODE_LABELS
    _META_PROXY_TYPES = META_PROXY_TYPES
    _META_PROXY_TYPE_NAMES = META_PROXY_TYPE_NAMES

    def __init__(
        self,
        *,
        runtime_dir: Path,
        clash_config_dir: Path,
        mihomo_executable: Path,
        proxy_port: int = 17897,
        controller_port: int = 19097,
        enabled: bool = True,
        route_quarantine_seconds: float = 21_600.0,
        preferred_selector: str | None = None,
        min_rotate_interval_seconds: float = 5.0,
        rotate_wait_idle_seconds: float = 6.0,
    ) -> None:
        self.runtime_dir = Path(runtime_dir) / "sticky-proxy"
        self.clash_config_dir = Path(clash_config_dir).expanduser().resolve()
        self.mihomo_executable = Path(mihomo_executable).expanduser().resolve()
        self.proxy_port = proxy_port
        self.controller_port = controller_port
        self.enabled = enabled
        self.route_quarantine_seconds = route_quarantine_seconds
        self.preferred_selector = preferred_selector
        self.min_rotate_interval_seconds = min_rotate_interval_seconds
        self.rotate_wait_idle_seconds = rotate_wait_idle_seconds
        self._last_egress_check = 0.0
        self._rotation_cursor = 0
        self._rotation_lock = threading.Lock()
        self._route_condition = threading.Condition()
        self._active_users = 0
        self._last_rotated_at: dict[str, float] = {}

    @contextmanager
    def use_route(self) -> Iterator[None]:
        """Track an active in-flight consumer so concurrent rotations wait briefly."""
        with self._route_condition:
            self._active_users += 1
        try:
            yield
        finally:
            with self._route_condition:
                self._active_users = max(0, self._active_users - 1)
                if self._active_users == 0:
                    self._route_condition.notify_all()

    def resolve(self, reference: str) -> dict[str, str]:
        if reference != "omnisearch://sticky-proxy":
            raise StickyProxyUnavailable(f"unknown managed proxy reference: {reference}")
        self.ensure()
        return {"server": f"http://127.0.0.1:{self.proxy_port}"}

    def proxy_url(self) -> str | None:
        """Ensure the private sticky proxy is running and return its local HTTP URL."""
        if not self.enabled:
            return None
        try:
            self.ensure()
        except StickyProxyUnavailable:
            return None
        return f"http://127.0.0.1:{self.proxy_port}"

    def ensure(self) -> None:
        if not self.enabled:
            raise StickyProxyUnavailable("the sticky proxy is disabled")
        if self._healthy() and self._egress_healthy():
            return
        if not self.mihomo_executable.is_file():
            raise StickyProxyUnavailable("the Mihomo executable is unavailable")
        source = self.clash_config_dir / "clash-verge.yaml"
        if not source.is_file():
            raise StickyProxyUnavailable("the Clash Verge merged configuration is unavailable")

        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        lock = self.runtime_dir / "startup.lock"
        deadline = time.monotonic() + 10
        while True:
            try:
                descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(descriptor)
                break
            except FileExistsError:
                if self._healthy() and self._egress_healthy():
                    return
                if time.monotonic() >= deadline:
                    try:
                        if time.time() - lock.stat().st_mtime > 30:
                            lock.unlink()
                            continue
                    except FileNotFoundError:
                        continue
                    raise StickyProxyUnavailable(
                        "timed out waiting for sticky proxy startup"
                    ) from None
                time.sleep(0.2)
        try:
            if self._healthy() and self._egress_healthy():
                return
            if self._healthy():
                try:
                    self._rotate_unlocked()
                    return
                except StickyProxyUnavailable:
                    self._stop()
            for _attempt in range(2):
                self._prepare_runtime(source)
                self._start()
                for _ in range(50):
                    if self._healthy():
                        break
                    time.sleep(0.1)
                if self._healthy():
                    if self._egress_healthy(force=True, timeout=2.0):
                        return
                    # The selector copied from Clash may point at a node that
                    # has just gone offline. Select a working alternate while
                    # the private controller is alive instead of restarting
                    # the same dead node twice.
                    try:
                        self._rotate_unlocked()
                        return
                    except StickyProxyUnavailable:
                        pass
                self._stop()
            raise StickyProxyUnavailable(
                "the private Mihomo process has no healthy internet egress"
            )
        finally:
            lock.unlink(missing_ok=True)

    def rotate(self, reason: str = "provider_challenge") -> str | None:
        """Rotate only the private selector after a route-specific challenge."""
        scope = reason.partition(":")[0] if reason.endswith(":access_denied") else ""
        with self._rotation_lock:
            now = time.monotonic()
            if (
                scope
                and self.min_rotate_interval_seconds > 0
                and now - self._last_rotated_at.get(scope, 0.0) < self.min_rotate_interval_seconds
            ):
                return self.current_route()
            self._wait_for_active_users()
            self.ensure()
            selected = self._rotate_unlocked(reason)
            if scope:
                self._last_rotated_at[scope] = time.monotonic()
            return selected

    def _wait_for_active_users(self) -> None:
        if self.rotate_wait_idle_seconds <= 0:
            return
        deadline = time.monotonic() + self.rotate_wait_idle_seconds
        with self._route_condition:
            while self._active_users > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._route_condition.wait(timeout=remaining)

    def current_route(self) -> str | None:
        """Return the private selector route without exposing it outside the process."""
        try:
            self.ensure()
            _proxies, _group_name, group = self._selector_snapshot()
        except StickyProxyUnavailable:
            return None
        current = group.get("now")
        return current if isinstance(current, str) and current else None

    def diagnostics(self) -> dict[str, Any]:
        """Return a bounded diagnostic snapshot without starting or rotating proxies."""
        healthy = self._healthy() if self.enabled else False
        selector_group: str | None = None
        current_route: str | None = None
        candidate_count = 0
        if healthy:
            try:
                proxies, group_name, group = self._selector_snapshot()
                selector_group = group_name
                now = group.get("now")
                current_route = now if isinstance(now, str) and now else None
                candidate_count = sum(
                    1
                    for name in group.get("all", [])
                    if not any(label in name for label in self._BLOCKED_NODE_LABELS)
                    and (proxies.get(name) or {}).get("type") not in self._META_PROXY_TYPES
                )
            except StickyProxyUnavailable:
                healthy = False
        return {
            "enabled": self.enabled,
            "healthy": healthy,
            "proxy_port": self.proxy_port,
            "controller_port": self.controller_port,
            "selector_group": selector_group,
            "current_route": current_route,
            "candidate_count": candidate_count,
            "quarantined_count": self._count_active_quarantined_routes(),
        }

    def _count_active_quarantined_routes(self) -> int:
        return count_quarantined_routes(self.runtime_dir)

    def _pick_selector_group(self, proxies: dict) -> str | None:
        return pick_selector_group(proxies, self.preferred_selector)

    def _selector_snapshot(self) -> tuple[dict, str, dict]:
        try:
            response = httpx.get(
                f"http://127.0.0.1:{self.controller_port}/proxies",
                timeout=2.0,
                trust_env=False,
            )
            response.raise_for_status()
            proxies = response.json().get("proxies", {})
        except (httpx.HTTPError, ValueError) as error:
            raise StickyProxyUnavailable("cannot inspect private proxy routes") from error
        group_name = self._pick_selector_group(proxies)
        if group_name is None:
            raise StickyProxyUnavailable("private proxy selector was not found")
        group = proxies[group_name]
        return proxies, group_name, group

    def _rotate_unlocked(self, reason: str = "") -> str:
        proxies, group_name, group = self._selector_snapshot()
        current = group.get("now")
        scope = reason.partition(":")[0] if reason.endswith(":access_denied") else ""
        if scope and isinstance(current, str):
            self._quarantine_route(scope, current)
        quarantine_scope = (
            reason.partition(":")[0]
            if reason.endswith((":access_denied", ":transport_error"))
            else ""
        )
        quarantined = (
            self._active_quarantined_routes(quarantine_scope) if quarantine_scope else set()
        )
        quarantined_canon = {canonical_route_key(item) for item in quarantined}
        candidates = deduplicate_candidate_routes(
            list(group.get("all", [])),
            proxies,
            current if isinstance(current, str) else None,
        )
        preferred = [
            name
            for name in candidates
            if name not in quarantined and canonical_route_key(name) not in quarantined_canon
        ]
        if preferred:
            candidates = preferred
        if not candidates:
            raise StickyProxyUnavailable("private proxy selector has no alternate nodes")
        start = self._rotation_cursor % len(candidates)
        ordered = candidates[start:] + candidates[:start]
        delays = fetch_group_delays(self.controller_port, group_name)
        if delays:
            delayed = [name for name in candidates if name in delays]
            cur_region = classify_route_region(current or "") if quarantine_scope else "other"
            cross = cur_region != "other" and any(
                classify_route_region(name) != cur_region for name in delayed
            )
            fast = sorted(
                delayed,
                key=lambda name: (
                    (1 if classify_route_region(name) == cur_region else 0, delays[name])
                    if cross
                    else (0, delays[name])
                ),
            )
            fast_set = set(fast)
            ordered = fast + [name for name in ordered if name not in fast_set]
        for offset, candidate in enumerate(ordered[:12], start=1):
            try:
                result = httpx.put(
                    f"http://127.0.0.1:{self.controller_port}/proxies/"
                    f"{quote(group_name, safe='')}",
                    json={"name": candidate},
                    timeout=2.0,
                    trust_env=False,
                )
                result.raise_for_status()
            except httpx.HTTPError:
                continue
            self._last_egress_check = 0.0
            if self._egress_healthy(force=True, timeout=2.0):
                self._rotation_cursor = start + offset
                return candidate
        raise StickyProxyUnavailable("no alternate private proxy node has healthy egress")

    def _active_quarantined_routes(self, scope: str) -> set[str]:
        return read_quarantined_routes(self.runtime_dir, scope)

    def _quarantine_route(self, scope: str, route: str) -> None:
        record_quarantined_route(self.runtime_dir, scope, route, self.route_quarantine_seconds)

    def _prepare_runtime(self, source: Path) -> None:
        prepare_runtime_config(
            source,
            self.runtime_dir,
            self.clash_config_dir,
            proxy_port=self.proxy_port,
            controller_port=self.controller_port,
            unavailable_error=StickyProxyUnavailable,
        )

    @classmethod
    def _inject_dedicated_egress(cls, config: dict) -> None:
        inject_dedicated_egress(config)

    def _start(self) -> None:
        log_path = self.runtime_dir / "mihomo.log"
        with suppress(OSError):
            if log_path.is_file() and log_path.stat().st_size > 1_048_576:
                os.replace(log_path, self.runtime_dir / "mihomo.prev.log")
        log = log_path.open("ab")
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            private_executable = self.runtime_dir / "omnisearch-mihomo.exe"
            source_stat = self.mihomo_executable.stat()
            copy_required = True
            try:
                private_stat = private_executable.stat()
                copy_required = (
                    private_stat.st_size != source_stat.st_size
                    or private_stat.st_mtime_ns != source_stat.st_mtime_ns
                )
            except FileNotFoundError:
                pass
            if copy_required:
                staged_executable = private_executable.with_suffix(".exe.new")
                shutil.copy2(self.mihomo_executable, staged_executable)
                os.replace(staged_executable, private_executable)
            process = subprocess.Popen(
                [
                    str(private_executable),
                    "-d",
                    str(self.runtime_dir),
                    "-f",
                    str(self.runtime_dir / "config.yaml"),
                ],
                cwd=self.runtime_dir,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=creation_flags,
                close_fds=True,
            )
            (self.runtime_dir / "mihomo.pid").write_text(str(process.pid), encoding="ascii")
        finally:
            log.close()

    def _stop(self) -> None:
        pid_path = self.runtime_dir / "mihomo.pid"
        try:
            pid = int(pid_path.read_text(encoding="ascii").strip())
        except (FileNotFoundError, ValueError):
            return
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=creation_flags, check=False,
        )
        pid_path.unlink(missing_ok=True)
        self._last_egress_check = 0.0

    def _egress_healthy(self, *, force: bool = False, timeout: float = 3.0) -> bool:
        now = time.monotonic()
        if not force and now - self._last_egress_check < 10:
            return True
        try:
            response = httpx.get(
                "https://www.google.com/generate_204",
                proxy=f"http://127.0.0.1:{self.proxy_port}",
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )
            healthy = response.status_code in {200, 204}
        except httpx.HTTPError:
            healthy = False
        if healthy:
            self._last_egress_check = now
        return healthy

    def _healthy(self) -> bool:
        try:
            response = httpx.get(
                f"http://127.0.0.1:{self.controller_port}/version", timeout=0.5, trust_env=False
            )
            return response.status_code == 200 and "version" in response.json()
        except (httpx.HTTPError, ValueError):
            return False

