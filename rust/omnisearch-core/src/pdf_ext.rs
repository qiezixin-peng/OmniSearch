use lopdf::{Document, Object};
use serde_json::{json, Map, Value};

use crate::rpc::RpcError;
use crate::url_util::read_binary_input;

fn decode_pdf_string(obj: &Object) -> Option<String> {
    match obj {
        Object::String(bytes, _) => {
            if bytes.starts_with(&[0xFE, 0xFF]) {
                let u16s: Vec<u16> = bytes[2..]
                    .as_chunks::<2>()
                    .0
                    .iter()
                    .map(|c| u16::from_be_bytes([c[0], c[1]]))
                    .collect();
                Some(String::from_utf16_lossy(&u16s))
            } else {
                Some(String::from_utf8_lossy(bytes).into_owned())
            }
        }
        _ => None,
    }
}

fn extract_info_metadata(doc: &Document) -> Value {
    let mut map = Map::new();
    let keys = [
        ("Title", "title"),
        ("Author", "author"),
        ("Subject", "subject"),
        ("Keywords", "keywords"),
        ("Creator", "creator"),
        ("Producer", "producer"),
        ("CreationDate", "creationDate"),
        ("ModDate", "modDate"),
    ];
    if let Ok(info_obj) = doc.trailer.get(b"Info") {
        let info_dict = match info_obj {
            Object::Reference(id) => doc.get_dictionary(*id).ok(),
            Object::Dictionary(d) => Some(d),
            _ => None,
        };
        if let Some(dict) = info_dict {
            for (pdf_key, out_key) in keys {
                if let Ok(val) = dict.get(pdf_key.as_bytes()) {
                    let resolved = match val {
                        Object::Reference(id) => doc.get_object(*id).ok(),
                        other => Some(other),
                    };
                    if let Some(s) = resolved.and_then(decode_pdf_string) {
                        if !s.is_empty() {
                            map.insert(out_key.to_string(), Value::String(s));
                        }
                    }
                }
            }
        }
    }
    Value::Object(map)
}

pub fn extract_pdf(content: &[u8]) -> Result<(String, Vec<String>, Value), RpcError> {
    let doc = Document::load_mem(content)
        .map_err(|err| RpcError::value_error(format!("invalid PDF document: {err}")))?;
    let page_map = doc.get_pages();
    let page_count = page_map.len();
    let pdf_metadata = extract_info_metadata(&doc);

    let pages: Vec<String> = match pdf_extract::extract_text_from_mem_by_pages(content) {
        Ok(extracted) if !extracted.is_empty() => extracted
            .into_iter()
            .map(|p| p.trim().to_string())
            .collect(),
        _ => page_map
            .keys()
            .map(|&page_num| {
                doc.extract_text(&[page_num])
                    .unwrap_or_default()
                    .trim()
                    .to_string()
            })
            .collect(),
    };

    let text = pages
        .iter()
        .enumerate()
        .filter(|(_, page)| !page.is_empty())
        .map(|(idx, page)| format!("<!-- page {} -->\n{page}", idx + 1))
        .collect::<Vec<_>>()
        .join("\n\n");

    let metadata = json!({
        "page_count": page_count,
        "pdf_metadata": pdf_metadata,
    });
    Ok((text, pages, metadata))
}

pub fn rpc_extract_pdf(params: &Value) -> Result<Value, RpcError> {
    let bytes = read_binary_input(params)?;
    let (text, pages, metadata) = extract_pdf(&bytes)?;
    Ok(json!({
        "text": text,
        "pages": pages,
        "metadata": metadata,
    }))
}
