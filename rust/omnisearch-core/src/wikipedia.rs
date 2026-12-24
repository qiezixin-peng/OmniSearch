use std::sync::LazyLock;

use regex::Regex;
use serde_json::{json, Value};

use crate::rpc::{req_str, RpcError};
use crate::url_util::{
    get_query_params_all, python_parse_qsl, python_quote, python_unquote, split_url_strict,
};

static WIKI_HOST_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^([a-z]{2,12}(?:-[a-z0-9]{2,12})?)\.(?:m\.)?wikipedia\.org$").unwrap()
});
static MULTI_BLANK_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\n{3,}").unwrap());

const EXCLUDED_NAMESPACES: &[&str] = &[
    "special",
    "file",
    "help",
    "portal",
    "talk",
    "category",
    "template",
    "wikipedia",
];
const EXCLUDED_ACTIONS: &[&str] = &["edit", "history", "raw"];

pub fn parse_wikipedia_url(url: &str) -> Option<(String, String)> {
    let parts = split_url_strict(url)?;
    if parts.scheme != "http" && parts.scheme != "https" {
        return None;
    }
    let hostname = parts.hostname?;
    let caps = WIKI_HOST_RE.captures(&hostname)?;
    let lang = caps.get(1)?.as_str().to_ascii_lowercase();
    if !parts.path.starts_with("/wiki/") {
        return None;
    }
    let params = python_parse_qsl(&parts.query);
    if params.iter().any(|(k, _)| k == "diff" || k == "oldid") {
        return None;
    }
    if get_query_params_all(&parts.query, "action")
        .iter()
        .any(|v| EXCLUDED_ACTIONS.contains(&v.to_ascii_lowercase().as_str()))
    {
        return None;
    }
    let raw_title = &parts.path["/wiki/".len()..];
    if raw_title.is_empty() {
        return None;
    }
    let title = python_unquote(raw_title, false).trim().to_string();
    if title.is_empty() {
        return None;
    }
    if let Some((prefix, _)) = title.split_once(':') {
        if EXCLUDED_NAMESPACES.contains(&prefix.trim().to_ascii_lowercase().as_str()) {
            return None;
        }
    }
    Some((lang, title.replace('_', " ")))
}

pub fn build_wikipedia_api_url(lang: &str, title: &str) -> String {
    let encoded_title = python_quote(&title.replace(' ', "_"), b"", false);
    format!(
        "https://{lang}.wikipedia.org/w/api.php\
        ?action=query&prop=extracts|info|categories&explaintext=1\
        &inprop=url&redirects=1&format=json&formatversion=2\
        &titles={encoded_title}"
    )
}

fn convert_mediawiki_headings(text: &str) -> String {
    let mut lines: Vec<String> = Vec::new();
    let mut skip_blank_after_heading = false;
    for line in text.split('\n') {
        if skip_blank_after_heading && line.trim().is_empty() {
            continue;
        }
        skip_blank_after_heading = false;
        let trimmed_end = line.trim_end_matches([' ', '\t', '\r']);
        let leading_eq = trimmed_end.bytes().take_while(|&b| b == b'=').count();
        let trailing_eq = trimmed_end.bytes().rev().take_while(|&b| b == b'=').count();
        if (2..=6).contains(&leading_eq)
            && trailing_eq == leading_eq
            && trimmed_end.len() > leading_eq * 2
        {
            let inner = trimmed_end[leading_eq..trimmed_end.len() - trailing_eq].trim();
            if !inner.is_empty() {
                let hashes = "#".repeat(leading_eq);
                lines.push(format!("{hashes} {inner}"));
                skip_blank_after_heading = true;
                continue;
            }
        }
        lines.push(line.to_string());
    }
    let joined = lines.join("\n");
    MULTI_BLANK_RE
        .replace_all(&joined, "\n\n")
        .trim()
        .to_string()
}

pub fn parse_wikipedia_api_payload(payload: &Value) -> Result<(String, Value), RpcError> {
    let pages = payload
        .as_object()
        .and_then(|o| o.get("query"))
        .and_then(Value::as_object)
        .and_then(|q| q.get("pages"))
        .and_then(Value::as_array)
        .filter(|arr| !arr.is_empty())
        .ok_or_else(|| RpcError::value_error("Wikipedia API payload contains no pages"))?;
    let page = pages[0]
        .as_object()
        .ok_or_else(|| RpcError::value_error("Wikipedia article was not found"))?;
    if page
        .get("missing")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return Err(RpcError::value_error("Wikipedia article was not found"));
    }
    let title = page
        .get("title")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let extract = page
        .get("extract")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if extract.is_empty() {
        return Err(RpcError::value_error(
            "Wikipedia API returned empty extract",
        ));
    }
    let body = convert_mediawiki_headings(extract);
    let markdown = if !title.is_empty() {
        format!("# {title}\n\n{body}")
    } else {
        body
    };
    let categories: Vec<String> = page
        .get("categories")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|cat| {
                    let t = cat.as_object()?.get("title")?.as_str()?;
                    if t.is_empty() {
                        return None;
                    }
                    Some(t.strip_prefix("Category:").unwrap_or(t).trim().to_string())
                })
                .collect()
        })
        .unwrap_or_default();
    let canonical_url = page
        .get("canonicalurl")
        .filter(|v| !v.is_null())
        .cloned()
        .or_else(|| page.get("fullurl").cloned())
        .unwrap_or(Value::Null);
    let page_id = page.get("pageid").cloned().unwrap_or(Value::Null);
    let title_val = if title.is_empty() {
        Value::Null
    } else {
        Value::String(title.to_string())
    };
    let metadata = json!({
        "title": title_val,
        "canonical_url": canonical_url,
        "page_id": page_id,
        "categories": categories,
        "extraction_strategy": "wikipedia_api",
    });
    Ok((markdown, metadata))
}

pub fn rpc_parse_wikipedia_url(params: &Value) -> Result<Value, RpcError> {
    let url = req_str(params, "url")?;
    Ok(match parse_wikipedia_url(url) {
        Some((lang, title)) => json!({ "lang": lang, "title": title }),
        None => Value::Null,
    })
}

pub fn rpc_build_wikipedia_api_url(params: &Value) -> Result<Value, RpcError> {
    let lang = req_str(params, "lang")?;
    let title = req_str(params, "title")?;
    Ok(json!({ "url": build_wikipedia_api_url(lang, title) }))
}

pub fn rpc_parse_wikipedia_api_payload(params: &Value) -> Result<Value, RpcError> {
    let payload = params
        .get("payload")
        .ok_or_else(|| RpcError::invalid_params("missing field 'payload'"))?;
    let (markdown, metadata) = parse_wikipedia_api_payload(payload)?;
    Ok(json!({ "markdown": markdown, "metadata": metadata }))
}
