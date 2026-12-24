use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

use regex::Regex;
use serde_json::{json, Value};

use crate::rpc::RpcError;
use crate::url_util::split_url_strict;

const GENERIC_ANCHORS: &[&str] = &[
    "audio",
    "detection",
    "frequency",
    "localization",
    "method",
    "music",
    "neural",
    "official",
    "open",
    "project",
    "source",
    "temporal",
    "technology",
];
const STOPWORDS: &[&str] = &[
    "about",
    "algorithm",
    "documentation",
    "github",
    "implementation",
    "official",
    "open",
    "paper",
    "research",
    "source",
    "technical",
    "technology",
    "using",
    "with",
];
const CJK_STOPWORDS: &[&str] = &["什么", "如何", "哪些", "使用", "相关", "实现", "技术"];

static ANCHOR_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[a-z][a-z0-9_.+-]{3,}").unwrap());
static TERM_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[a-z][a-z0-9_.+-]{2,}").unwrap());
static CJK_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\u{3400}-\u{9fff}]{2,}").unwrap());

fn candidate_type_priority(result_type: &str) -> i64 {
    match result_type {
        "paper" | "repository" | "patent" => 0,
        "documentation" => 1,
        "web" => 2,
        "discussion" => 3,
        _ => 2,
    }
}

fn candidate_source_priority(source_id: &str) -> i64 {
    match source_id {
        "arxiv" | "github" | "gitlab" | "google_patents" => 0,
        "crossref" | "openalex" | "semantic_scholar" | "google_scholar" => 1,
        _ => 2,
    }
}

fn relevance_terms(text: &str) -> HashSet<String> {
    let lowered = text.to_lowercase();
    let mut terms: HashSet<String> = TERM_RE
        .find_iter(&lowered)
        .map(|m| m.as_str())
        .filter(|tok| !STOPWORDS.contains(tok))
        .map(str::to_string)
        .collect();
    for m in CJK_RE.find_iter(&lowered) {
        let chars: Vec<char> = m.as_str().chars().collect();
        for size in [2usize, 3, 4] {
            if chars.len() >= size {
                for i in 0..=chars.len() - size {
                    let gram: String = chars[i..i + size].iter().collect();
                    if !CJK_STOPWORDS.contains(&gram.as_str()) {
                        terms.insert(gram);
                    }
                }
            }
        }
    }
    terms
}

fn anchor_terms(text: &str) -> HashSet<String> {
    let lowered = text.to_lowercase();
    ANCHOR_RE
        .find_iter(&lowered)
        .map(|m| m.as_str())
        .filter(|tok| !GENERIC_ANCHORS.contains(tok))
        .map(str::to_string)
        .collect()
}

fn relevance_score(record_text: &str, terms: &HashSet<String>) -> i64 {
    let mut matched: Vec<&str> = Vec::new();
    for term in terms {
        if record_text.contains(term.as_str()) {
            matched.push(term.as_str());
        }
    }
    let len_sum: usize = matched.iter().map(|t| t.chars().count().min(12)).sum();
    let count = matched.len() as i64;
    len_sum as i64 + count * count * 8
}

struct QueryCtx {
    query_lower: String,
    sub_question_id: String,
    terms: HashSet<String>,
    anchors: HashSet<String>,
}

fn query_relevance_score(record_text: &str, ctx: &QueryCtx) -> i64 {
    let base = relevance_score(record_text, &ctx.terms);
    let anchor_count = ctx
        .anchors
        .iter()
        .filter(|term| record_text.contains(term.as_str()))
        .count() as i64;
    let phrase_bonus: i64 = ["audio watermark", "hidden watermark", "source code"]
        .iter()
        .filter(|phrase| ctx.query_lower.contains(**phrase) && record_text.contains(**phrase))
        .count() as i64
        * 60;
    base + anchor_count * 40 + phrase_bonus
}

fn parse_query_contexts(val: &Value) -> Result<(HashMap<String, QueryCtx>, Vec<String>), RpcError> {
    let mut map = HashMap::new();
    let mut sub_question_order = Vec::new();
    let mut push_sq = |sq: &str| {
        if !sub_question_order.iter().any(|s| s == sq) {
            sub_question_order.push(sq.to_string());
        }
    };

    if let Some(arr) = val.as_array() {
        for item in arr {
            let id = item
                .get("id")
                .or_else(|| item.get("query_id"))
                .and_then(Value::as_str)
                .ok_or_else(|| RpcError::invalid_params("query_context missing 'id'"))?;
            let query = item
                .get("query")
                .and_then(Value::as_str)
                .ok_or_else(|| RpcError::invalid_params("query_context missing 'query'"))?;
            let sq = item
                .get("sub_question_id")
                .and_then(Value::as_str)
                .ok_or_else(|| {
                    RpcError::invalid_params("query_context missing 'sub_question_id'")
                })?;
            push_sq(sq);
            map.insert(
                id.to_string(),
                QueryCtx {
                    query_lower: query.to_lowercase(),
                    sub_question_id: sq.to_string(),
                    terms: relevance_terms(query),
                    anchors: anchor_terms(query),
                },
            );
        }
    } else if let Some(obj) = val.as_object() {
        for (id, item) in obj {
            let query = item
                .get("query")
                .and_then(Value::as_str)
                .ok_or_else(|| RpcError::invalid_params("query_context missing 'query'"))?;
            let sq = item
                .get("sub_question_id")
                .and_then(Value::as_str)
                .ok_or_else(|| {
                    RpcError::invalid_params("query_context missing 'sub_question_id'")
                })?;
            push_sq(sq);
            map.insert(
                id.clone(),
                QueryCtx {
                    query_lower: query.to_lowercase(),
                    sub_question_id: sq.to_string(),
                    terms: relevance_terms(query),
                    anchors: anchor_terms(query),
                },
            );
        }
    } else {
        return Err(RpcError::invalid_params(
            "query_contexts must be an array or object",
        ));
    }

    Ok((map, sub_question_order))
}

struct EnrichedCandidate {
    record: Value,
    entity_domain_match: bool,
    has_anchor: bool,
    relevance_score: i64,
    type_priority: i64,
    source_priority: i64,
    best_rank: i64,
    sub_question_ids: Vec<String>,
    result_id: String,
}

pub fn rank_candidates(
    query_contexts_val: &Value,
    records: &[Value],
    limit: usize,
) -> Result<Vec<Value>, RpcError> {
    let (query_context, sub_questions) = parse_query_contexts(query_contexts_val)?;
    let mut enriched: Vec<EnrichedCandidate> = Vec::with_capacity(records.len());

    for raw in records {
        let mut obj = raw
            .as_object()
            .cloned()
            .ok_or_else(|| RpcError::invalid_params("each record must be an object"))?;
        let title = obj.get("title").and_then(Value::as_str).unwrap_or("");
        let snippet = obj.get("snippet").and_then(Value::as_str).unwrap_or("");
        let url = obj.get("url").and_then(Value::as_str).unwrap_or("");
        let result_type = obj.get("result_type").and_then(Value::as_str).unwrap_or("");
        let source_id = obj.get("source_id").and_then(Value::as_str).unwrap_or("");
        let result_id = obj
            .get("result_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let best_rank = obj
            .get("best_rank")
            .and_then(Value::as_i64)
            .unwrap_or(10000);

        let contexts: Vec<&QueryCtx> = obj
            .get("query_ids")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .filter_map(|qid| query_context.get(qid))
                    .collect()
            })
            .unwrap_or_default();

        let rec_text = format!("{title} {snippet}").to_lowercase();
        let rel_score = contexts
            .iter()
            .map(|ctx| query_relevance_score(&rec_text, ctx))
            .max()
            .unwrap_or(0);
        let title_terms = relevance_terms(&format!("{title} {snippet}"));
        let anchor_matches = contexts
            .iter()
            .map(|ctx| ctx.anchors.intersection(&title_terms).count())
            .max()
            .unwrap_or(0);
        let host_labels: HashSet<String> = split_url_strict(url)
            .and_then(|u| u.hostname)
            .map(|h| h.to_lowercase().split('.').map(str::to_string).collect())
            .unwrap_or_default();
        let entity_domain_match = contexts
            .iter()
            .any(|ctx| !ctx.anchors.is_disjoint(&host_labels));
        let mut sq_ids: Vec<String> = Vec::new();
        for ctx in &contexts {
            if !sq_ids.contains(&ctx.sub_question_id) {
                sq_ids.push(ctx.sub_question_id.clone());
            }
        }

        let type_pri = candidate_type_priority(result_type);
        let src_pri = candidate_source_priority(source_id);

        obj.insert("relevance_score".to_string(), json!(rel_score));
        obj.insert("anchor_matches".to_string(), json!(anchor_matches));
        obj.insert(
            "entity_domain_match".to_string(),
            json!(entity_domain_match),
        );
        obj.insert("sub_question_ids".to_string(), json!(sq_ids));

        enriched.push(EnrichedCandidate {
            record: Value::Object(obj),
            entity_domain_match,
            has_anchor: anchor_matches > 0,
            relevance_score: rel_score,
            type_priority: type_pri,
            source_priority: src_pri,
            best_rank,
            sub_question_ids: sq_ids,
            result_id,
        });
    }

    enriched.sort_by(|a, b| {
        (!a.entity_domain_match)
            .cmp(&(!b.entity_domain_match))
            .then_with(|| (!a.has_anchor).cmp(&(!b.has_anchor)))
            .then_with(|| b.relevance_score.cmp(&a.relevance_score))
            .then_with(|| a.type_priority.cmp(&b.type_priority))
            .then_with(|| a.source_priority.cmp(&b.source_priority))
            .then_with(|| a.best_rank.cmp(&b.best_rank))
    });

    let anchored: Vec<&EnrichedCandidate> = enriched.iter().filter(|e| e.has_anchor).collect();
    let pool: Vec<&EnrichedCandidate> = if !anchored.is_empty() {
        anchored
    } else {
        enriched.iter().collect()
    };

    let mut selected: Vec<Value> = Vec::new();
    let mut selected_ids: HashSet<String> = HashSet::new();

    for _ in 0..2 {
        for sq_id in &sub_questions {
            if let Some(cand) = pool.iter().find(|r| {
                !selected_ids.contains(&r.result_id) && r.sub_question_ids.contains(sq_id)
            }) {
                selected.push(cand.record.clone());
                selected_ids.insert(cand.result_id.clone());
                if selected.len() >= limit {
                    return Ok(selected);
                }
            }
        }
    }

    for rec in pool {
        if !selected_ids.contains(&rec.result_id) {
            selected.push(rec.record.clone());
            if selected.len() >= limit {
                break;
            }
        }
    }
    Ok(selected)
}

pub fn rpc_rank_candidates(params: &Value) -> Result<Value, RpcError> {
    let query_contexts = params
        .get("query_contexts")
        .ok_or_else(|| RpcError::invalid_params("missing field 'query_contexts'"))?;
    let records = params
        .get("records")
        .and_then(Value::as_array)
        .ok_or_else(|| RpcError::invalid_params("missing 'records' array"))?;
    let limit = params
        .get("limit")
        .and_then(Value::as_u64)
        .unwrap_or(records.len() as u64) as usize;
    Ok(json!({ "candidates": rank_candidates(query_contexts, records, limit)? }))
}
