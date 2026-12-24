use std::fs;

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use serde_json::Value;
use url::{Position, Url};

use crate::rpc::RpcError;

pub fn is_unreserved_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~')
}

pub fn python_quote(input: &str, safe: &[u8], plus_for_space: bool) -> String {
    let mut out = String::with_capacity(input.len());
    for b in input.bytes() {
        if is_unreserved_byte(b) || safe.contains(&b) {
            out.push(b as char);
        } else if plus_for_space && b == b' ' {
            out.push('+');
        } else {
            out.push('%');
            out.push(hex_upper((b >> 4) & 0x0f));
            out.push(hex_upper(b & 0x0f));
        }
    }
    out
}

fn hex_upper(n: u8) -> char {
    match n {
        0..=9 => (b'0' + n) as char,
        10..=15 => (b'A' + (n - 10)) as char,
        _ => unreachable!(),
    }
}

fn from_hex(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

pub fn python_unquote(input: &str, plus_to_space: bool) -> String {
    let bytes = input.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if plus_to_space && bytes[i] == b'+' {
            out.push(b' ');
            i += 1;
        } else if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (from_hex(bytes[i + 1]), from_hex(bytes[i + 2])) {
                out.push((hi << 4) | lo);
                i += 3;
                continue;
            }
            out.push(bytes[i]);
            i += 1;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Python `urllib.parse.parse_qsl(query, keep_blank_values=True)` equivalent.
pub fn python_parse_qsl(query: &str) -> Vec<(String, String)> {
    if query.is_empty() {
        return Vec::new();
    }
    let mut pairs = Vec::new();
    for segment in query.split('&') {
        if segment.is_empty() {
            continue;
        }
        let (k, v) = match segment.split_once('=') {
            Some((k, v)) => (k, v),
            None => (segment, ""),
        };
        pairs.push((python_unquote(k, true), python_unquote(v, true)));
    }
    pairs
}

/// Python `urllib.parse.urlencode(pairs, doseq=True)` for `(String, String)` pairs.
pub fn python_urlencode(pairs: &[(String, String)]) -> String {
    let mut out = String::new();
    for (idx, (k, v)) in pairs.iter().enumerate() {
        if idx > 0 {
            out.push('&');
        }
        out.push_str(&python_quote(k, b"", true));
        out.push('=');
        out.push_str(&python_quote(v, b"", true));
    }
    out
}

pub fn get_query_param(query: &str, key: &str) -> Option<String> {
    python_parse_qsl(query)
        .into_iter()
        .find(|(k, _)| k == key)
        .map(|(_, v)| v)
}

pub fn get_query_params_all(query: &str, key: &str) -> Vec<String> {
    python_parse_qsl(query)
        .into_iter()
        .filter(|(k, _)| k == key)
        .map(|(_, v)| v)
        .collect()
}

pub fn is_tracking_param(key: &str) -> bool {
    let lowered = key.to_ascii_lowercase();
    lowered.starts_with("utm_") || matches!(lowered.as_str(), "fbclid" | "gclid" | "ref" | "source")
}

/// Minimal `urlsplit`-like parser preserving exact Python scheme/netloc/path/query rules
/// without aggressively percent-encoding or normalizing paths like `url::Url` sometimes does.
#[derive(Debug, Clone)]
pub struct SplitUrl {
    pub scheme: String,
    pub netloc: String,
    pub hostname: Option<String>,
    pub port: Option<u16>,
    pub path: String,
    pub query: String,
}

pub fn split_url_strict(raw: &str) -> Option<SplitUrl> {
    let s = raw.trim();
    // Reject obvious invalid bracket/port cases using `url::Url` validation for http(s),
    // or manual parsing for relative/custom schemes.
    let (scheme, after_scheme) = match s.find("://") {
        Some(pos)
            if s[..pos]
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'))
                && pos > 0 =>
        {
            (s[..pos].to_ascii_lowercase(), &s[pos + 3..])
        }
        _ => {
            if let Some(colon) = s.find(':') {
                let sch = &s[..colon];
                if !sch.is_empty()
                    && sch.bytes().next().is_some_and(|b| b.is_ascii_alphabetic())
                    && sch
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'))
                {
                    let rest = &s[colon + 1..];
                    let (no_frag, _) = rest.split_once('#').unwrap_or((rest, ""));
                    let (path, query) = no_frag.split_once('?').unwrap_or((no_frag, ""));
                    return Some(SplitUrl {
                        scheme: sch.to_ascii_lowercase(),
                        netloc: String::new(),
                        hostname: None,
                        port: None,
                        path: path.to_string(),
                        query: query.to_string(),
                    });
                }
            }
            let (no_frag, _) = s.split_once('#').unwrap_or((s, ""));
            let (path, query) = no_frag.split_once('?').unwrap_or((no_frag, ""));
            return Some(SplitUrl {
                scheme: String::new(),
                netloc: String::new(),
                hostname: None,
                port: None,
                path: path.to_string(),
                query: query.to_string(),
            });
        }
    };

    let (no_frag, _) = after_scheme.split_once('#').unwrap_or((after_scheme, ""));
    let authority_end = no_frag.find(['/', '?']).unwrap_or(no_frag.len());
    let netloc = &no_frag[..authority_end];
    let rest = &no_frag[authority_end..];
    let (path, query) = rest.split_once('?').unwrap_or((rest, ""));

    let host_port = match netloc.rsplit_once('@') {
        Some((_, hp)) => hp,
        None => netloc,
    };

    let (hostname, port) = if host_port.starts_with('[') {
        let close = host_port.find(']')?;
        let inner = &host_port[1..close];
        if inner.is_empty() {
            return None;
        }
        let after = &host_port[close + 1..];
        let port = if after.is_empty() {
            None
        } else {
            let pstr = after.strip_prefix(':')?;
            if pstr.is_empty() {
                None
            } else {
                let p: u32 = pstr.parse().ok()?;
                if p > 65535 {
                    return None;
                }
                Some(p as u16)
            }
        };
        (Some(inner.to_ascii_lowercase()), port)
    } else {
        if host_port.contains('[') || host_port.contains(']') {
            return None;
        }
        match host_port.rsplit_once(':') {
            Some((h, pstr)) => {
                if h.contains(':') {
                    return None;
                }
                let port = if pstr.is_empty() {
                    None
                } else {
                    let p: u32 = pstr.parse().ok()?;
                    if p > 65535 {
                        return None;
                    }
                    Some(p as u16)
                };
                let hn = if h.is_empty() {
                    None
                } else {
                    Some(h.to_ascii_lowercase())
                };
                (hn, port)
            }
            None => {
                let hn = if host_port.is_empty() {
                    None
                } else {
                    Some(host_port.to_ascii_lowercase())
                };
                (hn, None)
            }
        }
    };

    Some(SplitUrl {
        scheme,
        netloc: netloc.to_string(),
        hostname,
        port,
        path: path.to_string(),
        query: query.to_string(),
    })
}

pub fn url_join(base: &str, href: &str) -> Option<String> {
    let h = href.trim();
    if h.is_empty() {
        return Some(base.to_string());
    }
    if let Ok(parsed) = Url::parse(h) {
        return Some(parsed.to_string());
    }
    // Check if href already looks like an absolute URL with a bad port or malformed IPv6
    if let Some(after) = h
        .strip_prefix("http://")
        .or_else(|| h.strip_prefix("https://"))
    {
        let auth = after.split(['/', '?', '#']).next().unwrap_or("");
        split_url_strict(&format!("http://{auth}"))?;
    }
    if h.starts_with("//") {
        let scheme = split_url_strict(base)
            .map(|b| b.scheme)
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "https".to_string());
        let joined = format!("{scheme}:{h}");
        return Some(joined);
    }
    if let Ok(base_url) = Url::parse(base) {
        if let Ok(joined) = base_url.join(h) {
            return Some(joined.to_string());
        }
    }
    None
}

pub fn canonicalize_public_url(raw: &str, base: Option<&str>) -> Option<String> {
    let candidate = match base {
        Some(b) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                return None;
            }
            // Reject clearly malformed absolute http(s) URLs before `url::Url::join` tries to rewrite them.
            if trimmed.to_ascii_lowercase().starts_with("http://")
                || trimmed.to_ascii_lowercase().starts_with("https://")
            {
                let parsed = split_url_strict(trimmed)?;
                // Also verify IPv6 literal validity with `url::Url::parse`.
                if parsed.hostname.as_deref().is_some_and(|h| h.contains(':')) {
                    Url::parse(trimmed).ok()?;
                }
                trimmed.to_string()
            } else {
                url_join(b, trimmed)?
            }
        }
        None => raw.trim().to_string(),
    };

    let parts = split_url_strict(&candidate)?;
    if parts.scheme != "http" && parts.scheme != "https" {
        return None;
    }
    let raw_host = parts.hostname?;
    if raw_host.is_empty() {
        return None;
    }
    if raw_host.contains(':') {
        let test_url = format!("{}://[{}]/", parts.scheme, raw_host);
        Url::parse(&test_url).ok()?;
    }
    let mut host = if raw_host.contains(':') {
        format!("[{raw_host}]")
    } else {
        raw_host
    };
    if let Some(port) = parts.port {
        let is_default =
            (parts.scheme == "http" && port == 80) || (parts.scheme == "https" && port == 443);
        if !is_default {
            host = format!("{host}:{port}");
        }
    }
    let kept_params: Vec<(String, String)> = python_parse_qsl(&parts.query)
        .into_iter()
        .filter(|(k, _)| !is_tracking_param(k))
        .collect();
    let query = python_urlencode(&kept_params);
    let path = if parts.path.is_empty() {
        "/"
    } else {
        &parts.path
    };
    if query.is_empty() {
        Some(format!("{}://{host}{path}", parts.scheme))
    } else {
        Some(format!("{}://{host}{path}?{query}", parts.scheme))
    }
}

pub fn url_origin(raw: &str) -> Option<String> {
    let u = Url::parse(raw).ok()?;
    Some(u[..Position::BeforePath].to_string())
}

pub fn read_binary_input(params: &Value) -> Result<Vec<u8>, RpcError> {
    if let Some(b64) = params.get("content_base64").and_then(Value::as_str) {
        let compact: String = b64.chars().filter(|c| !c.is_whitespace()).collect();
        return STANDARD
            .decode(compact.as_bytes())
            .map_err(|err| RpcError::value_error(format!("invalid base64 content: {err}")));
    }
    if let Some(path) = params.get("path").and_then(Value::as_str) {
        return fs::read(path)
            .map_err(|err| RpcError::new("IoError", format!("failed to read '{path}': {err}")));
    }
    Err(RpcError::invalid_params(
        "must provide either 'content_base64' or 'path'",
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonicalize_handles_ipv6_ports_and_tracking() {
        assert_eq!(
            canonicalize_public_url("https://example.com:bad/x", None),
            None
        );
        assert_eq!(
            canonicalize_public_url("https://example.com:99999/y", None),
            None
        );
        assert_eq!(canonicalize_public_url("http://[invalid", None), None);
        assert_eq!(canonicalize_public_url("http://[::1/foo", None), None);
        assert_eq!(
            canonicalize_public_url("http://[2001:db8::1]:8080/v1?utm_source=x&a=1", None),
            Some("http://[2001:db8::1]:8080/v1?a=1".to_string())
        );
        assert_eq!(
            canonicalize_public_url("https://[2001:db8::1]:443/default", None),
            Some("https://[2001:db8::1]/default".to_string())
        );
    }
}
