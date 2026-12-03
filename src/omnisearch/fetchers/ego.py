import asyncio
import json
import os
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from omnisearch.fetchers.base import ContentFetcher, FetchPolicyError
from omnisearch.fetchers.ego_scripts import (
    _JS_PUBLIC_URL_HELPERS,
    render_fetch_script,
    render_interact_script,
)
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest
from omnisearch.security import UnsafeUrlError

__all__ = ["EgoBrowserFetcher", "EgoBrowserUnavailable", "_JS_PUBLIC_URL_HELPERS"]


class EgoBrowserUnavailable(RuntimeError):
    pass


Runner = Callable[[Sequence[str]], Awaitable[tuple[int, str, str]]]


def _subprocess_options() -> dict[str, Any]:
    """Keep CLI bridges fully backgrounded on Windows."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


class EgoBrowserFetcher(ContentFetcher):
    """Bridge to Ego Lite's documented CLI, TaskSpace, and Page APIs."""

    _result_marker = "OMNISEARCH_EGO_RESULT:"
    _unsafe_marker = "OMNISEARCH_EGO_UNSAFE_URL:"

    def __init__(
        self,
        script_root: Path,
        *,
        executable: str = "ego-browser",
        runner: Runner | None = None,
    ) -> None:
        self.script_root = script_root.resolve()
        self.executable = executable
        self._custom_runner = runner
        self._runner = runner or self._run_process

    async def fetch(self, request: FetchRequest) -> FetchedDocument:
        if request.mode is not FetchMode.EGO_BROWSER:
            raise FetchPolicyError("EgoBrowserFetcher only accepts ego_browser mode")
        self.script_root.mkdir(parents=True, exist_ok=True)
        script_path = self.script_root / f"fetch-{uuid4().hex}.mjs"
        script_path.write_text(self._render_script(request), encoding="utf-8")
        try:
            entry = f"await import({json.dumps(script_path.as_uri())})"
            cmd = [self.executable, "nodejs", "-e", entry]
            code, stdout, stderr = await self._exec_script(cmd, request.timeout_ms)
        finally:
            script_path.unlink(missing_ok=True)
        if code != 0:
            raise EgoBrowserUnavailable(stderr.strip() or "ego-browser execution failed")
        # Ego Lite writes console output to stderr on Windows even on success.
        payload = self._parse_result(f"{stdout}\n{stderr}")
        return FetchedDocument(
            url=request.url,
            final_url=payload["finalUrl"],
            mode=request.mode,
            status_code=200,
            content_type=payload.get("contentType"),
            markdown=payload.get("text", ""),
            raw_html=payload.get("html"),
            metadata={
                "engine": "ego-browser",
                "task_space_id": payload.get("taskSpaceId"),
                "title": payload.get("title"),
            },
        )

    def _render_script(self, request: FetchRequest) -> str:
        return render_fetch_script(request, result_marker=self._result_marker)

    def _raise_if_unsafe_marker(self, output: str) -> None:
        for line in reversed(output.splitlines()):
            if line.startswith(self._unsafe_marker):
                payload = json.loads(line[len(self._unsafe_marker) :])
                msg = payload.get("detail") or "unsafe URL during interaction"
                err = UnsafeUrlError(msg)
                err.ego_task_space_id = payload.get("taskSpaceId")  # type: ignore[attr-defined]
                raise err

    def _parse_result(self, stdout: str) -> dict[str, Any]:
        self._raise_if_unsafe_marker(stdout)
        for line in reversed(stdout.splitlines()):
            if line.startswith(self._result_marker):
                return json.loads(line[len(self._result_marker) :])
        raise EgoBrowserUnavailable("ego-browser returned no OmniSearch result payload")

    async def _exec_script(self, cmd: Sequence[str], timeout_ms: int) -> tuple[int, str, str]:
        if self._custom_runner is not None:
            return await self._custom_runner(cmd)
        return await self._run_process(cmd, timeout_seconds=max(30.0, (timeout_ms / 1000.0) + 30.0))

    async def interact(
        self,
        *,
        url: str | None,
        actions: list[dict[str, Any]],
        ego_task_space_id: int | None = None,
        task_name: str = "OmniSearch interact",
        timeout_ms: int = 30_000,
        keep_session: bool = True,
        close_session: bool = False,
        challenge_markers: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Execute declarative actions in an Ego TaskSpace and return page state."""
        self.script_root.mkdir(parents=True, exist_ok=True)
        script_path = self.script_root / f"interact-{uuid4().hex}.mjs"
        script_path.write_text(
            self._render_interact_script(
                url=url,
                actions=actions,
                ego_task_space_id=ego_task_space_id,
                task_name=task_name,
                timeout_ms=timeout_ms,
                keep_session=keep_session,
                close_session=close_session,
                challenge_markers=challenge_markers,
            ),
            encoding="utf-8",
        )
        try:
            entry = f"await import({json.dumps(script_path.as_uri())})"
            cmd = [self.executable, "nodejs", "-e", entry]
            code, stdout, stderr = await self._exec_script(cmd, timeout_ms)
        finally:
            script_path.unlink(missing_ok=True)
        combined = f"{stdout}\n{stderr}"
        self._raise_if_unsafe_marker(combined)
        if code != 0:
            raise EgoBrowserUnavailable(stderr.strip() or "ego-browser interact failed")
        return self._parse_result(combined)

    def _render_interact_script(
        self,
        *,
        url: str | None,
        actions: list[dict[str, Any]],
        ego_task_space_id: int | None,
        task_name: str,
        timeout_ms: int,
        keep_session: bool,
        close_session: bool,
        challenge_markers: Sequence[str] = (),
    ) -> str:
        return render_interact_script(
            result_marker=self._result_marker,
            unsafe_marker=self._unsafe_marker,
            url=url,
            actions=actions,
            ego_task_space_id=ego_task_space_id,
            task_name=task_name,
            timeout_ms=timeout_ms,
            keep_session=keep_session,
            close_session=close_session,
            challenge_markers=challenge_markers,
        )

    @staticmethod
    async def _run_process(
        args: Sequence[str],
        *,
        timeout_seconds: float | None = None,
    ) -> tuple[int, str, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **_subprocess_options(),
            )
        except FileNotFoundError as error:
            raise EgoBrowserUnavailable("ego-browser executable was not found") from error
        try:
            coro = process.communicate()
            if timeout_seconds is not None:
                stdout, stderr = await asyncio.wait_for(coro, timeout=timeout_seconds)
            else:
                stdout, stderr = await coro
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            raise EgoBrowserUnavailable("ego-browser execution timed out") from None
        except BaseException:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
            raise
        return (
            process.returncode or 0,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )
