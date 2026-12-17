from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from omnisearch.fetchers.models import FetchRequest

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


def _render_task_space_setup(
    encoded_name: str, *, space_id_expr: str | None = None
) -> str:
    decl = f"const SPACE_ID = {space_id_expr};\n" if space_id_expr is not None else ""
    body = """async function _openTaskSpace(name) {
  if (typeof createTaskSpace !== "function") {
    return await taskSpace(name);
  }
  try {
    return await createTaskSpace(name);
  } catch (err) {
    if (
      `${err?.code ?? ""} ${err?.message ?? ""} ${err ?? ""}`.includes(
        "EGO_TASK_SPACE_NAME_IN_USE"
      )
    ) {
      return await createTaskSpace(
        `${name} ${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
      );
    }
    throw err;
  }
}
const entry = SPACE_ID === null
  ? undefined
  : (await listTaskSpaces()).find((item) => item.id === SPACE_ID);
const task = !entry
  ? await _openTaskSpace(__ENCODED_NAME__)
  : entry.ownership === "user"
    ? await claimTaskSpace(SPACE_ID)
    : entry.ownership === "agentDelegatedToUser"
      ? await takeOverTaskSpace(SPACE_ID)
      : (typeof useTaskSpace === "function"
          ? await useTaskSpace(SPACE_ID)
          : await taskSpace(SPACE_ID));"""
    return decl + body.replace("__ENCODED_NAME__", encoded_name)


def render_fetch_script(request: FetchRequest, *, result_marker: str) -> str:
    """Render an Ego Node.js fetch script for one public URL."""
    space_id = json.dumps(request.ego_task_space_id)
    task_name = json.dumps(request.ego_task_name, ensure_ascii=False)
    url = json.dumps(str(request.url))
    timeout = request.timeout_ms
    wait_after_load = request.wait_after_load_ms
    wait_selector = json.dumps(request.wait_selector)
    marker = json.dumps(result_marker)
    task_space_setup = _render_task_space_setup(task_name, space_id_expr=space_id)
    return f"""{task_space_setup}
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


def render_interact_script(
    *,
    result_marker: str,
    unsafe_marker: str,
    url: str | None,
    actions: list[dict[str, Any]],
    ego_task_space_id: int | None,
    task_name: str,
    timeout_ms: int,
    keep_session: bool,
    close_session: bool,
    challenge_markers: Sequence[str] = (),
) -> str:
    """Render an Ego Node.js interaction script with SSRF route and hop observation."""
    space_id = json.dumps(ego_task_space_id)
    encoded_name = json.dumps(task_name, ensure_ascii=False)
    encoded_url = json.dumps(url)
    encoded_actions = json.dumps(actions, ensure_ascii=False)
    encoded_markers = json.dumps(list(challenge_markers), ensure_ascii=False)
    marker = json.dumps(result_marker)
    unsafe_json = json.dumps(unsafe_marker)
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
    task_space_setup = _render_task_space_setup(encoded_name, space_id_expr=space_id)
    return f"""{_JS_PUBLIC_URL_HELPERS}
const CHALLENGE_MARKERS = {encoded_markers};
{task_space_setup}
const pages = await task.pages();
const page = pages[0] ?? await task.adopt((await task.tabs())[0].page);
const ACTIONS = {encoded_actions};
const TARGET_URL = {encoded_url};
const actionOutputs = [];
const observedNavUrls = [];
let blockedUnsafeError = null;
let keepForHandoff = false;
const pageCtx = typeof page.context === "function" ? page.context() : null;
const routeTarget = pageCtx && typeof pageCtx.route === "function" ? pageCtx : page;
if (typeof routeTarget.route === "function") {{
  await routeTarget.route("**/*", async (route) => {{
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
if (typeof routeTarget.on === "function") {{
  routeTarget.on("request", (req) => {{
    const isNav = typeof req.isNavigationRequest === "function" ? req.isNavigationRequest() : false;
    const rType = typeof req.resourceType === "function" ? req.resourceType() : "";
    if (!isNav && rType !== "document") return;
    const reqUrl = typeof req.url === "function" ? req.url() : String(req.url ?? "");
    if (reqUrl) observedNavUrls.push(reqUrl);
  }});
}}
async function assertSafeState() {{
  if (blockedUnsafeError) throw blockedUnsafeError;
  while (observedNavUrls.length > 0) {{
    assertPublicPageUrl(observedNavUrls.shift());
  }}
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
  }} else {{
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
  await assertSafeState();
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
    console.log({unsafe_json} + JSON.stringify({{
      taskSpaceId: task.spaceId,
      detail: String(unsafeErr.message || unsafeErr),
    }}));
  }}
  throw err;
}} finally {{
  {close_in_finally}
}}
"""
