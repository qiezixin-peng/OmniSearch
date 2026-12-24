pub mod chunking;
pub mod evidence;
pub mod html_ext;
pub mod office_ext;
pub mod pdf_ext;
pub mod query;
pub mod ranking;
pub mod rpc;
pub mod search_logic;
pub mod serp;
pub mod sitemap;
pub mod structured;
pub mod url_util;
pub mod wikipedia;

pub const VERSION: &str = env!("CARGO_PKG_VERSION");

pub const METHODS: &[&str] = &[
    "ping",
    "extract_html",
    "extract_links",
    "extract_pdf",
    "has_ooxml_marker",
    "detect_office_format",
    "extract_office",
    "parse_wikipedia_url",
    "build_wikipedia_api_url",
    "parse_wikipedia_api_payload",
    "parse_sitemap",
    "chunk_text",
    "parse_serp",
    "extract_google_redirect",
    "canonical_key",
    "merge_records",
    "extract_site_hosts",
    "select_default_sources",
    "rewrite_native_query",
    "rank_candidates",
    "analyze_query",
    "evaluate_evidence",
    "verify_claim",
    "evaluate_quality",
    "match_field_in_chunk",
    "ground_model_field",
    "collect_missing_required",
    "validate_json_schema",
    "sha256_hex",
];
