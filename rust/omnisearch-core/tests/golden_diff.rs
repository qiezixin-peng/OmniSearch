use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;

use omnisearch_core::rpc::dispatch;
use serde_json::Value;

fn tokenize_bag(text: &str) -> HashMap<String, usize> {
    let mut bag = HashMap::new();
    let mut cur = String::new();
    for ch in text.chars() {
        if ch.is_alphanumeric() {
            for lc in ch.to_lowercase() {
                cur.push(lc);
            }
        } else if !cur.is_empty() {
            *bag.entry(std::mem::take(&mut cur)).or_insert(0) += 1;
        }
    }
    if !cur.is_empty() {
        *bag.entry(cur).or_insert(0) += 1;
    }
    bag
}

fn token_f1(expected: &str, actual: &str) -> f64 {
    let exp_bag = tokenize_bag(expected);
    let act_bag = tokenize_bag(actual);
    let exp_total: usize = exp_bag.values().sum();
    let act_total: usize = act_bag.values().sum();
    if exp_total == 0 && act_total == 0 {
        return 1.0;
    }
    if exp_total == 0 || act_total == 0 {
        return 0.0;
    }
    let mut overlap = 0usize;
    for (tok, &exp_cnt) in &exp_bag {
        if let Some(&act_cnt) = act_bag.get(tok) {
            overlap += exp_cnt.min(act_cnt);
        }
    }
    let precision = overlap as f64 / act_total as f64;
    let recall = overlap as f64 / exp_total as f64;
    if precision + recall == 0.0 {
        0.0
    } else {
        2.0 * precision * recall / (precision + recall)
    }
}

fn json_approx_eq(actual: &Value, expected: &Value) -> bool {
    match (actual, expected) {
        (Value::Number(a), Value::Number(b)) => {
            if a == b {
                return true;
            }
            match (a.as_f64(), b.as_f64()) {
                (Some(fa), Some(fb)) => (fa - fb).abs() <= 1e-12,
                _ => false,
            }
        }
        (Value::Array(aa), Value::Array(ab)) => {
            aa.len() == ab.len() && aa.iter().zip(ab.iter()).all(|(x, y)| json_approx_eq(x, y))
        }
        (Value::Object(oa), Value::Object(ob)) => {
            oa.len() == ob.len()
                && oa
                    .iter()
                    .all(|(k, v)| ob.get(k).is_some_and(|vb| json_approx_eq(v, vb)))
        }
        _ => actual == expected,
    }
}

#[test]
fn replay_all_golden_cases() {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let path = manifest_dir.join("testdata").join("golden_cases.jsonl");
    let raw = fs::read_to_string(&path).expect("golden_cases.jsonl must exist");

    let mut total = 0usize;
    let mut failures: Vec<String> = Vec::new();

    for (line_idx, line) in raw.lines().enumerate() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        total += 1;
        let case: Value = serde_json::from_str(trimmed)
            .unwrap_or_else(|e| panic!("invalid JSON on line {}: {e}", line_idx + 1));
        let method = case["method"].as_str().expect("case missing method");
        let params = case
            .get("params")
            .cloned()
            .unwrap_or_else(|| Value::Object(Default::default()));

        let res = dispatch(method, params.clone());

        if let Some(expected_err) = case.get("expected_error_code").and_then(Value::as_str) {
            match res {
                Err(err) if err.code == expected_err => {}
                Err(err) => failures.push(format!(
                    "line {} [{method}]: expected error code {expected_err}, got {} ({})",
                    line_idx + 1,
                    err.code,
                    err.message
                )),
                Ok(val) => failures.push(format!(
                    "line {} [{method}]: expected error {expected_err}, got Ok({val})",
                    line_idx + 1
                )),
            }
            continue;
        }

        let expected = &case["expected"];
        let actual = match res {
            Ok(v) => v,
            Err(err) => {
                failures.push(format!(
                    "line {} [{method}]: unexpected error {}: {}",
                    line_idx + 1,
                    err.code,
                    err.message
                ));
                continue;
            }
        };

        if method == "extract_html" {
            let exp_meta = &expected["metadata"];
            let act_meta = &actual["metadata"];
            if act_meta != exp_meta {
                failures.push(format!(
                    "line {} [extract_html] metadata mismatch:\n  expected: {exp_meta}\n  actual:   {act_meta}",
                    line_idx + 1
                ));
                continue;
            }
            let exp_text = expected["text"].as_str().unwrap_or("");
            let act_text = actual["text"].as_str().unwrap_or("");
            for fence in ["```rust", "```bash", "```python"] {
                if exp_text.contains(fence) && !act_text.contains(fence) {
                    failures.push(format!(
                        "line {} [extract_html] missing fence {fence} in actual text:\n{act_text}",
                        line_idx + 1
                    ));
                }
            }
            if exp_text.contains("| Flag | Default |") && !act_text.contains("| Flag | Default |") {
                failures.push(format!(
                    "line {} [extract_html] missing table header in actual text:\n{act_text}",
                    line_idx + 1
                ));
            }
            let f1 = token_f1(exp_text, act_text);
            if f1 < 0.85 {
                failures.push(format!(
                    "line {} [extract_html] token F1 {f1:.4} < 0.85:\n  expected: {exp_text}\n  actual:   {act_text}",
                    line_idx + 1
                ));
            }
        } else if method == "extract_pdf" {
            if actual["metadata"]["page_count"] != expected["metadata"]["page_count"] {
                failures.push(format!(
                    "line {} [extract_pdf] page_count mismatch: expected {}, got {}",
                    line_idx + 1,
                    expected["metadata"]["page_count"],
                    actual["metadata"]["page_count"]
                ));
                continue;
            }
            let exp_pages = expected["pages"].as_array().unwrap();
            let act_pages = actual["pages"].as_array().unwrap();
            if exp_pages.len() != act_pages.len() {
                failures.push(format!(
                    "line {} [extract_pdf] pages len mismatch: expected {}, got {}",
                    line_idx + 1,
                    exp_pages.len(),
                    act_pages.len()
                ));
                continue;
            }
            let exp_text = expected["text"].as_str().unwrap_or("");
            let act_text = actual["text"].as_str().unwrap_or("");
            for (idx, p) in exp_pages.iter().enumerate() {
                if !p.as_str().unwrap_or("").is_empty() {
                    let marker = format!("<!-- page {} -->", idx + 1);
                    if !act_text.contains(&marker) {
                        failures.push(format!(
                            "line {} [extract_pdf] missing marker {marker} in:\n{act_text}",
                            line_idx + 1
                        ));
                    }
                }
            }
            let f1 = token_f1(exp_text, act_text);
            if f1 < 0.85 {
                failures.push(format!(
                    "line {} [extract_pdf] token F1 {f1:.4} < 0.85:\n  expected: {exp_text}\n  actual:   {act_text}",
                    line_idx + 1
                ));
            }
        } else if !json_approx_eq(&actual, expected) {
            failures.push(format!(
                "line {} [{method}] mismatch:\n  params:   {params}\n  expected: {expected}\n  actual:   {actual}",
                line_idx + 1
            ));
        }
    }

    assert!(
        total >= 100,
        "expected at least 100 golden cases, got {total}"
    );
    if !failures.is_empty() {
        panic!(
            "{} / {} golden cases failed:\n{}",
            failures.len(),
            total,
            failures.join("\n---\n")
        );
    }
    println!("Passed all {total} golden differential cases!");
}
