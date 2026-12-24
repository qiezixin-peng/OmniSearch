use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::rpc::{req_str, RpcError};

pub fn chunk_text(text: &str, chunk_size: usize, overlap: usize) -> Vec<Value> {
    if text.is_empty() {
        return Vec::new();
    }
    let effective_size = chunk_size;
    let step = effective_size.saturating_sub(overlap).max(1);
    let char_indices: Vec<(usize, char)> = text.char_indices().collect();
    let total_chars = char_indices.len();

    let mut chunks = Vec::new();
    let mut start = 0usize;
    let mut ordinal = 0usize;
    while start < total_chars {
        let end = (start + effective_size).min(total_chars);
        let byte_start = char_indices[start].0;
        let byte_end = if end < total_chars {
            char_indices[end].0
        } else {
            text.len()
        };
        chunks.push(json!({
            "ordinal": ordinal,
            "start_offset": start,
            "end_offset": end,
            "text": &text[byte_start..byte_end],
        }));
        start += step;
        ordinal += 1;
    }
    chunks
}

pub fn sha256_hex(text: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(text.as_bytes());
    hex::encode(hasher.finalize())
}

pub fn rpc_chunk_text(params: &Value) -> Result<Value, RpcError> {
    let text = req_str(params, "text")?;
    let chunk_size = params
        .get("chunk_size")
        .and_then(Value::as_u64)
        .unwrap_or(4000) as usize;
    let overlap = params.get("overlap").and_then(Value::as_u64).unwrap_or(400) as usize;
    if chunk_size == 0 {
        return Err(RpcError::value_error("chunk_size must be positive"));
    }
    Ok(json!({ "chunks": chunk_text(text, chunk_size, overlap) }))
}

pub fn rpc_sha256_hex(params: &Value) -> Result<Value, RpcError> {
    let text = req_str(params, "text")?;
    Ok(json!({ "hash": sha256_hex(text) }))
}
