use std::panic::{catch_unwind, AssertUnwindSafe};

use serde_json::{json, Value};

use crate::{
    chunking, evidence, html_ext, office_ext, pdf_ext, query, ranking, search_logic, serp, sitemap,
    structured, wikipedia, VERSION,
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RpcError {
    pub code: String,
    pub message: String,
}

impl RpcError {
    pub fn new(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            message: message.into(),
        }
    }

    pub fn value_error(message: impl Into<String>) -> Self {
        Self::new("ValueError", message)
    }

    pub fn invalid_params(message: impl Into<String>) -> Self {
        Self::new("InvalidParams", message)
    }
}

pub fn dispatch(method: &str, params: Value) -> Result<Value, RpcError> {
    let method_owned = method.to_string();
    let result = catch_unwind(AssertUnwindSafe(|| dispatch_inner(&method_owned, params)));
    match result {
        Ok(res) => res,
        Err(payload) => {
            let msg = if let Some(s) = payload.downcast_ref::<&str>() {
                (*s).to_string()
            } else if let Some(s) = payload.downcast_ref::<String>() {
                s.clone()
            } else {
                "internal panic while executing method".to_string()
            };
            Err(RpcError::new("InternalError", msg))
        }
    }
}

fn dispatch_inner(method: &str, params: Value) -> Result<Value, RpcError> {
    match method {
        "ping" => Ok(json!({ "pong": true, "version": VERSION })),
        "extract_html" => html_ext::rpc_extract_html(&params),
        "extract_links" => html_ext::rpc_extract_links(&params),
        "extract_pdf" => pdf_ext::rpc_extract_pdf(&params),
        "has_ooxml_marker" => office_ext::rpc_has_ooxml_marker(&params),
        "detect_office_format" => office_ext::rpc_detect_office_format(&params),
        "extract_office" => office_ext::rpc_extract_office(&params),
        "parse_wikipedia_url" => wikipedia::rpc_parse_wikipedia_url(&params),
        "build_wikipedia_api_url" => wikipedia::rpc_build_wikipedia_api_url(&params),
        "parse_wikipedia_api_payload" => wikipedia::rpc_parse_wikipedia_api_payload(&params),
        "parse_sitemap" => sitemap::rpc_parse_sitemap(&params),
        "chunk_text" => chunking::rpc_chunk_text(&params),
        "parse_serp" => serp::rpc_parse_serp(&params),
        "extract_google_redirect" => serp::rpc_extract_google_redirect(&params),
        "canonical_key" => search_logic::rpc_canonical_key(&params),
        "merge_records" => search_logic::rpc_merge_records(&params),
        "extract_site_hosts" => search_logic::rpc_extract_site_hosts(&params),
        "select_default_sources" => search_logic::rpc_select_default_sources(&params),
        "rewrite_native_query" => search_logic::rpc_rewrite_native_query(&params),
        "rank_candidates" => ranking::rpc_rank_candidates(&params),
        "analyze_query" => query::rpc_analyze_query(&params),
        "evaluate_evidence" => evidence::rpc_evaluate_evidence(&params),
        "verify_claim" => evidence::rpc_verify_claim(&params),
        "evaluate_quality" => evidence::rpc_evaluate_quality(&params),
        "match_field_in_chunk" => structured::rpc_match_field_in_chunk(&params),
        "ground_model_field" => structured::rpc_ground_model_field(&params),
        "collect_missing_required" => structured::rpc_collect_missing_required(&params),
        "validate_json_schema" => structured::rpc_validate_json_schema(&params),
        "sha256_hex" => chunking::rpc_sha256_hex(&params),
        other => Err(RpcError::new(
            "MethodNotFound",
            format!("unknown rpc method: {other}"),
        )),
    }
}

pub fn req_str<'a>(params: &'a Value, key: &str) -> Result<&'a str, RpcError> {
    params
        .get(key)
        .and_then(Value::as_str)
        .ok_or_else(|| RpcError::invalid_params(format!("missing or non-string field '{key}'")))
}

pub fn opt_str<'a>(params: &'a Value, key: &str) -> Option<&'a str> {
    params.get(key).and_then(Value::as_str)
}
