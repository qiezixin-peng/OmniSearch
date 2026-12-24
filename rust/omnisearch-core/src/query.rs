use std::collections::HashSet;
use std::sync::LazyLock;

use regex::Regex;
use serde_json::{json, Value};

use crate::rpc::{opt_str, req_str, RpcError};

const TECHNICAL_TERMS: &[(&str, &str)] = &[
    ("水印", "watermark"),
    ("音频", "audio"),
    ("音乐", "music"),
    ("检测", "detection"),
    ("定位", "localization"),
    ("开源", "open source"),
    ("项目", "project"),
    ("论文", "paper"),
    ("算法", "algorithm"),
    ("技术", "technology"),
    ("原理", "mechanism"),
    ("隐藏", "hidden"),
    ("生成", "generation"),
    ("人工智能", "artificial intelligence"),
];

const NON_REPO_SLASH_PAIRS: &[&str] = &[
    "and/or", "n/a", "w/o", "ac/dc", "ci/cd", "i/o", "ui/ux", "km/h", "gb/tb",
];

const CODE_PHRASE_TERMS: &[&str] = &[
    "node.js",
    "next.js",
    "c++",
    "crates.io",
    "pull request",
    "rest api",
    "npm package",
    "python package",
    "开源",
    "代码",
    "源码",
    "代码库",
    "模型仓库",
    "第三方库",
    "命令行",
    "脚本",
    "报错",
    "异常栈",
    "编译",
    "依赖包",
    "安装包",
];

const EXPLICIT_ACADEMIC_ZH_TERMS: &[&str] = &["论文", "预印本", "文献", "期刊", "学术", "综述"];

const SHOPPING_TERMS: &[&str] = &[
    "价格",
    "多少钱",
    "购买",
    "优惠",
    "旗舰店",
    "自营",
    "京东",
    "淘宝",
    "天猫",
    "拼多多",
    "报价",
    "促销",
    "下单",
    "性价比",
    "推荐",
    "jd.com",
];

const BROAD_ACADEMIC_ZH_TERMS: &[&str] = &[
    "水印",
    "算法",
    "研究",
    "科研",
    "生物医学",
    "临床",
    "定理",
    "消融",
    "实验结果",
];

const MULTILINGUAL_TERMS: &[(&str, &[(&str, &str)])] = &[
    (
        "ja",
        &[
            ("水印", "音声電子透かし"),
            ("音频", "音声"),
            ("音乐", "音楽"),
            ("检测", "検出"),
            ("定位", "位置特定"),
            ("开源", "オープンソース"),
            ("论文", "論文"),
            ("算法", "アルゴリズム"),
            ("原理", "仕組み"),
        ],
    ),
    (
        "de",
        &[
            ("水印", "Audio-Wasserzeichen"),
            ("音频", "Audio"),
            ("音乐", "Musik"),
            ("检测", "Erkennung"),
            ("定位", "Lokalisierung"),
            ("开源", "Open Source"),
            ("论文", "Forschungsarbeit"),
            ("算法", "Algorithmus"),
            ("原理", "Funktionsweise"),
        ],
    ),
    (
        "ko",
        &[
            ("水印", "오디오 워터마크"),
            ("音频", "오디오"),
            ("音乐", "음악"),
            ("检测", "탐지"),
            ("定位", "위치 추정"),
            ("开源", "오픈 소스"),
            ("论文", "논문"),
            ("算法", "알고리즘"),
            ("原理", "원리"),
        ],
    ),
];

static ZH_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\u{4e00}-\u{9fff}]").unwrap());
static JA_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\u{3040}-\u{30ff}]").unwrap());
static STRIP_URL_SITE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)(?:https?://\S+|site:\S+)").unwrap());
static OWNER_REPO_SPAN_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[A-Za-z][A-Za-z0-9_.-]{1,38}/[A-Za-z][A-Za-z0-9_.-]{1,100}$").unwrap()
});
static CODE_KEYWORD_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"\b(?:python|pytest|pypi|pip|uv|ruff|pyproject|pydantic|fastapi|django|flask|sqlalchemy|asyncio|typescript|javascript|nodejs|npm|pnpm|yarn|bun|golang|rust|rustc|cargo|crates|java|kotlin|swiftui|xcode|csharp|dotnet|cpp|cmake|docker|dockerfile|kubernetes|k8s|helm|cli|sdk|api|graphql|grpc|mcp|react|nextjs|vue|svelte|vite|webpack|git|gitlab|bitbucket|stacktrace|traceback|segfault|bugfix)\b",
    )
    .unwrap()
});
static EXPLICIT_ACADEMIC_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"\b(?:arxiv|doi|crossref|openalex|pubmed|preprint|preprints|paper|papers|journal|journals|citation|citations|peer-reviewed|proceedings|neurips|icml|iclr|cvpr|acl|emnlp|ieee|acm|dissertation|thesis)\b|\b10\.\d{4,9}/\S+|\b\d{4}\.\d{4,5}(?:v\d+)?\b",
    )
    .unwrap()
});
static SHOPPING_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"\b(?:price|pricing|buy|purchase|coupon|discount|deal|deals|shop|shopping|store|retail|amazon|ebay|taobao|tmall)\b",
    )
    .unwrap()
});
static BROAD_ACADEMIC_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"\b(?:research|algorithm|algorithms|watermark|watermarking|biomedical|clinical|pathology|genomics|theorem|ablation|literature|meta-analysis|neural|transformer|diffusion)\b",
    )
    .unwrap()
});
static ENTITY_PHRASE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[A-Za-z][A-Za-z0-9._+-]*(?:\s+[A-Za-z0-9._+-]+)*").unwrap());
static ENTITY_WORD_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[A-Za-z][A-Za-z0-9._+-]*").unwrap());

pub struct HeuristicQueryAnalyzer;

fn is_owner_repo_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '/' | '-')
}

fn contains_owner_repo(stripped: &str) -> bool {
    let chars: Vec<(usize, char)> = stripped.char_indices().collect();
    let mut i = 0;
    while i < chars.len() {
        if !is_owner_repo_char(chars[i].1) {
            i += 1;
            continue;
        }
        let start_idx = i;
        while i < chars.len() && is_owner_repo_char(chars[i].1) {
            i += 1;
        }
        let prev_is_colon = start_idx > 0 && chars[start_idx - 1].1 == ':';
        if prev_is_colon {
            continue;
        }
        let byte_start = chars[start_idx].0;
        let byte_end = if i < chars.len() {
            chars[i].0
        } else {
            stripped.len()
        };
        let span = &stripped[byte_start..byte_end];
        if OWNER_REPO_SPAN_RE.is_match(span)
            && !NON_REPO_SLASH_PAIRS.contains(&span.to_ascii_lowercase().as_str())
        {
            return true;
        }
    }
    false
}

impl HeuristicQueryAnalyzer {
    pub fn detect_language(&self, text: &str) -> &'static str {
        if ZH_RE.is_match(text) {
            "zh"
        } else if JA_RE.is_match(text) {
            "ja"
        } else {
            "en"
        }
    }

    pub fn categories(&self, text: &str) -> HashSet<&'static str> {
        let lowered = text.to_lowercase();
        let mut cats = HashSet::new();
        cats.insert("web");
        if [
            "github",
            "hugging face",
            "huggingface",
            "model card",
            "开源",
            "代码",
            "模型仓库",
            "repository",
            "source code",
        ]
        .iter()
        .any(|t| lowered.contains(t))
        {
            cats.insert("code");
        }
        if [
            "水印",
            "检测",
            "定位",
            "论文",
            "研究",
            "算法",
            "学术",
            "watermark",
            "detection",
            "localization",
            "paper",
            "research",
            "algorithm",
            "biomedical",
            "clinical",
            "医学",
            "生物医学",
        ]
        .iter()
        .any(|t| lowered.contains(t))
        {
            cats.insert("academic");
        }
        if [
            "社区",
            "讨论",
            "经验",
            "舆情",
            "社交平台",
            "reddit",
            "forum",
            "twitter",
            "bluesky",
            "hacker news",
            "x.com",
            "x 平台",
        ]
        .iter()
        .any(|t| lowered.contains(t))
        {
            cats.insert("community");
        }
        if ["专利", "patent"].iter().any(|t| lowered.contains(t)) {
            cats.insert("patent");
        }
        cats
    }

    pub fn needs_code_sources(&self, text: &str) -> bool {
        if self.categories(text).contains(&"code") {
            return true;
        }
        let stripped = STRIP_URL_SITE_RE.replace_all(text, " ");
        if contains_owner_repo(&stripped) {
            return true;
        }
        let lowered = stripped.to_lowercase();
        CODE_KEYWORD_RE.is_match(&lowered) || CODE_PHRASE_TERMS.iter().any(|t| lowered.contains(t))
    }

    pub fn needs_academic_sources(&self, text: &str) -> bool {
        let lowered = text.to_lowercase();
        if EXPLICIT_ACADEMIC_RE.is_match(&lowered)
            || EXPLICIT_ACADEMIC_ZH_TERMS
                .iter()
                .any(|t| lowered.contains(t))
        {
            return true;
        }
        if SHOPPING_RE.is_match(&lowered) || SHOPPING_TERMS.iter().any(|t| lowered.contains(t)) {
            return false;
        }
        BROAD_ACADEMIC_RE.is_match(&lowered)
            || BROAD_ACADEMIC_ZH_TERMS.iter().any(|t| lowered.contains(t))
    }

    pub fn english_expansion(&self, text: &str) -> Option<String> {
        if self.detect_language(text) == "en" {
            return Some(text.to_string());
        }
        let mut combined: Vec<String> = Vec::new();
        for m in ENTITY_PHRASE_RE.find_iter(text) {
            let s = m.as_str().to_string();
            if !combined.contains(&s) {
                combined.push(s);
            }
        }
        for (orig, eng) in TECHNICAL_TERMS {
            if text.contains(orig) {
                let s = (*eng).to_string();
                if !combined.contains(&s) {
                    combined.push(s);
                }
            }
        }
        if combined.is_empty() {
            None
        } else {
            Some(combined.join(" "))
        }
    }
}

fn domain_languages(question: &str) -> &'static [&'static str] {
    let lowered = question.to_lowercase();
    if ["audio", "music", "音频", "音乐", "水印"]
        .iter()
        .any(|t| lowered.contains(t))
    {
        &["ja", "de", "ko"]
    } else if ["ai", "人工智能", "模型"]
        .iter()
        .any(|t| lowered.contains(t))
    {
        &["ja", "ko", "de"]
    } else {
        &["ja", "de"]
    }
}

fn native_variant(question: &str, language: &str) -> Option<String> {
    let mut terms: Vec<String> = Vec::new();
    for m in ENTITY_WORD_RE.find_iter(question) {
        let s = m.as_str().to_string();
        if !terms.contains(&s) {
            terms.push(s);
        }
    }
    if let Some((_, dict)) = MULTILINGUAL_TERMS
        .iter()
        .find(|(lang, _)| *lang == language)
    {
        for (src, dst) in *dict {
            if question.contains(src) {
                let s = (*dst).to_string();
                if !terms.contains(&s) {
                    terms.push(s);
                }
            }
        }
    }
    if terms.is_empty() {
        None
    } else {
        Some(terms.join(" "))
    }
}

pub fn expand_query(
    analyzer: &HeuristicQueryAnalyzer,
    question: &str,
    original_language: &str,
    limit: usize,
) -> Vec<Value> {
    let mut variants = vec![json!({
        "language": original_language,
        "query": question,
    })];
    if original_language != "en" {
        if let Some(eng) = analyzer.english_expansion(question) {
            variants.push(json!({
                "language": "en",
                "query": eng,
            }));
        }
    }
    for lang in domain_languages(question) {
        if *lang == original_language || variants.len() >= limit {
            continue;
        }
        if let Some(expanded) = native_variant(question, lang) {
            variants.push(json!({
                "language": lang,
                "query": expanded,
            }));
        }
    }
    variants.truncate(limit);
    variants
}

pub fn rpc_analyze_query(params: &Value) -> Result<Value, RpcError> {
    let text = req_str(params, "text")?;
    let analyzer = HeuristicQueryAnalyzer;
    let language = analyzer.detect_language(text);
    let original_language = opt_str(params, "original_language")
        .filter(|s| !s.is_empty() && *s != "auto")
        .unwrap_or(language);
    let expand_limit = params
        .get("expand_limit")
        .and_then(Value::as_u64)
        .unwrap_or(4) as usize;
    let mut categories: Vec<&str> = analyzer.categories(text).into_iter().collect();
    categories.sort_unstable();
    let needs_code_sources = analyzer.needs_code_sources(text);
    let needs_academic_sources = analyzer.needs_academic_sources(text);
    let english_expansion = analyzer.english_expansion(text);
    let variants = expand_query(&analyzer, text, original_language, expand_limit);

    Ok(json!({
        "language": language,
        "categories": categories,
        "needs_code_sources": needs_code_sources,
        "needs_academic_sources": needs_academic_sources,
        "english_expansion": english_expansion,
        "variants": variants,
    }))
}
