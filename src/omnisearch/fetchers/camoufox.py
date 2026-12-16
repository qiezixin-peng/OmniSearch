import asyncio
import json
import os
import subprocess
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from omnisearch.fetchers.base import ContentFetcher, FetchPolicyError
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest


def _subprocess_options() -> dict[str, Any]:
    """Keep isolated browser bridges fully backgrounded on Windows."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


class StealthBrowserUnavailable(RuntimeError):
    pass


def validate_managed_browser_request(request: FetchRequest) -> None:
    if request.mode is not FetchMode.CHROME_MANAGED:
        raise FetchPolicyError("PatchrightFetcher only accepts managed browser mode")
    if not request.chrome_user_data_dir:
        raise FetchPolicyError("Patchright requires a dedicated user data directory")


class CamoufoxFetcher(ContentFetcher):
    """Run Camoufox in an isolated Python environment to avoid Playwright version conflicts."""

    backend_name = "camoufox"
    _result_marker = "OMNISEARCH_CAMOUFOX_RESULT:"

    def __init__(
        self,
        python_executable: Path,
        *,
        headless: bool = True,
        secret_resolver: Callable[[str], Any] | None = None,
    ) -> None:
        self.python_executable = Path(python_executable)
        self.headless = headless
        self._secret_resolver = secret_resolver

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        validate_managed_browser_request(request)
        if not self.python_executable.is_file():
            raise StealthBrowserUnavailable(
                f"Camoufox runtime is missing: {self.python_executable}"
            )
        proxy = await asyncio.to_thread(self._resolve_proxy, request.proxy_secret_ref)
        profile = Path(request.chrome_user_data_dir or "") / "camoufox"
        profile.mkdir(parents=True, exist_ok=True)
        payload = {
            "url": str(request.url),
            "timeout_ms": request.timeout_ms,
            "locale": request.locale,
            "proxy": proxy,
            "profile": str(profile),
            "headless": self.headless,
            "network_idle": request.network_idle,
            "wait_selector": request.wait_selector,
            "wait_after_load_ms": request.wait_after_load_ms,
            "block_images": request.disable_resources,
            "block_webrtc": request.block_webrtc,
        }
        bridge = Path(__file__).parents[1] / "bridges" / "camoufox_worker.py"
        process = await asyncio.create_subprocess_exec(
            str(self.python_executable),
            str(bridge),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_subprocess_options(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
                timeout=(request.timeout_ms / 1000) + 30,
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise StealthBrowserUnavailable("Camoufox bridge timed out") from None
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        finally:
            if process.returncode is not None:
                transport = getattr(process, "_transport", None)
                if transport is not None:
                    with suppress(Exception):
                        transport.close()
        output = stdout.decode("utf-8", errors="replace")
        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise StealthBrowserUnavailable(detail or "Camoufox bridge failed")
        result_line = next(
            (
                line
                for line in reversed(output.splitlines())
                if line.startswith(self._result_marker)
            ),
            None,
        )
        if result_line is None:
            raise StealthBrowserUnavailable("Camoufox bridge returned no result payload")
        result = json.loads(result_line.removeprefix(self._result_marker))
        return FetchedDocument(
            url=request.url,
            final_url=result["final_url"],
            mode=request.mode,
            status_code=result["status_code"],
            content_type=result.get("content_type"),
            markdown=result.get("text", ""),
            raw_html=result.get("html"),
            metadata={
                "engine": self.backend_name,
                "headless": self.headless,
                "proxy_used": request.proxy_secret_ref is not None,
            },
        )

    def _resolve_proxy(self, secret_ref: str | None) -> Any:
        if secret_ref is None:
            return None
        if self._secret_resolver is None:
            raise FetchPolicyError("a proxy secret reference requires a Secret Store resolver")
        return self._secret_resolver(secret_ref)
