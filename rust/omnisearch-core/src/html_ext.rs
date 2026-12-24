use std::collections::HashSet;
use std::sync::LazyLock;

use ego_tree::{NodeId, NodeRef};
use regex::Regex;
use scraper::{ElementRef, Html, Node, Selector};
use serde_json::{json, Value};

use crate::rpc::{opt_str, req_str, RpcError};
use crate::url_util::canonicalize_public_url;

const VALID_STRATEGIES: &[&str] = &["auto", "article", "docs", "markdownify"];
const NOISE_SELECTORS: &[&str] = &[
    "script",
    "style",
    "noscript",
    "svg",
    "iframe",
    "nav",
    "footer",
    "aside",
    r#"[role="navigation"]"#,
    r#"[aria-hidden="true"]"#,
];
const CONTAINER_SELECTORS: &[&str] = &[
    "main",
    "article",
    r#"[role="main"]"#,
    ".markdown-body",
    ".doc-content",
];
const LANG_CLASS_PREFIXES: &[&str] = &["language-", "lang-", "highlight-source-"];
const BOILERPLATE_TOKENS: &[&str] = &[
    "promo",
    "banner",
    "cookie",
    "newsletter",
    "sidebar",
    "advertisement",
    "ad-box",
    "share-buttons",
    "social-share",
    "modal",
    "popup",
    "menu",
];

static MULTI_BLANK_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\n{3,}").unwrap());
static WS_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\s+").unwrap());

fn sel(s: &str) -> Selector {
    Selector::parse(s).expect("valid static CSS selector")
}

fn mark_subtree_excluded(node: NodeRef<'_, Node>, excluded: &mut HashSet<NodeId>) {
    excluded.insert(node.id());
    for desc in node.descendants() {
        excluded.insert(desc.id());
    }
}

fn is_inside_main_or_article(el: ElementRef<'_>) -> bool {
    let mut cur = el.parent();
    while let Some(parent) = cur {
        if let Some(pel) = ElementRef::wrap(parent) {
            let tag = pel.value().name();
            if tag == "main" || tag == "article" {
                return true;
            }
        }
        cur = parent.parent();
    }
    false
}

fn compute_excluded_nodes(doc: &Html) -> HashSet<NodeId> {
    let mut excluded = HashSet::new();
    for s in NOISE_SELECTORS {
        let selector = sel(s);
        for el in doc.select(&selector) {
            mark_subtree_excluded(*el, &mut excluded);
        }
    }
    let header_sel = sel("header");
    for el in doc.select(&header_sel) {
        if !is_inside_main_or_article(el) {
            mark_subtree_excluded(*el, &mut excluded);
        }
    }
    excluded
}

fn collect_clean_text(node: NodeRef<'_, Node>, excluded: &HashSet<NodeId>, out: &mut String) {
    if excluded.contains(&node.id()) {
        return;
    }
    match node.value() {
        Node::Text(t) => out.push_str(t),
        Node::Element(_) => {
            for child in node.children() {
                collect_clean_text(child, excluded, out);
            }
        }
        _ => {}
    }
}

fn collect_raw_text_with_sep(node: NodeRef<'_, Node>, _sep: &str, parts: &mut Vec<String>) {
    match node.value() {
        Node::Text(t) => {
            let s: &str = t;
            if !s.is_empty() {
                parts.push(s.to_string());
            }
        }
        Node::Element(_) => {
            for child in node.children() {
                collect_raw_text_with_sep(child, _sep, parts);
            }
        }
        _ => {}
    }
}

fn count_matching(container: ElementRef<'_>, css: &str, excluded: &HashSet<NodeId>) -> usize {
    let selector = sel(css);
    container
        .select(&selector)
        .filter(|el| !excluded.contains(&el.id()))
        .count()
}

fn extract_language_from_element(el: ElementRef<'_>) -> String {
    let val = el.value();
    for attr_name in ["data-lang", "data-language"] {
        if let Some(raw) = val.attr(attr_name) {
            let trimmed = raw.trim();
            if !trimmed.is_empty() {
                return trimmed.to_ascii_lowercase();
            }
        }
    }
    if let Some(classes) = val.attr("class") {
        for token in classes.split_whitespace() {
            let lowered = token.trim().to_ascii_lowercase();
            for prefix in LANG_CLASS_PREFIXES {
                if lowered.starts_with(prefix) && lowered.len() > prefix.len() {
                    return lowered[prefix.len()..].to_string();
                }
            }
        }
    }
    String::new()
}

fn detect_code_language(pre: ElementRef<'_>) -> String {
    let code_sel = sel("code");
    let mut candidates: Vec<ElementRef<'_>> = Vec::new();
    if let Some(code_child) = pre.select(&code_sel).next() {
        candidates.push(code_child);
    }
    candidates.push(pre);
    if let Some(parent) = pre.parent().and_then(ElementRef::wrap) {
        candidates.push(parent);
    }
    for node in candidates {
        let lang = extract_language_from_element(node);
        if !lang.is_empty() {
            return lang;
        }
    }
    String::new()
}

fn collect_pre_text(node: NodeRef<'_, Node>, out: &mut String) {
    match node.value() {
        Node::Text(t) => out.push_str(t),
        Node::Element(el) if el.name() == "br" => out.push('\n'),
        Node::Element(_) => {
            for child in node.children() {
                collect_pre_text(child, out);
            }
        }
        _ => {}
    }
}

fn render_inline_children(node: NodeRef<'_, Node>, excluded: &HashSet<NodeId>, out: &mut String) {
    for child in node.children() {
        render_inline_node(child, excluded, out);
    }
}

fn render_inline_node(node: NodeRef<'_, Node>, excluded: &HashSet<NodeId>, out: &mut String) {
    if excluded.contains(&node.id()) {
        return;
    }
    match node.value() {
        Node::Text(t) => {
            let collapsed = WS_RE.replace_all(t, " ");
            out.push_str(&collapsed);
        }
        Node::Element(el) => {
            let tag = el.name();
            match tag {
                "br" => out.push('\n'),
                "code" => {
                    let mut inner = String::new();
                    collect_pre_text(node, &mut inner);
                    if !inner.is_empty() {
                        out.push('`');
                        out.push_str(&inner);
                        out.push('`');
                    }
                }
                "strong" | "b" => {
                    let mut inner = String::new();
                    render_inline_children(node, excluded, &mut inner);
                    let trimmed = inner.trim();
                    if !trimmed.is_empty() {
                        out.push_str("**");
                        out.push_str(trimmed);
                        out.push_str("**");
                    }
                }
                "em" | "i" => {
                    let mut inner = String::new();
                    render_inline_children(node, excluded, &mut inner);
                    let trimmed = inner.trim();
                    if !trimmed.is_empty() {
                        out.push('*');
                        out.push_str(trimmed);
                        out.push('*');
                    }
                }
                "a" => {
                    let mut inner = String::new();
                    render_inline_children(node, excluded, &mut inner);
                    let text = inner.trim();
                    let href = el.attr("href").unwrap_or("").trim();
                    if !text.is_empty() && !href.is_empty() {
                        out.push('[');
                        out.push_str(text);
                        out.push_str("](");
                        out.push_str(href);
                        out.push(')');
                    } else if !text.is_empty() {
                        out.push_str(text);
                    }
                }
                _ => render_inline_children(node, excluded, out),
            }
        }
        _ => {}
    }
}

fn render_table(table: ElementRef<'_>, excluded: &HashSet<NodeId>) -> String {
    let tr_sel = sel("tr");
    let cell_sel = sel("th, td");
    let mut rows: Vec<Vec<String>> = Vec::new();
    for tr in table.select(&tr_sel) {
        if excluded.contains(&tr.id()) {
            continue;
        }
        // Avoid pulling rows from nested tables
        let mut parent_table = tr.parent().and_then(ElementRef::wrap);
        let mut belongs_here = false;
        while let Some(p) = parent_table {
            if p.value().name() == "table" {
                belongs_here = p.id() == table.id();
                break;
            }
            parent_table = p.parent().and_then(ElementRef::wrap);
        }
        if !belongs_here {
            continue;
        }
        let mut cells: Vec<String> = Vec::new();
        for cell in tr.select(&cell_sel) {
            if excluded.contains(&cell.id()) {
                continue;
            }
            let mut raw = String::new();
            render_inline_children(*cell, excluded, &mut raw);
            let normalized = WS_RE.replace_all(raw.trim(), " ").replace('|', "\\|");
            cells.push(normalized);
        }
        if !cells.is_empty() {
            rows.push(cells);
        }
    }
    if rows.is_empty() {
        return String::new();
    }
    let width = rows.iter().map(Vec::len).max().unwrap_or(0);
    if width == 0 {
        return String::new();
    }
    for row in &mut rows {
        row.resize(width, String::new());
    }
    let mut lines: Vec<String> = Vec::with_capacity(rows.len() + 1);
    lines.push(format!("| {} |", rows[0].join(" | ")));
    lines.push(format!("| {} |", vec!["---"; width].join(" | ")));
    for row in &rows[1..] {
        lines.push(format!("| {} |", row.join(" | ")));
    }
    lines.join("\n")
}

fn render_block_children(
    node: NodeRef<'_, Node>,
    excluded: &HashSet<NodeId>,
    list_depth: usize,
    out: &mut String,
) {
    for child in node.children() {
        render_block_node(child, excluded, list_depth, out);
    }
}

fn render_block_node(
    node: NodeRef<'_, Node>,
    excluded: &HashSet<NodeId>,
    list_depth: usize,
    out: &mut String,
) {
    if excluded.contains(&node.id()) {
        return;
    }
    match node.value() {
        Node::Text(t) => {
            let collapsed = WS_RE.replace_all(t, " ");
            let trimmed = collapsed.trim();
            if !trimmed.is_empty() {
                if !out.is_empty() && !out.ends_with(['\n', ' ']) {
                    out.push(' ');
                }
                out.push_str(trimmed);
            }
        }
        Node::Element(el) => {
            let tag = el.name();
            match tag {
                "h1" | "h2" | "h3" | "h4" | "h5" | "h6" => {
                    let level = tag[1..].parse::<usize>().unwrap_or(1);
                    let mut inner = String::new();
                    render_inline_children(node, excluded, &mut inner);
                    let trimmed = inner.trim();
                    if !trimmed.is_empty() {
                        out.push_str("\n\n");
                        out.push_str(&"#".repeat(level));
                        out.push(' ');
                        out.push_str(trimmed);
                        out.push_str("\n\n");
                    }
                }
                "pre" => {
                    if let Some(el_ref) = ElementRef::wrap(node) {
                        let lang = detect_code_language(el_ref);
                        let mut code = String::new();
                        collect_pre_text(node, &mut code);
                        let code_trimmed = code.trim_matches('\n');
                        out.push_str("\n\n```");
                        out.push_str(&lang);
                        out.push('\n');
                        out.push_str(code_trimmed);
                        out.push_str("\n```\n\n");
                    }
                }
                "table" => {
                    if let Some(el_ref) = ElementRef::wrap(node) {
                        let md = render_table(el_ref, excluded);
                        if !md.is_empty() {
                            out.push_str("\n\n");
                            out.push_str(&md);
                            out.push_str("\n\n");
                        }
                    }
                }
                "p" => {
                    let mut inner = String::new();
                    render_inline_children(node, excluded, &mut inner);
                    let trimmed = inner.trim();
                    if !trimmed.is_empty() {
                        out.push_str("\n\n");
                        out.push_str(trimmed);
                        out.push_str("\n\n");
                    }
                }
                "blockquote" => {
                    let mut inner = String::new();
                    render_block_children(node, excluded, list_depth, &mut inner);
                    let cleaned = MULTI_BLANK_RE.replace_all(&inner, "\n\n");
                    let trimmed = cleaned.trim();
                    if !trimmed.is_empty() {
                        out.push_str("\n\n");
                        for line in trimmed.lines() {
                            out.push_str("> ");
                            out.push_str(line);
                            out.push('\n');
                        }
                        out.push('\n');
                    }
                }
                "ul" | "ol" => {
                    out.push_str("\n\n");
                    let ordered = tag == "ol";
                    let mut idx = 1usize;
                    for child in node.children() {
                        if let Some(li) = ElementRef::wrap(child) {
                            if li.value().name() == "li" && !excluded.contains(&li.id()) {
                                let indent = "  ".repeat(list_depth);
                                let mut inner = String::new();
                                render_block_children(child, excluded, list_depth + 1, &mut inner);
                                let trimmed = inner.trim();
                                if !trimmed.is_empty() {
                                    if ordered {
                                        out.push_str(&format!("{indent}{idx}. {trimmed}\n"));
                                        idx += 1;
                                    } else {
                                        out.push_str(&format!("{indent}- {trimmed}\n"));
                                    }
                                }
                            }
                        }
                    }
                    out.push('\n');
                }
                "br" => out.push('\n'),
                "hr" => out.push_str("\n\n---\n\n"),
                "a" | "code" | "strong" | "b" | "em" | "i" | "span" => {
                    let mut inner = String::new();
                    render_inline_node(node, excluded, &mut inner);
                    let trimmed = inner.trim();
                    if !trimmed.is_empty() {
                        if !out.is_empty() && !out.ends_with(['\n', ' ']) {
                            out.push(' ');
                        }
                        out.push_str(trimmed);
                    }
                }
                _ => {
                    let is_block = matches!(
                        tag,
                        "div" | "section" | "article" | "main" | "header" | "figure" | "figcaption"
                    );
                    if is_block {
                        out.push_str("\n\n");
                    }
                    render_block_children(node, excluded, list_depth, out);
                    if is_block {
                        out.push_str("\n\n");
                    }
                }
            }
        }
        _ => {}
    }
}

fn is_boilerplate_element(el: ElementRef<'_>) -> bool {
    let class = el.value().attr("class").unwrap_or("").to_ascii_lowercase();
    let id = el.value().attr("id").unwrap_or("").to_ascii_lowercase();
    let role = el.value().attr("role").unwrap_or("").to_ascii_lowercase();
    if role == "banner" || role == "complementary" || role == "contentinfo" {
        return true;
    }
    let combined = format!("{class} {id}");
    BOILERPLATE_TOKENS.iter().any(|tok| combined.contains(tok))
}

fn render_article_markdown(
    container: ElementRef<'_>,
    is_semantic: bool,
    base_excluded: &HashSet<NodeId>,
) -> String {
    let mut base_out = String::new();
    render_block_children(*container, base_excluded, 0, &mut base_out);
    let base_clean = MULTI_BLANK_RE
        .replace_all(&base_out, "\n\n")
        .trim()
        .to_string();

    if is_semantic {
        return base_clean;
    }

    let mut excluded = base_excluded.clone();
    for desc in container.descendants() {
        if let Some(el) = ElementRef::wrap(desc) {
            if el.id() != container.id()
                && matches!(el.value().name(), "div" | "section" | "aside")
                && is_boilerplate_element(el)
            {
                mark_subtree_excluded(*el, &mut excluded);
            }
        }
    }
    let mut out = String::new();
    render_block_children(*container, &excluded, 0, &mut out);
    let filtered = MULTI_BLANK_RE.replace_all(&out, "\n\n").trim().to_string();
    let base_words = base_clean.split_whitespace().count();
    let filt_words = filtered.split_whitespace().count();
    // Guard against over-stripping when main body content lives inside a promo/banner class.
    if base_words > 0 && filt_words * 5 < base_words {
        base_clean
    } else {
        filtered
    }
}

pub fn extract_html(
    raw_html: &str,
    fallback_markdown: &str,
    strategy: &str,
) -> Result<(String, Value), RpcError> {
    if !VALID_STRATEGIES.contains(&strategy) {
        return Err(RpcError::value_error(format!(
            "unsupported html extraction strategy: {strategy}"
        )));
    }

    let doc = Html::parse_document(raw_html);
    let title_sel = sel("title");
    let link_sel = sel("a[href]");
    let title = doc
        .select(&title_sel)
        .next()
        .map(|el| el.text().collect::<Vec<_>>().join("").trim().to_string());
    let links_count = doc.select(&link_sel).count();

    let excluded = compute_excluded_nodes(&doc);
    let mut container: Option<ElementRef<'_>> = None;
    let mut is_semantic_container = false;

    for s in CONTAINER_SELECTORS {
        let selector = sel(s);
        if let Some(candidate) = doc.select(&selector).next() {
            if !excluded.contains(&candidate.id()) {
                let mut text_buf = String::new();
                collect_clean_text(*candidate, &excluded, &mut text_buf);
                if !text_buf.trim().is_empty() {
                    container = Some(candidate);
                    is_semantic_container = true;
                    break;
                }
            }
        }
    }

    if container.is_none() {
        let body_sel = sel("body");
        if let Some(body) = doc.select(&body_sel).next() {
            container = Some(body);
        } else {
            container = Some(doc.root_element());
        }
    }

    let (pre_count, heading_count, table_count, docs_markdown, article_text) = match container {
        Some(c) => {
            let pre_c = count_matching(c, "pre", &excluded);
            let h_c = count_matching(c, "h1, h2, h3, h4", &excluded);
            let t_c = count_matching(c, "table", &excluded);
            let mut docs_out = String::new();
            render_block_children(*c, &excluded, 0, &mut docs_out);
            let docs_md = MULTI_BLANK_RE
                .replace_all(&docs_out, "\n\n")
                .trim()
                .to_string();
            let art_md = render_article_markdown(c, is_semantic_container, &excluded);
            (pre_c, h_c, t_c, docs_md, art_md)
        }
        None => (0, 0, 0, String::new(), String::new()),
    };

    let mut body_parts: Vec<String> = Vec::new();
    let body_sel = sel("body");
    if let Some(body) = doc.select(&body_sel).next() {
        collect_raw_text_with_sep(*body, "\n", &mut body_parts);
    } else {
        collect_raw_text_with_sep(*doc.root_element(), "\n", &mut body_parts);
    }
    let body_text = body_parts.join("\n").trim().to_string();
    let fallback_clean = fallback_markdown.trim().to_string();

    let docs_len = docs_markdown.chars().count();
    let article_len = article_text.chars().count();

    let candidates: Vec<(&str, &str)> = if strategy == "article" {
        vec![
            ("article_trafilatura", &article_text),
            ("docs_markdown", &docs_markdown),
            ("fallback_markdown", &fallback_clean),
            ("body_text", &body_text),
        ]
    } else if strategy == "docs" || strategy == "markdownify" {
        vec![
            ("docs_markdown", &docs_markdown),
            ("article_trafilatura", &article_text),
            ("fallback_markdown", &fallback_clean),
            ("body_text", &body_text),
        ]
    } else {
        let docs_signal =
            pre_count >= 2 || (pre_count >= 1 && heading_count >= 2) || table_count >= 2;
        let use_docs = (docs_signal
            && docs_len >= 40
            && (article_text.is_empty()
                || docs_markdown.contains("```")
                || (docs_len as f64) >= (article_len as f64) * 0.5))
            || (is_semantic_container
                && !article_text.is_empty()
                && !docs_markdown.is_empty()
                && (article_len as f64) < (docs_len as f64) * 0.5);
        if use_docs {
            vec![
                ("docs_markdown", &docs_markdown),
                ("article_trafilatura", &article_text),
                ("fallback_markdown", &fallback_clean),
                ("body_text", &body_text),
            ]
        } else {
            vec![
                ("article_trafilatura", &article_text),
                ("docs_markdown", &docs_markdown),
                ("fallback_markdown", &fallback_clean),
                ("body_text", &body_text),
            ]
        }
    };

    let mut chosen_strategy = "empty";
    let mut chosen_text = String::new();
    for (name, text) in candidates {
        if !text.is_empty() {
            chosen_strategy = name;
            chosen_text = text.to_string();
            break;
        }
    }

    let metadata = json!({
        "title": title,
        "links_count": links_count,
        "extraction_strategy": chosen_strategy,
        "code_blocks_count": pre_count,
        "headings_count": heading_count,
        "tables_count": table_count,
    });
    Ok((chosen_text, metadata))
}

pub fn extract_links(raw_html: &str, base_url: &str, limit: usize) -> Vec<String> {
    if limit == 0 {
        return Vec::new();
    }
    let doc = Html::parse_document(raw_html);
    let link_sel = sel("a[href]");
    let mut links = Vec::new();
    let mut seen = HashSet::new();
    for el in doc.select(&link_sel) {
        let href = el.value().attr("href").unwrap_or("").trim();
        if href.is_empty() {
            continue;
        }
        let Some(normalized) = canonicalize_public_url(href, Some(base_url)) else {
            continue;
        };
        if seen.insert(normalized.clone()) {
            links.push(normalized);
            if links.len() >= limit {
                break;
            }
        }
    }
    links
}

pub fn rpc_extract_html(params: &Value) -> Result<Value, RpcError> {
    let raw_html = req_str(params, "raw_html")?;
    let fallback = opt_str(params, "fallback_markdown").unwrap_or("");
    let strategy = opt_str(params, "strategy").unwrap_or("auto");
    let (text, metadata) = extract_html(raw_html, fallback, strategy)?;
    Ok(json!({ "text": text, "metadata": metadata }))
}

pub fn rpc_extract_links(params: &Value) -> Result<Value, RpcError> {
    let raw_html = req_str(params, "raw_html")?;
    let base_url = req_str(params, "base_url")?;
    let limit = params.get("limit").and_then(Value::as_u64).unwrap_or(500) as usize;
    Ok(json!({ "links": extract_links(raw_html, base_url, limit) }))
}
