use std::sync::LazyLock;

use regex::{Regex, RegexBuilder};
use serde_json::{json, Value};

use crate::rpc::{req_str, RpcError};

static WORD_TOKEN_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)[a-z0-9\u{4e00}-\u{9fff}]{2,}").unwrap());
static INT_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"-?\d+").unwrap());
static FLOAT_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"-?\d+(?:\.\d+)?").unwrap());
static BULLET_PREFIX_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\s*[-*•]\s*").unwrap());
static ARRAY_SPLIT_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[,;、]\s*|\s+\|\s+").unwrap());

fn safe_regex(pattern: &str) -> Result<Regex, regex::Error> {
    RegexBuilder::new(pattern)
        .size_limit(1 << 20)
        .dfa_size_limit(1 << 20)
        .build()
}

fn byte_to_char_offset(text: &str, byte_idx: usize) -> usize {
    text[..byte_idx].chars().count()
}

fn field_aliases(name: &str, schema: &Value) -> Vec<String> {
    let mut aliases = Vec::new();
    for cand in [
        name.to_string(),
        name.replace('_', " "),
        name.replace('_', "-"),
    ] {
        if !cand.is_empty() && !aliases.contains(&cand) {
            aliases.push(cand);
        }
    }
    if let Some(title) = schema.get("title").and_then(Value::as_str) {
        let trimmed = title.trim();
        if !trimmed.is_empty() && !aliases.iter().any(|a| a == trimmed) {
            aliases.push(trimmed.to_string());
        }
    }
    aliases
}

fn strip_wrapping(value: &str) -> String {
    let mut cleaned = value.trim();
    if cleaned.len() >= 2
        && ((cleaned.starts_with('`') && cleaned.ends_with('`'))
            || (cleaned.starts_with('"') && cleaned.ends_with('"'))
            || (cleaned.starts_with('\'') && cleaned.ends_with('\'')))
    {
        cleaned = cleaned[1..cleaned.len() - 1].trim();
    }
    if cleaned.starts_with("**") && cleaned.ends_with("**") && cleaned.len() > 4 {
        cleaned = cleaned[2..cleaned.len() - 2].trim();
    }
    cleaned.to_string()
}

fn primary_target_type(field_schema: &Value) -> Option<&str> {
    match field_schema.get("type") {
        Some(Value::String(s)) => Some(s.as_str()),
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(Value::as_str)
            .find(|t| *t != "null")
            .or_else(|| arr.first().and_then(Value::as_str)),
        _ => None,
    }
}

fn coerce_scalar(raw: &str, field_schema: &Value) -> Option<Value> {
    let cleaned = strip_wrapping(raw);
    if cleaned.is_empty() {
        return None;
    }
    let target_type = primary_target_type(field_schema);
    if target_type == Some("integer") {
        let no_commas = cleaned.replace(',', "");
        let m = INT_RE.find(&no_commas)?;
        let n: i64 = m.as_str().parse().ok()?;
        return Some(json!(n));
    }
    if target_type == Some("number") {
        let no_commas = cleaned.replace(',', "");
        let m = FLOAT_RE.find(&no_commas)?;
        let f: f64 = m.as_str().parse().ok()?;
        return Some(json!(f));
    }
    if target_type == Some("boolean") {
        let lowered = cleaned.to_lowercase();
        if matches!(
            lowered.as_str(),
            "true" | "yes" | "y" | "1" | "enabled" | "on"
        ) {
            return Some(Value::Bool(true));
        }
        if matches!(
            lowered.as_str(),
            "false" | "no" | "n" | "0" | "disabled" | "off"
        ) {
            return Some(Value::Bool(false));
        }
        return None;
    }
    if let Some(enums) = field_schema.get("enum").and_then(Value::as_array) {
        let lowered = cleaned.to_lowercase();
        for allowed in enums {
            if let Some(s) = allowed.as_str() {
                if s.to_lowercase() == lowered {
                    return Some(Value::String(s.to_string()));
                }
            }
        }
    }
    Some(Value::String(cleaned))
}

fn coerce_value(raw: &str, field_schema: &Value) -> Option<Value> {
    if primary_target_type(field_schema) == Some("array") {
        let default_item = json!({ "type": "string" });
        let item_schema = field_schema
            .get("items")
            .filter(|v| v.is_object())
            .unwrap_or(&default_item);
        let mut items = Vec::new();
        for part in ARRAY_SPLIT_RE.split(raw) {
            let cleaned = BULLET_PREFIX_RE.replace(part, "");
            let trimmed = cleaned.trim();
            if trimmed.is_empty() {
                continue;
            }
            if let Some(v) = coerce_scalar(trimmed, item_schema) {
                items.push(v);
            }
        }
        return if items.is_empty() {
            None
        } else {
            Some(Value::Array(items))
        };
    }
    coerce_scalar(raw, field_schema)
}

pub fn match_field_in_chunk(field_name: &str, field_schema: &Value, chunk_text: &str) -> Value {
    let aliases = field_aliases(field_name, field_schema);
    let alias_group = aliases
        .iter()
        .map(|a| regex::escape(a))
        .collect::<Vec<_>>()
        .join("|");
    let kv_pat = format!(
        r"(?im)^[ \t]*(?:[-*•]\s*)?(?:\*\*|__)?(?:{alias_group})(?:\*\*|__)?[ \t]*[:：=][ \t]*(.+?)[ \t]*$"
    );
    let table_pat = format!(
        r"(?im)^[ \t]*\|[ \t]*(?:\*\*|__)?(?:{alias_group})(?:\*\*|__)?[ \t]*\|[ \t]*([^|\n]+?)[ \t]*\|"
    );

    let field_pat_re = field_schema
        .get("pattern")
        .and_then(Value::as_str)
        .and_then(|p| safe_regex(p).ok());

    for pat in [&kv_pat, &table_pat] {
        if let Ok(re) = safe_regex(pat) {
            for caps in re.captures_iter(chunk_text) {
                let whole = caps.get(0).unwrap();
                let raw_val = caps.get(1).unwrap().as_str().trim();
                if raw_val.is_empty() || raw_val.chars().all(|c| c == '-' || c == ':') {
                    continue;
                }
                let Some(coerced) = coerce_value(raw_val, field_schema) else {
                    continue;
                };
                if let Some(s) = coerced.as_str() {
                    if let Some(ref pat_re) = field_pat_re {
                        if !pat_re.is_match(s) {
                            continue;
                        }
                    } else if field_schema.get("pattern").is_some_and(Value::is_string) {
                        continue;
                    }
                }
                return json!({
                    "matched": true,
                    "value": coerced,
                    "local_start": byte_to_char_offset(chunk_text, whole.start()),
                    "local_end": byte_to_char_offset(chunk_text, whole.end()),
                    "excerpt": whole.as_str().trim(),
                });
            }
        }
    }

    if let Some(pattern) = field_schema.get("pattern").and_then(Value::as_str) {
        let Ok(re) = safe_regex(pattern) else {
            return json!({ "matched": false });
        };
        if let Some(m) = re.find(chunk_text) {
            if let Some(coerced) = coerce_value(m.as_str(), field_schema) {
                return json!({
                    "matched": true,
                    "value": coerced,
                    "local_start": byte_to_char_offset(chunk_text, m.start()),
                    "local_end": byte_to_char_offset(chunk_text, m.end()),
                    "excerpt": m.as_str().trim(),
                });
            }
        }
    }
    json!({ "matched": false })
}

fn find_excerpt_offsets(chunk_text: &str, needle: &str) -> Option<(usize, usize, String)> {
    if needle.is_empty() {
        return None;
    }
    if let Some(byte_idx) = chunk_text.find(needle) {
        let start = byte_to_char_offset(chunk_text, byte_idx);
        let end = start + needle.chars().count();
        return Some((start, end, needle.to_string()));
    }
    let lowered_chunk = chunk_text.to_lowercase();
    let lowered_needle = needle.to_lowercase();
    if let Some(byte_idx) = lowered_chunk.find(&lowered_needle) {
        let start = lowered_chunk[..byte_idx].chars().count();
        let needle_len = needle.chars().count();
        let orig_excerpt: String = chunk_text.chars().skip(start).take(needle_len).collect();
        return Some((start, start + needle_len, orig_excerpt));
    }
    None
}

fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Null => "None".to_string(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

pub fn ground_model_field(
    field_path: &str,
    value: &Value,
    passages: &[Value],
    hint: Option<&Value>,
) -> Value {
    let mut search_terms: Vec<String> = Vec::new();
    if let Some(h) = hint {
        if let Some(ex) = h.get("excerpt").and_then(Value::as_str) {
            let trimmed = ex.trim();
            if !trimmed.is_empty() {
                search_terms.push(trimmed.to_string());
            }
        }
    }
    match value {
        Value::Array(arr) => {
            for item in arr {
                let s = py_str(item);
                if !s.trim().is_empty() {
                    search_terms.push(s);
                }
            }
        }
        Value::Bool(_) => {}
        other => {
            search_terms.push(py_str(other));
        }
    }

    let hint_idx: Option<usize> = hint
        .and_then(|h| h.get("passage_index"))
        .and_then(Value::as_i64)
        .filter(|&i| i >= 0 && (i as usize) < passages.len())
        .map(|i| i as usize);

    let mut ordered_indices: Vec<usize> = Vec::with_capacity(passages.len());
    if let Some(idx) = hint_idx {
        ordered_indices.push(idx);
        for i in 0..passages.len() {
            if i != idx {
                ordered_indices.push(i);
            }
        }
    } else {
        ordered_indices.extend(0..passages.len());
    }

    for &idx in &ordered_indices {
        let text = passages[idx]
            .get("text")
            .and_then(Value::as_str)
            .unwrap_or("");
        for term in &search_terms {
            if let Some((start, end, excerpt)) = find_excerpt_offsets(text, term) {
                return json!({
                    "grounded": true,
                    "passage_index": idx,
                    "local_start": start,
                    "local_end": end,
                    "excerpt": excerpt,
                });
            }
        }
    }

    if let Some(idx) = hint_idx {
        let text = passages[idx]
            .get("text")
            .and_then(Value::as_str)
            .unwrap_or("");
        let text_len = text.chars().count();
        let fallback_slice: String = text.chars().take(160).collect();
        let snippet = hint
            .and_then(|h| h.get("excerpt"))
            .and_then(|v| if v.is_null() { None } else { Some(py_str(v)) })
            .filter(|s| !s.is_empty())
            .unwrap_or(fallback_slice);
        return json!({
            "grounded": true,
            "passage_index": idx,
            "local_start": 0,
            "local_end": text_len.min(160),
            "excerpt": snippet.trim(),
        });
    }

    let leaf = field_path
        .rsplit('.')
        .next()
        .unwrap_or(field_path)
        .replace('_', " ");
    let leaf_tokens: Vec<String> = WORD_TOKEN_RE
        .find_iter(&leaf)
        .map(|m| m.as_str().to_lowercase())
        .collect();
    for &idx in &ordered_indices {
        let text = passages[idx]
            .get("text")
            .and_then(Value::as_str)
            .unwrap_or("");
        let lowered = text.to_lowercase();
        if leaf_tokens.iter().any(|tok| lowered.contains(tok)) {
            let text_len = text.chars().count();
            let snippet = text
                .chars()
                .take(160)
                .collect::<String>()
                .trim()
                .to_string();
            let snip_len = snippet.chars().count();
            return json!({
                "grounded": true,
                "passage_index": idx,
                "local_start": 0,
                "local_end": text_len.min(snip_len),
                "excerpt": snippet,
            });
        }
    }

    json!({ "grounded": false })
}

pub fn collect_missing_required(schema: &Value, data: &Value, prefix: &str) -> Vec<String> {
    let mut missing = Vec::new();
    let data_obj = data.as_object();
    if let Some(required) = schema.get("required").and_then(Value::as_array) {
        for req_val in required {
            if let Some(req_key) = req_val.as_str() {
                let full_key = if prefix.is_empty() {
                    req_key.to_string()
                } else {
                    format!("{prefix}.{req_key}")
                };
                let present_non_null = data_obj
                    .and_then(|m| m.get(req_key))
                    .is_some_and(|v| !v.is_null());
                if !present_non_null {
                    missing.push(full_key);
                }
            }
        }
    }
    if let Some(props) = schema.get("properties").and_then(Value::as_object) {
        for (prop_key, prop_schema) in props {
            if prop_schema.get("type").and_then(Value::as_str) == Some("object") {
                if let Some(nested) = data_obj
                    .and_then(|m| m.get(prop_key))
                    .filter(|v| v.is_object())
                {
                    let full_key = if prefix.is_empty() {
                        prop_key.clone()
                    } else {
                        format!("{prefix}.{prop_key}")
                    };
                    missing.extend(collect_missing_required(prop_schema, nested, &full_key));
                }
            }
        }
    }
    missing
}

// --- Pure-Rust JSON Schema Draft 2020-12 validator matching Python `jsonschema` error format ---

fn py_repr(v: &Value) -> String {
    match v {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => {
            if s.contains('\'') && !s.contains('"') {
                format!("\"{s}\"")
            } else {
                let escaped = s.replace('\\', "\\\\").replace('\'', "\\'");
                format!("'{escaped}'")
            }
        }
        Value::Array(arr) => {
            let inner: Vec<String> = arr.iter().map(py_repr).collect();
            format!("[{}]", inner.join(", "))
        }
        Value::Object(map) => {
            let inner: Vec<String> = map
                .iter()
                .map(|(k, val)| format!("{}: {}", py_repr(&Value::String(k.clone())), py_repr(val)))
                .collect();
            format!("{{{}}}", inner.join(", "))
        }
    }
}

fn is_type(instance: &Value, expected: &str) -> bool {
    match expected {
        "object" => instance.is_object(),
        "array" => instance.is_array(),
        "string" => instance.is_string(),
        "boolean" => instance.is_boolean(),
        "null" => instance.is_null(),
        "number" => instance.is_number(),
        "integer" => match instance.as_i64() {
            Some(_) => true,
            None => instance
                .as_f64()
                .is_some_and(|f| f.is_finite() && f.fract() == 0.0),
        },
        _ => false,
    }
}

fn json_equal(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(na), Value::Number(nb)) => na.as_f64() == nb.as_f64(),
        (Value::Array(aa), Value::Array(ab)) => {
            aa.len() == ab.len() && aa.iter().zip(ab.iter()).all(|(x, y)| json_equal(x, y))
        }
        (Value::Object(oa), Value::Object(ob)) => {
            oa.len() == ob.len()
                && oa
                    .iter()
                    .all(|(k, v)| ob.get(k).is_some_and(|vb| json_equal(v, vb)))
        }
        _ => a == b,
    }
}

fn validate_node(
    schema: &Value,
    instance: &Value,
    path: &[String],
    errors: &mut Vec<(Vec<String>, String)>,
) {
    let Some(schema_obj) = schema.as_object() else {
        if schema.as_bool() == Some(false) {
            errors.push((
                path.to_vec(),
                format!("False schema does not allow {}", py_repr(instance)),
            ));
        }
        return;
    };

    if let Some(t_val) = schema_obj.get("type") {
        let valid = match t_val {
            Value::String(s) => is_type(instance, s),
            Value::Array(arr) => arr
                .iter()
                .filter_map(Value::as_str)
                .any(|s| is_type(instance, s)),
            _ => true,
        };
        if !valid {
            let repr_types = match t_val {
                Value::String(s) => py_repr(&Value::String(s.clone())),
                Value::Array(arr) => arr.iter().map(py_repr).collect::<Vec<_>>().join(", "),
                _ => String::new(),
            };
            errors.push((
                path.to_vec(),
                format!("{} is not of type {repr_types}", py_repr(instance)),
            ));
            // Match `jsonschema`: still check other keywords on the instance as applicable
        }
    }

    if let Some(const_val) = schema_obj.get("const") {
        if !json_equal(instance, const_val) {
            errors.push((
                path.to_vec(),
                format!("{} was expected", py_repr(const_val)),
            ));
        }
    }

    if let Some(enum_arr) = schema_obj.get("enum").and_then(Value::as_array) {
        if !enum_arr.iter().any(|allowed| json_equal(instance, allowed)) {
            errors.push((
                path.to_vec(),
                format!(
                    "{} is not one of {}",
                    py_repr(instance),
                    py_repr(&Value::Array(enum_arr.clone()))
                ),
            ));
        }
    }

    if let Some(s) = instance.as_str() {
        let char_len = s.chars().count() as u64;
        if let Some(min_len) = schema_obj.get("minLength").and_then(Value::as_u64) {
            if char_len < min_len {
                errors.push((path.to_vec(), format!("{} is too short", py_repr(instance))));
            }
        }
        if let Some(max_len) = schema_obj.get("maxLength").and_then(Value::as_u64) {
            if char_len > max_len {
                errors.push((path.to_vec(), format!("{} is too long", py_repr(instance))));
            }
        }
        if let Some(pattern) = schema_obj.get("pattern").and_then(Value::as_str) {
            match safe_regex(pattern) {
                Ok(re) => {
                    if !re.is_match(s) {
                        errors.push((
                            path.to_vec(),
                            format!(
                                "{} does not match {}",
                                py_repr(instance),
                                py_repr(&Value::String(pattern.to_string()))
                            ),
                        ));
                    }
                }
                Err(err) => {
                    errors.push((
                        path.to_vec(),
                        format!("invalid regex pattern '{}': {err}", pattern),
                    ));
                }
            }
        }
    }

    if let Some(num) = instance.as_f64() {
        if let Some(min_v) = schema_obj.get("minimum") {
            if let Some(min_f) = min_v.as_f64() {
                if num < min_f {
                    errors.push((
                        path.to_vec(),
                        format!("{instance} is less than the minimum of {min_v}"),
                    ));
                }
            }
        }
        if let Some(max_v) = schema_obj.get("maximum") {
            if let Some(max_f) = max_v.as_f64() {
                if num > max_f {
                    errors.push((
                        path.to_vec(),
                        format!("{instance} is greater than the maximum of {max_v}"),
                    ));
                }
            }
        }
        if let Some(ex_min_v) = schema_obj.get("exclusiveMinimum") {
            if let Some(ex_min_f) = ex_min_v.as_f64() {
                if num <= ex_min_f {
                    errors.push((
                        path.to_vec(),
                        format!("{instance} is less than or equal to the minimum of {ex_min_v}"),
                    ));
                }
            }
        }
        if let Some(ex_max_v) = schema_obj.get("exclusiveMaximum") {
            if let Some(ex_max_f) = ex_max_v.as_f64() {
                if num >= ex_max_f {
                    errors.push((
                        path.to_vec(),
                        format!("{instance} is greater than or equal to the maximum of {ex_max_v}"),
                    ));
                }
            }
        }
    }

    if let Some(arr) = instance.as_array() {
        let len = arr.len() as u64;
        if let Some(min_items) = schema_obj.get("minItems").and_then(Value::as_u64) {
            if len < min_items {
                errors.push((path.to_vec(), format!("{} is too short", py_repr(instance))));
            }
        }
        if let Some(max_items) = schema_obj.get("maxItems").and_then(Value::as_u64) {
            if len > max_items {
                errors.push((path.to_vec(), format!("{} is too long", py_repr(instance))));
            }
        }
        let prefix_len =
            if let Some(prefix) = schema_obj.get("prefixItems").and_then(Value::as_array) {
                for (idx, p_schema) in prefix.iter().enumerate() {
                    if let Some(elem) = arr.get(idx) {
                        let mut sub = path.to_vec();
                        sub.push(idx.to_string());
                        validate_node(p_schema, elem, &sub, errors);
                    }
                }
                prefix.len()
            } else {
                0
            };
        if let Some(items_schema) = schema_obj.get("items") {
            for (idx, elem) in arr.iter().enumerate().skip(prefix_len) {
                let mut sub = path.to_vec();
                sub.push(idx.to_string());
                validate_node(items_schema, elem, &sub, errors);
            }
        }
    }

    if let Some(obj) = instance.as_object() {
        if let Some(required) = schema_obj.get("required").and_then(Value::as_array) {
            for req in required {
                if let Some(key) = req.as_str() {
                    if !obj.contains_key(key) {
                        errors.push((
                            path.to_vec(),
                            format!(
                                "{} is a required property",
                                py_repr(&Value::String(key.to_string()))
                            ),
                        ));
                    }
                }
            }
        }
        let props = schema_obj.get("properties").and_then(Value::as_object);
        if let Some(props_map) = props {
            for (key, prop_schema) in props_map {
                if let Some(val) = obj.get(key) {
                    let mut sub = path.to_vec();
                    sub.push(key.clone());
                    validate_node(prop_schema, val, &sub, errors);
                }
            }
        }
        if let Some(addl) = schema_obj.get("additionalProperties") {
            let mut extras: Vec<&str> = obj
                .keys()
                .filter(|k| props.is_none_or(|m| !m.contains_key(*k)))
                .map(String::as_str)
                .collect();
            extras.sort_unstable();
            if addl.as_bool() == Some(false) && !extras.is_empty() {
                let verb = if extras.len() == 1 { "was" } else { "were" };
                let joined = extras
                    .iter()
                    .map(|k| py_repr(&Value::String((*k).to_string())))
                    .collect::<Vec<_>>()
                    .join(", ");
                errors.push((
                    path.to_vec(),
                    format!("Additional properties are not allowed ({joined} {verb} unexpected)"),
                ));
            } else if addl.is_object() {
                for extra_key in extras {
                    let mut sub = path.to_vec();
                    sub.push(extra_key.to_string());
                    validate_node(addl, &obj[extra_key], &sub, errors);
                }
            }
        }
    }

    if let Some(all_of) = schema_obj.get("allOf").and_then(Value::as_array) {
        for sub_schema in all_of {
            validate_node(sub_schema, instance, path, errors);
        }
    }
    if let Some(any_of) = schema_obj.get("anyOf").and_then(Value::as_array) {
        let matched = any_of.iter().any(|sub_schema| {
            let mut tmp = Vec::new();
            validate_node(sub_schema, instance, path, &mut tmp);
            tmp.is_empty()
        });
        if !matched {
            errors.push((
                path.to_vec(),
                format!(
                    "{} is not valid under any of the given schemas",
                    py_repr(instance)
                ),
            ));
        }
    }
    if let Some(one_of) = schema_obj.get("oneOf").and_then(Value::as_array) {
        let matches = one_of
            .iter()
            .filter(|sub_schema| {
                let mut tmp = Vec::new();
                validate_node(sub_schema, instance, path, &mut tmp);
                tmp.is_empty()
            })
            .count();
        if matches != 1 {
            errors.push((
                path.to_vec(),
                format!("{} is not valid under oneOf", py_repr(instance)),
            ));
        }
    }
    if let Some(not_schema) = schema_obj.get("not") {
        let mut tmp = Vec::new();
        validate_node(not_schema, instance, path, &mut tmp);
        if tmp.is_empty() {
            errors.push((
                path.to_vec(),
                format!(
                    "{} should not be valid under {}",
                    py_repr(instance),
                    py_repr(not_schema)
                ),
            ));
        }
    }
}

pub fn validate_json_schema(schema: &Value, data: &Value) -> Value {
    let mut raw_errors: Vec<(Vec<String>, String)> = Vec::new();
    validate_node(schema, data, &[], &mut raw_errors);
    let mut errors: Vec<String> = raw_errors
        .into_iter()
        .map(|(path, msg)| {
            let prefix = if path.is_empty() {
                "<root>".to_string()
            } else {
                path.join(".")
            };
            format!("{prefix}: {msg}")
        })
        .collect();
    errors.sort_unstable();
    json!({
        "valid": errors.is_empty(),
        "errors": errors,
    })
}

pub fn rpc_match_field_in_chunk(params: &Value) -> Result<Value, RpcError> {
    let field_name = req_str(params, "field_name")?;
    let field_schema = params
        .get("field_schema")
        .ok_or_else(|| RpcError::invalid_params("missing field 'field_schema'"))?;
    let chunk_text = req_str(params, "chunk_text")?;
    Ok(match_field_in_chunk(field_name, field_schema, chunk_text))
}

pub fn rpc_ground_model_field(params: &Value) -> Result<Value, RpcError> {
    let field_path = req_str(params, "field_path")?;
    let value = params
        .get("value")
        .ok_or_else(|| RpcError::invalid_params("missing field 'value'"))?;
    let passages = params
        .get("passages")
        .and_then(Value::as_array)
        .ok_or_else(|| RpcError::invalid_params("missing 'passages' array"))?;
    let hint = params.get("hint").filter(|v| !v.is_null());
    Ok(ground_model_field(field_path, value, passages, hint))
}

pub fn rpc_collect_missing_required(params: &Value) -> Result<Value, RpcError> {
    let schema = params
        .get("schema")
        .ok_or_else(|| RpcError::invalid_params("missing field 'schema'"))?;
    let data = params
        .get("data")
        .ok_or_else(|| RpcError::invalid_params("missing field 'data'"))?;
    Ok(json!({ "missing": collect_missing_required(schema, data, "") }))
}

pub fn rpc_validate_json_schema(params: &Value) -> Result<Value, RpcError> {
    let schema = params
        .get("schema")
        .ok_or_else(|| RpcError::invalid_params("missing field 'schema'"))?;
    let data = params
        .get("data")
        .ok_or_else(|| RpcError::invalid_params("missing field 'data'"))?;
    Ok(validate_json_schema(schema, data))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    #[test]
    fn redos_pattern_executes_safely_in_linear_time() {
        let schema = json!({
            "type": "object",
            "properties": {
                "text": { "type": "string", "pattern": "^(a+)+$" }
            }
        });
        let evil = "a".repeat(50_000) + "!";
        let data = json!({ "text": evil });
        let start = Instant::now();
        let res = validate_json_schema(&schema, &data);
        assert_eq!(res["valid"], false);
        assert!(start.elapsed().as_millis() < 100);
    }
}
