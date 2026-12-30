use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

use regex::Regex;
use serde_json::{json, Value};

use crate::query::HeuristicQueryAnalyzer;
use crate::rpc::{opt_str, req_str, RpcError};
use crate::url_util::{
    is_tracking_param, python_parse_qsl, python_unquote, python_urlencode, split_url_strict,
};

const NATIVE_SOURCE_HOSTS: &[(&str, &[&str])] = &[
    ("github", &["github.com"]),
    ("gitlab", &["gitlab.com"]),
    ("arxiv", &["arxiv.org"]),
    ("wikipedia", &["wikipedia.org"]),
    ("mdn", &["developer.mozilla.org"]),
    ("huggingface", &["huggingface.co"]),
    ("hacker_news", &["news.ycombinator.com"]),
    (
        "stack_exchange",
        &["stackoverflow.com", "stackexchange.com"],
    ),
    ("reddit", &["reddit.com"]),
    ("youtube", &["youtube.com", "youtu.be"]),
    ("x", &["x.com", "twitter.com"]),
    ("bluesky", &["bsky.app"]),
    ("bilibili", &["bilibili.com", "b23.tv"]),
    ("v2ex", &["v2ex.com"]),
    ("xiaohongshu", &["xiaohongshu.com", "xhslink.com"]),
    ("xueqiu", &["xueqiu.com"]),
];

const REPO_NATIVE_SOURCES: &[&str] = &["github", "gitlab", "huggingface"];
const REPO_STRUCTURAL_SEGMENTS: &[&str] = &[
    "blob",
    "tree",
    "issues",
    "pull",
    "pulls",
    "commits",
    "releases",
    "discussions",
    "main",
    "master",
    "head",
];
const STRUCTURAL_PATH_SEGMENTS: &[&str] = &[
    "abs",
    "pdf",
    "html",
    "wiki",
    "docs",
    "web",
    "en-us",
    "zh-cn",
    "questions",
    "tagged",
    "r",
    "comments",
    "watch",
    "orgs",
    "topics",
    "search",
];

static SITE_TOKEN_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"(?i)(^|[\s("'\[<])site:([^\s"')\]>]+)"#).unwrap());
static HOST_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z0-9.-]+\.[a-z]{2,}$").unwrap());
static COMMIT_SHA_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)^[0-9a-f]{7,40}$").unwrap());
static SCHEME_PREFIX_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)^https?://").unwrap());
static EXT_STRIP_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\.(?:git|pdf|html?)$").unwrap());
static ARXIV_VER_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)v\d+$").unwrap());
static ARXIV_PATH_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^/(?:abs|pdf)/((?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7}))").unwrap()
});

fn native_hosts_for(source_id: &str) -> &'static [&'static str] {
    NATIVE_SOURCE_HOSTS
        .iter()
        .find(|(id, _)| *id == source_id)
        .map(|(_, hosts)| *hosts)
        .unwrap_or(&[])
}

fn normalize_host(raw: &str) -> Option<String> {
    let cleaned = raw.trim().trim_matches(|c: char| {
        matches!(
            c,
            '"' | '\'' | '(' | ')' | '[' | ']' | '<' | '>' | '.' | ',' | ';' | ':'
        )
    });
    let no_scheme = SCHEME_PREFIX_RE.replace(cleaned, "");
    let host_port = no_scheme
        .split(['/', '?', '#'])
        .next()
        .unwrap_or("")
        .split(':')
        .next()
        .unwrap_or("");
    let host_clean = host_port
        .to_ascii_lowercase()
        .trim_start_matches(['*', '.'])
        .trim_end_matches('.')
        .to_string();
    if HOST_RE.is_match(&host_clean) {
        Some(host_clean)
    } else {
        None
    }
}

pub fn extract_site_hosts(query: &str, domain: Option<&str>) -> Vec<String> {
    let mut candidates: Vec<String> = SITE_TOKEN_RE
        .captures_iter(query)
        .filter_map(|c| c.get(2).map(|m| m.as_str().to_string()))
        .collect();
    if let Some(d) = domain.filter(|s| !s.is_empty()) {
        candidates.push(d.to_string());
    }
    let mut hosts = Vec::new();
    for raw in candidates {
        if let Some(host) = normalize_host(&raw) {
            if !hosts.contains(&host) {
                hosts.push(host);
            }
        }
    }
    hosts
}

pub fn select_default_sources(
    query: &str,
    configured_sources: Option<&HashSet<String>>,
    domain: Option<&str>,
) -> Vec<String> {
    let site_hosts = extract_site_hosts(query, domain);
    let mut chosen: Vec<String> = Vec::new();
    if !site_hosts.is_empty() {
        for (source_id, hosts) in NATIVE_SOURCE_HOSTS {
            let matched = site_hosts.iter().any(|h| {
                hosts
                    .iter()
                    .any(|nh| h == nh || h.ends_with(&format!(".{nh}")))
            });
            if matched && !chosen.contains(&source_id.to_string()) {
                chosen.push(source_id.to_string());
            }
        }
        for web in ["keenable", "google", "duckduckgo"] {
            if !chosen.contains(&web.to_string()) {
                chosen.push(web.to_string());
            }
        }
    } else {
        chosen.push("keenable".to_string());
        chosen.push("google".to_string());
        chosen.push("duckduckgo".to_string());
        let analyzer = HeuristicQueryAnalyzer;
        let cats = analyzer.categories(query);
        if analyzer.needs_code_sources(query) || cats.contains(&"code") {
            chosen.push("github".to_string());
        }
        if analyzer.needs_academic_sources(query) {
            for s in ["openalex", "crossref", "arxiv"] {
                chosen.push(s.to_string());
            }
        }
    }
    if let Some(cfg) = configured_sources {
        if !cfg.is_empty() {
            let filtered: Vec<String> =
                chosen.into_iter().filter(|sid| cfg.contains(sid)).collect();
            if filtered.is_empty() {
                let mut sorted: Vec<String> = cfg.iter().cloned().collect();
                sorted.sort();
                return sorted;
            }
            return filtered;
        }
    }
    chosen
}

fn format_repo_segments(segments: &[String], source_id: &str) -> String {
    let (head, tail): (String, &[String]) = if source_id == "huggingface"
        && segments.len() >= 3
        && matches!(
            segments[0].to_ascii_lowercase().as_str(),
            "datasets" | "spaces"
        ) {
        (format!("{}/{}", segments[1], segments[2]), &segments[3..])
    } else if segments.len() >= 2
        && !matches!(
            segments[0].to_ascii_lowercase().as_str(),
            "orgs" | "topics" | "search"
        )
    {
        (format!("{}/{}", segments[0], segments[1]), &segments[2..])
    } else {
        let filtered: Vec<&str> = segments
            .iter()
            .map(String::as_str)
            .filter(|s| !STRUCTURAL_PATH_SEGMENTS.contains(&s.to_ascii_lowercase().as_str()))
            .collect();
        return if filtered.is_empty() {
            segments.join(" ")
        } else {
            filtered.join(" ")
        };
    };
    let mut parts = vec![head];
    for seg in tail {
        let low = seg.to_ascii_lowercase();
        if !REPO_STRUCTURAL_SEGMENTS.contains(&low.as_str()) && !COMMIT_SHA_RE.is_match(seg) {
            parts.push(seg.clone());
        }
    }
    parts.join(" ")
}

pub fn rewrite_native_query(query: &str, source_id: &str) -> String {
    if !query.to_lowercase().contains("site:") {
        return query.to_string();
    }
    let native_hosts = native_hosts_for(source_id);
    let replaced = SITE_TOKEN_RE.replace_all(query, |caps: &regex::Captures<'_>| {
        let prefix = caps.get(1).unwrap().as_str();
        let raw_target = caps.get(2).unwrap().as_str();
        let cleaned = raw_target.trim().trim_matches(|c: char| {
            matches!(
                c,
                '"' | '\'' | '(' | ')' | '[' | ']' | '<' | '>' | '.' | ',' | ';' | ':'
            )
        });
        let no_scheme = SCHEME_PREFIX_RE.replace(cleaned, "");
        let host_and_path = no_scheme
            .split(['?', '#'])
            .next()
            .unwrap_or("")
            .trim_end_matches('/');
        let (raw_host, raw_path) = match host_and_path.split_once('/') {
            Some((h, p)) => (h, p),
            None => (host_and_path, ""),
        };
        let Some(host) = normalize_host(raw_host) else {
            return prefix.to_string();
        };
        let matches_native = native_hosts
            .iter()
            .any(|nh| host == *nh || host.ends_with(&format!(".{nh}")));
        if !matches_native {
            return prefix.to_string();
        }
        let segments: Vec<String> = raw_path
            .split('/')
            .map(|seg| python_unquote(seg, false).trim().to_string())
            .filter(|s| !s.is_empty())
            .map(|s| EXT_STRIP_RE.replace(&s, "").into_owned())
            .filter(|s| !s.is_empty())
            .collect();
        if segments.is_empty() {
            return prefix.to_string();
        }
        let replacement = if REPO_NATIVE_SOURCES.contains(&source_id) {
            format_repo_segments(&segments, source_id)
        } else {
            let filtered: Vec<&str> = segments
                .iter()
                .map(String::as_str)
                .filter(|s| !STRUCTURAL_PATH_SEGMENTS.contains(&s.to_ascii_lowercase().as_str()))
                .collect();
            if filtered.is_empty() {
                segments.join(" ")
            } else {
                filtered.join(" ")
            }
        };
        if replacement.is_empty() {
            prefix.to_string()
        } else {
            format!("{prefix}{replacement}")
        }
    });

    let collapsed = replaced.split_whitespace().collect::<Vec<_>>().join(" ");
    if !collapsed.is_empty() {
        return collapsed;
    }
    for host in extract_site_hosts(query, None) {
        let parts: Vec<&str> = host.split('.').collect();
        if parts.len() >= 2 {
            return parts[parts.len() - 2].to_string();
        }
    }
    query.trim().to_string()
}

pub fn canonical_key(record: &Value) -> Result<String, RpcError> {
    if let Some(identifiers) = record
        .get("external_identifiers")
        .and_then(Value::as_object)
    {
        for name in ["doi", "arxiv", "github_repo_id", "openalex", "patent"] {
            if let Some(raw_val) = identifiers.get(name).and_then(Value::as_str) {
                if !raw_val.is_empty() {
                    let val = if name == "arxiv" {
                        ARXIV_VER_RE.replace(raw_val, "").into_owned()
                    } else {
                        raw_val.to_string()
                    };
                    return Ok(format!("{name}:{}", val.to_lowercase()));
                }
            }
        }
    }
    let url = record
        .get("url")
        .and_then(Value::as_str)
        .ok_or_else(|| RpcError::invalid_params("record missing string 'url'"))?;
    let parts = split_url_strict(url)
        .ok_or_else(|| RpcError::value_error(format!("invalid url: {url}")))?;
    let netloc_low = parts.netloc.to_ascii_lowercase();
    let host = netloc_low.strip_prefix("www.").unwrap_or(&netloc_low);
    if host == "arxiv.org" {
        if let Some(caps) = ARXIV_PATH_RE.captures(&parts.path) {
            return Ok(format!(
                "arxiv:{}",
                caps.get(1).unwrap().as_str().to_lowercase()
            ));
        }
    }
    let kept: Vec<(String, String)> = python_parse_qsl(&parts.query)
        .into_iter()
        .filter(|(k, _)| !is_tracking_param(k))
        .collect();
    let query = python_urlencode(&kept);
    let trimmed_path = parts.path.trim_end_matches('/');
    let path = if trimmed_path.is_empty() {
        "/"
    } else {
        trimmed_path
    };
    if query.is_empty() {
        Ok(format!("{}://{netloc_low}{path}", parts.scheme))
    } else {
        Ok(format!("{}://{netloc_low}{path}?{query}", parts.scheme))
    }
}

pub fn merge_records(records: &[Value]) -> Result<Vec<Value>, RpcError> {
    let mut order: Vec<String> = Vec::new();
    let mut buckets: HashMap<String, Vec<Value>> = HashMap::new();
    for rec in records {
        let key = canonical_key(rec)?;
        match buckets.get_mut(&key) {
            Some(list) => list.push(rec.clone()),
            None => {
                order.push(key.clone());
                buckets.insert(key, vec![rec.clone()]);
            }
        }
    }
    let mut results = Vec::with_capacity(order.len());
    for key in order {
        let occurrences = buckets.remove(&key).unwrap_or_default();
        let primary = occurrences[0].clone();
        results.push(json!({
            "canonical_key": key,
            "primary": primary,
            "occurrences": occurrences,
        }));
    }
    Ok(results)
}

pub fn rpc_canonical_key(params: &Value) -> Result<Value, RpcError> {
    let record = params
        .get("record")
        .ok_or_else(|| RpcError::invalid_params("missing field 'record'"))?;
    Ok(json!({ "canonical_key": canonical_key(record)? }))
}

pub fn rpc_merge_records(params: &Value) -> Result<Value, RpcError> {
    let records = params
        .get("records")
        .and_then(Value::as_array)
        .ok_or_else(|| RpcError::invalid_params("missing 'records' array"))?;
    Ok(json!({ "results": merge_records(records)? }))
}

pub fn rpc_extract_site_hosts(params: &Value) -> Result<Value, RpcError> {
    let query = req_str(params, "query")?;
    let domain = opt_str(params, "domain");
    Ok(json!({ "hosts": extract_site_hosts(query, domain) }))
}

pub fn rpc_select_default_sources(params: &Value) -> Result<Value, RpcError> {
    let query = req_str(params, "query")?;
    let domain = opt_str(params, "domain");
    let configured: Option<HashSet<String>> = params
        .get("configured_sources")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        });
    Ok(json!({
        "sources": select_default_sources(query, configured.as_ref(), domain)
    }))
}

pub fn rpc_rewrite_native_query(params: &Value) -> Result<Value, RpcError> {
    let query = req_str(params, "query")?;
    let source_id = req_str(params, "source_id")?;
    Ok(json!({ "query": rewrite_native_query(query, source_id) }))
}
