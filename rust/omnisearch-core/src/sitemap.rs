use std::collections::HashMap;

use quick_xml::events::Event;
use quick_xml::Reader;
use serde_json::{json, Value};

use crate::rpc::{opt_str, req_str, RpcError};
use crate::url_util::canonicalize_public_url;

fn local_name(raw: &str) -> String {
    match raw.rsplit_once(':') {
        Some((_, local)) => local.to_ascii_lowercase(),
        None => raw.to_ascii_lowercase(),
    }
}

pub fn parse_sitemap(xml: &str, base_url: Option<&str>) -> Result<Value, RpcError> {
    let lowered_head = xml.to_ascii_lowercase();
    if lowered_head.contains("<!entity") {
        return Err(RpcError::new(
            "EntitiesForbidden",
            "XML entities are forbidden in sitemap parsing",
        ));
    }

    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(false);
    let mut buf = Vec::new();
    let mut depth = 0usize;
    let mut root_kind: Option<String> = None;

    let mut in_url = false;
    let mut in_sitemap = false;
    let mut cur_child: Option<String> = None;
    let mut cur_loc: Option<String> = None;
    let mut cur_lastmod: Option<String> = None;

    let mut sitemaps: Vec<String> = Vec::new();
    let mut url_order: Vec<String> = Vec::new();
    let mut url_map: HashMap<String, Option<String>> = HashMap::new();

    fn push_text(
        cur_child: &Option<String>,
        cur_loc: &mut Option<String>,
        cur_lastmod: &mut Option<String>,
        text: &str,
    ) {
        if let Some(ref field) = cur_child {
            let trimmed = text.trim();
            if !trimmed.is_empty() {
                if field == "loc" {
                    let entry = cur_loc.get_or_insert_with(String::new);
                    entry.push_str(text);
                } else if field == "lastmod" {
                    let entry = cur_lastmod.get_or_insert_with(String::new);
                    entry.push_str(text);
                }
            }
        }
    }

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                let name = local_name(e.name().as_ref());
                if depth == 0 {
                    root_kind = Some(name.clone());
                } else if depth == 1 {
                    if root_kind.as_deref() == Some("urlset") && name == "url" {
                        in_url = true;
                        cur_loc = None;
                        cur_lastmod = None;
                    } else if root_kind.as_deref() == Some("sitemapindex") && name == "sitemap" {
                        in_sitemap = true;
                        cur_loc = None;
                        cur_lastmod = None;
                    }
                } else if depth == 2
                    && (in_url || in_sitemap)
                    && (name == "loc" || name == "lastmod")
                {
                    cur_child = Some(name);
                }
                depth += 1;
            }
            Ok(Event::Empty(ref e)) => {
                let name = local_name(e.name().as_ref());
                if depth == 0 {
                    root_kind = Some(name);
                }
            }
            Ok(Event::Text(e)) => {
                let unescaped = html_escape::decode_html_entities(e.as_ref());
                push_text(&cur_child, &mut cur_loc, &mut cur_lastmod, &unescaped);
            }
            Ok(Event::CData(e)) => {
                push_text(&cur_child, &mut cur_loc, &mut cur_lastmod, e.as_ref());
            }
            Ok(Event::GeneralRef(e)) => {
                let name = e.as_ref();
                let resolved = match name {
                    "amp" => "&".to_string(),
                    "lt" => "<".to_string(),
                    "gt" => ">".to_string(),
                    "quot" => "\"".to_string(),
                    "apos" => "'".to_string(),
                    other => html_escape::decode_html_entities(&format!("&{other};")).into_owned(),
                };
                push_text(&cur_child, &mut cur_loc, &mut cur_lastmod, &resolved);
            }
            Ok(Event::End(_)) => {
                if depth == 3 {
                    cur_child = None;
                } else if depth == 2 {
                    if in_url {
                        if let Some(raw_loc) = cur_loc
                            .take()
                            .map(|s| s.trim().to_string())
                            .filter(|s| !s.is_empty())
                        {
                            let canonical = canonicalize_public_url(&raw_loc, base_url);
                            if let Some(url) = canonical {
                                let lastmod = cur_lastmod
                                    .take()
                                    .map(|s| s.trim().to_string())
                                    .filter(|s| !s.is_empty());
                                match url_map.get_mut(&url) {
                                    None => {
                                        url_order.push(url.clone());
                                        url_map.insert(url, lastmod);
                                    }
                                    Some(existing) => {
                                        if existing.is_none() && lastmod.is_some() {
                                            *existing = lastmod;
                                        }
                                    }
                                }
                            }
                        }
                        in_url = false;
                    } else if in_sitemap {
                        if let Some(raw_loc) = cur_loc
                            .take()
                            .map(|s| s.trim().to_string())
                            .filter(|s| !s.is_empty())
                        {
                            let resolved = match base_url {
                                Some(b) => {
                                    canonicalize_public_url(&raw_loc, Some(b)).unwrap_or(raw_loc)
                                }
                                None => raw_loc,
                            };
                            sitemaps.push(resolved);
                        }
                        in_sitemap = false;
                    }
                    cur_child = None;
                }
                depth = depth.saturating_sub(1);
            }
            Ok(Event::Eof) => break,
            Err(err) => {
                return Err(RpcError::value_error(format!("invalid sitemap XML: {err}")));
            }
            _ => {}
        }
        buf.clear();
    }

    let kind = root_kind.ok_or_else(|| RpcError::value_error("empty sitemap XML"))?;
    if kind != "urlset" && kind != "sitemapindex" {
        return Err(RpcError::value_error(format!(
            "unsupported sitemap root element: {kind}"
        )));
    }

    let urls: Vec<Value> = url_order
        .into_iter()
        .map(|u| {
            let lastmod = url_map.remove(&u).flatten();
            json!({ "url": u, "lastmod": lastmod })
        })
        .collect();

    Ok(json!({
        "kind": kind,
        "urls": urls,
        "sitemaps": sitemaps,
    }))
}

pub fn rpc_parse_sitemap(params: &Value) -> Result<Value, RpcError> {
    let xml = req_str(params, "xml")?;
    let base_url = opt_str(params, "base_url");
    parse_sitemap(xml, base_url)
}
