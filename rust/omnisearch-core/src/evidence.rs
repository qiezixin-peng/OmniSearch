use std::collections::{HashMap, HashSet};

use serde_json::{json, Value};

use crate::rpc::{req_str, RpcError};
use crate::url_util::split_url_strict;

const PRIMARY_SOURCES: &[&str] = &["arxiv", "github", "gitlab", "core"];
const RESEARCH_INDEXES: &[&str] = &["crossref", "openalex", "semantic_scholar", "google_scholar"];
const COMMUNITY_SOURCES: &[&str] = &["reddit", "stack_exchange"];

fn looks_official(url: &str) -> bool {
    let hostname = split_url_strict(url)
        .and_then(|u| u.hostname)
        .unwrap_or_default();
    hostname.ends_with(".gov")
        || hostname.ends_with(".gov.cn")
        || hostname.ends_with(".edu")
        || hostname.ends_with(".ac.uk")
        || matches!(
            hostname.as_str(),
            "www.w3.org" | "www.iso.org" | "docs.python.org" | "developer.mozilla.org"
        )
}

pub fn evaluate_evidence(item: &Value) -> Result<Value, RpcError> {
    let source_id = item
        .get("source_id")
        .and_then(Value::as_str)
        .ok_or_else(|| RpcError::invalid_params("item missing 'source_id'"))?;
    let result_type = item
        .get("result_type")
        .and_then(Value::as_str)
        .ok_or_else(|| RpcError::invalid_params("item missing 'result_type'"))?;
    let url = item
        .get("url")
        .and_then(Value::as_str)
        .ok_or_else(|| RpcError::invalid_params("item missing 'url'"))?;
    let content_length = item
        .get("content_length")
        .and_then(Value::as_u64)
        .unwrap_or(0);

    let mut reasons: Vec<&str> = Vec::new();
    let (level, mut score) =
        if PRIMARY_SOURCES.contains(&source_id) && matches!(result_type, "paper" | "repository") {
            reasons.push("原始论文、全文索引或原始代码仓库");
            ("E1", 0.9_f64)
        } else if RESEARCH_INDEXES.contains(&source_id) {
            reasons.push("可信学术索引或研究聚合来源");
            ("E2", 0.8_f64)
        } else if COMMUNITY_SOURCES.contains(&source_id) {
            reasons.push("社区经验仅作为线索");
            ("E4", 0.45_f64)
        } else if looks_official(url) {
            reasons.push("政府、标准组织或官方文档域名");
            ("E1", 0.88_f64)
        } else if matches!(source_id, "google" | "duckduckgo" | "brave") {
            reasons.push("综合搜索发现的网页，仍需核对原始出处");
            ("E3", 0.62_f64)
        } else {
            reasons.push("来源类型尚未充分验证");
            ("E5", 0.25_f64)
        };

    if content_length >= 1000 {
        score = (score + 0.05).min(1.0);
        reasons.push("已获取足量正文，可进行段落级核验");
    } else if content_length == 0 {
        score = (score - 0.1).max(0.0);
        reasons.push("当前只有检索元数据或摘要");
    }

    Ok(json!({
        "level": level,
        "score": score,
        "reasons": reasons,
    }))
}

pub fn verify_claim(claim: &str, items: &[Value]) -> Result<Value, RpcError> {
    let mut assessments = Vec::with_capacity(items.len());
    let mut supports: HashSet<String> = HashSet::new();
    let mut opposes: HashSet<String> = HashSet::new();
    let mut support_scores: Vec<f64> = Vec::new();

    for item in items {
        let assessment = evaluate_evidence(item)?;
        let stance = item
            .get("stance")
            .and_then(Value::as_str)
            .unwrap_or("context");
        let netloc = item
            .get("url")
            .and_then(Value::as_str)
            .and_then(split_url_strict)
            .map(|p| p.netloc.to_ascii_lowercase())
            .unwrap_or_default();
        if stance == "supports" {
            supports.insert(netloc);
            if let Some(s) = assessment.get("score").and_then(Value::as_f64) {
                support_scores.push(s);
            }
        } else if stance == "opposes" {
            opposes.insert(netloc);
        }
        assessments.push(assessment);
    }

    let mut limitations: Vec<&str> = Vec::new();
    let status = if !opposes.is_empty() {
        limitations.push("存在反对或限制证据，不能表述为无条件事实");
        "CONTESTED"
    } else if supports.len() >= 2 && !support_scores.is_empty() {
        "SUPPORTED"
    } else if !support_scores.is_empty() {
        limitations.push("缺少至少两个独立来源的交叉验证");
        "PARTIALLY_SUPPORTED"
    } else {
        limitations.push("没有明确标记为支持该结论的证据");
        "UNVERIFIED"
    };

    let mut confidence = if !support_scores.is_empty() {
        support_scores.iter().sum::<f64>() / support_scores.len() as f64
    } else {
        0.0
    };
    if supports.len() >= 2 {
        confidence = (confidence + 0.05).min(1.0);
    }
    if !opposes.is_empty() {
        confidence *= 0.7;
    }

    Ok(json!({
        "claim": claim,
        "status": status,
        "confidence": confidence,
        "supporting_sources": supports.len(),
        "opposing_sources": opposes.len(),
        "evidence": assessments,
        "limitations": limitations,
    }))
}

pub fn evaluate_quality(params: &Value) -> Result<Value, RpcError> {
    let retrieved_keys: Vec<&str> = params
        .get("retrieved_keys")
        .and_then(Value::as_array)
        .ok_or_else(|| RpcError::invalid_params("missing 'retrieved_keys' array"))?
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let relevant_keys: HashSet<&str> = params
        .get("relevant_keys")
        .and_then(Value::as_array)
        .ok_or_else(|| RpcError::invalid_params("missing 'relevant_keys' array"))?
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let k = params.get("k").and_then(Value::as_u64).unwrap_or(10) as usize;

    let selected: Vec<&str> = retrieved_keys.iter().copied().take(k).collect();
    let relevant_found = selected
        .iter()
        .filter(|key| relevant_keys.contains(**key))
        .count();
    let unique_selected: HashSet<&str> = selected.iter().copied().collect();
    let unique_relevant_found = unique_selected.intersection(&relevant_keys).count();

    let precision = if !selected.is_empty() {
        relevant_found as f64 / selected.len() as f64
    } else {
        0.0
    };
    let recall = if !relevant_keys.is_empty() {
        (unique_relevant_found as f64 / relevant_keys.len() as f64).min(1.0)
    } else {
        1.0
    };

    let mut counts: HashMap<&str, usize> = HashMap::new();
    for key in &retrieved_keys {
        *counts.entry(*key).or_insert(0) += 1;
    }
    let duplicates: usize = counts.values().map(|c| c - 1).sum();
    let duplicate_rate = if !retrieved_keys.is_empty() {
        duplicates as f64 / retrieved_keys.len() as f64
    } else {
        0.0
    };

    let source_diversity = params
        .get("source_ids")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .take(k)
                .filter_map(Value::as_str)
                .collect::<HashSet<_>>()
                .len()
        })
        .unwrap_or(0);
    let language_diversity = params
        .get("languages")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .take(k)
                .filter_map(Value::as_str)
                .collect::<HashSet<_>>()
                .len()
        })
        .unwrap_or(0);

    let primary_source_rate = params
        .get("primary_flags")
        .and_then(Value::as_array)
        .map(|arr| {
            let sliced: Vec<bool> = arr.iter().take(k).filter_map(Value::as_bool).collect();
            if sliced.is_empty() {
                0.0
            } else {
                sliced.iter().filter(|&&b| b).count() as f64 / sliced.len() as f64
            }
        })
        .unwrap_or(0.0);

    let citation_accuracy: Value = match params.get("citation_checks").and_then(Value::as_array) {
        Some(arr) if !arr.is_empty() => {
            let bools: Vec<bool> = arr.iter().filter_map(Value::as_bool).collect();
            if bools.is_empty() {
                Value::Null
            } else {
                json!(bools.iter().filter(|&&b| b).count() as f64 / bools.len() as f64)
            }
        }
        _ => Value::Null,
    };

    Ok(json!({
        "precision_at_k": precision,
        "recall_at_k": recall,
        "source_diversity": source_diversity,
        "language_diversity": language_diversity,
        "duplicate_rate": duplicate_rate,
        "primary_source_rate": primary_source_rate,
        "citation_accuracy": citation_accuracy,
    }))
}

pub fn rpc_evaluate_evidence(params: &Value) -> Result<Value, RpcError> {
    let item = params
        .get("item")
        .ok_or_else(|| RpcError::invalid_params("missing field 'item'"))?;
    evaluate_evidence(item)
}

pub fn rpc_verify_claim(params: &Value) -> Result<Value, RpcError> {
    let claim = req_str(params, "claim")?;
    let evidence = params
        .get("evidence")
        .and_then(Value::as_array)
        .ok_or_else(|| RpcError::invalid_params("missing 'evidence' array"))?;
    verify_claim(claim, evidence)
}

pub fn rpc_evaluate_quality(params: &Value) -> Result<Value, RpcError> {
    evaluate_quality(params)
}
