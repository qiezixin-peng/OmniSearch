package fetchers

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/google/uuid"

	"omnisearch/internal/jobobject"
	"omnisearch/internal/security"
)

const (
	egoResultMarker = "OMNISEARCH_EGO_RESULT:"
	egoUnsafeMarker = "OMNISEARCH_EGO_UNSAFE_URL:"
)

type EgoBrowserFetcher struct {
	scriptRoot string
	executable string
	job        *jobobject.Job
}

func NewEgoBrowserFetcher(scriptRoot, executable string, job *jobobject.Job) *EgoBrowserFetcher {
	if executable == "" {
		if p, err := exec.LookPath("ego-browser"); err == nil {
			executable = p
		} else {
			executable = "ego-browser"
		}
	}
	return &EgoBrowserFetcher{
		scriptRoot: scriptRoot,
		executable: executable,
		job:        job,
	}
}

func (e *EgoBrowserFetcher) Available() bool {
	if e == nil {
		return false
	}
	if _, err := os.Stat(e.executable); err == nil {
		return true
	}
	_, err := exec.LookPath(e.executable)
	return err == nil
}

func (e *EgoBrowserFetcher) Fetch(ctx context.Context, req FetchRequest) (FetchedDocument, error) {
	if err := os.MkdirAll(e.scriptRoot, 0o755); err != nil {
		return FetchedDocument{}, err
	}
	scriptPath := filepath.Join(e.scriptRoot, fmt.Sprintf("fetch-%s.mjs", uuid.NewString()))
	script := renderEgoFetchScript(req)
	if err := os.WriteFile(scriptPath, []byte(script), 0o644); err != nil {
		return FetchedDocument{}, err
	}
	defer os.Remove(scriptPath)

	output, err := e.runScript(ctx, scriptPath, req.TimeoutMS)
	if err != nil {
		return FetchedDocument{}, err
	}
	payload, err := parseEgoOutput(output)
	if err != nil {
		return FetchedDocument{}, err
	}
	finalURL, _ := payload["finalUrl"].(string)
	if finalURL == "" {
		finalURL = req.URL
	}
	ct, _ := payload["contentType"].(string)
	htmlStr, _ := payload["html"].(string)
	textStr, _ := payload["text"].(string)
	title, _ := payload["title"].(string)
	return FetchedDocument{
		URL:         req.URL,
		FinalURL:    finalURL,
		Mode:        ModeEgoBrowser,
		StatusCode:  200,
		ContentType: ct,
		Markdown:    textStr,
		RawHTML:     htmlStr,
		FetchedAt:   time.Now().UTC(),
		Metadata: map[string]any{
			"engine":        "ego-browser",
			"task_space_id": payload["taskSpaceId"],
			"title":         title,
		},
	}, nil
}

func (e *EgoBrowserFetcher) Interact(ctx context.Context, rawURL string, actions []map[string]any, taskSpaceID *int, taskName string, timeoutMS int, keepSession, closeSession bool, challengeMarkers []string) (map[string]any, error) {
	if err := os.MkdirAll(e.scriptRoot, 0o755); err != nil {
		return nil, err
	}
	scriptPath := filepath.Join(e.scriptRoot, fmt.Sprintf("interact-%s.mjs", uuid.NewString()))
	script := renderEgoInteractScript(rawURL, actions, taskSpaceID, taskName, timeoutMS, keepSession, closeSession, challengeMarkers)
	if err := os.WriteFile(scriptPath, []byte(script), 0o644); err != nil {
		return nil, err
	}
	defer os.Remove(scriptPath)

	output, err := e.runScript(ctx, scriptPath, timeoutMS)
	if err != nil {
		if perr := checkEgoUnsafeMarker(output); perr != nil {
			return nil, perr
		}
		return nil, err
	}
	return parseEgoOutput(output)
}

func (e *EgoBrowserFetcher) runScript(ctx context.Context, scriptPath string, timeoutMS int) (string, error) {
	absPath, _ := filepath.Abs(scriptPath)
	fileURI := (&url.URL{Scheme: "file", Path: "/" + strings.TrimLeft(filepath.ToSlash(absPath), "/")}).String()
	uriJSON, _ := json.Marshal(fileURI)
	entry := fmt.Sprintf("await import(%s)", string(uriJSON))
	dur := time.Duration(timeoutMS)*time.Millisecond + 30*time.Second
	if dur < 30*time.Second {
		dur = 30 * time.Second
	}
	runCtx, cancel := context.WithTimeout(ctx, dur)
	defer cancel()
	cmd := exec.CommandContext(runCtx, e.executable, "nodejs", "-e", entry)
	jobobject.HideConsole(cmd)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("ego-browser start failed: %w", err)
	}
	if e.job != nil {
		_ = e.job.AssignCmd(cmd)
	}
	err := cmd.Wait()
	combined := stdout.String() + "\n" + stderr.String()
	if err != nil {
		return combined, fmt.Errorf("ego-browser failed: %s (%w)", strings.TrimSpace(stderr.String()), err)
	}
	return combined, nil
}

func checkEgoUnsafeMarker(output string) error {
	lines := strings.Split(output, "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		line := strings.TrimSpace(lines[i])
		if strings.HasPrefix(line, egoUnsafeMarker) {
			var p struct {
				Detail string `json:"detail"`
			}
			_ = json.Unmarshal([]byte(strings.TrimPrefix(line, egoUnsafeMarker)), &p)
			if p.Detail == "" {
				p.Detail = "unsafe URL during ego-browser interaction"
			}
			return &security.UnsafeURLError{Message: p.Detail}
		}
	}
	return nil
}

func parseEgoOutput(output string) (map[string]any, error) {
	if err := checkEgoUnsafeMarker(output); err != nil {
		return nil, err
	}
	lines := strings.Split(output, "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		line := strings.TrimSpace(lines[i])
		if strings.HasPrefix(line, egoResultMarker) {
			var payload map[string]any
			if err := json.Unmarshal([]byte(strings.TrimPrefix(line, egoResultMarker)), &payload); err != nil {
				return nil, err
			}
			return payload, nil
		}
	}
	return nil, errors.New("ego-browser returned no OmniSearch result payload")
}

func renderEgoTaskSpaceSetup(taskName string, spaceID *int) string {
	spaceExpr := "null"
	if spaceID != nil {
		spaceExpr = fmt.Sprintf("%d", *spaceID)
	}
	nameJSON, _ := json.Marshal(taskName)
	return fmt.Sprintf(`const SPACE_ID = %s;
async function _openTaskSpace(name) {
  if (typeof createTaskSpace !== "function") return await taskSpace(name);
  try { return await createTaskSpace(name); }
  catch (err) {
    if ((err?.code ?? "") + " " + (err?.message ?? "") + " " + err).includes("EGO_TASK_SPACE_NAME_IN_USE") {
      return await createTaskSpace(name + " " + Date.now() + "-" + Math.random().toString(36).slice(2, 6));
    }
    throw err;
  }
}
const entry = SPACE_ID === null ? undefined : (await listTaskSpaces()).find((item) => item.id === SPACE_ID);
const task = !entry ? await _openTaskSpace(%s)
  : entry.ownership === "user" ? await claimTaskSpace(SPACE_ID)
  : entry.ownership === "agentDelegatedToUser" ? await takeOverTaskSpace(SPACE_ID)
  : (typeof useTaskSpace === "function" ? await useTaskSpace(SPACE_ID) : await taskSpace(SPACE_ID));`, spaceExpr, string(nameJSON))
}

func renderEgoFetchScript(req FetchRequest) string {
	taskName := req.EgoTaskName
	if taskName == "" {
		taskName = "OmniSearch acquisition"
	}
	urlJSON, _ := json.Marshal(req.URL)
	waitSelJSON := "null"
	if req.WaitSelector != "" {
		b, _ := json.Marshal(req.WaitSelector)
		waitSelJSON = string(b)
	}
	timeout := req.TimeoutMS
	if timeout <= 0 {
		timeout = 15000
	}
	markerJSON, _ := json.Marshal(egoResultMarker)
	return fmt.Sprintf(`%s
const pages = await task.pages();
const page = pages[0] ?? await task.adopt((await task.tabs())[0].page);
try {
  const targetUrl = new URL(%s);
  const deadline = Date.now() + %d;
  try { await page.goto(targetUrl.href, { timeout: %d }); }
  catch (error) {
    const currentUrl = new URL(await page.url());
    const readyState = await page.evaluate(() => document.readyState);
    const sameSearch = currentUrl.origin === targetUrl.origin && currentUrl.pathname === targetUrl.pathname && currentUrl.searchParams.get("q") === targetUrl.searchParams.get("q");
    if (!sameSearch || readyState === "loading") throw error;
  }
  await page.waitForLoadState("domcontentloaded");
  if (%s !== null) {
    const remaining = Math.max(500, deadline - Date.now());
    try { await page.waitForSelector(%s, { timeout: remaining }); } catch {}
  }
  if (%d > 0) await page.waitForTimeout(%d);
  const content = await page.evaluate(() => {
    const root = document.querySelector("main, article") ?? document.body;
    return { finalUrl: location.href, title: document.title, contentType: document.contentType, html: root?.innerHTML ?? "", text: root?.innerText ?? "" };
  });
  console.log(%s + JSON.stringify({ ...content, taskSpaceId: task.spaceId }));
} finally {
  await task.finish({ keep: [] });
}
`, renderEgoTaskSpaceSetup(taskName, req.EgoTaskSpaceID), string(urlJSON), timeout, timeout, waitSelJSON, waitSelJSON, req.WaitAfterLoadMS, req.WaitAfterLoadMS, string(markerJSON))
}

func renderEgoInteractScript(rawURL string, actions []map[string]any, spaceID *int, taskName string, timeoutMS int, keepSession, closeSession bool, challengeMarkers []string) string {
	if taskName == "" {
		taskName = "OmniSearch interact"
	}
	urlJSON := "null"
	if rawURL != "" {
		b, _ := json.Marshal(rawURL)
		urlJSON = string(b)
	}
	actJSON, _ := json.Marshal(actions)
	if actions == nil {
		actJSON = []byte("[]")
	}
	markJSON, _ := json.Marshal(challengeMarkers)
	if challengeMarkers == nil {
		markJSON = []byte("[]")
	}
	resMarker, _ := json.Marshal(egoResultMarker)
	unsafeMarker, _ := json.Marshal(egoUnsafeMarker)
	fin := "await task.finish({ keep: [] });"
	closed := "true"
	if !closeSession && keepSession {
		fin = ""
		closed = "false"
	}
	return fmt.Sprintf(`function isPrivateIp4(host){const p=host.split(".");if(p.length!==4||!p.every(x=>/^\d+$/.test(x)))return false;const n=p.map(Number);if(n.some(x=>x<0||x>255))return true;const [a,b]=n;return a===0||a===10||a===127||(a===100&&b>=64&&b<=127)||(a===169&&b===254)||(a===172&&b>=16&&b<=31)||(a===192&&b===168)||(a===198&&(b===18||b===19))||a>=224;}
function isUnsafeHost(h){h=h.replace(/^\[|\]$/g,"").replace(/\.+$/,"").toLowerCase();if(!h||h==="localhost"||h.endsWith(".localhost")||h.endsWith(".local")||h.endsWith(".internal")||isPrivateIp4(h))return true;if(h.includes(":"))return h==="::"||h==="::1"||/^(fe[89ab]|f[cd]|ff|::ffff:)/.test(h);return !h.includes(".");}
function assertPublicPageUrl(u){if(!u||u==="about:blank")return;let p;try{p=new URL(u);}catch{throw Object.assign(new Error("OMNISEARCH_UNSAFE_URL: invalid URL"),{isUnsafeUrl:true});}if((p.protocol!=="http:"&&p.protocol!=="https:")||isUnsafeHost(p.hostname))throw Object.assign(new Error("OMNISEARCH_UNSAFE_URL: "+p.href),{isUnsafeUrl:true});}
%s
const pages = await task.pages();
const page = pages[0] ?? await task.adopt((await task.tabs())[0].page);
const outputs = [];
try {
  const startUrl = %s;
  if (startUrl !== null) { assertPublicPageUrl(startUrl); await page.goto(startUrl, { timeout: %d }); assertPublicPageUrl(await page.url()); }
  const actions = %s;
  for (let i = 0; i < actions.length; i++) {
    const a = actions[i];
    if (a.type === "click") { await page.click(a.selector); outputs.push({ index: i, type: "click", status: "ok" }); }
    else if (a.type === "fill") { await page.fill(a.selector, a.value ?? ""); outputs.push({ index: i, type: "fill", status: "ok" }); }
    else if (a.type === "press") { await page.keyboard.press(a.value ?? "Enter"); outputs.push({ index: i, type: "press", status: "ok" }); }
    else if (a.type === "wait_selector") { await page.waitForSelector(a.selector, { timeout: a.timeout_ms ?? 10000 }); outputs.push({ index: i, type: "wait_selector", status: "ok" }); }
    else if (a.type === "wait_ms") { await page.waitForTimeout(a.timeout_ms ?? 1000); outputs.push({ index: i, type: "wait_ms", status: "ok" }); }
    else if (a.type === "scroll") { const dy = a.delta_y ?? 600; await page.evaluate((y) => window.scrollBy(0, y), dy); outputs.push({ index: i, type: "scroll", status: "ok" }); }
    else if (a.type === "evaluate_text") { const txt = await page.evaluate((sel) => (document.querySelector(sel)?.innerText ?? "").slice(0, 8000), a.selector); outputs.push({ index: i, type: "evaluate_text", status: "ok", text: txt }); }
    assertPublicPageUrl(await page.url());
  }
  const content = await page.evaluate(() => ({ finalUrl: location.href, title: document.title, contentType: document.contentType, html: document.documentElement?.outerHTML ?? "", text: (document.querySelector("main, article") ?? document.body)?.innerText ?? "" }));
  assertPublicPageUrl(content.finalUrl);
  const markers = %s;
  const hay = (content.title + "\n" + content.text.slice(0, 2000)).toLowerCase();
  const handoff = markers.some((m) => hay.includes(m));
  console.log(%s + JSON.stringify({ ...content, actionOutputs: outputs, taskSpaceId: task.spaceId, closed: %s, handoffRequired: handoff }));
} catch (err) {
  if (err?.isUnsafeUrl) console.log(%s + JSON.stringify({ detail: String(err.message ?? err), taskSpaceId: task.spaceId }));
  throw err;
} finally {
  %s
}
`, renderEgoTaskSpaceSetup(taskName, spaceID), urlJSON, timeoutMS, string(actJSON), string(markJSON), string(resMarker), closed, string(unsafeMarker), fin)
}
