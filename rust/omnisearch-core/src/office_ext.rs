use std::collections::{BTreeMap, HashMap, HashSet};
use std::io::{Cursor, Read};
use std::sync::LazyLock;

use quick_xml::events::Event;
use quick_xml::Reader;
use regex::Regex;
use serde_json::{json, Map, Value};
use zip::ZipArchive;

use crate::rpc::{opt_str, RpcError};
use crate::url_util::read_binary_input;

const ZIP_MAGIC: &[u8] = b"PK\x03\x04";
const OOXML_MARKERS: &[&str] = &[
    "word/document.xml",
    "xl/workbook.xml",
    "ppt/presentation.xml",
];
const MAX_ARCHIVE_MEMBERS: usize = 500;
const MAX_UNCOMPRESSED_BYTES: u64 = 50 * 1024 * 1024;
const MAX_MEMBER_BYTES: u64 = 20 * 1024 * 1024;
const READ_CHUNK_BYTES: usize = 64 * 1024;
const MAX_XLSX_SHEETS: usize = 50;
const MAX_XLSX_ROWS_PER_SHEET: usize = 500;
const MAX_XLSX_COLS_PER_SHEET: usize = 200;
const MAX_XLSX_COL_LETTERS: usize = 3;
const MAX_PPTX_SLIDES: usize = 200;

static CELL_COL_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^([A-Za-z]+)").unwrap());
static SLIDE_INDEX_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^ppt/slides/slide(\d+)\.xml$").unwrap());
static HEADING_STYLE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)^heading\s*([1-6])$").unwrap());

#[derive(Debug, Clone)]
struct XmlNode {
    tag: String,
    attrs: Vec<(String, String)>,
    text: String,
    children: Vec<XmlNode>,
}

impl XmlNode {
    fn local(&self) -> &str {
        local_name(&self.tag)
    }

    fn attr(&self, name: &str) -> Option<&str> {
        self.attrs
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    }

    fn attr_local(&self, name: &str) -> Option<&str> {
        self.attrs
            .iter()
            .find(|(k, _)| local_name(k) == name)
            .map(|(_, v)| v.as_str())
    }

    fn iter_descendants<'a>(&'a self, out: &mut Vec<&'a XmlNode>) {
        out.push(self);
        for child in &self.children {
            child.iter_descendants(out);
        }
    }

    fn descendants(&self) -> Vec<&XmlNode> {
        let mut out = Vec::new();
        self.iter_descendants(&mut out);
        out
    }
}

struct ReadBudget {
    max_total_bytes: u64,
    max_member_bytes: u64,
    total_bytes: u64,
}

fn local_name(tag: &str) -> &str {
    match tag.rsplit_once(':') {
        Some((_, local)) => local,
        None => match tag.rsplit_once('}') {
            Some((_, local)) => local,
            None => tag,
        },
    }
}

fn has_unsafe_member_path(name: &str) -> bool {
    if name.is_empty() || name.starts_with('/') || name.contains('\\') {
        return true;
    }
    name.split('/').any(|part| part == "..")
}

fn security_err(msg: impl Into<String>) -> RpcError {
    RpcError::new("OfficeSecurityError", msg)
}

fn validate_zip_limits(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
) -> Result<HashSet<String>, RpcError> {
    let count = archive.len();
    if count > MAX_ARCHIVE_MEMBERS {
        return Err(security_err(
            "OOXML archive exceeds maximum allowed member count",
        ));
    }
    let mut names = HashSet::new();
    let mut total_size: u64 = 0;
    for i in 0..count {
        let file = archive
            .by_index_raw(i)
            .map_err(|err| RpcError::value_error(format!("invalid OOXML ZIP archive: {err}")))?;
        let raw_name = String::from_utf8_lossy(file.name_raw()).into_owned();
        if has_unsafe_member_path(&raw_name) {
            return Err(security_err(format!(
                "unsafe OOXML archive member path: {raw_name}"
            )));
        }
        let name = file.name().to_string();
        let size = file.size();
        if size > MAX_MEMBER_BYTES {
            return Err(security_err(
                "OOXML archive exceeds maximum uncompressed size limit",
            ));
        }
        total_size = total_size.saturating_add(size);
        if total_size > MAX_UNCOMPRESSED_BYTES {
            return Err(security_err(
                "OOXML archive exceeds maximum uncompressed size limit",
            ));
        }
        names.insert(name);
    }
    Ok(names)
}

pub fn has_ooxml_marker(content: &[u8]) -> bool {
    if !content.starts_with(ZIP_MAGIC) {
        return false;
    }
    let Ok(mut archive) = ZipArchive::new(Cursor::new(content)) else {
        return false;
    };
    if archive.len() > MAX_ARCHIVE_MEMBERS {
        return false;
    }
    for i in 0..archive.len() {
        if let Ok(file) = archive.by_index_raw(i) {
            if OOXML_MARKERS.contains(&file.name()) {
                return true;
            }
        }
    }
    false
}

pub fn detect_office_format(content: &[u8]) -> Result<Option<&'static str>, RpcError> {
    if !content.starts_with(ZIP_MAGIC) {
        return Ok(None);
    }
    let mut archive = match ZipArchive::new(Cursor::new(content)) {
        Ok(a) => a,
        Err(_) => return Ok(None),
    };
    let names = validate_zip_limits(&mut archive)?;
    if names.contains("word/document.xml") {
        return Ok(Some("docx"));
    }
    if names.contains("xl/workbook.xml") {
        return Ok(Some("xlsx"));
    }
    if names.contains("ppt/presentation.xml") {
        return Ok(Some("pptx"));
    }
    Ok(None)
}

fn parse_xml_bytes(bytes: &[u8]) -> Result<XmlNode, RpcError> {
    let text_preview = String::from_utf8_lossy(bytes);
    if text_preview.to_ascii_lowercase().contains("<!entity") {
        return Err(RpcError::new(
            "EntitiesForbidden",
            "XML entities are forbidden in OOXML archive",
        ));
    }

    let mut reader = Reader::from_reader(bytes);
    reader.config_mut().trim_text(false);
    let mut buf = Vec::new();
    let mut stack: Vec<XmlNode> = Vec::new();
    let mut root: Option<XmlNode> = None;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                let tag = e.name().as_ref().to_string();
                let mut attrs = Vec::new();
                for attr in e.attributes().flatten() {
                    let k = attr.key.as_ref().to_string();
                    let raw_v = attr.value.as_ref();
                    let v = html_escape::decode_html_entities(raw_v).into_owned();
                    attrs.push((k, v));
                }
                stack.push(XmlNode {
                    tag,
                    attrs,
                    text: String::new(),
                    children: Vec::new(),
                });
            }
            Ok(Event::Empty(ref e)) => {
                let tag = e.name().as_ref().to_string();
                let mut attrs = Vec::new();
                for attr in e.attributes().flatten() {
                    let k = attr.key.as_ref().to_string();
                    let raw_v = attr.value.as_ref();
                    let v = html_escape::decode_html_entities(raw_v).into_owned();
                    attrs.push((k, v));
                }
                let node = XmlNode {
                    tag,
                    attrs,
                    text: String::new(),
                    children: Vec::new(),
                };
                if let Some(parent) = stack.last_mut() {
                    parent.children.push(node);
                } else {
                    root = Some(node);
                }
            }
            Ok(Event::Text(e)) => {
                if let Some(top) = stack.last_mut() {
                    let unescaped = html_escape::decode_html_entities(e.as_ref());
                    top.text.push_str(&unescaped);
                }
            }
            Ok(Event::CData(e)) => {
                if let Some(top) = stack.last_mut() {
                    top.text.push_str(e.as_ref());
                }
            }
            Ok(Event::GeneralRef(e)) => {
                if let Some(top) = stack.last_mut() {
                    let name = e.as_ref();
                    let resolved = match name {
                        "amp" => "&".to_string(),
                        "lt" => "<".to_string(),
                        "gt" => ">".to_string(),
                        "quot" => "\"".to_string(),
                        "apos" => "'".to_string(),
                        other => {
                            html_escape::decode_html_entities(&format!("&{other};")).into_owned()
                        }
                    };
                    top.text.push_str(&resolved);
                }
            }
            Ok(Event::End(_)) => {
                if let Some(node) = stack.pop() {
                    if let Some(parent) = stack.last_mut() {
                        parent.children.push(node);
                    } else {
                        root = Some(node);
                    }
                }
            }
            Ok(Event::Eof) => break,
            Err(err) => {
                return Err(RpcError::value_error(format!("invalid OOXML XML: {err}")));
            }
            _ => {}
        }
        buf.clear();
    }

    root.ok_or_else(|| RpcError::value_error("empty OOXML XML member"))
}

fn read_xml_member(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    member: &str,
    budget: &mut ReadBudget,
) -> Result<Option<XmlNode>, RpcError> {
    if has_unsafe_member_path(member) {
        return Err(security_err(format!(
            "unsafe OOXML archive member path: {member}"
        )));
    }
    let mut file = match archive.by_name(member) {
        Ok(f) => f,
        Err(zip::result::ZipError::FileNotFound) => return Ok(None),
        Err(err) => {
            return Err(RpcError::value_error(format!(
                "invalid OOXML ZIP archive: {err}"
            )))
        }
    };
    let mut out = Vec::new();
    let mut chunk = vec![0u8; READ_CHUNK_BYTES];
    let mut member_bytes: u64 = 0;
    loop {
        let n = file
            .read(&mut chunk)
            .map_err(|err| RpcError::value_error(format!("failed reading OOXML member: {err}")))?;
        if n == 0 {
            break;
        }
        member_bytes = member_bytes.saturating_add(n as u64);
        if member_bytes > budget.max_member_bytes {
            return Err(security_err(
                "OOXML archive exceeds maximum uncompressed size limit",
            ));
        }
        budget.total_bytes = budget.total_bytes.saturating_add(n as u64);
        if budget.total_bytes > budget.max_total_bytes {
            return Err(security_err(
                "OOXML archive exceeds maximum uncompressed size limit",
            ));
        }
        out.extend_from_slice(&chunk[..n]);
    }
    parse_xml_bytes(&out).map(Some)
}

fn posix_normpath(path: &str) -> String {
    let mut parts: Vec<&str> = Vec::new();
    let absolute = path.starts_with('/');
    for seg in path.split('/') {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            if !parts.is_empty() && parts.last() != Some(&"..") {
                parts.pop();
            } else if !absolute {
                parts.push("..");
            }
        } else {
            parts.push(seg);
        }
    }
    if absolute {
        format!("/{}", parts.join("/"))
    } else if parts.is_empty() {
        ".".to_string()
    } else {
        parts.join("/")
    }
}

fn resolve_rel_target(base_dir: &str, root_prefix: &str, target: &str) -> Option<String> {
    let stripped = target.trim();
    if stripped.is_empty() || stripped.contains('\\') {
        return None;
    }
    let head = stripped.split('/').next().unwrap_or("");
    if head.contains(':') {
        return None;
    }
    let clean = stripped
        .split('#')
        .next()
        .unwrap_or("")
        .trim_start_matches('/');
    let prefix_slash = format!("{root_prefix}/");
    let normalized = if clean.starts_with(&prefix_slash) {
        posix_normpath(clean)
    } else {
        posix_normpath(&format!("{base_dir}/{clean}"))
    };
    if normalized.starts_with('/')
        || normalized.split('/').any(|p| p == "..")
        || !normalized.starts_with(&prefix_slash)
    {
        return None;
    }
    Some(normalized)
}

fn escape_md_cell(value: &str) -> String {
    value
        .replace('|', "\\|")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn render_markdown_table(rows: &[Vec<String>]) -> String {
    if rows.is_empty() {
        return String::new();
    }
    let width = rows.iter().map(Vec::len).max().unwrap_or(0);
    if width == 0 {
        return String::new();
    }
    let pad = |row: &[String]| -> Vec<String> {
        let mut out: Vec<String> = row.iter().map(|c| escape_md_cell(c)).collect();
        out.resize(width, String::new());
        out
    };
    let mut lines = Vec::with_capacity(rows.len() + 1);
    lines.push(format!("| {} |", pad(&rows[0]).join(" | ")));
    lines.push(format!("| {} |", vec!["---"; width].join(" | ")));
    for row in &rows[1..] {
        lines.push(format!("| {} |", pad(row).join(" | ")));
    }
    lines.join("\n")
}

fn read_core_properties(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    budget: &mut ReadBudget,
) -> Result<Map<String, Value>, RpcError> {
    let mut meta = Map::new();
    if let Some(core) = read_xml_member(archive, "docProps/core.xml", budget)? {
        for elem in core.descendants() {
            let text = elem.text.trim();
            if text.is_empty() {
                continue;
            }
            match elem.local() {
                "title" => {
                    meta.insert("title".to_string(), Value::String(text.to_string()));
                }
                "creator" => {
                    meta.insert("creator".to_string(), Value::String(text.to_string()));
                }
                _ => {}
            }
        }
    }
    Ok(meta)
}

fn extract_docx_paragraph(paragraph: &XmlNode) -> String {
    let mut heading_level = 0usize;
    for child in paragraph.descendants() {
        if child.local() == "pStyle" {
            if let Some(val) = child.attr_local("val") {
                let trimmed = val.trim();
                if let Some(caps) = HEADING_STYLE_RE.captures(trimmed) {
                    heading_level = caps
                        .get(1)
                        .and_then(|m| m.as_str().parse().ok())
                        .unwrap_or(0);
                } else if trimmed.eq_ignore_ascii_case("title") {
                    heading_level = 1;
                }
            }
        }
    }
    let mut parts = String::new();
    for node in paragraph.descendants() {
        match node.local() {
            "t" if !node.text.is_empty() => parts.push_str(&node.text),
            "tab" => parts.push('\t'),
            "br" => parts.push('\n'),
            _ => {}
        }
    }
    let text = parts.trim();
    if text.is_empty() {
        return String::new();
    }
    if heading_level > 0 {
        format!("{} {text}", "#".repeat(heading_level))
    } else {
        text.to_string()
    }
}

fn extract_docx_table(table: &XmlNode) -> String {
    let mut rows: Vec<Vec<String>> = Vec::new();
    for child in &table.children {
        if child.local() != "tr" {
            continue;
        }
        let mut cells: Vec<String> = Vec::new();
        for cell in &child.children {
            if cell.local() != "tc" {
                continue;
            }
            let lines: Vec<String> = cell
                .children
                .iter()
                .filter(|p| p.local() == "p")
                .map(extract_docx_paragraph)
                .filter(|s| !s.is_empty())
                .collect();
            cells.push(lines.join(" "));
        }
        if !cells.is_empty() {
            rows.push(cells);
        }
    }
    render_markdown_table(&rows)
}

fn extract_docx(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    budget: &mut ReadBudget,
) -> Result<(String, Vec<String>, Value), RpcError> {
    let root = read_xml_member(archive, "word/document.xml", budget)?
        .ok_or_else(|| RpcError::value_error("DOCX archive is missing word/document.xml"))?;
    let body = root
        .children
        .iter()
        .find(|e| e.local() == "body")
        .unwrap_or(&root);
    let mut blocks = Vec::new();
    for child in &body.children {
        match child.local() {
            "p" => {
                let rendered = extract_docx_paragraph(child);
                if !rendered.is_empty() {
                    blocks.push(rendered);
                }
            }
            "tbl" => {
                let rendered = extract_docx_table(child);
                if !rendered.is_empty() {
                    blocks.push(rendered);
                }
            }
            _ => {}
        }
    }
    let text = blocks.join("\n\n").trim().to_string();
    let pages = if text.is_empty() {
        Vec::new()
    } else {
        vec![text.clone()]
    };
    let mut meta = Map::new();
    meta.insert("format".to_string(), Value::String("docx".to_string()));
    meta.insert("section_count".to_string(), json!(blocks.len()));
    for (k, v) in read_core_properties(archive, budget)? {
        meta.insert(k, v);
    }
    Ok((text, pages, Value::Object(meta)))
}

fn col_letters_to_index(col: &str) -> usize {
    let mut index = 0usize;
    for ch in col.to_ascii_uppercase().bytes() {
        index = index * 26 + (ch - b'A' + 1) as usize;
    }
    index.saturating_sub(1)
}

fn read_shared_strings(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    budget: &mut ReadBudget,
) -> Result<Vec<String>, RpcError> {
    let Some(root) = read_xml_member(archive, "xl/sharedStrings.xml", budget)? else {
        return Ok(Vec::new());
    };
    let mut strings = Vec::new();
    for si in &root.children {
        if si.local() != "si" {
            continue;
        }
        let mut buf = String::new();
        for node in si.descendants() {
            if node.local() == "t" {
                buf.push_str(&node.text);
            }
        }
        strings.push(buf);
    }
    Ok(strings)
}

fn resolve_xlsx_sheets(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    budget: &mut ReadBudget,
    names: &HashSet<String>,
) -> Result<(Vec<(String, String)>, bool), RpcError> {
    let workbook = read_xml_member(archive, "xl/workbook.xml", budget)?
        .ok_or_else(|| RpcError::value_error("XLSX archive is missing xl/workbook.xml"))?;
    let mut rel_map: HashMap<String, String> = HashMap::new();
    if let Some(rels) = read_xml_member(archive, "xl/_rels/workbook.xml.rels", budget)? {
        for rel in &rels.children {
            if rel.local() != "Relationship" {
                continue;
            }
            if rel
                .attr("TargetMode")
                .is_some_and(|m| m.trim().eq_ignore_ascii_case("external"))
            {
                continue;
            }
            if let (Some(rid), Some(target)) = (rel.attr("Id"), rel.attr("Target")) {
                if let Some(resolved) = resolve_rel_target("xl", "xl", target) {
                    rel_map.insert(rid.to_string(), resolved);
                }
            }
        }
    }

    let mut sheets: Vec<(String, String)> = Vec::new();
    let mut seen_paths = HashSet::new();
    let mut truncated = false;
    for elem in workbook.descendants() {
        if elem.local() != "sheet" {
            continue;
        }
        let name = elem
            .attr("name")
            .map(str::to_string)
            .unwrap_or_else(|| format!("Sheet{}", sheets.len() + 1));
        if let Some(rid) = elem.attr_local("id") {
            if let Some(target_path) = rel_map.get(rid) {
                if seen_paths.contains(target_path) {
                    continue;
                }
                if sheets.len() >= MAX_XLSX_SHEETS {
                    truncated = true;
                    break;
                }
                seen_paths.insert(target_path.clone());
                sheets.push((name, target_path.clone()));
            }
        }
    }
    if sheets.is_empty() {
        let mut sheet_paths: Vec<String> = names
            .iter()
            .filter(|n| n.starts_with("xl/worksheets/sheet") && n.ends_with(".xml"))
            .cloned()
            .collect();
        sheet_paths.sort();
        if sheet_paths.len() > MAX_XLSX_SHEETS {
            truncated = true;
            sheet_paths.truncate(MAX_XLSX_SHEETS);
        }
        sheets = sheet_paths
            .into_iter()
            .enumerate()
            .map(|(i, p)| (format!("Sheet{}", i + 1), p))
            .collect();
    }
    Ok((sheets, truncated))
}

fn extract_xlsx_cell_value(cell: &XmlNode, shared_strings: &[String]) -> String {
    let cell_type = cell.attr("t").unwrap_or("");
    if cell_type == "inlineStr" {
        let mut buf = String::new();
        for node in cell.descendants() {
            if node.local() == "t" {
                buf.push_str(&node.text);
            }
        }
        return buf;
    }
    let Some(v_node) = cell.children.iter().find(|c| c.local() == "v") else {
        return String::new();
    };
    let raw = v_node.text.as_str();
    if cell_type == "s" {
        if let Ok(idx) = raw.parse::<usize>() {
            if let Some(s) = shared_strings.get(idx) {
                return s.clone();
            }
        }
        return raw.to_string();
    }
    if cell_type == "b" {
        return if raw == "1" {
            "TRUE".to_string()
        } else {
            "FALSE".to_string()
        };
    }
    raw.to_string()
}

fn extract_xlsx(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    budget: &mut ReadBudget,
    names: &HashSet<String>,
) -> Result<(String, Vec<String>, Value), RpcError> {
    let shared_strings = read_shared_strings(archive, budget)?;
    let (sheets, mut truncated) = resolve_xlsx_sheets(archive, budget, names)?;
    let mut pages = Vec::new();

    for (name, path) in sheets {
        let Some(sheet_root) = read_xml_member(archive, &path, budget)? else {
            continue;
        };
        let sheet_data = sheet_root
            .descendants()
            .into_iter()
            .find(|e| e.local() == "sheetData")
            .unwrap_or(&sheet_root);
        let mut row_elems: Vec<&XmlNode> = sheet_data
            .children
            .iter()
            .filter(|e| e.local() == "row")
            .collect();
        if row_elems.len() > MAX_XLSX_ROWS_PER_SHEET {
            truncated = true;
            row_elems.truncate(MAX_XLSX_ROWS_PER_SHEET);
        }
        let mut rows: Vec<Vec<String>> = Vec::new();
        let mut max_cols = 0usize;
        for row_elem in row_elems {
            let mut row_cells: BTreeMap<usize, String> = BTreeMap::new();
            let mut next_col = 0usize;
            for cell in &row_elem.children {
                if cell.local() != "c" {
                    continue;
                }
                let r_attr = cell.attr("r").unwrap_or("");
                let col_idx = if let Some(caps) = CELL_COL_RE.captures(r_attr) {
                    let letters = caps.get(1).unwrap().as_str();
                    if letters.len() > MAX_XLSX_COL_LETTERS {
                        truncated = true;
                        continue;
                    }
                    col_letters_to_index(letters)
                } else {
                    next_col
                };
                if col_idx >= MAX_XLSX_COLS_PER_SHEET {
                    truncated = true;
                    continue;
                }
                next_col = col_idx + 1;
                row_cells.insert(col_idx, extract_xlsx_cell_value(cell, &shared_strings));
            }
            if row_cells.is_empty() {
                continue;
            }
            let row_width = row_cells.keys().next_back().copied().unwrap_or(0) + 1;
            max_cols = max_cols.max(row_width);
            let row_list: Vec<String> = (0..row_width)
                .map(|idx| row_cells.remove(&idx).unwrap_or_default())
                .collect();
            if row_list.iter().any(|c| !c.trim().is_empty()) {
                rows.push(row_list);
            }
        }
        if rows.is_empty() {
            continue;
        }
        for row in &mut rows {
            row.resize(max_cols, String::new());
        }
        let table_md = render_markdown_table(&rows);
        if !table_md.is_empty() {
            pages.push(format!("## Sheet: {name}\n\n{table_md}"));
        }
    }

    let text = pages.join("\n\n").trim().to_string();
    let mut meta = Map::new();
    meta.insert("format".to_string(), Value::String("xlsx".to_string()));
    meta.insert("section_count".to_string(), json!(pages.len()));
    meta.insert("truncated".to_string(), json!(truncated));
    for (k, v) in read_core_properties(archive, budget)? {
        meta.insert(k, v);
    }
    Ok((text, pages, Value::Object(meta)))
}

fn extract_a_paragraphs(root: &XmlNode) -> Vec<String> {
    let mut lines = Vec::new();
    for elem in root.descendants() {
        if elem.local() != "p" {
            continue;
        }
        let mut text = String::new();
        for node in elem.descendants() {
            if node.local() == "t" && !node.text.is_empty() {
                text.push_str(&node.text);
            }
        }
        let trimmed = text.trim();
        if !trimmed.is_empty() {
            lines.push(trimmed.to_string());
        }
    }
    lines
}

fn resolve_slide_notes_path(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    slide_number: &str,
    budget: &mut ReadBudget,
    names: &HashSet<String>,
) -> Result<Option<String>, RpcError> {
    let rels_path = format!("ppt/slides/_rels/slide{slide_number}.xml.rels");
    if let Some(rels) = read_xml_member(archive, &rels_path, budget)? {
        for rel in &rels.children {
            if rel.local() != "Relationship" {
                continue;
            }
            if rel
                .attr("TargetMode")
                .is_some_and(|m| m.trim().eq_ignore_ascii_case("external"))
            {
                continue;
            }
            let rel_type = rel.attr("Type").unwrap_or("");
            let target = rel.attr("Target").unwrap_or("");
            if rel_type.ends_with("/notesSlide") && !target.is_empty() {
                if let Some(resolved) = resolve_rel_target("ppt/slides", "ppt", target) {
                    if names.contains(&resolved) {
                        return Ok(Some(resolved));
                    }
                }
            }
        }
    }
    let fallback = format!("ppt/notesSlides/notesSlide{slide_number}.xml");
    if names.contains(&fallback) {
        Ok(Some(fallback))
    } else {
        Ok(None)
    }
}

fn extract_pptx(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    budget: &mut ReadBudget,
    names: &HashSet<String>,
) -> Result<(String, Vec<String>, Value), RpcError> {
    let mut slide_entries: Vec<(usize, String, String)> = Vec::new();
    let mut seen_slides = HashSet::new();
    for i in 0..archive.len() {
        let name = archive
            .by_index_raw(i)
            .map_err(|err| RpcError::value_error(format!("invalid OOXML ZIP archive: {err}")))?
            .name()
            .to_string();
        if let Some(caps) = SLIDE_INDEX_RE.captures(&name) {
            if seen_slides.insert(name.clone()) {
                let s_str = caps.get(1).unwrap().as_str().to_string();
                let s_num = s_str.parse::<usize>().unwrap_or(0);
                slide_entries.push((s_num, s_str, name));
            }
        }
    }
    slide_entries.sort_by_key(|(num, _, _)| *num);
    let truncated = slide_entries.len() > MAX_PPTX_SLIDES;
    if truncated {
        slide_entries.truncate(MAX_PPTX_SLIDES);
    }

    let mut pages = Vec::new();
    for (slide_num, slide_str, slide_path) in slide_entries {
        let Some(slide_root) = read_xml_member(archive, &slide_path, budget)? else {
            continue;
        };
        let body_lines = extract_a_paragraphs(&slide_root);
        let mut notes_lines = Vec::new();
        if let Some(notes_path) = resolve_slide_notes_path(archive, &slide_str, budget, names)? {
            if let Some(notes_root) = read_xml_member(archive, &notes_path, budget)? {
                notes_lines = extract_a_paragraphs(&notes_root);
            }
        }
        let mut parts = vec![format!("## Slide {slide_num}")];
        if !body_lines.is_empty() {
            parts.push(body_lines.join("\n"));
        }
        if !notes_lines.is_empty() {
            parts.push(format!("> Notes: {}", notes_lines.join(" ")));
        }
        if !body_lines.is_empty() || !notes_lines.is_empty() {
            pages.push(parts.join("\n\n"));
        }
    }

    let text = pages.join("\n\n").trim().to_string();
    let mut meta = Map::new();
    meta.insert("format".to_string(), Value::String("pptx".to_string()));
    meta.insert("section_count".to_string(), json!(pages.len()));
    meta.insert("truncated".to_string(), json!(truncated));
    for (k, v) in read_core_properties(archive, budget)? {
        meta.insert(k, v);
    }
    Ok((text, pages, Value::Object(meta)))
}

pub fn extract_office(
    content: &[u8],
    fmt: Option<&str>,
) -> Result<(String, Vec<String>, Value), RpcError> {
    let detected = match fmt {
        Some(f) => Some(f),
        None => detect_office_format(content)?,
    };
    let Some(format) = detected.filter(|f| matches!(*f, "docx" | "xlsx" | "pptx")) else {
        return Err(RpcError::value_error(
            "content is not a supported OOXML document",
        ));
    };
    let mut archive = ZipArchive::new(Cursor::new(content))
        .map_err(|_| RpcError::value_error("invalid OOXML ZIP archive"))?;
    let names = validate_zip_limits(&mut archive)?;
    let mut budget = ReadBudget {
        max_total_bytes: MAX_UNCOMPRESSED_BYTES,
        max_member_bytes: MAX_MEMBER_BYTES,
        total_bytes: 0,
    };
    match format {
        "docx" => extract_docx(&mut archive, &mut budget),
        "xlsx" => extract_xlsx(&mut archive, &mut budget, &names),
        "pptx" => extract_pptx(&mut archive, &mut budget, &names),
        _ => unreachable!(),
    }
}

pub fn rpc_has_ooxml_marker(params: &Value) -> Result<Value, RpcError> {
    let bytes = read_binary_input(params)?;
    Ok(json!({ "is_ooxml": has_ooxml_marker(&bytes) }))
}

pub fn rpc_detect_office_format(params: &Value) -> Result<Value, RpcError> {
    let bytes = read_binary_input(params)?;
    let fmt = detect_office_format(&bytes)?;
    Ok(json!({ "format": fmt }))
}

pub fn rpc_extract_office(params: &Value) -> Result<Value, RpcError> {
    let bytes = read_binary_input(params)?;
    let fmt = opt_str(params, "fmt");
    let (text, pages, metadata) = extract_office(&bytes, fmt)?;
    Ok(json!({ "text": text, "pages": pages, "metadata": metadata }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use zip::write::SimpleFileOptions;
    use zip::ZipWriter;

    #[test]
    fn rejects_raw_backslash_member_path() {
        let mut buf = Cursor::new(Vec::new());
        {
            let mut zw = ZipWriter::new(&mut buf);
            zw.start_file("word/document.xml", SimpleFileOptions::default())
                .unwrap();
            zw.write_all(b"<w:document/>").unwrap();
            zw.start_file("sub_evil.xml", SimpleFileOptions::default())
                .unwrap();
            zw.write_all(b"<x/>").unwrap();
            zw.finish().unwrap();
        }
        let raw = buf.into_inner();
        let needle = b"sub_evil.xml";
        let mut patched = raw.clone();
        for pos in 0..patched.len().saturating_sub(needle.len()) {
            if &patched[pos..pos + needle.len()] == needle {
                patched[pos + 3] = b'\\';
            }
        }
        let err = extract_office(&patched, None).unwrap_err();
        assert_eq!(err.code, "OfficeSecurityError");
    }
}
