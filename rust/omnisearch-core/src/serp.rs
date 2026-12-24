use std::collections::HashSet;
use std::sync::LazyLock;

use regex::Regex;
use scraper::{ElementRef, Html, Selector};
use serde_json::{json, Map, Value};

use crate::rpc::{req_str, RpcError};
use crate::url_util::{get_query_param, get_query_params_all, split_url_strict, url_join};

static META_DELAY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^\s*(\d+(?:\.\d+)?)\s*;").unwrap());
static META_URL_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"(?i)url\s*=\s*['"]?([^'"\s;>]+)"#).unwrap());
static JS_REFRESH_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r#"(?i)<meta[^>]+http-equiv=["']?refresh["']?[^>]+content=["'][^"']*url=([^"'\s>]+)"#,
    )
    .unwrap()
});
static JS_LOC_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?i)(?:window\.location(?:\.href)?|location\.href)\s*=\s*["']([^"']+)["']"#)
        .unwrap()
});
static JS_REPLACE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"(?i)location\.replace\(\s*["']([^"']+)["']\s*\)"#).unwrap());
static JS_REDIRECT_KEY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"(?i)["']redirectUrl["']\s*:\s*["']([^"']+)["']"#).unwrap());

fn sel(s: &str) -> Selector {
    Selector::parse(s).expect("valid static CSS selector")
}

fn join_itertext(el: ElementRef<'_>) -> String {
    el.text().collect::<Vec<_>>().join(" ").trim().to_string()
}

fn is_google_search_host(hostname: Option<&str>) -> bool {
    let host = hostname.unwrap_or("").to_ascii_lowercase();
    let trimmed = host.trim_end_matches('.');
    trimmed == "google.com" || trimmed.starts_with("www.google.")
}

fn extract_google_ping_target(ping: &str) -> Option<String> {
    if ping.is_empty() {
        return None;
    }
    for token in ping.split_whitespace() {
        if let Some(parts) = split_url_strict(token) {
            for key in ["url", "q"] {
                for candidate in get_query_params_all(&parts.query, key) {
                    if let Some(cp) = split_url_strict(&candidate) {
                        if matches!(cp.scheme.as_str(), "http" | "https")
                            && !is_google_search_host(cp.hostname.as_deref())
                        {
                            return Some(candidate);
                        }
                    }
                }
            }
        }
    }
    None
}

fn unwrap_google_url(candidate: &str) -> String {
    if let Some(parts) = split_url_strict(candidate) {
        if parts.path == "/url" && !parts.query.is_empty() {
            if let Some(u) =
                get_query_param(&parts.query, "q").or_else(|| get_query_param(&parts.query, "url"))
            {
                if !u.is_empty() {
                    return u;
                }
            }
        }
    }
    candidate.to_string()
}

fn make_record(
    title: String,
    url: String,
    snippet: Option<String>,
    ext_name: Option<&str>,
    ext_id: Option<String>,
) -> Value {
    let mut map = Map::new();
    map.insert("title".to_string(), Value::String(title));
    map.insert("url".to_string(), Value::String(url));
    if let Some(s) = snippet {
        map.insert("snippet".to_string(), Value::String(s));
    }
    if let (Some(k), Some(v)) = (ext_name, ext_id) {
        map.insert("external_id_name".to_string(), Value::String(k.to_string()));
        map.insert("external_id".to_string(), Value::String(v));
    }
    Value::Object(map)
}

fn has_class(el: ElementRef<'_>, name: &str) -> bool {
    el.value()
        .attr("class")
        .is_some_and(|c| c.split_whitespace().any(|t| t == name))
}

fn extract_google_snippet(anchor: ElementRef<'_>, title: &str) -> String {
    let snippet_sel = sel(
        r#"div.VwiC3b, span.aCOpRe, [data-sncf], [data-content-feature="1"], .MUxGbd.yDYNvb, div[style*="-webkit-line-clamp"]"#,
    );
    let h3_sel = sel("h3");
    let heading_sel = sel(r#"[role="heading"]"#);

    let mut cur = *anchor;
    for _ in 0..7 {
        let prev_id = cur.id();
        let Some(parent) = cur.parent() else {
            break;
        };
        let Some(p_el) = ElementRef::wrap(parent) else {
            break;
        };
        cur = parent;
        let is_card = has_class(p_el, "g")
            || has_class(p_el, "MjjYud")
            || has_class(p_el, "tF2Cxc")
            || has_class(p_el, "N54PNb")
            || has_class(p_el, "kvH3mc")
            || p_el.value().attr("data-snc").is_some()
            || p_el.value().attr("data-hveid").is_some();
        for sn in p_el.select(&snippet_sel) {
            let text = join_itertext(sn);
            if !text.is_empty() && text != title {
                return text;
            }
        }
        if is_card {
            for child in p_el.children() {
                if child.id() == prev_id {
                    continue;
                }
                if let Some(c_el) = ElementRef::wrap(child) {
                    if c_el.value().name() != "div" {
                        continue;
                    }
                    if c_el.select(&h3_sel).next().is_some()
                        || c_el.select(&heading_sel).next().is_some()
                    {
                        continue;
                    }
                    let text = join_itertext(c_el);
                    if !text.is_empty() && text != title {
                        return text;
                    }
                }
            }
            break;
        }
    }
    String::new()
}

fn parse_google(source: &str) -> Vec<Value> {
    let doc = Html::parse_document(source);
    let a_sel = sel("a");
    let a_ved_sel = sel("a[data-ved]");
    let h3_sel = sel("h3");
    let heading_sel = sel(r#"[role="heading"]"#);

    let mut anchors: Vec<ElementRef<'_>> = doc
        .select(&a_sel)
        .filter(|a| a.select(&h3_sel).next().is_some())
        .collect();
    anchors.extend(
        doc.select(&a_ved_sel)
            .filter(|a| a.select(&heading_sel).next().is_some()),
    );

    let mut seen = HashSet::new();
    let mut records = Vec::new();
    for anchor in anchors {
        if !seen.insert(anchor.id()) {
            continue;
        }
        let mut href = anchor.value().attr("href").unwrap_or("").to_string();
        if href.starts_with("/url?") {
            if let Some(p) = split_url_strict(&href) {
                href = get_query_param(&p.query, "q")
                    .or_else(|| get_query_param(&p.query, "url"))
                    .unwrap_or_default();
            }
        }
        if href.starts_with("/goto?") {
            if let Some(ping_target) =
                extract_google_ping_target(anchor.value().attr("ping").unwrap_or(""))
            {
                href = ping_target;
            }
        }
        let is_google_redirect = href.starts_with("/goto?");
        if !is_google_redirect {
            let Some(parsed) = split_url_strict(&href) else {
                continue;
            };
            if !matches!(parsed.scheme.as_str(), "http" | "https")
                || is_google_search_host(parsed.hostname.as_deref())
            {
                continue;
            }
        }
        let title = if let Some(h3) = anchor.select(&h3_sel).next() {
            join_itertext(h3)
        } else if let Some(hd) = anchor.select(&heading_sel).next() {
            join_itertext(hd)
        } else {
            String::new()
        };
        if title.is_empty() {
            continue;
        }
        let snippet = extract_google_snippet(anchor, &title);
        let opt_snippet = if snippet.is_empty() {
            None
        } else {
            Some(snippet)
        };
        records.push(make_record(title, href, opt_snippet, None, None));
    }
    records
}

fn parse_duckduckgo(source: &str) -> Vec<Value> {
    let doc = Html::parse_document(source);
    let anchor_sel = sel(r#"[data-testid="result-title-a"], a.result__a, a.result-link"#);
    let snippet_sel =
        sel(r#".result__snippet, [data-result="snippet"], [data-testid="result-snippet"]"#);
    let mut records = Vec::new();
    for anchor in doc.select(&anchor_sel) {
        let mut href = anchor.value().attr("href").unwrap_or("").to_string();
        if href.contains("uddg=") {
            if let Some(p) = split_url_strict(&href) {
                if let Some(u) = get_query_param(&p.query, "uddg") {
                    href = u;
                }
            } else if let Some((_, after)) = href.split_once('?') {
                if let Some(u) = get_query_param(after, "uddg") {
                    href = u;
                }
            }
        }
        let title = join_itertext(anchor);
        let mut container = anchor.parent().and_then(ElementRef::wrap);
        while let Some(el) = container {
            let class = el.value().attr("class").unwrap_or("");
            if el.value().name() == "article" || class.contains("result") {
                break;
            }
            container = el.parent().and_then(ElementRef::wrap);
        }
        let snippet = container
            .and_then(|c| c.select(&snippet_sel).next())
            .map(join_itertext)
            .unwrap_or_default();
        if !title.is_empty() && (href.starts_with("http://") || href.starts_with("https://")) {
            records.push(make_record(title, href, Some(snippet), None, None));
        }
    }
    records
}

fn parse_google_scholar(source: &str) -> Vec<Value> {
    let doc = Html::parse_document(source);
    let ri_sel = sel(".gs_ri");
    let a_sel = sel(".gs_rt a");
    let rs_sel = sel(".gs_rs");
    let mut records = Vec::new();
    for result in doc.select(&ri_sel) {
        let Some(anchor) = result.select(&a_sel).next() else {
            continue;
        };
        let title = join_itertext(anchor);
        let href = anchor.value().attr("href").unwrap_or("").to_string();
        let snippet = result
            .select(&rs_sel)
            .next()
            .map(join_itertext)
            .unwrap_or_default();
        if !title.is_empty() && (href.starts_with("http://") || href.starts_with("https://")) {
            records.push(make_record(title, href, Some(snippet), None, None));
        }
    }
    records
}

fn fragment_text(value: &str) -> String {
    if value.is_empty() {
        return String::new();
    }
    let frag = Html::parse_fragment(&format!("<div>{value}</div>"));
    frag.root_element()
        .text()
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn parse_google_patents(source: &str) -> Vec<Value> {
    let mut json_source = source.trim_start().to_string();
    let preview_len = json_source.floor_char_boundary(200);
    if !json_source.starts_with('{') && !json_source[..preview_len].contains("application/json") {
        let doc = Html::parse_document(source);
        let extracted = doc
            .root_element()
            .text()
            .collect::<String>()
            .trim()
            .to_string();
        if extracted.starts_with('{') {
            json_source = extracted;
        }
    }
    if json_source.starts_with('{') {
        let payload: Value = serde_json::from_str(&json_source).unwrap_or_else(|_| json!({}));
        let mut records = Vec::new();
        if let Some(clusters) = payload
            .get("results")
            .and_then(|r| r.get("cluster"))
            .and_then(Value::as_array)
        {
            for cluster in clusters {
                if let Some(results) = cluster.get("result").and_then(Value::as_array) {
                    for result in results {
                        let data_result = result.get("id").and_then(Value::as_str).unwrap_or("");
                        if !data_result.starts_with("patent/") {
                            continue;
                        }
                        let patent_id = data_result.split('/').nth(1).unwrap_or("");
                        let patent = result.get("patent").and_then(Value::as_object);
                        let raw_title = patent
                            .and_then(|p| p.get("title"))
                            .and_then(Value::as_str)
                            .unwrap_or("");
                        let title = fragment_text(raw_title);
                        if title.is_empty() {
                            continue;
                        }
                        let raw_snippet = patent
                            .and_then(|p| p.get("snippet"))
                            .and_then(Value::as_str)
                            .unwrap_or("");
                        let snippet = fragment_text(raw_snippet);
                        records.push(make_record(
                            title,
                            format!("https://patents.google.com/{data_result}"),
                            Some(snippet),
                            Some("patent"),
                            Some(patent_id.to_string()),
                        ));
                    }
                }
            }
        }
        return records;
    }

    let doc = Html::parse_document(source);
    let item_sel = sel("search-result-item");
    let state_sel = sel("state-modifier[data-result]");
    let h3_sel = sel("h3");
    let raw_sel = sel("div.abstract raw-html");
    let mut records = Vec::new();
    for item in doc.select(&item_sel) {
        let (Some(state), Some(title_el)) =
            (item.select(&state_sel).next(), item.select(&h3_sel).next())
        else {
            continue;
        };
        let data_result = state.value().attr("data-result").unwrap_or("");
        if !data_result.starts_with("patent/") {
            continue;
        }
        let patent_id = data_result.split('/').nth(1).unwrap_or("");
        let snippet = item
            .select(&raw_sel)
            .last()
            .map(join_itertext)
            .unwrap_or_default();
        records.push(make_record(
            join_itertext(title_el),
            format!("https://patents.google.com/{data_result}"),
            Some(snippet),
            Some("patent"),
            Some(patent_id.to_string()),
        ));
    }
    records
}

fn parse_brave(source: &str) -> Vec<Value> {
    let doc = Html::parse_document(source);
    let selectors = [
        r#"[data-type="web"] a[href]"#,
        ".snippet a[href]",
        ".result a[href]",
        r#"a[data-testid="result-title-a"]"#,
    ];
    let title_sel = sel("h2, h3, .title");
    let desc_sel = sel(r#".description, [class*="snippet-description"]"#);
    let mut records = Vec::new();
    for s in selectors {
        let anchor_sel = sel(s);
        for anchor in doc.select(&anchor_sel) {
            let href = anchor.value().attr("href").unwrap_or("");
            let Some(parsed) = split_url_strict(href) else {
                continue;
            };
            if !matches!(parsed.scheme.as_str(), "http" | "https")
                || parsed.netloc.ends_with("brave.com")
            {
                continue;
            }
            let title = if let Some(tn) = anchor.select(&title_sel).next() {
                join_itertext(tn)
            } else {
                join_itertext(anchor)
            };
            if title.is_empty() {
                continue;
            }
            let mut container = Some(anchor);
            for _ in 0..4 {
                let Some(c) = container else {
                    break;
                };
                if c.value().attr("class").unwrap_or("").contains("snippet") {
                    break;
                }
                container = c.parent().and_then(ElementRef::wrap);
            }
            let snippet = container
                .and_then(|c| c.select(&desc_sel).next())
                .map(join_itertext)
                .unwrap_or_default();
            records.push(make_record(
                title,
                href.to_string(),
                Some(snippet),
                None,
                None,
            ));
        }
    }
    records
}

fn parse_reddit(source: &str) -> Vec<Value> {
    let doc = Html::parse_document(source);
    let anchor_sel = sel(r#"a[href*="/comments/"], a.result__a"#);
    let mut records = Vec::new();
    for anchor in doc.select(&anchor_sel) {
        let mut href = anchor.value().attr("href").unwrap_or("").to_string();
        if href.contains("uddg=") {
            if let Some((_, after)) = href.split_once('?') {
                if let Some(u) = get_query_param(after, "uddg") {
                    href = u;
                }
            }
        }
        if href.starts_with('/') {
            href = format!("https://www.reddit.com{href}");
        }
        let Some(parsed) = split_url_strict(&href) else {
            continue;
        };
        if !parsed.netloc.contains("reddit.com") || !parsed.path.contains("/comments/") {
            continue;
        }
        let title = join_itertext(anchor);
        if title.is_empty() {
            continue;
        }
        records.push(make_record(title, href, Some(String::new()), None, None));
    }
    records
}

fn parse_x(source: &str) -> Vec<Value> {
    let doc = Html::parse_document(source);
    let article_sel = sel(r#"article[data-testid="tweet"]"#);
    let status_sel = sel(r#"a[href*="/status/"]"#);
    let text_sel = sel(r#"[data-testid="tweetText"]"#);
    let mut records = Vec::new();

    for article in doc.select(&article_sel) {
        let Some(status_link) = article.select(&status_sel).next() else {
            continue;
        };
        let mut href = status_link.value().attr("href").unwrap_or("").to_string();
        let text = article
            .select(&text_sel)
            .next()
            .map(join_itertext)
            .unwrap_or_default();
        let username = if href.starts_with('/') {
            href.split('/').nth(1).unwrap_or("x").to_string()
        } else {
            "x".to_string()
        };
        if href.starts_with('/') {
            href = format!("https://x.com{href}");
        }
        if href.starts_with("https://x.com/") {
            let short_text: String = text.chars().take(140).collect();
            let title = if short_text.is_empty() {
                format!("@{username}: X post")
            } else {
                format!("@{username}: {short_text}")
            };
            let post_id = href.rsplit('/').next().unwrap_or("").to_string();
            records.push(make_record(
                title,
                href,
                Some(text),
                Some("x_post_id"),
                Some(post_id),
            ));
        }
    }
    if !records.is_empty() {
        return records;
    }

    let a_sel = sel("a");
    let h3_sel = sel("h3");
    for anchor in doc.select(&a_sel) {
        let Some(h3) = anchor.select(&h3_sel).next() else {
            continue;
        };
        let mut href = anchor.value().attr("href").unwrap_or("").to_string();
        if href.starts_with("/url?") {
            if let Some(p) = split_url_strict(&href) {
                href = get_query_param(&p.query, "q").unwrap_or_default();
            }
        }
        if href.contains("uddg=") {
            if let Some((_, after)) = href.split_once('?') {
                if let Some(u) = get_query_param(after, "uddg") {
                    href = u;
                }
            }
        }
        let Some(parsed) = split_url_strict(&href) else {
            continue;
        };
        let host = parsed.netloc.strip_prefix("www.").unwrap_or(&parsed.netloc);
        if !matches!(host, "x.com" | "twitter.com") || !parsed.path.contains("/status/") {
            continue;
        }
        let title_text = join_itertext(h3);
        let title = if title_text.is_empty() {
            "X post".to_string()
        } else {
            title_text
        };
        let post_id = parsed.path.rsplit('/').next().unwrap_or("").to_string();
        records.push(make_record(
            title,
            href,
            Some(String::new()),
            Some("x_post_id"),
            Some(post_id),
        ));
    }
    records
}

fn parse_youtube(source: &str) -> Vec<Value> {
    let doc = Html::parse_document(source);
    let yt_sel = sel(r#"a#video-title[href*="watch?v="], a[href*="/watch?v="]"#);
    let a_sel = sel("a");
    let h3_sel = sel("h3");
    let mut anchors: Vec<ElementRef<'_>> = doc.select(&yt_sel).collect();
    anchors.extend(
        doc.select(&a_sel)
            .filter(|a| a.select(&h3_sel).next().is_some()),
    );

    let mut records = Vec::new();
    for anchor in anchors {
        let mut href = anchor.value().attr("href").unwrap_or("").to_string();
        if href.starts_with("/url?") {
            if let Some(p) = split_url_strict(&href) {
                href = get_query_param(&p.query, "q").unwrap_or_default();
            }
        }
        if href.contains("uddg=") {
            if let Some((_, after)) = href.split_once('?') {
                if let Some(u) = get_query_param(after, "uddg") {
                    href = u;
                }
            }
        }
        if href.starts_with('/') {
            href = format!("https://www.youtube.com{href}");
        }
        let Some(parsed) = split_url_strict(&href) else {
            continue;
        };
        if !parsed.netloc.contains("youtube.com") || !parsed.path.contains("/watch") {
            continue;
        }
        let title = match anchor.value().attr("title").filter(|t| !t.is_empty()) {
            Some(t) => t.trim().to_string(),
            None => join_itertext(anchor),
        };
        if !title.is_empty() && href.contains("watch?v=") {
            let video_id = get_query_param(&parsed.query, "v").unwrap_or_default();
            records.push(make_record(
                title,
                href,
                Some(String::new()),
                Some("youtube_video_id"),
                Some(video_id),
            ));
        }
    }
    records
}

pub fn parse_serp(source_id: &str, html: &str) -> Result<Vec<Value>, RpcError> {
    let records = match source_id {
        "google" => parse_google(html),
        "duckduckgo" => parse_duckduckgo(html),
        "google_scholar" => parse_google_scholar(html),
        "google_patents" => parse_google_patents(html),
        "brave" => parse_brave(html),
        "reddit" => parse_reddit(html),
        "x" => parse_x(html),
        "youtube" => parse_youtube(html),
        other => {
            return Err(RpcError::value_error(format!(
                "unsupported serp source_id: {other}"
            )));
        }
    };
    Ok(records)
}

pub fn extract_google_redirect(
    body: &str,
    base_url: &str,
    allow_internal_hop: bool,
) -> (Option<String>, f64) {
    let text = html_escape::decode_html_entities(body).into_owned();
    let mut redirect_candidates: Vec<(String, f64)> = Vec::new();
    let mut anchor_candidates: Vec<String> = Vec::new();

    let doc = Html::parse_document(body);
    let meta_sel = sel("meta[content]");
    for meta in doc.select(&meta_sel) {
        if !meta
            .value()
            .attr("http-equiv")
            .is_some_and(|v| v.trim().eq_ignore_ascii_case("refresh"))
        {
            continue;
        }
        let content = meta.value().attr("content").unwrap_or("").trim();
        let delay = META_DELAY_RE
            .captures(content)
            .and_then(|c| c.get(1)?.as_str().parse::<f64>().ok())
            .unwrap_or(0.0);
        if let Some(caps) = META_URL_RE.captures(content) {
            let unescaped = html_escape::decode_html_entities(caps.get(1).unwrap().as_str());
            if let Some(joined) = url_join(base_url, &unescaped) {
                redirect_candidates.push((joined, delay));
            }
        }
    }
    let a_sel = sel("a[href]");
    for anchor in doc.select(&a_sel) {
        let href = anchor.value().attr("href").unwrap_or("").trim();
        if !href.is_empty() {
            if let Some(joined) = url_join(base_url, href) {
                anchor_candidates.push(joined);
            }
        }
    }

    for re in [
        &*JS_REFRESH_RE,
        &*JS_LOC_RE,
        &*JS_REPLACE_RE,
        &*JS_REDIRECT_KEY_RE,
    ] {
        for caps in re.captures_iter(&text) {
            let cleaned = caps
                .get(1)
                .unwrap()
                .as_str()
                .replace("\\/", "/")
                .replace("\\u0026", "&")
                .replace("\\x26", "&");
            if let Some(joined) = url_join(base_url, &cleaned) {
                redirect_candidates.push((joined, 0.0));
            }
        }
    }

    let mut combined: Vec<(String, f64)> = redirect_candidates.clone();
    for a in anchor_candidates {
        combined.push((a, 0.0));
    }

    for (raw_candidate, _) in combined {
        let candidate = unwrap_google_url(&raw_candidate);
        if let Some(parsed) = split_url_strict(&candidate) {
            if matches!(parsed.scheme.as_str(), "http" | "https")
                && !is_google_search_host(parsed.hostname.as_deref())
            {
                return (Some(candidate), 0.0);
            }
        }
    }

    if allow_internal_hop {
        for (raw_candidate, delay) in redirect_candidates {
            if let Some(parsed) = split_url_strict(&raw_candidate) {
                if matches!(parsed.scheme.as_str(), "http" | "https")
                    && is_google_search_host(parsed.hostname.as_deref())
                    && (parsed.path.starts_with("/goto") || parsed.path.starts_with("/url"))
                    && raw_candidate != base_url
                {
                    return (Some(raw_candidate), delay.clamp(0.0, 4.0));
                }
            }
        }
    }

    (None, 0.0)
}

pub fn rpc_parse_serp(params: &Value) -> Result<Value, RpcError> {
    let source_id = req_str(params, "source_id")?;
    let html = req_str(params, "html")?;
    let records = parse_serp(source_id, html)?;
    Ok(json!({ "records": records }))
}

pub fn rpc_extract_google_redirect(params: &Value) -> Result<Value, RpcError> {
    let body = req_str(params, "body")?;
    let base_url = req_str(params, "base_url")?;
    let allow_internal_hop = params
        .get("allow_internal_hop")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let (url, delay_seconds) = extract_google_redirect(body, base_url, allow_internal_hop);
    Ok(json!({ "url": url, "delay_seconds": delay_seconds }))
}

#[test]
fn patents_preview_handles_multibyte_boundary() {
    let html = format!("<html>{}</html>", "中".repeat(100));
    assert!(parse_google_patents(&html).is_empty());
}
