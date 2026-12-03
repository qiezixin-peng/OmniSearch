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
from omnisearch.fetchers.models import FetchedDocument, FetchMode, FetchRequest
from omnisearch.security import UnsafeUrlError


class EgoBrowserUnavailable(RuntimeError):
    pass


Runner = Callable[[Sequence[str]], Awaitable[tuple[int, str, str]]]

_JS_PUBLIC_URL_HELPERS = """function isPrivateIp4(host) {
  const parts = host.split(".");
  if (parts.length !== 4 || !parts.every((p) => /^\\d+$/.test(p))) return false;
  const nums = parts.map(Number);
  if (nums.some((n) => n < 0 || n > 255)) return true;
  const [a, b] = nums;
  return a === 0 || a === 10 || a === 127 || (a === 100 && b >= 64 && b <= 127)
    || (a === 169 && b === 254) || (a === 172 && b >= 16 && b <= 31)
    || (a === 192 && b === 168) || (a === 198 && (b === 18 || b === 19)) || a >= 224;
}
function isUnsafeHost(hostname) {
  const h = hostname.replace(/^\\[|\\]$/g, "").replace(/\\.+$/, "").toLowerCase();
  if (!h || h === "localhost" || h.endsWith(".localhost") || h.endsWith(".local")) return true;
  if (h.endsWith(".internal") || isPrivateIp4(h)) return true;
  if (h.includes(":")) {
    return h === "::" || h === "::1" || /^(fe[89ab]|f[cd]|ff|::ffff:)/.test(h);
  }
  return !h.includes(".");
}
function assertPublicPageUrl(rawUrl) {
  if (!rawUrl || rawUrl === "about:blank") return;
  let parsed;
  try { parsed = new URL(rawUrl); } catch {
    throw Object.assign(new Error("OMNISEARCH_UNSAFE_URL: invalid URL"), { isUnsafeUrl: true });
  }
  const ok = parsed.protocol === "http:" || parsed.protocol === "https:";
  if (!ok || isUnsafeHost(parsed.hostname)) {
    throw Object.assign(new Error("OMNISEARCH_UNSAFE_URL: " + parsed.href), { isUnsafeUrl: true });
  }
}"""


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
            if self._custom_runner is not None:
                code, stdout, stderr = await self._custom_runner(cmd)
            else:
                timeout_seconds = max(30.0, (request.timeout_ms / 1000.0) + 30.0)
                code, stdout, stderr = await self._run_process(
                    cmd, timeout_seconds=timeout_seconds
                )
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
        space_id = json.dumps(request.ego_task_space_id)
        task_name = json.dumps(request.ego_task_name, ensure_ascii=False)
        url = json.dumps(str(request.url))
        timeout = request.timeout_ms
        wait_after_load = request.wait_after_load_ms
        wait_selector = json.dumps(request.wait_selector)
        marker = json.dumps(self._result_marker)
        return f"""const SPACE_ID = {space_id};
const entry = SPACE_ID === null
  ? undefined
  : (await listTaskSpaces()).find((item) => item.id === SPACE_ID);
const task = !entry
  ? await taskSpace({task_name})
  : entry.ownership === "user"
    ? await claimTaskSpace(SPACE_ID)
    : entry.ownership === "agentDelegatedToUser"
      ? await takeOverTaskSpace(SPACE_ID)
      : await taskSpace(SPACE_ID);
const pages = await task.pages();
const page = pages[0] ?? await task.adopt((await task.tabs())[0].page);
try {{
  const targetUrl = new URL({url});
  const deadline = Date.now() + {timeout};
  try {{
    await page.goto(targetUrl.href, {{ timeout: {timeout} }});
  }} catch (error) {{
    // Ego deliberately stops a slow navigation at the deadline. Search pages
    // are often already committed and interactive by then, so keep the usable
    // document instead of throwing it away solely because the load event was
    // late.
    const currentUrl = new URL(await page.url());
    const readyState = await page.evaluate(() => document.readyState);
    const sameSearch = currentUrl.origin === targetUrl.origin
      && currentUrl.pathname === targetUrl.pathname
      && currentUrl.searchParams.get("q") === targetUrl.searchParams.get("q");
    if (!sameSearch || readyState === "loading") throw error;
  }}
  await page.waitForLoadState("domcontentloaded");
  if ({wait_selector} !== null) {{
    // Navigation and selector waiting share one deadline. On challenge pages
    // the selector never appears; still return the page so the adapter can
    // classify it instead of timing out without diagnostics.
    const remaining = Math.max(500, deadline - Date.now());
    try {{
      await page.waitForSelector({wait_selector}, {{ timeout: remaining }});
    }} catch {{}}
  }}
  if ({wait_after_load} > 0) await page.waitForTimeout({wait_after_load});
  const content = await page.evaluate(() => {{
    const root = document.querySelector("main, article") ?? document.body;
    return {{
      finalUrl: location.href,
      title: document.title,
      contentType: document.contentType,
      html: root?.innerHTML ?? "",
      text: root?.innerText ?? "",
    }};
  }});
  console.log({marker} + JSON.stringify({{ ...content, taskSpaceId: task.spaceId }}));
}} finally {{
  await task.finish({{ keep: [] }});
}}
"""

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
        space_id = json.dumps(ego_task_space_id)
        encoded_name = json.dumps(task_name, ensure_ascii=False)
        encoded_url = json.dumps(url)
        encoded_actions = json.dumps(actions, ensure_ascii=False)
        encoded_markers = json.dumps(list(challenge_markers), ensure_ascii=False)
        marker = json.dumps(self._result_marker)
        unsafe_marker = json.dumps(self._unsafe_marker)
        if close_session:
            close_in_finally = "await task.finish({ keep: [] });"
            closed_expr = "true"
            auto_finish_block = ""
        elif not keep_session:
            close_in_finally = "if (!keepForHandoff) { await task.finish({ keep: [] }); }"
            closed_expr = "!keepForHandoff"
            auto_finish_block = """
  const parts = [
    content.title ?? "",
    (content.text ?? "").slice(0, 2000),
    (content.html ?? "").slice(0, 20000),
  ];
  const haystack = parts.join("\\n").toLowerCase();
  keepForHandoff = CHALLENGE_MARKERS.some((m) => haystack.includes(m));"""
        else:
            close_in_finally = ""
            closed_expr = "false"
            auto_finish_block = ""
        return f"""{_JS_PUBLIC_URL_HELPERS}
const SPACE_ID = {space_id};
const CHALLENGE_MARKERS = {encoded_markers};
const entry = SPACE_ID === null
  ? undefined
  : (await listTaskSpaces()).find((item) => item.id === SPACE_ID);
const task = !entry
  ? await taskSpace({encoded_name})
  : entry.ownership === "user"
    ? await claimTaskSpace(SPACE_ID)
    : entry.ownership === "agentDelegatedToUser"
      ? await takeOverTaskSpace(SPACE_ID)
      : await taskSpace(SPACE_ID);
const pages = await task.pages();
const page = pages[0] ?? await task.adopt((await task.tabs())[0].page);
const ACTIONS = {encoded_actions};
const TARGET_URL = {encoded_url};
const actionOutputs = [];
let blockedUnsafeError = null;
let keepForHandoff = false;
if (typeof page.route === "function") {{
  await page.route("**/*", async (route) => {{
    const req = route.request();
    const reqUrl = req.url();
    const isNav = typeof req.isNavigationRequest === "function" ? req.isNavigationRequest() : false;
    const isDataOrBlob = reqUrl.startsWith("data:") || reqUrl.startsWith("blob:");
    if (reqUrl === "about:blank" || (isDataOrBlob && !isNav)) {{
      await route.continue();
      return;
    }}
    try {{
      assertPublicPageUrl(reqUrl);
    }} catch (err) {{
      if (isNav || (typeof req.resourceType === "function" && req.resourceType() === "document")) {{
        blockedUnsafeError = err;
      }}
      await route.abort("blockedbyclient");
      return;
    }}
    await route.continue();
  }});
}}
async function assertSafeState() {{
  if (blockedUnsafeError) throw blockedUnsafeError;
  if (typeof page.url === "function") {{
    assertPublicPageUrl(await page.url());
  }}
}}
try {{
  if (TARGET_URL !== null) {{
    assertPublicPageUrl(TARGET_URL);
    await page.goto(TARGET_URL, {{ timeout: {timeout_ms} }});
    await page.waitForLoadState("domcontentloaded");
    await assertSafeState();
  }}
  for (let i = 0; i < ACTIONS.length; i++) {{
    const action = ACTIONS[i];
    const actionTimeout = action.timeout_ms ?? 10000;
    if (action.type === "click") {{
      await page.click(action.selector, {{ timeout: actionTimeout }});
      actionOutputs.push({{ index: i, type: "click", status: "ok" }});
    }} else if (action.type === "fill") {{
      await page.fill(action.selector, action.value ?? "", {{ timeout: actionTimeout }});
      actionOutputs.push({{ index: i, type: "fill", status: "ok" }});
    }} else if (action.type === "press") {{
      if (action.selector) {{
        await page.press(action.selector, action.value ?? "Enter", {{ timeout: actionTimeout }});
      }} else {{
        await page.keyboard.press(action.value ?? "Enter");
      }}
      actionOutputs.push({{ index: i, type: "press", status: "ok" }});
    }} else if (action.type === "wait_selector") {{
      await page.waitForSelector(action.selector, {{ timeout: actionTimeout }});
      actionOutputs.push({{ index: i, type: "wait_selector", status: "ok" }});
    }} else if (action.type === "wait_ms") {{
      await page.waitForTimeout(actionTimeout);
      actionOutputs.push({{ index: i, type: "wait_ms", status: "ok" }});
    }} else if (action.type === "scroll") {{
      await page.evaluate((dy) => window.scrollBy(0, dy), action.delta_y ?? 600);
      actionOutputs.push({{ index: i, type: "scroll", status: "ok" }});
    }} else if (action.type === "evaluate_text") {{
      await assertSafeState();
      const extracted = await page.evaluate(
        (sel) => document.querySelector(sel)?.innerText ?? "",
        action.selector
      );
      actionOutputs.push({{ index: i, type: "evaluate_text", status: "ok", text: extracted }});
    }}
    await assertSafeState();
  }}
  const content = await page.evaluate(() => ({{
    finalUrl: location.href,
    title: document.title,
    contentType: document.contentType,
    html: document.documentElement?.outerHTML ?? "",
    text: (document.querySelector("main, article") ?? document.body)?.innerText ?? "",
  }}));
  assertPublicPageUrl(content.finalUrl);
  if (blockedUnsafeError) throw blockedUnsafeError;{auto_finish_block}
  console.log({marker} + JSON.stringify({{
    ...content,
    taskSpaceId: task.spaceId,
    actionOutputs,
    closedInScript: {closed_expr},
  }}));
}} catch (err) {{
  const unsafeErr = blockedUnsafeError ?? (err && err.isUnsafeUrl ? err : null);
  if (unsafeErr) {{
    console.log({unsafe_marker} + JSON.stringify({{
      taskSpaceId: task.spaceId,
      detail: String(unsafeErr.message || unsafeErr),
    }}));
  }}
  throw err;
}} finally {{
  {close_in_finally}
}}
"""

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
